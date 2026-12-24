"""Investigator corrections are scoped to a turn, an input and its current plan."""
from dataclasses import asdict, replace

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import START, END, StateGraph
from langgraph.types import Command

from epi_agent.agent import build_epi_agent_context_prompt
from epi_agent.analysis_artifacts import ArtifactIdentity, AnalysisRun, analysis_revision, save_analysis_run
from epi_agent.artifacts import DatasetPlan, StateArtifactStore
from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.investigator import investigator_context
from epi_agent.plan_revisions import current_dataset_review_feedback
from epi_agent.protocol import ToolExecutionError
from epi_agent.tool_packs.analysis.review import AnalysisResultReviewTool
from graph.conversation_events import build_review_decision_event
from test_nhanes_python_extraction import _approve_native, _extract_native, native_semantic_revision
from test_post_result_plan_revision import (
    _clarified_revision, _original_turn, _propose,
    _record_event, _record_user, _review_dataset,
)
from test_review_output_selection import runtime


def prompt(ctx):
    state = {"artifacts": ctx.artifact_store.snapshot(), "meta": {"thread_id": ctx.thread_id},
             "analysis_review_feedback_history": list(ctx.analysis_review_feedback_history)}
    return build_epi_agent_context_prompt(state) + investigator_context(state)


def reject_estimate(ctx, dataset):
    run = AnalysisRun(method="custom_python", specification={"code": "print(30)"}, runtime={},
                      dataset={"id": dataset.id, "kind": dataset.kind, "version": dataset.version})
    ref = save_analysis_run(ctx.artifact_store, run, thread_id=ctx.thread_id, status="pending_review")

    def ask(_):
        result = AnalysisResultReviewTool().invoke(
            {"analysis_run_id": ref.id, "analysis_run_version": ref.version}, ctx)
        return {"entry": result.review_feedback_entry, "decision": result.conversation_review_decision}

    graph = StateGraph(dict)
    graph.add_node("ask", ask)
    graph.add_edge(START, "ask")
    graph.add_edge("ask", END)
    graph = graph.compile(checkpointer=InMemorySaver())
    cfg = {"configurable": {"thread_id": ctx.thread_id}}
    assert graph.invoke({}, cfg)["__interrupt__"]
    decision = {"action": "revise", "feedback": "Estimate separately by sex. Revise the data inputs if needed."}
    response = graph.invoke(Command(resume=decision), cfg)
    events = ctx.artifact_store.snapshot()["conversation_events"]
    ctx = _record_event(ctx, build_review_decision_event(
        actor="human", user_turn_hash=events[-1]["user_turn_hash"], **response["decision"]))
    return replace(ctx, analysis_review_feedback_history=(response["entry"],)), ref


@pytest.fixture
def result_review(runtime):
    ctx, plan = _original_turn(runtime)
    registry = build_db_rag_tool_registry()
    dataset = registry.invoke("dbrag-validate_and_extract", {
        "plan_id": plan.id, "plan_version": plan.version, "sql": "SELECT id, age FROM participants",
    }, context=ctx).artifacts[0]
    ctx = _review_dataset(ctx, registry, plan, dataset, {"action": "approve"})
    ctx, run = reject_estimate(ctx, dataset)
    return ctx, plan, dataset, run


def test_result_revision_permits_only_a_reviewable_draft_for_its_input(result_review):
    ctx, plan, dataset, run = result_review
    before = ctx.artifact_store.snapshot()
    draft = ctx.artifact_store.require(_propose(ctx, plan))
    assert draft.status == "draft" and draft.provenance["revision_of"] == asdict(plan)
    assert draft.provenance["revision_request"]["event_id"] == before["conversation_events"][-1]["event_id"]
    assert draft.provenance["analysis_revision"] == asdict(run)
    assert ctx.artifact_store.snapshot()["datasets"] == before["datasets"]
    assert ctx.artifact_store.require(plan).status == "approved"
    assert ctx.artifact_store.require(dataset).status == "active"
    assert analysis_revision(ctx, input_dataset=ArtifactIdentity(**asdict(dataset)))[0] == run
    assert ctx.analysis_review_feedback_history[-1]["feedback"] in prompt(ctx)
    assert plan.id in prompt(ctx)
    other = ctx.artifact_store.save_dataset_plan(
        DatasetPlan(**ctx.artifact_store.require(plan).content), status="approved",
        provenance={"thread_id": ctx.thread_id})
    with pytest.raises(ToolExecutionError, match="no current human authorization"):
        _propose(ctx, other)


@pytest.mark.parametrize("damage", ["timestamp", "user", "text", "run", "version", "transition", "thread",
                                    "dataset", "inactive", "withdrawn", "replacement"])
def test_inconsistent_result_review_cannot_authorize_revision(result_review, damage):
    ctx, plan, dataset, run = result_review
    snapshot = ctx.artifact_store.snapshot()
    event = snapshot["conversation_events"][-1]
    entry = dict(ctx.analysis_review_feedback_history[-1])
    record = snapshot["files"][run.id]["content"]
    if damage == "timestamp":
        entry["timestamp"] = event["created_at"]
    elif damage == "user":
        event["user_turn_hash"] = "other"
    elif damage == "text":
        event["text"] = "Something else"
    elif damage == "run":
        entry["analysis_run_id"] = "other"
    elif damage == "version":
        entry["analysis_run_version"] = True
    elif damage == "transition":
        record["provenance"]["status_transitions"][-1]["actor"] = "other"
    elif damage == "thread":
        record["provenance"]["thread_id"] = "other"
    elif damage == "dataset":
        record["content"]["dataset"]["version"] = 99
    elif damage == "inactive":
        snapshot["datasets"][dataset.id]["status"] = "superseded"
    elif damage == "withdrawn":
        event["decision"] = "cancel"
    else:
        entry["replacement_analysis_run"] = asdict(run)
    ctx = replace(ctx, artifact_store=StateArtifactStore(snapshot), analysis_review_feedback_history=(entry,))
    with pytest.raises(ToolExecutionError, match="no current human authorization"):
        _propose(ctx, plan)
    assert ctx.artifact_store.snapshot() == snapshot


def test_later_question_retains_history_without_inheriting_result_revision(result_review):
    ctx, plan, dataset, run = result_review
    ctx = _record_user(ctx, "separate-turn", "What is two plus two?")
    assert ctx.analysis_review_feedback_history[0]["analysis_run_id"] == run.id
    assert analysis_revision(ctx) == (None, None)
    assert analysis_revision(ctx, input_dataset=ArtifactIdentity(**asdict(dataset))) == (None, None)
    assert "Estimate separately by sex" not in prompt(ctx)
    with pytest.raises(ToolExecutionError, match="no current human authorization"):
        _propose(ctx, plan)


def test_clarification_after_approval_survives_replanning_and_new_direction(runtime):
    ctx, original = _original_turn(runtime)
    assert "Investigator instructions" not in prompt(ctx)
    ctx = _clarified_revision(ctx, answer="Compare by sex in the full cohort.")
    draft = _propose(ctx, original)
    current = ctx.artifact_store.save_dataset_plan(
        DatasetPlan(**ctx.artifact_store.require(draft).content), status="approved",
        prior_id=draft.id, prior_version=draft.version, provenance={"thread_id": ctx.thread_id})
    assert "Compare by sex in the full cohort." in prompt(ctx)
    assert current.id in prompt(ctx)
    old = ctx.artifact_store.require(original).content
    registry = build_db_rag_tool_registry()
    for args in ({}, {"prior_id": original.id, "prior_version": original.version}):
        with pytest.raises(ToolExecutionError) as caught:
            registry.invoke("dbrag-save_dataset_plan", {"plan": old, **args}, context=ctx)
        assert caught.value.code == "PLAN_REVISION_OUTDATED"
        assert caught.value.details["prior_id"] == current.id
    ctx = _clarified_revision(ctx, answer="Go back to the age-only plan.")
    result = registry.invoke("dbrag-save_dataset_plan", {
        "plan": old, "prior_id": current.id, "prior_version": current.version}, context=ctx)
    assert ctx.artifact_store.require(result.artifacts[0]).provenance["revision_of"] == asdict(current)


def test_initial_cycle_selection_does_not_change_autonomous_context(runtime):
    ctx, _ = _original_turn(runtime)
    ctx = replace(ctx, artifact_store=StateArtifactStore())
    ctx = _record_user(ctx, "b918941fac475a0e", "Select age")
    pristine = prompt(ctx)
    ctx = _clarified_revision(ctx, answer="2017-2018")
    assert prompt(ctx) == pristine


def test_parallel_dataset_revisions_survive_review_of_another_release(native_semantic_revision):
    ctx, reg, prior, _, feedback, pooled, _ = native_semantic_revision
    study = "nhanes-2017-2018"
    reg.invoke("nhanes-codebooks", {"study_id": study, "tables": ["DEMO_J"]}, context=ctx)
    def field(col):
        return dict(source="blackswan-2017-2018", table="DEMO_J", column=col)
    single = dict(study_id=study, goal="Ages in one cycle", required_fields=[field("SEQN")],
                  concepts=[dict(concept_id="age", label="Age", fields=[field("AGE")])])
    _, other = _approve_native(ctx, reg, single)
    second = _extract_native(ctx, reg, other)
    turn = "cb37a201edf18053"
    ctx = _review_dataset(ctx, reg, other, second, {"action": "revise", "feedback": "Change cycle two."}, turn_hash=turn)
    for approved in (False, True):
        if approved:
            ctx = _review_dataset(ctx, reg, other, second, {"action": "approve"}, turn_hash=turn)
        assert current_dataset_review_feedback(ctx, prior) == feedback
        assert bool(current_dataset_review_feedback(ctx, other)) is not approved
        with pytest.raises(ToolExecutionError) as caught:
            reg.invoke("dbrag-save_dataset_plan", {"plan": pooled}, context=ctx)
        assert caught.value.code == "PLAN_REVISION_PREDECESSOR_REQUIRED"
        draft, = reg.invoke("dbrag-save_dataset_plan", {
            "plan": pooled, "prior_id": prior.id, "prior_version": prior.version}, context=ctx).artifacts
        assert ctx.artifact_store.require(draft).provenance["nhanes_revision_feedback"]["id"] == feedback.id


@pytest.mark.parametrize("restored_file", [False, True])
def test_correct_approved_replacement_during_open_dataset_review(native_semantic_revision, restored_file):
    from test_nhanes_mcp_workflow import review
    from test_nhanes_python_extraction import _registered_file

    ctx, reg, original, first, feedback, plan, _ = native_semantic_revision
    _, current = _approve_native(ctx, reg, dict(plan, filters=[]),
                                 prior_id=original.id, prior_version=original.version)
    intermediate = _extract_native(ctx, reg, current)
    # Restore between approval and the analyst noticing an incorrect cohort.
    saved = ctx.artifact_store.snapshot()
    if restored_file:
        saved["files"][intermediate.id] = dict(
            _registered_file(intermediate), producer="nhanes-extract", mime="application/json",
            summary="Intermediate dataset", created_at=saved["files"][current.id]["created_at"])
        del saved["datasets"][intermediate.id]
    ctx = replace(ctx, artifact_store=StateArtifactStore(saved))
    store = ctx.artifact_store
    assert "mutually exclusive" in prompt(ctx)
    target = {"prior_id": current.id, "prior_version": current.version}
    for stale in ({}, {"prior_id": original.id, "prior_version": original.version}):
        with pytest.raises(ToolExecutionError) as error:
            reg.invoke("dbrag-save_dataset_plan", {"plan": plan, **stale}, context=ctx)
        assert error.value.details == target
        assert store.snapshot() == saved

    def save(parent):
        args = {"plan": plan, "prior_id": parent.id, "prior_version": parent.version}
        return store.require(reg.invoke("dbrag-save_dataset_plan", args, context=ctx).artifacts[0])

    draft = save(current)
    assert draft.status == "draft" and draft.version == current.version + 1
    assert draft.provenance["revision_of"] == {"id": current.id, "kind": current.kind, "version": current.version}
    assert draft.provenance["nhanes_revision_feedback"] == {"id": feedback.id, "version": feedback.version}
    assert draft.provenance["nhanes_revision_predecessor"] == {"id": intermediate.id, "version": intermediate.version}
    with pytest.raises(ToolExecutionError):
        _extract_native(ctx, reg, draft)
    edited = save(draft)
    assert edited.status == "draft" and store.snapshot()["datasets"] == saved["datasets"]
    _, approved = review(ctx, reg, "dbrag-request_dataset_plan_review",
                         {"plan_id": edited.id, "version": edited.version}, {"action": "approve"})
    final = store.require(approved["refs"][0])
    assert store.require(current.id) == current and store.require(original.id) == original
    corrected = _extract_native(ctx, reg, final)
    assert corrected.content["row_count"] < intermediate.content["row_count"]
    assert all(store.require(ds.id).status == "pending_review" for ds in (first, intermediate, corrected))
    for invalid in ({"id": first.id, "version": first.version},
                    {"id": intermediate.id, "version": intermediate.version + 1}):
        broken = store.snapshot()
        broken["files"][final.id]["content"]["provenance"]["nhanes_revision_predecessor"] = invalid
        damaged = StateArtifactStore(broken)
        with pytest.raises((ValueError, KeyError)):
            damaged.nhanes_pending_ancestors(corrected.provenance)
        assert damaged.snapshot() == broken
    with pytest.raises(ToolExecutionError) as stale:
        save(current)
    assert stale.value.details == {"prior_id": final.id, "prior_version": final.version}
    review(ctx, reg, "dbrag-request_dataset_review",
           {"dataset_id": corrected.id, "dataset_version": corrected.version}, {"action": "approve"})
    assert store.require(corrected.id).status == "active"
    for ds in (first, intermediate):
        previous = store.require(ds.id)
        assert previous.status == "superseded"
        store.require_nhanes_review_closure(previous, thread_id=ctx.thread_id)
    assert current_dataset_review_feedback(ctx) is None
    with pytest.raises(ToolExecutionError) as closed:
        save(final)
    assert closed.value.code == "PLAN_REVISION_NOT_AUTHORIZED"


def test_correction_keeps_its_own_feedback_when_another_dataset_is_reviewed(native_semantic_revision):
    ctx, reg, original, _, feedback, plan, _ = native_semantic_revision
    _, current = _approve_native(ctx, reg, plan, prior_id=original.id, prior_version=original.version)
    # A different cohort from the same study gets a later revision request.
    other = ctx.artifact_store.save_dataset_plan(
        DatasetPlan(**dict(original.content, goal="Other cohort")), status="approved",
        provenance={"thread_id": ctx.thread_id})
    other_data = _extract_native(ctx, reg, other)
    ctx = _review_dataset(ctx, reg, other, other_data, {"action": "revise", "feedback": "Change this cohort."},
                          turn_hash="cb37a201edf18053")
    draft, = reg.invoke("dbrag-save_dataset_plan", {
        "plan": dict(plan, goal="Recheck original cohort"), "prior_id": current.id, "prior_version": current.version,
    }, context=ctx).artifacts
    assert ctx.artifact_store.require(draft).provenance["nhanes_revision_feedback"]["id"] == feedback.id
    assert ctx.artifact_store.require(other_data.id) == other_data


def test_open_review_follows_only_the_verified_approved_plan(native_semantic_revision):
    ctx, reg, original, _, _, plan, _ = native_semantic_revision
    _, current = _approve_native(ctx, reg, plan, prior_id=original.id, prior_version=original.version)
    args = {"plan": dict(plan, goal="Correct the eligibility rule"), "prior_id": current.id,
            "prior_version": current.version}
    # Plan approval alone must allow a new proposal even before extraction.
    snapshot = ctx.artifact_store.snapshot()
    draft, = reg.invoke("dbrag-save_dataset_plan", args, context=ctx).artifacts
    assert ctx.artifact_store.require(draft).status == "draft"
    for damage in ("feedback", "thread", "parent", "closed_turn"):
        broken = StateArtifactStore(snapshot).snapshot()
        item = broken["files"][current.id]["content"]["provenance"]
        if damage == "feedback":
            item["nhanes_revision_feedback"]["id"] = "another-review"
        elif damage == "thread":
            item["thread_id"] = "another-thread"
        elif damage == "parent":
            broken["files"][item["supersedes"]]["content"]["provenance"]["revision_of"]["id"] = "unrelated"
        else:
            broken["conversation_events"] = []
        damaged = replace(ctx, artifact_store=StateArtifactStore(broken))
        with pytest.raises(ToolExecutionError):
            reg.invoke("dbrag-save_dataset_plan", args, context=damaged)
        assert damaged.artifact_store.snapshot() == broken


def test_unrelated_standalone_analysis_cannot_consume_a_dataset_correction(result_review):
    ctx, _, _, _ = result_review
    assert analysis_revision(ctx) == (None, None)


def test_only_approval_of_a_linked_analysis_resolves_a_revision(result_review):
    from langchain_core.messages import AIMessage
    from epi_agent.runtime import EpiAgentRuntimeConfig, _execute_tools
    from epi_agent.tool_packs.analysis.review import build_analysis_review_tool_registry
    from utils.model_runtime_profiles import model_runtime_profile

    ctx, _, dataset, rejected = result_review
    entry = ctx.analysis_review_feedback_history[-1]
    revised = save_analysis_run(
        ctx.artifact_store, AnalysisRun(method="custom_python", specification={}, runtime={}, dataset=asdict(dataset)),
        thread_id=ctx.thread_id, status="pending_review", prior_analysis_run=rejected,
        reviewer_feedback=entry["feedback"])
    message = AIMessage(content="", tool_calls=[dict(
        id="review", name="analysis-request_result_review",
        args={"analysis_run_id": revised.id, "analysis_run_version": revised.version})])
    config = EpiAgentRuntimeConfig(
        agent_name="epi_agent", system_prompt="", registry=build_analysis_review_tool_registry(),
        studies=ctx.studies, model_profile=model_runtime_profile("gpt-5.4"),
        context_factory=lambda _state, _config, store: replace(ctx, artifact_store=store))
    graph = StateGraph(dict)
    graph.add_node("review", lambda state: _execute_tools(
        state, {"configurable": {"thread_id": ctx.thread_id}}, agent_config=config))
    graph.add_edge(START, "review")
    graph.add_edge("review", END)
    graph = graph.compile(checkpointer=InMemorySaver())
    cfg = {"configurable": {"thread_id": ctx.thread_id}}
    state = {"messages": [message], "artifacts": ctx.artifact_store.snapshot(),
             "analysis_review_feedback_history": [entry], "meta": {"last_user_message_hash": "b918941fac475a0e"}}
    assert graph.invoke(state, cfg)["__interrupt__"]
    result = graph.invoke(Command(resume={"action": "approve"}), cfg)
    history = result["analysis_review_feedback_history"]
    assert history == [{**entry, "replacement_analysis_run": asdict(revised)}]
    assert result["artifacts"]["datasets"] == state["artifacts"]["datasets"]
    assert result["artifacts"]["files"][rejected.id]["status"] == "rejected"


def test_restored_result_revision_identifies_the_input_and_still_requires_review(result_review):
    from epi_agent.runtime import analysis_completion_issues

    ctx, plan, dataset, _ = result_review
    assert '"input_plan_id":"' + plan.id + '"' in prompt(ctx)
    assert '"dataset_id":"' + dataset.id + '"' in prompt(ctx)
    draft = _propose(ctx, plan)
    state = {"artifacts": ctx.artifact_store.snapshot(),
             "meta": {"thread_id": ctx.thread_id, "last_user_message_hash": "b918941fac475a0e"},
             "analysis_review_feedback_history": list(ctx.analysis_review_feedback_history)}
    assert analysis_completion_issues(state) == [f"dataset_plan_review_required:{draft.id}:v{draft.version}"]


def test_revised_input_carries_original_result_link_while_independent_input_does_not(result_review):
    ctx, plan, dataset, rejected = result_review
    registry = build_db_rag_tool_registry()
    draft = _propose(ctx, plan)
    replacement = ctx.artifact_store.save_dataset_plan(
        DatasetPlan(**ctx.artifact_store.require(draft).content), status="approved",
        prior_id=draft.id, prior_version=draft.version, provenance={"thread_id": ctx.thread_id})
    new = registry.invoke("dbrag-validate_and_extract", {
        "plan_id": replacement.id, "plan_version": replacement.version, "sql": "SELECT id, age, sex FROM participants",
    }, context=ctx).artifacts[0]
    ctx = _review_dataset(ctx, registry, replacement, new, {"action": "approve"})
    assert analysis_revision(ctx, input_dataset=ArtifactIdentity(**asdict(new)))[0] == rejected
    assert analysis_revision(ctx, input_dataset=ArtifactIdentity(**asdict(dataset))) == (None, None)
    assert ctx.artifact_store.require(dataset).status == "active"


def test_two_reviewed_results_keep_their_own_feedback_and_plan_authority(result_review):
    first, plan, dataset, run = result_review
    other_plan = first.artifact_store.save_dataset_plan(
        DatasetPlan(**first.artifact_store.require(plan).content), status="approved",
        provenance={"thread_id": first.thread_id})
    registry = build_db_rag_tool_registry()
    other = registry.invoke("dbrag-validate_and_extract", {
        "plan_id": other_plan.id, "plan_version": other_plan.version, "sql": "SELECT id, age FROM participants",
    }, context=first).artifacts[0]
    ctx = _review_dataset(first, registry, other_plan, other, {"action": "approve"})
    ctx, other_run = reject_estimate(ctx, other)
    ctx = replace(ctx, analysis_review_feedback_history=(
        *first.analysis_review_feedback_history, *ctx.analysis_review_feedback_history))
    for prior, source, rejected in ((plan, dataset, run), (other_plan, other, other_run)):
        assert analysis_revision(ctx, input_dataset=ArtifactIdentity(**asdict(source)))[0] == rejected
        draft = ctx.artifact_store.require(_propose(ctx, prior))
        assert draft.provenance["analysis_revision"] == asdict(rejected)


def test_autonomous_delegation_after_approval_does_not_change_prompt_or_block_reuse(runtime):
    ctx, plan = _original_turn(runtime)
    original = prompt(ctx)
    ctx = _clarified_revision(ctx, answer="Let the agent decide.")
    assert prompt(ctx) == original
    assert _propose(ctx, plan).version == plan.version + 1


def test_human_change_is_later_than_original_question_and_tool_results(runtime):
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from langchain_aws.chat_models.bedrock_converse import _messages_to_bedrock
    from epi_agent.runtime import EpiAgentRuntimeConfig, _prepare_model_request
    from utils.model_runtime_profiles import model_runtime_profile

    ctx, _ = _original_turn(runtime)
    latest = "Report adults aged 40 or older."
    ctx = _clarified_revision(ctx, answer=latest)
    messages = [HumanMessage(content="Report adults aged 20 or older."),
                AIMessage(content="", tool_calls=[dict(id="review", name="review", args={})]),
                ToolMessage(tool_call_id="review", content="approved")]
    config = EpiAgentRuntimeConfig(
        agent_name="epi_agent", system_prompt="Analyze the study.", registry=build_db_rag_tool_registry(),
        studies=ctx.studies, context_factory=None, model_profile=model_runtime_profile("gpt-5.4"),
        context_prompt_factory=build_epi_agent_context_prompt)
    state = {"artifacts": ctx.artifact_store.snapshot(), "meta": {"thread_id": ctx.thread_id}, "messages": messages}
    _, _, _, sent, _ = _prepare_model_request(state, agent_config=config)
    assert isinstance(sent[-1], HumanMessage) and latest in sent[-1].content
    assert isinstance(sent[-2], ToolMessage)
    assert sum(latest in str(m.content) for m in sent) == 1
    assert state["messages"] == messages
    wire, _ = _messages_to_bedrock(sent)
    assert wire[-1]["role"] == "user"
    assert latest in wire[-1]["content"][-1]["text"]
    assert "toolResult" in wire[-1]["content"][0]
