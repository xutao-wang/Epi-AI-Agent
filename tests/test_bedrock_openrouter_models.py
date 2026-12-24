"""Offline contracts for OpenRouter profile isolation and AWS-only transport."""
from dataclasses import replace
import json

import pytest
from langchain_core.messages import HumanMessage

from utils import bedrock
from utils.model_availability import registered_model_profiles
from utils.model_runtime_profiles import CustomModelEntry, MODEL_RUNTIME_PROFILES

ENV = {"BEDROCK_API_KEY": "aws-test-key", "BEDROCK_REGION": "us-east-1", "BEDROCK_EXCLUDED_PROVIDERS": "anthropic,openai"}
TARGET = "us." + bedrock.KIMI_PRO
LOCAL = "bedrock:" + bedrock.KIMI_PRO


@pytest.fixture
def source():
    return CustomModelEntry.model_validate({
        "id": "source-example", "provider": "openrouter", "model": "vendor/example",
        "reasoning_effort": "medium", "initial_output_tokens": 16384,
        "automatic_output_token_ceiling": 32768, "user_output_token_increment": 16384,
        "absolute_output_token_ceiling": 49152, "request_timeout_seconds": 180,
        "workflow_timeout_seconds": 420, "routing_context_char_ceiling": 262144,
        "supports_sampling_controls": True, "supports_vision": False,
        "output_approval_required": True, "output_usd_per_million": "19",
    }).to_profile(environ=ENV)


def kimi_profile():
    return replace(MODEL_RUNTIME_PROFILES["gpt-6.1-terra"], model_id=LOCAL, provider="bedrock",
                   reasoning=None, api_key_env="BEDROCK_API_KEY", bedrock_region="us-east-1",
                   remote_model_id=TARGET, bedrock_base_model_id=bedrock.KIMI_PRO)


@pytest.mark.parametrize("target,base", [
    ("us.anthropic.claude-any", None), ("openai.gpt-oss-120b-1:0", None),
    ("arn:aws:bedrock:us-east-1:123:application-inference-profile/opaque", "anthropic.claude-any"),
    ("opaque-application-id", "openai.gpt-6.1-sol"),
])
def test_final_public_catalog_filters_metadata_not_labels(source, monkeypatch, target, base):
    hidden = replace(source, model_id="bedrock:innocent", provider="bedrock", base_url=None,
                     remote_model_id=target, bedrock_base_model_id=base, base_label="Amazon Nova")
    monkeypatch.setattr("utils.model_availability.load_custom_model_profiles", lambda **kw: {hidden.model_id: hidden, source.model_id: source})
    catalog = registered_model_profiles(ENV, {hidden.model_id: hidden})
    assert hidden.model_id not in catalog
    assert catalog[source.model_id] == source
    assert all(catalog[mid] == profile for mid, profile in MODEL_RUNTIME_PROFILES.items())
    assert hidden.model_id in registered_model_profiles({})


def test_discovery_exclusion_applies_to_custom_overrides(tmp_path):
    path = tmp_path / "models.json"
    path.write_text(json.dumps([{"id": "bedrock:innocent", "provider": "bedrock",
        "label": "Amazon Nova", "model": "us.openai.gpt-oss-120b-1:0",
        "supports_tool_calling": True, "supports_streaming": True}]))
    class Catalog:
        def list_foundation_models(self, **kw): return {}
        def list_inference_profiles(self, **kw): return {}
    env = ENV | {"REPORT_AGENT_CUSTOM_MODELS_PATH": str(path)}
    assert bedrock.discover_bedrock_profiles(env, client=Catalog()) == {}
    assert "bedrock:innocent" not in registered_model_profiles(env)


def test_smoke_reexecution_preserves_models_and_exclusions(tmp_path, monkeypatch):
    from scripts import smoke_bedrock_provider_real as smoke
    seen = []
    class Worker:
        pid = 123456789
        def wait(self, **kw): return 0
    def start(command, **kwargs):
        seen.extend(command)
        return Worker()
    monkeypatch.setattr(smoke.subprocess, "Popen", start)
    monkeypatch.setattr(smoke.os, "killpg", lambda *args: None)
    args = smoke.parse_args(["--models", "bedrock:amazon.nova-micro-v1:0", LOCAL,
        "--excluded-providers", "anthropic", "openai", "--artifact-dir", str(tmp_path / "run")])
    assert smoke.run(args) == 0
    inherited = smoke.parse_args(seen[2:])
    assert inherited.models == args.models and inherited.excluded_providers == args.excluded_providers


def test_smoke_catalog_checks_exact_ids_and_excluded_vendors():
    from scripts.smoke_bedrock_provider_real import assert_catalog
    models = ["bedrock:amazon.nova-micro-v1:0", LOCAL]
    options = {"defaults": {"model_name": models[0]}, "models": [{"id": mid, "provider": "bedrock"} for mid in models]}
    assert_catalog(options, models, ["anthropic", "openai"])
    for hidden in ("bedrock:us.anthropic.claude-test", "bedrock:openai.gpt-oss-120b-1:0"):
        bad = {**options, "models": [*options["models"], {"id": hidden, "provider": "bedrock", "label": "Nova"}]}
        with pytest.raises(AssertionError, match="Excluded"):
            assert_catalog(bad, models, ["anthropic", "openai"])
    with pytest.raises(AssertionError, match="unavailable"):
        assert_catalog(options, [*models, "bedrock:google.gemini-3.8-flash"], [])


def test_kimi_smoke_requires_exact_observed_target():
    from scripts.smoke_bedrock_provider_real import assert_completed_state
    state = {"run": {"state": "done"}, "model_name": LOCAL,
        "agent_usage": {"provider": "bedrock", "served_model_id": TARGET + "-different",
                        "input_tokens": 8, "output_tokens": 2},
        "conversation": [{"role": "assistant", "text": "MARKER"}]}
    with pytest.raises(AssertionError, match="target"):
        assert_completed_state(state, LOCAL, "MARKER")


def test_launcher_and_noninteractive_catalog_apply_same_supplied_policy(source, monkeypatch, tmp_path):
    from run_fastapi import configure_and_verify_providers
    from utils.model_availability import model_availability_from_configured_credentials
    monkeypatch.setenv("BEDROCK_EXCLUDED_PROVIDERS", "google,amazon")
    configured = {source.model_id: source}
    monkeypatch.setattr(bedrock, "load_custom_model_profiles", lambda **kw: configured)
    monkeypatch.setattr("utils.model_availability.load_custom_model_profiles", lambda **kw: configured)
    class Catalog:
        def list_foundation_models(self, **kw):
            return {"modelSummaries": [{"modelId": mid, "inputModalities": ["TEXT"],
                "outputModalities": ["TEXT"], "responseStreamingSupported": True,
                "inferenceTypesSupported": ["ON_DEMAND"]}
                for mid in ("amazon.nova-micro-v1:0", "anthropic.claude-3-haiku-20240307-v1:0", "deepseek.v3.2")]}
        def list_inference_profiles(self, **kw): return {}
    monkeypatch.setattr(bedrock, "_client", lambda settings: Catalog())
    noninteractive = model_availability_from_configured_credentials(ENV)
    launcher = configure_and_verify_providers(project_root=tmp_path, environ=dict(ENV),
        verifier=lambda *a, **kw: pytest.fail("Unexpected provider verification"), output_fn=lambda value: None)
    assert launcher.available_model_ids == noninteractive.available_model_ids
    assert set(launcher.available_model_ids) == {"bedrock:amazon.nova-micro-v1:0", "bedrock:deepseek.v3.2"}
    assert launcher.registered_profiles["bedrock:deepseek.v3.2"].reasoning is None


def test_kimi_transport_preserves_tools_results_streaming_and_usage(monkeypatch):
    import httpx
    from langchain_core.messages import ToolMessage
    from llm_vllm import build_chat_llm
    from utils import bedrock_chat_completions
    seen = []
    replies = [
        {"choices": [{"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": None,
            "tool_calls": [{"id": "call-1", "type": "function", "function": {"name": "check", "arguments": "{}"}}]}}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}},
    ]
    def transport(request):
        body = json.loads(request.content)
        seen.append((request, body))
        if not body.get("stream"):
            return httpx.Response(200, json={"id": "chat-1", "object": "chat.completion", "created": 0, "model": TARGET, **replies[0]})
        chunks = [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "READY"}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 15, "completion_tokens": 2, "total_tokens": 17}},
        ]
        data = "".join("data: " + json.dumps({"id": "chat-2", "object": "chat.completion.chunk", "created": 0, "model": TARGET, **chunk}) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=data)
    original = bedrock_chat_completions.BedrockChatCompletions
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        monkeypatch.setattr(bedrock_chat_completions, "BedrockChatCompletions", lambda **kw: original(http_client=client, **kw))
        llm = build_chat_llm(model_name=LOCAL, profile=kimi_profile(), api_key=ENV["BEDROCK_API_KEY"])
        bound = llm.bind_tools([{"name": "check", "description": "check", "parameters": {"type": "object", "properties": {}}}], parallel_tool_calls=True)
        reply = bound.invoke([HumanMessage(content="check")])
        assert reply.tool_calls[0]["name"] == "check" and reply.tool_calls[0]["id"] == "call-1"
        assert reply.usage_metadata["input_tokens"] == 9
        chunks = list(bound.stream([HumanMessage(content="check"), reply, ToolMessage(content="checked", tool_call_id="call-1")]))
        final = chunks[0]
        for chunk in chunks[1:]: final += chunk
        assert final.content == "READY"
        assert {key: final.usage_metadata[key] for key in ("input_tokens", "output_tokens", "total_tokens")} == {"input_tokens": 15, "output_tokens": 2, "total_tokens": 17}
    for request, body in seen:
        assert str(request.url) == "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer aws-test-key"
        assert "reasoning_effort" not in body and body["parallel_tool_calls"] is True
    assert seen[1][1]["messages"][-1] == {"role": "tool", "content": "checked", "tool_call_id": "call-1"}
    assert seen[1][1]["stream_options"]["include_usage"] is True


@pytest.mark.parametrize("saved_policy", ["", "anthropic,openai"])
def test_smoke_exclusions_assert_saved_policy_without_overriding_it(tmp_path, monkeypatch, saved_policy):
    import time
    from scripts import smoke_bedrock_provider_real as smoke
    captured = {}
    monkeypatch.setattr(smoke, "available_port", lambda: 8077)
    monkeypatch.setenv("BEDROCK_EXCLUDED_PROVIDERS", saved_policy)
    monkeypatch.setattr("utils.env_loader.load_app_environment", lambda *a: None)
    monkeypatch.setattr("scripts.verify_working_demo_delivery.collect_delivery_violations", lambda *a: [])
    monkeypatch.setattr(smoke.signal, "signal", lambda *a: None)
    monkeypatch.setattr(smoke.signal, "setitimer", lambda *a: None)
    def start(command, **kwargs):
        captured.update(kwargs["env"])
        raise RuntimeError("Stop offline before launching the real server")
    monkeypatch.setattr(smoke.subprocess, "Popen", start)
    args = smoke.parse_args(["--worker", "--artifact-dir", str(tmp_path), "--deadline", str(time.monotonic() + 30), "--excluded-providers", "anthropic", "openai"])
    assert smoke.worker(args) == 1
    assert captured["BEDROCK_EXCLUDED_PROVIDERS"] == saved_policy


@pytest.mark.parametrize("base,allowed", [
    ("anthropic.claude-3-haiku-20240307-v1:0", False),
    ("openai.gpt-6.1-sol", False),
    ("amazon.nova-micro-v1:0", True),
    (None, False),
])
def test_review_opaque_custom_targets_resolve_and_survive_final_merge(source, monkeypatch, caplog, base, allowed):
    alias = CustomModelEntry.model_validate({"id": "bedrock:application-alias", "provider": "bedrock",
        "model": "opaque-application-target", "supports_tool_calling": True,
        "supports_streaming": True}).to_profile(environ=ENV)
    configured = {alias.model_id: alias, source.model_id: source}
    monkeypatch.setattr(bedrock, "load_custom_model_profiles", lambda **kw: configured)
    monkeypatch.setattr("utils.model_availability.load_custom_model_profiles", lambda **kw: configured)
    class Catalog:
        def list_foundation_models(self, **kw):
            return {"modelSummaries": [{"modelId": "amazon.nova-micro-v1:0", "inputModalities": ["TEXT"],
                "outputModalities": ["TEXT"], "responseStreamingSupported": True,
                "inferenceTypesSupported": ["ON_DEMAND"]}]}
        def list_inference_profiles(self, **kw):
            return {"inferenceProfileSummaries": [{"inferenceProfileId": alias.served_model_id,
                "status": "ACTIVE", "type": "APPLICATION", "models": [{"modelArn":
                    f"arn:aws:bedrock:us-east-1::foundation-model/{base}"}]}]} if base else {}
    discovered = bedrock.discover_bedrock_profiles(ENV, client=Catalog())
    catalog = registered_model_profiles(ENV, discovered)
    for profiles in (discovered, catalog):
        assert "bedrock:amazon.nova-micro-v1:0" in profiles
        assert (alias.model_id in profiles) is allowed
        if allowed:
            assert profiles[alias.model_id].bedrock_base_model_id == base
            assert profiles[alias.model_id].served_model_id == alias.served_model_id
            assert profiles[alias.model_id].initial_output_tokens == alias.initial_output_tokens
    assert catalog[source.model_id] == source
    if base is None:
        assert "bedrock_base_model_id" in caplog.text
        assert alias.model_id in registered_model_profiles({})


def test_review_unresolved_custom_target_requires_usable_base_metadata(source, monkeypatch):
    alias = replace(source, model_id="bedrock:custom", provider="bedrock", base_url=None,
                    remote_model_id="opaque-application-target", bedrock_base_model_id="also-opaque")
    monkeypatch.setattr("utils.model_availability.load_custom_model_profiles", lambda **kw: {alias.model_id: alias})
    assert alias.model_id not in registered_model_profiles(ENV)
    allowed = replace(alias, bedrock_base_model_id="amazon.nova-micro-v1:0")
    monkeypatch.setattr("utils.model_availability.load_custom_model_profiles", lambda **kw: {allowed.model_id: allowed})
    assert registered_model_profiles(ENV)[allowed.model_id] == replace(
        allowed, initial_output_tokens=10000, automatic_output_token_ceiling=10000,
        user_output_token_increment=10000, absolute_output_token_ceiling=10000,
        routing_context_char_ceiling=256000, context_window_tokens=128_000,
    )


@pytest.mark.parametrize("base,target,allowed", [
    ("openai.gpt-6.1-sol", "us.openai.gpt-6.1-sol", True),
    ("anthropic.claude-3-haiku-20240307-v1:0", "eu.anthropic.claude-3-haiku-20240307-v1:0", True),
    ("openai.gpt-6.1-sol", "us.openai.gpt-6.1-terra", False),
    ("openai.gpt-6.1-sol", "arbitrary.openai.gpt-6.1-sol", False),
    ("vendor.unknown", "us.vendor.unknown", False),
    ("vendor.unknown", "vendor.unknown", True),
])
def test_review_smoke_accepts_only_applicable_exact_geographic_targets(base, target, allowed):
    from scripts.smoke_bedrock_provider_real import assert_completed_state
    state = {"run": {"state": "done"}, "model_name": f"bedrock:{base}",
        "agent_usage": {"provider": "bedrock", "served_model_id": target,
                        "input_tokens": 8, "output_tokens": 2},
        "conversation": [{"role": "assistant", "text": "MARKER"}]}
    if allowed:
        assert_completed_state(state, state["model_name"], "MARKER")
    else:
        with pytest.raises(AssertionError, match="target"):
            assert_completed_state(state, state["model_name"], "MARKER")


def test_review_canonical_custom_and_non_bedrock_profiles_remain_intact(source, monkeypatch):
    canonical = replace(source, model_id="bedrock:configured", provider="bedrock", base_url=None,
                        remote_model_id="us.vendor.exact-model-v1:0")
    configured = {source.model_id: source, canonical.model_id: canonical}
    monkeypatch.setattr("utils.model_availability.load_custom_model_profiles", lambda **kw: configured)
    catalog = registered_model_profiles(ENV)
    assert catalog[source.model_id] == source
    assert catalog[canonical.model_id] == canonical
