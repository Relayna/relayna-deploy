"""Set up or exercise the disposable interactive Compose project, from inside its network."""

import argparse
import json
import os
import secrets
import time
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4

from smoke import provision_gateway, register_studio, request, require, until_ready

CONTROL = "http://gateway:8081"
GATEWAY = "http://gateway:8080"
STUDIO = "http://studio"
COORDINATOR = "http://coordinator:8080"
RUN = Path("/run")
PRICES = {"translate": 0.02, "summarize": 0.01}
TASK_PRICES = {"search": 0.005, "filter": 0.002}
WORKFLOW_PRICES = {"report": 0.003}
PORTABLE_MODES = {"report": "standard", "review": "interactive"}
INTERACTIONS = "/tasks/{task_id}/interactions"


def portable():
    return os.getenv("INTERACTIVE_PORTABLE") == "1"


def backend(service):
    name = os.getenv(service.upper() + "_BACKEND", "spooltail")
    require(name in ("spooltail", "rabbitmq_redis"), f"supported backend for {service}")
    return name


def prices():
    if portable():
        require(os.getenv("INTERACTIVE_WORKFLOWS") == "1", "portable preview requires workflows")
    if os.getenv("INTERACTIVE_WORKFLOWS") == "1":
        require(os.getenv("INTERACTIVE_CONVERSATION") == "1", "workflows require conversation mode")
        require(os.getenv("INTERACTIVE_WINDOW_SECONDS", "manual") == "manual", "workflows require manual finish")
        return PRICES | TASK_PRICES | WORKFLOW_PRICES | ({"review": 0.001} if portable() else {})
    if os.getenv("INTERACTIVE_CONVERSATION") == "1":
        return PRICES | TASK_PRICES
    return PRICES


def auth_file(service):
    return RUN / f"{service}-auth" / "token"


def key_file(service):
    return RUN / "interactive-keys" / f"{service}.key"


def ensure_file(path, create, mode=0o600):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    except FileExistsError:
        value = path.read_text().strip()
        require(bool(value), f"nonempty {path.name}")
        return value
    with os.fdopen(fd, "w") as output:
        value = create()
        output.write(value + "\n")
        return value


def broker_urls():
    # Each daemon sees only its own read-only config volume. Their UIDs differ
    # from the initializer's, so allow reads inside these two private volumes.
    rabbit = ensure_file(RUN / "rabbit-config/rabbitmq.conf",
                         lambda: "default_user = relayna\ndefault_pass = " + secrets.token_hex(32), 0o444)
    redis = ensure_file(RUN / "redis-config/redis.conf",
                        lambda: "appendonly yes\nrequirepass " + secrets.token_hex(32), 0o444)
    return {"amqp-url": f"amqp://relayna:{rabbit.split()[-1]}@rabbitmq:5672/",
            "redis-url": f"redis://:{redis.split()[-1]}@service-redis:6379/0"}


def initialize():
    services = prices()
    urls = broker_urls() if portable() and os.getenv("PORTABLE_RABBIT_TEST") == "1" else {}
    for service in services:
        path = auth_file(service)
        if portable():
            selected = backend(service)
            if selected == "rabbitmq_redis":
                require(urls, "Rabbit workers require the portable-rabbit test overlay")
            require(ensure_file(path.parent / "backend", lambda: selected) == selected,
                    "use a new project to change backends")
            if selected == "rabbitmq_redis":
                for name, url in urls.items():
                    require(ensure_file(path.parent / name, lambda: url) == url, "matching broker credentials")
        ensure_file(path, lambda: secrets.token_hex(32))


def provision():
    until_ready(CONTROL, "/admin-ui/readyz")
    for service, price in prices().items():
        upstream = f"http://{service}:8080"
        name = f"Relayna interactive {service}"
        mode = PORTABLE_MODES.get(service, "conversational") if portable() else "conversational"
        conversation = os.getenv("INTERACTIVE_CONVERSATION") == "1" and mode == "conversational"
        key = provision_gateway(
            CONTROL, os.environ["RELAYNA_GATEWAY_ADMIN_TOKEN"], upstream, key_file(service),
            registration=service, name=name, credential=auth_file(service).read_text().strip(),
            conversation=conversation,
            endpoint_pricing_rules=[{
                "method": "POST", "path_template": "/tasks" if service not in PRICES else INTERACTIONS,
                "cost_mode": "fixed", "estimated_cost_usd": price,
            }],
        )
        flags = register_studio(
            STUDIO, os.environ["RELAYNA_STUDIO_OPERATOR_TOKEN"], upstream, registration=service, name=name,
        )
        caps = request(GATEWAY, f"/services/{service}/relayna/capabilities", token=key)
        if portable():
            profile = caps["service_profile"]
            require(profile["backend"] == backend(service) == caps["topology_kind"]
                    and profile["mode"] == mode and profile["cancellation"] is True
                    and profile["side_effects"] == "read_only", f"portable configuration on {service}")
            for discovered in (flags, caps["feature_flags"]):
                require({"relayna.service.v1", "relayna.task_history.v1", "relayna.cancel.v1"} <= set(discovered)
                        and ("relayna.interactions.v1" in discovered) == (mode != "standard")
                        and ("relayna.conversation.v1" in discovered) == conversation,
                        f"portable capabilities on {service}")
        if mode != "standard":
            require("relayna.interactions.v1" in flags, f"Studio discovers interactions on {service}")
            require(caps["interaction"]["version"] == "1.0", f"Gateway discovers {service} v1")
        if conversation:
            require("relayna.conversation.v1" in flags and caps["conversation"]["version"] == "1.0",
                    f"Studio and Gateway discover conversation support on {service}")
    for service in prices():
        for other in prices().keys() - {service}:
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
                if events[-1]["meta"].get("conversation", {}).get("partial"):
                    time.sleep(0.5)
                    continue
                require("finish" in events[-1]["meta"]["interaction"]["allowed_actions"], "draft can be finished")
                return events
            if latest == status:
                return events
            require(latest not in {"failed", "cancelled", "completed"}, f"{task_id} reached {latest} before {status}")
        time.sleep(0.5)
    raise RuntimeError(f"Timed out waiting for {task_id} to reach {status}")


def check_pricing(service, task_id, count=1):
    path = "/tasks" if service not in PRICES else INTERACTIONS.format(task_id=task_id)
    key = key_file(service).read_text().strip()
    # The ledger can lag the durable receipt.
    for _ in range(20):
        usage = request(GATEWAY, f"/services/{service}/tasks/{task_id}/usage", token=key)
        require(usage["service"] == service and usage["task_id"] == task_id, "usage belongs to this task")
        rows = [r for r in usage["observations"] if r["http_method"] == "POST" and r["endpoint_path"] == path]
        if len(rows) >= count:
            require(len(rows) == count and all(row["status_code"] == 202
                    and row["estimated_cost_usd"] == prices()[service] for row in rows),
                    f"{count} correctly priced {service} requests")
            return
        time.sleep(0.5)
    raise RuntimeError(f"Missing usage for {task_id}")


def verify():
    headers = {"X-Demo-Session": str(uuid4())}

    def api(path, **kwargs):
        return request(COORDINATOR, "/api" + path, headers=headers, **kwargs)

    catalog = api("/services")["services"]
    require({item["id"] for item in catalog} == set(prices()), "coordinator discovered configured services")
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


def verify_conversation():
    require(os.getenv("INTERACTIVE_CONVERSATION") == "1", "conversation preview enabled")
    require(os.getenv("INTERACTIVE_WINDOW_SECONDS", "manual") == "manual", "manual finish enabled")
    headers = {"X-Demo-Session": str(uuid4())}
    cid = str(uuid4())
    path = "/conversations/" + cid

    def api(route, **kwargs):
        return request(COORDINATOR, "/api" + route, headers=headers, **kwargs)

    def wait(predicate):
        for _ in range(180):
            detail = api(path)
            if predicate(detail):
                return [m for m in detail["messages"] if "task_id" in m]
            time.sleep(0.5)
        raise RuntimeError("Timed out waiting for the conversation")

    api("/conversations", method="POST", payload={"conversation_id": cid})
    turn = {
        "turn_id": str(uuid4()),
        "text": "Search for electric vehicles in Thailand, remove duplicates, let me review the sources, "
                "then translate into Thai and summarize in 3 bullets.",
    }
    for _ in range(2):
        api(path + "/messages", method="POST", payload=turn)
    links = wait(lambda d: d["review_required"])
    require([m["service"] for m in links] == ["search", "filter"], "source review precedes translation")
    for link, count in zip(links, (4, 3), strict=True):
        task_id = link["task_id"]
        events = wait_for_status(api, task_id, "completed")
        require(len(json.loads(events[-1]["result"]["text"])) == count, "expected fixture source count")
        check_pricing(link["service"], task_id)
    api(path + "/messages", method="POST", payload={"turn_id": str(uuid4()), "decision": "continue"})
    for service in ("translate", "summarize"):
        links = wait(lambda d, prefix=service + "~": (d["active_task_id"] or "").startswith(prefix))
        task_id = links[-1]["task_id"]
        draft = wait_for_status(api, task_id, "draft")[-1]
        meta = draft["meta"]["interaction"]
        require(meta["parent_task_id"] == links[-2]["task_id"], "draft uses reviewed chain")
        api(INTERACTIONS.format(task_id=task_id), method="POST", expected=202, payload={
            "interaction_id": str(uuid4()), "action": "finish", "input": {}, "expected_revision": meta["revision"],
        })
        wait_for_status(api, task_id, "completed")
        check_pricing(service, task_id)
    links = wait(lambda d: not d["active_task_id"] and not d["busy"] and not d["review_required"])
    require([m["service"] for m in links] == ["search", "filter", "translate", "summarize"],
            "one task per step after turn retry")
    print("Conversation workflow passed")
    return api, links[-1]["task_id"]


def verify_portable():
    """Run all six services in one session, then cancel a second pending review."""
    require(portable(), "portable preview enabled")
    api, summary = verify_conversation()
    catalog = {item["id"]: item for item in api("/services")["services"]}
    require(catalog.keys() == prices().keys(), "six portable services")
    for name, item in catalog.items():
        profile = item["service_profile"]
        mode = PORTABLE_MODES.get(name, "conversational")
        require(profile["mode"] == mode and profile["backend"] == backend(name)
                and ("conversation" in item) == (mode == "conversational"), f"catalog for {name}")
    require(not catalog["report"]["interaction"]["actions"], "standard report has no actions")

    def child(service, parent, **payload):
        body = {"turn_id": str(uuid4()), "service": service, "payload": payload, "parent_task_id": parent}
        return api("/tasks", method="POST", payload=body, expected=202)["task_id"]

    report = child("report", summary, title="Portable")
    text = wait_for_status(api, report, "completed")[-1]["result"]["text"]
    require(text.startswith("# Portable\n\n") and text.endswith(
        wait_for_status(api, summary, "completed")[-1]["result"]["text"].strip()
    ), "report contains the finished summary")
    check_pricing("report", report)
    review = child("review", report)
    waiting = wait_for_status(api, review, "waiting_for_approval")[-1]
    meta = waiting["meta"]["interaction"]
    require(not waiting.get("result") and "approve" in meta["allowed_actions"]
            and "finish" not in meta["allowed_actions"], "review waits for an explicit decision")
    decision = {"interaction_id": str(uuid4()), "action": "approve", "input": {"approved": True},
                "question_id": meta["question"]["id"], "expected_revision": meta["revision"]}
    api(INTERACTIONS.format(task_id=review), method="POST", payload=decision, expected=202)
    require(wait_for_status(api, review, "completed")[-1]["result"]["text"] == text,
            "approval preserves the report")
    check_pricing("review", review)
    pending = child("review", report)
    wait_for_status(api, pending, "waiting_for_approval")
    api(f"/tasks/{pending}/cancel", method="POST", expected=202)
    wait_for_status(api, pending, "cancelled")
    print("Portable services passed")


def verify_workflows():
    """Submit a two-parent join, then replace one branch on a disposable offline fixture."""
    require(os.getenv("INTERACTIVE_WORKFLOWS") == "1", "workflow preview enabled")
    headers = {"X-Demo-Session": str(uuid4())}
    cid = str(uuid4())
    path = "/api/conversations/" + cid

    def submit(**turn):
        request(COORDINATOR, path + "/messages", method="POST", headers=headers,
                payload={"turn_id": str(uuid4()), **turn})
        deadline = time.monotonic() + 90
        with urlopen(Request(COORDINATOR + path + "/events", headers=headers), timeout=25) as stream:
            for line in stream:
                if time.monotonic() >= deadline:
                    break
                if line.startswith(b"data: "):
                    detail = json.loads(line[6:])
                    graph = detail["workflow"]
                    if graph["status"] != "running":
                        require(graph["status"] == "completed", "workflow completed successfully")
                        return {node["id"]: node for node in graph["nodes"]}
        raise RuntimeError("Workflow stream ended or timed out before completion")

    request(COORDINATOR, "/api/conversations", method="POST", headers=headers, payload={"conversation_id": cid})
    first = submit(workflow={"nodes": [
        {"id": "a", "service": "search", "payload": {"query": "solar"}},
        {"id": "b", "service": "search", "payload": {"query": "wind"}},
        {"id": "join", "service": "report", "payload": {"title": "Energy"}, "depends_on": ["a", "b"]},
    ]})
    second = submit(rerun={"node_id": "a", "payload": {"query": "hydro"}})
    require(first["b"] == second["b"], "unaffected search reused")
    for key in ("a", "join"):
        require(first[key]["task_id"] != second[key]["task_id"] and second[key]["generation"] == 2,
                f"{key} recomputed")
    for nodes, query in ((first, "solar"), (second, "hydro")):
        task = nodes["join"]["task_id"]
        page = request(COORDINATOR, f"/api/tasks/{task}/history", headers=headers)
        text = page["events"][-1]["result"]["text"]
        require(text.startswith("# Energy") and query in text and "wind" in text, "joined fixture results")
        check_pricing("report", task)
    print("Parallel workflow passed")


if __name__ == "__main__":
    commands = {"init": initialize, "provision": provision, "verify": verify,
                "verify-conversation": verify_conversation, "verify-workflows": verify_workflows,
                "verify-portable": verify_portable}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=commands)
    commands[parser.parse_args().command]()
