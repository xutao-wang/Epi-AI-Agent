#!/usr/bin/env python3.12
"""Approve an overdue plan in the live UI and check the resumed tool history.

Use --model-profile with an isolated Bedrock Terra workflow_timeout_seconds
of 1. EPI_REVISION_CACHE can point to an existing public NHANES cache.
"""
import os
from pathlib import Path
import shutil

from review_continuity_smoke import record, run


def exercise(review):
    from api.activity_store import SqliteActivityStore

    if cache := os.environ.get("EPI_REVISION_CACHE"):
        for name in ("listings", "2021-2023"):
            shutil.copytree(Path(cache) / name, review.out / "cache" / name,
                            ignore=shutil.ignore_patterns("*.lock"), dirs_exist_ok=True)

    conversation = review.conversation

    def waiting():
        state = conversation.state()
        conversation.check_run(state)
        if state["run"]["state"] == "running":
            return None
        assert state["run"]["state"] == "interrupted" and not state["run"]["error_code"]
        [activity] = state["activity_runs"]
        assert activity["state"] == "waiting"
        return state

    review.open_plan()
    first = conversation.wait_until(waiting, "plan review after deadline")
    record(review.out / "overdue-plan.json", first)
    assert first["active_interrupt"]["id"] == review.plan["id"]
    limit = first["runtime_settings"]["timeout_seconds"]
    elapsed = first["run"]["updated_at"] - first["run"]["started_at"]
    assert limit == 1 and elapsed > limit
    run_id = first["activity_runs"][0]["id"]
    review.stage("overdue_plan_waiting", elapsed=elapsed, limit=limit, run_id=run_id)

    review.submit()
    dataset = review.verify_dataset()
    second = conversation.wait_until(waiting, "dataset review on the same activity")
    record(review.out / "resumed-dataset.json", second)
    assert second["active_interrupt"]["id"] == dataset["id"]
    assert second["activity_runs"][0]["id"] == run_id
    assert len(review.posts) == 1
    store = SqliteActivityStore(conversation.checkpoint)
    records = store.list_tool_executions(conversation.thread)
    record(review.out / "tool-executions.json", records)
    assert all(item["run_id"] == run_id for item in records)
    calls = [item for item in records if item["tool_name"] == "dbrag-request_dataset_plan_review"]
    assert [item["status"] for item in calls[-2:]] == ["interrupted", "success"]
    assert calls[-1]["tool_call_id"] == calls[-2]["tool_call_id"]
    [active] = store.list_runs(conversation.thread)
    assert active.id == run_id and active.state == "waiting"
    assert all(item["schema_version"] == "tool-execution-v1" for item in records)
    review.stage("approval_and_extraction_tracked", tool_executions=len(records))


if __name__ == "__main__":
    run("review_deadline", exercise)
