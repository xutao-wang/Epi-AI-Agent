#!/usr/bin/env python3.12
"""Lose a genuine FastAPI 202 on the wire and observe recovery without another POST."""
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from urllib.parse import urlsplit

from review_continuity_smoke import record, run


@contextmanager
def drop_receipt(review):
    """Forward the local app unchanged except for closing one accepted resume connection."""
    upstream = urlsplit(review.conversation.url)
    assert upstream.hostname == "127.0.0.1"
    dropped = threading.Event()
    checking = threading.Event()
    release = threading.Event()
    statuses = []

    class Relay(BaseHTTPRequestHandler):
        def forward(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if dropped.is_set() and self.path == review.conversation.thread_path("/state"):
                # Keep the first state read in flight long enough to inspect the blocked UI.
                checking.set()
                release.wait(15)
            api = HTTPConnection(upstream.hostname, upstream.port, timeout=50)
            try:
                api.request(self.command, self.path, body=body, headers=dict(self.headers))
                response = api.getresponse()
                payload = response.read()
            finally:
                api.close()
            if self.command == "POST" and self.path == getattr(review, "path", None):
                statuses.append(response.status)
                record(review.out / "upstream-statuses.json", statuses)
                if statuses == [202]:
                    (review.out / "lost-receipt.json").write_bytes(payload)
                    dropped.set()
                    self.close_connection = True
                    return
            self.send_response_only(response.status)
            for header, value in response.getheaders():
                if header.lower() not in {"connection", "content-length", "transfer-encoding"}:
                    self.send_header(header, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = forward

    with ThreadingHTTPServer(("127.0.0.1", 0), Relay) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            review.page.goto(f"http://127.0.0.1:{server.server_port}")
            yield checking, release, statuses
        finally:
            release.set()
            server.shutdown()
            thread.join(timeout=2)


def exercise(review):
    from playwright.sync_api import expect

    page, conversation = review.page, review.conversation
    with drop_receipt(review) as (checking, release, statuses):
        review.open_plan()
        with page.expect_event("requestfailed", predicate=lambda request: request.url.endswith(review.path)) as lost:
            review.approve.click()
        assert lost.value.failure and statuses == [202]
        receipt = json.loads((review.out / "lost-receipt.json").read_text())
        assert receipt["thread_id"] == conversation.thread and receipt["interrupt_id"] == review.plan["id"]
        review.stage("accepted_response_lost", network_failure=lost.value.failure)
        assert checking.wait(12), "Browser did not reconcile the lost response with thread state"
        expect(review.approve).to_be_disabled()
        review.capture("checking")
        with page.expect_response(lambda r: r.url.endswith(conversation.thread_path("/state")) and r.ok) as recovered:
            release.set()
        state = recovered.value.json()
        record(review.out / "browser-reconciliation.json", state)
        assert state["thread_id"] == conversation.thread
        assert state["run"]["state"] == "running" or (state["active_interrupt"] or {}).get("id") != review.plan["id"]
        review.verify_dataset()
        assert statuses == [202], "FastAPI received a duplicate review submission"
        decision, = review.posts
        assert decision["action"] == "approve"
        review.stage("advanced_without_resubmitting")


if __name__ == "__main__":
    run("review_response_recovery", exercise)
