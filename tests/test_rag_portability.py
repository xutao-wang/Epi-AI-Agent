"""Cross-package isolation, including ordinary schemas with unrelated naming conventions."""
import json
from types import SimpleNamespace

import pytest

from db_rag.catalog import SchemaCatalog, SemanticSchemaCatalog
from db_rag.structural_fields import RetrievalDesign, CatalogSupport
from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.nhanes_mcp.provider import bind_studies
from epi_agent.studies import StudyBundle, StudyRegistry
from epi_agent.tool_packs.studies.context import render_installed_study_context
from study_package.installer import load_installed_manifest, validate_staged_package
from tests.study_package_fixtures import create_package_root, minimal_manifest


def schema():
    return dict(tables=[dict(table="Station")], columns=[
        dict(source_id="old", table="Station", column="old", text="reading"),
        dict(table="Station", column="offline", runtime_available=False),
        dict(table="Station", column="wind", text="reading"),
    ])


def test_foreign_fields_cannot_consume_quota_or_authorize_sql():
    catalog = SchemaCatalog(schema(), default_source_id="sensors")
    assert not catalog.field_exists("Station", "old")
    assert [r["column"] for r in catalog.field_references()] == ["wind"]
    assert catalog.search("reading", limit=1)[0].column == "wind"


@pytest.mark.parametrize("mode", ["disabled", "failed", "question"])
def test_stale_or_unavailable_vector_hits_never_reach_the_agent(monkeypatch, mode):
    vectors = [dict(table="Station", column=c, text="obsolete document")
               for c in ("offline", "unknown", "old", "wind")]
    monkeypatch.setattr("db_rag.catalog.retrieve_queries", lambda *a, **kw: [
        ([dict(table="absent", text="stale")], vectors)
    ])
    catalog = SemanticSchemaCatalog(
        schema(), default_source_id="sensors", embedding_provider="bedrock",
        table_collection=None, column_collection=None,
        embedding_function=SimpleNamespace(embed_query=lambda q: [[1]]),
        reranker=None if mode == "disabled" else SimpleNamespace(score=lambda *a, **kw: None),
    )
    hits = catalog.search_many_with_status(["unrelated"], question="conditions" if mode == "question" else "")
    assert [(h.table, h.column, h.text) for group in hits.value for h in group] == [
        ("Station", "wind", "reading")
    ]


def study(identity, *, owner=None, size=10):
    design = RetrievalDesign.model_validate(dict(
        version=1, study_id=owner or identity, source_id="sensors", candidate_depth=3,
        keep=1, max_additions=2, rules=[dict(role="point", description="x"*size, limit=1)],
        tables={"Station": {"fields": {"point": "wind"}}},
    ))
    catalog = SimpleNamespace(retrieval_design=design, search_many=lambda *a: [])
    return StudyBundle(identity, identity, None, catalog, {"sensors": SimpleNamespace(path="unused")},
                       source_id="sensors", study_overview=SimpleNamespace(render_context=lambda: identity))


def test_oversized_options_preserve_all_overviews_and_smaller_study():
    studies = StudyRegistry([study("large", size=5000), study("small")])
    entries = json.loads(render_installed_study_context(studies, max_chars=1100))["studies"]
    assert [entry["overview"] for entry in entries] == ["large", "small"]
    assert "catalog_support" not in entries[0]
    assert entries[1]["catalog_support"]["roles"] == ["point"]


def test_shared_source_id_does_not_share_study_options():
    studies = StudyRegistry([study("north", owner="south")])
    assert "catalog_support" not in render_installed_study_context(studies)
    from epi_agent.protocol import ToolContext, ToolExecutionError
    from epi_agent.artifacts import StateArtifactStore
    ctx = ToolContext(studies=studies, artifact_store=StateArtifactStore(), thread_id="t", policy=None)
    with pytest.raises(ToolExecutionError) as info:
        build_db_rag_tool_registry(studies=studies).invoke(
            "dbrag-search_catalog", dict(study_id="north", queries=["wind"], limit=5,
                                         support=CatalogSupport(roles=["point"]).model_dump()), context=ctx)
    assert info.value.code == "CATALOG_SUPPORT_INVALID"


@pytest.mark.parametrize("inline", [False, True])
def test_sql_schema_does_not_advertise_an_uninstalled_provider(inline):
    def tools(registry):
        return json.dumps([t.spec.model_schema(inline_local_references=inline)
                           for t in build_db_rag_tool_registry(studies=registry).tools()]).lower()

    studies = StudyRegistry([study("north")])
    sql = tools(studies)
    mixed = tools(bind_studies(studies, {"EPI_NHANES_MCP_CYCLES": "2017-2018"}))
    for term in ("nhanes", "seqn", "black swan", "column_map", "pool_derivations", "compatibility"):
        assert term not in sql
    for term in ("nhanes", "column_map", "pool_derivations", "compatibility"):
        assert term in mixed
    for schema in (sql, mixed):
        functions = [t["function"] for t in json.loads(schema)]
        planner, = [f for f in functions if f["name"].endswith("dataset_plan") and "save" in f["name"]]
        assert planner["name"] == "dbrag-save_dataset_plan"
        params = planner["parameters"]
        assert "prior_version" in params["properties"]
        for key in ("tables", "names", "columns", "join", "keys", "identifiers"):
            assert f'"{key}"' in json.dumps(params)
        for retired in ("concepts", "operations", "required_fields", "cycle_mappings", "source_codebooks"):
            assert f'"{retired}"' not in json.dumps(params)
        assert "key_pairs" in schema and "required_fields" in schema  # Separate relationship tools.


def test_non_join_fields_checked_against_physical_database(tmp_path):
    root = create_package_root(tmp_path, manifest=minimal_manifest(format_version=3))
    manifest = load_installed_manifest(root)
    path = root / manifest.database.catalog
    data = json.loads(path.read_text())
    data["columns"].append(dict(table="participants", column="retired", runtime_available=False))
    path.write_text(json.dumps(data))
    validate_staged_package(root, manifest)
    data["columns"][-1]["runtime_available"] = True
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="retired"):
        validate_staged_package(root, manifest)


def test_metadata_lookup_requires_an_exact_available_pair():
    from db_rag.service.schema import _lookup_schema_variable_metadata
    for name in ("Sta", "Station Annex", "", "unrelated"):
        assert _lookup_schema_variable_metadata(name, "wind", catalog=schema()) is None
    assert _lookup_schema_variable_metadata("Station", "offline", catalog=schema()) is None
    assert _lookup_schema_variable_metadata("Station", "wind", catalog=schema())["table"] == "Station"


def test_identical_schema_and_source_use_only_the_selected_studys_mapping(monkeypatch):
    from epi_agent.artifacts import StateArtifactStore
    from epi_agent.protocol import ToolContext

    data = dict(tables=[dict(table="Station")], columns=[
        dict(table="Station", column=c, description=c, text=c) for c in ("wind", "stamp", "batch")
    ])
    monkeypatch.setattr("db_rag.catalog.retrieve_queries",
                        lambda *a, **kw: [([], data["columns"][:1])])
    def bundle(name, key):
        design = RetrievalDesign.model_validate(dict(
            version=1, study_id=name, source_id="sensors", candidate_depth=1,
            keep=1, max_additions=1, rules=[dict(role="point", limit=1)],
            tables={"Station": {"fields": {"point": key}}},
        ))
        catalog = SemanticSchemaCatalog(
            data, default_source_id="sensors", embedding_provider="bedrock",
            table_collection=None, column_collection=None, retrieval_design=design,
            embedding_function=SimpleNamespace(embed_query=lambda queries: [[1]]),
            reranker=SimpleNamespace(score=lambda *a, **kw: None),
        )
        return StudyBundle(name, name, None, catalog, {"sensors": object()}, source_id="sensors")

    studies = StudyRegistry([bundle("north", "stamp"), bundle("south", "batch")])
    ctx = ToolContext(studies=studies, artifact_store=StateArtifactStore(), thread_id="switch",
                      policy=None, catalog_question="Which readings were taken together?")
    tools = build_db_rag_tool_registry(studies=studies)
    for name, key in [("north", "stamp"), ("south", "batch"), ("north", "stamp")]:
        result = tools.invoke("dbrag-search_catalog", dict(
            study_id=name, queries=["speed"], limit=5, support={"roles": ["point"]},
        ), context=ctx)
        hits = ctx.artifact_store.require(result.artifacts[0]).content["probes"][0]["hits"]
        assert [h["field_ref"] for h in hits] == [
            dict(study_id=name, source_id="sensors", table="Station", column=column)
            for column in ("wind", key)
        ]


def test_sql_catalog_support_is_not_offered_or_silently_ignored_by_mcp():
    from epi_agent.artifacts import StateArtifactStore
    from epi_agent.protocol import ToolContext, ToolExecutionError

    studies = bind_studies(StudyRegistry([study("north")]), {"EPI_NHANES_MCP_CYCLES": "2017-2018"})
    registry = build_db_rag_tool_registry(studies=studies)
    assert "support" in registry.spec("dbrag-search_catalog").args_model.model_fields
    assert "support" not in registry.spec("nhanes-search").args_model.model_fields
    ctx = ToolContext(studies=studies, artifact_store=StateArtifactStore(), thread_id="t", policy=None)
    with pytest.raises(ToolExecutionError) as info:
        registry.invoke("dbrag-search_catalog", dict(
            study_id="nhanes-2017-2018", queries=["age"], support={"roles": ["point"]},
        ), context=ctx)
    assert info.value.code == "CATALOG_SUPPORT_INVALID"
    assert info.value.recoverable
