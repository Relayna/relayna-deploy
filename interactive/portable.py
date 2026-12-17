"""Validate portable discovery before exposing forms or opting into automation."""

import re
from typing import Literal

from fastapi import HTTPException
from jsonschema import Draft202012Validator, SchemaError
from planning import RESERVED, conversation_descriptor
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class ServiceProfile(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    version: Literal["1.0"]
    backend: Literal["spooltail", "rabbitmq_redis"]
    mode: Literal["standard", "interactive", "conversational"]
    title: str = Field(min_length=1, max_length=256)
    description: str = Field(max_length=4096)
    input_schema: dict
    side_effects: Literal["read_only", "external"]
    output: Literal["text", "sources"]
    cancellation: bool


def flat(schema):
    # Match the SDK's closed scalar forms. Reject references and executable
    # patterns before passing the schema to a validator, browser or planner.
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return False
    Draft202012Validator.check_schema(schema)
    fields = schema.get("properties", {})
    if (
        set(schema) - {"type", "title", "description", "properties", "required", "additionalProperties"}
        or schema.get("additionalProperties", False) is not False
        or len(fields) > 64
        or set(schema.get("required", [])) - fields.keys()
    ):
        return False
    for name, field in fields.items():
        if not name or name.startswith("$") or not isinstance(field, dict):
            return False
        if field.get("type") not in ("string", "integer", "boolean"):
            return False
        allowed = {"type", "title", "description", "default", "enum"}
        if field["type"] == "string":
            allowed.update(("minLength", "maxLength"))
        if field["type"] == "integer":
            allowed.update(("minimum", "maximum"))
        if set(field) - allowed:
            return False
        if not 1 <= len(field.get("enum", [None])) <= 128:
            return False
        validator = Draft202012Validator(field)
        if any(not validator.is_valid(v) for v in field.get("enum", [])):
            return False
        if "default" in field and not validator.is_valid(field["default"]):
            return False
    return True


def describe_portable(service, caps):
    invalid = HTTPException(409, "Invalid portable service capabilities")
    try:
        profile = ServiceProfile.model_validate(caps.get("service_profile"))
        flags = caps.get("feature_flags")
        interactive = profile.mode != "standard"
        conversational = profile.mode == "conversational"
        if (
            not isinstance(flags, list)
            or not all(isinstance(f, str) for f in flags)
            or not {"relayna.service.v1", "relayna.task_history.v1"} <= set(flags)
            or caps.get("topology_kind") != profile.backend
            or (profile.backend != "spooltail" and any(f.startswith("spooltail.") for f in flags))
            or ("relayna.cancel.v1" in flags) != profile.cancellation
            or ("relayna.interactions.v1" in flags) != interactive
            or ("interaction" in caps) != interactive
            or ("relayna.conversation.v1" in flags) != conversational
            or ("conversation" in caps) != conversational
            or not flat(profile.input_schema)
            or RESERVED.intersection(profile.input_schema.get("properties", {}))
        ):
            raise invalid
        form = profile.model_dump(include={"version", "title", "description", "input_schema"})
        form["actions"] = []
        result = {"id": service, "service_profile": profile.model_dump(), "interaction": form}
        if conversational:
            conversation = conversation_descriptor(caps["conversation"])
            if conversation["output"] != profile.output or conversation["side_effects"] != profile.side_effects:
                raise invalid
            result["conversation"] = conversation
        if interactive:
            descriptor = caps["interaction"]
            if (
                not isinstance(descriptor, dict)
                or any(descriptor.get(k) != form[k] for k in ("version", "title", "input_schema"))
                or not isinstance(descriptor.get("actions"), list)
                or (not conversational and not descriptor["actions"])
                or len(descriptor["actions"]) > 64
            ):
                raise invalid
            names = set()
            for action in descriptor["actions"]:
                if (
                    not isinstance(action, dict)
                    or set(action) - {"name", "title", "description", "input_schema"}
                    or not isinstance(name := action.get("name"), str)
                    or not re.fullmatch(r"[a-z][a-z0-9]*(_[a-z0-9]+)*", name)
                    or len(name) > 64 or name in names or name == "cancel"
                    or not isinstance(action.get("title"), str) or not action["title"]
                    or not isinstance(action.get("description", ""), str)
                    or (name in ("message", "restore") and not conversational)
                    or not flat(action.get("input_schema"))
                ):
                    raise invalid
                names.add(name)
                form["actions"].append(action)
            if conversational and (
                conversation["natural_language"] != ("message" in names)
                or ("restore" in names and not conversation["revisions"])
            ):
                raise invalid
        return result
    except (ValidationError, SchemaError):
        raise invalid from None
