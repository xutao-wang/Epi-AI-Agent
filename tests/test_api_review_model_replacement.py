from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from api.auth import local_request_identity
from api.conversation_history import ConversationHistoryStore
from api.runtime import ReadOnlyCheckpointSnapshot, ReportAgentApiRuntime, graph_config
from api.server import create_app
from graph.conversation_events import append_conversation_event, build_user_event


RETIRED = "retired-model"
AVAILABLE = "gpt-5.4"
ALTERNATE = "gpt-6.1-terra"
ANSWER = {"action": "answer", "answer": "Use the baseline visit."}
CONFIG = graph_config("thread")


@pytest.fixture
def review(tmp_path: Path):
    database = tmp_path / "checkpoints.sqlite"
    history = ConversationHistoryStore(database)
    history.create("local-user", "thread", model_name=RETIRED)
    accepted = Event()
    proceed = Event()
    proceed.set()
    decisions = []

    def ask(state):
        decision = interrupt({
            "type": "agent_clarification",
            "question": "Which visit?",
            "reason": "",
            "options": [{"id": "a", "label": "Baseline"}, {"id": "b", "label": "Last"}],
        })
        accepted.set()
        if not proceed.wait(3):
            raise TimeoutError("test did not release review")
        decisions.append(decision)
        return {**state, "decision": decision}

    builder = StateGraph(dict)
    builder.add_node("tools", ask)
    builder.add_edge(START, "tools")
    builder.add_edge("tools", END)
    with SqliteSaver.from_conn_string(str(database)) as saver:
        graph = builder.compile(checkpointer=saver)
        graph.invoke(append_conversation_event(
            {"messages": [HumanMessage(content="Select variables")]},
            build_user_event(actor="user", user_turn_hash="turn", text="Select variables"),
        ), CONFIG)
        interrupt_id = graph.get_state(CONFIG).interrupts[0].id
        builds = []

        def build(settings, context):
            builds.append(settings.model_name)
            if settings.model_name == RETIRED:
                raise KeyError(settings.model_name)
            return builder.compile(checkpointer=saver)

        runtime = ReportAgentApiRuntime(
            graph_factory=build,
            default_runtime_settings={"model_name": AVAILABLE, "max_steps": 4, "timeout_seconds": 10},
            models=[AVAILABLE, ALTERNATE],
            runtime_root=tmp_path,
            history_store=history,
            checkpoint_path=database,
        )
        with TestClient(create_app(runtime)) as client:
            yield SimpleNamespace(
                client=client, runtime=runtime, history=history, graph=graph, saver=saver,
                builds=builds, decisions=decisions, accepted=accepted, proceed=proceed,
                interrupt_id=interrupt_id,
                url=f"/api/threads/thread/interrupts/{interrupt_id}/resume",
            )
        deadline = monotonic() + 3
        while runtime.active_run_count() and monotonic() < deadline:
            sleep(0.01)
        assert not runtime.active_run_count()


def assert_pending(review):
    assert review.history.get("local-user", "thread").model_name == RETIRED
    state = review.runtime.state(local_request_identity(), "thread")
    assert state.model_name == RETIRED and state.model_replacement_required
    assert state.active_interrupt.id == review.interrupt_id
    assert not review.decisions


def test_saved_snapshot_preserves_the_pending_review(review):
    snapshot = ReadOnlyCheckpointSnapshot.from_saved(review.saver.get_tuple(CONFIG))
    assert snapshot.interrupts[0].id == review.interrupt_id
    assert snapshot.values == review.graph.get_state(CONFIG).values


def test_retired_model_requires_explicit_choice_before_graph_build(review):
    response = review.client.post(review.url, json=ANSWER)
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "MODEL_REPLACEMENT_REQUIRED"
    assert "Choose" in detail["message"]
    assert "reload this tab" in detail["message"].lower()
    assert not review.builds
    assert_pending(review)


@pytest.mark.parametrize("name", [RETIRED, "unknown", " "])
def test_invalid_replacement_does_not_start_the_graph(review, name):
    response = review.client.post(review.url, json={**ANSWER, "model_name": name})
    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "MODEL_REPLACEMENT_INVALID", "message": f"Unsupported model: {name}",
    }
    assert not review.builds
    assert_pending(review)


def test_replacement_requires_owner_active_review_and_valid_decision(review):
    payload = {**ANSWER, "model_name": AVAILABLE}
    foreign = review.url.replace("/thread/", "/other/")
    stale = review.url.replace(review.interrupt_id, "old")
    assert review.client.post(foreign, json=payload).status_code == 404
    assert review.client.post(stale, json=payload).status_code == 409
    invalid = review.client.post(review.url, json={"action": "approve", "model_name": AVAILABLE})
    assert invalid.status_code == 422 and "Clarification" in invalid.text
    assert not review.builds
    assert_pending(review)


def test_rejected_message_cannot_replace_the_model_during_review(review):
    response = review.client.post("/api/threads/thread/messages", json={
        "text": "New message", "model_name": ALTERNATE,
    })
    assert response.status_code == 409
    assert_pending(review)


def test_available_model_remains_locked_and_legacy_decision_still_works(review):
    review.history.set_model("local-user", "thread", AVAILABLE)
    rejected = review.client.post(review.url, json={**ANSWER, "model_name": ALTERNATE})
    assert rejected.status_code == 422
    assert rejected.json()["detail"]["code"] == "MODEL_REPLACEMENT_INVALID"
    assert "locked" in rejected.json()["detail"]["message"]
    assert review.client.post(review.url, json=ANSWER).status_code == 202
    assert review.history.get("local-user", "thread").model_name == AVAILABLE
    assert review.builds == [AVAILABLE]


def test_decision_is_applied_once_without_model_settings_and_survives_reopen(review):
    payload = {**ANSWER, "model_name": ALTERNATE}
    accepted = review.client.post(review.url, json=payload)
    assert accepted.status_code == 202
    assert accepted.json() == {
        "thread_id": "thread", "interrupt_id": review.interrupt_id, "run_state": "running",
    }
    assert review.client.post(review.url, json=payload).status_code == 409
    assert review.builds == [ALTERNATE]
    assert review.decisions == [{**ANSWER, "_clarification_interrupt_id": review.interrupt_id}]
    assert review.history.get("local-user", "thread").model_name == ALTERNATE
    state = review.runtime.state(local_request_identity(), "thread")
    assert state.model_name == ALTERNATE and state.model_available
    assert state.runtime_settings_locked and not state.model_replacement_required
    assert state.active_interrupt is None
    assert state.review_submission_pending is False


def test_concurrent_replacements_cannot_start_another_run(review):
    review.proceed.clear()
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(review.client.post, review.url, json={**ANSWER, "model_name": AVAILABLE})
        try:
            assert review.accepted.wait(2)
            assert review.client.get("/api/threads/thread/state").json()["review_submission_pending"]
            duplicate = review.client.post(review.url, json={**ANSWER, "model_name": ALTERNATE})
            assert duplicate.status_code == 409
            assert review.builds == [AVAILABLE]
        finally:
            review.proceed.set()
        assert first.result().status_code == 202
    assert review.history.get("local-user", "thread").model_name == AVAILABLE
    assert len(review.decisions) == 1


def test_failed_persistence_does_not_install_a_replacement_graph(review, monkeypatch):
    monkeypatch.setattr(review.history, "set_model", lambda *_: False)
    assert review.client.post(review.url, json={**ANSWER, "model_name": AVAILABLE}).status_code == 404
    assert_pending(review)


def test_failed_reservation_rolls_back_model_and_allows_retry(review, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr("api.runtime.ApiGraphRunner.start_background_after_durable_resume", lambda *a, **kw: False)
        assert review.client.post(review.url, json={**ANSWER, "model_name": AVAILABLE}).status_code == 409
    assert_pending(review)
    assert review.client.post(review.url, json={**ANSWER, "model_name": ALTERNATE}).status_code == 202
    assert review.history.get("local-user", "thread").model_name == ALTERNATE
    assert review.builds == [AVAILABLE, ALTERNATE]


@pytest.mark.parametrize("saved_model", [RETIRED, AVAILABLE])
def test_review_build_blocks_delete_and_drain_and_defers_session_release(review, saved_model):
    review.history.set_model("local-user", "thread", saved_model)
    decision = {**ANSWER, "model_name": AVAILABLE} if saved_model == RETIRED else ANSWER
    building = Event()
    release = Event()
    original_factory = review.runtime.graph_factory

    def slow_build(settings, context):
        building.set()
        assert release.wait(3)
        return original_factory(settings, context)

    review.runtime.graph_factory = slow_build
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(review.client.post, review.url, json=decision)
        try:
            assert building.wait(2)
            assert pool.submit(review.runtime.active_run_count).result(timeout=1) == 1
            state = review.client.get("/api/threads/thread/state").json()
            assert state["active_interrupt"]["id"] == review.interrupt_id
            assert state["review_submission_pending"] is True
            assert review.client.delete("/api/conversations/thread").status_code == 409
            assert review.client.delete("/api/session").status_code == 204
            assert review.client.post(review.url, json={**ANSWER, "model_name": ALTERNATE}).status_code == 409
        finally:
            release.set()
        assert first.result().status_code == 202
    deadline = monotonic() + 2
    while review.runtime._threads and monotonic() < deadline:
        sleep(0.01)
    assert not review.runtime._threads
    assert review.runtime.state(local_request_identity(), "thread").model_name == AVAILABLE
    assert len(review.decisions) == 1


def test_other_session_cannot_rebind_replacement_while_reserving(review, monkeypatch):
    from dataclasses import replace
    from api.runtime import ApiGraphRunner

    reserving, release = Event(), Event()
    original = ApiGraphRunner.start_background_after_durable_resume

    def reserve(self, **kwargs):
        reserving.set()
        assert release.wait(3)
        return original(self, **kwargs)

    monkeypatch.setattr(ApiGraphRunner, "start_background_after_durable_resume", reserve)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(review.client.post, review.url, json={**ANSWER, "model_name": AVAILABLE})
        try:
            assert reserving.wait(2)
            other = replace(local_request_identity(), session_id="another-session")
            state = review.runtime.state(other, "thread", provider_api_key="other-key")
            assert state.active_interrupt.id == review.interrupt_id
            assert state.review_submission_pending
            assert review.builds == [AVAILABLE]
        finally:
            release.set()
        assert first.result().status_code == 202
    assert len(review.decisions) == 1


def test_resume_cannot_race_a_deletion_after_the_mutability_check(review, monkeypatch):
    deleting, release = Event(), Event()
    can_delete = review.runtime._assert_conversation_mutable

    def checked(*args, **kwargs):
        result = can_delete(*args, **kwargs)
        deleting.set()
        assert release.wait(3)
        return result

    monkeypatch.setattr(review.runtime, "_assert_conversation_mutable", checked)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(review.client.delete, "/api/conversations/thread")
        try:
            assert deleting.wait(2)
            assert not review.client.get("/api/threads/thread/state").json()["review_submission_pending"]
            assert review.client.post(review.url, json={**ANSWER, "model_name": AVAILABLE}).status_code == 409
        finally:
            release.set()
        assert first.result().status_code == 204
    assert not review.decisions
    assert review.history.get("local-user", "thread") is None


@pytest.mark.parametrize("failure", ["get_state", "launch"])
def test_model_survives_failure_after_review_is_checkpointed(review, monkeypatch, failure):
    if failure == "get_state":
        factory = review.runtime.graph_factory

        def build(settings, context):
            graph = factory(settings, context)
            get_state = graph.get_state

            def read(*args, **kwargs):
                if review.decisions:
                    raise RuntimeError("after checkpoint")
                return get_state(*args, **kwargs)

            monkeypatch.setattr(graph, "get_state", read)
            return graph

        monkeypatch.setattr(review.runtime, "graph_factory", build)
    else:
        start = Thread.start

        def launch(thread):
            if getattr(thread._target, "__name__", "") == "_run_reserved":
                raise RuntimeError("after checkpoint")
            return start(thread)

        monkeypatch.setattr(Thread, "start", launch)

    with pytest.raises(RuntimeError, match="after checkpoint"):
        review.runtime.resume_interrupt(
            local_request_identity(), "thread", review.interrupt_id, ANSWER, model_name=AVAILABLE,
        )
    monkeypatch.undo()
    assert review.graph.get_state(CONFIG).values["decision"]["answer"] == ANSWER["answer"]
    assert review.history.get("local-user", "thread").model_name == AVAILABLE
    state = review.runtime.state(local_request_identity(), "thread")
    assert state.model_available and state.model_name == AVAILABLE
    assert not state.review_submission_pending and not review.runtime.active_run_count()
    assert state.active_interrupt is None
    assert review.client.post(review.url, json=ANSWER).status_code == 409
    assert len(review.decisions) == 1


def test_model_rolls_back_when_run_fails_before_review_is_consumed(review, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("before checkpoint")

    monkeypatch.setattr("api.runtime.ApiGraphRunner._invoke", fail)
    with pytest.raises(RuntimeError, match="before checkpoint"):
        review.runtime.resume_interrupt(
            local_request_identity(), "thread", review.interrupt_id, ANSWER, model_name=AVAILABLE,
        )
    assert_pending(review)
    assert not review.runtime.state(local_request_identity(), "thread").review_submission_pending
