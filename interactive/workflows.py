"""Bounded, read-only task graphs. Only operation IDs and inputs live in the queue."""

import json
import re
from graphlib import CycleError, TopologicalSorter
from uuid import uuid4

from fastapi import HTTPException
from planning import (
    RESERVED,
    Node,
    Submission,
    Workflow,
    automatic,
    check_input,
    source_text,
)


def parallel_search(text):
    match = re.fullmatch(
        r"(?:please )?(?:search(?: for)?|find) (.+?) and (.+?) in parallel,? "
        r"(?:then )?summarize(?: both| them)?(?: in (\d{1,2}) bullets?)?[.!]?",
        text,
        re.IGNORECASE,
    )
    if match and not re.search(r"\breview\b", text, re.IGNORECASE):
        return Workflow(
            nodes=[
                Node(id="first", service="search", payload={"query": match[1]}),
                Node(id="second", service="search", payload={"query": match[2]}),
                Node(
                    id="summary",
                    service="summarize",
                    payload={"bullets": int(match[3] or 3)},
                    depends_on=["first", "second"],
                ),
            ]
        )


async def validate(coord, nodes):
    catalog = {s["id"]: s for s in await coord.catalog() if automatic(s)}
    edges = {n["id"]: n["depends_on"] for n in nodes}
    if len(edges) != len(nodes):
        raise HTTPException(422, "Workflow node IDs must be unique")
    for node in nodes:
        parents, payload = node["depends_on"], node["payload"]
        if set(parents) - edges.keys() or len(parents) != len(set(parents)):
            raise HTTPException(422, "Choose distinct, known dependencies")
        if node["service"] not in catalog or RESERVED.intersection(payload):
            raise HTTPException(422, "Choose a supported read-only service and omit parent fields")
        schema = catalog[node["service"]]["interaction"]["input_schema"]
        if parents:
            fields = schema.get("properties")
            field = fields.get("text") if isinstance(fields, dict) else None
            if "text" in payload or not isinstance(field, dict) or field.get("type") != "string":
                raise HTTPException(422, "Dependencies supply the text input")
            # Check static fields now. Only the real joined text can satisfy its length and pattern.
            schema = {**schema, "properties": {**fields, "text": {"type": "string"}}}
            payload = {**payload, "text": ""}
        check_input(schema, payload)
    try:
        tuple(TopologicalSorter(edges).static_order())
    except CycleError:
        raise HTTPException(422, "Workflow dependencies must be acyclic") from None


def initialize(node):
    node.pop("task_id", None)
    node.pop("ready", None)
    node.update(generation=node.get("generation", 0) + 1, turn_id=str(uuid4()), status="pending")


def public(graph):
    return {
        "status": graph["status"],
        "nodes": [{k: v for k, v in n.items() if k not in {"turn_id", "ready"}} for n in graph["nodes"]],
    }


def descendants(nodes, key):
    affected = {key}
    while more := {n["id"] for n in nodes if affected.intersection(n["depends_on"])} - affected:
        affected.update(more)
    return affected


def invalidate(coord, owner, state, node):
    # A lost publish receipt can leave a task row without a corresponding node link.
    if node["status"] in {"pending", "running"}:
        row = coord.one("SELECT id FROM tasks WHERE owner=? AND turn=?", owner, node["turn_id"])
        if row:
            state.setdefault("cancel", []).append({"task_id": row["id"], "service": node["service"]})
        node["status"] = "cancelled"


async def replace(coord, owner, state, rerun):
    nodes = state["workflow"]["nodes"]
    target = next((n for n in nodes if n["id"] == rerun.node_id), None)
    if not target:
        raise HTTPException(422, "Unknown workflow node")
    if any(n["status"] in {"failed", "cancelled"} and n["id"] in target["depends_on"] for n in nodes):
        raise HTTPException(409, "Rerun the unsuccessful dependency first")
    target["payload"] = rerun.payload
    await validate(coord, nodes)
    affected = descendants(nodes, target["id"])
    state.pop("last", None)
    for node in nodes:
        if node["id"] in affected:
            invalidate(coord, owner, state, node)
            initialize(node)
    refresh(state)


def refresh(state):
    graph = state["workflow"]
    nodes = graph["nodes"]
    # A join may still have an unsuccessful parent outside the rerun branch.
    for node in nodes:
        if node["status"] in {"cancelled", "failed"}:
            affected = descendants(nodes, node["id"])
            for child in nodes:
                if child["id"] in affected and child["status"] == "pending":
                    child["status"] = "cancelled"
    if any(n["status"] in {"pending", "running"} for n in nodes):
        graph["status"] = "running"
    elif any(n["status"] == "failed" for n in nodes):
        graph["status"] = "failed"
    elif any(n["status"] == "cancelled" for n in nodes):
        graph["status"] = "cancelled"
    else:
        graph["status"] = "completed"
    running = [n for n in nodes if n["status"] == "running"]
    active = next((n for n in running if n.get("ready")), None)
    state["active"] = active or next(iter(running), None)
    state["busy"] = bool(state.get("command") or (graph["status"] == "running" and not active))


def ready_nodes(graph):
    done = {n["id"] for n in graph["nodes"] if n["status"] == "completed"}
    return [n for n in graph["nodes"] if n["status"] == "pending" and done.issuperset(n["depends_on"])]


async def submit(coord, owner, graph, node):
    index = {n["id"]: n for n in graph["nodes"]}
    parents = [index[key]["task_id"] for key in node["depends_on"]]
    request = Submission(turn_id=node["turn_id"], service=node["service"], payload=node["payload"])
    if len(parents) == 1:
        # Preserve the v1 worker's single-parent lineage and revision guard.
        request.parent_task_id = parents[0]
    elif parents:
        output = (await coord.describe(node["service"])).get("conversation", {}).get("output")
        parts = []
        for parent in parents:
            service, event = await coord.parent_event(owner, parent, None)
            value = (event.get("result") or {}).get("text")
            if not isinstance(value, str) or not value.strip():
                raise HTTPException(409, "Missing completed text")
            sources = (await coord.describe(service)).get("conversation", {}).get("output") == "sources"
            if output == "sources":
                if not sources:
                    raise HTTPException(422, "Source processing requires source inputs")
                source_text(value)  # Validate before concatenating arrays.
                parts.extend(json.loads(value))
            else:
                parts.append(source_text(value) if sources else value)
        text = json.dumps(parts, ensure_ascii=False) if output == "sources" else "\n\n".join(parts)
        request.payload = {**node["payload"], "text": text}
    return await coord.start(owner, request, planned=True)
