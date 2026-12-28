import json

import pytest

from epi_agent.artifacts import StateArtifactStore
from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.nhanes_mcp.provider import bind_studies
from epi_agent.protocol import ToolContext, ToolExecutionError, serialize_tool_result
from epi_agent.studies import StudyRegistry
from epi_agent.tool_call_protocol import tool_error_content

CYCLE = "2017-2018"
STUDY = "nhanes-" + CYCLE


@pytest.fixture
def session(tmp_path):
    cache = tmp_path / CYCLE
    cache.mkdir()
    for table in ("DEMO_J", "DIQ_J"):
        (cache / (table + ".htm")).write_text(
            "<dl><dt>Variable Name:</dt><dd>SEQN</dd><dt>SAS Label:</dt><dd>Sequence number</dd></dl>"
        )
    studies = bind_studies(StudyRegistry(), {
        "EPI_NHANES_MCP_ONLY": "1", "EPI_NHANES_MCP_CYCLES": "2015-2016,2017-2018",
        "NHANES_MCP_CACHE": str(tmp_path),
    })
    ctx = ToolContext(studies=studies, artifact_store=StateArtifactStore(), thread_id="batch", policy=None)
    registry = build_db_rag_tool_registry(studies=studies)
    return ctx, registry


def test_failed_table_does_not_hide_other_results_or_become_evidence(session):
    ctx, registry = session
    result = registry.invoke("nhanes-codebooks", {
        "study_id": "nhanes-multi-cycle", "cycle": CYCLE,
        "tables": ["DEMO_J", "DIQ", "DIQ_J", "DEMO_J", "BMX_I"],
    }, context=ctx)
    wire = json.loads(serialize_tool_result(result))
    payload = json.loads(wire["message"])
    assert payload["cycle"] == CYCLE
    assert [book["table"] for book in payload["codebooks"]] == ["DEMO_J", "DIQ_J"]
    assert [err["table"] for err in payload["failed_tables"]] == ["DIQ", "BMX_I"]
    assert "nhanes-search" in payload["instruction"]
    assert len(wire["artifacts"]) == len(result.artifacts) == 2
    saved = ctx.artifact_store.list_artifacts(kind="nhanes_codebook")
    assert {r.content["table"] for r in saved} == {"DEMO_J", "DIQ_J"}
    assert all(r.provenance["study_id"] == "nhanes-multi-cycle" for r in saved)


def test_invalid_identifier_never_dispatched_or_echoed(session):
    ctx, registry = session
    result = registry.invoke("nhanes-codebooks", {
        "study_id": STUDY, "tables": ["../bad", "DEMO_J", "diq_j"],
    }, context=ctx)
    payload = json.loads(result.message)
    assert [err["index"] for err in payload["failed_tables"]] == [0, 2]
    assert "../bad" not in result.message
    assert len(result.artifacts) == 1


def test_all_failed_is_recoverable_and_lists_each_table(session):
    ctx, registry = session
    with pytest.raises(ToolExecutionError) as exc:
        registry.invoke("nhanes-codebooks", {"study_id": STUDY, "tables": ["DIQ", "DEMO_I"]}, context=ctx)
    assert exc.value.code == "NHANES_MCP_FAILED" and exc.value.recoverable
    err = json.loads(tool_error_content(exc.value))["error"]
    assert CYCLE in err["message"]
    assert [x["table"] for x in err["details"]["failed_tables"]] == ["DIQ", "DEMO_I"]
    assert not ctx.artifact_store.list_artifacts(kind="nhanes_codebook")


def test_missing_cycle_explains_how_to_retry_before_dispatch(session):
    ctx, registry = session
    for name, args in [("nhanes-search", {"queries": ["age"]}), ("nhanes-codebooks", {"tables": ["DEMO_J"]})]:
        with pytest.raises(ToolExecutionError) as exc:
            registry.invoke(name, {"study_id": "nhanes-multi-cycle", **args}, context=ctx)
        assert "cycle" in str(exc.value) and "one" in str(exc.value) and "nhanes-multi-cycle" in str(exc.value)
        assert "2017-2018" in str(exc.value)


def test_all_malformed_inputs_are_not_counted_as_mcp_failures(session):
    ctx, registry = session
    with pytest.raises(ToolExecutionError) as exc:
        registry.invoke("nhanes-codebooks", {"study_id": STUDY, "tables": ["demo_j", "../bad"]}, context=ctx)
    assert exc.value.code == "INVALID_ARGUMENTS"
    assert "../bad" not in tool_error_content(exc.value)
    assert not ctx.artifact_store.list_artifacts(kind="nhanes_codebook")


def test_successful_batch_retains_schema_and_result_shape(session):
    ctx, registry = session
    schema = registry.spec("nhanes-codebooks").model_schema()["function"]["parameters"]
    assert schema["properties"]["tables"]["items"]["pattern"] == "^[A-Z][A-Z0-9_]{0,39}$"
    result = registry.invoke("nhanes-codebooks", {"study_id": STUDY, "tables": ["DEMO_J"]}, context=ctx)
    assert set(json.loads(result.message)) == {"study_id", "source", "linkage", "codebooks"}
