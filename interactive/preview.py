"""Set up or exercise the disposable interactive Compose project, from inside its network."""

import argparse
import os
from pathlib import Path
import secrets
import time
from uuid import uuid4

from smoke import provision_gateway, register_studio, request, require, until_ready

CONTROL = "http://gateway:8081"
GATEWAY = "http://gateway:8080"
STUDIO = "http://studio"
COORDINATOR = "http://coordinator:8080"
RUN = Path("/run")
PRICES = {"translate": 0.02, "summarize": 0.01}
INTERACTIONS = "/tasks/{task_id}/interactions"


def auth_file(service):
    return RUN / f"{service}-auth" / "token"


def key_file(service):
    return RUN / "interactive-keys" / f"{service}.key"


def initialize():
    # The image seeds each new Docker volume with a private directory owned by our UID.
    for service in PRICES:
        path = auth_file(service)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            require(bool(path.read_text().strip()), f"nonempty {service} credential")
        else:
            with os.fdopen(fd, "w") as output:
                output.write(secrets.token_hex(32) + "\n")


def provision():
    until_ready(CONTROL, "/admin-ui/readyz")
    for service, price in PRICES.items():
        upstream = f"http://{service}:8080"
        name = f"Relayna interactive {service}"
        key = provision_gateway(
            CONTROL, os.environ["RELAYNA_GATEWAY_ADMIN_TOKEN"], upstream, key_file(service),
            registration=service, name=name, credential=auth_file(service).read_text().strip(),
            endpoint_pricing_rules=[{
                "method": "POST", "path_template": INTERACTIONS, "cost_mode": "fixed", "estimated_cost_usd": price,
            }],
        )
        flags = register_studio(
            STUDIO, os.environ["RELAYNA_STUDIO_OPERATOR_TOKEN"], upstream, registration=service, name=name,
        )
        require("relayna.interactions.v1" in flags, f"Studio discovers interactions on {service}")
        caps = request(GATEWAY, f"/services/{service}/relayna/capabilities", token=key)
        require(caps["interaction"]["version"] == "1.0", f"Gateway discovers {service} v1")
    for service in PRICES:
        for other in PRICES.keys() - {service}:
            request(GATEWAY, f"/services/{other}/relayna/capabilities", token=key_file(service).read_text().strip(),
                    expected=403)
    print("Registered interactive services and checked key isolation")


def wait_for_status(api, task_id, status):
    policy = os.getenv("INTERACTIVE_WINDOW_SECONDS", "manual").strip().lower()
    deadline = time.monotonic() + 90 + (0 if policy == "manual" else float(policy))
    while time.monotonic() < deadline:
        events = api(f"/tasks/{task_id}/history")["events"]
        if events:
            if any(e["status"] == "feedback" and e["meta"]["interaction"]["disposition"] == "rejected"
                   for e in events):
                raise RuntimeError(f"Worker rejected the decision for {task_id}")
            latest = events[-1]["status"]
            if status == "draft" and latest == "running" and (events[-1].get("result") or {}).get("text"):
                require("finish" in events[-1]["meta"]["interaction"]["allowed_actions"], "draft can be finished")
                return events
            if latest == status:
                return events
            require(latest not in {"failed", "cancelled", "completed"}, f"{task_id} reached {latest} before {status}")
        time.sleep(0.5)
    raise RuntimeError(f"Timed out waiting for {task_id} to reach {status}")


def check_pricing(service, task_id, count=1):
    path = INTERACTIONS.format(task_id=task_id)
    key = key_file(service).read_text().strip()
    # The ledger can lag the durable receipt.
    for _ in range(20):
        usage = request(GATEWAY, f"/services/{service}/tasks/{task_id}/usage", token=key)
        require(usage["service"] == service and usage["task_id"] == task_id, "usage belongs to this task")
        rows = [r for r in usage["observations"] if r["http_method"] == "POST" and r["endpoint_path"] == path]
        if len(rows) >= count:
            require(len(rows) == count and all(row["status_code"] == 202
                    and row["estimated_cost_usd"] == PRICES[service] for row in rows),
                    f"{count} correctly priced {service} interactions")
            return
        time.sleep(0.5)
    raise RuntimeError(f"Missing interaction usage for {task_id}")


def verify():
    headers = {"X-Demo-Session": str(uuid4())}

    def api(path, **kwargs):
        return request(COORDINATOR, "/api" + path, headers=headers, **kwargs)

    catalog = api("/services")["services"]
    require({item["id"] for item in catalog} == set(PRICES), "coordinator discovered both services")
    parent = None
    parent_revision = None
    for service, payload, waiting, action in (
        ("translate", {"text": "Hello world. The bank is open.", "language": "French", "ask": True},
         "waiting_for_input", "answer"),
        ("summarize", {"bullets": 1, "approval": True}, "waiting_for_approval", "approve"),
    ):
        body = {"turn_id": str(uuid4()), "service": service, "payload": payload, "parent_task_id": parent}
        task_id = api("/tasks", method="POST", payload=body, expected=202)["task_id"]
        print(f"Submitted {task_id}")
        events = wait_for_status(api, task_id, waiting)
        meta = events[-1]["meta"]["interaction"]
        question = meta["question"]
        command = {
            "interaction_id": str(uuid4()), "action": action,
            "input": {"answer": question["choices"][0]} if action == "answer" else {"approved": True},
            "question_id": question["id"], "expected_revision": meta["revision"],
        }
        path = INTERACTIONS.format(task_id=task_id)
        commands = [command]
        manual = os.getenv("INTERACTIVE_WINDOW_SECONDS", "manual").strip().lower() == "manual"
        draft = None
        for index in range(2 if manual and service == "translate" else 1):
            if index:
                events = wait_for_status(api, task_id, "draft")
                draft = events[-1]["result"]["text"]
                revision = events[-1]["meta"]["interaction"]["revision"]
                commands.append({"interaction_id": str(uuid4()), "action": "finish",
                                 "input": {}, "expected_revision": revision})
            command = commands[index]
            receipt = api(path, method="POST", payload=command, expected=202)
            require(receipt["task_id"] == task_id and receipt["interaction_id"] == command["interaction_id"]
                    and receipt["status"] == "received" and type(receipt["offset"]) is int, "durable receipt")
            require(api(path, method="POST", payload=command, expected=202) == receipt, "same receipt on retry")
        events = wait_for_status(api, task_id, "completed")
        result = events[-1]["result"]["text"]
        require(bool(result) and (draft is None or draft == result), f"{service} completed with expected text")
        feedback = [e for e in events if e["status"] == "feedback"]
        require(len(feedback) == len(commands), "one feedback event per decision")
        for event, command in zip(feedback, commands, strict=True):
            decision = event["meta"]["interaction"]
            require(decision["interaction_id"] == command["interaction_id"]
                    and decision["action"] == command["action"] and decision["disposition"] == "applied"
                    and decision["revision"] == command["expected_revision"] + 1, "worker applied the decision once")
        terminal = events[-1]["meta"]["interaction"]
        if parent:
            require(task_id != parent and terminal["parent_task_id"] == parent
                    and terminal["parent_service"] == "translate" and terminal["parent_revision"] == parent_revision,
                    "summary refers to the completed translation revision")
        detail = request(STUDIO, f"/studio/tasks/{service}/{task_id}", token=os.environ["RELAYNA_STUDIO_OPERATOR_TOKEN"])
        require(detail["latest_status"]["event"]["event_id"] == events[-1]["event_id"]
                and {e["event_id"] for e in feedback} <= {e["event_id"] for e in detail["history"]["events"]},
                "Studio sees the feedback and terminal events")
        check_pricing(service, task_id, len(commands))
        parent = task_id
        parent_revision = terminal["revision"]
    print("Interactive workflow passed")


if __name__ == "__main__":
    commands = {"init": initialize, "provision": provision, "verify": verify}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=commands)
    commands[parser.parse_args().command]()
