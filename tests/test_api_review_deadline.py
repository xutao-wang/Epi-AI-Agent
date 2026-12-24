from types import SimpleNamespace
import time

import pytest

from api.runtime import ApiGraphRunner


class _FakeGraph:
    def __init__(
        self,
        snapshots: list[SimpleNamespace],
        *,
        invoke_exception: Exception | None = None,
    ) -> None:
        self._snapshots = list(snapshots)
        self._invoke_exception = invoke_exception
        self.invoke_calls: list[tuple[dict, dict]] = []

    def invoke(self, payload: dict, config: dict) -> None:
        self.invoke_calls.append((payload, config))
        if self._invoke_exception is not None:
            raise self._invoke_exception

    def get_state(
        self,
        config: dict,
        *,
        subgraphs: bool = False,
    ) -> SimpleNamespace | None:
        if not self._snapshots:
            return None
        return self._snapshots.pop(0)


@pytest.mark.parametrize("next_nodes", [(), ("model",)])
def test_runner_preserves_timeout_without_a_review(monkeypatch, next_nodes):
    graph = _FakeGraph([SimpleNamespace(next=next_nodes, interrupts=[])])
    clock = SimpleNamespace(monotonic=lambda: len(graph.invoke_calls), time=time.time)
    monkeypatch.setattr("api.runtime.time", clock)
    status = ApiGraphRunner(graph).run_until_blocked(
        thread_id="thread-1", initial_payload={}, max_steps=4, timeout_seconds=1,
    )
    assert status["state"] == "timeout" and status["error_code"] == "WORKFLOW_TIMEOUT"
    assert len(graph.invoke_calls) == 1


def test_runner_checks_durable_review_before_timing_out_a_background_step(monkeypatch):
    graph = _FakeGraph([
        SimpleNamespace(next=("model",), interrupts=[]),
        SimpleNamespace(next=("tools",), interrupts=[object()]),
    ])
    clock = SimpleNamespace(monotonic=lambda: len(graph.invoke_calls) * 2, time=time.time)
    monkeypatch.setattr("api.runtime.time", clock)
    status = ApiGraphRunner(graph).run_until_blocked(
        thread_id="thread-1", initial_payload=None, max_steps=4, timeout_seconds=1,
    )
    assert status["state"] == "interrupted" and status["error_code"] is None
    assert len(graph.invoke_calls) == 1


def test_expired_background_run_still_recognizes_an_already_saved_review():
    graph = _FakeGraph([SimpleNamespace(next=("tools",), interrupts=[object()])])
    status = ApiGraphRunner(graph).run_until_blocked(
        thread_id="thread-1", initial_payload=None, max_steps=4, timeout_seconds=0,
    )
    assert status["state"] == "interrupted" and not graph.invoke_calls
