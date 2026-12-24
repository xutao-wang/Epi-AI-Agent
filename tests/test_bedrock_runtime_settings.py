"""Offline contracts for standardized, AWS-bounded runtime allowances."""
from dataclasses import replace

import pytest

from utils import bedrock
from utils.model_availability import registered_model_profiles
from utils.model_runtime_profiles import CustomModelEntry, MODEL_RUNTIME_PROFILES

ENV = {"BEDROCK_API_KEY": "offline-test-key", "BEDROCK_REGION": "us-east-1"}
BASES = ("deepseek.v3.2", "minimax.minimax-m2.5", "qwen.qwen3-coder-next", "openai.gpt-6.1-terra")
OUTPUT_FIELDS = ("initial_output_tokens", "automatic_output_token_ceiling", "user_output_token_increment", "absolute_output_token_ceiling")
RUNTIME_FIELDS = (*OUTPUT_FIELDS, "request_timeout_seconds", "workflow_timeout_seconds", "routing_context_char_ceiling", "output_approval_required")


class Catalog:
    def list_foundation_models(self, **kwargs):
        return {"modelSummaries": [{"modelId": base, "inputModalities": ["TEXT", "IMAGE"], "outputModalities": ["TEXT"], "responseStreamingSupported": True, "inferenceTypesSupported": ["ON_DEMAND"]} for base in (*BASES, "amazon.nova-micro-v1:0")]}

    def list_inference_profiles(self, **kwargs):
        return {"inferenceProfileSummaries": [{"inferenceProfileId": "us.openai.gpt-6.1-terra", "status": "ACTIVE", "type": "SYSTEM_DEFINED", "models": [{"modelArn": "arn:aws:bedrock:us-east-1::foundation-model/openai.gpt-6.1-terra"}]}]}


def source(family, **updates):
    profile = CustomModelEntry.model_validate({"id": f"source-{family}", "provider": "openrouter", "model": f"{family}/different-version", "reasoning_effort": "high"}).to_profile(environ=ENV)
    return replace(profile, initial_output_tokens=2000, automatic_output_token_ceiling=5000, user_output_token_increment=3000, absolute_output_token_ceiling=7000, request_timeout_seconds=93, workflow_timeout_seconds=231, routing_context_char_ceiling=900000, output_approval_required=False, **updates)


@pytest.fixture
def configured(monkeypatch):
    profiles = {}
    monkeypatch.setattr(bedrock, "load_custom_model_profiles", lambda **kwargs: profiles)
    monkeypatch.setattr("utils.model_availability.load_custom_model_profiles", lambda **kwargs: profiles)
    return profiles


def discover():
    return bedrock.discover_bedrock_profiles(ENV, client=Catalog())


@pytest.mark.parametrize("family,base", list(zip(("deepseek", "minimax", "qwen"), BASES)))
def test_openrouter_family_settings_never_override_aws_defaults(configured, family, base):
    saved = source(family)
    configured[saved.model_id] = saved
    profile = discover()[f"bedrock:{base}"]
    cap = bedrock._capabilities(base)
    assert tuple(getattr(profile, f) for f in OUTPUT_FIELDS) == (cap.output,) * 4
    assert (profile.request_timeout_seconds, profile.workflow_timeout_seconds) == (180, 420)
    assert profile.routing_context_char_ceiling == 262144
    assert profile.output_approval_required
    assert profile.reasoning is None
    assert profile.context_window_tokens == cap.context
    assert not profile.supports_sampling_controls
    assert profile.supports_vision == cap.vision
    assert not profile.supports_mid_conversation_system
    assert profile.output_usd_per_million is None
    assert profile.served_model_id == base
    configured[saved.model_id] = replace(saved, initial_output_tokens=2500)
    assert discover()[profile.model_id].initial_output_tokens == cap.output
    final = registered_model_profiles(ENV, {profile.model_id: profile})
    assert final[profile.model_id].initial_output_tokens == cap.output
    assert final[saved.model_id] == configured[saved.model_id]


@pytest.mark.parametrize("count", [0, 2])
@pytest.mark.parametrize("base", BASES)
def test_missing_or_ambiguous_source_uses_native_terra(configured, count, base):
    family = base.split(".")[0]
    for index in range(count):
        saved = source(family)
        configured[f"source-{index}"] = replace(saved, model_id=f"source-{index}")
    profile = discover()[f"bedrock:{base}"]
    fallback = MODEL_RUNTIME_PROFILES["gpt-6.1-terra"]
    limit = bedrock._capabilities(base).output
    assert tuple(getattr(profile, f) for f in OUTPUT_FIELDS) == tuple(min(getattr(fallback, f), limit) for f in OUTPUT_FIELDS)
    assert (profile.request_timeout_seconds, profile.workflow_timeout_seconds) == (180, 420)
    assert profile.reasoning is None


@pytest.mark.parametrize("base", BASES)
def test_all_output_allowances_clamp_and_final_merge_agrees(configured, base):
    family = base.split(".")[0]
    saved = replace(source(family), **dict(zip(OUTPUT_FIELDS, (200000, 300000, 200000, 400000))))
    configured[saved.model_id] = saved
    discovered = discover()
    profile = discovered[f"bedrock:{base}"]
    limit = bedrock._capabilities(base).output
    expected = (16384, 32768, 16384, 49152) if base.startswith("openai.") else (limit,) * 4
    assert tuple(getattr(profile, f) for f in OUTPUT_FIELDS) == expected
    assert registered_model_profiles(ENV, discovered)[profile.model_id] == profile
    assert configured[saved.model_id] == saved


def test_unselected_family_and_other_providers_unchanged(configured):
    native = discover()["bedrock:amazon.nova-micro-v1:0"]
    assert tuple(getattr(native, f) for f in OUTPUT_FIELDS) == (4096, 8192, 4096, 10000)
    assert native.workflow_timeout_seconds == 600
    final = registered_model_profiles(ENV, discover())
    assert all(final[mid] == profile for mid, profile in MODEL_RUNTIME_PROFILES.items())


def test_explicit_override_retains_allowances_but_aws_limits_win(configured):
    native = discover()["bedrock:deepseek.v3.2"]
    override = replace(native, initial_output_tokens=6000, automatic_output_token_ceiling=10000, user_output_token_increment=20000, absolute_output_token_ceiling=30000, workflow_timeout_seconds=321, routing_context_char_ceiling=999999, output_approval_required=False)
    configured[override.model_id] = override
    discovered = discover()
    final = registered_model_profiles(ENV, discovered)[override.model_id]
    assert final == discovered[override.model_id]
    assert tuple(getattr(final, f) for f in OUTPUT_FIELDS) == (6000, 8192, 8192, 8192)
    assert final.workflow_timeout_seconds == 321
    assert final.routing_context_char_ceiling == 327680
    assert not final.output_approval_required
    assert configured[override.model_id] == override


def test_override_ordering_remains_valid(configured):
    native = discover()["bedrock:deepseek.v3.2"]
    configured[native.model_id] = replace(native, initial_output_tokens=6000, automatic_output_token_ceiling=2000, absolute_output_token_ceiling=4000, user_output_token_increment=7000)
    profile = registered_model_profiles(ENV, discover())[native.model_id]
    assert tuple(getattr(profile, f) for f in OUTPUT_FIELDS) == (4000, 4000, 4000, 4000)


def test_smoke_flag_round_trips_and_selects_observed_real_factory(tmp_path, monkeypatch):
    from scripts import smoke_bedrock_provider_real as runner
    from scripts import smoke_bedrock_runtime_settings_real as smoke
    args = smoke.parse_args(["--artifact-dir", str(tmp_path / "run")])
    assert args.verify_runtime_settings
    commands = []
    class Worker:
        pid = 123456789
        def wait(self, **kwargs): return 0
    monkeypatch.setattr(runner.subprocess, "Popen", lambda command, **kwargs: commands.append(command) or Worker())
    monkeypatch.setattr(runner.os, "killpg", lambda *args: None)
    assert runner.run(args) == 0
    forwarded = runner.parse_args(commands[0][2:])
    assert forwarded.verify_runtime_settings
    assert forwarded.models == args.models
    assert forwarded.expected_targets == args.expected_targets
    assert "scripts.smoke_bedrock_runtime_settings_real:build_application" in runner.server_command(8000, verify_runtime_settings=True)


def test_smoke_rejects_mismatched_options_and_missing_factory_evidence(configured, tmp_path):
    from scripts import smoke_bedrock_runtime_settings_real as smoke
    profiles = discover()
    options = {"models": [p.descriptor() for p in profiles.values()]}
    expected = {mid: {name: getattr(p, name) for name in RUNTIME_FIELDS} for mid, p in profiles.items()}
    smoke.assert_runtime_options(options, expected)
    options["models"][0]["initial_output_tokens"] = 1
    with pytest.raises(AssertionError, match="initial_output_tokens"):
        smoke.assert_runtime_options(options, expected)
    with pytest.raises(AssertionError, match="factory"):
        smoke.assert_factory_evidence(tmp_path, list(profiles))


def test_smoke_expectations_are_independent_of_registry_overrides(configured):
    from scripts import smoke_bedrock_runtime_settings_real as smoke
    saved = source("deepseek")
    configured[saved.model_id] = saved
    profiles = registered_model_profiles(ENV, discover())
    profile = profiles["bedrock:deepseek.v3.2"]
    assert smoke.expected_runtime_settings(profile) == {name: getattr(profile, name) for name in RUNTIME_FIELDS}
    override = replace(profile, initial_output_tokens=2000, absolute_output_token_ceiling=90000)
    configured[profile.model_id] = override
    expected = smoke.expected_runtime_settings(override)
    assert expected["initial_output_tokens"] == 8192
    assert expected["absolute_output_token_ceiling"] == 8192


@pytest.mark.parametrize("base", BASES)
def test_real_installed_native_factory_model_uses_aligned_settings(configured, monkeypatch, tmp_path, base):
    import json
    import botocore.session
    from botocore.awsrequest import AWSPreparedRequest
    import langchain_aws.chat_models.bedrock_converse as sdk
    from llm_vllm import build_chat_llm
    from scripts.smoke_bedrock_runtime_settings_real import verify_factory_model, observe_requests
    from scripts.smoke_bedrock_provider_real import Evidence
    client = botocore.session.get_session().create_client("bedrock-runtime", region_name="us-east-1", aws_access_key_id="offline", aws_secret_access_key="offline")
    monkeypatch.setattr(bedrock, "_client", lambda _: client)
    monkeypatch.setattr(sdk, "create_aws_client", lambda **kwargs: client)
    profile = discover()[f"bedrock:{base}"]
    model = build_chat_llm(model_name=profile.model_id, profile=profile, api_key="offline-test-key")
    verified = verify_factory_model(profile, model)
    assert verified["max_tokens"] == profile.initial_output_tokens
    assert verified["request_timeout_seconds"] == profile.request_timeout_seconds
    observe_requests(profile, model, Evidence(tmp_path, {}))
    for operation in ("Converse", "ConverseStream"):
        request = AWSPreparedRequest("POST", f"https://bedrock-runtime.us-east-1.amazonaws.com/model/{profile.served_model_id}/converse-stream", {}, json.dumps({"inferenceConfig": {"maxTokens": model.max_tokens}}), False)
        client.meta.events.emit(f"before-send.bedrock-runtime.{operation}", request=request)
    assert json.loads((tmp_path / f"request-{base}.json").read_text())["max_tokens"] == model.max_tokens
    client.close()


def test_real_installed_kimi_factory_model_uses_standard_settings(tmp_path):
    import asyncio
    import json
    import httpx
    from tests.test_bedrock_openrouter_models import kimi_profile
    from llm_vllm import build_chat_llm
    from scripts.smoke_bedrock_runtime_settings_real import verify_factory_model, assert_sent_request, observe_requests
    from scripts.smoke_bedrock_provider_real import Evidence
    profile = kimi_profile()
    model = build_chat_llm(model_name=profile.model_id, profile=profile, api_key="offline-test-key")
    assert verify_factory_model(profile, model)["max_tokens"] == 16384
    payload = model._get_request_payload("offline check")
    assert payload["max_completion_tokens"] == 16384
    assert_sent_request(profile, payload, payload["model"])
    observe_requests(profile, model, Evidence(tmp_path, {}))
    request = httpx.Request("POST", "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1/chat/completions", json=payload)
    model.root_client._client.event_hooks["request"][-1](request)
    asyncio.run(model.root_async_client._client.event_hooks["request"][-1](request))
    assert json.loads((tmp_path / "request-moonshotai.kimi-k3.1.json").read_text())["max_tokens"] == 16384


def test_smoke_checks_tokens_and_target_at_real_request_boundary(configured):
    from scripts.smoke_bedrock_runtime_settings_real import assert_sent_request
    profile = discover()["bedrock:deepseek.v3.2"]
    valid = {"inferenceConfig": {"maxTokens": 8192}}
    assert_sent_request(profile, valid, "deepseek.v3.2")
    with pytest.raises(AssertionError, match="request.*tokens"):
        assert_sent_request(profile, {"inferenceConfig": {"maxTokens": 1}}, "deepseek.v3.2")
    with pytest.raises(AssertionError, match="request.*target"):
        assert_sent_request(profile, valid, "deepseek.v3.1")
    kimi = replace(profile, remote_model_id="us.moonshotai.kimi-k3.1")
    assert_sent_request(kimi, {"model": "us.moonshotai.kimi-k3.1", "max_tokens": 8192}, "us.moonshotai.kimi-k3.1")


@pytest.mark.parametrize("override", [
    {"inferenceConfig": {"maxTokens": 8192, "temperature": 0.2}},
    {"inferenceConfig": {"maxTokens": 8192, "topP": 0.8}},
    {"additionalModelRequestFields": {"reasoning": {"effort": "low"}}},
    {"additionalModelRequestFields": {"output_config": {"effort": "high"}}},
])
def test_standard_smoke_rejects_nondefault_request_parameters(configured, override):
    from scripts.smoke_bedrock_runtime_settings_real import assert_sent_request
    profile = discover()["bedrock:deepseek.v3.2"]
    with pytest.raises(AssertionError):
        assert_sent_request(profile, {"inferenceConfig": {"maxTokens": 8192}} | override, "deepseek.v3.2")


def test_standard_smoke_detects_stale_local_sonnet_ceiling_before_inference():
    from scripts.smoke_bedrock_runtime_settings_real import assert_runtime_options, expected_runtime_settings
    profile = replace(
        MODEL_RUNTIME_PROFILES["gpt-6.1-terra"], provider="bedrock",
        model_id="bedrock:anthropic.claude-sonnet-5-5", remote_model_id="us.anthropic.claude-sonnet-5-5",
        bedrock_base_model_id="anthropic.claude-sonnet-5-5", absolute_output_token_ceiling=65536,
    )
    expected = expected_runtime_settings(profile)
    with pytest.raises(AssertionError, match="absolute_output_token_ceiling"):
        assert_runtime_options({"models": [profile.descriptor()]}, {profile.model_id: expected})
