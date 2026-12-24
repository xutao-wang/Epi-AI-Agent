"""Exercise the candidate factory against durable, owner-scoped checkpoints."""

from dataclasses import replace
from pathlib import Path
import sqlite3
import traceback

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
import pytest

from api.activity_store import SqliteActivityStore
from api.app import build_application
from api.conversation_history import ConversationHistoryStore
from api.runtime import graph_config
from db_rag.catalog import SchemaCatalog
from db_rag.readiness import DbRagReadiness
from epi_agent.artifacts import DatasetPlan, StateArtifactStore
from epi_agent.db_rag.reviews import _plan_review_view
from epi_agent.protocol import ToolContext
from epi_agent.studies import StudyBundle, StudyRegistry
from test_review_output_selection import runtime
from utils.model_availability import ProviderEndpoint, build_model_availability


REVIEW = {
    "type": "agent_clarification",
    "question": "private-question",
    "options": [{"id": "a", "label": "First"}, {"id": "b", "label": "Second"}],
}
CALL = {
    "id": "call",
    "name": "general-request_clarification",
    "args": {"question": REVIEW["question"], "options": REVIEW["options"]},
}


@pytest.fixture
def candidate(tmp_path):
    marker = tmp_path / "maintenance"
    marker.touch()
    return {
        "REPORT_AGENT_RUNTIME_ROOT": str(tmp_path / "runtime"),
        "REPORT_AGENT_STUDY_ROOT": str(tmp_path / "studies"),
        "REPORT_AGENT_CHECKPOINT_DB_PATH": str(tmp_path / "isolated.db"),
        "REPORT_AGENT_MAINTENANCE_FILE": str(marker),
        "ANTHROPIC_API_KEY": "unit-test",
    }


def save_review(candidate, payload=REVIEW, *, owner="private-owner", complete=False, node="tools",
                messages=None, artifacts=None, output_state=None):
    db = candidate["REPORT_AGENT_CHECKPOINT_DB_PATH"]
    history = ConversationHistoryStore(db)
    history.create(owner, "private-thread", model_name="private-retired-model")
    config = graph_config("private-thread", owner_user_id=owner)
    builder = StateGraph(dict)
    builder.add_node(node, lambda state: {"decision": interrupt(payload)})
    builder.add_edge(START, node)
    builder.add_edge(node, END)
    with SqliteSaver.from_conn_string(db) as saver:
        graph = builder.compile(checkpointer=saver)
        if messages is None:
            messages = [AIMessage(content="", tool_calls=[CALL])]
        graph.invoke({"messages": messages, "artifacts": artifacts or {}, "model_output_state": output_state or {}}, config)
        assert graph.get_state(config).interrupts
        if complete:
            graph.invoke(Command(resume={"action": "cancel"}), config)
            assert not graph.get_state(config).interrupts
    return history


def test_only_maintenance_startup_refuses_incompatible_saved_review(candidate):
    save_review(candidate, owner="other-owner")
    save_review(candidate, {**REVIEW, "options": []})
    marker = Path(candidate["REPORT_AGENT_MAINTENANCE_FILE"])
    marker.unlink()
    build_application(environ=candidate)
    marker.touch()
    with pytest.raises(RuntimeError, match="incompatible") as error:
        build_application(environ=candidate)
    assert "private-" not in "".join(traceback.format_exception(error.value))
    assert marker.is_file()


@pytest.mark.parametrize("node", ["obsolete", "model_output_gate"])
def test_projectable_review_requires_a_matching_resume_node(candidate, node):
    save_review(candidate, node=node)
    with pytest.raises(RuntimeError, match="incompatible"):
        build_application(environ=candidate)


@pytest.mark.parametrize("messages", [
    [],
    [HumanMessage(content="private-user")],
    [AIMessage(content="")],
    [AIMessage(content="", tool_calls=[CALL, {**CALL, "id": "second"}])],
    [AIMessage(content="", tool_calls=[{**CALL, "name": "private-retired-tool"}])],
    [AIMessage(content="", tool_calls=[{**CALL, "name": "analysis-request_result_review",
                                      "args": {"analysis_run_id": "run", "analysis_run_version": 1}}])],
    [AIMessage(content="", tool_calls=[{**CALL, "args": {"question": "private-invalid"}}])],
    [AIMessage(content="", tool_calls=[{**CALL, "args": {**CALL["args"], "question": "private-other"}}])],
], ids=["missing", "human", "no-call", "batch", "unregistered", "wrong-review", "schema", "changed-question"])
def test_saved_review_needs_its_exact_replayable_tool_call(candidate, messages):
    save_review(candidate, messages=messages)
    with pytest.raises(RuntimeError, match="incompatible") as error:
        build_application(environ=candidate)
    assert "private-" not in "".join(traceback.format_exception(error.value))


def test_removed_registration_blocks_rollout_even_if_tool_class_remains(candidate, monkeypatch):
    from epi_agent.registry import ToolRegistry

    save_review(candidate)
    monkeypatch.setattr("epi_agent.agent.build_general_tool_registry", lambda **_: ToolRegistry([]))
    with pytest.raises(RuntimeError, match="incompatible"):
        build_application(environ=candidate)


@pytest.mark.parametrize("consumed", [True, False])
def test_output_review_needs_an_unused_continuation(candidate, consumed):
    save_review(candidate, {
        "type": "model_output_limit", "model_id": "retired", "model_label": "Retired",
        "automatic_token_ceiling": 8192, "continuation_tokens": 4096,
        "additional_output_cost": "unknown", "message": "Continue?", "actions": ["continue", "cancel"],
    }, node="model_output_gate", output_state={
        "phase": "awaiting_user", "user_increment_consumed": consumed,
    })
    if consumed:
        with pytest.raises(RuntimeError, match="incompatible"):
            build_application(environ=candidate)
    else:
        build_application(environ=candidate)


@pytest.mark.parametrize("origin_known", [False, True])
def test_profile_specific_repair_must_work_for_each_replacement(candidate, origin_known):
    call = {**CALL, "args": {"question:": REVIEW["question"], "options": REVIEW["options"]}}
    origin = {"provider": "bedrock", "served_model_id": "us.moonshotai.kimi-k3.1"}
    save_review(candidate, messages=[AIMessage(content="", tool_calls=[call])],
                output_state=origin if origin_known else None)
    catalog = build_model_availability(candidate, {ProviderEndpoint("anthropic", "ANTHROPIC_API_KEY")})
    profile = replace(catalog.registered_profiles[catalog.default_model_id], provider="bedrock",
                      model_id="bedrock:deepseek.v3.2", bedrock_base_model_id="deepseek.v3.2")
    mixed = replace(catalog, registered_profiles={**catalog.registered_profiles, profile.model_id: profile},
                    available_model_ids=(*catalog.available_model_ids, profile.model_id))
    if origin_known:
        build_application(environ=candidate, model_availability=mixed)
    else:
        with pytest.raises(RuntimeError, match="incompatible"):
            build_application(environ=candidate, model_availability=mixed)


@pytest.mark.parametrize("condition", ["ready", "missing", "unready", "removed-column", "wrong-version"])
def test_plan_requires_the_reviewed_version_and_its_own_ready_study(candidate, monkeypatch, condition):
    field = {"source": "source", "table": "participants", "column": "age"}
    study = StudyBundle("private-study", "Example", None, SchemaCatalog({"columns": [field]}),
                        {"source": object()}, db_rag_paths=object())
    store = StateArtifactStore()
    plan = DatasetPlan(study_id=study.study_id, goal="Review age", concepts=[
        {"concept_id": "age", "label": "Age", "fields": [field]},
    ])
    ref = store.save_dataset_plan(plan)
    context = ToolContext(StudyRegistry([study]), store, "private-thread", None)
    payload = {
        "type": "dataset_plan_review",
        "artifact": {"id": ref.id, "version": ref.version, "kind": ref.kind, "expected_status": "draft"},
        "view": _plan_review_view(plan, context=context, plan_id=ref.id, version=ref.version),
    }
    call = {"id": "plan", "name": "dbrag-request_dataset_plan_review",
            "args": {"plan_id": ref.id, "version": 2 if condition == "wrong-version" else ref.version}}
    save_review(candidate, payload, messages=[AIMessage(content="", tool_calls=[call])], artifacts=store.snapshot())

    other = replace(study, study_id="other", db_rag_paths=object())
    if condition == "removed-column":
        study = replace(study, catalog=SchemaCatalog({"columns": []}))
    studies = StudyRegistry([other] if condition == "missing" else [other, study])
    monkeypatch.setattr("api.app.discover_studies", lambda *args, **kwargs: studies)

    def readiness(*, paths, **kwargs):
        unavailable = paths is study.db_rag_paths and condition == "unready"
        return DbRagReadiness(status="not_configured" if unavailable else "available", message="")

    monkeypatch.setattr("api.app.resolve_db_rag_readiness", readiness)
    if condition == "ready":
        build_application(environ=candidate)
    else:
        with pytest.raises(RuntimeError, match="incompatible") as error:
            build_application(environ=candidate)
        assert "private-" not in "".join(traceback.format_exception(error.value))


@pytest.mark.parametrize("wrong_id", [False, True])
def test_analysis_requires_the_same_pending_run(candidate, wrong_id):
    from epi_agent.analysis_artifacts import AnalysisRun, save_analysis_run
    from epi_agent.tool_packs.analysis.review import _review_payload

    store = StateArtifactStore()
    run = AnalysisRun(method="custom_python", specification={"code": "print(5)"}, output_text="5", runtime={})
    ref = save_analysis_run(store, run, thread_id="private-thread", status="pending_review")
    payload = _review_payload(ref, run, feedback_history=())
    call = {"id": "run", "name": "analysis-request_result_review",
            "args": {"analysis_run_id": "other" if wrong_id else ref.id, "analysis_run_version": ref.version}}
    save_review(candidate, payload, messages=[AIMessage(content="", tool_calls=[call])], artifacts=store.snapshot())
    if wrong_id:
        with pytest.raises(RuntimeError, match="incompatible"):
            build_application(environ=candidate)
    else:
        build_application(environ=candidate)


@pytest.mark.parametrize("condition", ["ready", "missing-tool", "stale-quality-report"])
def test_dataset_review_requires_its_tool_and_report(candidate, runtime, condition):
    from test_dataset_review_handoff import inspected, review_graph

    context, registry, dataset, report = inspected(runtime)
    args = {"dataset_id": dataset.id, "dataset_version": dataset.version}
    graph, config = review_graph(context, registry, args)
    payload = graph.invoke({}, config)["__interrupt__"][0].value
    call = {"id": "dataset", "name": "dbrag-request_dataset_review", "args": args}
    artifacts = context.artifact_store.snapshot()
    if condition == "stale-quality-report":
        artifacts["files"][report.id]["content"]["status"] = "superseded"
    save_review(candidate, payload, messages=[AIMessage(content="", tool_calls=[call])], artifacts=artifacts)
    if condition != "missing-tool":
        candidate["EPI_NHANES_MCP_CYCLES"] = "2017-2018"
    if condition == "ready":
        build_application(environ=candidate)
    else:
        with pytest.raises(RuntimeError, match="incompatible"):
            build_application(environ=candidate)


@pytest.mark.parametrize("damage", ["missing checkpoint", "missing interrupt", "unreadable"])
def test_candidate_fails_closed_on_damaged_waiting_review(candidate, damage):
    db = candidate["REPORT_AGENT_CHECKPOINT_DB_PATH"]
    save_review(candidate)
    activity = SqliteActivityStore(db)
    activity.start_run("private-thread", "private-message")
    activity.mark_waiting("private-thread", "agent_clarification")
    with sqlite3.connect(db) as connection:
        if damage == "missing checkpoint":
            connection.execute("DELETE FROM checkpoints")
        elif damage == "missing interrupt":
            connection.execute("DELETE FROM writes WHERE channel = '__interrupt__'")
        else:
            connection.execute("UPDATE writes SET type = 'private-invalid' WHERE channel = '__interrupt__'")
    with pytest.raises(RuntimeError, match="Saved review") as error:
        build_application(environ=candidate)
    assert "private-" not in "".join(traceback.format_exception(error.value))


def test_replacement_must_be_registered_and_available(candidate):
    save_review(candidate)
    catalog = build_model_availability(candidate, {ProviderEndpoint("anthropic", "ANTHROPIC_API_KEY")})
    for choices in ((), ("unknown",)):
        with pytest.raises(RuntimeError, match="model"):
            build_application(environ=candidate, model_availability=replace(catalog, available_model_ids=choices))


def test_recoverable_review_does_not_switch_models_or_activate_a_runner(candidate):
    history = save_review(candidate)
    runtime = build_application(environ=candidate).state.report_agent_runtime
    assert runtime.models and "private-retired-model" not in runtime.models
    assert history.get("private-owner", "private-thread").model_name == "private-retired-model"
    assert not runtime._threads


def test_only_current_interrupts_of_existing_conversations_count(candidate):
    save_review(candidate, {"type": "retired"}, complete=True)
    history = save_review(candidate, {"type": "retired"}, owner="deleted")
    history.delete("deleted", "private-thread")
    build_application(environ=candidate)


def test_completed_checkpoint_outweighs_stale_waiting_activity(candidate):
    save_review(candidate, complete=True)
    activity = SqliteActivityStore(candidate["REPORT_AGENT_CHECKPOINT_DB_PATH"])
    activity.start_run("private-thread", "message")
    activity.mark_waiting("private-thread", "agent_clarification")
    build_application(environ=candidate)


def test_new_installation_needs_no_checkpoint_tables(candidate):
    build_application(environ=candidate)
    with sqlite3.connect(candidate["REPORT_AGENT_CHECKPOINT_DB_PATH"]) as connection:
        assert not connection.execute("SELECT name FROM sqlite_master WHERE name = 'checkpoints'").fetchall()
