#!/usr/bin/env python3.12
"""Check multi-cycle plan recovery against real NHANES MCP codebooks, without extracting rows."""
import argparse
import json
from pathlib import Path
import shutil
import signal
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from epi_agent.artifacts import StateArtifactStore
from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.nhanes_mcp.provider import bind_studies
from epi_agent.protocol import ToolContext, ToolExecutionError
from epi_agent.studies import StudyRegistry
from epi_agent.tool_call_protocol import tool_error_content


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True, help="NHANES MCP cache containing DEMO_I.htm and DEMO_J.htm")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(mode=0o700)
    cache = args.output / "cache"
    releases = {"2015-2016": "DEMO_I", "2017-2018": "DEMO_J"}
    studies = bind_studies(StudyRegistry(), {
        "EPI_NHANES_MCP_ONLY": "1", "EPI_NHANES_MCP_CYCLES": ",".join(releases), "NHANES_MCP_CACHE": str(cache),
    })
    store = StateArtifactStore()
    context = ToolContext(studies=studies, artifact_store=store, thread_id="scope-smoke", policy=None)
    tools = build_db_rag_tool_registry(studies=studies)
    field = {"source": "blackswan-multi-cycle", "table": "demographics"}
    plan = {
        "study_id": "nhanes-multi-cycle", "goal": "Compare age in years across releases",
        "required_fields": [dict(field, column="SEQN")],
        "concepts": [{"concept_id": "age", "label": "Age", "fields": [dict(field, column="RIDAGEYR")]}],
        "cycle_mappings": [],
    }
    for cycle, table in releases.items():
        (cache / cycle).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(args.cache / cycle / f"{table}.htm", cache / cycle / f"{table}.htm")
        tools.invoke("nhanes-codebooks", {"study_id": f"nhanes-{cycle}", "tables": [table]}, context=context)
        plan["cycle_mappings"].append({"cycle": cycle, "tables": {"demographics": {
            "table": table, "columns": {"SEQN": "SEQN", "RIDAGEYR": "RIDAGEYR"},
            "compatibility": "Participant key and age in completed years.",
        }}})

    expected = {}
    for cycle, table in releases.items():
        before = store.snapshot()
        try:
            tools.invoke("dbrag-save_dataset_plan", {"plan": plan}, context=context)
        except ToolExecutionError as exc:
            payload = tool_error_content(exc)
            (args.output / f"{cycle}-error.json").write_text(payload)
            error = json.loads(payload)["error"]
            assert error["code"] == "NHANES_PLAN_UNSUPPORTED" and error["recoverable"]
            assert all(s in error["message"] for s in (
                "nhanes-codebooks", "study_id=nhanes-multi-cycle", f"cycle={cycle}", table, "SEQN",
            ))
            assert store.snapshot() == before
        else:
            raise AssertionError("A single-cycle codebook was accepted for a multi-cycle plan")
        book = tools.invoke("nhanes-codebooks", {
            "study_id": plan["study_id"], "cycle": cycle, "tables": [table], "columns": ["SEQN", "RIDAGEYR"],
        }, context=context)
        expected[f"{cycle}/{table}"] = book.artifacts[0].id

    saved = tools.invoke("dbrag-save_dataset_plan", {"plan": plan}, context=context)
    draft = store.require(saved.artifacts[0])
    assert draft.status == "draft" and draft.content["source_codebooks"] == expected
    print("PASS Both wrong study lookups were rejected. Correcting only the lookups saved the same draft.")


if __name__ == "__main__":
    signal.alarm(280)
    main()
