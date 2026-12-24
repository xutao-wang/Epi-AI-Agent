from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
import logging
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphInterrupt
from pydantic import BaseModel
import pytest

from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.protocol import (
    ToolContext,
    ToolExecutionError,
    ToolResult,
    ToolSpec,
)
from epi_agent.registry import ToolRegistry
from epi_agent.runtime import (
    EpiAgentRuntimeConfig, _call_model, _execute_tools, _model_answer_patch, _prepare_model_request,
)
from epi_agent.studies import StudyRegistry
from utils.model_runtime_profiles import model_runtime_profile
from utils.run_cancellation import (
    CancellationToken,
    RunCancelled,
    bind_cancellation,
)


class _NoArguments(BaseModel):
    pass


@dataclass
class _SuccessfulTool:
    name: str
    calls: list[str] = field(default_factory=list)

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.name,
            description="Succeed.",
            args_model=_NoArguments,
            read_only=True,
        )

    def invoke(
        self,
        _arguments: dict[str, Any],
        _context: ToolContext,
    ) -> ToolResult:
        self.calls.append(self.name)
        return ToolResult(message=f"{self.name} completed")


class _RecoverableFailureTool(_SuccessfulTool):
    def invoke(self, _arguments, _context):
        self.calls.append(self.name)
        raise ToolExecutionError("LOOKUP_FAILED", "No matching record.", recoverable=True)


@dataclass(frozen=True)
class _UnexpectedFailureTool:
    spec: ToolSpec = ToolSpec(
        name="unexpected_failure",
        description="Raise an unexpected exception.",
        args_model=_NoArguments,
        read_only=True,
    )

    def invoke(
        self,
        _arguments: dict[str, Any],
        _context: ToolContext,
    ) -> ToolResult:
        raise AttributeError("private implementation detail")


@dataclass(frozen=True)
class _TerminalFailureTool:
    spec: ToolSpec = ToolSpec(
        name="terminal_failure",
        description="Raise a structured terminal error.",
        args_model=_NoArguments,
        read_only=True,
    )

    def invoke(
        self,
        _arguments: dict[str, Any],
        _context: ToolContext,
    ) -> ToolResult:
        raise ToolExecutionError(
            "EXPECTED_TERMINAL_FAILURE",
            "The request cannot continue.",
            recoverable=False,
        )


@dataclass(frozen=True)
class _InterruptingTool:
    spec: ToolSpec = ToolSpec(
        name="interrupting_tool",
        description="Interrupt the graph.",
        args_model=_NoArguments,
        read_only=True,
    )

    def invoke(
        self,
        _arguments: dict[str, Any],
        _context: ToolContext,
    ) -> ToolResult:
        raise GraphInterrupt()


def _call(name: str, call_id: str) -> dict[str, Any]:
    return {
        "name": name,
        "args": {},
        "id": call_id,
        "type": "tool_call",
    }


def _state(*calls: dict[str, Any]) -> dict[str, Any]:
    return {
        "messages": [AIMessage(content="", tool_calls=list(calls))],
        "artifacts": {},
    }


def _config(registry: ToolRegistry) -> EpiAgentRuntimeConfig:
    studies = StudyRegistry()
    return EpiAgentRuntimeConfig(
        agent_name="test_agent",
        system_prompt="Use tools.",
        registry=registry,
        studies=studies,
        context_factory=lambda _state, _config, store: ToolContext(
            studies=studies,
            artifact_store=store,
            thread_id="thread-1",
            policy=None,
        ),
        model_profile=model_runtime_profile("gpt-5.4"),
    )


def _execute(registry: ToolRegistry, *calls: dict[str, Any]) -> dict[str, Any]:
    return _execute_tools(
        _state(*calls),
        {"configurable": {"thread_id": "thread-1"}},
        agent_config=_config(registry),
    )


def test_unexpected_tool_exception_closes_call_and_stops_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR, logger="epi_agent.runtime")

    patch = _execute(
        ToolRegistry([_UnexpectedFailureTool()]),
        _call("unexpected_failure", "call-1"),
    )

    assert patch["terminal_error"] == {
        "code": "INTERNAL_TOOL_ERROR",
        "message": (
            "A tool failed unexpectedly. This request was stopped, but you "
            "can continue the conversation."
        ),
        "recoverable": False,
        "tool_failure": {
            "tool_name": "unexpected_failure",
            "exception_type": "AttributeError",
        },
    }
    assert [message.tool_call_id for message in patch["messages"]] == ["call-1"]
    assert patch["messages"][0].status == "error"
    public_payload = json.loads(str(patch["messages"][0].content))
    assert public_payload["error"]["code"] == "INTERNAL_TOOL_ERROR"
    assert "AttributeError" not in json.dumps(public_payload)
    assert "private implementation detail" not in json.dumps(public_payload)
    assert "private implementation detail" not in json.dumps(patch["terminal_error"])
    assert "private implementation detail" in caplog.text


def test_unexpected_failure_closes_remaining_read_only_batch() -> None:
    completed = _SuccessfulTool("completed_tool")
    never_run = _SuccessfulTool("never_run")

    patch = _execute(
        ToolRegistry([completed, _UnexpectedFailureTool(), never_run]),
        _call("completed_tool", "call-1"),
        _call("unexpected_failure", "call-2"),
        _call("never_run", "call-3"),
    )

    assert completed.calls == ["completed_tool"]
    assert never_run.calls == []
    assert [message.tool_call_id for message in patch["messages"]] == [
        "call-1",
        "call-2",
        "call-3",
    ]
    assert [message.status for message in patch["messages"]] == [
        "success",
        "error",
        "error",
    ]


def test_nonrecoverable_tool_error_closes_remaining_read_only_batch() -> None:
    never_run = _SuccessfulTool("never_run")

    patch = _execute(
        ToolRegistry([_TerminalFailureTool(), never_run]),
        _call("terminal_failure", "call-1"),
        _call("never_run", "call-2"),
    )

    assert never_run.calls == []
    assert [message.tool_call_id for message in patch["messages"]] == [
        "call-1",
        "call-2",
    ]
    assert json.loads(str(patch["messages"][0].content))["error"]["code"] == (
        "EXPECTED_TERMINAL_FAILURE"
    )
    assert json.loads(str(patch["messages"][1].content))["error"]["code"] == (
        "INTERNAL_TOOL_ERROR"
    )


def test_tool_executor_propagates_graph_interrupt() -> None:
    with pytest.raises(GraphInterrupt):
        _execute(
            ToolRegistry([_InterruptingTool()]),
            _call("interrupting_tool", "call-1"),
        )


def test_tool_executor_propagates_run_cancellation() -> None:
    token = CancellationToken()
    token.cancel()

    with bind_cancellation(token), pytest.raises(RunCancelled):
        _execute(
            ToolRegistry([_SuccessfulTool("successful_tool")]),
            _call("successful_tool", "call-1"),
        )


def _run_call(config, state, name, **args):
    messages = state["messages"]
    call = {"name": name, "args": args, "id": f"call-{len(messages)}"}
    messages.append(AIMessage(content="", tool_calls=[call]))
    patch = _execute_tools(state, {"configurable": {"thread_id": "thread-1"}}, agent_config=config)
    messages.extend(patch.pop("messages"))
    state.update(patch)
    return messages[-1]


def _request(config, state):
    return _prepare_model_request(state, agent_config=config)[3]


class _RecordingModel:
    def __init__(self):
        self.tools = []

    def bind_tools(self, schemas):
        self.tools = [schema["function"]["name"] for schema in schemas]
        return self

    def invoke(self, messages, **kwargs):
        return AIMessage(content="No matching record.")


@pytest.mark.parametrize("malformed", [False, True])
@pytest.mark.parametrize("other", ["successful", "dbrag-open_artifact", "unknown"])
def test_switching_tools_does_not_replenish_argument_repair(malformed, other):
    registry = build_db_rag_tool_registry()
    registry.register(_SuccessfulTool("successful"))
    config = _config(registry)
    state = {"messages": [HumanMessage(content="Build a plan.")]}
    plan = "dbrag-save_dataset_plan"
    if malformed:
        answer = AIMessage(content="", invalid_tool_calls=[{"name": plan, "id": "bad", "args": "{"}])
        patch = _model_answer_patch(
            state, agent_config=config, answer=answer, duration_ms=1,
            iteration_count=0, output_state={}, phase="idle",
        )
        state["messages"].extend(patch.pop("messages"))
        state.update(patch)
    else:
        _run_call(config, state, plan, plan="invalid")
    args = {"artifact_id": "missing", "version": 1} if other == "dbrag-open_artifact" else {}
    result = _run_call(config, state, other, **args)
    assert result.status == ("success" if other == "successful" else "error")
    assert state["tool_argument_repair_attempted"]
    _run_call(config, state, plan, plan="changed but invalid")
    assert state["terminal_error"]["code"] == "TOOL_ARGUMENT_REPAIR_EXHAUSTED"


def test_first_duplicate_keeps_tools_and_argument_repair_until_second_duplicate():
    registry = build_db_rag_tool_registry()
    registry.register(_SuccessfulTool("successful"))
    config = _config(registry)
    state = {"messages": [HumanMessage(content="Build a plan.")]}
    plan = "dbrag-save_dataset_plan"
    original = _run_call(config, state, plan, plan="invalid")
    saved = original.content
    _run_call(config, state, "successful")
    repeated = _run_call(config, state, plan, plan="invalid")
    warning = json.loads(repeated.content)["error"]
    assert warning["code"] == "REPEATED_TOOL_CALL_REJECTED"
    assert warning["recoverable"] and warning["details"]["executed"] is False
    assert warning["details"]["previous_error_code"] == "INVALID_ARGUMENTS"
    instruction = warning["details"]["instruction"]
    assert "correct" in instruction.lower() and "another tool" in instruction.lower()
    sent = _request(config, state)
    assert [m.content for m in sent if "repair_required" in m.content] == [saved]
    assert sent[-1].content == repeated.content
    assert all("Do not call any tool" not in m.content for m in sent)
    first = _RecordingModel()
    _call_model(state, {}, agent_config=config, model=first)
    assert {plan, "successful"} <= set(first.tools)

    assert _run_call(config, state, "successful").status == "success"
    lookup_request = state["messages"][-2]
    lookup_request.response_metadata["id"] = "resp_with_duplicate_warning"
    assert state["tool_argument_repair_attempted"]
    second = _run_call(config, state, plan, plan="invalid")
    error = json.loads(second.content)["error"]
    assert error["code"] == "REPEATED_TOOL_CALL_REJECTED"
    assert not error["recoverable"] and error["details"]["executed"] is False
    assert error["details"]["previous_error_code"] == "INVALID_ARGUMENTS"
    sent = _request(config, state)
    assert sum("Do not call any tool" in m.content for m in sent) == 1
    assert all("Call this tool once more" not in m.content and instruction not in m.content for m in sent)
    assert not any(m.response_metadata.get("id") == "resp_with_duplicate_warning" for m in sent)
    assert lookup_request.response_metadata["id"] == "resp_with_duplicate_warning"
    final = _RecordingModel()
    patch = _call_model(state, {}, agent_config=config, model=final)
    assert not final.tools and patch["final_response"] == "No matching record."
    assert original.content == saved and instruction in repeated.content


@pytest.mark.parametrize("other", [False, True])
def test_duplicate_limit_survives_success_across_tools_and_resets_for_a_new_request(other):
    lookup = _RecoverableFailureTool("lookup")
    second = _RecoverableFailureTool("other") if other else lookup
    registry = ToolRegistry([lookup, _SuccessfulTool("successful")])
    if other:
        registry.register(second)
    config = _config(registry)
    state = {"messages": [HumanMessage(content="Find a record.")]}
    _run_call(config, state, lookup.name)
    _run_call(config, state, lookup.name)
    _run_call(config, state, "successful")
    if other:
        _run_call(config, state, second.name)
    assert all("Do not call any tool" not in m.content for m in _request(config, state))
    last = _run_call(config, state, second.name)
    assert json.loads(last.content)["error"]["details"]["previous_error_code"] == "LOOKUP_FAILED"
    assert lookup.calls == ["lookup"] and second.calls == [second.name]
    sent = _request(config, state)
    assert sum("Do not call any tool" in m.content for m in sent) == 1
    assert all("Correct the call" not in m.content for m in sent)

    state["messages"].extend([AIMessage(content="Stopped."), HumanMessage(content="Check again.")])
    state.update(failure_signatures=[], tool_argument_repair_attempted=False)
    _run_call(config, state, lookup.name)
    first = _run_call(config, state, lookup.name)
    assert lookup.calls == ["lookup", "lookup"]
    assert json.loads(first.content)["error"]["recoverable"]
    assert all("Do not call any tool" not in m.content for m in _request(config, state))


def test_text_only_reply_preserves_incomplete_work_without_requesting_more_tools():
    issues = ["dataset_plan_review_required:plan:v1"]
    config = replace(
        _config(ToolRegistry([_RecoverableFailureTool("lookup")])),
        completion_issues=lambda _state: issues,
    )
    state = {"messages": [HumanMessage(content="Check the plan.")]}
    patch = _call_model(state, {}, agent_config=config, model=_RecordingModel())
    state["messages"].extend(patch["messages"])
    original = state["messages"][-1]
    instruction = json.loads(original.content)["instruction"]
    _run_call(config, state, "lookup")
    _run_call(config, state, "lookup")
    assert any(instruction in m.content for m in _request(config, state))

    _run_call(config, state, "lookup")
    sent = _request(config, state)
    pending = next(json.loads(m.content) for m in sent if "WORK_INCOMPLETE" in m.content)
    assert pending == {"code": "WORK_INCOMPLETE", "issues": issues}
    assert instruction in original.content


def test_read_only_batch_blocks_invalid_duplicates_and_closes_calls_after_the_second():
    registry = build_db_rag_tool_registry()
    lookup = _SuccessfulTool("lookup")
    registry.register(lookup)
    opened = "dbrag-open_artifact"
    patch = _execute(
        registry, _call(opened, "invalid"), _call(opened, "duplicate"),
        _call("lookup", "allowed"), _call(opened, "second"), _call("lookup", "skipped"),
    )
    messages = patch["messages"]
    assert [m.tool_call_id for m in messages] == ["invalid", "duplicate", "allowed", "second", "skipped"]
    assert [m.status for m in messages] == ["error", "error", "success", "error", "error"]
    assert [json.loads(messages[i].content)["error"]["code"] for i in (0, 1, 3)] == [
        "INVALID_ARGUMENTS", "REPEATED_TOOL_CALL_REJECTED", "REPEATED_TOOL_CALL_REJECTED",
    ]
    assert json.loads(messages[-1].content)["error"]["details"]["executed"] is False
    assert lookup.calls == ["lookup"]
    assert not patch.get("terminal_error")
    assert sum("Do not call any tool" in m.content for m in _request(_config(registry), patch)) == 1


def test_blocked_duplicate_does_not_replenish_the_argument_repair():
    registry = build_db_rag_tool_registry()
    registry.register(_SuccessfulTool("lookup"))
    config = _config(registry)
    state = {"messages": [HumanMessage(content="Build a plan.")]}
    for _ in range(2):
        last = _run_call(config, state, "dbrag-save_dataset_plan", plan="invalid")
    assert json.loads(last.content)["error"]["recoverable"]
    _run_call(config, state, "lookup")
    assert all("Do not call any tool" not in m.content for m in _request(config, state))
    _run_call(config, state, "dbrag-save_dataset_plan", plan="changed but invalid")
    assert state["terminal_error"]["code"] == "TOOL_ARGUMENT_REPAIR_EXHAUSTED"


def test_only_current_repair_is_actionable_and_saved_errors_stay_intact():
    config = _config(build_db_rag_tool_registry())
    state = {"messages": [HumanMessage(content="Inspect the artifact.")]}
    name = "dbrag-open_artifact"
    first = _run_call(config, state, name, version=0, artifact_id="missing")
    saved = first.content
    assert _request(config, state)[-1].content == saved
    duplicate = _run_call(config, state, name, artifact_id="missing", version=0)
    assert json.loads(duplicate.content)["error"]["recoverable"]
    valid = _run_call(config, state, name, version=1, artifact_id="missing")
    assert json.loads(valid.content)["error"]["code"] == "ARTIFACT_NOT_FOUND"
    assert not state["tool_argument_repair_attempted"]
    assert all("repair_attempts_remaining" not in m.content for m in _request(config, state))
    current = _run_call(config, state, name, version=-1, artifact_id="missing")
    sent = [m for m in _request(config, state) if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in sent] == [
        first.tool_call_id, duplicate.tool_call_id, valid.tool_call_id, current.tool_call_id,
    ]
    assert [m.content for m in sent if "repair_required" in m.content] == [current.content]
    assert first.content == saved and "Call this tool once more" in saved


def test_old_duplicate_instruction_does_not_follow_into_next_question():
    config = _config(build_db_rag_tool_registry())
    state = {"messages": [HumanMessage(content="Build a plan.")]}
    for _ in range(2):
        last = _run_call(config, state, "dbrag-save_dataset_plan", plan="invalid")
    # Saved checkpoints can still contain the previous inline instruction.
    payload = json.loads(last.content)
    payload["error"]["details"]["instruction"] = "Do not call any tool."
    last.content = json.dumps(payload)
    state["messages"].extend([AIMessage(content="Stopped."), HumanMessage(content="New question")])
    state.update(failure_signatures=[], tool_argument_repair_attempted=False)
    sent = _request(config, state)
    assert all("Do not call any tool" not in m.content and "repair_required" not in m.content for m in sent)
    assert "Do not call any tool" in last.content


def test_exhausted_budget_is_not_replayed_for_a_new_question():
    config = _config(build_db_rag_tool_registry())
    state = {"messages": [HumanMessage(content="Build a plan.")]}
    for value in ("invalid", "changed"):
        last = _run_call(config, state, "dbrag-save_dataset_plan", plan=value)
    assert state["terminal_error"]["code"] == "TOOL_ARGUMENT_REPAIR_EXHAUSTED"
    state["messages"].extend([
        AIMessage(content="Stopped.", response_metadata={"id": "resp_old_retry"}),
        HumanMessage(content="New question"),
    ])
    state.update(failure_signatures=[], terminal_error=None, tool_argument_repair_attempted=False)
    sent = _request(config, state)
    assert all("repair_attempts_remaining" not in m.content for m in sent)
    assert not any(m.response_metadata.get("id") == "resp_old_retry" for m in sent)
    assert json.loads(last.content)["error"]["details"]["repair_attempts_remaining"] == 0
    new = _run_call(config, state, "dbrag-save_dataset_plan", plan="invalid")
    assert json.loads(new.content)["error"]["details"]["repair_attempts_remaining"] == 1
