"""Exercise full conversations with SQLite, HTTP routes and a deterministic Gateway."""

import asyncio
import json
import os
import time
from unittest.mock import patch

from coordinator import app
from planning import digest
from test_conversations import SCHEMAS, STRING, ConversationFixture, form, snapshot, uid

PARALLEL = "Search for solar energy and wind energy in parallel, then summarize both in 3 bullets"


def node(key, service, parents=(), **payload):
    return {"id": key, "service": service, "payload": payload, "depends_on": list(parents)}


class WorkflowTests(ConversationFixture):
    workflows = True

    def setUp(self):
        self.enterContext(patch.dict(SCHEMAS, report=form("text", text=STRING, title=STRING)))
        super().setUp()

    def until(self, predicate):
        for _ in range(200):
            detail = self.client.get(self.path).json()
            if predicate(detail):
                return detail
            time.sleep(0.01)
        self.fail(detail)

    def test_advanced_edits_always_preserve_the_entire_message(self):
        (self.root / "model").write_text("private-model-file")
        os.environ["PLANNER_KEY_FILE"] = str(self.root / "model")
        self.plans.append({"action": "update_glossary", "input": {"source": "equity", "replacement": "X"}})
        self.send(text="Translate equity into Thai")
        self.wait(active="translate")
        for message in (
            (
                "I preferred the introduction from the first version. Bring that back, keep everything else, "
                "and explain why you translated equity that way."
            ),
            "Could you make it sound more professional",
        ):
            self.send(text=message)
            self.wait()
            self.assertEqual(self.edits[-1]["action"], "message")
            self.assertEqual(self.edits[-1]["expected_revision"], 2)
            self.assertEqual(self.edits[-1]["input"], {"text": message})
        self.assertFalse(self.prompts)

    def test_parallel_search_rerun_and_cancel(self):
        self.assertTrue(self.client.get("/api/services").json()["workflows_enabled"])
        turn = {"text": PARALLEL, "turn_id": uid()}
        self.send(**turn)
        self.send(**turn)
        detail = self.wait(active="summarize")
        first, second, summary = detail["workflow"]["nodes"]
        self.assertEqual(
            [n["status"] for n in (first, second, summary)], ["completed", "completed", "running"]
        )
        self.assertEqual(
            self.tasks[summary["task_id"]],
            {"text": "[1] Title\nUNTRUSTED\n\n[1] Title\nUNTRUSTED", "bullets": 3},
        )
        self.assertEqual(
            [self.tasks[n["task_id"]]["query"] for n in (first, second)], ["solar energy", "wind energy"]
        )
        self.assertNotIn("turn_id", str(detail))
        self.assertNotIn(summary["task_id"], self.reads)
        self.send(text="Why this wording?")
        self.assertEqual(self.wait()["messages"][-1]["text"], "Answer")
        replacement = {"node_id": first["id"], "payload": {"query": "water"}}
        self.send(rerun=replacement)
        detail = self.wait(active="summarize")
        new, preserved, join = detail["workflow"]["nodes"]
        self.assertEqual(preserved, second)
        self.assertEqual(self.cancelled, [summary["task_id"]])
        self.assertEqual([new["generation"], preserved["generation"], join["generation"]], [2, 1, 2])
        self.assertNotEqual(join["task_id"], summary["task_id"])
        self.assertEqual(len(self.tasks), 5)
        self.assertEqual([m["task_id"] for m in detail["messages"] if "task_id" in m], list(self.tasks))
        self.send(decision="cancel_workflow")
        self.until(lambda d: len(self.cancelled) == 2 and d["workflow"]["status"] == "cancelled")
        self.assertEqual(self.cancelled[-1], join["task_id"])
        self.send(rerun={"node_id": join["id"], "payload": {"bullets": 2}})
        self.finish(self.wait(active="summarize")["active_task_id"])
        self.assertEqual(self.wait(complete=True)["workflow"]["status"], "completed")

    def test_dynamic_discovery_and_restart_at_gate(self):
        with patch.dict(SCHEMAS, custom=form("text", text=STRING)):
            (self.root / "custom.key").write_text("scope-custom")
            self.assertIn("custom", {s["id"] for s in self.client.get("/api/services").json()["services"]})
            graph = {
                "nodes": [
                    node("last", "custom", ["summary"]),
                    node("summary", "summarize", ["filter"]),
                    node("filter", "filter", ["b", "a"]),
                    node("a", "search", query="A"),
                    node("b", "search", query="B"),
                ]
            }
            self.send(workflow=graph)
            task = self.wait(active="summarize")["active_task_id"]
            self.assertEqual(len(self.tasks), 4)
            self.assertEqual(len(json.loads(list(self.tasks.values())[2]["text"])), 2)
            self.client.__exit__(None, None, None)
            self.events[task].append(snapshot(task, "Approved"))
            self.client = self.open()
            child = self.wait(active="custom")["active_task_id"]
            self.assertEqual(self.tasks[child]["text"], "Approved")
            self.assertEqual(self.tasks[child]["parent_task_id"], task)
            self.assertEqual(len(self.attempts), 5)

    def test_failure_propagates_without_stopping_independent_work(self):
        self.send(
            workflow={
                "nodes": [
                    node("a", "summarize", text="One"),
                    node("b", "summarize", text="Two"),
                    node("c", "report", ["a", "b"]),
                    node("d", "report", ["c"]),
                ]
            }
        )
        a, b, *_ = self.wait(active="summarize")["workflow"]["nodes"]
        self.events[a["task_id"]].append(snapshot(a["task_id"], "", status="failed"))
        self.until(lambda d: d["workflow"]["nodes"][0]["status"] == "failed")
        self.finish(b["task_id"])
        graph = self.wait(complete=True)["workflow"]
        self.assertEqual(
            [n["status"] for n in graph["nodes"]], ["failed", "completed", "cancelled", "cancelled"]
        )
        self.assertEqual(graph["status"], "failed")
        self.assertEqual(len(self.tasks), 2)
        self.send(409, rerun={"node_id": "c", "payload": {}})

    def test_invalid_graph_never_starts(self):
        a = node("a", "search", query="A")
        for nodes in (
            [],
            [a] * 13,
            [a, a],
            [dict(a, id="a/b")],
            [node("a", "missing")],
            [node("a", "external", text="X")],
            [node("a", "search", parent_task_id="x")],
            [node("a", "report", ["b"]), node("b", "summarize", ["a"])],
            [node("b", "report", ["a"])],
            [a, node("b", "report", ["a", "a"])],
            [a, node("b", "report", ["a"], text="injected")],
            [a, node("b", "search", ["a"], query="B")],
        ):
            self.send(422, workflow={"nodes": nodes})
        self.send(422, workflow={"nodes": [a]}, text="mixed")
        self.assertFalse(self.tasks)

    def test_planned_join_uses_source_spelling_and_actual_parent_results(self):
        (self.root / "model").write_text("private-model-file")
        os.environ["PLANNER_KEY_FILE"] = str(self.root / "model")
        a = node("a", "search", query="Solar Power")
        b = node("b", "search", query="wind")
        request = "Look up solar power and wind concurrently and summarize the results"
        self.plans.append({"workflow": {"nodes": [a, b, node("c", "summarize", ["a", "b"], text="fake")]}})
        self.send(422, text=request)
        self.assertFalse(self.tasks)
        self.plans.append({"workflow": {"nodes": [a, b, node("c", "summarize", ["a", "b"], text="")]}})
        self.send(text=request)
        detail = self.wait(active="summarize")
        first, second, join = detail["workflow"]["nodes"]
        self.assertEqual(first["payload"]["query"], "solar power")
        self.assertEqual(second["payload"]["query"], "wind")
        self.assertNotIn("text", join["payload"])
        self.assertTrue(self.tasks[join["task_id"]]["text"])

    def test_optional_planner_uses_same_guards(self):
        (self.root / "model").write_text("private-model-file")
        os.environ["PLANNER_KEY_FILE"] = str(self.root / "model")
        graph = {
            "workflow": {
                "nodes": [
                    node("a", "search", query="sun"),
                    node("b", "search", query="wind"),
                    node("c", "filter", ["a"]),
                    node("d", "filter", ["b"]),
                    node("e", "summarize", ["c", "d"]),
                    node("f", "report", ["e"]),
                ]
            }
        }
        for bad in (
            node("x", "report", text="invented"),
            node("x", "external", text="sun"),
            node("x", "search", query="invented"),
        ):
            self.plans.append({"workflow": {"nodes": [bad]}})
            self.send(422, text="Try sun in parallel")
        self.plans.append(graph)
        self.send(422, text="Look up sun and wind and let me review first")
        self.assertFalse(self.tasks)
        self.plans.append(graph)
        self.send(
            text="Search for sun and wind in parallel, filter each, summarize together and make a report"
        )
        task = self.wait(active="summarize")["active_task_id"]
        self.assertEqual(len(self.tasks), 5)
        self.finish(task)
        report = self.wait(active="report")["active_task_id"]
        self.assertEqual(self.tasks[report]["text"], "Final")
        self.assertNotIn("UNTRUSTED", str(self.prompts))

    def test_expiry_stops_advancement_and_resume_is_explicit(self):
        self.send(workflow={"nodes": [node("a", "summarize", text="Draft"), node("b", "report", ["a"])]})
        task = self.wait(active="summarize")["active_task_id"]
        with patch("conversations.time.time", return_value=time.time() + 1810):
            self.assertTrue(self.client.get(self.path).json()["expired"])
            self.send(409, text="edit")
            self.finish(task)
            self.client.__exit__(None, None, None)
            self.client = self.open()
            self.assertTrue(self.client.get(self.path).json()["expired"])
            self.assertEqual(len(self.tasks), 1)
            turn = {"turn_id": uid(), "decision": "resume"}
            self.send(**turn)
            self.send(**turn)
            self.send(409, decision="resume")
            self.assertFalse(self.wait(active="report")["expired"])
            self.assertEqual(len(self.tasks), 2)

    def test_conversation_stream_ownership_initial_change_and_recovery(self):
        self.assertEqual(self.client.get(self.path + "/events", headers=self.other).status_code, 404)
        self.assertEqual(
            self.client.get(self.path + "/events", headers={"X-Demo-Session": ""}).status_code, 401
        )
        conversations = app.state.coordinator.conversations
        owner = digest(self.session["X-Demo-Session"])
        stream = conversations.events(owner, self.cid)

        async def read(iterator):
            return json.loads((await asyncio.wait_for(anext(iterator), 1)).removeprefix("data: "))

        portal = self.client.portal
        self.assertEqual(portal.call(read, stream), self.client.get(self.path).json())
        self.send(text=PARALLEL)
        self.wait(active="summarize")
        latest = portal.call(read, stream)
        self.assertEqual(latest, self.client.get(self.path).json())
        portal.call(stream.aclose)
        resumed = conversations.events(owner, self.cid)
        self.assertEqual(portal.call(read, resumed), latest)
        portal.call(resumed.aclose)
        self.assertFalse(conversations.listeners)

    def test_cancel_multiple_roots_then_recompute_join(self):
        self.send(
            workflow={
                "nodes": [
                    node("a", "summarize", text="One"),
                    node("b", "summarize", text="Two"),
                    node("join", "report", ["a", "b"]),
                ]
            }
        )
        initial = self.wait(active="summarize")
        self.until(lambda d: not d["busy"] and len(self.tasks) == 2)
        old = set(self.tasks)
        turn = {"turn_id": uid(), "decision": "cancel_workflow"}
        self.send(**turn)
        self.send(**turn)
        self.until(lambda d: set(self.cancelled) == old)
        self.assertEqual(len(self.cancelled), 2)
        for task in old:
            self.events[task].append(snapshot(task, "Late"))
        self.assertEqual(initial["workflow"]["nodes"][-1]["status"], "pending")
        self.send(rerun={"node_id": "a", "payload": {"text": "New one"}})
        self.finish(self.wait(active="summarize")["active_task_id"])
        self.assertEqual(self.wait(complete=True)["workflow"]["status"], "cancelled")
        self.send(rerun={"node_id": "b", "payload": {"text": "New two"}})
        self.finish(self.wait(active="summarize")["active_task_id"])
        joined = self.wait(active="report")["active_task_id"]
        self.assertEqual(self.tasks[joined]["text"], "Final\n\nFinal")

    def test_partial_result_cannot_release_dependents(self):
        self.send(workflow={"nodes": [node("a", "summarize", text="X"), node("b", "report", ["a"])]})
        task = self.wait(active="summarize")["active_task_id"]
        self.events[task].append(snapshot(task, "Incomplete", partial=True))
        self.assertEqual(self.wait(complete=True)["workflow"]["status"], "failed")
        self.assertEqual(len(self.tasks), 1)
