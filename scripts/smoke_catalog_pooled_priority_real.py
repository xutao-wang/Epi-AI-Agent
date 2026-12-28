#!/usr/bin/env python3.12
"""Check exact-field priority when the scoring deadline has already expired."""
import argparse
from pathlib import Path
import shutil
import signal
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import chromadb

from db_rag.bedrock_rerank import BedrockReranker
from db_rag.catalog import SemanticSchemaCatalog, load_full_schema_catalog
from db_rag.retrieval import retrieve_queries
from study_package.registry import discover_studies


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--studies", type=Path, required=True)
    study = discover_studies(parser.parse_args().studies.resolve()).require("report-india-synthetic")
    with TemporaryDirectory() as directory:
        index = shutil.copytree(study.db_rag_paths.chroma_path, Path(directory) / "index")
        client = chromadb.PersistentClient(path=str(index))
        tables = client.get_collection("table_summaries")
        columns = client.get_collection("column_chunks")
        # Reuse indexed embeddings to test pooling without issuing new inference requests.
        vectors = columns.get(limit=2, include=["embeddings"])["embeddings"].tolist()
        queries = ["clinical findings", "Enrollment Cohort B.BINCL04"]
        batches = retrieve_queries(tables, columns, queries, query_embeddings=vectors)
        assert all(rows for _, rows in batches)
        catalog = SemanticSchemaCatalog(
            load_full_schema_catalog(study.db_rag_paths.catalog_path),
            default_source_id=study.source_id, table_collection=tables, column_collection=columns,
            embedding_provider="bedrock", embedding_function=None,
            reranker=BedrockReranker(tracker=None, ledger=None),
        )
        result = catalog._rank_question(queries, batches, "Assess eligibility", 5, 0.0, None)
        first = result.value[0][0]
        assert (first.table, first.column) == ("Enrollment Cohort B", "BINCL04"), first
        print("PASS. Exact RePORT field from the later probe ranked first after timeout.")


if __name__ == "__main__":
    signal.alarm(280)
    main()
