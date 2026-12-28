from time import monotonic
from unittest.mock import Mock

import boto3
import pytest


def test_sdk_reorders_and_meters(monkeypatch):
    from db_rag.bedrock_rerank import BedrockReranker, MODEL_ID, PRICE_USD
    client = Mock()
    client.rerank.return_value = {"results": [{"index": 1, "relevanceScore": 0.1},
                                              {"index": 0, "relevanceScore": 0.9}]}
    factory = Mock(return_value=client)
    monkeypatch.setattr(boto3, "client", factory)
    tracker, ledger = Mock(), Mock()
    scorer = BedrockReranker(tracker=tracker, ledger=ledger)
    assert scorer.score("age", ["age", "site"], deadline=monotonic()+5) == [0.9, 0.1]
    config = factory.call_args.kwargs["config"]
    assert config.retries["total_max_attempts"] == 1
    assert config.signature_version == "v4"
    ledger.reserve.assert_called_once_with(tracker.owner_user_id, MODEL_ID, PRICE_USD)
    tracker.finish.assert_called_once_with(tracker.start.return_value, PRICE_USD)


@pytest.mark.parametrize("mode", ["budget", "deadline", "long_query", "unknown"])
def test_fallback(mode):
    from db_rag.bedrock_rerank import BedrockReranker
    tracker, ledger, dispatch = Mock(), Mock(), Mock(side_effect=RuntimeError())
    if mode == "budget":
        ledger.reserve.side_effect = RuntimeError()
    scorer = BedrockReranker(tracker=tracker, ledger=ledger, dispatch=dispatch)
    query = "é"*113 if mode == "long_query" else "age"
    deadline = monotonic() + (-1 if mode == "deadline" else 5)
    assert scorer.score(query, ["age", "site"], deadline=deadline) is None
    if mode == "unknown":
        tracker.finish.assert_called_once_with(tracker.start.return_value, None)
        ledger.settle.assert_not_called()
    else:
        dispatch.assert_not_called()
        tracker.start.assert_not_called()


@pytest.mark.parametrize("rows", [
    [(1, 0.1), (0, 0.9)],
    [(0, None), (0, 0.1)],
    [(True, 0.1), (0, 0.9)],
    [(2, 0.1), (0, 0.9)],
    [(0, 0.1)],
    [(0, 0.1), (1, float("nan"))],
])
def test_local_sdk_contract(rows, monkeypatch):
    from botocore.session import Session
    from botocore.validate import validate_parameters
    from db_rag.bedrock_rerank import BedrockReranker, PRICE_USD

    shape = Session().get_service_model("bedrock-agent-runtime").operation_model("Rerank").input_shape

    def rerank(**params):
        validate_parameters(params, shape)
        return {"results": [{"index": index, "relevanceScore": score} for index, score in rows]}

    client = Mock()
    client.rerank.side_effect = rerank
    monkeypatch.setattr(boto3, "client", Mock(return_value=client))
    tracker = Mock()
    result = BedrockReranker(tracker=tracker, ledger=None).score(
        "age", ["age", "site"], deadline=monotonic()+5)
    valid = type(rows[0][0]) is int and rows == [(1, 0.1), (0, 0.9)]
    assert result == ([0.9, 0.1] if valid else None)
    tracker.finish.assert_called_once_with(tracker.start.return_value, PRICE_USD if valid else None)
    client.close.assert_called_once_with()


@pytest.mark.parametrize("failure", [None, RuntimeError()])
def test_tracking_required(failure):
    from db_rag.bedrock_rerank import BedrockReranker
    tracker, ledger, dispatch = Mock(), Mock(), Mock()
    tracker.start.return_value = None
    tracker.start.side_effect = failure
    scorer = BedrockReranker(tracker=tracker, ledger=ledger, dispatch=dispatch)
    assert scorer.score("age", ["age", "site"], deadline=monotonic()+2) is None
    dispatch.assert_not_called()
    ledger.settle.assert_called_once_with(ledger.reserve.return_value, 0)


def test_blocked_sdk_setup_cannot_send_late(monkeypatch):
    from threading import Event
    from db_rag.bedrock_rerank import BedrockReranker
    release, closed = Event(), Event()
    client = Mock()
    client.close.side_effect = closed.set

    def factory(*args, **kwargs):
        release.wait(1)
        return client

    monkeypatch.setattr(boto3, "client", factory)
    tracker = Mock()
    finished = Event()
    tracker.finish.side_effect = lambda *args: finished.set()
    start = monotonic()
    try:
        assert BedrockReranker(tracker=tracker, ledger=None).score(
            "age", ["age", "site"], deadline=start+0.1) is None
        assert monotonic()-start < 0.7
    finally:
        release.set()
    assert closed.wait(1) and finished.wait(1)
    client.rerank.assert_not_called()
    tracker.finish.assert_called_once_with(tracker.start.return_value, None)


def test_uvicorn_emits_sanitized_rerank_events():
    import json
    import subprocess
    import sys

    # Isolate Uvicorn's process-wide logging configuration.
    result = subprocess.run([sys.executable, "-c", """
import uvicorn
from time import monotonic
from unittest.mock import Mock
from db_rag.bedrock_rerank import BedrockReranker
uvicorn.Config("api.app:app", log_level="info")
scorer = BedrockReranker(tracker=Mock(), ledger=None, dispatch=Mock(return_value=[0.2, 0.9]))
for deadline in [monotonic()+5, monotonic()-1]:
    scorer.score("private-query", ["first-description", "second-description"], deadline=deadline)
"""], capture_output=True, text=True, check=True, timeout=15)
    lines = [line for line in result.stderr.splitlines() if "bedrock_rerank" in line]
    assert len(lines) == 2
    events = [json.loads(line[line.index("{"):]) for line in lines]
    assert [e["fallback_reason"] for e in events] == [None, "deadline"]
    assert all(e["candidate_count"] == 2 for e in events)
    assert "private-query" not in result.stderr and "description" not in result.stderr


@pytest.mark.parametrize("phase", ["reserve", "start", "finish", "settle"])
def test_slow_accounting_does_not_block_search_or_create_phantom_calls(tmp_path, phase):
    from threading import Event
    from db_rag.bedrock_rerank import BedrockReranker
    from utils.ai_budget import BudgetLedger
    from utils.conversation_cost import ConversationCostStore

    release, done = Event(), Event()
    store = ConversationCostStore(tmp_path / "costs.sqlite")
    budget = BudgetLedger(tmp_path / "budget.sqlite", daily_limit_usd="0.1")
    tracker, ledger = Mock(wraps=store.tracker("user", "thread")), Mock(wraps=budget)
    tracker.owner_user_id = "user"

    def delay(name, fn):
        def run(*args):
            if phase == name:
                release.wait(1.5)
            result = fn(*args)
            if name == "settle":
                done.set()
            return result
        return run

    for name in ("start", "finish"):
        getattr(tracker, name).side_effect = delay(name, getattr(store.tracker("user", "thread"), name))
    for name in ("reserve", "settle"):
        getattr(ledger, name).side_effect = delay(name, getattr(budget, name))
    dispatch = Mock(return_value=[0.2, 0.9])
    scorer = BedrockReranker(tracker=tracker, ledger=ledger, dispatch=dispatch)
    started = monotonic()
    try:
        assert scorer.score("age", ["age", "site"], deadline=started+0.15) is None
        assert monotonic()-started < 0.8
    finally:
        release.set()
    assert done.wait(1)
    dispatched = int(phase in ("finish", "settle"))
    assert dispatch.call_count == dispatched
    assert store.summary("user", "thread")["tracked_calls"] == dispatched
    assert float(budget.spent_today()) == dispatched * 0.002


def test_cancel_is_limited_to_own_undispatched_pending_search(tmp_path):
    from db_rag.bedrock_rerank import MODEL_ID, PRICE_USD
    from utils.conversation_cost import ConversationCostStore

    store = ConversationCostStore(tmp_path / "costs.sqlite")
    tracker = store.tracker("user", "thread")
    identifier = tracker.start("search", MODEL_ID)
    store.tracker("other", "thread").cancel_pending_search(identifier)
    store.tracker("user", "other").cancel_pending_search(identifier)
    assert store.summary("user", "thread")["pending_calls"] == 1
    tracker.finish(identifier, PRICE_USD)
    tracker.cancel_pending_search(identifier)
    assert store.summary("user", "thread")["search_cost_usd"] == float(PRICE_USD)


def test_native_reranking_with_cost_recording_disabled_still_validates_scores():
    from db_rag.bedrock_rerank import BedrockReranker
    dispatch = Mock(side_effect=[[0.1, 0.9], [1.4, 0.8], TimeoutError()])
    scorer = BedrockReranker(tracker=None, ledger=None, dispatch=dispatch)
    for expected in ([0.1, 0.9], None, None):
        assert scorer.score("age", ["age", "site"], deadline=monotonic()+5) == expected
    assert dispatch.call_count == 3
