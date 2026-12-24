"""Native Bedrock contracts; AWS calls are isolated at the client boundary."""
from dataclasses import replace
import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage


@pytest.fixture(autouse=True)
def offline_catalog(monkeypatch, tmp_path):
    # Offline catalog assertions must not import operator-added live profiles.
    monkeypatch.setattr("utils.model_runtime_profiles.DEFAULT_CUSTOM_MODELS_PATH", tmp_path / "custom_models.json")


def bedrock():
    from utils import bedrock as module
    return module


ENV = {"BEDROCK_API_KEY": "unit-secret", "BEDROCK_REGION": "us-east-1"}
NOVA = "amazon.nova-micro-v1:0"
CLAUDE = "anthropic.claude-haiku-4-5-20251001-v1:0"


def model(model_id, **kw):
    return {"modelId": model_id, "modelName": model_id, "providerName": model_id.split('.')[0],
            "inputModalities": ["TEXT"], "outputModalities": ["TEXT"],
            "responseStreamingSupported": True, "inferenceTypesSupported": ["ON_DEMAND"], **kw}


def inference(target, base, **kw):
    return {"inferenceProfileId": target, "status": "ACTIVE", "type": "SYSTEM_DEFINED",
            "models": [{"modelArn": f"arn:aws:bedrock:us-east-1::foundation-model/{base}"}], **kw}


class CatalogClient:
    def __init__(self):
        self.calls = []

    def list_foundation_models(self, **kwargs):
        self.calls.append(("models", kwargs))
        return {"modelSummaries": [model(NOVA), model(CLAUDE, inferenceTypesSupported=[]),
                model("amazon.titan-text-express-v1"), model("amazon.nova-sonic-v1:0"),
                model("amazon.nova-lite-v1:0", responseStreamingSupported=False),
                model("amazon.nova-pro-v1:0", outputModalities=["IMAGE"])]}

    def list_inference_profiles(self, **kwargs):
        self.calls.append(("profiles", kwargs))
        if kwargs.get("nextToken"):
            return {"inferenceProfileSummaries": [inference(f"us.{CLAUDE}", CLAUDE)]}
        return {"inferenceProfileSummaries": [inference(f"global.{CLAUDE}", CLAUDE)], "nextToken": "page-2"}


def discovered():
    return bedrock().discover_bedrock_profiles(ENV, client=CatalogClient())


def test_explicit_settings_and_standard_aliases(monkeypatch):
    monkeypatch.setenv("BEDROCK_REGION", "wrong-process-region")
    settings = bedrock().resolve_bedrock_settings(ENV)
    assert settings.region == "us-east-1"
    assert settings.api_key == "unit-secret"
    assert "unit-secret" not in repr(settings)
    settings = bedrock().resolve_bedrock_settings({"AWS_BEARER_TOKEN_BEDROCK": "alias", "AWS_DEFAULT_REGION": "us-west-2"})
    assert (settings.api_key, settings.region) == ("alias", "us-west-2")
    assert bedrock().resolve_bedrock_settings(ENV | {"AWS_REGION": "us-west-2"}).region == "us-east-1"


@pytest.mark.parametrize("env,match", [({}, "BEDROCK_API_KEY"), ({"BEDROCK_API_KEY": "x"}, "BEDROCK_REGION"),
    (ENV | {"BEDROCK_REGION": "us-east-1.evil.test/"}, "region")])
def test_missing_or_invalid_settings_fail_without_secrets(env, match):
    with pytest.raises(ValueError, match=match):
        bedrock().resolve_bedrock_settings(env)


def test_discovery_paginates_and_prefers_observed_geographic_target():
    client = CatalogClient()
    profiles = bedrock().discover_bedrock_profiles(ENV, client=client)
    profile = profiles[f"bedrock:{NOVA}"]
    assert profile.provider == "bedrock"
    assert profile.provider_label == "Amazon Bedrock"
    assert profile.supports_mid_conversation_system is False
    assert profile.served_model_id == NOVA
    assert profile.bedrock_region == "us-east-1"
    assert profiles[f"bedrock:{CLAUDE}"].served_model_id == f"us.{CLAUDE}"
    assert profiles[f"bedrock:{CLAUDE}"].label == CLAUDE
    assert profiles[f"bedrock:global.{CLAUDE}"].label == CLAUDE
    assert profiles[f"bedrock:global.{CLAUDE}"].served_model_id == f"global.{CLAUDE}"
    assert "US routing" in profiles[f"bedrock:{CLAUDE}"].summary
    assert "Global routing" in profiles[f"bedrock:global.{CLAUDE}"].summary
    assert ("profiles", {"nextToken": "page-2"}) in client.calls
    assert all("unit-secret" not in json.dumps(p.descriptor()) for p in profiles.values())


def test_discovery_filters_models_without_converse_tools_text_or_streaming():
    assert set(discovered()) == {f"bedrock:{NOVA}", f"bedrock:{CLAUDE}", f"bedrock:global.{CLAUDE}"}


def test_no_global_automatic_fallback_or_invented_profile():
    client = CatalogClient()
    client.list_inference_profiles = lambda **kw: {"inferenceProfileSummaries": [inference(f"global.{CLAUDE}", CLAUDE)]}
    profiles = bedrock().discover_bedrock_profiles(ENV, client=client)
    assert f"bedrock:{CLAUDE}" not in profiles
    assert f"bedrock:global.{CLAUDE}" in profiles


def test_authenticated_sdk_client_uses_bearer_and_fixed_aws_endpoint(monkeypatch):
    from langchain_aws import utils
    captured = {}
    monkeypatch.setattr(utils, "create_aws_client", lambda **kw: captured.update(kw) or CatalogClient())
    profiles = bedrock().discover_bedrock_profiles(ENV)
    assert profiles
    assert captured["api_key"].get_secret_value() == "unit-secret"
    assert captured["region_name"] == "us-east-1"
    assert captured["service_name"] == "bedrock"
    assert captured["endpoint_url"] == "https://bedrock.us-east-1.amazonaws.com"
    assert captured["config"].retries["total_max_attempts"] == 1


def test_public_factory_builds_converse_with_profile_target_and_limits(monkeypatch):
    import langchain_aws
    from llm_vllm import build_chat_llm
    captured = {}
    monkeypatch.setattr(langchain_aws, "ChatBedrockConverse", lambda **kw: captured.update(kw) or captured)
    profile = discovered()[f"bedrock:{CLAUDE}"]
    build_chat_llm(model_name=profile.model_id, profile=profile, api_key="unit-secret", temperature=.2, top_p=.8)
    assert captured["model"] == f"us.{CLAUDE}"
    assert captured["region_name"] == "us-east-1"
    assert captured["api_key"].get_secret_value() == "unit-secret"
    assert captured["max_tokens"] == profile.initial_output_tokens
    assert captured["config"].read_timeout == profile.request_timeout_seconds
    assert captured["config"].retries["total_max_attempts"] == 3
    assert captured["temperature"] == .2
    assert "top_p" not in captured


def test_alias_key_is_available_to_application_and_factory(monkeypatch):
    from api.app import _provider_key
    from llm_vllm import resolve_provider_api_key
    env = {"AWS_BEARER_TOKEN_BEDROCK": "alias", "AWS_REGION": "us-east-1"}
    profile = discovered()[f"bedrock:{NOVA}"]
    monkeypatch.delenv("BEDROCK_API_KEY", raising=False)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "alias")
    assert _provider_key(profile, env) == "alias"
    assert resolve_provider_api_key(profile) == "alias"


def test_noninteractive_catalog_discovers_bedrock_and_validates_public_options(monkeypatch):
    from utils.model_availability import model_availability_from_configured_credentials
    from api.schemas import ModelOption
    profiles = discovered()
    monkeypatch.setattr(bedrock(), "discover_bedrock_profiles", lambda environ: profiles)
    catalog = model_availability_from_configured_credentials(ENV)
    assert catalog.available_model_ids
    assert all(model_id.startswith("bedrock:") for model_id in catalog.available_model_ids)
    option = ModelOption.model_validate(catalog.registered_profiles[catalog.default_model_id].descriptor())
    assert option.provider == "bedrock"


def test_terminal_startup_uses_same_discovery_and_does_not_check_other_providers(tmp_path):
    from run_fastapi import configure_and_verify_providers
    seen = []
    catalog = configure_and_verify_providers(project_root=tmp_path, environ=dict(ENV),
        bedrock_discoverer=lambda env: seen.append(dict(env)) or discovered(),
        verifier=lambda *a, **kw: pytest.fail("Bedrock was routed through a different provider"),
        input_fn=lambda _: pytest.fail("Unexpected prompt"), output_fn=lambda _: None)
    assert seen and catalog.default_model_id.startswith("bedrock:")


def test_operator_registered_bedrock_override_uses_native_profile(tmp_path):
    from utils.model_runtime_profiles import load_custom_model_profiles
    path = tmp_path / "models.json"
    path.write_text(json.dumps([{"id": "bedrock:new-model", "provider": "bedrock", "model": "us.vendor.new-model-v1:0",
        "bedrock_region": "us-east-1", "supports_tool_calling": True, "supports_streaming": True,
        "supports_sampling_controls": False}]))
    profile = load_custom_model_profiles(path)["bedrock:new-model"]
    assert profile.provider == "bedrock"
    assert profile.served_model_id == "us.vendor.new-model-v1:0"
    assert profile.api_key_env == "BEDROCK_API_KEY"
    assert profile.supports_mid_conversation_system is False


@pytest.mark.parametrize("reason,status,expected", [("max_tokens","incomplete","max_output_tokens"),
    ("end_turn","complete",None),("tool_use","complete",None),("content_filtered","incomplete","content_filter"),
    ("guardrail_intervened","incomplete","content_filter"),("model_context_window_exceeded","incomplete","model_context_window_exceeded")])
def test_converse_stop_reasons_and_usage(reason,status,expected):
    from epi_agent.model_responses import observe_model_response
    observed = observe_model_response(AIMessage(content="hello", id="run-unit", response_metadata={
        "stopReason": reason, "ResponseMetadata": {"RequestId": "aws-request"}, "model_name": NOVA},
        usage_metadata={"input_tokens": 12, "output_tokens": 3, "total_tokens": 15}))
    assert (observed.status, observed.incomplete_reason) == (status, expected)
    assert observed.provider_request_id == "aws-request"
    assert (observed.input_tokens, observed.output_tokens) == (12,3)


@pytest.mark.parametrize("aws_code,public_code", [("UnrecognizedClientException","PROVIDER_AUTHENTICATION_FAILED"),
    ("AccessDeniedException","PROVIDER_ACCESS_DENIED"),("ThrottlingException","PROVIDER_RATE_LIMITED"),
    ("ResourceNotFoundException","PROVIDER_MODEL_UNAVAILABLE"),("ModelTimeoutException","MODEL_REQUEST_TIMEOUT"),
    ("ServiceUnavailableException","PROVIDER_MODEL_UNAVAILABLE"),("ValidationException","PROVIDER_MODEL_UNAVAILABLE")])
def test_native_errors_are_actionable_and_do_not_echo_provider_body(aws_code,public_code):
    from botocore.exceptions import ClientError
    from utils.provider_errors import classify_llm_error
    code, message = classify_llm_error(ClientError({"Error":{"Code":aws_code,"Message":"unit-secret"}},"Converse"))
    assert code == public_code
    assert "unit-secret" not in message


def test_observed_geographic_profile_wins_over_foundation_on_demand_flag():
    client = CatalogClient()
    client.list_inference_profiles = lambda **kw: {"inferenceProfileSummaries": [inference(f"us.{NOVA}", NOVA)]}
    profile = bedrock().discover_bedrock_profiles(ENV, client=client)[f"bedrock:{NOVA}"]
    assert profile.served_model_id == f"us.{NOVA}"


@pytest.mark.parametrize("model_id", ["openai.gpt-6.1-terra", "openai.gpt-6.1-sol"])
def test_gpt61_converse_candidate_has_bounded_reasoning_without_sampling(model_id):
    client = CatalogClient()
    client.list_foundation_models = lambda **kw: {"modelSummaries": [model(model_id)]}
    client.list_inference_profiles = lambda **kw: {"inferenceProfileSummaries": [inference(f"us.{model_id}", model_id)]}
    profile = bedrock().discover_bedrock_profiles(ENV, client=client)[f"bedrock:{model_id}"]
    assert profile.served_model_id == f"us.{model_id}"
    assert profile.supports_sampling_controls is False
    assert profile.reasoning is None


def test_anthropic_onboarding_error_explains_access_setup():
    from botocore.exceptions import ClientError
    from utils.provider_errors import classify_llm_error
    code, message = classify_llm_error(ClientError({"Error": {"Code": "ResourceNotFoundException",
        "Message": "Model use case details have not been submitted for this account."}}, "Converse"))
    assert code == "PROVIDER_ACCESS_DENIED"
    assert "use-case" in message


def test_terminal_bedrock_menu_verifies_and_persists_region(tmp_path, monkeypatch):
    import run_fastapi
    seen = []
    monkeypatch.setattr(bedrock(), "discover_bedrock_profiles", lambda env: seen.append(dict(env)) or {"ok": object()})
    monkeypatch.setattr(run_fastapi, "remove_local_env_values", lambda *a: None)
    saved = []
    env = {}
    answers = iter(["9", "us-east-1"])
    run_fastapi._configure_provider_menu(project_root=tmp_path, environ=env, input_fn=lambda _: next(answers),
        getpass_fn=lambda _: "unit-secret", verifier=lambda *a, **kw: pytest.fail("Wrong verifier"),
        persist=lambda root, values: saved.append(values), output_fn=lambda _: None, force=False)
    assert env == ENV
    assert seen and saved == [ENV]


def test_terminal_remove_bedrock_removes_both_key_aliases_and_region(tmp_path, monkeypatch):
    import run_fastapi
    removed = []
    monkeypatch.setattr(run_fastapi, "remove_local_env_values", lambda root, keys: removed.append(keys))
    env = ENV | {"AWS_BEARER_TOKEN_BEDROCK": "unit-secret", "OPENAI_API_KEY": "keep"}
    answers = iter(["10"])
    run_fastapi._configure_provider_menu(project_root=tmp_path, environ=env, input_fn=lambda _: next(answers),
        getpass_fn=lambda _: pytest.fail("Unexpected prompt"), verifier=lambda *a, **kw: None,
        persist=lambda *a: None, output_fn=lambda _: None, force=True)
    assert env == {"OPENAI_API_KEY": "keep"}
    assert removed == [{"BEDROCK_API_KEY", "AWS_BEARER_TOKEN_BEDROCK", "BEDROCK_REGION"}]


def test_converse_real_sdk_preserves_tool_calls_results_and_streaming(monkeypatch):
    from langchain_aws import ChatBedrockConverse
    from llm_vllm import build_chat_llm
    from epi_agent.model_responses import observe_model_response
    profile = discovered()[f"bedrock:{NOVA}"]
    requests = []
    class Runtime:
        def converse(self, **kwargs):
            requests.append(kwargs)
            return {"output": {"message": {"role": "assistant", "content": [{"toolUse": {"toolUseId": "call-1", "name": "lookup", "input": {"query": "x"}}}]}},
                "stopReason": "tool_use", "usage": {"inputTokens": 12, "outputTokens": 4, "totalTokens": 16},
                "metrics": {"latencyMs": 1}, "ResponseMetadata": {"RequestId": "aws-unit"}}
        def converse_stream(self, **kwargs):
            requests.append(kwargs)
            return {"stream": iter([
                {"messageStart": {"role": "assistant"}},
                {"contentBlockDelta": {"delta": {"text": "done"}, "contentBlockIndex": 0}},
                {"contentBlockStop": {"contentBlockIndex": 0}},
                {"messageStop": {"stopReason": "end_turn"}},
                {"metadata": {"usage": {"inputTokens": 20, "outputTokens": 2, "totalTokens": 22}, "metrics": {"latencyMs": 1}}}
            ])}
    runtime = Runtime()
    # Real supported adapter with only AWS transport isolated.
    monkeypatch.setattr("langchain_aws.chat_models.bedrock_converse.create_aws_client", lambda **kw: runtime)
    llm = build_chat_llm(model_name=profile.model_id, profile=profile, api_key="unit-secret")
    assert isinstance(llm, ChatBedrockConverse)
    tool = {"name": "lookup", "description": "Lookup a query", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}
    bound = llm.bind_tools([tool])
    response = bound.invoke([SystemMessage("system"), HumanMessage("lookup")])
    assert response.tool_calls[0]["id"] == "call-1"
    assert response.tool_calls[0]["args"] == {"query": "x"}
    observed = observe_model_response(response)
    assert observed.provider_request_id == "aws-unit"
    assert (observed.input_tokens, observed.output_tokens) == (12,4)
    chunks = list(bound.stream([SystemMessage("system"), HumanMessage("lookup"), response, ToolMessage(content="result", tool_call_id="call-1")]))
    merged = chunks[0]
    for chunk in chunks[1:]:
        merged += chunk
    assert merged.usage_metadata["input_tokens"] == 20
    assert any("toolResult" in block for message in requests[-1]["messages"] for block in message["content"])
    assert requests[0]["system"] == [{"text": "system"}]


def test_unknown_compatible_model_can_be_enabled_by_operator_after_authenticated_discovery(tmp_path):
    path = tmp_path / "custom.json"
    path.write_text(json.dumps([{"id": "bedrock:future", "provider": "bedrock", "model": "us.vendor.future",
        "supports_tool_calling": True, "supports_streaming": True}]))
    env = ENV | {"REPORT_AGENT_CUSTOM_MODELS_PATH": str(path)}
    client = CatalogClient()
    client.list_foundation_models = lambda **kw: {"modelSummaries": []}
    profiles = bedrock().discover_bedrock_profiles(env, client=client)
    assert profiles["bedrock:future"].served_model_id == "us.vendor.future"
    assert profiles["bedrock:future"].bedrock_region == "us-east-1"


def test_override_in_another_region_is_not_declared_verified(tmp_path):
    path = tmp_path / "custom.json"
    path.write_text(json.dumps([{"id": "bedrock:future", "provider": "bedrock", "model": "us.vendor.future",
        "bedrock_region": "us-west-2", "supports_tool_calling": True, "supports_streaming": True}]))
    profiles = bedrock().discover_bedrock_profiles(ENV | {"REPORT_AGENT_CUSTOM_MODELS_PATH": str(path)}, client=CatalogClient())
    assert "bedrock:future" not in profiles


def test_sdk_signs_discovery_with_bearer_and_never_redirects_to_environment_endpoint(monkeypatch):
    from utils.bedrock import _client, resolve_bedrock_settings
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://untrusted.invalid")
    monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK", "https://untrusted.invalid")
    client = _client(resolve_bedrock_settings(ENV))
    class StopBeforeNetwork(Exception):
        pass
    def intercept(request, **kwargs):
        assert request.url.startswith("https://bedrock.us-east-1.amazonaws.com/")
        header = request.headers["Authorization"]
        assert header == b"Bearer unit-secret" or header == "Bearer unit-secret"
        raise StopBeforeNetwork
    client.meta.events.register("before-send", intercept)
    with pytest.raises(StopBeforeNetwork):
        client.list_foundation_models(byOutputModality="TEXT")


def test_discovery_access_errors_are_sanitized():
    from botocore.exceptions import ClientError
    from utils.provider_startup import ProviderCredentialError
    client = CatalogClient()
    def denied(**kwargs):
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "unit-secret"}}, "ListFoundationModels")
    client.list_foundation_models = denied
    with pytest.raises(ProviderCredentialError) as caught:
        bedrock().discover_bedrock_profiles(ENV, client=client)
    assert "unit-secret" not in str(caught.value)
    assert "permission" in str(caught.value)


def test_catalog_pagination_cannot_repeat_forever():
    client = CatalogClient()
    client.list_inference_profiles = lambda **kw: {"nextToken": "same"}
    with pytest.raises(ValueError, match="repeated"):
        bedrock().discover_bedrock_profiles(ENV, client=client)
    assert len(client.calls) == 1


def test_bedrock_tool_schemas_inline_local_references():
    from types import SimpleNamespace
    from epi_agent.runtime import _model_tool_schemas
    seen = []
    registry = SimpleNamespace(model_schemas=lambda **kw: seen.append(kw) or [])
    config = SimpleNamespace(registry=registry, model_profile=discovered()[f"bedrock:{NOVA}"])
    assert _model_tool_schemas(config, {}) == []
    assert seen == [{"inline_local_references": True}]


def test_claude_sampling_never_sends_temperature_and_top_p_together(monkeypatch):
    import langchain_aws
    from llm_vllm import build_chat_llm
    captured = {}
    monkeypatch.setattr(langchain_aws, "ChatBedrockConverse", lambda **kw: captured.update(kw) or captured)
    profile = discovered()[f"bedrock:{CLAUDE}"]
    build_chat_llm(model_name=profile.model_id, profile=profile, api_key="unit-secret", temperature=.2, top_p=.8)
    assert captured["temperature"] == .2
    assert "top_p" not in captured


def test_claude_sonnet5_profile_and_adaptive_reasoning_fields(monkeypatch):
    import langchain_aws
    from llm_vllm import build_chat_llm
    model_id = "anthropic.claude-sonnet-5"
    client = CatalogClient()
    client.list_foundation_models = lambda **kw: {"modelSummaries": [model(model_id, inputModalities=["TEXT", "IMAGE"])]}
    client.list_inference_profiles = lambda **kw: {"inferenceProfileSummaries": [inference(f"us.{model_id}", model_id)]}
    profile = bedrock().discover_bedrock_profiles(ENV, client=client)[f"bedrock:{model_id}"]
    assert profile.context_window_tokens == 1_000_000
    assert profile.absolute_output_token_ceiling == 128_000
    assert profile.supports_sampling_controls is False
    assert profile.reasoning.mode == "adaptive"
    captured = {}
    monkeypatch.setattr(langchain_aws, "ChatBedrockConverse", lambda **kw: captured.update(kw) or captured)
    build_chat_llm(model_name=profile.model_id, profile=profile, api_key="unit-secret", temperature=.2, top_p=.8)
    assert captured["additional_model_request_fields"] == {"thinking": {"type": "adaptive"}, "output_config": {"effort": "medium"}}
    assert captured["supports_tool_choice_values"] == ("auto",)
    assert "temperature" not in captured and "top_p" not in captured


def test_application_inference_profiles_are_explicit_choices():
    client = CatalogClient()
    client.list_inference_profiles = lambda **kw: {"inferenceProfileSummaries": [
        inference("my-application-id", NOVA, type="APPLICATION")
    ]}
    profiles = bedrock().discover_bedrock_profiles(ENV, client=client)
    assert profiles[f"bedrock:{NOVA}"].served_model_id == NOVA
    assert profiles["bedrock:my-application-id"].served_model_id == "my-application-id"
    assert profiles["bedrock:my-application-id"].label == NOVA
    assert "Application routing" in profiles["bedrock:my-application-id"].summary


def test_bedrock_only_catalog_defaults_to_nova_micro_independent_of_order():
    from utils.model_availability import build_model_availability, profile_endpoint
    profiles = discovered()
    profiles = {key: profiles[key] for key in reversed(profiles)}
    catalog = build_model_availability(ENV, {profile_endpoint(p) for p in profiles.values()}, profiles)
    assert catalog.default_model_id == f"bedrock:{NOVA}"
    assert catalog.title_model_id == f"bedrock:{NOVA}"


@pytest.mark.parametrize("model_id", [
    CLAUDE,
    "anthropic.claude-sonnet-4-20250514-v1:0",
    "anthropic.claude-opus-4-1-20250805-v1:0",
    "anthropic.claude-sonnet-4-5-20250929-v1:0",
    "anthropic.claude-sonnet-4-6",
])
def test_review_modern_claude_on_demand_does_not_enable_bare_target(model_id):
    client = CatalogClient()
    client.list_foundation_models = lambda **kw: {"modelSummaries": [model(model_id)]}
    client.list_inference_profiles = lambda **kw: {"inferenceProfileSummaries": [inference(f"global.{model_id}", model_id)]}
    profiles = bedrock().discover_bedrock_profiles(ENV, client=client)
    assert set(profiles) == {f"bedrock:global.{model_id}"}


def test_review_older_claude_keeps_supported_direct_route():
    model_id = "anthropic.claude-3-haiku-20240307-v1:0"
    client = CatalogClient()
    client.list_foundation_models = lambda **kw: {"modelSummaries": [model(model_id)]}
    client.list_inference_profiles = lambda **kw: {"inferenceProfileSummaries": []}
    profiles = bedrock().discover_bedrock_profiles(ENV, client=client)
    assert profiles[f"bedrock:{model_id}"].served_model_id == model_id


@pytest.mark.parametrize("region,prefix", [("ap-northeast-1", "jp"), ("ap-northeast-3", "jp"),
    ("ap-southeast-2", "au"), ("ap-southeast-4", "au"), ("ap-south-1", "in"), ("ap-south-2", "in")])
@pytest.mark.parametrize("has_country_target", [True, False])
def test_review_country_geo_preference_and_observed_apac_fallback(region, prefix, has_country_target):
    client = CatalogClient()
    client.list_foundation_models = lambda **kw: {"modelSummaries": [model(CLAUDE)]}
    targets = [inference(f"apac.{CLAUDE}", CLAUDE)]
    if has_country_target:
        targets.append(inference(f"{prefix}.{CLAUDE}", CLAUDE))
    client.list_inference_profiles = lambda **kw: {"inferenceProfileSummaries": targets}
    profiles = bedrock().discover_bedrock_profiles(ENV | {"BEDROCK_REGION": region}, client=client)
    chosen = prefix if has_country_target else "apac"
    assert profiles[f"bedrock:{CLAUDE}"].served_model_id == f"{chosen}.{CLAUDE}"


def test_review_global_choices_stay_selectable_but_cannot_be_default_or_title():
    from utils.model_availability import build_model_availability, profile_endpoint
    profiles = discovered()
    # No Nova default can mask a wrong global-first fallback in this contract.
    profiles = {key: profiles[key] for key in (f"bedrock:global.{CLAUDE}", f"bedrock:{CLAUDE}")}
    catalog = build_model_availability(ENV, {profile_endpoint(p) for p in profiles.values()}, profiles)
    assert f"bedrock:global.{CLAUDE}" in catalog.available_model_ids
    assert catalog.default_model_id == f"bedrock:{CLAUDE}"
    assert catalog.title_model_id == f"bedrock:{CLAUDE}"


def test_review_auto_discovered_global_only_catalog_requires_explicit_configuration():
    from utils.model_availability import build_model_availability, profile_endpoint
    profile = discovered()[f"bedrock:global.{CLAUDE}"]
    with pytest.raises(ValueError, match="explicit.*global|global.*explicit"):
        build_model_availability(ENV, {profile_endpoint(profile)}, {profile.model_id: profile})


def test_review_operator_registered_global_target_can_be_the_default(tmp_path):
    from utils.model_availability import build_model_availability, profile_endpoint
    path = tmp_path / "models.json"
    path.write_text(json.dumps([{"id": "bedrock:explicit-global", "provider": "bedrock", "model": f"global.{CLAUDE}",
        "supports_tool_calling": True, "supports_streaming": True}]))
    env = ENV | {"REPORT_AGENT_CUSTOM_MODELS_PATH": str(path)}
    profiles = bedrock().discover_bedrock_profiles(env, client=CatalogClient())
    profile = profiles["bedrock:explicit-global"]
    catalog = build_model_availability(env, {profile_endpoint(profile)}, {profile.model_id: profile})
    # build_model_availability also registers built-ins, but only this endpoint is verified.
    assert catalog.default_model_id == profile.model_id
    assert catalog.title_model_id == profile.model_id


def test_review_nonstandard_bedrock_credential_environment_is_rejected():
    from utils.model_runtime_profiles import CustomModelEntry
    with pytest.raises(ValueError, match="shared.*BEDROCK_API_KEY"):
        CustomModelEntry.model_validate({"id": "bedrock:other-account", "provider": "bedrock", "model": f"us.{NOVA}",
            "api_key_env": "OTHER_BEDROCK_API_KEY", "supports_tool_calling": True, "supports_streaming": True})


@pytest.mark.parametrize("key_env", ["", "BEDROCK_API_KEY"])
def test_review_accepted_shared_credential_uses_alias_without_other_account_key(key_env):
    from api.app import _provider_key
    from utils.model_runtime_profiles import CustomModelEntry
    entry = CustomModelEntry.model_validate({"id": "bedrock:shared", "provider": "bedrock", "model": f"us.{NOVA}",
        "api_key_env": key_env, "supports_tool_calling": True, "supports_streaming": True})
    env = {"AWS_BEARER_TOKEN_BEDROCK": "shared-test-key", "BEDROCK_REGION": "us-east-1", "OTHER_BEDROCK_API_KEY": "other-test-key"}
    assert _provider_key(entry.to_profile(environ=env), env) == "shared-test-key"


def test_review_discovered_application_profile_is_explicit_only_for_defaults():
    from utils.model_availability import build_model_availability, profile_endpoint
    client = CatalogClient()
    client.list_inference_profiles = lambda **kw: {"inferenceProfileSummaries": [inference("app-id", NOVA, type="APPLICATION")]}
    profiles = bedrock().discover_bedrock_profiles(ENV, client=client)
    profiles = {"bedrock:app-id": profiles["bedrock:app-id"], f"bedrock:{NOVA}": profiles[f"bedrock:{NOVA}"]}
    catalog = build_model_availability(ENV, {profile_endpoint(p) for p in profiles.values()}, profiles)
    assert catalog.registered_profiles["bedrock:app-id"].automatic_selection_allowed is False
    assert catalog.default_model_id == f"bedrock:{NOVA}"
