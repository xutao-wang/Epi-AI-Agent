from copy import deepcopy
from dataclasses import replace

from langchain_aws.chat_models.bedrock_converse import _messages_to_bedrock
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
import pytest

from epi_agent.registry import ToolRegistry
from epi_agent.runtime import EpiAgentRuntimeConfig, _prepare_model_request
from epi_agent.studies import StudyRegistry
from llm_vllm import build_openai_llm
from utils.model_runtime_profiles import model_runtime_profile


TARGET = "us.openai.gpt-6.1-sol"
OPENAI = model_runtime_profile("gpt-6.1-sol")
BEDROCK = replace(
    OPENAI, model_id="bedrock:openai.gpt-6.1-sol", provider="bedrock",
    remote_model_id=TARGET, supports_mid_conversation_system=False,
)
CALL = {"type": "tool_call", "id": "call_1", "name": "review", "args": {"key": "age"}}
TOOL_USE = {"type": "tool_use", "id": "call_1", "name": "review", "input": {"key": "age"}}


def request_messages(profile, *messages):
    config = EpiAgentRuntimeConfig(
        model_profile=profile, agent_name="epi_agent", system_prompt="Context",
        registry=ToolRegistry(), studies=StudyRegistry([]), context_factory=lambda *_: None,
    )
    state = {"messages": [HumanMessage(content="Start"), *messages]}
    original = deepcopy(state)
    prepared = _prepare_model_request(state, agent_config=config)
    assert state == original
    return prepared[3]


@pytest.mark.parametrize(("source", "block"), [
    ("us.openai.gpt-5.6-terra", TOOL_USE),
    ("us.anthropic.claude-sonnet-5-5", {
        "type": "reasoning_content", "reasoning_content": {"text": "private", "signature": "opaque"},
    }),
    ("gpt-5.4", {"type": "reasoning", "id": "rs_old", "summary": []}),
])
def test_bedrock_replacement_replays_only_visible_text_and_paired_tools(source, block):
    provider = "bedrock_converse" if source.startswith("us.") else "openai"
    prior = AIMessage(
        content=[{"type": "text", "text": "Choose variables"}, block],
        response_metadata={"model_provider": provider, "model_name": source},
        tool_calls=[CALL],
    )
    output = ToolMessage(content="Approved", tool_call_id="call_1")
    messages = request_messages(BEDROCK, prior, output)
    wire, _ = _messages_to_bedrock(messages)
    assert wire[1]["content"] == [
        {"text": "Choose variables"},
        {"toolUse": {"toolUseId": "call_1", "name": "review", "input": {"key": "age"}}},
    ]
    assert wire[2]["content"][0]["toolResult"]["toolUseId"] == "call_1"


def test_openai_replacement_does_not_chain_stale_response_ids():
    prior = AIMessage(
        content="Prior text",
        response_metadata={"model_provider": "openai", "model_name": "gpt-5.4", "id": "resp_prior"},
    )
    messages = request_messages(OPENAI, prior, HumanMessage(content="Continue"))
    payload = build_openai_llm(model_name=OPENAI.model_id, api_key="test")._get_request_payload(messages)
    assert "previous_response_id" not in payload
    assert "Prior text" in str(payload["input"])


@pytest.mark.parametrize(("profile", "provider", "source"), [
    (BEDROCK, "bedrock_converse", TARGET),
    (OPENAI, "openai", "gpt-6.1-sol-2026-12-12"),
])
def test_same_model_preserves_native_message_and_provider_ids(profile, provider, source):
    current = AIMessage(
        content="Prior text",
        response_metadata={"model_provider": provider, "model_name": source, "id": "resp_current"},
    )
    assert request_messages(profile, current)[-1] is current


def test_authorized_replacement_preserves_text_and_usage_with_its_own_output_allowance():
    profile = model_runtime_profile("gpt-5.4")
    config = EpiAgentRuntimeConfig(
        model_profile=profile, agent_name="epi_agent", system_prompt="Context",
        registry=ToolRegistry(), studies=StudyRegistry([]), context_factory=lambda *_: None,
    )
    prior = AIMessage(content="Partial answer", response_metadata={
        "model_provider": "bedrock_converse", "model_name": TARGET,
    })
    state = {
        "messages": [HumanMessage(content="Start"), prior],
        "model_output_state": {
            "phase": "authorized", "served_model_id": TARGET, "user_increment_consumed": True,
            "aggregate_output_tokens": 40000, "chain_output_tokens": 32768, "chain_response_ids": ["partial"],
        },
    }
    result = _prepare_model_request(state, agent_config=config)
    assert isinstance(result, tuple), result
    _, output, _, messages, budget = result
    assert budget == profile.user_output_token_increment
    assert output["chain_output_tokens"] == 0 and output["user_increment_consumed"]
    assert output["aggregate_output_tokens"] == 40000
    assert output["chain_response_ids"] == ["partial"]
    assert any(message.content == "Partial answer" for message in messages)
    assert state["model_output_state"]["chain_output_tokens"] == 32768
