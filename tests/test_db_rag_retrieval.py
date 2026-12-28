from __future__ import annotations

from db_rag import retrieval


class _EmbeddingRecordingCollection:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def query(
        self,
        *,
        n_results: int,
        include: list[str],
        query_embeddings=None,
        query_texts=None,
    ) -> dict[str, list[list[object]]]:
        self.calls.append(
            {
                "n_results": n_results,
                "include": include,
                "query_embeddings": query_embeddings,
                "query_texts": query_texts,
            }
        )
        count = len(query_embeddings or query_texts or [])
        return {
            "documents": [[] for _ in range(count)],
            "metadatas": [[] for _ in range(count)],
        }


def test_retrieve_queries_reuses_one_explicit_embedding_batch() -> None:
    tables = _EmbeddingRecordingCollection()
    columns = _EmbeddingRecordingCollection()
    embeddings = [[0.1, 0.2], [0.3, 0.4]]

    retrieval.retrieve_queries(
        tables,
        columns,
        ["diabetes diagnosis", "glycohemoglobin"],
        query_embeddings=embeddings,
    )

    assert tables.calls[0]["query_embeddings"] is embeddings
    assert columns.calls[0]["query_embeddings"] is embeddings
    assert tables.calls[0]["query_texts"] is None
    assert columns.calls[0]["query_texts"] is None


def test_catalog_search_uses_only_explicit_probes() -> None:
    for probes in (["accounts"], ["accounts", "posting period"]):
        tables = _EmbeddingRecordingCollection()
        columns = _EmbeddingRecordingCollection()
        results = retrieval.retrieve_queries(tables, columns, list(probes))
        assert len(results) == len(probes)
        for collection in (tables, columns):
            assert [call["query_texts"] for call in collection.calls] == [probes]


def test_retired_catalog_entry_points_are_absent() -> None:
    from db_rag import catalog, vectorstore

    assert not hasattr(vectorstore, "OpenAIReranker")
    assert not hasattr(vectorstore, "RerankerUnavailable")
    assert not hasattr(catalog, "write_full_schema_catalog")
    for name in ("retrieve_single_query", "retrieve_context_records_for_probes", "rerank_columns",
                 "RerankedColumns", "RetrievedColumns"):
        assert not hasattr(retrieval, name), name


def test_vector_source_aliases_must_agree_before_ranking():
    class Results:
        def query(self, **kwargs):
            sources = [
                {"source": "local", "source_id": "foreign"},
                {"source": "foreign", "source_id": "local"},
                {"source": "local"},
                {"source_id": "local"},
                {"source": "local", "source_id": "local"},
                {},
            ]
            return {
                "documents": [[str(i) for i in range(len(sources))]],
                "metadatas": [[dict(table="station", column="speed", **row) for row in sources]],
            }

    tables, columns = retrieval.retrieve_queries(
        Results(), Results(), ["conditions"], query_embeddings=[[1.0]]
    )[0]
    for rows in (tables, columns):
        assert [(r["text"], r.get("source")) for r in rows] == [
            ("2", "local"), ("3", "local"), ("4", "local"), ("5", None),
        ]
