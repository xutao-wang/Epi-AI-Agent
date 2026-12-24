"""Narrow repairs for tool formatting observed on four Bedrock profiles."""
from __future__ import annotations

import re
from types import UnionType
from typing import Any, Union, get_args, get_origin

from pydantic import BaseModel

from epi_agent.protocol import ToolExecutionError
from utils.model_runtime_profiles import ModelRuntimeProfile

KIMI = "moonshotai.kimi-k3.1"
_MODELS = {KIMI, "deepseek.v3.2", "qwen.qwen3-coder-next", "minimax.minimax-m2.5"}


def enabled(profile: ModelRuntimeProfile) -> bool:
    return profile.provider == "bedrock" and profile.bedrock_base_model_id in _MODELS


def enabled_for_call(profile: ModelRuntimeProfile, output_state: dict[str, Any]) -> bool:
    """Use the model that emitted a saved call, even after a replacement."""
    if "open_weight_tool_format" in output_state:
        return output_state["open_weight_tool_format"] is True
    # Older checkpoints recorded the remote model ID, including the
    # optional inference-profile prefix, but not the formatting flag.
    source = output_state.get("served_model_id")
    provider = output_state.get("provider")
    if not source or not provider or (provider, source) == (profile.provider, profile.served_model_id):
        return enabled(profile)
    base = re.sub(r"^(?:us|eu|apac|global)\.", "", source)
    return provider == "bedrock" and base in _MODELS


def normalize(value: Any, schema: Any) -> Any:
    """Follow declared model fields only. Leave free-form data and unions opaque."""
    origin = get_origin(schema)
    if origin in (Union, UnionType):
        types = [t for t in get_args(schema) if t is not type(None)]
        return normalize(value, types[0]) if len(types) == 1 else value
    if origin is list and isinstance(value, list) and get_args(schema):
        return [normalize(item, get_args(schema)[0]) for item in value]
    if not (isinstance(value, dict) and isinstance(schema, type) and issubclass(schema, BaseModel)):
        return value

    result = dict(value)
    for name, field in schema.model_fields.items():
        typo = name + ":"
        if typo in value:
            if name in value:
                raise ToolExecutionError(
                    "INVALID_ARGUMENTS", f"Ambiguous field {name}. Supply the exact field once.",
                    recoverable=True,
                )
            result[name] = result.pop(typo)
        if name not in result:
            continue
        item = result[name]
        # Versions identify artifacts. Never coerce IDs, measurements, filters or code.
        if (name == "version" or name.endswith("_version")) and field.annotation in (int, int | None):
            if isinstance(item, str) and re.fullmatch(r"[1-9][0-9]{0,17}", item):
                result[name] = int(item)
        elif isinstance(item, (dict, list)):
            result[name] = normalize(item, field.annotation)
    return result
