"""Native approval receipts must not wait for a post-acceptance checkpoint read."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage
from langgraph.graph import START

from api.activity_store import SqliteActivityStore
from api.runtime import StaleInterruptError, ThreadAlreadyRunningError, _initial_graph_state
from api.server import create_app
from utils.attachment_artifacts import AttachmentLimits
from utils.review_interrupts import InvalidInterruptDecisionError
from test_local_first_message_recovery import boundary


class ResumeProbe:
    attachment_limits = AttachmentLimits()

    def __init__(self, error=None):
        self.error = error
        self.accepted = []
        self.state_reads = 0

    def authorize_thread(self, identity, thread_id):
        assert identity.owner_user_id == "local-user"

    def resume_interrupt(self, identity, thread_id, interrupt_id, payload, **kwargs):
        if self.error is not None:
            raise self.error
        self.accepted.append((thread_id, interrupt_id, payload))

    def state(self, *args, **kwargs):
        self.state_reads += 1
        raise RuntimeError("Post-acceptance checkpoint read must not be part of the receipt")


def client_for(probe):
    return TestClient(create_app(probe, provider_api_key="unit-offline"), raise_server_exceptions=False)


@pytest.mark.parametrize("payload", [
    {"action": "approve"},
    {"action": "revise", "feedback": "Use adults only", "selected_column_keys": ["age"]},
    {"action": "answer", "answer": "Use cohort A"},
    {"action": "cancel"},
    {"action": "continue"},
])
def test_accepted_resume_returns_only_matching_receipt_without_reading_state(payload):
    probe = ResumeProbe()
    response = client_for(probe).post("/api/threads/thread-1/interrupts/review-1/resume", json=payload)
    assert response.status_code == 202, response.text
    assert response.json() == {"thread_id": "thread-1", "interrupt_id": "review-1", "run_state": "running"}
    assert probe.accepted == [("thread-1", "review-1", payload)]
    assert probe.state_reads == 0
    assert len(response.content) < 4096


@pytest.mark.parametrize("error,status", [
    (KeyError("thread-1"),404),
    (ThreadAlreadyRunningError("thread-1"),409),
    (StaleInterruptError("review-1"),409),
    (InvalidInterruptDecisionError("Invalid review decision"),422),
])
def test_resume_error_mappings_do_not_acknowledge_rejected_work(error,status):
    probe = ResumeProbe(error)
    response = client_for(probe).post("/api/threads/thread-1/interrupts/review-1/resume", json={"action":"approve"})
    assert response.status_code == status
    assert probe.accepted == []
    assert probe.state_reads == 0


def test_routine_state_does_not_read_tool_history_but_preserves_durable_records(boundary, tmp_path, monkeypatch):
    b = boundary
    b.graph.update_state(b.config, _initial_graph_state(b.thread_id, HumanMessage(content="Accepted request")), as_node=START)
    b.graph.invoke(None, b.config)
    activity = SqliteActivityStore(tmp_path / "activity.sqlite3")
    activity.start_run(b.thread_id, "user-event")
    activity.tool_execution(b.thread_id, {"execution_id":"execution-1", "status":"completed", "tool_name":"analysis-run_custom_python"})
    read = activity.list_tool_executions
    original = read(b.thread_id)
    reads = []
    def record_read(thread_id):
        reads.append(thread_id)
        return read(thread_id)
    monkeypatch.setattr(activity,"list_tool_executions",record_read)
    b.runtime.activity_store = activity
    state = b.runtime.state(b.identity,b.thread_id,provider_api_key="unit-offline")
    assert reads == []
    assert state.tool_executions == []
    assert state.tool_tracking_version is None
    assert read(b.thread_id) == original
