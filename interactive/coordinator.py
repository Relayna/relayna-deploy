"""Loopback demo coordinator. One process, a private SQLite volume and scoped Gateway keys."""

from __future__ import annotations

import asyncio
import hashlib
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
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from jsonschema import Draft202012Validator, SchemaError
from pydantic import BaseModel, ConfigDict, Field

SERVICE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")
RESERVED = {"parent_task_id", "parent_service", "parent_revision"}
PLANNER = "https://api.openai.com/v1/chat/completions"


def digest(data: object) -> str:
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turn_id: UUID
    service: str | None = None
    payload: dict | None = None
    prompt: str | None = Field(default=None, min_length=1, max_length=20000)
    parent_task_id: str | None = None


class Instruction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    interaction_id: UUID
    action: str | None = None
    input: dict | None = None
    prompt: str | None = Field(default=None, min_length=1, max_length=2500)
    question_id: str | None = None
    expected_revision: int | None = Field(default=None, strict=True, ge=0)


def check_input(schema: dict, data: object) -> None:
    # The preview accepts local, flat schemas only. Never dereference a URL.
    def check_keys(obj):
        if isinstance(obj, dict):
            if any(k.startswith("$") for k in obj):
                raise HTTPException(502, "Unsupported service schema")
            for v in obj.values():
                check_keys(v)
        elif isinstance(obj, list):
            for v in obj:
                check_keys(v)

    check_keys(schema)
    try:
        Draft202012Validator.check_schema(schema)
        valid = (
            isinstance(data, dict)
            and set(data) <= set(schema.get("properties", {}))
            and Draft202012Validator(schema).is_valid(data)
        )
    except SchemaError:
        raise HTTPException(502, "Invalid service schema") from None
    if not valid:
        raise HTTPException(
            422, "Check the required fields and allowed values for this service"
        )


class Coordinator:
    def __init__(self, state: Path, keys: Path, client: httpx.AsyncClient):
        self.keys, self.client = keys, client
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

    async def call(self, service, path, *, body=None, params=None, cancel=False):
        if not SERVICE.fullmatch(service):
            raise HTTPException(404, "Unknown service")
        try:
            key = (self.keys / (service + ".key")).read_text().strip()
        except OSError:
            raise HTTPException(404, "Unknown service") from None
        try:
            response = await self.client.request(
                "POST" if body is not None or cancel else "GET",
                f"/services/{service}{path}",
                params=params,
                headers={"Authorization": "Bearer " + key},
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
        return {"id": service, "interaction": descriptor}

    async def catalog(self):
        async def discover(name):
            try:
                return await self.describe(name)
            except HTTPException:
                return None

        discovered = await asyncio.gather(
            *(
                discover(p.stem)
                for p in sorted(self.keys.glob("*.key"))
                if SERVICE.fullmatch(p.stem)
            )
        )
        return [item for item in discovered if item]

    async def plan(self, prompt, choices, *, editing=False, child=False):
        path = os.getenv("PLANNER_KEY_FILE")
        if not path:
            raise HTTPException(422, "Choose a service or action and use its form")
        goal = (
            "Return a JSON object with action and input. Choose one allowed edit."
            if editing
            else "Return a JSON object with service (its id) and payload. Choose one service."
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
                                {"choices": choices, "request": prompt}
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

    async def start(self, owner, submission):
        fingerprint = digest(submission.model_dump(mode="json"))
        turn = str(submission.turn_id)
        async with self.locks[hash((owner, turn)) % len(self.locks)]:
            row = self.one("SELECT * FROM tasks WHERE owner=? AND turn=?", owner, turn)
            if row is not None and row["body_hash"] != fingerprint:
                raise HTTPException(409, "Turn ID already used for another request")
            if row is None:
                parent = submission.parent_task_id
                if parent is not None:
                    source = self.owned(owner, parent)
                service, payload = submission.service, submission.payload
                if submission.prompt:
                    if service is not None or payload is not None:
                        raise HTTPException(
                            422, "Choose a prompt or structured submission"
                        )
                    plan = await self.plan(
                        submission.prompt,
                        await self.catalog(),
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
                descriptor = (await self.describe(service))["interaction"]
                if parent is not None:
                    event = await self.latest(source["service"], parent)
                    value = (event.get("result") or {}).get("text")
                    if event.get("status") != "completed" or not isinstance(value, str):
                        raise HTTPException(
                            409, "The parent needs a completed text result"
                        )
                    payload = {**payload, "text": value}
                check_input(descriptor["input_schema"], payload)
                if parent is not None:
                    revision = (
                        (event.get("meta") or {}).get("interaction", {}).get("revision")
                    )
                    if type(revision) is not int or revision < 0:
                        raise HTTPException(409, "Missing parent revision")
                    payload.update(
                        parent_task_id=parent,
                        parent_service=source["service"],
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
                actions = {
                    item["name"]: item
                    for item in (await self.describe(service))["interaction"]["actions"]
                }
                if command.prompt:
                    if (
                        command.action
                        or command.input is not None
                        or command.question_id
                    ):
                        raise HTTPException(422, "Choose a prompt or structured action")
                    for reserved in ("answer", "approve", "finish", "cancel"):
                        actions.pop(reserved, None)
                    plan = await self.plan(
                        data.pop("prompt"), list(actions.values()), editing=True
                    )
                    data.update(action=plan.get("action"), input=plan.get("input"))
                action = data.get("action")
                if not isinstance(action, str) or action not in actions:
                    raise HTTPException(422, "Choose an advertised action")
                if action == "finish" and command.expected_revision is None:
                    raise HTTPException(422, "Finish requires the displayed revision")
                check_input(actions[action]["input_schema"], data.get("input"))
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
        try:
            yield
        finally:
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
    page = await coord.call(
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


@app.post("/api/tasks/{task}/interactions", status_code=202)
async def edit(task: str, body: Instruction, actor: Session):
    return await actor[0].edit(actor[1], task, body)


@app.post("/api/tasks/{task}/cancel", status_code=202)
async def cancel(task: str, actor: Session):
    coord, owner = actor
    service = coord.owned(owner, task)["service"]
    result = await coord.call(service, f"/tasks/{task}/cancel", cancel=True)
    if result.get("task_id") != task:
        raise HTTPException(502, "Unexpected cancellation receipt")
    return result


if (static := Path(os.getenv("INTERACTIVE_STATIC_DIR", "/ui"))).is_dir():
    app.mount("/", StaticFiles(directory=static, html=True))
