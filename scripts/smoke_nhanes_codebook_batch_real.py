#!/usr/bin/env python3.12
"""Exercise partial success through the actual NHANES metadata subprocess."""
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
from epi_agent.protocol import ToolContext, ToolExecutionError, serialize_tool_result
from epi_agent.studies import StudyRegistry
from epi_agent.tool_call_protocol import tool_error_content

CYCLE = "2017-2018"


def metadata_session(description, tables):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--cache", type=Path, required=True, help="CDC metadata cache with 2017-2018 HTML files")
    parser.add_argument("--output", type=Path, required=True, help="New directory for logs and isolated cache")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(mode=0o700)
    cache = output / "cache"
    (cache / CYCLE).mkdir(parents=True)
    for table in tables:
        filename = f"{table}.htm"
        shutil.copyfile(args.cache / CYCLE / filename, cache / CYCLE / filename)
    studies = bind_studies(StudyRegistry(), {
        "EPI_NHANES_MCP_ONLY": "1", "EPI_NHANES_MCP_CYCLES": "2015-2016,2017-2018",
        "NHANES_MCP_CACHE": str(cache),
    })
    ctx = ToolContext(studies=studies, artifact_store=StateArtifactStore(),
                      thread_id="codebook-smoke", policy=None)
    registry = build_db_rag_tool_registry(studies=studies)

    def invoke(label, name, **kwargs):
        try:
            result = registry.invoke(name, kwargs, context=ctx)
        except ToolExecutionError as exc:
            (output / f"{label}.json").write_text(tool_error_content(exc))
            raise
        else:
            (output / f"{label}.json").write_text(serialize_tool_result(result))
            return result
        finally:
            (output / "state.json").write_text(json.dumps(ctx.artifact_store.snapshot(), default=str))

    return invoke, ctx.artifact_store


def main():
    invoke, store = metadata_session(__doc__, ["DEMO_J", "DIQ_J"])
    scope = {"study_id": "nhanes-multi-cycle"}
    try:
        invoke("no-cycle", "nhanes-codebooks", **scope, tables=["DEMO_J"])
    except ToolExecutionError as exc:
        assert exc.recoverable and "one cycle" in str(exc) and CYCLE in str(exc)
    else:
        raise AssertionError("Missing release accepted")
    scope.update(cycle=CYCLE, columns=["SEQN", "RIDAGEYR", "DIQ010"])
    result = invoke("mixed", "nhanes-codebooks", **scope, tables=["DEMO_J", "DIQ", "DIQ_J"])
    shown = json.loads(json.loads(serialize_tool_result(result))["message"])
    assert [b["table"] for b in shown["codebooks"]] == ["DEMO_J", "DIQ_J"]
    assert [b["table"] for b in shown["failed_tables"]] == ["DIQ"]
    assert {store.require(ref).content["table"] for ref in result.artifacts} == {"DEMO_J", "DIQ_J"}
    before = store.snapshot()
    try:
        invoke("failed", "nhanes-codebooks", **scope, tables=["DIQ", "DEMO_I"])
    except ToolExecutionError as exc:
        assert exc.recoverable and exc.code == "NHANES_MCP_FAILED"
        assert len(exc.details["failed_tables"]) == 2
    else:
        raise AssertionError("A failed batch was accepted")
    assert store.snapshot() == before
    print("PASS Release selection, partial results, and all-failed recovery through MCP")


if __name__ == "__main__":
    signal.alarm(280)
    main()
