"""Report references must not prevent review of an exact inspected dataset."""
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.protocol import ToolExecutionError
from epi_agent.studies import StudyRegistry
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


def test_review_cannot_activate_another_studys_inspected_dataset(runtime):
    context, registry, dataset, _ = inspected(runtime)
    other = replace(context.studies.require("study"), study_id="other")
    scoped = replace(context, studies=StudyRegistry([other]),
                     revision_studies=StudyRegistry([context.studies.require("study"), other]))
    graph, config = review_graph(scoped, registry, {"dataset_id": dataset.id, "dataset_version": dataset.version})
    with pytest.raises(ToolExecutionError) as error:
        graph.invoke({}, config)
    assert error.value.code == "PLAN_STUDY_UNAVAILABLE"
    assert context.artifact_store.require(dataset).status == "pending_review"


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


@pytest.mark.parametrize("representation", ["sql_file", "generic_file", "native_id", "envelope_id"])
@pytest.mark.parametrize("entry", ["review", "activate"])
def test_root_binding_precedes_execution_dispatch(runtime, representation, entry):
    from epi_agent.protocol import ArtifactRef

    ctx, registry, sql, _ = inspected(runtime)
    source = ctx.artifact_store.require(sql)
    saved = ctx.artifact_store.snapshot()
    requested = ArtifactRef(id="requested-python", kind="subset", version=1)
    saved["datasets"][requested.id] = {**source.content, "id": requested.id, "provenance": {
        "source": "nhanes_mcp", "extraction_code_id": "py", "extraction_code_version": 1}}
    if representation == "native_id":
        saved["datasets"][requested.id] = source.content
    else:
        other = source.model_dump()
        if representation == "generic_file":
            other["provenance"] = other["content"]["provenance"] = {"language": "python"}
        if representation == "envelope_id":
            other["id"] = other["content"]["id"] = requested.id
        saved["files"][requested.id] = {"artifact_id": sql.id, "kind": "subset", "status": source.status, "content": other}
    ctx = replace(ctx, artifact_store=StateArtifactStore(saved))
    if entry == "activate":
        with pytest.raises((ValueError, KeyError)):
            ctx.artifact_store.activate_dataset(requested)
    else:
        graph, config = review_graph(ctx, registry, {"dataset_id": requested.id, "dataset_version": requested.version})
        with pytest.raises(ToolExecutionError) as exc:
            graph.invoke({}, config)
        assert exc.value.code == "DATASET_LINEAGE_INVALID"
    assert ctx.artifact_store.snapshot() == saved


@pytest.mark.parametrize("sql_ref", [{"sql_id": "sql"}, {"sql_version": 1}, {"sql_id": None, "sql_version": None}])
@pytest.mark.parametrize("entry", ["review", "activate"])
def test_incomplete_root_nhanes_sql_fails_before_review_or_activation(runtime, sql_ref, entry):
    ctx, registry, ref, _ = inspected(runtime)
    saved = ctx.artifact_store.snapshot()
    lineage = saved["datasets"][ref.id]["provenance"]
    for key in ("sql_id", "sql_version"):
        del lineage[key]
    lineage.update(source="nhanes_mcp", **sql_ref)
    ctx = replace(ctx, artifact_store=StateArtifactStore(saved))
    if entry == "activate":
        with pytest.raises(ValueError):
            ctx.artifact_store.activate_dataset(ref)
    else:
        graph, config = review_graph(ctx, registry, {"dataset_id": ref.id, "dataset_version": ref.version})
        with pytest.raises(ToolExecutionError) as exc:
            graph.invoke({}, config)
        assert exc.value.code == "DATASET_LINEAGE_INVALID"
    assert ctx.artifact_store.snapshot() == saved


def test_untyped_generic_dataset_keeps_native_identity_defaults():
    from epi_agent.protocol import ArtifactRef
    store = StateArtifactStore({"datasets": {"legacy": {"status": "pending_review", "provenance": {"language": "python"}}}})
    ref = ArtifactRef(id="legacy", kind="dataset", version=1)
    assert store.activate_dataset(ref) == ref
    assert store.require(ref).status == "active"


@pytest.mark.parametrize("kind", ["subset", "analysis_dataset", "dataset"])
def test_historical_nhanes_sql_review_keeps_recorded_kind_and_legacy_defaults(runtime, kind):
    ctx, registry, ref, _ = inspected(runtime)
    saved = ctx.artifact_store.snapshot()
    row = saved["datasets"][ref.id]
    row["provenance"]["source"] = "nhanes_mcp"
    row["kind"] = kind
    del row["version"]
    ctx = replace(ctx, artifact_store=StateArtifactStore(saved))
    graph, config = review_graph(ctx, registry, {"dataset_id": ref.id, "dataset_version": 1})
    shown = graph.invoke({}, config)["__interrupt__"][0].value
    assert shown["artifact"]["id"] == ref.id and shown["artifact"]["kind"] == kind
    graph.invoke(Command(resume={"action": "approve"}), config)
    assert ctx.artifact_store.snapshot()["active_dataset_id"] == ref.id


def test_file_only_historical_sql_dataset_remains_reviewable(runtime):
    ctx, registry, ref, _ = inspected(runtime)
    saved = ctx.artifact_store.snapshot()
    sql = ctx.artifact_store.require(ref).model_dump()
    sql["provenance"]["source"] = sql["content"]["provenance"]["source"] = "nhanes_mcp"
    saved["files"][ref.id] = {"artifact_id": ref.id, "kind": ref.kind, "status": sql["status"], "content": sql}
    del saved["datasets"][ref.id]
    ctx = replace(ctx, artifact_store=StateArtifactStore(saved))
    graph, config = review_graph(ctx, registry, {"dataset_id": ref.id, "dataset_version": ref.version})
    assert graph.invoke({}, config)["__interrupt__"][0].value["artifact"]["id"] == ref.id
    graph.invoke(Command(resume={"action": "approve"}), config)
    assert ctx.artifact_store.require(ref).status == "active"
