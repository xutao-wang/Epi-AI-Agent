#!/usr/bin/env python3
"""Verify aligned runtime settings through the curated real production smoke.

Delegates browser flow, exact AWS targets, positive usage, deadline, and failure
evidence to the existing runner. The backend observer calls the unchanged real
factory and checks its returned SDK model; it never substitutes an LLM or key.
"""
import json
import os
from pathlib import Path
import sys
from urllib.parse import unquote, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import smoke_bedrock_curated_models_real as curated
from scripts import smoke_bedrock_provider_real as runner

RUNTIME_FIELDS = (
    "initial_output_tokens", "automatic_output_token_ceiling", "user_output_token_increment",
    "absolute_output_token_ceiling", "request_timeout_seconds", "workflow_timeout_seconds",
    "routing_context_char_ceiling", "output_approval_required",
)
AWS_LIMITS = {
    "deepseek.v3.2": (8192, 163840), "minimax.minimax-m2.5": (8192, 196608),
    "qwen.qwen3-coder-next": (16384, 262144), "openai.gpt-6.1-terra": (128000, 1050000),
    "openai.gpt-6.1-sol": (131072, 1000000),
    "anthropic.claude-sonnet-5-5": (128000, 1000000),
    "anthropic.claude-opus-5-5": (128000, 1000000),
}


def expected_runtime_settings(profile):
    """Check the comparison policy independently of local registry overrides."""
    base = profile.bedrock_base_model_id or profile.served_model_id
    expected = dict(initial_output_tokens=16384, automatic_output_token_ceiling=32768,
                    user_output_token_increment=16384, absolute_output_token_ceiling=49152,
                    request_timeout_seconds=180, workflow_timeout_seconds=420,
                    routing_context_char_ceiling=262144, output_approval_required=True)
    if base in AWS_LIMITS:
        output, context = AWS_LIMITS[base]
        absolute = min(expected["absolute_output_token_ceiling"], output)
        initial = min(expected["initial_output_tokens"], absolute)
        expected.update(initial_output_tokens=initial, absolute_output_token_ceiling=absolute,
            automatic_output_token_ceiling=max(initial, min(expected["automatic_output_token_ceiling"], absolute)),
            user_output_token_increment=min(expected["user_output_token_increment"], absolute),
            routing_context_char_ceiling=min(expected["routing_context_char_ceiling"], context * 2))
    return expected


def assert_runtime_options(options, expected):
    choices = {item["id"]: item for item in options["models"]}
    # These two internal controls are checked against the actual factory profile.
    exposed = set(RUNTIME_FIELDS) - {"routing_context_char_ceiling", "output_approval_required"}
    for model, settings in expected.items():
        assert model in choices, f"Missing runtime option: {model}"
        for name in exposed:
            assert choices[model][name] == settings[name], f"Runtime option {model}: {name} differs"


def assert_factory_evidence(directory, models):
    for model in models:
        path = directory / f"factory-{model.removeprefix('bedrock:')}.json"
        assert path.exists(), f"Missing real factory evidence for {model}"
        record = json.loads(path.read_text())
        assert record.get("verified") is True, f"Unverified factory settings for {model}"
        assert record["model_id"] == model
        sent_path = directory / f"request-{model.removeprefix('bedrock:')}.json"
        assert sent_path.exists(), f"Missing actual factory request evidence for {model}"
        sent = json.loads(sent_path.read_text())
        assert sent.get("verified") is True and sent["model_id"] == model


def uses_chat_completions(profile):
    return profile.served_model_id == "us.moonshotai.kimi-k3.1"


def verify_factory_model(profile, model):
    """Inspect only safe attributes on the real returned transport model."""
    assert profile.reasoning is None and not profile.supports_sampling_controls
    assert model.max_tokens == profile.initial_output_tokens, "Actual factory max_tokens differs"
    if uses_chat_completions(profile):
        timeout = model.request_timeout
        target = model.model_name
        assert model.reasoning_effort is None
    else:
        timeout = model.config.read_timeout
        target = model.model_id
        assert not {"reasoning", "output_config"} & (model.additional_model_request_fields or {}).keys()
        assert model.service_tier is None, "Unexpected service tier override"
    assert timeout == profile.request_timeout_seconds, "Actual factory request timeout differs"
    assert target == profile.served_model_id, "Actual factory target differs"
    return {"max_tokens": model.max_tokens, "request_timeout_seconds": timeout, "served_model_id": target}


def assert_sent_request(profile, payload, target):
    """Validate the serialized request, retaining neither prompts nor keys."""
    if uses_chat_completions(profile):
        assert not {"temperature", "top_p", "reasoning_effort", "reasoning"} & payload.keys()
        tokens = payload.get("max_completion_tokens", payload.get("max_tokens"))
    else:
        config = payload.get("inferenceConfig", {})
        assert not {"temperature", "topP"} & config.keys()
        fields = payload.get("additionalModelRequestFields", {})
        assert not {"reasoning", "reasoning_effort", "output_config"} & fields.keys()
        tokens = config.get("maxTokens")
    assert tokens == profile.initial_output_tokens, "Actual request max tokens differ"
    assert target == profile.served_model_id, "Actual request target differs"
    return {"model_id": profile.model_id, "served_model_id": target, "max_tokens": tokens, "verified": True}


def observe_requests(profile, model, evidence):
    """Attach observers to real botocore/httpx transports, preserving requests."""
    def record(payload, target):
        evidence.json(f"request-{profile.model_id.removeprefix('bedrock:')}.json", assert_sent_request(profile, payload, target))

    if uses_chat_completions(profile):
        def sync_observer(request):
            payload = json.loads(request.content)
            record(payload, payload.get("model"))
        async def async_observer(request):
            payload = json.loads(request.content)
            record(payload, payload.get("model"))
        model.root_client._client.event_hooks["request"].append(sync_observer)
        model.root_async_client._client.event_hooks["request"].append(async_observer)
    else:
        def observer(request, **kwargs):
            path = unquote(urlsplit(request.url).path)
            target = path.split("/model/", 1)[-1].rsplit("/", 1)[0]
            record(json.loads(request.body), target)
        for operation in ("Converse", "ConverseStream"):
            model.client.meta.events.register(f"before-send.bedrock-runtime.{operation}", observer)


def build_application():
    """Production app entry point with a transparent, recording factory observer."""
    from api import app as production
    from utils.env_loader import load_app_environment
    from utils.model_availability import model_availability_from_configured_credentials

    load_app_environment(REPO_ROOT)
    directory = Path(os.environ["REPORT_AGENT_RUNTIME_ROOT"]).parent
    evidence = runner.Evidence(directory, os.environ)
    catalog = model_availability_from_configured_credentials(os.environ)
    registry = catalog.registered_profiles
    requested = json.loads((directory / "invocation.json").read_text())["models"]
    expected = {mid: expected_runtime_settings(registry[mid]) for mid in requested}
    if "bedrock:openai.gpt-6.1-terra" in requested:
        assert not any("openai.gpt-5.6-" in mid for mid in catalog.available_model_ids)
        assert catalog.title_model_id == "bedrock:openai.gpt-6.1-terra"
        for mid in requested:
            if mid.startswith("bedrock:openai.gpt-6.1-"):
                assert registry[mid].context_window_tokens == AWS_LIMITS[mid.removeprefix("bedrock:")][1]
    evidence.json("expected-runtime-settings.json", expected)
    for mid in requested:
        profile = registry[mid]
        assert profile.reasoning is None and not profile.supports_sampling_controls, mid
    real_factory = production.build_chat_llm

    def observed_factory(**kwargs):
        profile = kwargs.get("profile")
        model = real_factory(**kwargs)
        if profile is not None and profile.model_id in expected:
            actual = {name: getattr(profile, name) for name in RUNTIME_FIELDS}
            assert actual == expected[profile.model_id], f"Actual factory profile settings differ: {profile.model_id}"
            consumed = verify_factory_model(profile, model)
            observe_requests(profile, model, evidence)
            evidence.json(f"factory-{profile.model_id.removeprefix('bedrock:')}.json", {
                "model_id": profile.model_id, "profile": actual, "consumed": consumed, "verified": True,
            })
        return model

    production.build_chat_llm = observed_factory
    return production.build_application(environ=os.environ, model_availability=catalog)


def parse_args(argv=None):
    args = curated.parse_args(argv)
    args.verify_runtime_settings = True
    return args


if __name__ == "__main__":
    arguments = parse_args()
    raise SystemExit(runner.worker(arguments) if arguments.worker else runner.run(arguments))
