#!/usr/bin/env python3.12
"""Verify installed design, SQL metadata and cached MCP codebooks at real planning boundaries."""
import argparse
from dataclasses import replace
import json
from pathlib import Path
from shutil import copytree
import signal
from tempfile import TemporaryDirectory

from planner_review import review  # also adds the repository root
from db_rag.session_studies import bind_session_studies
from epi_agent.agent import build_general_epi_agent_registry
from epi_agent.artifacts import StateArtifactStore
from epi_agent.optional_provider import bind_studies
from epi_agent.protocol import ToolContext, ToolExecutionError
from epi_agent.tool_packs.studies import render_installed_study_context
from study_package.registry import discover_studies

REPORT = "report-india-synthetic"


def verify_sql(studies, root):
    # Exercise the production lexical path on local, isolated copies of the installed studies.
    studies = bind_session_studies(studies).studies
    registry = build_general_epi_agent_registry(studies=studies, runtime_root=root, service=None)
    ctx = ToolContext(studies=studies, thread_id=root.name, artifact_store=StateArtifactStore(), policy=None)
    study = studies.require(REPORT)
    route = next(r for r in json.loads(render_installed_study_context(studies))["studies"]
                 if r["study_id"] == REPORT)
    assert route["discovery_provider_kind"] == "sql"
    assert route["package_version"] == study.package_version
    assert route["overview"] == study.study_overview.overview_path.read_text().strip()
    assert "Cohort A" in route["overview"] and "Cohort B" in route["overview"]
    design = registry.invoke("study-design-search", {
        "study_id": REPORT, "query": "Household contacts", "limit": 10,
    }, context=ctx)
    evidence = json.loads(design.message)
    assert evidence["package_version"] == study.package_version
    assert any(hit["source_path"] == "reference/population-aliases.md"
               and hit["section"] == "Cohort B" for hit in evidence["hits"])
    search = registry.invoke("dbrag-search_catalog", {
        "study_id": REPORT, "queries": ["INDEXPID", "BCGSCAR"], "limit": 5,
    }, context=ctx)
    result = ctx.artifact_store.require(search.artifacts[0])
    assert result.provenance["package_version"] == study.package_version
    fields = [h["field_ref"] for p in result.content["probes"] for h in p["hits"] if h.get("field_ref")]
    assert all(f["study_id"] == REPORT and f["source_id"] == study.source_id for f in fields)
    contact = "Enrollment Cohort B"
    link = next(f for f in fields if f["table"] == contact and f["column"] == "INDEXPID")
    index = "Enrollment Cohort A"
    inspection = registry.invoke("dbrag-inspect_table", {
        "table_ref": {k: v for k, v in link.items() if k != "column"},
    }, context=ctx)
    assert ctx.artifact_store.require(inspection.artifacts[0]).provenance["package_version"] == study.package_version
    baseline = "Baseline Clinical and Demographic Information Cohort "
    plan = dict(study_id=REPORT, goal="Contact age by index case BCG scar",
                row_definition="One row per household contact", tables=[
        dict(names=[contact], columns=["SUBJID", "INDEXPID"], identifiers=["SUBJID"], join="anchor"),
        dict(names=[index], columns=["SUBJID"], join="inner", keys={"INDEXPID": "SUBJID"}),
        dict(names=[baseline + "A"], columns=["BCGSCAR"], join="left", join_from=index),
        dict(names=[baseline + "B"], columns=["AGE"], join="left"),
    ])
    draft = review(registry, ctx, plan, ["BCGSCAR", "AGE", "INDEXPID"])
    assert draft["operations"][0]["key_pairs"] == [{"left_column": "INDEXPID", "right_column": "SUBJID"}]
    assert "SEQN" not in json.dumps(draft)
    ref, = registry.invoke("dbrag-save_dataset_plan", {"plan": plan}, context=ctx, from_model=True).artifacts
    assert ctx.artifact_store.require(ref).provenance["package_version"] == study.package_version
    print(f"Verified {REPORT} {study.package_version} overview, design evidence, physical columns, "
          f"cross-cohort relationship and review. Catalog mode {result.content['retrieval_mode']}.", flush=True)
    return registry, ctx, ref


def verify(args, root):
    installed = discover_studies(copytree(args.installed.resolve(), root / "local"))
    benchmark = discover_studies(copytree(args.benchmark.resolve(), root / "benchmark"))
    assert installed.require(REPORT).package_version != benchmark.require(REPORT).package_version
    _, old, prior = verify_sql(installed, root / "sql")
    cache = copytree(args.cache.resolve(), root / "cache")
    cycles = ["2003-2004", "2005-2006"]
    mixed = bind_studies(benchmark, {"EPI_NHANES_MCP_ONLY": "1", "NHANES_MCP_CACHE": str(cache),
                                  "EPI_NHANES_MCP_CYCLES": ",".join(cycles)})
    registry, ctx, _ = verify_sql(mixed, root / "mixed")
    try:
        registry.invoke("dbrag-validate_dataset_plan", dict(plan_id=prior.id, plan_version=prior.version),
                        context=replace(old, studies=ctx.studies))
    except ToolExecutionError as exc:
        assert exc.code == "PLAN_PACKAGE_CHANGED" and exc.recoverable
    else:
        raise AssertionError("A plan crossed package versions")
    print("Rejected the earlier package's draft despite identical source and field names.", flush=True)
    pooled = dict(study_id="nhanes-multi-cycle", cycles=cycles, goal="Waist circumference by age", tables=[
        dict(names=["DEMO_C", "DEMO_D"], columns=["RIDAGEYR"], join="anchor", compatibility="Age in years"),
        dict(names=["BMX_C", "BMX_D"], columns=["BMXWAIST"], join="left", compatibility="Waist in cm"),
    ])
    for i, cycle in enumerate(cycles):
        books = registry.invoke("nhanes-codebooks", {
            "study_id": pooled["study_id"], "cycle": cycle,
            "tables": [t["names"][i] for t in pooled["tables"]], "columns": ["SEQN", "RIDAGEYR", "BMXWAIST"],
        }, context=ctx)
        assert all(book["has_participant_key"] for book in json.loads(books.message)["codebooks"])
    draft = review(registry, ctx, pooled, ["RIDAGEYR", "BMXWAIST"])
    assert len(draft["source_codebooks"]) == 4
    assert draft["operations"][0]["key_pairs"] == [{"left_column": "SEQN", "right_column": "SEQN"}]
    assert "INDEXPID" not in json.dumps(draft)
    print("PASS. Pooled NHANES uses four installed CDC codebooks in the same session as RePORT.")


if __name__ == "__main__":
    signal.alarm(280)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installed", type=Path, required=True, help="Local RePORT studies directory")
    parser.add_argument("--benchmark", type=Path, required=True, help="Other RePORT version's studies directory")
    parser.add_argument("--cache", type=Path, required=True, help="NHANES MCP cache with 2003–06 codebooks")
    with TemporaryDirectory() as directory:
        verify(parser.parse_args(), Path(directory))
