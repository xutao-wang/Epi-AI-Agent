#!/usr/bin/env python3.12
"""Verify single and batched catalog searches against an installed RePORT index."""
import argparse
from pathlib import Path
import shutil
import signal
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import chromadb

from db_rag.retrieval import retrieve_queries
from epi_agent.artifacts import StateArtifactStore
from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.protocol import ToolContext
from study_package.registry import discover_studies


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--studies", type=Path, required=True)
    studies = discover_studies(parser.parse_args().studies.resolve())
    study = studies.require("report-india-synthetic")
    registry = build_db_rag_tool_registry(studies=studies)
    ctx = ToolContext(studies=studies, artifact_store=StateArtifactStore(), thread_id="catalog", policy=None)
    queries = ["BINCL04", "SUBJID"]
    result = registry.invoke("dbrag-search_catalog", dict(study_id=study.study_id, queries=queries),
                             context=ctx, from_model=True)
    probes = ctx.artifact_store.require(result.artifacts[0]).content["probes"]
    for query, probe in zip(queries, probes, strict=True):
        assert probe["query"] == query
        assert any(hit.get("column") == query and hit["source"] == study.source_id for hit in probe["hits"])

    with TemporaryDirectory() as directory:
        index = shutil.copytree(study.db_rag_paths.chroma_path, Path(directory) / "index")
        client = chromadb.PersistentClient(path=str(index))
        tables = client.get_collection("table_summaries")
        columns = client.get_collection("column_chunks")
        # Real indexed text and vectors keep this check independent of paid inference.
        sample = columns.get(limit=2, include=["documents", "embeddings"])
        texts = sample["documents"]
        vectors = sample["embeddings"].tolist()
        assert len(texts) == 2
        batches = retrieve_queries(tables, columns, texts, query_embeddings=vectors)
        for text, vector, batch in zip(texts, vectors, batches, strict=True):
            single, = retrieve_queries(tables, columns, [text], query_embeddings=[vector])
            assert single == batch
            assert batch[0] and batch[1]
            assert all(study.catalog.field_exists(row["table"], row["column"]) for row in batch[1])
    print("PASS. The RePORT tool resolved both fields and single and batched index searches agreed.")


if __name__ == "__main__":
    signal.alarm(280)
    main()
