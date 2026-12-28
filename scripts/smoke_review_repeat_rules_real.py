#!/usr/bin/env python3.12
"""Compare a real RePORT draft to the review API and both browser review modes."""
import os
from pathlib import Path
import shutil
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from epi_agent.protocol import ArtifactRef
from scripts.review_continuation_smoke import main
from scripts.smoke_nhanes_mcp_extraction_real import MODEL, checkpoint_store
from scripts.smoke_nhanes_mcp_only_real import PROMPT_LABEL, identity
from study_package.registry import load_registry

QUESTION = (
    "Use the installed synthetic RePORT India study. Prepare a dataset plan for one row per enrolled "
    "Cohort A index case, including the participant identifier and whether any follow-up reported a "
    "missed treatment dose. Keep all Enrollment Cohort A participants. Link Follow Up Cohort A "
    "by SUBJID using a left join. In the plan state the row definition explicitly. Use the any_match "
    "rule for MISSDOT = Yes grouped by SUBJID before the join. Request dataset plan review now. "
    "Stop at that review before extraction."
)


def prepare(_args, environment, out):
    source = Path(os.environ["REPORT_AGENT_STUDY_ROOT"]) / "studies"
    assert "report-india-synthetic" in load_registry(source).active
    shutil.copytree(source, out / "study" / "studies", dirs_exist_ok=True)


def exercise(page, conversation, out, stage):
    from playwright.sync_api import expect

    selector = page.get_by_label("Model", exact=True)
    expect(selector).to_be_enabled(timeout=conversation.remaining_ms())
    selector.select_option(MODEL)
    page.get_by_label(PROMPT_LABEL).fill(QUESTION)
    page.get_by_role("button", name="Send", exact=True).click()
    conversation.wait_for_thread()
    state = conversation.wait_review("dataset_plan_review", "plan")
    assert state["model_name"] == MODEL
    event = state["active_interrupt"]
    view = event["view"]
    store = checkpoint_store(conversation.checkpoint, conversation.thread, out / "checkpoint.json")
    draft = store.require(ArtifactRef(**identity(event["artifact"])))
    plan = draft.content
    assert draft.status == "draft" and plan["study_id"] == "report-india-synthetic"
    assert plan["row_definition"].strip() and view["row_definition"] == plan["row_definition"]
    rule, = plan["reductions"]
    shown, = view["reductions"]
    assert rule["strategy"] == shown["strategy"] == "any_match"
    assert shown["group_by"] == rule["group_by"] and rule["group_by"][0]["column"] == "SUBJID"
    condition = rule["filters"][0]["value_constraints"][0]
    assert shown["filters"][0]["value_constraints"][0] == condition
    assert condition["column"] == "MISSDOT" and condition["value"] == "Yes"
    stage("saved_plan_matches_review", strategy=rule["strategy"])

    panel = page.get_by_role("region", name="Review dataset plan")
    rules = panel.get_by_role("region", name="Repeated records")
    for mode in ("Step by step", "All concepts"):
        panel.get_by_role("button", name=mode, exact=True).click()
        expect(panel.get_by_text(plan["row_definition"], exact=True).first).to_be_visible()
        expect(rules).to_be_visible()
        for text in (rule["table"], "SUBJID", "any record", "MISSDOT", "Yes"):
            expect(rules).to_contain_text(text)
    expect(panel.get_by_role("button", name="Approve plan and extract")).to_be_enabled()
    assert conversation.state()["active_interrupt"] == event
    stage("unit_and_visit_rule_visible_in_both_modes")


if __name__ == "__main__":
    main("review_repeat_rules", exercise_callback=exercise, initial_request=QUESTION,
         prepare_environment=prepare, require_empty=True)
