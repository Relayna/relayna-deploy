"""Exercise durable conversation orchestration without a live stack or planner."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from coordinator import app
from fastapi.testclient import TestClient

CHAIN = (
    "Search for electric vehicles in Thailand, remove duplicates, let me review the sources, "
    "then translate into Thai and summarize in 3 bullets."
)


def uid():
    return str(uuid4())


def form(*required, **fields):
    return {"type": "object", "properties": fields, "required": list(required)}


STRING = {"type": "string"}
INTEGER = {"type": "integer", "minimum": 1, "maximum": 10}
SCHEMAS = {
    "translate": form("text", "language", text=STRING, language=STRING),
    "summarize": form("text", text=STRING, bullets=INTEGER),
    "filter": form("text", text=STRING, keyword=STRING),
    "search": form("query", query=STRING, published_after=STRING, limit=INTEGER),
    "external": form("text", text=STRING),
}


def descriptor(service):
    editable = service in ("translate", "summarize")
    actions = {
        "message": form("text", text=STRING),
        "finish": form(),
        "restore": form("content_revision", content_revision=INTEGER),
        "change_tone": form("tone", tone=STRING),
        "update_glossary": form("source", "replacement", source=STRING, replacement=STRING),
    }
    return {
        "feature_flags": ["relayna.interactions.v1", "relayna.conversation.v1"],
        "interaction": {
            "version": "1.0",
            "title": service,
            "input_schema": SCHEMAS[service],
            "actions": [{"name": n, "input_schema": s} for n, s in actions.items()] if editable else [],
        },
        "conversation": {
            "version": "1.0",
            "natural_language": editable,
            "revisions": editable,
            "streaming": editable,
            "side_effects": "external" if service == "external" else "read_only",
            "strategy": {"filter": "postprocess", "search": "reexecute"}.get(service, "live"),
            "output": "sources" if service in ("filter", "search") else "text",
        },
    }


def snapshot(task, text, *, status="completed", revision=2, content=2, partial=False):
    return {
        "task_id": task,
        "status": status,
        "event_id": uid(),
        "result": {"text": text},
        "meta": {
            "interaction": {
                "revision": revision,
                "allowed_actions": []
                if status == "completed"
                else ["message", "change_tone", "update_glossary"] + ([] if partial else ["finish"]),
            },
            "conversation": {"content_revision": content, "partial": partial},
        },
    }


class ConversationFixture(unittest.TestCase):
    workflows = False

    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        for name in SCHEMAS:
            (self.root / f"{name}.key").write_text("scope-" + name)
        self.enterContext(
            patch.dict(
                os.environ,
                GATEWAY_URL="http://gateway",
                INTERACTIVE_CONVERSATION="1",
                INTERACTIVE_WORKFLOWS="1" if self.workflows else "0",
                CONVERSATION_IDLE_SECONDS="1800",
                INTERACTIVE_STATE_DIR=tmp,
                INTERACTIVE_KEYS_DIR=tmp,
                INTERACTIVE_ORIGIN="http://testserver",
                PLANNER_KEY_FILE="",
            )
        )
        self.enterContext(patch("watching.RETRY_SECONDS", 0.02))
        factory = httpx.AsyncClient
        self.enterContext(
            patch(
                "coordinator.httpx.AsyncClient",
                side_effect=lambda **kw: factory(transport=httpx.MockTransport(self.gateway), **kw),
            )
        )
        self.session = {"X-Demo-Session": uid()}
        self.other = {"X-Demo-Session": uid()}
        self.cid = uid()
        self.path = "/api/conversations/" + self.cid
        self.events, self.tasks, self.edits = {}, {}, []
        self.plans, self.prompts = [], []
        self.timeout = self.gap = False
        self.attempts = []
        self.cursors = []
        self.cancelled = []
        self.reads = []
        self.client = self.open()
        self.create = {"conversation_id": self.cid, "title": "Test"}
        self.assertEqual(self.client.post("/api/conversations", json=self.create).json(), self.create)

    def open(self):
        return self.enterContext(TestClient(app, headers=self.session))

    def gateway(self, request):
        body = json.loads(request.content) if request.content else None
        self.assertNotIn("x-demo-session", request.headers)
        if request.url.host == "api.openai.com":
            self.prompts.append(json.dumps(body))
            return httpx.Response(
                200, json={"choices": [{"message": {"content": json.dumps(self.plans.pop(0))}}]}
            )
        self.assertEqual(request.url.host, "gateway")
        _, _, service, route, *tail = request.url.path.split("/")
        self.assertEqual(request.headers["authorization"], "Bearer scope-" + service)
        if route == "relayna":
            return httpx.Response(200, json=descriptor(service))
        if route == "tasks" and not tail:
            task = body["task_id"]
            self.attempts.append(task)
            self.tasks[task] = body["payload"]
            if service in ("search", "filter"):
                result = json.dumps(
                    [{"title": "Title", "url": "https://example.org", "snippet": "UNTRUSTED"}]
                )
                event = snapshot(task, result)
            else:
                event = snapshot(task, "Draft", status="running")
            self.events[task] = [event]
            if self.timeout:
                self.timeout = False
                raise httpx.ReadTimeout("receipt lost")
            return httpx.Response(202, json={"task_id": task})
        task = tail[0]
        events = self.events[task]
        if route == "status":
            self.reads.append(task)
            return httpx.Response(200, json={"task_id": task, "event": events[-1]})
        if route == "history":
            after = request.url.params.get("after")
            if after and self.gap:
                return httpx.Response(410)
            start = [e["event_id"] for e in events].index(after) + 1 if after else 0
            return httpx.Response(200, json={"task_id": task, "events": events[start : start + 1]})
        if route == "events":
            self.cursors.append(request.headers.get("Last-Event-ID"))
            event = events[-1]
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream; charset=utf-8"},
                text=f"id: {event['event_id']}\nevent: status\ndata: {json.dumps(event)}\n\n",
            )
        if tail[1] == "cancel":
            self.cancelled.append(task)
            events.append(snapshot(task, "", status="cancelled"))
            return httpx.Response(202, json={"task_id": task})
        self.assertEqual(tail[1], "interactions")
        self.edits.append(body)
        key = body["interaction_id"]
        if body["action"] == "finish":
            events.append(snapshot(task, "Final"))
        else:
            events.insert(
                -1,
                {
                    "task_id": task,
                    "event_id": uid(),
                    "status": "feedback",
                    "message": "Answer",
                    "meta": {"conversation": {"reply_to": key}},
                },
            )
        return httpx.Response(
            202, json={"task_id": task, "interaction_id": key, "offset": 1, "status": "received"}
        )

    def send(self, code=200, **body):
        response = self.client.post(self.path + "/messages", json={"turn_id": uid(), **body})
        self.assertEqual(response.status_code, code, response.text)
        return response.json()

    def wait(self, *, active=None, complete=False):
        for _ in range(150):
            detail = self.client.get(self.path).json()
            if complete and detail["active_task_id"]:
                time.sleep(0.01)
                continue
            if not detail["busy"] and (
                active is None or (detail["active_task_id"] or "").startswith(active + "~")
            ):
                return detail
            time.sleep(0.01)
        self.fail(detail)

    def finish(self, task):
        response = self.client.post(
            f"/api/tasks/{task}/interactions",
            json={"interaction_id": uid(), "action": "finish", "input": {}, "expected_revision": 2},
        )
        self.assertEqual(response.status_code, 202)


class ConversationTests(ConversationFixture):
    def test_disabled_workflows(self):
        self.assertFalse(self.client.get("/api/services").json()["workflows_enabled"])
        self.send(422, workflow={"nodes": [{"id": "root", "service": "search", "payload": {"query": "x"}}]})
        self.assertFalse(self.tasks)

    def test_private_idempotent_turns_and_context(self):
        c = self.client
        self.assertEqual(c.post("/api/conversations", json=self.create).json(), self.create)
        self.assertEqual(c.get("/api/conversations", headers=self.other).json()["conversations"], [])
        self.assertEqual(c.get(self.path, headers=self.other).status_code, 404)
        self.assertEqual(
            c.post("/api/conversations", json=self.create, headers=self.other).status_code, 404
        )
        turn = {"turn_id": uid(), "text": "Search for solar energy"}
        self.assertEqual(c.post(self.path + "/messages", json=turn, headers=self.other).status_code, 404)
        self.timeout = True
        self.send(**turn)
        self.wait()
        self.assertEqual(len(self.tasks), 1)
        self.assertEqual(self.attempts[0], self.attempts[1])
        self.send(**turn)
        self.send(409, turn_id=turn["turn_id"], text="different")
        self.send(409, decision="continue")
        self.send(422, text="mixed", decision="stop")
        self.send(text="Only include results from 2026")
        detail = self.wait()
        self.assertEqual([m["role"] for m in detail["messages"]], ["user", "assistant"] * 2)
        self.assertEqual(
            list(self.tasks.values())[-1], {"query": "solar energy", "published_after": "2026-01-01"}
        )
        self.assertEqual(len(self.tasks), 2)
        self.assertIn("solar energy", self.send(text="Why?")["messages"][-1]["text"])
        other = c.post("/api/conversations", json={"conversation_id": uid()}).json()
        self.assertEqual(c.get("/api/conversations").json()["conversations"], [other, self.create])

    def test_review_refinement_native_edit_and_manual_chain(self):
        self.send(text=CHAIN)
        self.assertTrue(self.wait()["review_required"])
        self.assertEqual(len(self.tasks), 2)
        self.assertIn("UNTRUSTED", json.loads(list(self.tasks.values())[1]["text"])[0]["snippet"])
        self.assertTrue(self.send(text="continue")["review_required"])
        self.send(text="Change query to electric cars")
        self.assertTrue(self.wait()["review_required"])
        self.assertEqual(list(self.tasks.values())[2]["query"], "electric cars")
        self.send(decision="continue")
        task = self.wait(active="translate")["active_task_id"]
        self.assertEqual(self.tasks[task]["text"], "[1] Title\nUNTRUSTED")
        self.assertEqual(self.tasks[task]["language"], "Thai")
        self.events[task].append(snapshot(task, "partial", status="running", partial=True))
        self.send(text="Why did you choose this term?")
        self.assertEqual(self.wait()["messages"][-1]["text"], "Answer")
        self.assertEqual(self.edits[0]["action"], "message")
        self.assertEqual(self.edits[0]["expected_revision"], 2)
        self.events[task].append(snapshot(task, "Draft", status="running"))
        self.finish(task)
        summary = self.wait(active="summarize")["active_task_id"]
        self.assertEqual(self.tasks[summary]["bullets"], 3)
        self.assertEqual(self.tasks[summary]["text"], "Final")
        self.assertEqual(self.tasks[summary]["parent_task_id"], task)
        self.finish(summary)
        detail = self.wait(complete=True)
        self.assertIsNone(detail["active_task_id"])
        self.assertEqual([m["task_id"] for m in detail["messages"] if "task_id" in m], list(self.tasks))

    def test_stop_and_failure_never_advance(self):
        self.send(text="Search X, translate into Thai, then let me review sources before summarizing")
        self.assertTrue(self.wait()["review_required"])
        self.send(decision="stop")
        self.assertFalse(self.wait()["review_required"])
        self.assertEqual(len(self.tasks), 1)
        for status in ("failed", "cancelled"):
            self.send(text="Translate hello into Thai and summarize")
            task = self.wait(active="translate")["active_task_id"]
            self.events[task].append(snapshot(task, "", status=status))
            self.assertIn(status, self.wait(complete=True)["messages"][-1]["text"])
        self.assertEqual(len(self.tasks), 3)

    def test_resume_after_restart_without_client_advancement(self):
        self.send(text="Translate hello into Thai and summarize")
        task = self.wait(active="translate")["active_task_id"]
        self.client.__exit__(None, None, None)
        self.events[task].append(snapshot(task, "Final"))
        self.client = self.open()
        for _ in range(100):
            if len(self.tasks) == 2:
                break
            time.sleep(0.01)
        self.assertEqual(len(self.tasks), 2)
        self.assertEqual(self.wait(active="summarize")["messages"][-1]["service"], "summarize")

    def test_snapshot_selection_cursor_gaps_and_sse(self):
        self.send(service="translate", payload={"language": "French", "text": "Hello"})
        task = self.wait(active="translate")["active_task_id"]
        url = f"/api/tasks/{task}"
        c = self.client
        self.assertEqual(c.get(url + "/events", headers=self.other).status_code, 404)
        stream = c.get(url + "/events", headers={"Last-Event-ID": "previous"})
        self.assertIn("previous", self.cursors)
        self.assertEqual(json.loads(stream.text.split("data: ")[1]), self.events[task][-1])
        for action, data in [("message", {"text": "Why?"}), ("restore", {"content_revision": 1})]:
            response = c.post(
                url + "/interactions", json={"action": action, "input": data, "interaction_id": uid()}
            )
            self.assertEqual(response.status_code, 422)
        body = {"service": "summarize", "parent_task_id": task, "payload": {}, "content_revision": 1}
        self.assertEqual(c.post("/api/tasks", json={"turn_id": uid(), **body}).status_code, 409)
        self.events[task] = [
            snapshot(task, "Partial", status="running", content=1, partial=True),
            snapshot(task, "Original", status="running", revision=0, content=1),
            snapshot(task, "Latest"),
        ]
        self.wait(complete=True)
        self.assertEqual(
            c.post("/api/tasks", headers=self.other, json={"turn_id": uid(), **body}).status_code, 404
        )
        self.gap = True
        self.send(410, **body)
        self.gap = False
        self.send(409, **(body | {"content_revision": 9}))
        self.send(**body)
        child = self.wait(active="summarize")["active_task_id"]
        self.assertEqual(self.tasks[child]["text"], "Original")
        self.assertEqual(self.tasks[child]["parent_revision"], 0)

    def test_model_cannot_defer_review_until_after_translation(self):
        (self.root / "model").write_text("private-model-file")
        os.environ["PLANNER_KEY_FILE"] = str(self.root / "model")
        self.plans.append(
            {
                "steps": [
                    {"service": "search", "payload": {"query": "solar energy"}},
                    {"service": "translate", "payload": {"language": "French"}},
                    {"review": True},
                ]
            }
        )
        self.send(text="Look up solar energy and translate to French, but let me review sources first")
        self.assertTrue(self.wait()["review_required"])
        self.assertEqual(len(self.tasks), 1)
        self.send(decision="continue")
        self.wait(active="translate")
        self.assertEqual(len(self.tasks), 2)

    def test_legacy_planner_preserves_scoped_compound_and_explanatory_messages(self):
        (self.root / "model").write_text("private-model-file")
        os.environ["PLANNER_KEY_FILE"] = str(self.root / "model")
        self.send(text="Translate equity into Thai")
        self.wait(active="translate")
        for message in ("Rewrite the opening", "Bring back v1", "Go back to revision 3",
                        "Make it shorter and more formal", "Please first explain that wording"):
            self.send(text=message)
            self.wait()
            self.assertEqual(self.edits[-1]["action"], "message")
            self.assertEqual(self.edits[-1]["input"], {"text": message})
        self.assertFalse(self.prompts)

    def test_constrained_planner_and_edits(self):
        (self.root / "model").write_text("private-model-file")
        os.environ["PLANNER_KEY_FILE"] = str(self.root / "model")
        self.send(text="Search for solar energy")
        self.wait()
        for invalid in (
            {"action": "finish"},
            {"service": "external", "payload": {}},
            {"service": "search", "payload": {"query": "X", "url": "https://example.org"}},
            {"service": "summarize", "payload": {"parent_revision": 1}},
        ):
            self.plans.append({"steps": [invalid]})
            self.send(422, text="Do something else")
        self.assertEqual(len(self.tasks), 1)
        self.plans.append({"steps": [{"service": "translate", "payload": {"language": "French"}}]})
        self.send(text="In French please")
        self.wait(active="translate")
        prompt = self.prompts[-1]
        self.assertIn("solar energy", prompt)
        for value in ("UNTRUSTED", "private-model-file", "scope-", "external", self.cid):
            self.assertNotIn(value, prompt)
        self.plans.append({"action": "finish", "input": {}})
        self.send(422, text="Release the result")
        self.assertFalse(self.edits)
        self.plans.append({"action": "change_tone", "input": {"tone": "formal"}})
        self.send(text="Could you make it sound more professional")
        self.wait()
        self.assertEqual(self.edits[-1]["action"], "change_tone")
        self.assertEqual(self.edits[-1]["expected_revision"], 2)
