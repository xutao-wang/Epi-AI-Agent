#!/usr/bin/env python3.12
"""Exercise reduction key retention with the installed RePORT visit records."""
import argparse
from pathlib import Path
import signal
from tempfile import TemporaryDirectory

from planner_review import FULL, review
from epi_agent.agent import build_general_epi_agent_registry
from epi_agent.artifacts import StateArtifactStore
from epi_agent.protocol import ToolContext, ToolExecutionError
from study_package.registry import discover_studies


def main(runtime):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--studies", type=Path, required=True)
    studies = discover_studies(parser.parse_args().studies.resolve())
    registry = build_general_epi_agent_registry(studies=studies, runtime_root=runtime, service=None)
    ctx = ToolContext(studies=studies, artifact_store=StateArtifactStore(), thread_id="visits", policy=None)
    visits = dict(names=["Follow Up Cohort B"], columns=["SUBJID"], join="left",
                  keys={"SUBJID": "SUBJID"}, group_by=["VISIT"], aggregate={"SUBJID": "max"})
    plan = dict(study_id="report-india-synthetic", goal="Count recorded visits by consent",
                row_definition="One row per enrolled participant", tables=[
                    dict(names=["Enrollment Cohort B"], columns=["BINCL04"], join="anchor"), visits,
                ])
    before = ctx.artifact_store.snapshot()
    try:
        registry.invoke(FULL, {"plan": plan}, context=ctx, from_model=True)
    except ToolExecutionError as exc:
        assert exc.recoverable and "group_by" in str(exc), exc
        assert ctx.artifact_store.snapshot() == before
    else:
        raise AssertionError("Accepted aggregation that drops the participant key")
    visits.update(columns=["VISIT"], group_by=["SUBJID"], aggregate={"VISIT": "count"})
    draft = review(registry, ctx, plan, ["BINCL04"])
    assert draft["reductions"][0]["aggregates"][0]["function"] == "count"
    print("PASS. Rejected lost participant key and reviewed the corrected visit counts.")


if __name__ == "__main__":
    signal.alarm(280)
    with TemporaryDirectory() as runtime:
        main(Path(runtime))
