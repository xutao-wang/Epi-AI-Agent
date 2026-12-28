from __future__ import annotations

from typing import Any

from utils.performance import timing_stage


def _vector_source(metadata: dict[str, Any]) -> str | None:
    """Unlabelled vectors inherit the package source. Reject conflicting labels."""
    source = str(metadata.get("source") or "").strip()
    source_id = str(metadata.get("source_id") or "").strip()
    if source and source_id and source != source_id:
        return None
    return source or source_id


def retrieve_queries(
    table_collection: Any,
    column_collection: Any,
    queries: list[str],
    *,
    table_k: int = 4,
    column_k: int = 12,
    debug: bool = False,
    query_embeddings: list[list[float]] | None = None,
) -> list[tuple[list[dict[str, str]], list[dict[str, str]]]]:
    if not queries:
        return []
    if query_embeddings is not None and len(query_embeddings) != len(queries):
        raise ValueError("Query embedding count does not match query count.")
    query_arguments = (
        {"query_embeddings": query_embeddings}
        if query_embeddings is not None
        else {"query_texts": queries}
    )
    with timing_stage(
        "db_rag.retrieval.table_query",
        query_count=len(queries),
        n_results=table_k,
    ):
        table_result = table_collection.query(
            **query_arguments,
            n_results=table_k,
            include=["documents", "metadatas"],
        )
    with timing_stage(
        "db_rag.retrieval.column_query",
        query_count=len(queries),
        n_results=column_k,
    ):
        column_result = column_collection.query(
            **query_arguments,
            n_results=column_k,
            include=["documents", "metadatas"],
        )

    batches: list[tuple[list[dict[str, str]], list[dict[str, str]]]] = []
    for index, query in enumerate(queries):
        table_documents = list(table_result["documents"][index])
        table_metadatas = list(table_result["metadatas"][index])
        tables: list[dict[str, str]] = []
        for document, metadata in zip(table_documents, table_metadatas):
            source = _vector_source(metadata)
            if source is None:
                continue
            tables.append(
                {
                    **({"source": source} if source else {}),
                    "table": metadata["table"],
                    "text": document,
                }
            )
        column_documents = list(column_result["documents"][index])
        column_metadatas = list(column_result["metadatas"][index])
        columns: list[dict[str, str]] = []
        for document, metadata in zip(column_documents, column_metadatas):
            source = _vector_source(metadata)
            if source is None:
                continue
            columns.append(
                {
                    **({"source": source} if source else {}),
                    "table": metadata["table"],
                    "column": metadata["column"],
                    "text": document,
                }
            )
        if debug:
            print(f"\nRetrieval for: {query}")
            for entry in tables:
                print(f"  table: {entry['table']}")
            for entry in columns:
                print(f"  column: {entry['table']}.{entry['column']}")
        batches.append((tables, columns))
    return batches
