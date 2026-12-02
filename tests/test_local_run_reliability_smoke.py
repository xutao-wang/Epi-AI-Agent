import json
import sys
import time

import pytest

from scripts import local_run_reliability_smoke as smoke


def test_watchdog_preserves_timeout_and_refuses_to_reuse_attempt(tmp_path):
    evidence = tmp_path / "attempt"
    command = [sys.executable, "-c", "import time; time.sleep(10)"]
    assert smoke.supervise(command, evidence, "unit-test", seconds=0.1) == 124
    assert json.loads((evidence / "watchdog-timeout.json").read_text())["status"] == "TIMEOUT"
    with pytest.raises(FileExistsError):
        smoke.supervise(command, evidence, "unit-test", seconds=0.1)


def test_approval_receipt_requires_exact_ids_small_body_and_fast_response():
    receipt = b'{"thread_id":"thread","interrupt_id":"review","run_state":"running"}'
    assert smoke.verify_receipt(202, receipt, 0.5, "thread", "review")["status"] == 202
    for status, body, elapsed, interrupt in [
        (200, receipt, 0.5, "review"),
        (202, receipt.ljust(4096), 0.5, "review"),
        (202, receipt, 2.1, "review"),
        (202, receipt, 0.5, "another-review"),
    ]:
        with pytest.raises(AssertionError):
            smoke.verify_receipt(status, body, elapsed, "thread", interrupt)


def test_readers_must_exercise_post_window_without_unsolicited_reply():
    observations = [
        {"reader": index, "started_at": 1, "finished_at": 2, "status": 200,
         "body": {"conversation": []}}
        for index in range(4)
    ]
    assert smoke.verify_reads(observations, 1.5, 2.5) == 4
    with pytest.raises(AssertionError):
        smoke.verify_reads(observations, 3, 4)
    observations[0]["body"]["conversation"] = [{"role": "assistant"}]
    with pytest.raises(AssertionError):
        smoke.verify_reads(observations, 1.5, 2.5)


def test_durable_first_reply_must_follow_exact_human_question():
    from scripts import smoke_local_first_message_recovery_real as first

    records = [{"type": "human", "content": first.QUESTION},
               {"type": "ai", "content": [{"type": "text", "text": first.MARKER}]}]
    first.verify_messages(records)
    with pytest.raises(AssertionError):
        first.verify_messages(list(reversed(records)))


def test_reviewed_artifact_requires_local_runtime_and_exact_calculation():
    from scripts import smoke_local_approval_receipt_real as approval

    run = {
        "method": "custom_python", "dataset": None,
        "specification": {"code": "print(sum(range(1, 11)))"}, "output_text": "55\n",
        "runtime": {"execution_mode": "guarded_local", "language": "Python"},
    }
    approval.verify_analysis(run, run)
    with pytest.raises(AssertionError):
        approval.verify_analysis(run, {**run, "output_text": "56"})
    wrong = {**run, "specification": {"code": "print(55)"}}
    with pytest.raises(AssertionError):
        approval.verify_analysis(wrong, wrong)


def test_watchdog_cleans_up_detached_child_process(tmp_path, monkeypatch):
    evidence = tmp_path / "attempt"
    reached_after_deadline = tmp_path / "descendant-survived"
    command = [
        sys.executable, "-c",
        "import os, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import sys, time; from pathlib import Path; time.sleep(0.8); Path(sys.argv[1]).touch()', "
        "sys.argv[1]], start_new_session=True); "
        "print(f'{child.pid} {os.getpid()} {child.pid}', flush=True); time.sleep(10)",
        str(reached_after_deadline),
    ]
    # The local sandbox blocks ps. Read the actual subprocess identities from
    # the worker to exercise group cleanup with the same process-table format.
    monkeypatch.setattr(smoke.subprocess, "check_output", lambda *args, **kwargs: (evidence / "worker.log").read_text())
    assert smoke.supervise(command, evidence, "unit-test", seconds=0.5) == 124
    time.sleep(0.5)
    assert not reached_after_deadline.exists()


def test_playwright_timing_converts_epoch_milliseconds_to_reader_clock_seconds():
    timing = {"startTime": 1_700_000_000_100, "responseEnd": 250}
    started, finished, elapsed = smoke.network_interval(timing)
    assert (started, finished, elapsed) == pytest.approx(
        (1_700_000_000.1, 1_700_000_000.35, 0.25), rel=0, abs=0.000001,
    )
    with pytest.raises(AssertionError):
        smoke.network_interval({**timing, "responseEnd": -1})


def test_approval_polls_allow_only_the_same_running_interrupt():
    from scripts import smoke_local_approval_receipt_real as approval

    assert approval.verify_post_approval_state(
        {"run": {"state": "running"}, "active_interrupt": {"id": "accepted"}}, "accepted",
    ) == "running"
    assert approval.verify_post_approval_state(
        {"run": {"state": "done"}, "active_interrupt": None}, "accepted",
    ) == "done"
    for phase, interrupt in [("running", "other"), ("done", "accepted")]:
        with pytest.raises(AssertionError):
            approval.verify_post_approval_state(
                {"run": {"state": phase}, "active_interrupt": {"id": interrupt}}, "accepted",
            )
