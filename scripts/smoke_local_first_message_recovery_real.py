#!/usr/bin/env python3.12
"""One real native browser smoke for first-message recovery under concurrent reads."""
from __future__ import annotations

from pathlib import Path
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import local_run_reliability_smoke as smoke

QUESTION = "For an epidemiology demo, reply exactly FIRST-MESSAGE-OK."
MARKER = "FIRST-MESSAGE-OK"


def verify_messages(messages):
    durable = [item.model_dump(mode="json") if hasattr(item, "model_dump") else item for item in messages]
    assert len(durable) == 2, "Expected one durable Human message and its assistant reply"
    assert durable[0]["type"] == "human" and durable[0]["content"] == QUESTION, "The first Human message was changed or lost"
    content = durable[1]["content"]
    if isinstance(content, list):
        content = "".join(part if isinstance(part, str) else part.get("text", "") for part in content)
    assert durable[1]["type"] == "ai" and content.strip() == MARKER, "Assistant did not durably answer the first Human message"


class StateReaders:
    def __init__(self, run):
        self.run = run
        self.threads = []
        self.records = []
        self.stop = threading.Event()

    def start(self, thread_id):
        assert not self.threads, "State readers already started"
        for index in range(4):
            thread = threading.Thread(target=self.read, args=(thread_id, index), daemon=True)
            self.threads.append(thread)
            thread.start()

    def read(self, thread_id, index):
        import requests

        with requests.Session() as session:
            for sequence in range(32):
                if (sequence and self.stop.is_set()) or time.monotonic() >= self.run.deadline:
                    break
                record = {"reader": index, "sequence": sequence, "started_at": time.time()}
                try:
                    reply = session.get(f"{self.run.url}/api/threads/{thread_id}/state", timeout=self.run.remaining(2))
                    record["finished_at"] = time.time()
                    record.update(status=reply.status_code, body=reply.json())
                except (requests.RequestException, TimeoutError) as error:
                    record.update(error_type=type(error).__name__, error=str(error))
                record.setdefault("finished_at", time.time())
                self.records.append(record)
                if self.stop.wait(0.025):
                    break

    def finish(self):
        self.stop.set()
        deadline = time.monotonic() + 2.5
        for thread in self.threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))
        assert not any(thread.is_alive() for thread in self.threads), "A state reader did not finish"


def browser_flow(run, page):
    from playwright.sync_api import expect

    readers = StateReaders(run)
    post_started = post_finished = None
    try:
        posts, timing = run.send(page, QUESTION, on_created=readers.start)
        post_started, post_finished, _ = smoke.network_interval(timing)
    finally:
        try:
            readers.finish()
        finally:
            run.save("concurrent-state-reads.json", {
                "observations": readers.records,
                "post_started": post_started,
                "post_finished": post_finished,
            })

    overlap = smoke.verify_reads(readers.records, post_started, post_finished)
    while True:
        state = run.state()
        phase = state["run"]["state"]
        assert phase not in {"error", "timeout", "cancelled", "interrupted"} and not state.get("active_interrupt"), state["run"]
        if phase == "done":
            break
        page.wait_for_timeout(200)

    values = smoke.checkpoint_values(run.checkpoint("completed-checkpoint.json"))
    verify_messages(values["messages"])
    assert [(entry["role"], entry["text"].strip()) for entry in state["conversation"]] == [
        ("user", QUESTION), ("assistant", MARKER),
    ], "State conversation did not contain the exact first turn"
    usage = smoke.verify_usage(state)
    user = page.locator(".message-bounded.message-user")
    assistant = page.locator(smoke.ASSISTANT)
    expect(user).to_have_count(1, timeout=run.timeout())
    expect(user).to_contain_text(QUESTION, timeout=run.timeout())
    expect(assistant).to_have_count(1, timeout=run.timeout())
    expect(assistant.locator(".message-body")).to_have_text(MARKER, timeout=run.timeout())
    assert len(posts) == 1, "Browser retried the first message"
    return {"agent_usage": usage, "concurrent_reads": len(readers.records), "overlapping_reads": overlap}


if __name__ == "__main__":
    raise SystemExit(smoke.main("first-message recovery", browser_flow))
