"""Validate local capabilities and turn user requests into bounded service plans."""

import hashlib
import json
import os
import re
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from jsonschema import Draft202012Validator, SchemaError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

RESERVED = {"parent_task_id", "parent_service", "parent_revision"}


def digest(data: object) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


class Node(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,47}$")
    service: str
    payload: dict
    depends_on: list[str] = Field(default_factory=list, max_length=11)


class Workflow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nodes: list[Node] = Field(min_length=1, max_length=12)


class Rerun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    node_id: str
    payload: dict


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turn_id: UUID
    service: str | None = None
    payload: dict | None = None
    prompt: str | None = Field(default=None, min_length=1, max_length=20000)
    parent_task_id: str | None = None
    content_revision: int | None = Field(default=None, strict=True, ge=1)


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
        raise HTTPException(422, "Check the required fields and allowed values for this service")


class Capability(BaseModel):
    model_config = ConfigDict(strict=True)
    version: Literal["1.0"]
    natural_language: bool
    strategy: Literal["live", "reexecute", "incremental", "postprocess", "clarify", "read_only"]
    streaming: bool
    revisions: bool
    side_effects: Literal["read_only", "external"]
    output: Literal["text", "sources"]


def conversation_descriptor(value):
    try:
        return Capability.model_validate(value).model_dump()
    except ValidationError:
        raise HTTPException(502, "Invalid conversation capability") from None


def source_text(value):
    """Keep JSON for source processors. Give prose workers numbered paragraphs."""
    try:
        sources = json.loads(value)
        if (
            not isinstance(sources, list)
            or not sources
            or not all(
                isinstance(item, dict)
                and all(isinstance(item.get(k), str) for k in ("title", "snippet", "url"))
                for item in sources
            )
        ):
            raise ValueError
        return "\n\n".join(
            f"[{i}] {item['title']}\n{item['snippet']}" for i, item in enumerate(sources, 1)
        )
    except ValueError:
        raise HTTPException(409, "No usable sources to pass on") from None


def capability(item):
    return item.get("conversation") or item.get("service_profile") or {}


def automatic(item):
    options = capability(item)
    return options.get("side_effects") == "read_only" and options.get("strategy") != "clarify"


def check_sources(payload, request, previous=None):
    for key in ("text", "query"):
        if key not in payload:
            continue
        value = payload[key]
        if isinstance(value, str) and value.strip():
            if value in request or (key == "query" and value == (previous or {}).get("query")):
                continue
            if key == "query" and (match := re.search(re.escape(value.strip()), request, re.IGNORECASE)):
                # Preserve the actual source spelling, never send an invented query.
                payload[key] = match[0]
                continue
        raise HTTPException(422, "Use only the supplied source text and queries")


def task(service, **payload):
    return {"service": service, "payload": payload}


REVIEW = {"review": True}


def local_plan(text, previous, *, portable=False):
    """Parse only complete requests. Unknown clauses go to clarification or the optional planner."""
    text = re.sub(r"^please\s+", "", text.strip().rstrip(".!?"), flags=re.IGNORECASE)
    if previous:
        year = re.fullmatch(
            r"(?:only (?:include |show )?)?(?:results )?(?:from|since|after) (\d{4})",
            text,
            re.IGNORECASE,
        )
        if year:
            return [task("search", **(previous | {"published_after": year[1] + "-01-01"}))]
        match = re.fullmatch(
            r"(?:only include results (?:about|with)|filter (?:by|for)) (.+)", text, re.IGNORECASE
        )
        if match:
            return [task("filter", keyword=match[1])]
    # Treat source review as a barrier before any downstream prose step.
    source_review = re.search(r"\breview (?:the )?(?:sources|results)\b", text, re.IGNORECASE)
    if source_review:
        text = re.sub(
            r"(?:,?\s+(?:then )?(?:let me )?)review (?:the )?(?:sources|results)(?: before continuing)?(?:,? then| before)?",
            ", then",
            text,
            flags=re.IGNORECASE,
        ).removesuffix(", then")
        text = re.sub(r"then summarizing\b", "then summarize", text, flags=re.IGNORECASE)
    steps = []
    verbs = "remove duplicates|deduplicate|let me review|review|translate|summarize"
    if portable:
        verbs += "|prepare a report|make a report|send for approval"
    for clause in re.split(
        rf"(?:,\s*(?:then )?|\s+(?:and then|then|and) )(?=(?:{verbs})\b)",
        text,
        flags=re.IGNORECASE,
    ):
        if match := re.fullmatch(
            r"(?:search(?: for)?|find|change (?:the )?query to) (.+)", clause, re.IGNORECASE
        ):
            steps.append(task("search", query=match[1]))
        elif re.fullmatch(r"remove duplicates|deduplicate", clause, re.IGNORECASE):
            steps.append(task("filter"))
        elif re.fullmatch(r"(?:let me )?review(?: the)?(?: sources| results)?", clause, re.IGNORECASE):
            steps.append(REVIEW)
        elif portable and clause.lower() in ("prepare a report", "make a report"):
            steps.append(task("report"))
        elif portable and clause.lower() == "send for approval":
            steps.append(task("review"))
        elif match := re.fullmatch(r"translate(?: (.+?))? (?:into|to) ([\w-]+)", clause, re.IGNORECASE):
            payload = {"language": match[2]}
            if match[1] and match[1].lower() not in {"it", "this", "them", "the sources", "the results"}:
                payload["text"] = match[1]
            steps.append(task("translate", **payload))
        elif match := re.fullmatch(
            r"summarize(?: (?:it|this|them|the results))?(?: in (\d{1,2}) bullets?)?",
            clause,
            re.IGNORECASE,
        ):
            steps.append(task("summarize", bullets=int(match[1] or 3)))
        else:
            return None
    return steps


def validate_steps(steps, catalog, last, request, previous=None):
    if not isinstance(steps, list) or not 1 <= len(steps) <= 6:
        raise HTTPException(422, "Choose up to six steps")
    result = []
    for step in steps:
        if isinstance(step, dict) and set(step) == {"review"} and step["review"] is True:
            if not result or result[-1] == REVIEW:
                raise HTTPException(422, "Review requires a preceding task")
            result.append(REVIEW)
            continue
        if not isinstance(step, dict) or set(step) != {"service", "payload"}:
            raise HTTPException(422, "Unexpected plan step")
        service, payload = step["service"], step["payload"]
        if (
            not isinstance(service, str)
            or service not in catalog
            or not isinstance(payload, dict)
            or RESERVED.intersection(payload)
        ):
            raise HTTPException(422, "Choose a supported read-only service")
        item = catalog[service]
        schema = item["interaction"]["input_schema"]
        use_parent = "text" in schema.get("properties", {}) and "text" not in payload
        if use_parent and not (last or result):
            raise HTTPException(422, "Supply source text or complete a task first")
        if "text" in payload and result:
            raise HTTPException(422, "Supply the original source text")
        check_sources(payload, request, previous)
        check_input(schema, {**payload, "text": "source"} if use_parent else payload)
        result.append({**step, "turn_id": str(uuid4()), "use_parent": use_parent})
    return result


async def plan_turn(coord, state, text, *, workflows=False):
    search, last = state.get("search"), state.get("last")
    if re.fullmatch(r"(?:continue|stop|approve|finish|cancel)[.!]?", text, re.IGNORECASE):
        return [], "Use the explicit review or task controls for that decision."
    if re.match(r"^(?:why|explain|what did|how did)\b", text, re.IGNORECASE):
        trace = [m["service"] for m in state["messages"] if "service" in m]
        if not trace:
            return [], "Start a search or choose a service to begin."
        explanation = "Tasks in order: " + " → ".join(trace) + "."
        if search:
            explanation += f" Search query: {search['query']}."
            if "published_after" in search:
                explanation += f" Results from {search['published_after']} onward."
        if state["review_required"]:
            explanation += " The next steps are paused for your review."
        return [], explanation

    catalog = {s["id"]: s for s in await coord.catalog() if automatic(s)}
    parallel = workflows and re.search(r"\b(?:parallel|concurrently|simultaneously)\b", text, re.IGNORECASE)
    allow_graph = workflows and not state["review_required"] and not re.search(r"\breview\b", text, re.IGNORECASE)
    if parallel and not allow_graph:
        return [], "Review the sources separately before starting parallel work."
    steps = None if parallel else local_plan(text, search, portable=os.getenv("INTERACTIVE_PORTABLE") == "1")
    if steps is None and os.getenv("PLANNER_KEY_FILE"):
        # Never include service results, worker replies, credentials or task identifiers.
        context = {
            "requests": [m["text"][:1000] for m in state["messages"] if m["role"] == "user"][-5:],
            "previous_service": last and last["service"],
            "search": search,
            "review_required": state["review_required"],
        }
        if allow_graph:
            context["workflows_enabled"] = True
        choices = [
            {"id": s["id"], "input_schema": s["interaction"]["input_schema"], **capability(s)}
            for s in catalog.values()
        ]
        plan = await coord.plan(text, choices, context=context)
        if set(plan) == {"reply"} and isinstance(plan["reply"], str):
            return [], plan["reply"][:2000]
        if set(plan) == {"workflow"}:
            if not allow_graph:
                raise HTTPException(422, "A workflow cannot replace a review")
            try:
                graph = Workflow.model_validate(plan["workflow"])
            except ValidationError:
                raise HTTPException(422, "Invalid workflow plan") from None
            for node in graph.nodes:
                # Some planners emit a required schema field as a blank placeholder.
                # Only the coordinator can fill this field from a dependency.
                if node.depends_on and node.payload.get("text") in ("", None):
                    node.payload.pop("text", None)
                check_sources(node.payload, text)
            return graph, None
        if set(plan) == {"steps"}:
            steps = plan["steps"]
    if not steps:
        return [], "Please specify a service and its input. Try “Search for solar energy”."
    result = validate_steps(steps, catalog, last, text, search)
    if re.search(r"\breview\b", text, re.IGNORECASE):
        if re.search(r"\breview (?:the )?(?:sources|results)\b", text, re.IGNORECASE):
            # A single source review must precede prose, even if the model
            # put its marker after translation or omitted it entirely.
            if result.count(REVIEW) == 1:
                result.remove(REVIEW)
            boundary = 0
            for step in result:
                if step == REVIEW or capability(catalog[step["service"]])["output"] != "sources":
                    break
                boundary += 1
            if not boundary:
                return [], "Which sources would you like to review?"
            if result[boundary : boundary + 1] != [REVIEW]:
                result.insert(boundary, REVIEW)
        elif REVIEW not in result:
            return [], "Which results would you like to review before continuing?"
    if state["review_required"]:
        if any(s.get("service") not in {"search", "filter"} for s in result):
            return [], "Refine the sources, or choose Continue or Stop before starting other work."
        if result[0]["service"] == "search" and last["service"] == "filter" and len(result) == 1:
            result.extend(validate_steps([task("filter", **last["payload"])], catalog, last, text))
    return result, None


async def plan_edit(coord, details, allowed, text, *, native_only=False):
    actions = {a["name"]: a for a in details["interaction"]["actions"] if a["name"] in allowed}
    if "message" not in actions:
        raise HTTPException(409, "This task cannot receive messages")
    action, data = "message", {"text": text}
    # Advanced workers have the draft and revision history needed to interpret
    # the entire request. A single proposed action would discard that context.
    if native_only:
        check_input(actions[action]["input_schema"], data)
        return action, data
    edits = {
        name: actions[name]
        for name in ("change_tone", "change_language", "set_length", "update_glossary")
        if name in actions
    }
    # Leave questions, scoped edits, restoration, decisions and the worker's own
    # command syntax intact. Only the user's words and edit schemas reach the model.
    native = re.search(
        r"\b(?:paragraph|opening|introduction|conclusion|section|sentence|heading|preview|previous|original|"
        r"version|revision|v\d+|earlier|board|undo|restore|clarify|finish|approve|cancel|pause|resume|stop|"
        r"continue|review|why|what|how|which|explain|and|then|also|but|while)\b|[?;\n]|[.!]\s"
        r"|^(?:please )?(?:translate|change language to|switch to|keep|prefer|ask me)\b"
        r"|^(?:make (?:it )?|use )?(?:formal|casual|neutral|\d+ bullets?)[.!]?$|^use .+ (?:for|instead of) ",
        text,
        re.IGNORECASE,
    )
    if edits and not native and os.getenv("PLANNER_KEY_FILE"):
        plan = await coord.plan(text, list(edits.values()), editing=True)
        if plan:
            action, data = plan.get("action"), plan.get("input")
            if set(plan) != {"action", "input"} or not isinstance(action, str) or action not in edits:
                raise HTTPException(422, "Use the explicit task controls")
    check_input(actions[action]["input_schema"], data)
    return action, data
