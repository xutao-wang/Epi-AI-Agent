from __future__ import annotations

import json

from epi_agent.protocol import ArtifactRef, ToolResult
from epi_agent import protocol


def test_structured_reply_fits_at_32000_serialized_characters() -> None:
    # Budget the outer JSON too, including escaping and the artifact reference.
    refs = (ArtifactRef(id="run-1", kind="analysis_run", version=1),)
    prefix = '{"output_text":"'
    suffix = '"}'
    overhead = len(protocol.serialize_tool_result(ToolResult(message=prefix + suffix, artifacts=refs)))
    message = prefix + "x" * (32_000 - overhead) + suffix
    wire = protocol.serialize_tool_result(ToolResult(message=message, artifacts=refs))

    assert len(wire) == 32_000
    assert json.loads(wire)["message"] == message
    assert json.loads(wire)["artifacts"] == [{"id": "run-1", "kind": "analysis_run", "version": 1}]


def test_structured_reply_one_character_over_budget_returns_notice() -> None:
    message = json.dumps({"result": ""})
    overhead = len(protocol.serialize_tool_result(ToolResult(message=message)))
    message = json.dumps({"result": "x" * (32_001 - overhead)})
    wire = protocol.serialize_tool_result(ToolResult(message=message))
    assert len(wire) <= 32_000
    assert json.loads(json.loads(wire)["message"])["code"] == "MODEL_TOOL_MESSAGE_TOO_LARGE"


def test_tool_result_serialization_never_slices_structured_json() -> None:
    original_message = json.dumps(
        {
            "next_offset": 25,
            "fields": [
                {"column": f"FIELD_{index}", "text": "x" * 2_000}
                for index in range(25)
            ],
        }
    )

    serialized = protocol.serialize_tool_result(
        ToolResult(
            message=original_message,
            artifacts=(
                ArtifactRef(
                    id="profile-1",
                    kind="table_profile",
                    version=1,
                ),
            ),
        )
    )
    outer = json.loads(serialized)
    inner = json.loads(outer["message"])

    assert len(serialized) <= protocol._MAX_MODEL_TOOL_MESSAGE_CHARS
    assert inner == {
        "artifact_available": True,
        "code": "MODEL_TOOL_MESSAGE_TOO_LARGE",
        "original_char_count": len(original_message),
    }
    assert outer["artifacts"] == [
        {"id": "profile-1", "kind": "table_profile", "version": 1}
    ]


def test_tool_result_serialization_keeps_plain_text_bounded() -> None:
    message = "plain text " * 2_000
    assert json.loads(protocol.serialize_tool_result(ToolResult(message=message)))["message"] == message
    serialized = protocol.serialize_tool_result(
        ToolResult(message="plain text " * 4_000)
    )
    content = json.loads(serialized)

    assert len(serialized) <= protocol._MAX_MODEL_TOOL_MESSAGE_CHARS
    assert content["message"].endswith("...")
    assert content["artifacts"] == []
