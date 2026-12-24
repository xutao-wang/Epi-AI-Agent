"""Bedrock comparison models share Terra's allowances within provider limits."""
from dataclasses import replace
from decimal import Decimal

from langchain_core.messages import HumanMessage
import pytest

from utils import bedrock
from utils.bedrock_runtime_settings import RUNTIME_FIELDS
from utils.conversation_cost import conversation_price_for, estimate_model_cost
from utils.model_availability import registered_model_profiles
from utils.model_runtime_profiles import MODEL_RUNTIME_PROFILES

KIMI = "moonshotai.kimi-k3.1"
OPUS = "anthropic.claude-opus-5-5"
QWEN = "qwen.qwen3-coder-next"
ENV = {"BEDROCK_API_KEY": "test", "BEDROCK_REGION": "us-east-1",
       "BEDROCK_ALLOWED_MODELS": ",".join("bedrock:" + base for base in (KIMI, OPUS, QWEN))}


class Catalog:
    def __init__(self, *bases):
        self.bases = bases

    def list_foundation_models(self, **kwargs):
        return {"modelSummaries": [
            {"modelId": base, "inputModalities": ["TEXT", "IMAGE"], "outputModalities": ["TEXT"],
             "responseStreamingSupported": True, "inferenceTypesSupported": ["ON_DEMAND"]}
            for base in self.bases]}

    def list_inference_profiles(self, **kwargs):
        return {"inferenceProfileSummaries": [
            {"status": "ACTIVE", "type": "SYSTEM_DEFINED", "inferenceProfileId": scope + "." + base,
             "models": [{"modelArn": "foundation-model/" + base}]}
            for base in self.bases if base != QWEN for scope in ("us", "global")]}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr("utils.model_runtime_profiles.DEFAULT_CUSTOM_MODELS_PATH", tmp_path / "absent.json")


@pytest.fixture
def profiles(monkeypatch):
    def client(settings):
        return Catalog(QWEN, KIMI, OPUS)
    monkeypatch.setattr(bedrock, "_client", client)
    discovered = bedrock.discover_bedrock_profiles(ENV)
    return registered_model_profiles(ENV, discovered)


@pytest.mark.parametrize("base", [KIMI, OPUS, QWEN])
def test_allowances_and_targets(profiles, base):
    model = profiles["bedrock:" + base]
    terra = MODEL_RUNTIME_PROFILES["gpt-6.1-terra"]
    for field in RUNTIME_FIELDS:
        expected = getattr(terra, field)
        if base == QWEN and "output_token" in field:
            expected = min(expected, 16_384)
        assert getattr(model, field) == expected
    if base == QWEN:
        assert model.served_model_id == QWEN and model.bedrock_region == "us-east-1"
        assert model.context_window_tokens == 262_144 and not model.supports_vision
        assert model.reasoning is None
    else:
        assert model.served_model_id == "us." + base and model.bedrock_region == "us-east-1"
        assert model.context_window_tokens == 1_000_000 and model.supports_vision
        assert model.reasoning is None and not model.supports_sampling_controls


def test_retired_qwen_does_not_trigger_oregon_lookup_or_reappear(monkeypatch):
    old = "qwen.qwen3-coder-480b-a35b-v1:0"
    stale = ENV | {"BEDROCK_ALLOWED_MODELS": f"bedrock:{QWEN},bedrock:{old}"}
    monkeypatch.setattr(bedrock, "_client", lambda settings: pytest.fail("Unexpected regional discovery"))
    for env, catalog in ((stale, Catalog(QWEN)), (ENV | {"BEDROCK_ALLOWED_MODELS": ""}, Catalog(QWEN, old))):
        profiles = bedrock.discover_bedrock_profiles(env, client=catalog)
        assert set(profiles) == {"bedrock:" + QWEN}


def test_kimi_uses_runtime_chat_completions_with_default_effort_and_tools(profiles):
    model = bedrock.build_bedrock_chat(profiles["bedrock:" + KIMI], "test", temperature=.2,
                                       top_p=.85, request_attempts=1)
    assert str(model.root_client.base_url) == "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1/"
    assert model.root_client.max_retries == 0 and model.use_responses_api is False
    tool = {"name": "sample", "description": "Example", "parameters": {"type": "object", "properties": {}}}
    payload = model._get_request_payload([HumanMessage("hello")], **model.bind_tools([tool]).kwargs)
    assert payload["model"] == "us." + KIMI and "reasoning_effort" not in payload
    assert payload["tools"] and payload["max_completion_tokens"] == 16_384
    assert not {"temperature", "top_p"} & payload.keys()


@pytest.mark.parametrize("base", [QWEN, OPUS])
def test_converse_requests(profiles, monkeypatch, base):
    import langchain_aws
    monkeypatch.setattr(langchain_aws, "ChatBedrockConverse", lambda **kwargs: kwargs)
    request = bedrock.build_bedrock_chat(profiles["bedrock:" + base], "test", temperature=.1, top_p=.7)
    assert not {"temperature", "top_p"} & request.keys()
    if base == OPUS:
        fields = request["additional_model_request_fields"]
        assert fields["cache_control"] == {"type": "ephemeral"}
        assert "output_config" not in fields
        assert fields["thinking"]["block_binding"]["prefix_mismatch_behavior"] == "drop_block"
        assert request["supports_tool_choice_values"] == ("auto",)
    else:
        assert request["endpoint_url"] == "https://bedrock-runtime.us-east-1.amazonaws.com"
        assert "additional_model_request_fields" not in request


def test_opus_cache_reads_and_writes_are_priced_once(profiles):
    price = conversation_price_for(profiles["bedrock:" + OPUS])
    usage = {"input_tokens": 1000, "output_tokens": 100,
             "input_token_details": {"cache_read": 600, "cache_creation": 300}}
    assert estimate_model_cost(price, usage) == Decimal("0.004422")


@pytest.mark.parametrize("base,rate,output", [
    (QWEN, "0.50", "1.20"), (OPUS, "4.40", "22.00"), (KIMI, "4.40", "22.00")])
def test_reviewed_routes_only(profiles, base, rate, output):
    profile = profiles["bedrock:" + base]
    assert conversation_price_for(profile).input == rate
    assert conversation_price_for(profile).output == output
    for bad in (replace(profile, bedrock_region="us-west-2"),
                replace(profile, remote_model_id="global." + base)):
        assert conversation_price_for(bad) is None


def test_old_openrouter_registration_cannot_add_removed_bedrock_model(monkeypatch):
    import requests
    from utils.model_runtime_profiles import CustomModelEntry

    source = CustomModelEntry.model_validate({
        "id": "previous", "provider": "openrouter", "model": "google/gemma-4-31b-it",
    }).to_profile(environ=ENV)
    monkeypatch.setattr(bedrock, "load_custom_model_profiles", lambda **kw: {source.model_id: source})
    monkeypatch.setattr(requests, "get", lambda *a, **kw: pytest.fail("Unexpected secondary discovery"))
    env = ENV | {"BEDROCK_ALLOWED_MODELS": ""}
    profiles = bedrock.discover_bedrock_profiles(env, client=Catalog("google.gemma-4-31b", QWEN))
    assert set(profiles) == {"bedrock:" + QWEN}
