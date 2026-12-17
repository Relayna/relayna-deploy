"""Portable catalog, task controls and planning against a simulated Gateway."""

import json
import os
from unittest.mock import patch

import httpx
from test_conversations import SCHEMAS, STRING, ConversationFixture, descriptor, form, uid
from test_workflows import node


def capabilities(service, backend):
    caps = descriptor(service)
    for action in caps["interaction"]["actions"]:
        action["title"] = action["name"]
    flags = caps["feature_flags"]
    mode = {"report": "standard", "review": "interactive", "external": "standard"}.get(
        service, "conversational"
    )
    caps["topology_kind"] = backend
    caps["service_profile"] = {
        "version": "1.0", "mode": mode, "backend": backend, "title": service,
        "description": "Test service", "input_schema": SCHEMAS[service],
        "output": caps["conversation"]["output"], "side_effects": caps["conversation"]["side_effects"],
        "cancellation": True,
    }
    flags.extend(["relayna.service.v1", "relayna.task_history.v1", "relayna.cancel.v1"])
    if backend == "spooltail":
        flags.extend(["spooltail.task_history.v1", "spooltail.cancel.v1"])
    if mode != "conversational":
        del caps["conversation"]
        flags.remove("relayna.conversation.v1")
    if mode == "standard":
        del caps["interaction"]
        flags.remove("relayna.interactions.v1")
    if mode == "interactive":
        caps["interaction"]["actions"] = [
            {"name": "approve", "title": "Approve", "input_schema": form("approved", approved={"type": "boolean"})}
        ]
    return caps


class PortableTests(ConversationFixture):
    workflows = True

    def setUp(self):
        self.enterContext(patch.dict(os.environ, INTERACTIVE_PORTABLE="1"))
        self.enterContext(patch.dict(SCHEMAS, report=form("text", text=STRING, title=STRING),
                                     review=form("text", text=STRING)))
        self.caps = {name: capabilities(name, "rabbitmq_redis" if name == "review" else "spooltail")
                     for name in SCHEMAS}
        super().setUp()

    def gateway(self, request):
        if request.url.host != "gateway":
            return super().gateway(request)
        _, _, service, route, *tail = request.url.path.split("/")
        if route == "relayna":
            self.assertEqual(request.headers["authorization"], "Bearer scope-" + service)
            return httpx.Response(200, json=self.caps[service])
        result = super().gateway(request)
        if route == "tasks" and not tail and service in ("report", "review"):
            task = result.json()["task_id"]
            event = {"task_id": task, "event_id": uid()}
            if service == "report":
                event.update(status="completed", result={"text": "# " + self.tasks[task]["text"]})
            else:
                event.update(status="waiting_for_approval", meta={"interaction": {
                    "allowed_actions": ["approve", "cancel"], "revision": 0, "question": {"id": "current"}
                }})
            self.events[task] = [event]
        if service == "review" and route == "tasks" and tail and tail[-1] == "interactions":
            task = tail[0]
            accepted = self.edits[-1]["input"]["approved"]
            self.events[task].append({"task_id": task, "event_id": uid(),
                                      "status": "completed" if accepted else "failed",
                                      "result": {"text": self.tasks[task]["text"]} if accepted else None,
                                      "meta": {"interaction": {"revision": 1}}})
        return result

    def catalog(self):
        return {s["id"]: s for s in self.client.get("/api/services").json()["services"]}

    def submit(self, service, **body):
        response = self.client.post("/api/tasks", json={"turn_id": uid(), "service": service,
                                                         "payload": {"text": "hello"}, **body})
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["task_id"]

    def test_catalog_preserves_modes_and_mixes_legacy_services(self):
        self.caps["filter"] = descriptor("filter")
        catalog = self.catalog()
        self.assertEqual(catalog.keys(), SCHEMAS.keys())
        self.assertNotIn("service_profile", catalog["filter"])
        self.assertEqual(catalog["report"]["interaction"]["actions"], [])
        self.assertEqual(catalog["review"]["interaction"]["actions"][0]["name"], "approve")
        for service in ("report", "review", "translate"):
            item = catalog[service]
            self.assertEqual(item["service_profile"], self.caps[service]["service_profile"])
            self.assertEqual("conversation" in item, service == "translate")
            self.assertNotIn("feature_flags", item)

    def test_malformed_opt_in_never_falls_back_to_legacy(self):
        original = self.caps["review"]
        profile = original["service_profile"]
        flags = original["feature_flags"]
        for change in (
            {"feature_flags": [f for f in flags if f != "relayna.service.v1"]},
            {"feature_flags": flags + ["spooltail.cancel.v1"]},
            {"feature_flags": flags + ["relayna.conversation.v1"]},
            {"topology_kind": "spooltail"},
            {"service_profile": dict(profile, cancellation=False)},
            {"service_profile": dict(profile, backend_url="private")},
            {"service_profile": dict(profile, mode="standard")},
            {"service_profile": dict(profile, title="mismatch")},
            {"service_profile": dict(profile, input_schema=form(text={"$ref": "untrusted"}))},
            {"interaction": dict(original["interaction"], actions=[])},
            {"conversation": self.caps["translate"]["conversation"]},
            {"service_profile": None},
        ):
            with self.subTest(change=change):
                self.caps["review"] = original | change
                self.assertNotIn("review", self.catalog())
        self.caps["translate"]["conversation"]["side_effects"] = "external"
        self.assertNotIn("translate", self.catalog())
        del self.caps["search"]["service_profile"]
        self.assertNotIn("search", self.catalog())

    def test_both_backends_have_standard_history_stream_and_interactive_controls(self):
        for backend in ("spooltail", "rabbitmq_redis"):
            self.caps = {name: capabilities(name, backend) for name in SCHEMAS}
            task = self.submit("report")
            path = "/api/tasks/" + task
            history = self.client.get(path + "/history").json()["events"]
            event = self.client.get(path + "/events", headers={"Last-Event-ID": "earlier"})
            self.assertEqual(json.loads(event.text.split("data: ")[1]), history[-1])
            self.assertIn("earlier", self.cursors)
            response = self.client.post(path + "/interactions", json={
                "interaction_id": uid(), "action": "finish", "input": {}, "expected_revision": 0
            })
            self.assertEqual(response.status_code, 422)
            review = self.submit("review", parent_task_id=task, payload={})
            self.assertEqual(self.tasks[review]["parent_revision"], 0)
            self.assertEqual(self.tasks[review]["text"], "# hello")
            self.assertEqual(self.client.post(f"/api/tasks/{review}/cancel").status_code, 202)
            self.assertEqual(self.cancelled[-1], review)
        self.assertFalse(self.edits)

    def test_unsupported_cancel_never_forwarded(self):
        self.caps["review"]["service_profile"]["cancellation"] = False
        self.caps["review"]["feature_flags"].remove("relayna.cancel.v1")
        self.send(workflow={"nodes": [node("r", "review", text="input")]})
        task = self.wait(active="review")["active_task_id"]
        self.assertEqual(self.client.post(f"/api/tasks/{task}/cancel").status_code, 422)
        self.send(decision="cancel_workflow")
        self.assertNotIn(task, self.cancelled)

    def test_join_waits_for_real_approval_then_reuses_original_text(self):
        self.send(workflow={"nodes": [
            node("a", "search", query="input"), node("b", "report", text="second"),
            node("gate", "review", ["a", "b"]), node("end", "report", ["gate"]),
        ]})
        task = self.wait(active="review")["active_task_id"]
        self.assertEqual(self.tasks[task]["text"], "[1] Title\nUNTRUSTED\n\n# second")
        self.send(409, text="approve")
        path = f"/api/tasks/{task}/interactions"
        command = {"interaction_id": uid(), "action": "approve", "question_id": "current",
                   "expected_revision": 0, "input": {"approved": True}}
        for code, change in (
            (422, {"action": "finish"}), (422, {"expected_revision": None}),
            (422, {"question_id": None}), (409, {"question_id": "old"}), (409, {"expected_revision": 2}),
        ):
            self.assertEqual(self.client.post(path, json=command | change).status_code, code)
        self.assertFalse(self.edits)
        self.assertEqual(len(self.tasks), 3)
        for _ in range(2):
            self.assertEqual(self.client.post(path, json=command).status_code, 202)
        graph = self.wait(complete=True)["workflow"]
        self.assertEqual(graph["status"], "completed")
        self.assertEqual(len(self.edits), 1)
        self.assertEqual(self.tasks[graph["nodes"][-1]["task_id"]]["text"], self.tasks[task]["text"])

    def test_structured_standard_and_interactive_turns_and_followup(self):
        self.send(service="report", payload={"text": "supplied"})
        self.wait(complete=True)
        self.send(text="Summarize it")
        summary = self.wait(active="summarize")["active_task_id"]
        self.assertEqual(self.tasks[summary]["text"], "# supplied")
        self.finish(summary)
        self.wait(complete=True)
        self.send(service="review", payload={}, parent_task_id=summary)
        task = self.wait(active="review")["active_task_id"]
        self.assertEqual(self.tasks[task]["text"], "Final")

    def test_offline_source_review_and_approval_are_distinct_barriers(self):
        self.send(text="Search for solar, review the sources, then prepare a report and send for approval")
        self.assertTrue(self.wait()["review_required"])
        self.assertEqual(len(self.tasks), 1)
        self.send(decision="continue")
        task = self.wait(active="review")["active_task_id"]
        self.assertEqual(self.tasks[task]["text"], "# [1] Title\nUNTRUSTED")
        self.send(409, decision="continue")
        self.assertFalse(self.edits)

    def test_planner_cannot_invent_text_or_call_external_services(self):
        (self.root / "model").write_text("private-model-file")
        os.environ["PLANNER_KEY_FILE"] = str(self.root / "model")
        for service, text in (("report", "invented"), ("external", "hello")):
            plan = {"service": service, "payload": {"text": text}}
            self.plans.extend([plan, {"steps": [plan]}])
            response = self.client.post("/api/tasks", json={"turn_id": uid(), "prompt": "Handle hello"})
            self.assertEqual(response.status_code, 422)
            self.send(422, text="Handle hello")
        self.send(422, workflow={"nodes": [node("a", "external", text="hello")]})
        self.assertFalse(self.tasks)
        self.assertNotIn("external", str(self.prompts))
        self.plans.append({"steps": [{"service": "report", "payload": {"text": "hello"}}]})
        self.send(text="Handle hello")
        self.wait(complete=True)
        self.assertEqual(list(self.tasks.values()), [{"text": "hello"}])
