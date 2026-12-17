"""Loopback demo coordinator. One process, a private SQLite volume and scoped Gateway keys."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4

import httpx
from conversations import Conversations, NewConversation, Turn
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from planning import (
    RESERVED,
    Instruction,
    Submission,
    automatic,
    capability,
    check_input,
    check_sources,
    conversation_descriptor,
    digest,
    source_text,
)
from portable import describe_portable

SERVICE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")
PLANNER = "https://api.openai.com/v1/chat/completions"


class Coordinator:
    def __init__(self, state: Path, keys: Path, client: httpx.AsyncClient):
        self.keys, self.client = keys, client
        # Gateway can verify two cold service keys at once across the preview.
        self.discovery_slots = asyncio.Semaphore(2)
        state.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(state / "sessions.sqlite")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, turn TEXT NOT NULL,
                service TEXT NOT NULL, parent TEXT, created TEXT NOT NULL,
                body_hash TEXT NOT NULL, payload TEXT, UNIQUE(owner,turn)
            );
            CREATE TABLE IF NOT EXISTS commands (
                task TEXT, id TEXT, body_hash TEXT NOT NULL, body TEXT,
                receipt TEXT, PRIMARY KEY(task,id)
            );
        """)
        # Bound memory even for repeated requests from new sessions.
        self.locks = [asyncio.Lock() for _ in range(64)]

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()

    def save(self, sql, *args):
        with self.db:
            self.db.execute(sql, args)

    def owned(self, owner, task):
        row = self.one(
            "SELECT * FROM tasks WHERE owner=? AND id=? AND payload IS NULL",
            owner,
            task,
        )
        if row is None:
            raise HTTPException(404, "Task not found")
        return row

    def authorization(self, service):
        if not SERVICE.fullmatch(service):
            raise HTTPException(404, "Unknown service")
        try:
            key = (self.keys / (service + ".key")).read_text().strip()
        except OSError:
            raise HTTPException(404, "Unknown service") from None
        return {"Authorization": "Bearer " + key}

    async def call(self, service, path, *, body=None, params=None, cancel=False):
        try:
            response = await self.client.request(
                "POST" if body is not None or cancel else "GET",
                f"/services/{service}{path}",
                params=params,
                headers=self.authorization(service),
                json=body,
            )
            if response.status_code >= 400:
                code = response.status_code
                detail = {
                    403: "Service access denied",
                    404: "Service or task unavailable",
                    409: "This request conflicts with the current task. Refresh the history.",
                    410: "History cursor expired",
                    422: "The service rejected these fields",
                    429: "Service busy. Retry shortly.",
                }.get(code, "Gateway could not confirm the request")
                raise HTTPException(code, detail)
            expected = 202 if body is not None or cancel else 200
            if response.status_code != expected or not isinstance(
                result := response.json(), dict
            ):
                raise HTTPException(502, "Unexpected Gateway response")
            return result
        except (httpx.HTTPError, ValueError):
            raise HTTPException(
                503, "Gateway unavailable. Retry with the same ID."
            ) from None

    async def describe(self, service):
        caps = await self.call(service, "/relayna/capabilities")
        flags = caps.get("feature_flags")
        if "service_profile" in caps or (isinstance(flags, list) and "relayna.service.v1" in flags):
            return describe_portable(service, caps)
        descriptor = caps.get("interaction") or {}
        if (
            not isinstance(caps.get("feature_flags"), list)
            or "relayna.interactions.v1" not in caps["feature_flags"]
            or not isinstance(descriptor, dict)
            or not isinstance(descriptor.get("actions"), list)
            or not isinstance(descriptor.get("title"), str)
            or not isinstance(descriptor.get("input_schema"), dict)
            or not all(
                isinstance(a, dict)
                and isinstance(a.get("name"), str)
                and isinstance(a.get("input_schema"), dict)
                for a in descriptor["actions"]
            )
            or descriptor.get("version") != "1.0"
        ):
            raise HTTPException(409, "Service does not support interactive tasks v1")
        result = {"id": service, "interaction": descriptor}
        if "relayna.conversation.v1" in caps["feature_flags"]:
            result["conversation"] = conversation_descriptor(caps.get("conversation"))
        return result

    async def cancel(self, service, task):
        details = await self.describe(service)
        if not details.get("service_profile", {}).get("cancellation", True):
            return None
        result = await self.call(service, f"/tasks/{task}/cancel", cancel=True)
        if result.get("task_id") != task:
            raise HTTPException(502, "Unexpected cancellation receipt")
        return result

    async def catalog(self):
        async def discover(name):
            for attempt in range(2):
                try:
                    async with self.discovery_slots:
                        return await self.describe(name)
                except HTTPException as exc:
                    if attempt or exc.status_code != 503:
                        return None
                    # Release the slot before retrying a transient read.
                    await asyncio.sleep(0.25)

        discovered = await asyncio.gather(
            *(
                discover(p.stem)
                for p in sorted(self.keys.glob("*.key"))
                if SERVICE.fullmatch(p.stem)
            )
        )
        return [item for item in discovered if item]

    async def plan(self, prompt, choices, *, editing=False, child=False, context=None):
        path = os.getenv("PLANNER_KEY_FILE")
        if not path:
            raise HTTPException(422, "Choose a service or action and use its form")
        goal = (
            "Return a JSON object with action and input. Choose one allowed edit."
            if editing
            else "Return a JSON object with service (its id) and payload. Choose one service."
        )
        if context is not None:
            goal = (
                'Return JSON {"steps":[{"service":"id","payload":{}}]} with at most six steps. '
                'Use {"review":true} between steps when the user asks to review. '
                "For follow-ups on previous output and for chained steps omit text. "
                "Use the prior query for refinements. Never invent source material or choose "
                'an interaction. For explanations or missing information return {"reply":"..."}.'
            )
            if context.get("workflows_enabled"):
                goal += (
                    ' For parallel branches or joins, instead return {"workflow":{"nodes":'
                    '[{"id":"a","service":"id","payload":{},"depends_on":[]}]}}. '
                    "Use 1-12 nodes with distinct short alphanumeric IDs starting with a letter. "
                    "Only use listed services. Copy queries and root text exactly from the request. "
                    "Each dependent must accept text. Always omit its text, supplied from the completed "
                    "dependencies in order. Omit text even when the input schema requires it. "
                    "Do not insert placeholders, node names or template strings in the payload. "
                    "A filter taking input from node a has payload {} and depends_on [\"a\"]. "
                    "Never use a graph for a review or supply parent metadata."
                )
        if child:
            goal += " Omit text. The server supplies the parent result."
        try:
            response = await self.client.post(
                PLANNER,
                headers={"Authorization": "Bearer " + Path(path).read_text().strip()},
                json={
                    "model": os.getenv("PLANNER_MODEL", "gpt-4.1-mini"),
                    "store": False,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {
                            "role": "system",
                            "content": goal
                            + " Use the supplied schemas. Copy source text verbatim. Never perform the task."
                            " If required information is missing return {}.",
                        },
                        {
                            "role": "user",
                            "content": json.dumps(
                                {
                                    "choices": choices,
                                    "request": prompt,
                                    "context": context,
                                }
                            ),
                        },
                    ],
                },
            )
            response.raise_for_status()
            plan = json.loads(response.json()["choices"][0]["message"]["content"])
            return plan if isinstance(plan, dict) else {}
        except (OSError, httpx.HTTPError, ValueError, IndexError, KeyError, TypeError):
            raise HTTPException(
                503, "Planner unavailable. Use the service form."
            ) from None

    async def latest(self, service, task):
        latest = await self.call(service, "/status/" + task)
        event = latest.get("event")
        if (
            latest.get("task_id") != task
            or not isinstance(event, dict)
            or event.get("task_id") != task
        ):
            raise HTTPException(502, "Unexpected task status")
        return event

    async def history(self, service, task, after=None):
        page = await self.call(
            service, "/history/" + task, params={"after": after} if after else None
        )
        if (
            page.get("task_id") != task
            or not isinstance(page.get("events"), list)
            or any(
                not isinstance(event, dict) or event.get("task_id") != task
                for event in page["events"]
            )
        ):
            raise HTTPException(502, "Unexpected history response")
        return page

    async def retained(self, service, task):
        after = None
        seen = set()
        while events := (await self.history(service, task, after))["events"]:
            for event in events:
                yield event
            after = events[-1].get("event_id")
            if not isinstance(after, str) or not after or after in seen:
                raise HTTPException(409, "Incomplete history cursor")
            seen.add(after)

    async def parent_event(self, owner, task, selected):
        service = self.owned(owner, task)["service"]
        event = await self.latest(service, task)
        if event.get("status") != "completed":
            raise HTTPException(409, "The parent needs a completed text result")
        if selected is not None:
            details = await self.describe(service)
            if not details.get("conversation", {}).get("revisions"):
                raise HTTPException(409, "Published snapshot unavailable")

            def matches(item):
                meta = (item.get("meta") or {}).get("conversation") or {}
                return (
                    type(meta.get("content_revision")) is int
                    and meta["content_revision"] == selected
                    and not meta.get("partial")
                    and item.get("status") in {"running", "completed"}
                    and isinstance((item.get("result") or {}).get("text"), str)
                )

            if not matches(event):
                async for item in self.retained(service, task):
                    if matches(item):
                        event = item
                        break
                else:
                    raise HTTPException(409, "Published snapshot unavailable")
        if ((event.get("meta") or {}).get("conversation") or {}).get("partial"):
            raise HTTPException(409, "Partial results cannot be reused")
        return service, event

    async def reconcile(self, owner):
        # A timeout can hide a successful publish. Read only, never create tasks on reload.
        pending = self.db.execute(
            "SELECT service, id FROM tasks WHERE owner=? AND payload IS NOT NULL ORDER BY created DESC LIMIT 8",
            (owner,),
        ).fetchall()

        async def check(row):
            try:
                await self.latest(row["service"], row["id"])
            except HTTPException:
                return
            self.save("UPDATE tasks SET payload=NULL WHERE id=?", row["id"])

        await asyncio.gather(*(check(row) for row in pending))

    async def start(self, owner, submission, *, planned=False):
        if submission.content_revision is not None and not submission.parent_task_id:
            raise HTTPException(422, "Select a parent task for this snapshot")
        # Omit the new optional field to preserve v1 retry fingerprints.
        data = submission.model_dump(mode="json")
        if submission.content_revision is None:
            data.pop("content_revision")
        fingerprint = digest(data)
        turn = str(submission.turn_id)
        async with self.locks[hash((owner, turn)) % len(self.locks)]:
            row = self.one("SELECT * FROM tasks WHERE owner=? AND turn=?", owner, turn)
            if row is not None and row["body_hash"] != fingerprint:
                raise HTTPException(409, "Turn ID already used for another request")
            if row is None:
                parent = submission.parent_task_id
                if parent is not None:
                    self.owned(owner, parent)
                service, payload = submission.service, submission.payload
                if submission.prompt:
                    if service is not None or payload is not None:
                        raise HTTPException(
                            422, "Choose a prompt or structured submission"
                        )
                    plan = await self.plan(
                        submission.prompt,
                        [s for s in await self.catalog() if not capability(s) or automatic(s)],
                        child=parent is not None,
                    )
                    service, payload = plan.get("service"), plan.get("payload")
                if (
                    not isinstance(service, str)
                    or not isinstance(payload, dict)
                    or RESERVED.intersection(payload)
                ):
                    raise HTTPException(
                        422, "Choose a service and provide its required inputs"
                    )
                details = await self.describe(service)
                if (planned or (submission.prompt and capability(details))) and not automatic(details):
                    raise HTTPException(422, "Use the explicit service form")
                if submission.prompt:
                    check_sources(payload, submission.prompt)
                descriptor = details["interaction"]
                if parent is not None:
                    parent_service, event = await self.parent_event(
                        owner, parent, submission.content_revision
                    )
                    value = (event.get("result") or {}).get("text")
                    if not isinstance(value, str) or not value.strip():
                        raise HTTPException(
                            409, "The parent needs a completed text result"
                        )
                    parent_details = await self.describe(parent_service)
                    output = capability(details).get("output")
                    parent_output = capability(parent_details).get("output")
                    if output == "sources" and parent_output != "sources":
                        raise HTTPException(422, "Source processing requires source inputs")
                    if output == "text" and parent_output == "sources":
                        value = source_text(value)
                    payload = {**payload, "text": value}
                check_input(descriptor["input_schema"], payload)
                if parent is not None:
                    revision = ((event.get("meta") or {}).get("interaction") or {}).get("revision")
                    if revision is None and parent_details.get("service_profile", {}).get("mode") == "standard":
                        # A one-shot result has a single immutable revision.
                        revision = 0
                    if type(revision) is not int or revision < 0:
                        raise HTTPException(409, "Missing parent revision")
                    payload.update(
                        parent_task_id=parent,
                        parent_service=parent_service,
                        parent_revision=revision,
                    )
                task = service + "~" + uuid4().hex
                self.save(
                    "INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?)",
                    task,
                    owner,
                    turn,
                    service,
                    parent,
                    datetime.now(UTC).isoformat(),
                    fingerprint,
                    json.dumps(payload),
                )
                row = self.one("SELECT * FROM tasks WHERE id=?", task)
            task = row["id"]
            if row["payload"] is not None:
                result = await self.call(
                    row["service"],
                    "/tasks",
                    body={"task_id": task, "payload": json.loads(row["payload"])},
                )
                if result.get("task_id") != task:
                    raise HTTPException(502, "Unexpected submission receipt")
                self.save("UPDATE tasks SET payload=NULL WHERE id=?", task)
            return {"task_id": task, "service": row["service"]}

    async def edit(self, owner, task, command):
        service = self.owned(owner, task)["service"]
        data = command.model_dump(mode="json", exclude_none=True)
        key, fingerprint = data["interaction_id"], digest(data)
        async with self.locks[hash(task) % len(self.locks)]:
            row = self.one("SELECT * FROM commands WHERE task=? AND id=?", task, key)
            if row is not None:
                if row["body_hash"] != fingerprint:
                    raise HTTPException(
                        409, "Interaction ID already used for another change"
                    )
                if row["receipt"]:
                    return json.loads(row["receipt"])
                data = json.loads(row["body"])
            else:
                details = await self.describe(service)
                conversation = details.get("conversation")
                actions = {
                    item["name"]: item for item in details["interaction"]["actions"]
                }
                portable = "service_profile" in details
                if portable and (not actions or (command.prompt and not conversation)):
                    raise HTTPException(422, "Use this task's available controls")
                if command.prompt:
                    if (
                        command.action
                        or command.input is not None
                        or command.question_id
                    ):
                        raise HTTPException(422, "Choose a prompt or structured action")
                    if conversation and conversation["side_effects"] == "external":
                        raise HTTPException(422, "Use an explicit action")
                    for reserved in (
                        "answer",
                        "approve",
                        "finish",
                        "cancel",
                        "restore",
                        "message",
                    ):
                        actions.pop(reserved, None)
                    plan = await self.plan(
                        data.pop("prompt"), list(actions.values()), editing=True
                    )
                    data.update(action=plan.get("action"), input=plan.get("input"))
                action = data.get("action")
                if not isinstance(action, str) or action not in actions:
                    raise HTTPException(422, "Choose an advertised action")
                if (
                    portable or conversation or action in {"finish", "restore", "message"}
                ) and command.expected_revision is None:
                    raise HTTPException(422, "Supply the displayed revision")
                if action in {"restore", "message"}:
                    flag = "revisions" if action == "restore" else "natural_language"
                    if not conversation or not conversation[flag]:
                        raise HTTPException(422, "Unsupported conversation action")
                check_input(actions[action]["input_schema"], data.get("input"))
                if portable:
                    if action in ("answer", "approve") and not command.question_id:
                        raise HTTPException(422, "Supply the displayed question ID")
                    latest = await self.latest(service, task)
                    meta = (latest.get("meta") or {}).get("interaction") or {}
                    if (
                        not isinstance(meta.get("allowed_actions"), list)
                        or action not in meta["allowed_actions"]
                        or type(meta.get("revision")) is not int
                        or meta.get("revision") != command.expected_revision
                        or (action in ("answer", "approve")
                            and (meta.get("question") or {}).get("id") != command.question_id)
                    ):
                        raise HTTPException(409, "Refresh the task and use its current controls")
                self.save(
                    "INSERT INTO commands VALUES(?,?,?,?,NULL)",
                    task,
                    key,
                    fingerprint,
                    json.dumps(data),
                )
            receipt = await self.call(service, f"/tasks/{task}/interactions", body=data)
            if (
                receipt.get("task_id") != task
                or receipt.get("interaction_id") != key
                or receipt.get("status") != "received"
                or type(receipt.get("offset")) is not int
                or receipt["offset"] < 0
            ):
                raise HTTPException(502, "Unexpected interaction receipt")
            self.save(
                "UPDATE commands SET receipt=?,body=NULL WHERE task=? AND id=?",
                json.dumps(receipt),
                task,
                key,
            )
            return receipt


@asynccontextmanager
async def lifespan(app):
    async with httpx.AsyncClient(
        base_url=os.environ["GATEWAY_URL"], timeout=35, trust_env=False
    ) as client:
        coord = Coordinator(
            Path(os.getenv("INTERACTIVE_STATE_DIR", "/state")),
            Path(os.getenv("INTERACTIVE_KEYS_DIR", "/run/interactive-keys")),
            client,
        )
        app.state.coordinator = coord
        coord.conversations = None
        if os.getenv("INTERACTIVE_CONVERSATION") == "1":
            coord.conversations = Conversations(coord)
            coord.conversations.resume()
        try:
            yield
        finally:
            if coord.conversations:
                await coord.conversations.close()
            coord.db.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def private_api(request: Request, call_next):
    if request.url.path.startswith("/api/"):
        origin = request.headers.get("origin")
        if origin and origin != os.getenv(
            "INTERACTIVE_ORIGIN", str(request.base_url).rstrip("/")
        ):
            return JSONResponse({"detail": "Unexpected origin"}, status_code=403)
        if int(request.headers.get("content-length", 0)) > 128 * 1024:
            return JSONResponse({"detail": "Request too large"}, status_code=413)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


async def session(request: Request):
    try:
        owner = digest(str(UUID(request.headers.get("x-demo-session", ""))))
    except ValueError:
        raise HTTPException(401, "Missing demo session") from None
    return request.app.state.coordinator, owner


Session = Annotated[tuple, Depends(session)]


@app.get("/healthz")
async def health():
    return {"status": "ready"}


@app.get("/api/services")
async def services(actor: Session):
    return {
        "services": await actor[0].catalog(),
        "conversation_enabled": actor[0].conversations is not None,
        "workflows_enabled": bool(actor[0].conversations and actor[0].conversations.workflows),
        "planner_enabled": bool(os.getenv("PLANNER_KEY_FILE")),
    }


@app.get("/api/tasks")
async def tasks(actor: Session):
    coord, owner = actor
    await coord.reconcile(owner)
    rows = coord.db.execute(
        """SELECT id AS task_id, service, parent AS parent_task_id, created AS created_at
        FROM tasks WHERE owner=? AND payload IS NULL ORDER BY created DESC LIMIT 100""",
        (owner,),
    )
    return {"tasks": [dict(row) for row in rows]}


@app.post("/api/tasks", status_code=202)
async def start(body: Submission, actor: Session):
    return await actor[0].start(actor[1], body)


@app.get("/api/tasks/{task}/history")
async def history(
    task: str, actor: Session, after: str | None = Query(None, max_length=512)
):
    coord, owner = actor
    service = coord.owned(owner, task)["service"]
    return await coord.history(service, task, after)


@app.get("/api/tasks/{task}/events")
async def events(task: str, request: Request, actor: Session):
    coord, owner = actor
    service = coord.owned(owner, task)["service"]
    headers = {**coord.authorization(service), "Accept": "text/event-stream"}
    if cursor := request.headers.get("last-event-id"):
        if not cursor.isascii() or len(cursor) > 512:
            raise HTTPException(422, "Invalid cursor")
        headers["Last-Event-ID"] = cursor
    upstream = coord.client.build_request(
        "GET",
        f"/services/{service}/events/{task}",
        headers=headers,
        timeout=httpx.Timeout(35, read=None),
    )
    try:
        response = await coord.client.send(upstream, stream=True)
    except httpx.HTTPError:
        raise HTTPException(503, "Gateway unavailable") from None
    if (
        response.status_code != 200
        or response.headers.get("content-type", "").split(";")[0] != "text/event-stream"
    ):
        await response.aclose()
        raise HTTPException(
            response.status_code if 400 <= response.status_code < 500 else 502,
            "Stream unavailable",
        )

    async def stream():
        try:
            async for chunk in response.aiter_bytes():
                yield chunk
        except httpx.HTTPError:
            return  # Reconnect with the last cursor or fall back to history.
        finally:
            await response.aclose()

    return StreamingResponse(
        stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
    )


def conversations(actor: Session):
    coord, owner = actor
    if coord.conversations is None:
        raise HTTPException(404, "Conversations disabled")
    return coord.conversations, owner


ConversationSession = Annotated[tuple, Depends(conversations)]


@app.get("/api/conversations")
async def list_conversations(actor: ConversationSession):
    return {"conversations": actor[0].list(actor[1])}


@app.post("/api/conversations")
async def create_conversation(body: NewConversation, actor: ConversationSession):
    return actor[0].create(actor[1], body)


@app.get("/api/conversations/{conversation_id}")
async def conversation_detail(conversation_id: UUID, actor: ConversationSession):
    return actor[0].detail(actor[1], str(conversation_id))


@app.get("/api/conversations/{conversation_id}/events")
async def conversation_events(conversation_id: UUID, actor: ConversationSession):
    conversations, owner = actor
    cid = str(conversation_id)
    conversations.load(owner, cid)
    return StreamingResponse(
        conversations.events(owner, cid),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no"},
    )


@app.post("/api/conversations/{conversation_id}/messages")
async def message(conversation_id: UUID, body: Turn, actor: ConversationSession):
    return await actor[0].send(actor[1], str(conversation_id), body)


@app.post("/api/tasks/{task}/interactions", status_code=202)
async def edit(task: str, body: Instruction, actor: Session):
    coord, owner = actor
    receipt = await coord.edit(owner, task, body)
    if coord.conversations:
        await coord.conversations.touch(owner, task)
    return receipt


@app.post("/api/tasks/{task}/cancel", status_code=202)
async def cancel(task: str, actor: Session):
    coord, owner = actor
    service = coord.owned(owner, task)["service"]
    result = await coord.cancel(service, task)
    if result is None:
        raise HTTPException(422, "Cancellation unsupported")
    if coord.conversations:
        await coord.conversations.touch(owner, task)
    return result


if (static := Path(os.getenv("INTERACTIVE_STATIC_DIR", "/ui"))).is_dir():
    app.mount("/", StaticFiles(directory=static, html=True))
