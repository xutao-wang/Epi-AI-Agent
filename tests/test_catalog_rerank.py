from types import SimpleNamespace

import pytest

from db_rag.catalog import SemanticSchemaCatalog


class Scorer:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def score(self, query, documents, *, deadline):
        self.calls.append((query, documents, deadline))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def setup_catalog(monkeypatch, scorer=None, provider="bedrock", extra=()):
    rows = [
        dict(table="VISIT", column=name, description=description, text="PRIVATE")
        for name, description in [("SITE", "Site"), ("AGE", "Years" + "é" * 200)]
    ]
    rows.insert(1, dict(table="other", column="ID", source="other", description="PRIVATE"))
    rows.extend(extra)
    cuts = []

    def retrieve(*args, table_k, column_k, query_embeddings):
        cuts.append((table_k, column_k))
        return [([], rows[:column_k]) for _ in query_embeddings]

    monkeypatch.setattr("db_rag.catalog.retrieve_queries", retrieve)
    return SemanticSchemaCatalog(
        {"columns": rows}, default_source_id="study", embedding_provider=provider,
        table_collection=None, column_collection=None,
        embedding_function=SimpleNamespace(embed_query=lambda queries: [[1]] * len(queries)),
        reranker=scorer,
    ), cuts


def test_widened_and_scoped(monkeypatch):
    scorer = Scorer([0, 1])
    catalog, cuts = setup_catalog(monkeypatch, scorer)
    assert catalog.search_many(["age"], limit=1)[0][0].column == "AGE"
    query = "old " * 400
    assert catalog.search_many([query] * 5, limit=1)[0][0].column == "AGE"
    assert cuts[-1] == (20, 30)
    assert len(scorer.calls) == 5
    assert len({call[2] for call in scorer.calls}) == 1
    original_query, documents, _ = scorer.calls[0]
    assert original_query == query
    assert len(documents) == 2
    assert "Years" in documents[1]
    assert all("PRIVATE" not in doc and len(doc.encode()) <= 256 for doc in documents)


@pytest.mark.parametrize("result", [None, [1], [1, float("nan")], RuntimeError()])
def test_original_cutoff_on_failure(monkeypatch, result):
    baseline, cuts = setup_catalog(monkeypatch)
    expected = baseline.search_many(["old"], limit=1)
    assert cuts == [(1, 1)]
    catalog, _ = setup_catalog(monkeypatch, Scorer(result))
    assert catalog.search_many(["old"], limit=1) == expected


def test_provider_isolation(monkeypatch):
    scorer = Scorer([0, 1])
    catalog, cuts = setup_catalog(monkeypatch, scorer, "openai")
    assert catalog.search_many(["old"], limit=1)[0][0].column == "SITE"
    assert cuts == [(1, 1)]
    assert not scorer.calls


def test_private_nested_metadata(monkeypatch):
    scorer = Scorer([1, 1])
    rows = [
        dict(table="V", column="A", description={"profile": ["SECRET"]}),
        dict(table="V", column="B", description=["SECRET"]),
    ]
    tables = [dict(table="V", text={"summary": "SECRET"})]
    catalog = SemanticSchemaCatalog(
        {"tables": tables, "columns": rows}, default_source_id="study",
        embedding_provider="bedrock", table_collection=None, column_collection=None,
        embedding_function=SimpleNamespace(embed_query=lambda q: [[1]]), reranker=scorer,
    )
    monkeypatch.setattr("db_rag.catalog.retrieve_queries", lambda *a, **kw: [(tables, rows)])
    catalog.search_many(["old"])
    assert scorer.calls[0][1] == ["Schema table", "Schema column", "Schema column"]


def test_shared_deadline_preserves_completed_probe(monkeypatch):
    events = []
    monkeypatch.setattr("db_rag.catalog.log_rerank_event", lambda *args: events.append(args))
    now = [100.0]
    monkeypatch.setattr("db_rag.catalog.monotonic", lambda: now[0])
    scorer = Scorer([0, 1])
    record = scorer.score

    def delayed(query, documents, *, deadline):
        result = record(query, documents, deadline=deadline)
        if len(scorer.calls) == 2:
            now[0] = deadline
        return result

    scorer.score = delayed
    catalog, _ = setup_catalog(monkeypatch, scorer)
    hits = catalog.search_many(["old"] * 3, limit=1)
    assert [batch[0].column for batch in hits] == ["AGE", "SITE", "SITE"]
    assert [call[2] for call in scorer.calls] == [108.0, 108.0]
    assert events == [(0, 8000, "deadline")]


def test_stable_score_ties(monkeypatch):
    catalog, _ = setup_catalog(monkeypatch, Scorer([1, 1]))
    assert [hit.column for hit in catalog.search_many(["old"])[0]] == ["SITE", "AGE"]


def test_disabled_preserves_overreturned_vectors(monkeypatch):
    catalog, _ = setup_catalog(monkeypatch)
    rows = catalog._catalog["columns"]
    rows[-1]["text"] = "years"
    monkeypatch.setattr("db_rag.catalog.retrieve_queries", lambda *a, **kw: [([], rows)])
    assert catalog.search_many(["years"], limit=1)[0][0].matched_by == ("vector", "lexical")


def test_qualified_field_is_pinned_even_outside_vector_and_lexical_cutoffs(monkeypatch):
    scorer = Scorer([1, 0])
    target = dict(table="TB Treatment", column="TRTSTDAT", description="Start date", text="")
    distractors = [dict(table="VISIT", column=str(i), text="TB Treatment TRTSTDAT")
                   for i in range(31)]
    catalog, _ = setup_catalog(monkeypatch, scorer, extra=[*distractors, target])
    hit = catalog.search_many(["  tb treatment.TRTSTDAT  "], limit=1)[0][0]
    assert (hit.table, hit.column) == ("TB Treatment", "TRTSTDAT")
    assert not scorer.calls


def test_qualified_field_pinning_keeps_existing_failure_order(monkeypatch):
    baseline, _ = setup_catalog(monkeypatch)
    expected = baseline.search_many(["VISIT.AGE"], limit=2)
    scorer = Scorer(None)
    extra = [dict(table="VISIT", column="CODE", description="Visit code", text="")]
    enabled, _ = setup_catalog(monkeypatch, scorer, extra=extra)
    assert enabled.search_many(["VISIT.AGE"], limit=2) == expected
    assert scorer.calls[0][1] == ["Site", "Visit code"]
