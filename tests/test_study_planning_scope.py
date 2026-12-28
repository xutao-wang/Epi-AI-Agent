"""Check actual graph requests and repairs against live tool dispatch."""
import asyncio
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
import json

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

import pytest

from epi_agent.agent import build_general_epi_agent_graph, build_general_agent_config
from epi_agent.artifacts import dataset_plan_from_artifact
from epi_agent.optional_provider import bind_studies
from epi_agent.protocol import ToolExecutionError
from epi_agent.studies import StudyRegistry
from test_planner_study_binding import context, save  # two unrelated SQL packages with identical schemas
from test_nhanes_python_extraction import native_semantic_revision, _approve_native
from graph.state import MetaKeys
from utils.attachment_artifacts import LocalAttachmentStore
from utils.attachment_readers import AttachmentReaderService
from utils.model_runtime_profiles import model_runtime_profile


def _service(tmp_path: Path) -> AttachmentReaderService:
    return AttachmentReaderService(
        LocalAttachmentStore(tmp_path),
        runtime_root=tmp_path,
    )


def _state(*, active_study_id: str | None = None) -> dict[str, Any]:
    state: dict[str, Any] = {
        "messages": [HumanMessage(content="What is incidence?")],
        "authorized_attachment_ids": [],
        "artifact_ids": [],
        "artifacts": {},
        "meta": {
            MetaKeys.THREAD_ID: "thread-1",
            MetaKeys.LAST_USER_MESSAGE_HASH: "turn-1",
        },
        "output": {},
        "final_response": None,
        "iteration_count": 0,
        "failure_signatures": [],
        "current_turn_artifact_refs": [],
        "analysis_review_feedback_history": [],
    }
    if active_study_id is not None:
        state["active_study_id"] = active_study_id
    return state


class RecordingModel:
    def __init__(self, calls):
        self.calls = iter(calls)
        self.inputs = []

    def bind_tools(self, schemas):
        self.schemas = {t["function"]["name"]: t["function"] for t in schemas}
        return self

    def invoke(self, messages, **kwargs):
        self.inputs.append((messages, self.schemas))
        call = next(self.calls, None)
        if call is None:
            return AIMessage(content="Done.")
        name, args = call
        return AIMessage(content="", tool_calls=[dict(id=f"call-{len(self.inputs)}", name=name, args=args)])

    async def ainvoke(self, messages, **kwargs):
        return self.invoke(messages, **kwargs)


def graph(studies, tmp_path, model):
    return build_general_epi_agent_graph(
        llm=model, model_profile=model_runtime_profile("gpt-5.4"),
        studies=studies, service=_service(tmp_path), runtime_root=tmp_path,
    )


def installed(context):
    return bind_studies(context.studies, {"EPI_NHANES_MCP_CYCLES": "2015-2016,2017-2018"})


def lookup(study="north"):
    return ("dbrag-search_catalog", {"study_id": study, "queries": ["wind"]})


def input_text(request):
    messages, tools = request
    return "\n".join([messages[0].content,
        *(str(m.content) for m in messages if isinstance(m, HumanMessage)
          and "installed_study_routing_evidence" in str(m.content)), json.dumps(tools)])


def test_discover_then_scope_real_sql_prompt_schema_and_repair(context, tmp_path):
    model = RecordingModel([lookup(), ("dbrag-save_dataset_plan", {"plan": "bad"})])
    graph(installed(context), tmp_path, model).invoke(_state())
    routing, sql, repair = model.inputs
    assert all(s in input_text(routing) for s in ("north sampling", "south sampling", "NHANES"))
    assert "nhanes-search" in routing[1] and "dbrag-search_catalog" in routing[1]
    assert "nhanes-extract" not in routing[1]
    assert not any(key in input_text(routing) for key in ("SEQN", "plan.cycles", "column_map"))
    assert "dbrag-save_dataset_plan" not in routing[1]
    for request in (sql, repair):
        text = input_text(request)
        assert "north sampling" in text and "south sampling" not in text
        assert "NHANES" not in text.upper() and "SEQN" not in text
        assert "SQL-backed studies only:" in text
        assert "dbrag-validate_and_extract" in request[1]
        assert "Put renames in aliases" in text
        assert "pool_derivations" not in text
    err = next(m for m in repair[0] if isinstance(m, ToolMessage) and m.status=="error")
    assert "INVALID_ARGUMENTS" in err.content and "pool_derivations" not in err.content


def test_sql_only_and_mixed_get_same_planning_contract(context, tmp_path):
    contracts = []
    for studies in (StudyRegistry([context.studies.require("north")]), installed(context)):
        model = RecordingModel([("study-design-search", {"study_id": "north", "query": "stations"})])
        graph(studies, tmp_path, model).invoke(_state())
        messages, tools = model.inputs[-1]
        contracts.append((tools["dbrag-save_dataset_plan"], messages[0].content))
        assert "NHANES" not in input_text(model.inputs[-1]).upper()
    assert contracts[0][0] == contracts[1][0]


def test_scoped_validator_rejects_tools_and_cross_study_saves(context, tmp_path):
    model = RecordingModel([
        lookup(), ("nhanes-extract", {"plan_id": "unknown", "plan_version": 1}),
        ("dbrag-save_dataset_plan", {"plan": {"study_id": "south", "goal": "Wind",
            "tables": [{"names":["readings"], "columns":["wind"], "join":"anchor"}]}}),
    ])
    result = graph(installed(context), tmp_path, model).invoke(_state())
    errors = [m.content for m in result["messages"] if isinstance(m, ToolMessage) and m.status=="error"]
    assert any("UNKNOWN_TOOL" in msg for msg in errors)
    assert any("STUDY_NOT_AVAILABLE" in msg or "PLAN_STUDY_UNAVAILABLE" in msg for msg in errors)
    assert not any(r["kind"]=="dataset_plan" for r in result["current_turn_artifact_refs"])


def test_explicit_rediscovery_and_new_turn_do_not_keep_an_old_selection(context, tmp_path):
    model = RecordingModel([lookup(), ("studies-reconsider", {}), lookup("south")])
    runtime = graph(installed(context), tmp_path, model)
    result = runtime.invoke(_state())
    assert "south sampling" not in input_text(model.inputs[1])
    assert "nhanes-search" in model.inputs[2][1]
    assert "north sampling" not in input_text(model.inputs[3])
    assert "south sampling" in input_text(model.inputs[3])
    fresh = _state()
    fresh["artifacts"] = result["artifacts"]
    fresh["messages"] = [*result["messages"], HumanMessage(content="A different question")]
    runtime.invoke(fresh)
    assert "nhanes-search" in model.inputs[-1][1]
    assert "north sampling" in input_text(model.inputs[-1])


def test_async_selection_from_mcp_evidence_is_provider_specific(context, tmp_path):
    studies = installed(context)
    study = studies.require("nhanes-2017-2018")
    record = context.artifact_store.save_artifact(kind="nhanes_codebook", content={"cycle":"2017-2018"},
        provenance={"study_id":study.study_id, "package_version":study.package_version,
                    "source_id":study.source_id, "producer":"nhanes-codebooks"}, summary="book")
    state = dict(_state(), current_turn_artifact_refs=[asdict(record)], artifacts=context.artifact_store.snapshot())
    model = RecordingModel([])
    runtime = graph(studies, tmp_path, model)
    asyncio.run(runtime.ainvoke(state))
    request, = model.inputs
    text = input_text(request)
    assert "north sampling" not in text and "south sampling" not in text
    assert "SEQN" in text and "nhanes-extract" in request[1]
    assert "dbrag-validate_and_extract" not in request[1] and "dbrag-search_catalog" not in request[1]
    assert "SQL-backed studies only:" not in text
    schema = json.dumps(request[1]["dbrag-save_dataset_plan"])
    assert "cycles" in schema and "first_by" not in schema and "SQL" not in schema


def test_stale_or_missing_package_never_selects_another_study(context, tmp_path):
    model = RecordingModel([lookup()])
    result = graph(installed(context), tmp_path, model).invoke(_state())
    north = context.studies.require("north")
    for studies in (StudyRegistry([replace(north, package_version="2"), context.studies.require("south")]),
                    StudyRegistry([context.studies.require("south")])):
        model = RecordingModel([])
        mixed = bind_studies(studies, {"EPI_NHANES_MCP_CYCLES":"2017-2018"})
        graph(mixed, tmp_path, model).invoke(dict(_state(), artifacts=result["artifacts"],
                                              current_turn_artifact_refs=result["current_turn_artifact_refs"]))
        assert "nhanes-search" in model.inputs[0][1] and "nhanes-extract" not in model.inputs[0][1]
        assert "south sampling" in input_text(model.inputs[0])


def test_opening_another_studys_plan_does_not_switch_scope(context, tmp_path):
    _, ref = save(context)
    model = RecordingModel([lookup("south"), ("dbrag-open_artifact", dict(artifact_id=ref.id, version=ref.version))])
    graph(installed(context), tmp_path, model).invoke(dict(_state(), artifacts=context.artifact_store.snapshot()))
    assert "north sampling" not in input_text(model.inputs[-1])
    assert "south sampling" in input_text(model.inputs[-1])
    assert any(isinstance(m, ToolMessage) and m.status == "error" and "STUDY_NOT_AVAILABLE" in m.content
               for m in model.inputs[-1][0])


def test_reselecting_same_exact_plan_after_rediscovery(context, tmp_path):
    _, ref = save(context)
    validate = ("dbrag-validate_dataset_plan", dict(plan_id=ref.id, plan_version=ref.version))
    model = RecordingModel([validate, ("studies-reconsider", {}), validate])
    graph(installed(context), tmp_path, model).invoke(dict(_state(), artifacts=context.artifact_store.snapshot()))
    assert "nhanes-search" in model.inputs[2][1]
    assert "dbrag-validate_and_extract" in model.inputs[3][1]
    assert "nhanes-search" not in model.inputs[3][1]


def config_for(studies, tmp_path):
    return build_general_agent_config(studies=studies, service=_service(tmp_path), runtime_root=tmp_path,
                                      model_profile=model_runtime_profile("gpt-5.4"))


@pytest.mark.parametrize("status", ["draft", "approved"])
def test_legacy_plan_can_be_checked_but_its_approval_cannot_be_reused(context, tmp_path, status):
    _, ref = save(context)
    store = context.artifact_store
    legacy = store.save_dataset_plan(dataset_plan_from_artifact(store.require(ref)), status=status)
    model = RecordingModel([("dbrag-validate_dataset_plan", dict(plan_id=legacy.id, plan_version=legacy.version))])
    graph(installed(context), tmp_path, model).invoke(dict(_state(), artifacts=store.snapshot()))
    messages, tools = model.inputs[-1]
    if status == "draft":
        assert "dbrag-request_dataset_plan_review" in tools
        assert "nhanes-search" not in tools
    else:
        assert any(isinstance(m, ToolMessage) and "PLAN_PACKAGE_CHANGED" in m.content for m in messages)
        assert "dbrag-validate_and_extract" not in tools


@pytest.fixture
def dual_source(context, tmp_path):
    study_id = "nhanes-2017-2018"
    origin = context.studies.require("north")
    design = replace(origin.study_design, study_id=study_id)
    dual = replace(origin, study_id=study_id, study_design=design, study_overview=design)
    studies = bind_studies(StudyRegistry([dual]), {"EPI_NHANES_MCP_CYCLES":"2017-2018"})
    config = config_for(studies, tmp_path)
    plan = dict(study_id=study_id, goal="Wind", tables=[dict(names=["readings"], columns=["wind"], join="anchor")])
    from epi_agent.db_rag.tools import build_db_rag_tool_registry
    old = replace(context, studies=StudyRegistry([dual]))
    ref, = build_db_rag_tool_registry(studies=old.studies).invoke(
        "dbrag-save_dataset_plan", {"plan":plan}, context=old).artifacts
    return config, plan, ref


@pytest.mark.parametrize("design_first", [True, False])
def test_dual_source_batch_preserves_exact_sql_route_in_either_order(context, dual_source, design_first):
    from epi_agent.runtime import _execute_tools

    config, plan, ref = dual_source
    calls = [
        dict(id="check", name="dbrag-validate_dataset_plan", args=dict(plan_id=ref.id, plan_version=ref.version)),
        dict(id="design", name="study-design-search", args=dict(study_id=plan["study_id"], query="stations")),
    ]
    if design_first:
        calls.reverse()
    state = dict(_state(), artifacts=context.artifact_store.snapshot())
    state["messages"].append(AIMessage(content="", tool_calls=calls))
    result = _execute_tools(state, {"configurable":{"thread_id": context.thread_id}}, agent_config=config)
    assert len(result["messages"]) == 2 and all(m.status == "success" for m in result["messages"])
    selected = config.for_state({**state, **result})
    assert list(selected.studies.require(plan["study_id"]).data_sources) == ["sensors"]


def test_dual_source_design_after_reset_does_not_revive_prior_sql_selection(context, dual_source):
    config, plan, ref = dual_source
    store = context.artifact_store
    state = dict(_state(), artifacts=store.snapshot(), current_turn_artifact_refs=[asdict(ref)])
    selected = config.for_state(state)
    reset, = selected.registry.invoke("studies-reconsider", {}, context=selected.context_factory(state, {}, store)).artifacts
    state.update(artifacts=store.snapshot(), current_turn_artifact_refs=[asdict(ref), asdict(reset)])
    discovery = config.for_state(state)
    design, = discovery.registry.invoke("study-design-search", dict(study_id=plan["study_id"], query="stations"),
                                        context=discovery.context_factory(state, {}, store)).artifacts
    state.update(artifacts=store.snapshot(), current_turn_artifact_refs=[asdict(ref), asdict(reset), asdict(design)])
    assert list(config.for_state(state).studies.require(plan["study_id"]).data_sources) == ["blackswan-2017-2018"]


def test_dual_source_rejects_wrong_provider_shape_and_preserves_sql_lineage(context, dual_source):
    config, plan, ref = dual_source
    study_id = plan["study_id"]
    book = context.artifact_store.save_artifact(kind="nhanes_codebook", content={"cycle":"2017-2018"},
        provenance={"study_id":study_id, "package_version":"1", "source_id":"blackswan-2017-2018"}, summary="book")
    for evidence, wrong in [(book, plan), (ref, dict(plan, cycles=["2017-2018"]))]:
        state = dict(_state(), current_turn_artifact_refs=[asdict(evidence)], artifacts=context.artifact_store.snapshot())
        current = config.for_state(state)
        tools = {t.spec.name for t in current.registry.tools()}
        assert ("nhanes-extract" in tools) == (evidence == book)
        assert ("dbrag-validate_and_extract" in tools) == (evidence == ref)
        ctx = current.context_factory(state, {}, context.artifact_store)
        expected = "sensors" if evidence == ref else "blackswan-2017-2018"
        assert list(ctx.studies.require(study_id).data_sources) == [expected]
        if evidence == book:
            with pytest.raises(ToolExecutionError) as mismatch:
                current.registry.invoke("dbrag-open_artifact", dict(artifact_id=ref.id, version=ref.version),
                                        context=ctx, from_model=True)
            assert mismatch.value.code == "PLAN_SOURCE_UNAVAILABLE"
        design_ref, = current.registry.invoke("study-design-search", dict(study_id=study_id, query="stations"),
                                              context=ctx, from_model=True).artifacts
        followup = dict(state, current_turn_artifact_refs=[asdict(evidence), asdict(design_ref)],
                        artifacts=ctx.artifact_store.snapshot())
        after_design = config.for_state(followup)
        assert list(after_design.studies.require(study_id).data_sources) == [expected]
        assert {t.spec.name for t in after_design.registry.tools()} == tools
        if evidence == ref:
            assert "nhanes_mcp" not in current.context_prompt_factory(state)
            result = current.registry.invoke("dbrag-search_catalog", dict(study_id=study_id, queries=["wind"]),
                                             context=ctx, from_model=True)
            assert result.artifacts[0].kind == "catalog_search"
            catalog_ref = result.artifacts[0]
            mcp_state = dict(state, current_turn_artifact_refs=[asdict(book)], artifacts=ctx.artifact_store.snapshot())
            mcp = config.for_state(mcp_state)
            with pytest.raises(ToolExecutionError) as stale:
                mcp.registry.invoke("dbrag-open_artifact", dict(artifact_id=catalog_ref.id, version=catalog_ref.version),
                                    context=mcp.context_factory(mcp_state, {}, ctx.artifact_store), from_model=True)
            assert stale.value.code == "METADATA_STALE"
        with pytest.raises(ToolExecutionError) as error:
            current.registry.invoke("dbrag-save_dataset_plan", {"plan":wrong}, context=ctx, from_model=True)
        assert error.value.code == "INVALID_ARGUMENTS"


def test_provider_overview_cannot_supply_mcp_planning_instructions_to_sql(context, tmp_path):
    study_id = "nhanes-2017-2018"
    study = replace(context.studies.require("north"), study_id=study_id, study_design=None, study_overview=None)
    config = config_for(bind_studies(StudyRegistry([study]), {"EPI_NHANES_MCP_CYCLES":"2017-2018"}), tmp_path)
    _, ref = save(context)
    raw = context.artifact_store.require(ref)
    sql_plan = dataset_plan_from_artifact(raw).model_copy(update={"study_id":study_id})
    ref = context.artifact_store.save_dataset_plan(sql_plan, provenance={"package_version":study.package_version})
    state = dict(_state(), current_turn_artifact_refs=[asdict(ref)], artifacts=context.artifact_store.snapshot())
    scoped = config.for_state(state)
    assert list(scoped.studies.require(study_id).data_sources) == ["sensors"]
    assert "plan.cycles" not in scoped.context_prompt_factory(state)
    assert "plan.cycles" not in config.for_state({}).context_prompt_factory({})


def test_approved_single_release_can_be_extended_after_switch_to_pool(native_semantic_revision, tmp_path):
    from graph.conversation_events import build_assistant_event
    from test_post_result_plan_revision import _record_event, _record_user
    ctx, registry, _, _, _, pooled, _ = native_semantic_revision
    study, source = "nhanes-2017-2018", "blackswan-2017-2018"
    registry.invoke("nhanes-codebooks", {"study_id":study, "tables":["DEMO_J"]}, context=ctx)
    single = dict(study_id=study, goal="Single release", required_fields=[
        dict(source=source, table="DEMO_J", column="SEQN")], concepts=[
        dict(concept_id="age", label="Age", fields=[dict(source=source, table="DEMO_J",column="AGE")])])
    _, approved = _approve_native(ctx, registry, single)
    ctx = _record_event(ctx, build_assistant_event(actor="epi_agent", user_turn_hash="cb37a201edf18053",
                                                   text="The single-release plan is approved.", status="done"))
    ctx = _record_user(ctx, "eb083fb790a883de", "Expand the 2017-2018 plan to both releases.")
    book, = registry.invoke("nhanes-codebooks", {"study_id":pooled["study_id"], "cycle":"2017-2018",
                                                "tables":["DEMO_J"]}, context=ctx).artifacts
    state = dict(_state(), artifacts=ctx.artifact_store.snapshot(), current_turn_artifact_refs=[asdict(book)])
    current = config_for(ctx.studies,tmp_path).for_state(state)
    cfg = {"configurable":{"thread_id":ctx.thread_id, "owner_user_id":ctx.thread_storage.owner_user_id}}
    scoped = current.context_factory(state, cfg, ctx.artifact_store)
    assert scoped.studies.ids == (pooled["study_id"],)
    _, expanded = _approve_native(scoped, current.registry, pooled, prior_id=approved.id, prior_version=approved.version)
    assert expanded.content["study_id"] == pooled["study_id"]


@pytest.mark.parametrize("damaged", [False, True])
def test_unavailable_sql_source_or_damaged_envelope_does_not_select_sql(context, tmp_path, damaged):
    _, ref = save(context)
    snapshot = context.artifact_store.snapshot()
    north = context.studies.require("north")
    if damaged:
        snapshot["files"][ref.id]["content"].pop("provenance")
    else:
        north = replace(north, data_sources={}, source_id="", catalog=None)
    studies = bind_studies(StudyRegistry([north, context.studies.require("south")]),
                           {"EPI_NHANES_MCP_CYCLES":"2017-2018"})
    state = dict(_state(), artifacts=snapshot, current_turn_artifact_refs=[asdict(ref)])
    view = config_for(studies, tmp_path).for_state(state)
    assert view.studies.ids == studies.ids
    assert "dbrag-validate_and_extract" not in {t.spec.name for t in view.registry.tools()}
