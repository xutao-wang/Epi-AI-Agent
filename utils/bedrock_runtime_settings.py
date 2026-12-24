"""Apply shared Bedrock defaults to the curated catalog and enforce AWS limits.

Operator-provided Bedrock overrides keep their explicit settings. Direct
providers and OpenRouter profiles do not supply the Bedrock parameters.
"""
from collections.abc import Mapping
from dataclasses import replace

from utils.bedrock import KIMI_PRO, OPUS_55
from utils.model_runtime_profiles import ModelRuntimeProfile

ALIGNED_BASES = frozenset({
    KIMI_PRO, OPUS_55, "anthropic.claude-sonnet-5-5",
    "deepseek.v3.2", "minimax.minimax-m2.5", "qwen.qwen3-coder-next",
    "openai.gpt-6.1-terra", "openai.gpt-6.1-sol",
})
RUNTIME_FIELDS = (
    "initial_output_tokens", "automatic_output_token_ceiling", "user_output_token_increment",
    "absolute_output_token_ceiling", "request_timeout_seconds", "workflow_timeout_seconds",
    "routing_context_char_ceiling", "output_approval_required",
)


def standard_bedrock_profile(profile: ModelRuntimeProfile) -> ModelRuntimeProfile:
    """Shared defaults for Bedrock Converse and Chat Completions."""
    return replace(
        profile, reasoning=None, supports_sampling_controls=False,
        initial_output_tokens=16_384, automatic_output_token_ceiling=32_768,
        user_output_token_increment=16_384, absolute_output_token_ceiling=49_152,
        request_timeout_seconds=180, workflow_timeout_seconds=420,
        routing_context_char_ceiling=262_144, output_approval_required=True,
    )


def align_bedrock_runtime_settings(
    profiles: Mapping[str, ModelRuntimeProfile], *, explicit_ids: set[str] | frozenset[str] = frozenset(),
) -> dict[str, ModelRuntimeProfile]:
    """Clamp the shared or operator-configured budgets to the AWS model limits."""
    from utils.bedrock import _canonical_base_identity, _capabilities

    result = dict(profiles)
    for model_id, profile in profiles.items():
        if profile.provider != "bedrock":
            continue
        base = _canonical_base_identity(profile.bedrock_base_model_id or profile.served_model_id)
        cap = _capabilities(base)
        if cap is None or (base not in ALIGNED_BASES and model_id not in explicit_ids):
            continue
        if model_id not in explicit_ids:
            profile = standard_bedrock_profile(profile)
        absolute = min(profile.absolute_output_token_ceiling, cap.output)
        initial = min(profile.initial_output_tokens, absolute)
        automatic = max(initial, min(profile.automatic_output_token_ceiling, absolute))
        result[model_id] = replace(
            profile, initial_output_tokens=initial, automatic_output_token_ceiling=automatic,
            user_output_token_increment=min(profile.user_output_token_increment, absolute),
            absolute_output_token_ceiling=absolute,
            routing_context_char_ceiling=min(profile.routing_context_char_ceiling, cap.context * 2),
            context_window_tokens=min(profile.context_window_tokens or cap.context, cap.context),
        )
    return result
