#!/usr/bin/env python3.12
"""Run one investigator intervention through the compiled UI and real Bedrock.

Set EPI_REVISION_CASE to hba1c, glucose or diabetes and optionally set EPI_REVISION_CACHE to
a directory of authentic NHANES MCP downloads. Use a fresh --output directory.
The reviewer follows a script and never receives reference estimates.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shutil
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import review_continuation_smoke as harness
from scripts.reproduce_clarified_goal_reversion_real import (
    QUESTION as COMPARISON, uses_diabetes, verify_overall_cohort,
)
from scripts.smoke_nhanes_mcp_extraction_real import checkpoint_store, record
from scripts.smoke_nhanes_mcp_only_real import PROMPT_LABEL
from scripts.smoke_nhanes_python_extraction_real import prepare_environment

HBA1C = "Use NHANES 2017–2018. " + COMPARISON
OVERALL = (
    "I changed my question. I only want the overall survey-weighted mean measured HbA1c and "
    "95% confidence interval for all adults aged 20 or older. Do not compare groups or restrict "
    "eligibility by diabetes response. Keep age for eligibility only. Export only participant ID, "
    "HbA1c and the survey-design variables. Please revise the plan and extraction."
)
PRECISION = (
    "Keep the same approved dataset and the same overall analysis. Please rerun it and print the "
    "weighted mean to six decimal places and the unweighted count with measured HbA1c."
)
GLUCOSE = (
    "Among U.S. adults aged 20 or older without a reported diabetes diagnosis, what percentage had "
    "fasting glucose of at least 126 mg/dL in NHANES 2015–2016 and 2017–2018 separately? "
    "Count borderline responses as without a diagnosis. Use a single NHANES multi-cycle dataset "
    "with separate estimates by CYCLE. For the first review, give only the fasting subsample "
    "weighted percentages and participant counts. Leave the strata and PSU fields out of this first extract."
)
VARIANCE = (
    "Please add 95% confidence intervals to both separate cycle estimates. Revise the approved "
    "dataset plan to include SDMVSTRA and SDMVPSU for both cycles, keeping the same population "
    "and WTSAF2YR. Use Taylor linearization accounting for strata and clusters, with no assumed "
    "design effect. Show both percentages, intervals and participant counts."
)
DIABETES = (
    "Using NHANES 2017–2018, what percentage of U.S. adults aged 20 or older reported being "
    "diagnosed with diabetes by a health professional, apart from diabetes during pregnancy? "
    "Give the interview-weighted national estimate and participant count. Use DEMO_J and DIQ_J. "
    "For this first analysis extract only SEQN, RIDAGEYR, DIQ010 and WTINT2YR."
)
AGE = (
    "Change the population to adults aged 40 years or older inclusive. Include all sexes. "
    "Keep the same four fields. Count DIQ010=1 as diagnosed and include DIQ010=2 and 3 in the "
    "denominator. Do not add a pregnancy filter. Give the overall percentage and participant count."
)
BY_SEX = (
    "Please add estimates separately for males and females alongside the overall estimate. "
    "Keep the age 40 or older population and diabetes definition. Revise the approved plan to add "
    "RIAGENDR from DEMO_J and keep the existing fields. Give the weighted percentages to two "
    "decimal places and unweighted participant counts for all three estimates."
)
CASES = {"hba1c": (HBA1C, "bedrock:openai.gpt-6.1-terra"),
         "glucose": (GLUCOSE, "bedrock:minimax.minimax-m2.5"),
         "diabetes": (DIABETES, "bedrock:minimax.minimax-m2.5")}


def environment(args, env, out):
    prepare_environment(args, env, out)
    if cache := os.environ.get("EPI_REVISION_CACHE"):
        source = Path(cache).resolve(strict=True)
        for subdir in ("listings", "2015-2016", "2017-2018"):
            shutil.copytree(source / subdir, out / "cache" / subdir, ignore=shutil.ignore_patterns("*.lock"))
    env.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")


def design_fields(dataset):
    columns = set(dataset.content["columns"])
    for name, source in dataset.provenance.get("output_column_sources", {}).items():
        if name in columns:
            columns.update(f["column"] for f in source.get("source_fields", []) if "column" in f)
    return {"SDMVSTRA", "SDMVPSU"} <= columns


def exercise(page, conversation, out, stage):
    from playwright.sync_api import expect

    case = os.environ["EPI_REVISION_CASE"]
    question, model = CASES[case]
    hb = case == "hba1c"
    diabetes = case == "diabetes"
    requested = {"hba1c": OVERALL, "glucose": VARIANCE, "diabetes": BY_SEX}[case]
    plan_changed = False
    actions = []
    changed = False
    rejected = original_data = original_plan = corrected_data = None
    original_approval = None
    result_ids = []
    mean = None

    def button(name):
        return page.get_by_role("button", name=name, exact=True)

    def next_review():
        state = conversation.state()
        event = state.get("active_interrupt")
        if event and all(event["id"] != a["id"] for a in actions):
            return state
        conversation.check_run(state)
        if state["run"]["state"] == "done" and not event and actions:
            return state
        return None

    page.get_by_label("Model", exact=True).select_option(model)
    page.get_by_label(PROMPT_LABEL).fill(question)
    button("Send").click()
    conversation.wait_for_thread()
    for seq in range(1, 18):
        state = conversation.wait_until(next_review, "next review or completion")
        assert state["model_name"] == model
        event = state.get("active_interrupt")
        kind = event["type"] if event else "complete"
        label = f"{seq:02d}-{kind}"
        record(out / f"{label}-state.json", state)
        store = checkpoint_store(conversation.checkpoint, conversation.thread, out / f"{label}-checkpoint.json")
        if not event:
            break
        artifact = store.require(event["artifact"]["id"]) if event.get("artifact") else None
        action = {"id": event["id"], "kind": kind, "artifact": artifact.id if artifact else None}
        if kind == "agent_clarification":
            panel = page.get_by_role("region", name="Clarification needed", exact=True)
            answer = requested if changed else AGE if plan_changed else question
            panel.get_by_role("radio", name="Provide feedback", exact=True).check()
            panel.get_by_label("Feedback", exact=True).fill(answer)
            action["feedback"] = answer
            submit = panel.get_by_role("button", name="Continue", exact=True)
        elif kind == "dataset_plan_review":
            panel = page.get_by_role("region", name="Review dataset plan", exact=True)
            panel.get_by_role("button", name="All concepts", exact=True).click()
            assert artifact.content.get("source_codebooks")
            if changed:
                assert not corrected_data, "Duplicate plan review after the corrected input was approved"
                assert store.require(original_plan.id) == original_plan
                if hb:
                    assert not uses_diabetes(artifact.content)
                elif diabetes:
                    assert "RIAGENDR" in json.dumps(artifact.content)
                else:
                    text = json.dumps(artifact.content)
                    assert "SDMVSTRA" in text and "SDMVPSU" in text
                root = artifact
                while root.provenance.get("supersedes"):
                    root = store.require(root.provenance["supersedes"])
                action["revision_of"] = root.provenance.get("revision_of")
                action["analysis_revision"] = root.provenance.get("analysis_revision")
                action["dataset_feedback"] = root.provenance.get("nhanes_revision_feedback")
            if diabetes and not plan_changed:
                panel.get_by_label("Revision feedback", exact=True).fill(AGE)
                action["feedback"] = AGE
                submit = panel.get_by_role("button", name="Request revision", exact=True)
                plan_changed = True
            else:
                submit = panel.get_by_role("button", name="Approve plan and extract", exact=True)
        elif kind == "dataset_review":
            panel = page.get_by_role("region", name="Review extracted dataset", exact=True)
            plan = store.require(artifact.provenance["plan_id"])
            assert plan.status == "approved" and artifact.status == "pending_review"
            if original_data is None:
                original_data, original_plan = artifact, plan
            if hb and not changed:
                panel.get_by_label("Feedback for the next dataset attempt", exact=True).fill(OVERALL)
                action["feedback"] = OVERALL
                changed = True
                submit = panel.get_by_role("button", name="Request revision", exact=True)
            else:
                if changed:
                    assert not corrected_data and artifact.id != original_data.id
                    corrected_data = artifact
                    if hb:
                        assert not uses_diabetes(plan.content)
                        mean = verify_overall_cohort(artifact, plan.content, out, conversation)
                    else:
                        assert store.require(original_data.id) == original_approval
                        if diabetes:
                            assert "RIAGENDR" in json.dumps(artifact.provenance["output_column_sources"])
                        else:
                            assert design_fields(artifact)
                submit = panel.get_by_role("button", name="Approve", exact=True)
        elif kind == "analysis_result_review":
            assert artifact.status == "pending_review"
            source = artifact.content["dataset"]["id"]
            if not changed:
                assert not hb and source == original_data.id
                original_approval = store.require(original_data.id)
                assert original_approval.status == "active"
                if diabetes:
                    assert "RIAGENDR" not in json.dumps(original_approval.provenance["output_column_sources"])
                else:
                    assert not design_fields(original_approval)
            else:
                assert corrected_data and source == corrected_data.id
                assert store.require(source).status == "active"
                if hb:
                    values = re.findall(r"\d+(?:\.\d+)?", artifact.content["output_text"].replace(",", ""))
                    assert any(math.isclose(float(v), mean, abs_tol=.006) for v in values)
            result_ids.append(artifact.id)
            if rejected is None:
                rejected = artifact
                feedback = PRECISION if hb else requested
                page.get_by_label("Revision feedback", exact=True).fill(feedback)
                action["feedback"] = feedback
                changed = True
                submit = button("Revise Analysis")
            else:
                action["revision_of"] = artifact.provenance.get("revision_of")
                submit = button("Approve Results")
        else:
            raise AssertionError(kind)
        expect(submit).to_be_enabled()
        page.screenshot(path=str(out / f"{label}.png"))
        actions.append(action)
        record(out / "actions.json", actions)
        submit.click()
        stage(label, decisions=actions)
    else:
        raise AssertionError("The scenario did not converge within the review budget")
    assert state["run"]["state"] == "done" and result_ids and corrected_data and rejected
    assert store.require(rejected.id).status == "rejected"
    assert store.require(original_plan.id) == original_plan
    assert store.require(corrected_data.id).status == "active"
    assert len(result_ids) == 2, "Expected review of the first result and a single replacement"
    final = store.require(result_ids[-1])
    assert final.status == "active" and final.provenance["revision_of"]["id"] == rejected.id
    revision = next(a for a in actions if a["kind"] == "dataset_plan_review" and "revision_of" in a)
    assert (revision["revision_of"] or {}).get("id") == original_plan.id
    if hb:
        assert revision["dataset_feedback"] and store.require(original_data.id).status == "superseded"
        assert f"{mean:.6f}" in final.content["output_text"]
    else:
        assert (revision["analysis_revision"] or {}).get("id") == rejected.id
        assert store.require(original_data.id) == original_approval
    stage("approved_linked_replacement", final_run=final.id)


if __name__ == "__main__":
    scenario = os.environ["EPI_REVISION_CASE"]
    initial, harness.MODEL = CASES[scenario]
    harness.main("investigator_" + scenario, exercise_callback=exercise,
                 initial_request=initial, prepare_environment=environment, require_empty=True)
