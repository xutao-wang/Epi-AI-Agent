#!/usr/bin/env python3.12
"""One real native browser smoke for the lightweight analysis approval receipt."""
from __future__ import annotations

import ast
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import local_run_reliability_smoke as smoke

CODE = "print(sum(range(1,11)))"
RUN_TOOL = "analysis-run_custom_python"
REVIEW_TOOL = "analysis-request_result_review"
QUESTION = (
    f"For a standalone runtime demonstration, call {RUN_TOOL} with exactly "
    f"`{CODE}` as the Python code. This computes the sum of the integers 1 through 10. "
    "Omit all dataset metadata because this calculation uses no participant records, "
    f"attachments, study, database or dataframe. Then call {REVIEW_TOOL} for that exact "
    "analysis run and pause for my approval. Do not search a study, retrieve data, "
    "make a figure, request dataset review, or answer from mental arithmetic."
)


def verify_analysis(content, view):
    assert content["method"] == view["method"] == "custom_python", "Review was not a custom Python execution"
    assert content.get("dataset") is view.get("dataset") is None, "Standalone analysis unexpectedly used a dataset"
    source = content["specification"]["code"]
    assert ast.dump(ast.parse(source)) == ast.dump(ast.parse(CODE)), "Unexpected durable Python code"
    assert view["specification"]["code"] == source, "Review displayed different Python code"
    assert content["output_text"].strip() == view["output_text"].strip() == "55", "Expected standalone output 55"
    assert content["runtime"]["execution_mode"] == view["runtime"]["execution_mode"] == "guarded_local"
    assert content["runtime"]["language"] == view["runtime"]["language"] == "Python"


def reviewed_artifact(values, identity):
    from epi_agent.artifacts import StateArtifactStore
    from epi_agent.protocol import ArtifactRef

    assert identity["kind"] == "analysis_run"
    reference = ArtifactRef(id=identity["id"], kind=identity["kind"], version=identity["version"])
    return StateArtifactStore.from_state(values).require(reference)


def verify_post_approval_state(state, accepted_interrupt_id):
    assert state.get("tool_executions", []) == [], "Routine state serialized tool execution evidence"
    phase = state["run"]["state"]
    assert phase not in {"error", "timeout", "cancelled", "interrupted"}, state["run"]
    interrupt = state.get("active_interrupt")
    assert not interrupt or (phase == "running" and interrupt["id"] == accepted_interrupt_id), (
        "Unexpected review after approval"
    )
    return phase


def browser_flow(run, page):
    from playwright.sync_api import expect

    run.send(page, QUESTION)
    while True:
        state = run.state()
        assert state.get("tool_executions", []) == [], "Routine state serialized tool execution evidence"
        phase = state["run"]["state"]
        assert phase not in {"error", "timeout", "cancelled", "done"}, state["run"]
        interrupt = state.get("active_interrupt")
        if interrupt:
            assert interrupt["type"] == "analysis_result_review", interrupt["type"]
            break
        page.wait_for_timeout(200)

    identity = interrupt["artifact"]
    run.save("review-state.json", state)
    run.save("analysis-review.json", interrupt)
    values = smoke.checkpoint_values(run.checkpoint("review-checkpoint.json"))
    artifact = reviewed_artifact(values, identity)
    assert artifact.status == "pending_review"
    verify_analysis(artifact.content, interrupt["view"])
    calls = [call for message in values["messages"] for call in getattr(message, "tool_calls", ())]
    assert any(call["name"] == RUN_TOOL for call in calls), "Durable checkpoint lacks the Python tool call"
    assert any(
        call["name"] == REVIEW_TOOL
        and call["args"].get("analysis_run_id") == identity["id"]
        and call["args"].get("analysis_run_version") == identity["version"]
        for call in calls
    ), "Durable checkpoint lacks the tool call for the reviewed artifact version"
    usage = smoke.verify_usage(state)
    buttons = page.get_by_role("button", name="Approve Results", exact=True)
    expect(buttons).to_be_enabled(timeout=run.timeout())
    expect(page.locator("figure").filter(has_text="Python output").locator("code")).to_have_text(
        "55", timeout=run.timeout(),
    )
    run.capture_page(page, "analysis-review")

    endpoint = f"{run.url}/api/threads/{run.thread_id}/interrupts/{interrupt['id']}/resume"
    is_approval = lambda request: request.method == "POST" and request.url == endpoint
    requests = []
    finished = {}

    def sent(request):
        if is_approval(request):
            requests.append(request)

    def completed(request):
        if is_approval(request):
            finished["at"] = time.monotonic()

    page.on("request", sent)
    page.on("requestfinished", completed)
    with page.expect_request_finished(is_approval, timeout=run.timeout()) as accepted:
        buttons.click(timeout=run.timeout())
    request = accepted.value
    response = request.response()
    body = response.body()
    timing = request.timing
    run.save("approval-response.json", {
        "status": response.status, "request_body": request.post_data_json, "body": body.decode(errors="replace"),
        "response_bytes": len(body), "browser_network_timing": timing,
    })
    _, _, elapsed = smoke.network_interval(timing)
    receipt = smoke.verify_receipt(response.status, body, elapsed, run.thread_id, interrupt["id"])
    navigation_timeout = min(run.timeout(), max(1, int(1000 * (finished["at"] + 2 - time.monotonic()))))
    expect(page.get_by_role("button", name="New conversation", exact=True)).to_be_enabled(timeout=navigation_timeout)
    expect(buttons).not_to_be_visible(timeout=min(run.timeout(), 2000))
    run.capture_page(page, "approval-accepted")

    while True:
        state = run.state()
        if verify_post_approval_state(state, interrupt["id"]) == "done":
            break
        page.wait_for_timeout(200)
    run.save("completed-state.json", state)
    values = smoke.checkpoint_values(run.checkpoint("completed-checkpoint.json"))
    approved = reviewed_artifact(values, identity)
    assert approved.status == "active" and approved.content["output_text"].strip() == "55"
    assert any(
        transition.get("actor") == REVIEW_TOOL and transition.get("decision") == "approve"
        and transition.get("to_status") == "active"
        for transition in approved.provenance.get("status_transitions", [])
    ), "Approval was not durably recorded for the reviewed artifact"
    expect(page.get_by_label(smoke.QUESTION_LABEL, exact=True)).to_be_enabled(timeout=run.timeout())
    assert len(requests) == 1, "Browser retried approval"
    return {"approval_receipt": receipt, "agent_usage": usage, "reviewed_artifact": identity, "output": 55}


if __name__ == "__main__":
    raise SystemExit(smoke.main("analysis approval receipt", browser_flow))
