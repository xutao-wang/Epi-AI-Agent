#!/usr/bin/env python3.12
"""Verify release-specific ranking through the real NHANES MCP server."""
import argparse
import json
from pathlib import Path
import signal
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from epi_agent.artifacts import StateArtifactStore
from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.nhanes_mcp.provider import bind_studies
from epi_agent.protocol import ToolContext
from epi_agent.studies import StudyRegistry


def batches(cycle, queries):
    for offset in range(0, len(queries), 5):
        yield {"study_id": "nhanes-multi-cycle", "cycle": cycle,
               "queries": queries[offset:offset + 5], "limit": 3}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    cache = parser.parse_args().cache.resolve()
    cycles = ["2003-2004", "2017-2018", "2017-2020"]
    studies = bind_studies(StudyRegistry(), {
        "EPI_NHANES_MCP_ONLY": "1", "EPI_NHANES_MCP_CYCLES": ",".join(cycles),
        "NHANES_MCP_CACHE": str(cache),
    })
    registry = build_db_rag_tool_registry(studies=studies)
    ctx = ToolContext(studies=studies, artifact_store=StateArtifactStore(), thread_id="search", policy=None)
    for cycle in cycles:
        suffix = "PRP" if cycle == "2017-2020" else "2YR"
        expected = {
            "WTMEC": "WTMEC" + suffix, "exam weight": "WTMEC" + suffix,
            "interview weights": "WTINT" + suffix, "strata": "SDMVSTRA",
            "primary sampling unit": "SDMVPSU", "body weight": "BMXWT",
            "fasting weight": "WTSAF" + suffix, "SDMVPSU": "SDMVPSU",
        }
        actual = {}
        for batch in batches(cycle, list(expected)):
            data = json.loads(registry.invoke("nhanes-search", batch, context=ctx).message)
            assert data["cycle"] == cycle
            actual.update({q: rows[0]["column"] if rows else None for q, rows in data["hits"].items()})
        print(cycle, actual, flush=True)
        assert actual == expected
    print("PASS. All 24 searches returned the expected first result.")


if __name__ == "__main__":
    signal.alarm(280)
    main()
