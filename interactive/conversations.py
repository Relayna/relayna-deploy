"""Single-process conversation runner. SQLite owns the queue, including all retry IDs."""

import asyncio
import json
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from planning import (
    RESERVED,
    REVIEW,
    Instruction,
    Submission,
    automatic,
    check_input,
    digest,
    plan_edit,
    plan_turn,
)
from pydantic import BaseModel, ConfigDict, Field

POLL_SECONDS = 0.5


class NewConversation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: UUID
    title: str = Field(default="New conversation", min_length=1, max_length=160)


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turn_id: UUID
    text: str | None = Field(default=None, min_length=1, max_length=20000)
    decision: Literal["continue", "stop"] | None = None
    service: str | None = None
    payload: dict | None = None
    parent_task_id: str | None = None
    content_revision: int | None = Field(default=None, strict=True, ge=1)


def say(state, text, **link):
    state["messages"].append({"role": "assistant", "text": text, **link})


class Conversations:
    def __init__(self, coordinator):
        self.coord = coordinator
        self.db = coordinator.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, title TEXT NOT NULL,
                state TEXT NOT NULL, runnable INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS turns (
                conversation TEXT NOT NULL, id TEXT NOT NULL, body_hash TEXT NOT NULL,
                PRIMARY KEY(conversation,id)
            );
        """)
        self.locks = [asyncio.Lock() for _ in range(64)]
        self.runners = {}

    def list(self, owner):
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT id AS conversation_id, title FROM conversations WHERE owner=? ORDER BY rowid DESC",
                (owner,),
            )
        ]

    def create(self, owner, body):
        cid = str(body.conversation_id)
        state = {"messages": [], "steps": [], "active": None, "busy": False, "review_required": False}
        self.coord.save(
            "INSERT OR IGNORE INTO conversations(id,owner,title,state) VALUES(?,?,?,?)",
            cid,
            owner,
            body.title,
            json.dumps(state),
        )
        row = self.load(owner, cid)
        return {"conversation_id": cid, "title": row["title"]}

    def load(self, owner, cid):
        row = self.coord.one("SELECT * FROM conversations WHERE owner=? AND id=?", owner, cid)
        if row is None:
            raise HTTPException(404, "Conversation not found")
        return row

    def detail(self, owner, cid):
        row = self.load(owner, cid)
        state = json.loads(row["state"])
        return {
            "conversation_id": cid,
            "title": row["title"],
            "messages": state["messages"],
            "active_task_id": state["active"] and state["active"]["task_id"],
            "review_required": state["review_required"],
            "busy": state["busy"],
        }

    def store(self, cid, state):
        runnable = bool(state["active"] or state["busy"])
        self.db.execute(
            "UPDATE conversations SET state=?,runnable=? WHERE id=?", (json.dumps(state), runnable, cid)
        )

    async def send(self, owner, cid, body):
        key = str(body.turn_id)
        fingerprint = digest(body.model_dump(mode="json", exclude_unset=True))
        async with self.locks[hash(cid) % len(self.locks)]:
            state = json.loads(self.load(owner, cid)["state"])
            prior = self.coord.one("SELECT body_hash FROM turns WHERE conversation=? AND id=?", cid, key)
            if prior:
                if prior["body_hash"] != fingerprint:
                    raise HTTPException(409, "Turn ID already used for another request")
                return self.detail(owner, cid)
            if state["busy"]:
                raise HTTPException(409, "Wait for the current step")
            await self.accept(owner, state, body)
            # Acknowledge only after the turn and every planned operation ID are durable.
            with self.db:
                self.db.execute("INSERT INTO turns VALUES(?,?,?)", (cid, key, fingerprint))
                self.store(cid, state)
            if state["busy"]:
                self.wake(owner, cid)
            return self.detail(owner, cid)

    async def accept(self, owner, state, body):
        fields = body.model_fields_set - {"turn_id"}
        reply = None
        if body.decision and fields == {"decision"}:
            if not state["review_required"]:
                raise HTTPException(409, "No review is pending")
            label = body.decision.capitalize()
            state["review_required"] = False
            if body.decision == "stop":
                state["steps"] = []
                reply = "Stopped after review."
            elif not state["steps"]:
                reply = "Review complete."
        elif body.text and body.text.strip() and fields == {"text"}:
            label = body.text.strip()
            if state["active"]:
                await self.prepare_message(state, label)
            else:
                steps, reply = await plan_turn(self.coord, state, label)
                if steps:
                    if state["review_required"]:
                        steps += [REVIEW, *state["steps"]]
                        state["review_required"] = False
                    state["steps"] = steps
        elif body.service and body.payload is not None and not fields.intersection({"text", "decision"}):
            if state["active"] or state["review_required"]:
                raise HTTPException(409, "Resolve the current task or review first")
            if RESERVED.intersection(body.payload) or (
                body.content_revision and not body.parent_task_id
            ):
                raise HTTPException(422, "Invalid parent selection")
            if body.parent_task_id is not None:
                await self.coord.parent_event(owner, body.parent_task_id, body.content_revision)
            details = await self.coord.describe(body.service)
            if "conversation" not in details:
                raise HTTPException(422, "Use the manual form for this service")
            payload = body.payload if not body.parent_task_id else {**body.payload, "text": "source"}
            check_input(details["interaction"]["input_schema"], payload)
            label = f"Start {body.service}"
            state["steps"] = [
                {
                    "turn_id": str(uuid4()),
                    "service": body.service,
                    "payload": body.payload,
                    "parent_task_id": body.parent_task_id,
                    "content_revision": body.content_revision,
                }
            ]
        else:
            raise HTTPException(422, "Send one message, review decision or structured request")
        state["messages"].append({"role": "user", "text": label})
        if reply:
            say(state, reply)
        state["busy"] = bool(state.get("command") or (state["steps"] and not state["review_required"]))

    async def prepare_message(self, state, text):
        active = state["active"]
        service = active["service"]
        details = await self.coord.describe(service)
        event = await self.coord.latest(service, active["task_id"])
        meta = (event.get("meta") or {}).get("interaction") or {}
        if (
            not automatic(details)
            or not details["conversation"]["natural_language"]
            or "message" not in (meta.get("allowed_actions") or [])
            or type(meta.get("revision")) is not int
            or meta["revision"] < 0
        ):
            raise HTTPException(409, "Use this task's available controls")
        action, data = await plan_edit(self.coord, details, meta["allowed_actions"], text)
        state["command"] = {
            "interaction_id": str(uuid4()),
            "action": action,
            "input": data,
            "expected_revision": meta["revision"],
        }

    def resume(self):
        for row in self.db.execute("SELECT owner,id FROM conversations WHERE runnable=1"):
            self.wake(row["owner"], row["id"])

    def wake(self, owner, cid):
        if cid not in self.runners:
            self.runners[cid] = asyncio.create_task(self.run(owner, cid))

    async def close(self):
        for runner in self.runners.values():
            runner.cancel()
        await asyncio.gather(*self.runners.values(), return_exceptions=True)

    async def run(self, owner, cid):
        try:
            while True:
                async with self.locks[hash(cid) % len(self.locks)]:
                    saved = self.load(owner, cid)["state"]
                    state = json.loads(saved)
                    try:
                        await self.advance(owner, state)
                        state.pop("failures", None)
                    except HTTPException as exc:
                        failures = state["failures"] = state.get("failures", 0) + 1
                        if exc.status_code not in (404, 429, 502, 503, 504) or failures >= 8:
                            if state.pop("command", None):
                                # A rejected edit must not orphan its still-running task.
                                state.pop("failures", None)
                                say(state, "Could not confirm the change. Check task history.")
                            else:
                                self.stop(
                                    state,
                                    "Could not confirm this step. Check task history before retrying.",
                                )
                    except (KeyError, TypeError, AttributeError, ValueError):
                        # Unexpected response shape. Never expose upstream content in an error.
                        self.stop(state, "Unexpected service response. Check task history.")
                    if saved != json.dumps(state):
                        with self.db:
                            self.store(cid, state)
                    if not (state["active"] or state["busy"]):
                        return
                await asyncio.sleep(min(2 ** state.get("failures", 0), 10) * POLL_SECONDS)
        finally:
            self.runners.pop(cid, None)

    @staticmethod
    def stop(state, reason):
        state.update(active=None, steps=[], busy=False, review_required=False)
        state.pop("command", None)
        state.pop("failures", None)
        say(state, reason)

    async def advance(self, owner, state):
        active = state["active"]
        if not active:
            step = state["steps"][0]
            request = step.copy()
            planned = "use_parent" in request
            if request.pop("use_parent", False):
                request["parent_task_id"] = state["last"]["task_id"]
            receipt = await self.coord.start(owner, Submission(**request), planned=planned)
            state["steps"].pop(0)
            state["active"] = {**receipt, "payload": step["payload"]}
            say(state, f"Started {receipt['service']}.", **receipt)
            return

        task, service = active["task_id"], active["service"]
        if command := state.get("command"):
            await self.coord.edit(owner, task, Instruction(**command))
            key = command["interaction_id"]
            async for event in self.coord.retained(service, task):
                meta = event.get("meta") or {}
                if (meta.get("conversation") or {}).get("reply_to") == key:
                    say(state, event.get("message") or "Message received.")
                    break
                if (meta.get("interaction") or {}).get("interaction_id") == key:
                    applied = meta["interaction"].get("disposition") == "applied"
                    say(state, "Change applied." if applied else "Change rejected. Check task history.")
                    break
            else:
                raise HTTPException(503, "Waiting for the worker's reply")
            del state["command"]

        event = await self.coord.latest(service, task)
        status = event.get("status")
        if status in {"failed", "cancelled", "canceled", "expired"}:
            self.stop(state, f"{service} ended with status {status}. Remaining steps stopped.")
        elif status == "completed":
            state["last"], state["active"] = active, None
            if service == "search":
                state["search"] = active["payload"]
            if state["steps"] and state["steps"][0] == REVIEW:
                state["steps"].pop(0)
                state["review_required"] = True
                say(state, "Review the results. Refine your search, continue or stop.")
            state["busy"] = bool(state["steps"] and not state["review_required"])
        else:
            meta = (event.get("meta") or {}).get("interaction") or {}
            state["busy"] = status not in {"waiting_for_input", "waiting_for_approval", "paused"} and (
                not {"message", "finish"}.intersection(meta.get("allowed_actions") or [])
            )
