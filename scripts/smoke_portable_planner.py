#!/usr/bin/env python3.12
"""Exercise cross-cohort SQL and pooled MCP planning through the real review boundary."""
import argparse
from pathlib import Path
from shutil import copytree
import signal
from tempfile import TemporaryDirectory

from planner_review import review
from epi_agent.agent import build_general_epi_agent_registry
from epi_agent.artifacts import StateArtifactStore
from epi_agent.optional_provider import bind_studies
from epi_agent.protocol import ToolContext
from study_package.registry import discover_studies


def session(studies, root, name):
    registry = build_general_epi_agent_registry(studies=studies, runtime_root=root, service=None)
    ctx = ToolContext(studies=studies, artifact_store=StateArtifactStore(), thread_id=name, policy=None)
    return registry, ctx


def verify(args, root):
    studies = discover_studies(copytree(args.studies.resolve(), root / "studies"))
    registry, ctx = session(studies, root, "cross-cohort")
    index = "Enrollment Cohort A"
    baseline = "Baseline Clinical and Demographic Information Cohort "
    plan = dict(study_id="report-india-synthetic", goal="Contact and index ages by ever receiving INH",
                row_definition="One row per household contact", tables=[
        dict(names=["Enrollment Cohort B"], columns=["SUBJID", "INDEXPID"], join="anchor"),
        dict(names=[index], columns=["SUBJID"], join="inner", keys={"INDEXPID": "SUBJID"}),
        dict(names=[baseline + "A"], columns=["SUBJID", "AGE"], join="left", join_from=index),
        dict(names=[baseline + "B"], columns=["SUBJID", "AGE"], join="left"),
        dict(names=["Follow Up Cohort B"], columns=["SUBJID", "INH"], join="left",
             any_match=[dict(column="INH", operator="=", value="Yes")]),
    ])
    saved = review(registry, ctx, plan, ["AGE", "INH"])
    assert len(saved["operations"]) == 4
    assert saved["operations"][0]["key_pairs"] == [{"left_column": "INDEXPID", "right_column": "SUBJID"}]
    reduction, = saved["reductions"]
    assert reduction["strategy"] == "any_match" and [f["column"] for f in reduction["group_by"]] == ["SUBJID"]
    fields = saved["required_fields"] + [f for c in saved["concepts"] for f in c["fields"]]
    names = {(f["table"], f["column"]): f.get("output_column") or f["column"] for f in fields}
    assert len({v.casefold() for v in names.values()}) == len(fields) == 9
    assert names[baseline + "A", "AGE"] != names[baseline + "B", "AGE"]
    print("RePORT cross-cohort link, distinct ages and IDs, and contact-level INH verified.", flush=True)

    cycles = ["2003-2004", "2005-2006"]
    cache = copytree(args.cache.resolve(), root / "cache")
    mixed = bind_studies(studies, {"EPI_NHANES_MCP_ONLY": "1", "EPI_NHANES_MCP_CYCLES": ",".join(cycles),
                                   "NHANES_MCP_CACHE": str(cache)})
    registry, ctx = session(mixed, root, "pooled")
    pooled = dict(study_id="nhanes-multi-cycle", goal="Waist circumference by age", cycles=cycles, tables=[
        dict(names=["DEMO_C", "DEMO_D"], columns=["AGE"], join="anchor",
             column_map={"AGE": ["RIDAGEYR", "RIDAGEYR"]}, compatibility="Age in years."),
        dict(names=["BMX_C", "BMX_D"], columns=["BMXWAIST"], join="left", compatibility="Waist in cm."),
    ])
    for i, cycle in enumerate(cycles):
        registry.invoke("nhanes-codebooks", {
            "study_id": pooled["study_id"], "cycle": cycle,
            "tables": [t["names"][i] for t in pooled["tables"]], "columns": ["SEQN", "RIDAGEYR", "BMXWAIST"],
        }, context=ctx)
    saved = review(registry, ctx, pooled, ["AGE", "BMXWAIST"])
    assert len(saved["source_codebooks"]) == 4
    assert saved["operations"][0]["key_pairs"] == [{"left_column": "SEQN", "right_column": "SEQN"}]
    assert saved["cycle_mappings"][1]["tables"]["t1"]["columns"]["AGE"] == "RIDAGEYR"
    print("PASS. Verified pooled NHANES codebooks and participant linkage in the same planner.")


if __name__ == "__main__":
    signal.alarm(280)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--studies", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    with TemporaryDirectory() as directory:
        verify(parser.parse_args(), Path(directory))
