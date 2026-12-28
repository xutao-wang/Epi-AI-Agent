import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from db_rag.catalog import SemanticSchemaCatalog
from epi_agent.artifacts import StateArtifactStore
from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.protocol import ToolContext
from epi_agent.studies import StudyBundle, StudyRegistry


QUESTION = "How many distinct patients had measurements at each visit?"


def design():
    from db_rag.structural_fields import RetrievalDesign
    return RetrievalDesign.model_validate({
        "version": 1, "study_id": "health", "source_id": "hospital",
        "candidate_depth": 6, "keep": 4, "max_additions": 4,
        "rules": [
            {"role": "who", "terms": ["distinct"], "limit": 2},
            {"role": "when", "terms": ["visit"], "limit": 2, "varying": True},
        ],
        "link_terms": ["linked"],
        "dimensions": {"when": {"A": ["first"], "B": ["second"]}},
        "tables": {
            "Ward0": {"fields": {"who": "pat_key", "when": "phase"},
                      "tags": {"when": ["A", "B"]}},
            "Ward1": {"fields": {"who": "pat_key"}},
        },
    })


def setup(monkeypatch, *, question=QUESTION, metadata=True, fail=False, configured=True, support=None):
    tables = [dict(table=f"Ward{i}", text="Ward") for i in range(6)]
    cols = [
        dict(table="Ward0", column=f"X{i}", description=f"Result {i}", text="Value")
        for i in range(20)
    ]
    schema = dict(tables=tables, columns=cols.copy())
    if metadata:
        schema.update(catalog_version=2, join_keys={"person": "pat_key", "link": "family"},
                      relationships=[dict(id="family", note="Family link",
                                          expected_cardinality="many_to_one",
                                          **{"from": dict(table="Ward0", join_key="link"),
                                             "to": dict(table="Ward1", join_key="person")})])
        for t in tables:
            t.update(has_person_join=t["table"] in ("Ward0", "Ward1"),
                     has_link_join=t["table"] == "Ward0")
        schema["columns"] += [
            dict(table="Ward0", column="foreign", source="other", description="Visit type"),
            dict(table="Ward0", column="hidden", runtime_available=False, description="Visit type"),
            dict(table="Ward0", column="pat_key", description="Patient identifier"),
            dict(table="Ward0", column="phase", description="Assessment timepoint"),
            dict(table="Ward0", column="family", description="Family reference"),
            dict(table="Ward1", column="pat_key", description="Patient identifier"),
        ]
    calls = []

    def score(q, docs, *, deadline):
        calls.append((q, docs, deadline))
        if fail and q == question:
            return None
        return [float(d == "Result 9") if q == question else 0.0 for d in docs]

    monkeypatch.setattr("db_rag.catalog.retrieve_queries", lambda *a, **kw:
                        [(tables, cols), (tables, cols[10:] + cols[:10])])
    catalog = SemanticSchemaCatalog(
        schema, default_source_id="hospital", embedding_provider="bedrock",
        retrieval_design=design() if configured and metadata else None,
        table_collection=None, column_collection=None,
        embedding_function=SimpleNamespace(embed_query=lambda queries: [[1]] * len(queries)),
        reranker=SimpleNamespace(score=score),
    )
    studies = StudyRegistry([StudyBundle(
        study_id="health", label="Health", knowledge=None, catalog=catalog,
        data_sources={"hospital": object()}, source_id="hospital",
    )])
    ctx = ToolContext(studies=studies, artifact_store=StateArtifactStore(),
                      thread_id="t", policy=None, catalog_question=question)
    args = dict(study_id="health", queries=["laboratory", "measurements"], limit=10)
    if support is not None:
        args["support"] = support
    result = build_db_rag_tool_registry().invoke("dbrag-search_catalog", args, context=ctx)
    saved = ctx.artifact_store.require(result.artifacts[0]).content
    return saved, json.loads(result.message), calls


def test_question_ranking_is_scoped_and_visible(monkeypatch):
    saved, page, calls = setup(monkeypatch, support={"roles": ["who", "when"]})
    assert [c[0] for c in calls] == [*saved["queries"], QUESTION]
    assert len(set(c[2] for c in calls)) == 1
    assert all(len(c[1]) == 20 and all(d.startswith("Result") for d in c[1]) for c in calls)
    assert QUESTION not in json.dumps(saved)
    assert [len(p["hits"]) for p in page["probes"]] == [12, 4]
    columns, tables = saved["probes"]
    assert all("table_ref" in h for h in tables["hits"])
    refs = [h["field_ref"] for h in columns["hits"]]
    assert all(r["source_id"] == "hospital" for r in refs)
    assert [r["column"] for r in refs[:6]] == ["X9", "X0", "X10", "X1", "pat_key", "phase"]
    assert len({(r["table"], r["column"]) for r in refs}) == 12


def test_declared_endpoint_pair(monkeypatch):
    saved, _, _ = setup(monkeypatch, question="Show measurements from both sides", support={"linkage": True})
    hits = saved["probes"][0]["hits"]
    assert [(h["table"], h["column"]) for h in hits[4:6]] == [
        ("Ward0", "family"), ("Ward1", "pat_key")]


@pytest.mark.parametrize("long", [True, False])
def test_no_metadata_no_invention_and_global_fallback(monkeypatch, long):
    saved, _, calls = setup(monkeypatch, metadata=False, fail=True,
                            question="é" * 113 if long else QUESTION)
    assert len(calls) == (2 if long else 3)
    assert [h["column"] for h in saved["probes"][0]["hits"]] == [
        f"X{i}" for pair in zip(range(6), range(10, 16)) for i in pair]


def test_no_human_question_keeps_per_probe_contract(monkeypatch):
    saved, _, calls = setup(monkeypatch, question="")
    assert [p["query"] for p in saved["probes"]] == saved["queries"]
    assert len(calls) == 2


def test_only_latest_human_text():
    from epi_agent.agent import _catalog_question
    state = {"messages": [HumanMessage(content="unrelated"), HumanMessage(content=QUESTION),
                          AIMessage(content="searching")]}
    assert _catalog_question(state) == QUESTION
    state["messages"].append(HumanMessage(content=[{"type": "image_url", "image_url": "private"}]))
    assert _catalog_question(state) == ""


def test_no_design_means_no_assumptions_even_with_familiar_labels(monkeypatch):
    saved, _, calls = setup(monkeypatch, configured=False)
    assert len(calls) == 3
    assert all(h["column"].startswith("X") for h in saved["probes"][0]["hits"])


def test_design_prioritizes_observed_values_and_uses_only_available_fields():
    data = design().model_dump()
    data["rules"][1]["best_match_only"] = True
    data["tables"]["Ward1"] = {"fields": {"when": "session"},
                               "tags": {"when": ["A", "C"]}}
    data["dimensions"]["when"]["C"] = ["third"]
    config = type(design()).model_validate(data)
    keys = {("Ward0", "phase"), ("Ward1", "session")}
    order = ["Ward0", "Ward1"]
    from db_rag.structural_fields import CatalogSupport, DimensionValue
    intent = CatalogSupport(roles=["when"], tags=[DimensionValue(dimension="when", value="C")])
    assert config.select(intent, order, {}, keys) == [("Ward1", "session")]
    assert config.select(intent, order, {}, keys - {("Ward1", "session")}) == [
        ("Ward0", "phase")]
    assert config.select(intent, order, {}, set()) == []
    assert config.select(CatalogSupport(linkage=True), order, {}, keys) == []


def test_raw_text_cannot_trigger_expansion(monkeypatch):
    for q in [QUESTION, "linked distinct visit first", "list all linked family records"]:
        saved, _, _ = setup(monkeypatch, question=q)
        assert all(h["column"].startswith("X") for h in saved["probes"][0]["hits"])


def test_expansion_uses_only_declared_ids_even_with_unrelated_text(monkeypatch):
    saved, _, _ = setup(monkeypatch, question="Show me the trajectory",
                        support={"roles": ["when"]})
    assert saved["probes"][0]["hits"][4]["column"] == "phase"
    assert saved["support"]["roles"] == ["when"]
    from epi_agent.protocol import ToolExecutionError
    for invalid in [{"roles": ["pat_key"]},
                    {"tags": [{"dimension": "when", "value": "first"}]}]:
        with pytest.raises(ToolExecutionError) as info:
            setup(monkeypatch, support=invalid)
        assert info.value.code == "CATALOG_SUPPORT_INVALID"


def test_design_options_hide_physical_columns(monkeypatch):
    options = design().options()
    assert options["roles"] == ["who", "when"]
    assert options["dimensions"]["when"]["B"] == ["second"]
    assert "pat_key" not in json.dumps(options)


def test_question_never_enables_disabled_reranker(monkeypatch):
    rows = [dict(table="ward", column="age", text="Age")]
    monkeypatch.setattr("db_rag.catalog.retrieve_queries", lambda *a, **kw: [([], rows)])
    catalog = SemanticSchemaCatalog(
        {"columns": rows}, default_source_id="hospital", embedding_provider="bedrock",
        table_collection=None, column_collection=None,
        embedding_function=SimpleNamespace(embed_query=lambda queries: [[1]]),
    )
    expected = catalog.search_many_with_status(["age"])
    assert catalog.search_many_with_status(["age"], question=QUESTION) == expected


def test_embedding_failure_stays_lexical():
    def unavailable(queries):
        raise ConnectionError

    catalog = SemanticSchemaCatalog(
        {"columns": [dict(table="ward", column="age", text="Age")]},
        default_source_id="hospital", embedding_provider="bedrock",
        table_collection=None, column_collection=None,
        embedding_function=SimpleNamespace(embed_query=unavailable),
        reranker=SimpleNamespace(score=lambda *a, **kw: pytest.fail("Unexpected call")),
    )
    result = catalog.search_many_with_status(["age"], question=QUESTION)
    assert result.status.mode == "lexical_fallback"
    assert len(result.value) == 1 and result.value[0][0].column == "age"


@pytest.mark.parametrize("mode", ["failed", "long", "expired"])
def test_later_qualified_probe_stays_ahead_of_support_when_scoring_skips(monkeypatch, mode):
    from db_rag.structural_fields import CatalogSupport

    columns = [dict(table="Ward0", column=f"X{i}", description=f"Result {i}") for i in range(12)]
    columns.append(dict(table="Ward0", column="phase", description="Assessment timepoint"))
    rules = design().model_copy(update={"keep": 1})
    monkeypatch.setattr("db_rag.catalog.retrieve_queries", lambda *a, **kw: [
        ([], columns[:10]), ([], columns[:10]),
    ])
    catalog = SemanticSchemaCatalog(
        {"columns": columns}, default_source_id="hospital", embedding_provider="bedrock",
        table_collection=None, column_collection=None, retrieval_design=rules,
        embedding_function=SimpleNamespace(embed_query=lambda q: [[1]] * len(q)),
        reranker=SimpleNamespace(score=lambda *a, **kw: None),
    )
    if mode == "expired":
        times = iter([0.0])
        monkeypatch.setattr("db_rag.catalog.monotonic", lambda: next(times, 10.0))
    question = "q" * 225 if mode == "long" else QUESTION
    result = catalog.search_many_with_status(["clinical measure", "Ward0.X11"], question=question,
                                             limit=10, support=CatalogSupport(roles=["when"]))
    fields, _ = result.value
    assert [hit.column for hit in fields[:2]] == ["X11", "phase"]
    assert len({hit.column for hit in fields}) == len(fields) <= 12
