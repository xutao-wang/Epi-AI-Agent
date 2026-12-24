"""GPT-6.1 model selection, context limits and pricing on Bedrock."""
from decimal import Decimal

import pytest

from tests.test_bedrock import CatalogClient, inference, model
from utils import bedrock
from utils.conversation_cost import conversation_price_for, estimate_model_cost
from utils.model_availability import build_model_availability, profile_endpoint
from utils.model_runtime_profiles import MODEL_RUNTIME_PROFILES


TERRA = "openai.gpt-6.1-terra"
SOL = "openai.gpt-6.1-sol"
RETIRED = ("openai.gpt-5.6-terra", "openai.gpt-5.6-sol", "openai.gpt-5.6-luna")


def catalog(monkeypatch):
    bases = (SOL, *RETIRED, TERRA)
    env = {"BEDROCK_REGION": "us-east-1", "BEDROCK_API_KEY": "test"}
    client = CatalogClient()
    client.list_foundation_models = lambda **kw: {"modelSummaries": [model(b) for b in bases]}
    client.list_inference_profiles = lambda **kw: {
        "inferenceProfileSummaries": [inference("us." + b, b) for b in bases]
    }
    monkeypatch.setattr(bedrock, "load_custom_model_profiles", lambda **kw: {})
    monkeypatch.setattr("utils.model_availability.load_custom_model_profiles", lambda **kw: {})
    profiles = bedrock.discover_bedrock_profiles(env, client=client)
    endpoints = {profile_endpoint(p) for p in profiles.values()}
    return build_model_availability(env, endpoints, profiles)


def test_terra_default_even_when_sol_discovered_first(monkeypatch):
    choices = catalog(monkeypatch)
    assert set(choices.available_model_ids) == {"bedrock:" + TERRA, "bedrock:" + SOL}
    assert choices.default_model_id == choices.title_model_id == "bedrock:" + TERRA
    assert not any(mid.startswith("gpt-5.6-") for mid in MODEL_RUNTIME_PROFILES)


@pytest.mark.parametrize("base,context,maximum,limits,prices", [
    (TERRA, 1_050_000, 128_000, (16384, 32768, 16384, 49152, 180, 420),
     ("1.10", "5.50", "0.055", "1.375", "2.20", "8.25", "0.11", "2.75")),
    (SOL, 1_000_000, 131_072, (16384, 32768, 16384, 49152, 180, 420),
     ("2.20", "11.00", "0.11", "2.75", "4.40", "16.50", "0.22", "5.50")),
])
def test_aws_limits_and_pricing_across_context_threshold(monkeypatch, base, context, maximum, limits, prices):
    profile = catalog(monkeypatch).registered_profiles["bedrock:" + base]
    assert profile.served_model_id == "us." + base
    assert profile.context_window_tokens == context
    assert bedrock._capabilities(base).output == maximum
    assert profile.routing_context_char_ceiling == 262_144
    assert (profile.initial_output_tokens, profile.automatic_output_token_ceiling,
            profile.user_output_token_increment, profile.absolute_output_token_ceiling,
            profile.request_timeout_seconds, profile.workflow_timeout_seconds) == limits
    assert profile.absolute_output_token_ceiling <= maximum
    rate = conversation_price_for(profile)
    for n, tier in [(272000, prices[:4]), (272001, prices[4:])]:
        usage = {"input_tokens": n, "output_tokens": 1000,
                 "input_token_details": {"cache_creation": 4000, "cache_read": 5000}}
        expected = sum(Decimal(price)*count for price, count in zip(tier, (n-9000, 1000, 5000, 4000)))
        assert estimate_model_cost(rate, usage) == expected / 1_000_000


def test_bedrock_terra_preferred_when_non_openai_providers_also_enabled(monkeypatch):
    aws_catalog = catalog(monkeypatch)
    discovered = {mid: aws_catalog.registered_profiles[mid] for mid in aws_catalog.available_model_ids}
    endpoints = {profile_endpoint(p) for p in discovered.values()}
    endpoints.add(profile_endpoint(MODEL_RUNTIME_PROFILES["claude-opus-5"]))
    mixed = build_model_availability({}, endpoints, discovered)
    assert mixed.default_model_id == mixed.title_model_id == "bedrock:" + TERRA
