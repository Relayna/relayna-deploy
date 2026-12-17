"""Exercise the browser boundary with an isolated fake Gateway and a real SQLite file."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from coordinator import app
from fastapi.testclient import TestClient


def schema(name):
    return {
        "type": "object",
        "properties": {name: {"type": "string"}},
        "required": [name],
    }


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name in ("translate", "summarize", "legacy", "malformed"):
            (root / f"{name}.key").write_text(f"scoped-{name}")
        (root / "model").write_text("example-planner")
        env = patch.dict(
            os.environ,
            {
                "GATEWAY_URL": "http://gateway",
                "INTERACTIVE_KEYS_DIR": tmp.name,
                "INTERACTIVE_STATE_DIR": tmp.name,
                "INTERACTIVE_ORIGIN": "http://testserver",
                "PLANNER_KEY_FILE": str(root / "model"),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.calls = []
        self.plans = []
        self.parent = {
            "status": "completed",
            "result": {"text": "Original"},
            "meta": {"interaction": {"revision": 3}},
        }
        self.timeout = False
        self.headers = {"X-Demo-Session": str(uuid4())}
        self.other = {"X-Demo-Session": str(uuid4())}

    def gateway(self, req):
        path = req.url.path
        body = json.loads(req.content) if req.content else None
        if req.url.host == "api.openai.com":
            self.assertEqual(req.headers["Authorization"], "Bearer example-planner")
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": json.dumps(self.plans.pop(0))}}]
                },
            )
        service = path.split("/")[2]
        self.assertEqual(req.url.host, "gateway")
        self.assertEqual(req.headers["Authorization"], f"Bearer scoped-{service}")
        self.assertNotIn("x-demo-session", req.headers)
        self.calls.append((path, body))
        if path.endswith("capabilities"):
            if service == "malformed":
                return httpx.Response(
                    200,
                    json={
                        "feature_flags": ["relayna.interactions.v1"],
                        "interaction": ["invalid"],
                    },
                )
            if service == "legacy":
                return httpx.Response(200, json={})
            return httpx.Response(
                200,
                json={
                    "feature_flags": ["relayna.interactions.v1"],
                    "interaction": {
                        "version": "1.0",
                        "title": service,
                        "input_schema": schema("text"),
                        "actions": [
                            {"name": "finish", "input_schema": {"type": "object", "properties": {}}},
                            {"name": "edit", "input_schema": schema("value")},
                            {"name": "approve", "input_schema": schema("value")},
                        ],
                    },
                },
            )
        if req.method == "POST" and self.timeout:
            self.timeout = False
            raise httpx.ReadTimeout("response lost")
        if path.endswith("/tasks"):
            return httpx.Response(202, json={"task_id": body["task_id"]})
        if "/status/" in path:
            task = path.split("/")[-1]
            return httpx.Response(
                200, json={"task_id": task, "event": {"task_id": task, **self.parent}}
            )
        if "/history/" in path:
            return httpx.Response(
                200,
                json={
                    "task_id": path.split("/")[-1],
                    "events": [],
                    "cursor": req.url.params.get("after"),
                },
            )
        if path.endswith("/cancel"):
            return httpx.Response(202, json={"task_id": path.split("/")[-2]})
        self.assertTrue(path.endswith("/interactions"))
        return httpx.Response(
            202,
            json={
                "task_id": path.split("/")[-2],
                "interaction_id": body["interaction_id"],
                "offset": getattr(self, "offset", 8),
                "status": "received",
            },
        )

    def client(self):
        session = TestClient(app, headers=self.headers)
        session.__enter__()
        self.addCleanup(session.__exit__, None, None, None)
        # The app uses one client throughout its lifespan.
        app.state.coordinator.client._transport = httpx.MockTransport(self.gateway)
        return session

    def submit(self, client, **extra):
        data = {
            "turn_id": str(uuid4()),
            "service": "translate",
            "payload": {"text": "hello"},
            **extra,
        }
        response = client.post("/api/tasks", json=data)
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["task_id"]

    def test_catalog_limits_cold_keys_and_retries_only_unavailable_services(self):
        client = self.client()
        active = peak = 0
        calls = {}

        async def discover(req):
            nonlocal active, peak
            name = req.url.path.split("/")[2]
            calls[name] = calls.get(name, 0) + 1
            active += 1
            peak = max(active, peak)
            await asyncio.sleep(0)
            active -= 1
            if name == "legacy":
                return httpx.Response(403)
            if name == "malformed" or (name == "translate" and calls[name] == 1):
                return httpx.Response(503)
            return self.gateway(req)

        app.state.coordinator.client._transport = httpx.MockTransport(discover)
        services = client.get("/api/services").json()["services"]
        self.assertEqual([s["id"] for s in services], ["summarize", "translate"])
        self.assertLessEqual(peak, 2)
        self.assertEqual(calls, {"legacy": 1, "malformed": 2, "summarize": 1, "translate": 2})

    def test_catalog_and_ownership(self):
        c = self.client()
        catalog = c.get("/api/services").json()
        self.assertEqual(
            [s["id"] for s in catalog["services"]], ["summarize", "translate"]
        )
        self.assertNotIn("scoped-", str(catalog))
        task = self.submit(c)
        path = "/api/tasks/" + task
        count = len(self.calls)
        self.assertEqual(c.post(path + "/cancel", headers=self.other).status_code, 404)
        self.assertEqual(c.get(path + "/history", headers=self.other).status_code, 404)
        self.assertEqual(
            c.post(
                path + "/interactions",
                headers=self.other,
                json={
                    "interaction_id": str(uuid4()),
                    "action": "edit",
                    "input": {"value": "a"},
                },
            ).status_code,
            404,
        )
        self.assertEqual(c.get("/api/tasks", headers=self.other).json()["tasks"], [])
        self.assertEqual(
            c.get("/api/tasks", headers={"x-demo-session": "invalid"}).status_code, 401
        )
        self.assertEqual(
            c.post(
                path + "/cancel", headers={"origin": "https://other.test"}
            ).status_code,
            403,
        )
        self.assertEqual(len(self.calls), count)
        self.assertEqual(
            c.get(path + "/history", params={"after": "a&b"}).json()["cursor"], "a&b"
        )
        self.assertEqual(c.post(path + "/cancel").status_code, 202)

    def test_child_uses_authorized_completed_revision_only(self):
        c = self.client()
        parent = self.submit(c)
        body = {
            "turn_id": str(uuid4()),
            "service": "summarize",
            "payload": {"text": "substitution"},
            "parent_task_id": parent,
        }
        self.assertEqual(
            c.post("/api/tasks", json=body, headers=self.other).status_code, 404
        )
        self.parent["status"] = "running"
        self.assertEqual(c.post("/api/tasks", json=body).status_code, 409)
        self.parent["status"] = "completed"
        self.assertEqual(c.post("/api/tasks", json=body).status_code, 202)
        self.assertEqual(
            self.calls[-1][1]["payload"],
            {
                "text": "Original",
                "parent_service": "translate",
                "parent_revision": 3,
                "parent_task_id": parent,
            },
        )
        body["payload"]["parent_revision"] = 4
        body["turn_id"] = str(uuid4())
        self.assertEqual(c.post("/api/tasks", json=body).status_code, 422)

    def test_replay_after_restart_and_timeout(self):
        c = self.client()
        self.plans.append({"service": "translate", "payload": {"text": "hello"}})
        self.timeout = True
        submission = {"turn_id": str(uuid4()), "prompt": "translate hello"}
        self.assertEqual(c.post("/api/tasks", json=submission).status_code, 503)
        first = self.calls[-1]
        self.parent["task_id"] = "wrong"
        self.assertEqual(c.get("/api/tasks").json()["tasks"], [])
        del self.parent["task_id"]
        c = self.client()
        task = c.post("/api/tasks", json=submission).json()["task_id"]
        self.assertEqual(first, self.calls[-1])
        self.assertEqual(c.get("/api/tasks").json()["tasks"][0]["task_id"], task)
        self.assertEqual(
            c.post("/api/tasks", json={**submission, "prompt": "changed"}).status_code,
            409,
        )
        url = f"/api/tasks/{task}/interactions"
        self.timeout = True
        self.plans.append({"action": "edit", "input": {"value": "updated"}})
        change = {
            "interaction_id": str(uuid4()),
            "prompt": "change that",
            "expected_revision": 0,
        }
        self.assertEqual(c.post(url, json=change).status_code, 503)
        first = self.calls[-1]
        receipt = c.post(url, json=change)
        self.assertEqual(receipt.status_code, 202)
        self.assertEqual(self.calls[-1], first)
        count = len(self.calls)
        self.assertEqual(c.post(url, json=change).json(), receipt.json())
        self.assertEqual(
            c.post(url, json={**change, "prompt": "changed"}).status_code, 409
        )
        self.assertEqual(len(self.calls), count)

    def test_invalid_actions_and_implicit_approval_never_forwarded(self):
        c = self.client()
        task = self.submit(c)
        self.plans.append({"action": "approve", "input": {"value": "yes"}})
        self.plans.append({"action": "finish", "input": {}})
        for command in [
            {"prompt": "approve this"},
            {"prompt": "finish this", "expected_revision": 0},
            {"action": "finish", "input": {}},
            {"action": "unknown", "input": {}},
            {"action": "edit", "input": {"unrecognized": True}},
        ]:
            r = c.post(
                f"/api/tasks/{task}/interactions",
                json={"interaction_id": str(uuid4()), **command},
            )
            self.assertEqual(r.status_code, 422)
        self.assertFalse(any(p.endswith("/interactions") for p, _ in self.calls))

    def test_lost_submission_recovered_by_status_after_restart(self):
        c = self.client()
        self.timeout = True
        body = {
            "turn_id": str(uuid4()),
            "service": "translate",
            "payload": {"text": "hello"},
        }
        self.assertEqual(c.post("/api/tasks", json=body).status_code, 503)
        task = self.calls[-1][1]["task_id"]
        c = self.client()
        self.assertEqual(c.get("/api/tasks").json()["tasks"][0]["task_id"], task)
        self.assertEqual(c.post("/api/tasks", json=body).json()["task_id"], task)
        self.assertEqual(sum(p.endswith("/tasks") for p, _ in self.calls), 1)

    def test_invalid_receipt_is_not_cached(self):
        c = self.client()
        task = self.submit(c)
        self.offset = False
        url = f"/api/tasks/{task}/interactions"
        body = {
            "interaction_id": str(uuid4()),
            "action": "edit",
            "input": {"value": "x"},
        }
        self.assertEqual(c.post(url, json=body).status_code, 502)
        self.offset = 12
        self.assertEqual(c.post(url, json=body).json()["offset"], 12)

    def test_incorrect_parent_identity(self):
        c = self.client()
        parent = self.submit(c)
        self.parent["task_id"] = "wrong"
        body = {
            "turn_id": str(uuid4()),
            "service": "summarize",
            "payload": {},
            "parent_task_id": parent,
        }
        self.assertEqual(c.post("/api/tasks", json=body).status_code, 502)
        self.assertFalse(any(p == "/services/summarize/tasks" for p, _ in self.calls))
