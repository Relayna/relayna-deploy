"""Single-process conversation runner. SQLite owns the queue, including all retry IDs."""

import asyncio
import json
import os
import time
from typing import Literal
from uuid import UUID, uuid4

import workflows
from fastapi import HTTPException
from planning import (
    RESERVED,
    REVIEW,
    Instruction,
    Rerun,
    Submission,
    Workflow,
    automatic,
    check_input,
    digest,
    plan_edit,
    plan_turn,
)
from pydantic import BaseModel, ConfigDict, Field
from watching import TERMINAL, watch

RETRY_SECONDS = 0.5


class NewConversation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: UUID
    title: str = Field(default="New conversation", min_length=1, max_length=160)


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turn_id: UUID
    text: str | None = Field(default=None, min_length=1, max_length=20000)
    decision: Literal["continue", "stop", "cancel_workflow", "resume"] | None = None
    workflow: Workflow | None = None
    rerun: Rerun | None = None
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
        self.listeners = {}
        self.workflows = os.getenv("INTERACTIVE_WORKFLOWS") == "1"
        self.idle = int(os.getenv("CONVERSATION_IDLE_SECONDS", "1800"))
        if self.idle <= 0:
            raise ValueError("CONVERSATION_IDLE_SECONDS must be positive")
        # Give conversations from older versions a full idle window once.
        self.coord.save(
            "UPDATE conversations SET state=json_set(state,'$.activity',?) WHERE json_extract(state,'$.activity') IS NULL",
            time.time(),
        )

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
        state = {
            "activity": time.time(),
            "messages": [],
            "steps": [],
            "active": None,
            "busy": False,
            "review_required": False,
        }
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
            "expired": self.remaining(state) <= 0,
            **({"workflow": workflows.public(state["workflow"])} if "workflow" in state else {}),
        }

    def remaining(self, state):
        return state["activity"] + self.idle - time.time()

    async def events(self, owner, cid):
        changed = asyncio.Event()
        listeners = self.listeners.setdefault(cid, set())
        listeners.add(changed)
        try:
            previous = None
            while True:
                changed.clear()
                detail = self.detail(owner, cid)
                if detail != previous:
                    yield "data: " + json.dumps(detail) + "\n\n"
                    previous = detail
                state = json.loads(self.load(owner, cid)["state"])
                timeout = 15 if detail["expired"] else max(0, min(15, self.remaining(state)))
                try:
                    await asyncio.wait_for(changed.wait(), timeout)
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            listeners.remove(changed)
            if not listeners:
                del self.listeners[cid]

    async def touch(self, owner, task):
        # Direct task controls count as activity only on a current, live conversation.
        rows = self.db.execute(
            "SELECT id FROM conversations WHERE owner=? AND runnable=1 AND instr(state, ?) > 0",
            (owner, task),
        ).fetchall()
        for row in rows:
            cid = row["id"]
            async with self.locks[hash(cid) % len(self.locks)]:
                state = json.loads(self.load(owner, cid)["state"])
                if self.remaining(state) > 0 and task in self.targets(state):
                    state["activity"] = time.time()
                    with self.db:
                        self.store(cid, state)
                    self.wake(owner, cid)
                    return

    def store(self, cid, state):
        runnable = bool(state["active"] or state["busy"] or state.get("cancel"))
        for listener in self.listeners.get(cid, ()):
            listener.set()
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
            expired = self.remaining(state) <= 0
            if expired and body.decision not in {"resume", "cancel_workflow"}:
                raise HTTPException(409, "Resume this conversation first")
            if body.decision == "resume":
                if not expired or body.model_fields_set != {"turn_id", "decision"}:
                    raise HTTPException(409, "No expired conversation to resume")
                state["messages"].append({"role": "user", "text": "Resume conversation"})
            else:
                await self.accept(owner, state, body)
            if not expired or body.decision == "resume":
                state["activity"] = time.time()
            # Acknowledge only after the turn and every planned operation ID are durable.
            with self.db:
                self.db.execute("INSERT INTO turns VALUES(?,?,?)", (cid, key, fingerprint))
                self.store(cid, state)
            self.wake(owner, cid)
            return self.detail(owner, cid)

    async def accept(self, owner, state, body):
        fields = body.model_fields_set - {"turn_id"}
        reply = None
        graph = state.get("workflow")
        running = graph and graph["status"] == "running"
        if not self.workflows and (
            fields in ({"workflow"}, {"rerun"}) or body.decision == "cancel_workflow"
        ):
            raise HTTPException(422, "Workflows disabled")
        if body.decision == "cancel_workflow" and fields == {"decision"}:
            if not running:
                raise HTTPException(409, "No running workflow")
            for node in graph["nodes"]:
                workflows.invalidate(self.coord, owner, state, node)
            state.pop("command", None)
            workflows.refresh(state)
            graph["status"] = "cancelled"
            label = "Cancel workflow"
        elif body.rerun and fields == {"rerun"}:
            if not graph or state.get("command"):
                raise HTTPException(409, "No workflow available for rerun")
            await workflows.replace(self.coord, owner, state, body.rerun)
            label = "Rerun " + body.rerun.node_id
        elif state["busy"]:
            raise HTTPException(409, "Wait for the current step")
        elif body.workflow and fields == {"workflow"}:
            await self.start_graph(state, body.workflow)
            label = "Start workflow"
        elif body.decision and fields == {"decision"}:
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
            elif self.workflows and (plan := workflows.parallel_search(label)):
                await self.start_graph(state, plan)
            else:
                steps, reply = await plan_turn(self.coord, state, label, workflows=self.workflows)
                if isinstance(steps, Workflow):
                    await self.start_graph(state, steps)
                elif steps:
                    if state["review_required"]:
                        steps += [REVIEW, *state["steps"]]
                        state["review_required"] = False
                    state["steps"] = steps
        elif (
            body.service
            and body.payload is not None
            and fields <= {"service", "payload", "parent_task_id", "content_revision"}
        ):
            if state["active"] or state["review_required"]:
                raise HTTPException(409, "Resolve the current task or review first")
            if RESERVED.intersection(body.payload) or (body.content_revision and not body.parent_task_id):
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
        if state["steps"]:
            state.pop("workflow", None)
        if "workflow" in state:
            state["busy"] = bool(state.get("command") or state["busy"])
        else:
            state["busy"] = bool(state.get("command") or (state["steps"] and not state["review_required"]))

    async def start_graph(self, state, plan):
        if state["active"] or state["review_required"]:
            raise HTTPException(409, "Resolve the current task or review first")
        graph = plan.model_dump()
        await workflows.validate(self.coord, graph["nodes"])
        for node in graph["nodes"]:
            workflows.initialize(node)
        state["workflow"] = graph
        state.pop("last", None)
        workflows.refresh(state)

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
        action, data = await plan_edit(
            self.coord, details, meta["allowed_actions"], text, native_only=self.workflows
        )
        state["command_task"] = active["task_id"]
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
            queue = asyncio.Queue(maxsize=32)
            self.runners[cid] = (asyncio.create_task(self.run(owner, cid, queue)), queue)
        else:
            queue = self.runners[cid][1]
            if not queue.full():
                queue.put_nowait(None)

    async def close(self):
        runners = [r for r, _ in self.runners.values()]
        for runner in runners:
            runner.cancel()
        await asyncio.gather(*runners, return_exceptions=True)

    @staticmethod
    def targets(state):
        if graph := state.get("workflow"):
            return {n["task_id"]: n for n in graph["nodes"] if n["status"] == "running"}
        active = state["active"]
        return {active["task_id"]: active} if active else {}

    async def tick(self, owner, state, event, sent):
        # The queue can contain a late event from a replaced or cancelled generation.
        if event and (active := self.targets(state).get(event["task_id"])):
            self.observe(state, active, event)
        while state.get("cancel"):
            item = state["cancel"][0]
            task = item["task_id"]
            result = await self.coord.call(item["service"], f"/tasks/{task}/cancel", cancel=True)
            if result.get("task_id") != task:
                raise HTTPException(502, "Unexpected cancellation receipt")
            state["cancel"].pop(0)
        if self.remaining(state) <= 0:
            return sent
        if (command := state.get("command")) and command["interaction_id"] != sent:
            await self.issue(owner, state)
            sent = command["interaction_id"]
        if graph := state.get("workflow"):
            await self.dispatch(owner, state, graph)
        elif not state["active"] and state["busy"]:
            await self.advance(owner, state)
        return sent

    async def run(self, owner, cid, queue):
        watchers = {}
        event = sent = None
        try:
            while True:
                retry = None
                async with self.locks[hash(cid) % len(self.locks)]:
                    saved = self.load(owner, cid)["state"]
                    state = json.loads(saved)
                    if "workflow" in state and not self.workflows:
                        return
                    if self.remaining(state) <= 0 and not state.get("cancel"):
                        return
                    try:
                        sent = await self.tick(owner, state, event, sent)
                        state.pop("failures", None)
                    except HTTPException as exc:
                        failures = state["failures"] = state.get("failures", 0) + 1
                        if exc.status_code in (404, 429, 502, 503, 504) and failures < 8:
                            retry = min(2**failures * RETRY_SECONDS, 5)
                        else:
                            self.failed(state)
                            retry = 0
                    except (KeyError, TypeError, AttributeError, ValueError):
                        self.failed(state)
                        retry = 0
                    if saved != json.dumps(state):
                        with self.db:
                            self.store(cid, state)
                    targets = self.targets(state)
                    if not (targets or state["busy"] or state.get("cancel")):
                        return
                    for task in watchers.keys() - targets.keys():
                        watchers.pop(task).cancel()
                    for task in targets.keys() - watchers.keys():
                        watchers[task] = asyncio.create_task(
                            watch(self.coord, targets[task]["service"], task, queue)
                        )
                    timeout = max(0, self.remaining(state))
                    if retry is not None:
                        timeout = min(timeout, retry) if timeout else retry
                try:
                    event = await asyncio.wait_for(queue.get(), timeout)
                except TimeoutError:
                    event = None
        finally:
            self.runners.pop(cid, None)
            for watcher in watchers.values():
                watcher.cancel()
            await asyncio.gather(*watchers.values(), return_exceptions=True)

    def failed(self, state):
        state.pop("failures", None)
        if state.get("cancel"):
            state["cancel"].pop(0)
            say(state, "Could not confirm cancellation. Check task history.")
        elif state.pop("command", None):
            say(state, "Could not confirm the change. Check task history.")
            state["busy"] = False
        elif graph := state.get("workflow"):
            for node in workflows.ready_nodes(graph):
                self.block(state, node, "failed")
        else:
            self.stop(state, "Could not confirm this step. Check task history before retrying.")

    async def dispatch(self, owner, state, graph):
        ready = workflows.ready_nodes(graph)
        if not ready:
            return
        results = await asyncio.gather(
            *(workflows.submit(self.coord, owner, graph, n) for n in ready), return_exceptions=True
        )
        retry = None
        for node, receipt in zip(ready, results, strict=True):
            if isinstance(receipt, Exception):
                if isinstance(receipt, HTTPException) and receipt.status_code in (404, 429, 502, 503, 504):
                    retry = receipt
                else:
                    self.block(state, node, "failed")
            else:
                node.update(status="running", **receipt)
                say(state, f"Started {receipt['service']}.", **receipt)
        workflows.refresh(state)
        if retry:
            raise retry

    @staticmethod
    def block(state, node, status):
        node["status"] = status
        say(state, f"{node['id']} {status}. Dependent steps stopped.")
        workflows.refresh(state)

    @staticmethod
    def stop(state, reason):
        state.update(active=None, steps=[], busy=False, review_required=False)
        state.pop("command", None)
        state.pop("failures", None)
        say(state, reason)

    async def advance(self, owner, state):
        step = state["steps"][0]
        request = step.copy()
        planned = "use_parent" in request
        if request.pop("use_parent", False):
            request["parent_task_id"] = state["last"]["task_id"]
        receipt = await self.coord.start(owner, Submission(**request), planned=planned)
        state["steps"].pop(0)
        state["active"] = {**receipt, "payload": step["payload"]}
        say(state, f"Started {receipt['service']}.", **receipt)

    async def issue(self, owner, state):
        task = state.get("command_task", state["active"]["task_id"])
        active = self.targets(state)[task]
        await self.coord.edit(owner, task, Instruction(**state["command"]))
        # Reconcile once in case feedback preceded the receipt or a process restart.
        async for event in self.coord.retained(active["service"], task):
            if self.reply(state, event):
                state["busy"] = False
                return

    @staticmethod
    def reply(state, event):
        command = state.get("command")
        if not command:
            return False
        key = command["interaction_id"]
        meta = event.get("meta") or {}
        if (meta.get("conversation") or {}).get("reply_to") == key:
            say(state, event.get("message") or "Message received.")
        elif (meta.get("interaction") or {}).get("interaction_id") == key:
            applied = meta["interaction"].get("disposition") == "applied"
            say(state, "Change applied." if applied else "Change rejected. Check task history.")
        else:
            return False
        del state["command"]
        return True

    def observe(self, state, active, event):
        service = active["service"]
        status = event.get("status")
        if self.reply(state, event):
            state["busy"] = False
        if (
            status in TERMINAL
            and state.get("command_task", active["task_id"]) == active["task_id"]
            and state.pop("command", None)
        ):
            say(state, "Task ended before feedback was confirmed. Check task history.")
        meta = (event.get("meta") or {}).get("interaction") or {}
        ready = status in {"waiting_for_input", "waiting_for_approval", "paused"} or bool(
            {"message", "finish"}.intersection(meta.get("allowed_actions") or [])
        )
        if "workflow" in state:
            if status == "completed":
                active["status"] = "completed"
                state["last"] = active.copy()
            elif status in TERMINAL:
                self.block(state, active, "cancelled" if status in {"cancelled", "canceled"} else "failed")
            elif status != "feedback":
                active["ready"] = ready
            workflows.refresh(state)
            return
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
        elif status != "feedback":
            state["busy"] = bool(state.get("command") or not ready)
