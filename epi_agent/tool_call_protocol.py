from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Any
from uuid import UUID

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from epi_agent.protocol import ToolExecutionError


TOOL_ARGUMENT_REPAIR_REQUIRED_CODE = "TOOL_ARGUMENT_REPAIR_REQUIRED"
TOOL_ARGUMENT_REPAIR_EXHAUSTED_CODE = "TOOL_ARGUMENT_REPAIR_EXHAUSTED"
REPEATED_TOOL_CALL_REJECTED_CODE = "REPEATED_TOOL_CALL_REJECTED"
INTERNAL_TOOL_ERROR_CODE = "INTERNAL_TOOL_ERROR"
INTERNAL_TOOL_ERROR_MESSAGE = (
    "A tool failed unexpectedly. This request was stopped, but you can "
    "continue the conversation."
)


def _model_error_details(details: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in details.items() if key != "partial_output_text"}


def tool_error_content(error: ToolExecutionError) -> str:
    error_payload: dict[str, Any] = {
        "code": error.code,
        "message": str(error),
        "recoverable": error.recoverable,
    }
    if error.details is not None:
        error_payload["details"] = _model_error_details(error.details)
    return json.dumps({"error": error_payload}, sort_keys=True)


def _historical_analysis_failure_details(details: dict[str, Any]) -> dict[str, Any]:
    safe_details = {
        key: details[key]
        for key in ("execution_started", "executed")
        if isinstance(details.get(key), bool)
    }
    category = details.get("category")
    if category in (
        "invalid_output", "retryable_code", "unsupported_runtime", "infrastructure", "timeout",
    ):
        safe_details["category"] = category

    reference = details.get("failed_analysis_run")
    if isinstance(reference, dict) and reference.get("kind") == "analysis_run":
        artifact_id = reference.get("id")
        version = reference.get("version")
        if (
            isinstance(artifact_id, str) and len(artifact_id) == 36
            and type(version) is int and version > 0
        ):
            try:
                identity = UUID(artifact_id)
            except ValueError:
                pass
            else:
                safe_details["failed_analysis_run"] = {
                    "id": str(identity), "kind": "analysis_run", "version": version,
                }
    return safe_details


def _message_json(message: BaseMessage) -> dict[str, Any]:
    if not isinstance(message.content, str):
        return {}
    try:
        payload = json.loads(message.content)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def pending_argument_repair(messages: Sequence[BaseMessage]) -> tuple[int, set[str]]:
    """Locate the latest rejected argument batch in the current user turn."""
    start = len(messages)
    tools: set[str] = set()
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if isinstance(message, ToolMessage):
            if message.status != "error":
                continue
            error = _message_json(message).get("error")
            if isinstance(error, dict) and error.get("code") == "INVALID_ARGUMENTS":
                start = index
                if message.name:
                    tools.add(message.name)
        elif start < len(messages) or isinstance(message, HumanMessage):
            break
        elif isinstance(message, SystemMessage):
            payload = _message_json(message)
            if payload.get("code") == TOOL_ARGUMENT_REPAIR_REQUIRED_CODE:
                return index, {
                    call["name"] for call in payload.get("invalid_calls") or []
                    if isinstance(call, dict) and isinstance(call.get("name"), str) and call["name"]
                }
    return start, tools


def _sanitize_tool_error(
    message: BaseMessage, *, historical: bool, historical_repair: bool, expired: bool,
    text_only: bool,
) -> tuple[BaseMessage, bool]:
    """Separate sensitive output redaction from expiry of one-time instructions."""
    if not isinstance(message, ToolMessage) or message.status != "error":
        return message, False
    payload = _message_json(message)
    error = payload.get("error")
    if not isinstance(error, dict):
        return message, False
    details = error.get("details")
    if not isinstance(details, dict):
        details = {}
    has_partial_output = "partial_output_text" in details
    historical_analysis = historical and (has_partial_output or "failed_analysis_run" in details)
    if historical_analysis:
        error["message"] = "A prior Python run failed without producing an approved result."
        error["details"] = _historical_analysis_failure_details(details)
    elif historical_repair:
        error["message"] = "A tool call failed during an earlier repair attempt."
        error.pop("details", None)
    elif has_partial_output:
        error["details"] = _model_error_details(details)
    elif expired and error.get("code") in ("INVALID_ARGUMENTS", TOOL_ARGUMENT_REPAIR_EXHAUSTED_CODE):
        error.pop("details", None)
    elif text_only and "instruction" in details:
        for key in ("instruction", "repair_required", "repair_attempts_remaining"):
            details.pop(key, None)
    elif (
        error.get("code") == REPEATED_TOOL_CALL_REJECTED_CODE
        and (historical or not error.get("recoverable"))
        and "instruction" in details
    ):
        # Older checkpoints also carried the final-response instruction inline.
        details.pop("instruction")
    else:
        return message, False
    sanitized = message.model_copy(update={"content": json.dumps(payload, sort_keys=True)})
    return sanitized, historical_analysis or historical_repair or has_partial_output


def _historical_assistant_replay(
    message: AIMessage, published_assistant_texts: set[str],
) -> dict[str, Any]:
    # Providers can retain a second copy of arguments in content blocks and
    # additional_kwargs. The parsed calls carry the names and IDs used by tools.
    displayed_text = str(message.text)
    return {
        "content": displayed_text if displayed_text.strip() in published_assistant_texts else [],
        "additional_kwargs": {},
        "tool_calls": [
            {"name": call["name"], "id": call.get("id"), "type": "tool_call", "args": {}}
            for call in message.tool_calls
        ],
        "invalid_tool_calls": [
            {
                "name": call.get("name"), "id": call.get("id"), "type": "invalid_tool_call",
                "args": "{}", "error": None,
            }
            for call in message.invalid_tool_calls
        ],
    }


def sanitize_tool_error_history(
    messages: Sequence[BaseMessage], *, published_assistant_texts: set[str],
    argument_repair_pending: bool = False, text_only: bool = False,
) -> list[BaseMessage]:
    """Keep current repair feedback and prepare safe replay of prior turns."""
    # This history precedes insertion of any synthetic model-context messages.
    latest_user_index = next(
        (
            index for index in range(len(messages) - 1, -1, -1)
            if isinstance(messages[index], HumanMessage)
        ),
        -1,
    )
    sanitized_messages: list[BaseMessage] = []
    active_from = (
        pending_argument_repair(messages)[0] if argument_repair_pending and not text_only else len(messages)
    )
    failed_turn = False
    replay_required = False
    for index, message in enumerate(messages):
        historical = index < latest_user_index
        sanitized, sensitive = _sanitize_tool_error(
            message, historical=historical, historical_repair=historical and failed_turn,
            expired=index < active_from, text_only=text_only,
        )
        if sensitive:
            failed_turn = True
            replay_required = True
        elif isinstance(message, HumanMessage):
            failed_turn = False
        elif isinstance(message, SystemMessage) and index < active_from:
            payload = _message_json(message)
            if payload.get("code") == TOOL_ARGUMENT_REPAIR_REQUIRED_CODE:
                summary = {"message": "An earlier tool call had malformed arguments."}
                if not historical:
                    summary["invalid_calls"] = payload.get("invalid_calls", [])
                sanitized = message.model_copy(update={"content": json.dumps(summary, sort_keys=True)})
            elif text_only and payload.get("code") == "WORK_INCOMPLETE" and "instruction" in payload:
                payload.pop("instruction")
                sanitized = message.model_copy(update={"content": json.dumps(payload, sort_keys=True)})
        elif isinstance(message, AIMessage) and replay_required:
            updates: dict[str, Any] = {}
            if failed_turn and historical:
                updates.update(_historical_assistant_replay(message, published_assistant_texts))
            elif (
                failed_turn
                and message.content
                and str(message.text).strip() not in published_assistant_texts
            ):
                # An unpublished intermediate reply may already have echoed the failed output.
                updates["content"] = []
            response_id = message.response_metadata.get("id")
            if isinstance(response_id, str) and response_id.startswith("resp_"):
                # A Responses API ID after the error could restore the original provider history.
                metadata = dict(message.response_metadata)
                del metadata["id"]
                updates["response_metadata"] = metadata
            if updates:
                sanitized = message.model_copy(update=updates)
        # Follow-ups and text-only replies must not restore a retry prompt via a response ID.
        if (historical or text_only) and sanitized is not message:
            replay_required = True
        sanitized_messages.append(sanitized)
    return sanitized_messages


def internal_tool_error() -> ToolExecutionError:
    return ToolExecutionError(
        INTERNAL_TOOL_ERROR_CODE,
        INTERNAL_TOOL_ERROR_MESSAGE,
        recoverable=False,
    )


def error_tool_message(
    call: Mapping[str, Any],
    error: ToolExecutionError | None = None,
) -> ToolMessage:
    selected_error = error or internal_tool_error()
    return ToolMessage(
        content=tool_error_content(selected_error),
        tool_call_id=str(call["id"]),
        name=str(call.get("name") or ""),
        status="error",
    )


def aborted_tool_messages(
    calls: Sequence[Mapping[str, Any]],
) -> list[ToolMessage]:
    return [error_tool_message(call) for call in calls]


@dataclass(frozen=True)
class ToolCallRepair:
    messages: tuple[BaseMessage, ...]
    repaired_call_ids: tuple[str, ...]


def _repair_tool_message(call: Mapping[str, Any]) -> ToolMessage:
    call_id = str(call["id"])
    return error_tool_message(call).model_copy(
        update={
            "id": (
                "tool-repair-"
                + sha256(call_id.encode("utf-8")).hexdigest()[:24]
            )
        }
    )


def repair_orphaned_tool_calls(
    messages: Sequence[BaseMessage],
) -> ToolCallRepair:
    repaired: list[BaseMessage] = []
    repaired_call_ids: list[str] = []
    pending: dict[str, Mapping[str, Any]] = {}

    def flush_pending() -> None:
        for call_id, call in pending.items():
            repaired.append(_repair_tool_message(call))
            repaired_call_ids.append(call_id)
        pending.clear()

    for message in messages:
        if pending and not isinstance(message, ToolMessage):
            flush_pending()
        repaired.append(message)
        if isinstance(message, AIMessage):
            pending.update(
                (str(call["id"]), call)
                for call in list(message.tool_calls or [])
            )
        elif isinstance(message, ToolMessage):
            pending.pop(str(message.tool_call_id), None)
    flush_pending()
    return ToolCallRepair(
        messages=tuple(repaired),
        repaired_call_ids=tuple(repaired_call_ids),
    )


def follow_up_message_patch(
    messages: Sequence[BaseMessage],
    message: HumanMessage,
) -> list[BaseMessage]:
    repair = repair_orphaned_tool_calls(messages)
    if not repair.repaired_call_ids:
        return [message]
    return [
        RemoveMessage(id=REMOVE_ALL_MESSAGES),
        *repair.messages,
        message,
    ]
