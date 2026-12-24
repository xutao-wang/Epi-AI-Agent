"""Bedrock display names stay concise without changing routing or reasoning."""
from dataclasses import replace

import pytest

from utils.model_runtime_profiles import (
    PROVIDER_BEDROCK,
    ReasoningConfig,
    model_runtime_profile,
)


@pytest.mark.parametrize("reasoning", [None, ReasoningConfig(effort="medium")])
@pytest.mark.parametrize(
    ("registered_label", "display_label"),
    [
        ("GPT-6.1 Terra · Openai · US", "GPT-6.1 Terra"),
        ("Qwen3 Coder Next · Qwen · Regional (us-east-1)", "Qwen3 Coder Next"),
        ("DeepSeek V3.2 · Deepseek · Regional (us-east-1)", "DeepSeek V3.2"),
        ("MiniMax M2.5 · Minimax · Regional (us-east-1)", "MiniMax M2.5"),
        ("Claude Sonnet 5.5 (Amazon Bedrock, US)", "Claude Sonnet 5.5"),
        ("Kimi K3.1 · Moonshotai · US", "Kimi K3.1"),
        ("GPT-6.1 Terra", "GPT-6.1 Terra"),
        ("Lab Model (70B)", "Lab Model (70B)"),
        ("Lab Model (70B) (Amazon Bedrock, US)", "Lab Model (70B)"),
    ],
)
def test_bedrock_labels_omit_provider_region_and_reasoning_annotations(
    registered_label, display_label, reasoning,
):
    profile = replace(
        model_runtime_profile("gpt-6.1-terra"),
        provider=PROVIDER_BEDROCK,
        model_id="bedrock:openai.gpt-6.1-terra",
        remote_model_id="us.openai.gpt-6.1-terra",
        bedrock_region="us-east-1",
        base_label=registered_label,
        reasoning=reasoning,
    )

    assert profile.label == display_label
    assert profile.descriptor()["label"] == display_label
    assert profile.descriptor()["id"] == "bedrock:openai.gpt-6.1-terra"
    assert profile.served_model_id == "us.openai.gpt-6.1-terra"
    assert profile.bedrock_region == "us-east-1"
    assert profile.reasoning == reasoning


def test_other_provider_labels_keep_their_existing_format():
    profile = model_runtime_profile("gpt-6.1-terra")
    assert profile.label == "gpt-6.1-terra (Medium)"
    custom = replace(
        profile,
        provider="openai_compatible",
        base_label="Lab Model (70B) · Research",
        reasoning=None,
    )
    assert custom.label == "Lab Model (70B) · Research"
