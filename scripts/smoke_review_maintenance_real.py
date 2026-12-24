#!/usr/bin/env python3.12
"""Keep a real NHANES plan and local edits mounted while maintenance pauses submissions."""
from review_continuity_smoke import record, run


def exercise(review):
    from playwright.sync_api import expect

    review.open_plan()
    page, conversation = review.page, review.conversation
    checkbox = page.get_by_role("checkbox", name="DEMO_L · RIAGENDR", exact=True)
    expect(checkbox).to_be_checked()
    checkbox.uncheck()
    feedback = page.locator("label.db-rag-feedback textarea")
    draft = "Keep only age and the participant ID."
    feedback.fill(draft)
    revise = review.button("Request revision")
    expect(review.approve).to_be_enabled()
    expect(revise).to_be_enabled()

    def expect_draft():
        expect(review.button("All concepts")).to_have_attribute("aria-pressed", "true")
        expect(checkbox).not_to_be_checked()
        expect(feedback).to_have_value(draft)
        assert conversation.state()["active_interrupt"]["id"] == review.plan["id"]
        assert not review.posts

    banner = page.get_by_text("Updating Epi-Agent", exact=False)
    marker = review.out / "maintenance"
    with page.expect_response(lambda r: r.url.endswith("/api/readiness") and r.status == 503) as closed:
        marker.touch(exist_ok=False)
    record(review.out / "maintenance.json", closed.value.json())
    assert closed.value.json()["status"] == "maintenance"
    expect(banner).to_be_visible()
    expect(review.approve).to_be_disabled()
    expect(revise).to_be_disabled()
    review.approve.click(force=True)
    expect_draft()
    review.capture("maintenance")
    review.stage("maintenance_blocked_submission")
    with (
        page.expect_response(lambda r: r.url.endswith("/api/readiness") and r.ok) as ready,
        page.expect_response(lambda r: r.url.endswith("/api/runtime/options") and r.ok) as options,
        page.expect_response(lambda r: r.url.endswith(conversation.thread_path("/state")) and r.ok) as state,
    ):
        marker.unlink()
    assert ready.value.json()["status"] == "ready"
    record(review.out / "refreshed-options.json", options.value.json())
    assert state.value.json()["active_interrupt"]["id"] == review.plan["id"]
    expect(banner).to_be_hidden()
    expect(review.approve).to_be_enabled()
    expect(revise).to_be_enabled()
    expect_draft()
    review.capture("recovered")
    review.stage("edits_survived_refresh")
    review.submit()
    dataset = review.verify_dataset()
    decision, = review.posts
    assert decision["action"] == "approve"
    assert not any(key.endswith("::RIAGENDR") for key in decision["selected_column_keys"])
    columns = {item.get("source_column") or item["column"] for item in dataset["view"]["columns"]}
    assert "RIDAGEYR" in columns and "RIAGENDR" not in columns
    review.stage("dataset_respected_deselection")


if __name__ == "__main__":
    run("review_maintenance", exercise)
