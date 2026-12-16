import json
import os
import shutil
import subprocess
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

import smoke
from interactive import preview

DEPLOY = Path(__file__).resolve().parents[1]


class InteractiveComposeTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("docker"), "Docker is needed to render Compose")
    def test_preview_keeps_workers_and_credentials_private(self):
        for conversation, workflows in ((False, False), (True, False), (True, True)):
            with self.subTest(conversation=conversation, workflows=workflows):
                self.check_preview(conversation, workflows)

    def check_preview(self, conversation, workflows):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "RELAYNA_", "INTERACTIVE_"))}
        env.update(RELAYNA_DB_PASSWORD="test", RELAYNA_GATEWAY_ADMIN_TOKEN="test",
                   RELAYNA_STUDIO_OPERATOR_TOKEN="test", RELAYNA_COORDINATOR_PORT="22643")
        workers = {"translate", "summarize"}
        if conversation:
            env["INTERACTIVE_CONVERSATION"] = "1"
            workers.update(("search", "filter"))
        env["WORKER_WAKE"] = str(int(workflows))
        if workflows:
            env.update(INTERACTIVE_WORKFLOWS="1", CONVERSATION_IDLE_SECONDS="90")
            workers.add("report")
        spec = json.loads(subprocess.check_output(
            ["docker", "compose", "--env-file", os.devnull, "-f", "compose.yaml",
             "-f", "profiles/interactive.compose.yaml", "--profile", "gateway", "--profile", "studio",
             *(["--profile", "conversation"] if conversation else []),
             *(["--profile", "workflows"] if workflows else []), "config", "--format", "json"], env=env, cwd=DEPLOY, text=True,
        ))
        services = spec["services"]
        self.assertEqual(spec["name"], "relayna-interactive")
        self.assertEqual({s for s, v in services.items() if v.get("ports")}, {"gateway", "studio", "coordinator"})
        for service in services.values():
            for port in service.get("ports", []):
                self.assertEqual(port["host_ip"], "127.0.0.1")
        for name in ("sdk", "spooltail", "gateway", "studio", "studio-backend", "studio-migrate"):
            self.assertTrue(services[name]["image"].endswith(":interactive"))
        self.assertEqual(set(services), workers | {"postgres", "redis", "sdk", "spooltail", "gateway",
                         "studio", "studio-backend", "studio-migrate", "interactive-init", "interactive-provision",
                         "coordinator"} | ({"fixture"} if conversation else set()))
        self.assertEqual(set(spec["volumes"]), {"postgres-data", "spooltail-data", "coordinator-state",
                         "interactive-keys", "translate-auth", "summarize-auth", "filter-auth", "search-auth", "report-auth"}
                         | {w + "-state" for w in workers})
        for name in ("interactive-init", "interactive-provision", "coordinator"):
            self.assertEqual(services[name]["environment"]["INTERACTIVE_CONVERSATION"], str(int(conversation)))
            self.assertEqual(services[name]["environment"]["INTERACTIVE_WORKFLOWS"], str(int(workflows)))
        if workflows:
            self.assertEqual(services["report"]["environment"]["REST_CONFIG"], "/app/rest.json")
            self.assertEqual(services["report"]["depends_on"]["fixture"]["condition"], "service_healthy")
            self.assertEqual(services["coordinator"]["environment"]["CONVERSATION_IDLE_SECONDS"], "90")
        self.assertEqual(services["spooltail"]["environment"]["SPOOLTAIL_WAKE_DEFERRED"], str(int(conversation)))
        if conversation:
            fixture = services["fixture"]
            self.assertIn("fixture:app", fixture["command"])
            self.assertIn("--no-access-log", fixture["command"])
            self.assertFalse(fixture.get("volumes") or fixture.get("environment"))
            self.assertEqual(services["search"]["environment"]["SEARCH_CONFIG"], "/app/search.json")
            self.assertEqual(services["search"]["depends_on"]["fixture"]["condition"], "service_healthy")
            for name in workers:
                self.assertEqual(services[name]["image"], fixture["image"])
        studio = services["studio-backend"]["environment"]
        self.assertEqual(set(studio["RELAYNA_STUDIO_CAPABILITY_REFRESH_ALLOWED_HOSTS"].split(",")),
                         workers | {"sdk", "gateway"})
        self.assertEqual(json.loads(studio["RELAYNA_STUDIO_GATEWAY_SERVICE_MAP"]),
                         {s: s for s in workers | {"reference"}})
        self.assertEqual(services["interactive-init"]["network_mode"], "none")
        setup = services["interactive-provision"]
        self.assertIn("RELAYNA_GATEWAY_ADMIN_TOKEN", setup["environment"])
        for name in workers | {"coordinator"}:
            service = services[name]
            config = service["environment"]
            self.assertFalse({"RELAYNA_GATEWAY_ADMIN_TOKEN", "RELAYNA_STUDIO_OPERATOR_TOKEN",
                              "PLANNER_KEY_FILE", "TRANSLATION_KEY_FILE"} & config.keys())
            mounts = {mount["target"]: mount for mount in service["volumes"]}
            state = mounts[config["INTERACTIVE_STATE_DIR"]]
            self.assertEqual(state["source"], name + "-state")
            self.assertFalse(state.get("read_only", False))
            if name == "coordinator":
                self.assertEqual(config["GATEWAY_URL"], "http://gateway:8080")
                self.assertEqual(config["INTERACTIVE_ORIGIN"], "http://127.0.0.1:22643")
                self.assertEqual(str(service["ports"][0]["published"]), "22643")
                self.assertTrue(mounts[config["INTERACTIVE_STATIC_DIR"]]["read_only"])
                secret = mounts[config["INTERACTIVE_KEYS_DIR"]]
                self.assertEqual(secret["source"], "interactive-keys")
                self.assertEqual(set(mounts), {"/state", "/run/interactive-keys", "/ui"})
                prerequisite = "interactive-provision"
            else:
                self.assertEqual(config["WORKER_WAKE"], str(int(workflows)))
                self.assertEqual(config["INTERACTIVE_SERVICE"], name)
                self.assertEqual(config["SPOOLTAIL_TARGET"], "spooltail:7443")
                self.assertEqual(config["SPOOLTAIL_WS_URL"], "ws://spooltail:7474/ws")
                self.assertEqual(config["INTERACTIVE_WINDOW_SECONDS"], "manual")
                self.assertEqual(set(mounts), {"/state", "/run/interactive-auth"})
                secret = mounts[str(Path(config["INTERACTIVE_AUTH_FILE"]).parent)]
                self.assertEqual(secret["source"], name + "-auth")
                self.assertEqual(setup["depends_on"][name]["condition"], "service_healthy")
                prerequisite = "interactive-init"
            self.assertTrue(secret["read_only"])
            self.assertEqual(service["depends_on"][prerequisite]["condition"], "service_completed_successfully")


class AdminRequestTests(unittest.TestCase):
    def test_retry_only_unavailable_bootstrap_reads(self):
        path = "/admin-ui/admin/projects"
        for method, code, attempts in (("GET", 503, 5), ("POST", 503, 1), ("GET", 403, 1)):
            with self.subTest(method=method, code=code), patch("time.sleep") as sleep, patch(
                "smoke.urlopen", side_effect=[HTTPError(preview.CONTROL, code, "Unavailable", {}, None) for _ in range(attempts)]
            ) as fetch:
                with self.assertRaisesRegex(RuntimeError, f"HTTP {code}"):
                    smoke.request(preview.CONTROL, path, method=method)
                self.assertEqual(fetch.call_count, attempts)
                self.assertEqual(sleep.call_count, attempts - 1)

        response = MagicMock()
        response.status = 200
        response.read.return_value = b""
        with patch("time.sleep"), patch("smoke.urlopen", side_effect=[
            HTTPError(preview.CONTROL, 503, "Unavailable", {}, None), response
        ]) as fetch:
            smoke.request(preview.GATEWAY, "/services/translate/relayna/capabilities")
            self.assertEqual(fetch.call_count, 2)


class InteractiveProvisionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(patch.object(preview, "RUN", self.root))
        self.enterContext(patch.object(preview.secrets, "token_hex", side_effect=["first-test-token", "second-test-token", "third", "fourth", "fifth"]))
        self.enterContext(patch.dict(os.environ, INTERACTIVE_CONVERSATION="0", INTERACTIVE_WORKFLOWS="0", RELAYNA_GATEWAY_ADMIN_TOKEN="admin", RELAYNA_STUDIO_OPERATOR_TOKEN="operator"))
        for service in preview.PRICES:
            preview.auth_file(service).parent.mkdir()
        self.records = {key: [] for key in ("projects", "policy-layers", "services", "keys")}
        self.studio = []
        self.enterContext(patch.object(smoke, "request", self.control))
        self.enterContext(patch.object(preview, "request", self.proxy))

    def control(self, url, path, *, token=None, payload=None, method="GET", expected=200):
        if url == preview.STUDIO:
            self.assertEqual(token, "operator")
            if path.endswith("/refresh"):
                self.assertIn(path.split("/")[3], [s["service_id"] for s in self.studio])
                return {"capabilities": {"feature_flags": ["spooltail.task_history.v1", "relayna.interactions.v1", "relayna.conversation.v1"]}}
            self.assertEqual(path, "/studio/services")
            if method == "GET":
                return {"services": self.studio}
            self.assertEqual(expected, 201)
            self.studio.append(payload)
            return payload
        self.assertEqual(url, preview.CONTROL)
        if path == "/admin-ui/readyz":
            return
        self.assertEqual(token, "admin")
        resource = path.removeprefix("/admin-ui/admin/")
        records = self.records[resource]
        if method == "GET":
            return records
        item = dict(payload, id=str(len(records)))
        if resource == "services":
            item.update(enabled=True, pricing_rules=[], credential_configured=True)
        if resource == "keys":
            item.update(key_prefix=payload["name"].split()[-1], disabled=False, revoked_at=None)
            records.append(item)
            return {"key": item, "raw_key": item["key_prefix"] + "-private"}
        records.append(item)
        return item

    def proxy(self, url, path, *, token, expected=200):
        self.assertEqual(url, preview.GATEWAY)
        service = path.split("/")[2]
        self.assertEqual(expected, 200 if token == service + "-private" else 403)
        return {"interaction": {"version": "1.0"}, "conversation": {"version": "1.0"}}

    def test_repeat_setup_preserves_distinct_upstream_and_virtual_keys(self):
        for _ in range(2):
            preview.initialize()
            preview.provision()
        self.assertEqual([len(rows) for rows in self.records.values()], [2, 2, 2, 2])
        self.assertEqual(len(self.studio), 2)
        self.assertNotEqual(preview.auth_file("translate").read_text(), preview.auth_file("summarize").read_text())
        for service, key, model, layer in zip(self.records["services"], self.records["keys"],
                                              self.studio, self.records["policy-layers"], strict=True):
            name = service["name"]
            self.assertEqual(model["base_url"], f"http://{name}:8080")
            self.assertEqual(service["upstream_base_url"], model["base_url"])
            self.assertEqual(model["auth_mode"], "internal_network")
            self.assertEqual(service["route_pattern"], f"/services/{name}/*")
            self.assertEqual(service["credential"], preview.auth_file(name).read_text().strip())
            self.assertEqual(service["endpoint_pricing_rules"], [{
                "method": "POST", "path_template": "/tasks/{task_id}/interactions",
                "cost_mode": "fixed", "estimated_cost_usd": {"translate": 0.02, "summarize": 0.01}[name],
            }])
            self.assertEqual(key["service_names"], [name])
            self.assertEqual(key["policy"]["allowed_services"], [name])
            self.assertEqual(key["policy"], layer["policy"])
            self.assertEqual(key["project_id"], service["project_id"])
            self.assertEqual(preview.key_file(name).read_text().strip(), name + "-private")
            for path in (preview.auth_file(name), preview.key_file(name)):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_conversation_registrations_are_scoped_priced_and_repeatable(self):
        os.environ["INTERACTIVE_CONVERSATION"] = "1"
        for service in preview.TASK_PRICES:
            preview.auth_file(service).parent.mkdir()
        for _ in range(2):
            preview.initialize()
            preview.provision()
        self.assertEqual([len(rows) for rows in self.records.values()], [4] * 4)
        self.assertEqual(len({s["credential"] for s in self.records["services"]}), 4)
        for service, key in zip(self.records["services"], self.records["keys"], strict=True):
            name = service["name"]
            self.assertEqual(key["service_names"], [name])
            self.assertEqual(key["policy"]["allowed_services"], [name])
            self.assertEqual(service["access"], {"relayna_tasks": True, "relayna_conversation": True})
            if name in preview.TASK_PRICES:
                self.assertEqual(service["endpoint_pricing_rules"], [{
                    "method": "POST", "path_template": "/tasks", "cost_mode": "fixed",
                    "estimated_cost_usd": {"search": 0.005, "filter": 0.002}[name],
                }])
        self.records["services"][0]["access"].pop("relayna_conversation")
        with self.assertRaisesRegex(RuntimeError, "registration"):
            preview.provision()

    def test_workflow_registration(self):
        os.environ.update(INTERACTIVE_CONVERSATION="1", INTERACTIVE_WORKFLOWS="1")
        for service in preview.TASK_PRICES | preview.WORKFLOW_PRICES:
            preview.auth_file(service).parent.mkdir()
        for _ in range(2):
            preview.initialize()
            preview.provision()
        self.assertEqual([len(rows) for rows in self.records.values()], [5] * 4)
        self.assertEqual(self.records["keys"][-1]["service_names"], ["report"])
        self.assertEqual(self.records["services"][-1]["endpoint_pricing_rules"], [{
            "method": "POST", "path_template": "/tasks", "cost_mode": "fixed", "estimated_cost_usd": 0.003,
        }])

    def test_workflow_smoke_reads_full_sse_snapshots(self):
        os.environ.update(INTERACTIVE_CONVERSATION="1", INTERACTIVE_WORKFLOWS="1")
        def events(generation):
            nodes = [
                {"id": name, "task_id": f"{name}~{generation}", "generation": generation}
                for name in ("a", "join")
            ] + [{"id": "b", "task_id": "b~1", "generation": 1}]
            body = json.dumps({"workflow": {"status": "completed", "nodes": nodes}})
            return BytesIO(b': keepalive\n\ndata: {"workflow":{"status":"running"}}\n\n' +
                           f"data: {body}\n\n".encode())

        results = [{"events": [{"result": {"text": f"# Energy\n{q} and wind"}}]} for q in ("solar", "hydro")]
        with patch.object(preview, "request", side_effect=[{}, {}, {}, *results]) as api, patch.object(
            preview, "urlopen", side_effect=[events(1), events(2)]
        ) as streams, patch.object(preview, "check_pricing") as pricing:
            preview.verify_workflows()
            self.assertEqual(pricing.call_count, 2)
            session = api.call_args_list[0].kwargs["headers"]["X-Demo-Session"]
            for args in streams.call_args_list:
                self.assertEqual(args.args[0].get_header("X-demo-session"), session)
                self.assertTrue(args.args[0].full_url.endswith("/events"))

    def test_rejects_drift_without_reissuing_keys(self):
        preview.initialize()
        preview.provision()
        service = self.records["services"][0]
        service["credential_configured"] = False
        with self.assertRaisesRegex(RuntimeError, "registration"):
            preview.provision()
        service["credential_configured"] = True
        service["endpoint_pricing_rules"][0]["estimated_cost_usd"] = 10
        with self.assertRaisesRegex(RuntimeError, "pricing"):
            preview.provision()
        service["endpoint_pricing_rules"][0]["estimated_cost_usd"] = preview.PRICES[service["name"]]
        self.records["keys"][0]["service_names"].append("other")
        with self.assertRaisesRegex(RuntimeError, "scope"):
            preview.provision()
        self.assertEqual(len(self.records["keys"]), 2)

    def test_reference_defaults_still_register_only_the_echo_service(self):
        key = smoke.provision_gateway(preview.CONTROL, "admin", "http://sdk:8080", self.root / "reference.key")
        smoke.register_studio(preview.STUDIO, "operator", "http://sdk:8080")
        self.assertEqual(key, "reference-private")
        self.assertEqual(self.studio[0]["service_id"], "reference")
        self.assertEqual(self.records["keys"][0]["service_names"], ["reference"])
        self.assertNotIn("endpoint_pricing_rules", self.records["services"][0])
        self.assertEqual(self.records["services"][0]["access"], {"relayna_tasks": True})

    def test_usage_check_waits_for_the_exact_priced_interaction(self):
        preview.initialize()
        preview.provision()
        task_id = "translate~sample"
        row = {"http_method": "POST", "endpoint_path": f"/tasks/{task_id}/interactions",
               "status_code": 202, "estimated_cost_usd": 0.02}
        usage = {"service": "translate", "task_id": task_id, "observations": [row]}
        with patch.object(preview, "request", side_effect=[dict(usage, observations=[]), usage]), patch("time.sleep"):
            preview.check_pricing("translate", task_id)
        both = dict(usage, observations=[row, row])
        with patch.object(preview, "request", side_effect=[usage, both]), patch("time.sleep"):
            preview.check_pricing("translate", task_id, 2)
        row["estimated_cost_usd"] = 0.01
        with patch.object(preview, "request", return_value=usage), self.assertRaisesRegex(RuntimeError, "priced"):
            preview.check_pricing("translate", task_id)

    def test_wait_for_draft_skips_initial_running_and_requires_finish(self):
        ready = {"status": "running", "result": {"text": "Bonjour"},
                 "meta": {"interaction": {"allowed_actions": ["finish"]}}}
        pages = [{"events": [{"status": "running"}]}, {"events": [ready]}]
        with patch("time.sleep"):
            self.assertEqual(preview.wait_for_status(lambda _: pages.pop(0), "sample", "draft"), [ready])

    def test_received_decision_can_still_be_rejected(self):
        def history(path):
            return {"events": [
                {"status": "feedback", "meta": {"interaction": {"disposition": "rejected"}}},
                {"status": "waiting_for_input"},
            ]}

        with self.assertRaisesRegex(RuntimeError, "Worker rejected"):
            preview.wait_for_status(history, "translate~sample", "completed")
