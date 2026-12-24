#!/usr/bin/env python3.12
"""Check that review cards match the real saved draft when several fields share a concept ID."""
from __future__ import annotations

from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from epi_agent.artifacts import dataset_plan_from_artifact
from epi_agent.protocol import ArtifactRef
from scripts.review_continuation_smoke import main
from scripts.smoke_investigator_revisions_real import environment
from scripts.smoke_nhanes_mcp_extraction_real import MODEL, checkpoint_store, record
from scripts.smoke_nhanes_mcp_only_real import PROMPT_LABEL, identity

QUESTION = (
    "Prepare a plan for a participant-level dataset from NHANES 2017-2018 DEMO_J. "
    "Keep SEQN as the required identifier. I need three separate concepts in this order, "
    "one field each, labelled Age (RIDAGEYR), Sex (RIAGENDR), and Survey cycle (SDDSRVYR). "
    "All three are covariates. In the saved plan use the same literal concept_id 'covariate' "
    "on each of the three concepts, and distinct labels as above. Inspect their codebook first. "
    "Show me the dataset plan for review and stop there. No extraction or analysis."
)


def exercise(page, conversation, out, stage):
    from playwright.sync_api import expect

    page.get_by_label("Model", exact=True).select_option(MODEL)
    page.get_by_label(PROMPT_LABEL).fill(QUESTION)
    page.get_by_role("button", name="Send", exact=True).click()
    conversation.wait_for_thread()
    state = conversation.wait_review("dataset_plan_review", "plan-review")
    assert state["model_name"] == MODEL
    event = state["active_interrupt"]
    ref = ArtifactRef(**identity(event["artifact"]))
    store = checkpoint_store(conversation.checkpoint, conversation.thread, out / "plan-checkpoint.json")
    draft = store.require(ref)
    assert draft.status == "draft"
    plan = dataset_plan_from_artifact(draft)
    groups = event["view"]["concept_groups"]
    expected = [(c.label, [field.column for field in c.fields]) for c in plan.concepts]
    ids = [c.concept_id for c in plan.concepts]
    shown = [(g["concept_label"], [f["column"] for f in g["columns"]]) for g in groups]
    record(out / "bindings.json", dict(ids=ids, expected=expected, shown=shown))
    assert [columns for _, columns in expected] == [["RIDAGEYR"], ["RIAGENDR"], ["SDDSRVYR"]]
    assert shown == expected and len({g["concept_id"] for g in groups}) == 3
    stage("checkpoint_matches_api", draft_ids=ids, display_ids=[g["concept_id"] for g in groups])

    panel = page.get_by_role("region", name="Review dataset plan", exact=True)
    panel.get_by_role("button", name="All concepts", exact=True).click()
    cards = panel.locator("article.db-rag-concept-card")
    expect(cards).to_have_count(len(expected))
    for n, (label, columns) in enumerate(expected):
        card = cards.nth(n)
        expect(card.get_by_role("heading")).to_have_text(label)
        expect(card.get_by_role("checkbox")).to_have_count(1)
        expect(card.get_by_role("checkbox", name=f"DEMO_J · {columns[0]}", exact=True)).to_be_checked()
    page.screenshot(path=str(out / "all-concepts.png"))
    panel.get_by_role("button", name="Step by step", exact=True).click()
    expect(cards).to_have_count(1)
    expect(cards.first.get_by_role("heading")).to_have_text(expected[0][0])
    assert conversation.state()["active_interrupt"] == event
    stage("browser_matches_checkpoint", repeated_ids=len(set(ids)) < len(ids))
    assert len(set(ids)) < len(ids), "The model did not produce the repeated-ID case."


if __name__ == "__main__":
    main("review_concept_identity", exercise_callback=exercise, initial_request=QUESTION,
         prepare_environment=environment, require_empty=True)
