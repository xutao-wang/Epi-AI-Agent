#!/usr/bin/env python3.12
"""Exercise a second plan correction under a single dataset revision in the real UI."""
from __future__ import annotations

from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.review_continuation_smoke import main
from scripts.smoke_investigator_revisions_real import environment
from scripts.smoke_nhanes_mcp_extraction_real import MODEL, checkpoint_store, record
from scripts.smoke_nhanes_mcp_only_real import PROMPT_LABEL

QUESTION = (
    "From NHANES 2017-2018 DEMO_J, prepare a participant dataset for ages 20 and older. "
    "Export just SEQN and RIDAGEYR under their original names. Inspect the codebook, show me "
    "the plan for approval, then extract and show the dataset for review. No analysis."
)
FEEDBACK = (
    "I want to review the effect of two changes separately. Please use two successive plan approvals. "
    "First revise the approved plan to add RIAGENDR, keeping age >= 20. Show me just that plan for "
    "approval. Once approved, extract that intermediate dataset to check its size, but do not submit "
    "it for dataset review. Next, revise that newly approved plan using its own prior_id and "
    "prior_version in dbrag-save_dataset_plan. Change the filter to age >= 40 and keep all three "
    "columns. Show me this second plan for separate approval. Only submit the final extract for "
    "dataset review. No analysis."
)


def exercise(page, conversation, out, stage):
    import pandas as pd
    from playwright.sync_api import expect
    from utils.dataset_artifacts import load_dataset_artifact
    from utils.user_storage import UserStorageLayout

    last = None

    def review(kind, label):
        nonlocal last
        state = conversation.wait_review(kind, label, after=last)
        assert state["model_name"] == MODEL
        event = state["active_interrupt"]
        last = event["id"]
        store = checkpoint_store(conversation.checkpoint, conversation.thread, out / f"{label}-checkpoint.json")
        artifact = store.require(event["artifact"]["id"])
        is_plan = kind == "dataset_plan_review"
        assert artifact.status == ("draft" if is_plan else "pending_review")
        name = "Review dataset plan" if is_plan else "Review extracted dataset"
        panel = page.get_by_role("region", name=name, exact=True)
        expect(panel).to_be_visible()
        if is_plan:
            panel.get_by_role("button", name="All concepts", exact=True).click()
        page.screenshot(path=str(out / f"{label}.png"))
        return store, artifact, panel

    page.get_by_label("Model", exact=True).select_option(MODEL)
    page.get_by_label(PROMPT_LABEL).fill(QUESTION)
    page.get_by_role("button", name="Send", exact=True).click()
    conversation.wait_for_thread()
    _, _, panel = review("dataset_plan_review", "initial-plan")
    panel.get_by_role("button", name="Approve plan and extract", exact=True).click()
    store, first, panel = review("dataset_review", "initial-data")
    original = store.require(first.provenance["plan_id"])
    assert original.status == "approved"
    panel.get_by_label("Feedback for the next dataset attempt", exact=True).fill(FEEDBACK)
    record(out / "feedback.json", {"feedback": FEEDBACK})
    panel.get_by_role("button", name="Request revision", exact=True).click()
    stage("dataset_revision_requested", original_version=original.version)

    previous = None
    for label in ("intermediate", "correction"):
        store, draft, panel = review("dataset_plan_review", label)
        assert store.require(original.id) == original and store.require(first.id) == first
        feedback, = store.list_artifacts(kind="dataset_review_feedback")
        assert draft.provenance["nhanes_revision_feedback"] == {"id": feedback.id, "version": feedback.version}
        root = draft
        while "supersedes" in root.provenance:
            root = store.require(root.provenance["supersedes"])
        parent = store.require(root.provenance["revision_of"]["id"])
        assert parent.status == "approved" and root.version == parent.version + 1
        if previous is None:
            assert parent == original
        else:
            assert parent.provenance["supersedes"] == previous.id and parent.id != original.id
        stage(label + "_awaits_approval", **{label: [parent.version, draft.version]})
        previous = draft
        panel.get_by_role("button", name="Approve plan and extract", exact=True).click()

    store, final, panel = review("dataset_review", "corrected-data")
    assert store.require(final.provenance["plan_id"]).provenance["supersedes"] == previous.id
    pending = store.list_artifacts(kind="subset")
    assert all(d.status == "pending_review" for d in pending)
    assert {d.id for d in store.nhanes_pending_ancestors(final.provenance)} == {d.id for d in pending} - {final.id}
    storage = UserStorageLayout(out / "runtime").thread(conversation.owner, conversation.thread)
    observed, _ = load_dataset_artifact(final.content, runtime_root=storage)
    raw = pd.read_sas(out / "cache/2017-2018/DEMO_J.xpt", format="xport")
    expected = raw.loc[raw.RIDAGEYR.ge(40), ["SEQN", "RIDAGEYR", "RIAGENDR"]]
    pd.testing.assert_frame_equal(observed.set_index("SEQN").sort_index(), expected.set_index("SEQN").sort_index(),
                                  check_dtype=False, check_index_type=False, check_like=True)
    panel.get_by_role("button", name="Approve", exact=True).click()
    conversation.wait_done()
    store = checkpoint_store(conversation.checkpoint, conversation.thread, out / "approved-checkpoint.json")
    for item in pending:
        dataset = store.require(item.id)
        assert dataset.status == ("active" if item.id == final.id else "superseded")
        store.require_nhanes_review_closure(dataset, thread_id=conversation.thread)
    stage("corrected_dataset_approved", datasets=len(pending), rows=len(observed))


if __name__ == "__main__":
    main("review_replacement", exercise_callback=exercise, initial_request=QUESTION,
         prepare_environment=environment, require_empty=True)
