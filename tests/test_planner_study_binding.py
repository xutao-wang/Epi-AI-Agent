"""Planner evidence must follow the selected installation, even for identical schemas."""
from dataclasses import dataclass, replace
import json

import duckdb
import pytest

from db_rag.catalog import SchemaCatalog
from db_rag.catalog_relationships import parse_catalog_relationships
from db_rag.study import DuckDbStudyDataSource
from epi_agent.artifacts import DatasetPlan, StateArtifactStore, dataset_plan_from_artifact
from epi_agent.db_rag.reviews import _plan_review_view
from epi_agent.db_rag.tools import _approved_plan, _plan_relationship_metrics, build_db_rag_tool_registry
from epi_agent.protocol import ToolContext, ToolExecutionError
from epi_agent.studies import StudyBundle, StudyRegistry
from epi_agent.tool_packs.studies import render_installed_study_context
from epi_agent.tool_packs.study_design import build_study_design_tool_registry
from test_nhanes_mcp_workflow import review


@dataclass(frozen=True)
class Design:
    study_id: str
    package_version: str

    def render_context(self):
        return f"{self.study_id} sampling stations, revision {self.package_version}"

    def search(self, query, limit=5):
        return ({"text": self.render_context(), "source_path": "reference/sampling.md"},)


@pytest.fixture
def context(tmp_path):
    def install(name, count):
        path = tmp_path / f"{name}.duckdb"
        with duckdb.connect(str(path)) as conn:
            conn.execute("CREATE TABLE sites AS SELECT 1 AS station_no, 'forest' AS zone")
            conn.execute("CREATE TABLE readings AS SELECT 1 AS station_no, range AS wind FROM range(?)", [count])
        schema = {
            "catalog_version": 2, "join_keys": {"station": "station_no"}, "relationships": [],
            "tables": [{"table": t, "has_station_join": True} for t in ("sites", "readings")],
            "columns": [{"table": table, "column": col, "description": f"{name} {col}"}
                        for table, col in (("sites", "zone"), ("sites", "station_no"),
                                           ("readings", "wind"), ("readings", "station_no"))],
        }
        source = DuckDbStudyDataSource(path, parse_catalog_relationships(schema))
        design = Design(name, "1")
        return StudyBundle(name, name, None, SchemaCatalog(schema, default_source_id="sensors"),
                           {"sensors": source}, source_id="sensors", package_version="1",
                           study_design=design, study_overview=design)

    return ToolContext(studies=StudyRegistry([install("north", 1), install("south", 2)]),
                       artifact_store=StateArtifactStore(), thread_id="station", policy=None)


def upgrade(context):
    study = context.studies.require("north")
    design = Design("north", "2")
    return replace(context, studies=StudyRegistry([replace(
        study, package_version="2", study_design=design, study_overview=design,
    )]))


def save(context):
    tools = build_db_rag_tool_registry(studies=context.studies)
    draft, = tools.invoke("dbrag-save_dataset_plan", {"plan": {
        "study_id": "north", "goal": "Wind by station", "row_definition": "One row per station",
        "tables": [{"names": ["sites"], "columns": ["zone"], "join": "anchor"},
                   {"names": ["readings"], "columns": ["wind"], "join": "left"}],
    }}, context=context, from_model=True).artifacts
    return tools, draft


def test_routing_design_and_draft_share_the_installed_version(context):
    entries = json.loads(render_installed_study_context(context.studies))["studies"]
    assert [(x["study_id"], x["package_version"]) for x in entries] == [("north", "1"), ("south", "1")]
    result = build_study_design_tool_registry().invoke(
        "study-design-search", {"study_id": "north", "query": "stations"}, context=context,
    )
    assert json.loads(result.message)["package_version"] == "1"
    assert context.artifact_store.require(result.artifacts[0]).provenance["package_version"] == "1"
    tools, ref = save(context)
    stored = context.artifact_store.require(ref)
    assert stored.provenance["package_version"] == "1"
    join, = stored.content["operations"]
    assert join["key_pairs"] == [{"left_column": "station_no", "right_column": "station_no"}]
    view = _plan_review_view(dataset_plan_from_artifact(stored), context=context, plan_id=ref.id, version=1)
    assert "north wind" in json.dumps(view) and "south wind" not in json.dumps(view)


@pytest.mark.parametrize("bad", [Design("south", "1"), Design("north", "0")])
def test_misbound_design_cannot_be_attributed_to_selected_package(context, bad):
    north = context.studies.require("north")
    context = replace(context, studies=StudyRegistry([replace(north, study_design=bad, study_overview=bad)]))
    entry, = json.loads(render_installed_study_context(context.studies))["studies"]
    assert not entry["overview_available"] and "overview" not in entry
    with pytest.raises(ToolExecutionError) as exc:
        build_study_design_tool_registry().invoke(
            "study-design-search", {"study_id": "north", "query": "stations"}, context=context,
        )
    assert exc.value.code == "STUDY_DESIGN_EVIDENCE_INVALID"


def test_draft_cannot_validate_against_another_release_with_identical_columns(context):
    tools, ref = save(context)
    args = {"plan_id": ref.id, "plan_version": ref.version}
    tools.invoke("dbrag-validate_dataset_plan", args, context=context)
    with pytest.raises(ToolExecutionError) as exc:
        tools.invoke("dbrag-validate_dataset_plan", args, context=upgrade(context))
    assert exc.value.code == "PLAN_PACKAGE_CHANGED" and exc.value.recoverable


@pytest.mark.parametrize("action", ["approve", "revise"])
def test_review_preserves_binding_and_cannot_authorize_another_release(context, action):
    tools, draft = save(context)
    _, result = review(context, tools, "dbrag-request_dataset_plan_review",
                       {"plan_id": draft.id, "version": draft.version},
                       {"action": action, "feedback": "Retain the station number"})
    stored = context.artifact_store.require(result["refs"][0])
    assert stored.provenance.get("package_version") == "1"
    if action == "approve":
        args = dict(plan_id=stored.id, plan_version=stored.version)
        _approved_plan(context, **args)
        with pytest.raises(ToolExecutionError) as exc:
            _approved_plan(upgrade(context), **args)
        assert exc.value.code == "PLAN_PACKAGE_CHANGED"


@pytest.mark.parametrize("origin", ["north", "south", "previous", "other_source"])
def test_review_and_quality_do_not_borrow_another_studys_relationship(context, origin):
    tools, ref = save(context)
    owner = "south" if origin == "south" else "north"
    def table(name):
        return dict(study_id=owner, source_id="sensors", table=name)
    profile, = tools.invoke("dbrag-profile_relationship", dict(
        left_table_ref=table("sites"), right_table_ref=table("readings"),
        key_pairs=[dict(left_column="station_no", right_column="station_no")],
    ), context=context).artifacts
    plan = dataset_plan_from_artifact(context.artifact_store.require(ref))
    join, = plan.operations
    join.relationship_artifact_id, join.relationship_artifact_version = profile.id, profile.version
    if origin == "previous":
        context = upgrade(context)
    if origin == "other_source":
        join.source = "another"
    metrics, warnings = _plan_relationship_metrics(context, plan)
    view = _plan_review_view(plan, context=context, plan_id=ref.id, version=ref.version)
    shown = view["joins"][0]
    if origin == "north":
        assert metrics and not warnings and shown["right_cardinality"] == "one"
    else:
        assert not metrics and warnings
        assert "right_cardinality" not in shown


def test_shared_plan_contract_does_not_embed_dataset_names_or_keys():
    schema = json.dumps(DatasetPlan.model_json_schema()).casefold()
    for text in ("seqn", "black swan", "nhanes", "report-india", "subjid"):
        assert text not in schema


@pytest.mark.parametrize("source", ["blackswan-lab", "sensors"])
def test_source_names_never_select_a_join_policy(source):
    with pytest.raises(ToolExecutionError) as exc:
        DatasetPlan.model_validate(dict(
            study_id="weather", goal="Wind", concepts=[],
            operations=[dict(name="join", source=source, key_pairs=[
                dict(left_column="station_no", right_column="station_no", predicate="wind > 3"),
            ])],
        ))
    assert exc.value.code == "PLAN_JOIN_UNSUPPORTED"
    assert "SEQN" not in str(exc.value)


def test_cannot_reopen_relationship_after_package_change(context):
    tools, _ = save(context)
    source = {"study_id": "north", "source_id": "sensors"}
    ref, = tools.invoke("dbrag-profile_relationship", {
        "left_table_ref": {**source, "table": "sites"},
        "right_table_ref": {**source, "table": "readings"},
        "key_pairs": [dict(left_column="station_no", right_column="station_no")],
    }, context=context).artifacts
    args = dict(artifact_id=ref.id, version=ref.version)
    tools.invoke("dbrag-open_artifact", args, context=context)
    with pytest.raises(ToolExecutionError) as exc:
        tools.invoke("dbrag-open_artifact", args, context=upgrade(context))
    assert exc.value.code == "METADATA_STALE"


def test_legacy_approval_without_package_is_readable_but_needs_fresh_approval(context):
    _, ref = save(context)
    store = context.artifact_store
    plan = dataset_plan_from_artifact(store.require(ref))
    legacy = store.save_dataset_plan(plan, status="approved")
    assert dataset_plan_from_artifact(store.require(legacy)).study_id == "north"
    with pytest.raises(ToolExecutionError) as exc:
        _approved_plan(context, plan_id=legacy.id, plan_version=legacy.version)
    assert exc.value.code == "PLAN_PACKAGE_CHANGED"


def test_new_plan_cannot_reuse_codebook_pins_on_sql_source(context):
    tools, ref = save(context)
    legacy = dict(context.artifact_store.require(ref).content, source_codebooks={"sites": "stale"})
    before = context.artifact_store.snapshot()
    with pytest.raises(ToolExecutionError) as exc:
        tools.invoke("dbrag-save_dataset_plan", {"plan": legacy}, context=context)
    assert exc.value.code == "PLAN_PROVIDER_UNAVAILABLE"
    assert context.artifact_store.snapshot() == before
