#!/usr/bin/env python3.12
"""Check the analyst's mapping errors and corrected draft with real NHANES codebooks."""
import argparse
from copy import deepcopy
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
    parser.add_argument("--cache", type=Path, required=True, help="NHANES cache with 2015–18 DEMO codebooks")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(mode=0o700)
    releases = {"2015-2016": "DEMO_I", "2017-2018": "DEMO_J"}
    cache = args.output / "cache"
    studies = bind_studies(StudyRegistry(), {
        "EPI_NHANES_MCP_ONLY": "1", "EPI_NHANES_MCP_CYCLES": ",".join(releases), "NHANES_MCP_CACHE": str(cache),
    })
    tools = build_db_rag_tool_registry(studies=studies)
    store = StateArtifactStore()
    ctx = ToolContext(studies=studies, artifact_store=store, thread_id="mapping-smoke", policy=None)
    field = {"source": "blackswan-multi-cycle", "table": "participants"}
    plan = {
        "study_id": "nhanes-multi-cycle", "goal": "Compare participant age by survey release",
        "required_fields": [dict(field, column="SEQN")],
        "concepts": [{"concept_id": "age", "label": "Age", "fields": [dict(field, column="RIDAGEYR")]}],
        "cycle_mappings": [],
    }
    for cycle, table in releases.items():
        (cache / cycle).mkdir(parents=True)
        shutil.copyfile(args.cache / cycle / f"{table}.htm", cache / cycle / f"{table}.htm")
        tools.invoke("nhanes-codebooks", {
            "study_id": plan["study_id"], "cycle": cycle, "tables": [table], "columns": ["SEQN", "RIDAGEYR"],
        }, context=ctx)
        plan["cycle_mappings"].append({"cycle": cycle, "tables": {"participants": {
            "table": table, "columns": {"SEQN": "SEQN", "RIDAGEYR": "RIDAGEYR"},
            "compatibility": "Participant ID and age in completed years.",
        }}})

    before = store.snapshot()
    for kind, expected, extra in [("table", "participants", "DEMO_J"), ("column", "SEQN", "seqn")]:
        invalid = deepcopy(plan)
        tables = invalid["cycle_mappings"][1]["tables"]
        keys = tables if kind == "table" else tables["participants"]["columns"]
        keys[extra] = keys.pop(expected)
        try:
            tools.invoke("dbrag-save_dataset_plan", {"plan": invalid}, context=ctx)
        except ToolExecutionError as exc:
            payload = tool_error_content(exc)
            (args.output / f"{kind}-error.json").write_text(payload)
            error = json.loads(payload)["error"]
            assert error["code"] == "NHANES_PLAN_UNSUPPORTED" and error["recoverable"]
            assert all(text in error["message"] for text in (
                "2017-2018", "participants", f"Missing {kind} keys: {[expected]}", f"Unexpected {kind} keys: {[extra]}",
            )), error
            assert store.snapshot() == before
        else:
            raise AssertionError(f"Incorrect {kind} mapping was accepted")

    saved = tools.invoke("dbrag-save_dataset_plan", {"plan": plan}, context=ctx)
    draft = store.require(saved.artifacts[0])
    assert draft.status == "draft" and draft.content["cycle_mappings"] == plan["cycle_mappings"]
    (args.output / "draft.json").write_text(json.dumps(draft.content, indent=2))
    print("PASS Both mapping errors identified the keys. The corrected draft was saved.")


if __name__ == "__main__":
    signal.alarm(280)
    main()
