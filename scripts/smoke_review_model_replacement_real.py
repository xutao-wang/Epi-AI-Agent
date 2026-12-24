#!/usr/bin/env python3.12
"""Retire the model of a mounted NHANES review and explicitly confirm its replacement."""
from review_continuity_smoke import MODEL, record, run

REPLACEMENT = "bedrock:openai.gpt-6.1-sol"


def exercise(review, retire_model):
    from playwright.sync_api import expect

    page, conversation = review.page, review.conversation
    review.open_plan()
    # Match the installer. Keep admission closed through candidate startup so
    # this actual dataset plan also exercises the compatibility gate.
    marker = review.out / "maintenance"
    marker.touch(exist_ok=False)
    expect(page.get_by_text("Updating Epi-Agent", exact=False)).to_be_visible(timeout=15_000)
    retire_model()
    status = conversation.get("/api/ops/deployment-status").json()
    assert status["maintenance"] and not status["active_runs"]
    marker.unlink()
    model = review.catalog("replacement", REPLACEMENT)
    pending = conversation.state()
    record(review.out / "after-restart.json", pending)
    assert pending["model_name"] == MODEL and pending["model_replacement_required"]
    assert pending["active_interrupt"]["id"] == review.plan["id"]
    picker = page.get_by_label("Replacement model", exact=True)
    expect(picker).to_be_visible(timeout=15_000)
    expect(picker).to_have_value("")
    expect(review.approve).to_be_disabled()
    assert not picker.locator(f'option[value="{MODEL}"]').count()
    assert conversation.state()["active_interrupt"]["id"] == review.plan["id"]
    review.capture("replacement-required")
    picker.select_option(REPLACEMENT)
    expect(review.approve).to_be_enabled()

    confirmations = []

    def confirm(dialog):
        confirmations.append((dialog.type, dialog.message))
        if len(confirmations) == 1:
            dialog.dismiss()
        else:
            dialog.accept()

    page.on("dialog", confirm)
    assert not review.posts
    review.approve.click()
    assert len(confirmations) == 1 and not review.posts
    pending = conversation.state()
    assert pending["model_name"] == MODEL and pending["active_interrupt"]["id"] == review.plan["id"]
    review.stage("dismissed_confirmation_left_plan_pending")
    review.submit()
    record(review.out / "confirmations.json", confirmations)
    assert len(confirmations) == 2
    assert all(kind == "confirm" and model["label"] in message for kind, message in confirmations)
    review.verify_dataset(model=REPLACEMENT)
    assert len(review.posts) == 1
    assert review.posts[-1]["action"] == "approve" and review.posts[-1]["model_name"] == REPLACEMENT
    history = conversation.get("/api/conversations").json()
    record(review.out / "updated-history.json", history)
    saved, = history["items"]
    assert saved["thread_id"] == conversation.thread and saved["model_name"] == REPLACEMENT
    review.stage("confirmed_replacement_persisted")


if __name__ == "__main__":
    run("review_model_replacement", exercise, replacement=REPLACEMENT)
