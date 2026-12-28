from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any, get_args

from pydantic import ValidationError
from pydantic_core import ErrorType

from epi_agent.protocol import (
    AgentTool,
    ToolContext,
    ToolExecutionError,
    ToolResult,
    ToolSpec,
)


_PYDANTIC_ERROR_TYPES = frozenset(get_args(ErrorType))
_SAFE_FIELD_SCHEMA_KEYS = frozenset(
    {
        "const",
        "enum",
        "exclusiveMaximum",
        "exclusiveMinimum",
        "maxItems",
        "maxLength",
        "maximum",
        "minItems",
        "minLength",
        "minimum",
        "multipleOf",
        "type",
    }
)


def _resolve_schema_node(
    root: dict[str, Any], node: Any
) -> dict[str, Any]:
    while isinstance(node, dict):
        reference = node.get("$ref")
        if not isinstance(reference, str) or not reference.startswith("#/$defs/"):
            return node
        node = dict(root.get("$defs") or {}).get(reference.removeprefix("#/$defs/"))
    return {}


def _safe_error_location(
    schema: dict[str, Any], location: list[Any]
) -> tuple[list[str | int], dict[str, Any]]:
    node: Any = schema
    safe_location: list[str | int] = []
    for part in location:
        node = _resolve_schema_node(schema, node)
        properties = node.get("properties")
        if (
            isinstance(part, str)
            and isinstance(properties, dict)
            and part in properties
        ):
            safe_location.append(part)
            node = properties[part]
            continue
        items = node.get("items")
        if isinstance(part, int) and isinstance(items, dict):
            safe_location.append(part)
            node = items
            continue
        safe_location.append("<arguments>")
        additional = node.get("additionalProperties")
        node = additional if isinstance(additional, dict) else {}
    return safe_location or ["<arguments>"], _resolve_schema_node(schema, node)


def _safe_field_constraints(
    root: dict[str, Any], node: dict[str, Any]
) -> dict[str, Any]:
    expected = {k: v for k, v in node.items() if k in _SAFE_FIELD_SCHEMA_KEYS}
    # Pydantic wraps optional choices in anyOf. Only list choices if every
    # branch has a finite set of values, including explicit null.
    choices = []
    for branch in node.get("anyOf", ()):
        option = _resolve_schema_node(root, branch)
        if "enum" in option:
            choices.extend(option["enum"])
        elif "const" in option:
            choices.append(option["const"])
        elif option.get("type") == "null":
            choices.append(None)
        else:
            return expected
    if choices:
        expected["enum"] = choices
    return expected


def _safe_expected_schema(
    root: dict[str, Any], node: dict[str, Any]
) -> dict[str, Any]:
    """Summarize the field already resolved by _safe_error_location."""
    expected = _safe_field_constraints(root, node)

    properties = node.get("properties")
    if isinstance(properties, dict):
        declared_properties = {}
        for name, property_schema in properties.items():
            if not isinstance(name, str) or not isinstance(property_schema, dict):
                continue
            resolved = _resolve_schema_node(root, property_schema)
            property_expected = _safe_field_constraints(root, resolved)
            if property_expected:
                declared_properties[name] = property_expected
        if declared_properties:
            expected["properties"] = declared_properties

        required = node.get("required")
        if isinstance(required, list):
            declared_required = [
                name
                for name in required
                if isinstance(name, str) and name in properties
            ]
            if declared_required:
                expected["required"] = declared_required

    if isinstance(node.get("additionalProperties"), bool):
        expected["additionalProperties"] = node["additionalProperties"]

    return expected


def json_syntax_diagnostic(raw: str) -> dict[str, Any]:
    """Report parser coordinates only. Never pass decoded data to a tool."""
    try:
        json.loads(raw)
    except json.JSONDecodeError as exc:
        return {"json_syntax": {"line": exc.lineno, "column": exc.colno, "reason": exc.msg}}
    except (ValueError, RecursionError):
        # Parser limits have no reliable location.
        pass
    return {}


class ToolRegistry:
    def __init__(self, tools: Iterable[AgentTool] = ()) -> None:
        self._tools: dict[str, AgentTool] = {}
        self._aliases: dict[str, AgentTool] = {}
        for tool in tools:
            self.register(tool)

    def register(self, tool: AgentTool) -> None:
        names = (tool.spec.name, *tool.spec.aliases)
        for name in names:
            if name in self._tools or name in self._aliases or names.count(name) > 1:
                raise ValueError(f"Duplicate tool name: {name}")
        self._aliases.update(dict.fromkeys(tool.spec.aliases, tool))
        self._tools[tool.spec.name] = tool

    def tools(self) -> tuple[AgentTool, ...]:
        return tuple(self._tools.values())

    def invoke(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        context: ToolContext,
        from_model: bool = False,
    ) -> ToolResult:
        tool = self._require_tool(name)
        # Only direct historical replays can use retired aliases and schemas.
        if from_model and name != tool.spec.name:
            raise ToolExecutionError(
                "UNKNOWN_TOOL", f"Use {tool.spec.name} with its advertised arguments.", recoverable=True
            )
        model = tool.spec.args_model if from_model else tool.spec.input_model(arguments)
        try:
            validated = model.model_validate(arguments, context=context)
        except ValidationError as error:
            schema = model.model_json_schema()
            issues = []
            for item in error.errors(
                include_url=True,
                include_context=False,
                include_input=True,
            )[:50]:
                location = list(item.get("loc") or [])
                safe_location, field_schema = _safe_error_location(
                    schema, location
                )
                error_type = str(item.get("type") or "")
                error_url = str(item.get("url") or "")
                safe_type = (
                    error_type
                    if error_type in _PYDANTIC_ERROR_TYPES
                    and error_url.startswith("https://errors.pydantic.dev/")
                    else "validation_error"
                )
                issue: dict[str, Any] = {
                    "loc": safe_location,
                    "msg": "Input does not match the tool schema.",
                    "type": safe_type,
                }
                if safe_type != "validation_error":
                    expected = _safe_expected_schema(schema, field_schema)
                    if expected:
                        issue["expected"] = expected
                    kind = expected.get("type")
                    raw = item.get("input")
                    if kind in ("object", "array") and isinstance(raw, str):
                        issue["repair"] = (
                            f"Supply a JSON {kind} directly. Remove the outer string "
                            "quotes and fix any syntax error inside the field."
                        )
                        issue.update(json_syntax_diagnostic(raw))
                issues.append(issue)
            raise ToolExecutionError(
                "INVALID_ARGUMENTS",
                f"Invalid arguments for tool {name}.",
                recoverable=True,
                details={"issues": issues},
            ) from error

        return tool.invoke(validated.model_dump(), context)

    def spec(self, name: str) -> ToolSpec:
        return self._require_tool(name).spec

    def model_schemas(
        self,
        *,
        inline_local_references: bool = False,
    ) -> list[dict[str, Any]]:
        return [
            tool.spec.model_schema(
                inline_local_references=inline_local_references,
            )
            for tool in self._tools.values()
        ]

    def _require_tool(self, name: str) -> AgentTool:
        tool = self._tools.get(name) or self._aliases.get(name)
        if tool is None:
            raise ToolExecutionError(
                "UNKNOWN_TOOL",
                f"Unknown tool: {name}",
                recoverable=True,
            )
        return tool
