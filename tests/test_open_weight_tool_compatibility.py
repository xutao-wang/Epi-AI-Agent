from dataclasses import replace
import json

from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, ConfigDict, Field
import pytest

from epi_agent.artifacts import PlanOperation
from epi_agent.protocol import ToolContext, ToolResult, ToolSpec
from epi_agent.registry import ToolRegistry
from epi_agent.runtime import (
    EpiAgentRuntimeConfig, _execute_tools, _model_answer_patch, _prepare_model_request,
    _route_model_output,
)
from epi_agent.studies import StudyRegistry
from utils.model_runtime_profiles import model_runtime_profile

KIMI = "moonshotai.kimi-k3.1"
OPEN = [KIMI, "deepseek.v3.2", "qwen.qwen3-coder-next", "minimax.minimax-m2.5"]
OTHER = ["openai.gpt-6.1-terra", "anthropic.claude-opus-5-5", "unknown"]


class Args(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    dataset_version: int | None = Field(default=None, ge=1)
    operations: list[PlanOperation] = []
    metadata: dict = {}


class Capture:
    spec = ToolSpec(name="inspect_data", description="Inspect the dataset.", args_model=Args)

    def __init__(self):
        self.calls = []

    def invoke(self, args, context):
        self.calls.append(args)
        return ToolResult(message="ok")


def setup(base):
    profile = replace(model_runtime_profile("gpt-5.4"), provider="bedrock",
                      remote_model_id=base, bedrock_base_model_id=base,
                      supports_mid_conversation_system=False, initial_output_tokens=16384,
                      absolute_output_token_ceiling=49152, output_approval_required=True)
    tool = Capture()
    studies = StudyRegistry()
    return tool, EpiAgentRuntimeConfig(
        agent_name="epi_agent", system_prompt="Use tools.", registry=ToolRegistry([tool]),
        studies=studies, model_profile=profile,
        context_factory=lambda s, c, store: ToolContext(studies=studies, artifact_store=store,
                                                       thread_id="thread", policy=None))


def execute(config, args, prior=None):
    state = dict(prior or {})
    state["messages"] = [AIMessage(content="", tool_calls=[
        {"id": "test", "name": "inspect_data", "args": args}])]
    return _execute_tools(state, {"configurable": {"thread_id": "thread"}}, agent_config=config)


@pytest.mark.parametrize("base", OPEN)
def test_schema_keys_and_versions_without_changing_user_values(base):
    tool, config = setup(base)
    args = {"dataset_version": "1", "metadata": {"join_type:": "1"},
            "operations": [{"name": "join", "join_type:": "left", "key_pairs:": [
                {"left_column": "SEQN", "right_column": "SEQN"}]}]}
    execute(config, args)
    result, = tool.calls
    assert result["dataset_version"] == 1
    assert result["operations"][0]["join_type"] == "left"
    assert result["operations"][0]["key_pairs"][0]["left_column"] == "SEQN"
    assert result["metadata"] == {"join_type:": "1"}
    assert args["dataset_version"] == "1" and "join_type:" in args["operations"][0]


@pytest.mark.parametrize(("source", "target", "valid"), [
    ("us." + KIMI, OTHER[0], True),
    ("us." + OTHER[0], KIMI, False),
])
def test_review_replay_uses_the_calling_models_argument_format(source, target, valid):
    tool, config = setup(target)
    prior = {"model_output_state": {"provider": "bedrock", "served_model_id": source}}
    execute(config, {"dataset_version": "1"}, prior)
    assert bool(tool.calls) == valid
    if valid:
        assert tool.calls[0]["dataset_version"] == 1


@pytest.mark.parametrize("v", ["01", "1.0", "1e3", " 1", "+1", "١", "0", True, "1"*10000])
def test_ambiguous_or_invalid_versions_stay_invalid(v):
    tool, config = setup("deepseek.v3.2")
    execute(config, {"dataset_version": v})
    assert not tool.calls


def test_ambiguous_key_collision_does_not_execute():
    tool, config = setup(KIMI)
    execute(config, {"operations": [{"name": "join", "join_type": "left", "join_type:": "inner"}]})
    assert not tool.calls


@pytest.mark.parametrize("base", OPEN + OTHER)
def test_bounded_repairs_and_reset(base):
    tool, config = setup(base)
    first = execute(config, {"dataset_version": "x"})
    second = execute(config, {"dataset_version": "y"}, first)
    assert second["terminal_error"]["code"] == "TOOL_ARGUMENT_REPAIR_EXHAUSTED"
    assert json.loads(first["messages"][0].content)["error"]["details"]["repair_attempts_remaining"] == 1
    assert not tool.calls
    if base in OTHER:
        execute(config, {"dataset_version": "1"})
        assert not tool.calls
    assert not execute(config, {"dataset_version": 1}, first)["tool_argument_repair_attempted"]
    same = execute(config, {"dataset_version": "x"}, first)
    assert "REPEATED_TOOL_CALL_REJECTED" in same["messages"][0].content


def patch(config, state, msg):
    return _model_answer_patch(state, agent_config=config, answer=msg, duration_ms=1,
        iteration_count=state.get("iteration_count", 0),
        output_state=state.get("model_output_state", {}),
        phase=state.get("model_output_state", {}).get("phase", "idle"))


@pytest.mark.parametrize("invalid", [False, True])
def test_kimi_truncated_call_is_discarded_and_regenerated_with_bounded_budget(invalid):
    tool, config = setup(KIMI)
    state = {"messages": [HumanMessage(content="Analyze the sample.")]}
    call = {"name": "inspect_data", "id": "partial", "args": "{" if invalid else {"plan": "unfinished"}}
    msg = AIMessage(id="cut", content="partial text", response_metadata={"finish_reason": "length"},
        usage_metadata={"input_tokens": 5, "output_tokens": 16384, "total_tokens": 16389},
        **{("invalid_tool_calls" if invalid else "tool_calls"): [call]})
    out = patch(config, state, msg)
    assert _route_model_output(out) == "model"
    state = {**state, **out, "messages": state["messages"] + out.get("messages", [])}
    _, _, phase, messages, budget = _prepare_model_request(state, agent_config=config)
    assert phase == "automatic" and budget == 16384
    assert not any(isinstance(m, AIMessage) for m in messages)
    assert "from scratch" in messages[-1].content
    assert state["model_output_state"]["chain_output_tokens"] == 16384
    again = patch(config, state, msg.model_copy(update={"id": "second"}))
    assert _route_model_output(again) == "gate"
    full = AIMessage(id="whole", content="", tool_calls=[
        {"id": "fresh", "name": "inspect_data", "args": {"dataset_version": 1}}])
    fixed = patch(config, state, full)
    assert _route_model_output(fixed) == "tools"
    assert [c["id"] for c in fixed["messages"][0].tool_calls] == ["fresh"]
    assert not fixed["model_output_state"].get("restart_tool_call")
    assert not tool.calls


def test_malformed_json_and_schema_errors_share_one_budget():
    _, config = setup(KIMI)
    msg = AIMessage(content="", invalid_tool_calls=[{"id": "bad", "name": "inspect_data", "args": "{"}])
    first = patch(config, {}, msg)
    second = patch(config, first, msg)
    assert second["terminal_error"]["code"] == "TOOL_ARGUMENT_REPAIR_EXHAUSTED"
    assert execute(config, {"dataset_version": "bad"}, first)["terminal_error"]["code"] == "TOOL_ARGUMENT_REPAIR_EXHAUSTED"


def test_malformed_feedback_expires_after_correction_and_before_follow_up():
    _, config = setup(KIMI)
    bad = AIMessage(content="", invalid_tool_calls=[
        {"name": "inspect_data", "id": "bad", "args": '{"private_marker":'}
    ])
    first = patch(config, {}, bad)
    feedback, = first["messages"]
    corrected = AIMessage(content="", tool_calls=[
        {"name": "inspect_data", "id": "corrected", "args": {"dataset_version": 1}}
    ])
    history = [HumanMessage(content="Inspect."), feedback, corrected]
    state = _execute_tools({**first, "messages": history}, {}, agent_config=config)
    state["messages"] = history + state["messages"]
    assert not state["tool_argument_repair_attempted"]
    assert all("only repair attempt" not in m.content for m in _prepare_model_request(state, agent_config=config)[3])
    state["messages"].extend([AIMessage(content="Done."), HumanMessage(content="New question")])
    sent = _prepare_model_request(state, agent_config=config)[3]
    assert all("private_marker" not in m.content for m in sent)
    assert "private_marker" in feedback.content and "only repair attempt" in feedback.content
