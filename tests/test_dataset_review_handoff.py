"""Report references must not prevent review of an exact inspected dataset."""
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.protocol import ToolExecutionError
from epi_agent.artifacts import StateArtifactStore
from dataclasses import replace
from test_review_output_selection import runtime


def inspected(runtime):
    context, plan, _, _ = runtime
    registry = build_db_rag_tool_registry()
    extracted = registry.invoke("dbrag-validate_and_extract", {
        "plan_id": plan.id, "plan_version": plan.version,
        "sql": "SELECT id,age FROM participants",
    }, context=context)
    dataset = extracted.artifacts[0]
    report = registry.invoke("dbrag-inspect_dataset", {
        "dataset_id": dataset.id, "dataset_version": dataset.version,
        "plan_id": plan.id, "plan_version": plan.version,
    }, context=context).artifacts[0]
    return context, registry, dataset, report


def review_graph(context, registry, arguments):
    def review(_state):
        result = registry.invoke("dbrag-request_dataset_review", arguments, context=context)
        return {"message": result.message}
    builder = StateGraph(dict)
    builder.add_node("review", review)
    builder.add_edge(START, "review")
    builder.add_edge("review", END)
    return builder.compile(checkpointer=InMemorySaver()), {"configurable": {"thread_id": context.thread_id}}


@pytest.mark.parametrize("reference", ["omitted", "one-character-typo"])
def test_review_uses_unique_exact_report_and_still_requires_approval(runtime, reference):
    context, registry, dataset, report = inspected(runtime)
    arguments = {"dataset_id": dataset.id, "dataset_version": dataset.version}
    if reference != "omitted":
        arguments.update(quality_report_id=report.id[:17] + report.id[18:], quality_report_version=report.version)
    graph, config = review_graph(context, registry, arguments)
    result = graph.invoke({}, config)
    assert context.artifact_store.require(dataset).status == "pending_review"
    payload = result["__interrupt__"][0].value
    assert payload["view"]["provenance"]["quality_report"] == {"id": report.id, "version": report.version}
    graph.invoke(Command(resume={"action": "approve"}), config)
    assert context.artifact_store.require(dataset).status == "active"


def test_review_does_not_choose_between_multiple_exact_reports(runtime):
    context, registry, dataset, report = inspected(runtime)
    stored = context.artifact_store.require(report)
    context.artifact_store.save_artifact(kind=stored.kind, content=stored.content, provenance=stored.provenance)
    graph, config = review_graph(context, registry, {"dataset_id": dataset.id, "dataset_version": dataset.version})
    with pytest.raises(ToolExecutionError) as error:
        graph.invoke({}, config)
    assert error.value.code == "QUALITY_REPORT_AMBIGUOUS"
    assert context.artifact_store.require(dataset).status == "pending_review"


def test_explicit_mismatched_report_is_not_replaced(runtime):
    context, registry, dataset, report = inspected(runtime)
    stored = context.artifact_store.require(report)
    other = context.artifact_store.save_artifact(
        kind=stored.kind, content={**stored.content, "dataset_id": "other-dataset"}, provenance=stored.provenance,
    )
    graph, config = review_graph(context, registry, {
        "dataset_id": dataset.id, "dataset_version": dataset.version,
        "quality_report_id": other.id, "quality_report_version": other.version,
    })
    with pytest.raises(ToolExecutionError) as error:
        graph.invoke({}, config)
    assert error.value.code == "QUALITY_REPORT_MISMATCH"
    assert context.artifact_store.require(dataset).status == "pending_review"


@pytest.mark.parametrize("change", ["dataset_version", "plan_version", "sql_id", "sql_version", "study_id", "inactive"])
def test_automatic_resolution_excludes_stale_and_mismatched_reports(runtime, change):
    context, registry, dataset, report = inspected(runtime)
    snapshot = context.artifact_store.snapshot()
    record = snapshot["files"][report.id]["content"]
    if change == "inactive":
        record["status"] = "superseded"
    elif change == "study_id":
        record["provenance"]["study_id"] = "another-study"
    else:
        record["content"][change] = 99 if change.endswith("version") else "wrong-sql"
    context = replace(context, artifact_store=StateArtifactStore(snapshot))
    graph, config = review_graph(context, registry, {"dataset_id": dataset.id, "dataset_version": dataset.version})
    with pytest.raises(ToolExecutionError) as error:
        graph.invoke({}, config)
    assert error.value.code == "QUALITY_REPORT_REQUIRED"
    assert context.artifact_store.require(dataset).status == "pending_review"


def test_explicit_stale_reference_cannot_fall_back_to_a_valid_report(runtime):
    context, registry, dataset, report = inspected(runtime)
    graph, config = review_graph(context, registry, {
        "dataset_id": dataset.id, "dataset_version": dataset.version,
        "quality_report_id": report.id, "quality_report_version": report.version + 1,
    })
    with pytest.raises(ToolExecutionError) as error:
        graph.invoke({}, config)
    assert error.value.code == "ARTIFACT_STALE"
    assert context.artifact_store.require(dataset).status == "pending_review"


def test_resolution_survives_reconstructing_the_authorized_store(runtime):
    context, registry, dataset, report = inspected(runtime)
    restored = replace(context, artifact_store=StateArtifactStore(context.artifact_store.snapshot()))
    graph, config = review_graph(restored, registry, {"dataset_id": dataset.id, "dataset_version": dataset.version})
    result = graph.invoke({}, config)
    assert result["__interrupt__"][0].value["view"]["provenance"]["quality_report"]["id"] == report.id
    assert restored.artifact_store.require(dataset).status == "pending_review"
