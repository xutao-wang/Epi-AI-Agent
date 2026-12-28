#!/usr/bin/env python3.12
"""Verify model and historical dispatch separately using the installed SQL study."""
import argparse
from pathlib import Path
import signal
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from epi_agent.agent import build_general_epi_agent_registry
from epi_agent.artifacts import StateArtifactStore
from epi_agent.protocol import ToolContext, ToolExecutionError
from study_package.registry import discover_studies


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--studies", type=Path, required=True)
    root = parser.parse_args().studies.resolve()
    studies = discover_studies(root)
    tools = build_general_epi_agent_registry(studies=studies, runtime_root=root.parent, service=None)
    store = StateArtifactStore()
    ctx = ToolContext(studies=studies, artifact_store=store, thread_id="planner-retirement", policy=None)
    name = "dbrag-save_dataset_plan"
    alias = "dbrag-save_simple_dataset_plan"
    names = [schema["function"]["name"] for schema in tools.model_schemas()]
    assert names.count(name) == 1 and alias not in names
    compact = dict(study_id="report-india-synthetic", goal="Identify enrolled index cases", tables=[
        dict(names=["Enrollment Cohort A"], columns=["SUBJID"], join="anchor")])
    ref, = tools.invoke(name, dict(plan=compact), context=ctx, from_model=True).artifacts
    expanded = store.require(ref).content
    before = store.snapshot()
    for key, payload, expected in [(name, expanded, "INVALID_ARGUMENTS"), (alias, compact, "UNKNOWN_TOOL")]:
        try:
            tools.invoke(key, dict(plan=payload), context=ctx, from_model=True)
        except ToolExecutionError as exc:
            assert exc.recoverable and exc.code == expected
        else:
            raise AssertionError("Retired input reached live dispatch")
        assert store.snapshot() == before
    tools.invoke("dbrag-validate_dataset_plan", dict(plan_id=ref.id, plan_version=ref.version),
                 context=ctx, from_model=True)
    assert tools.invoke(name, dict(plan=expanded), context=ctx).artifacts
    print("PASS. Live calls use only the unified schema. Archived drafts can still be read and replayed.")


if __name__ == "__main__":
    signal.alarm(280)
    main()
