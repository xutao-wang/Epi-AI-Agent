import json

import pytest
from langchain_core.messages import AIMessage

from epi_agent.agent import build_general_system_prompt
from epi_agent.artifacts import NhanesCycleMapping
from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.protocol import ToolExecutionError
from epi_agent.registry import _safe_expected_schema
from epi_agent.runtime import _invalid_tool_call_feedback
from epi_agent.studies import StudyRegistry


def rejected_issue(plan):
    registry = build_db_rag_tool_registry(studies=StudyRegistry())
    with pytest.raises(ToolExecutionError) as exc:
        registry.invoke("dbrag-save_dataset_plan", {"plan": plan}, context=None)
    assert exc.value.code == "INVALID_ARGUMENTS" and exc.value.recoverable
    return exc.value.details["issues"][0]


def test_nested_json_error_includes_location_without_input():
    issue = rejected_issue('{"secret": 1,\n  }')
    assert issue["loc"] == ["plan"]
    assert issue["json_syntax"]["line"] == 2
    assert issue["json_syntax"]["column"] == 3
    assert "secret" not in json.dumps(issue)
    assert "object" in issue["repair"]


def test_valid_quoted_plan_is_still_rejected():
    issue = rejected_issue('{"study_id":"secret","goal":"test","concepts":[]}')
    assert "json_syntax" not in issue and "secret" not in json.dumps(issue)
    assert "object" in issue["repair"]


@pytest.mark.parametrize(("invalid", "path", "choices"), [
    ({"roles": ["requested", "private-value"]}, ["roles", 1],
     ["requested", "identifier", "grain", "filter_support", "linkage"]),
    ({"aggregation": "private-value"}, ["aggregation"],
     ["avg", "min", "max", "sum", "count", None]),
])
def test_plan_errors_show_declared_choices_without_echoing_input(invalid, path, choices):
    field = {"source": "study", "table": "table", "column": "column", **invalid}
    issue = rejected_issue({
        "study_id": "study", "goal": "test",
        "concepts": [{"concept_id": "item", "label": "Item", "fields": [field]}],
    })
    assert issue["loc"] == ["plan", "concepts", 0, "fields", 0, *path]
    assert issue.get("expected", {}).get("enum") == choices
    assert "private-value" not in json.dumps(issue)


def test_requirement_status_error_uses_its_own_choices():
    registry = build_db_rag_tool_registry(studies=StudyRegistry())
    with pytest.raises(ToolExecutionError) as exc:
        registry.invoke("dbrag-assess_requirements", {
            "study_id": "study", "requirements": [{"concept": "item", "status": "private-value"}],
        }, context=None)
    issue, = exc.value.details["issues"]
    assert issue["loc"] == ["requirements", 0, "status"]
    assert issue["expected"]["enum"] == ["available", "candidate_derivation", "not_found", "unverified"]
    assert "private-value" not in json.dumps(issue)


def test_choices_are_only_listed_when_all_alternatives_are_finite():
    automatic = {"const": "auto"}
    optional = {"anyOf": [automatic, {"type": "null"}]}
    open_ended = {"anyOf": [automatic, {"type": "integer"}]}
    assert _safe_expected_schema({}, optional)["enum"] == ["auto", None]
    assert "enum" not in _safe_expected_schema({}, open_ended)


def test_array_diagnostic_and_non_json_input():
    issue = rejected_issue({"study_id": "test", "goal": "test", "concepts": "[1,]"})
    assert issue["loc"] == ["plan", "concepts"]
    assert issue["json_syntax"]["column"] == 4 and "array" in issue["repair"]
    assert "json_syntax" not in rejected_issue(3)
    assert "json_syntax" not in rejected_issue("[" * 10000)


def test_invalid_outer_arguments():
    answer = AIMessage(content="", invalid_tool_calls=[
        {"name": "x", "id": "a", "args": '{"x":1} {}', "error": "bad JSON"}
    ])
    feedback = json.loads(_invalid_tool_call_feedback(answer).content)
    assert feedback["invalid_calls"][0]["json_syntax"]["column"] == 9
    assert "only repair" in feedback["instruction"]


def test_example_is_complete_and_nhanes_only():
    prompt = build_general_system_prompt(include_db_rag=True, include_nhanes=True)
    example = next(line for line in prompt.splitlines() if line.startswith('{"cycle_mappings":'))
    assert example not in build_general_system_prompt(include_db_rag=True)
    mappings = [NhanesCycleMapping.model_validate(m) for m in json.loads(example)["cycle_mappings"]]
    assert len({m.cycle for m in mappings}) == len(mappings) == 2
    for m in mappings:
        assert set(m.tables) == {"demographics"}
        assert m.tables["demographics"].columns == {"SEQN": "SEQN"}
