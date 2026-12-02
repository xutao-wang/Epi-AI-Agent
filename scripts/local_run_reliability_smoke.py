"""Shared lifecycle for the native, once-only real browser reliability smokes."""
from __future__ import annotations

import argparse
from contextlib import suppress
import json
import math
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
MODEL = "bedrock:openai.gpt-5.6-terra"
QUESTION_LABEL = "Ask a question about your dataset!"
ASSISTANT = ".message-bounded.message-assistant"
WATCHDOG_SECONDS = 288


def save(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(
            value, indent=2,
            default=lambda item: item.model_dump(mode="json") if hasattr(item, "model_dump") else repr(item),
        ) + "\n",
    )
    temporary.replace(path)


def process_groups(root_pid):
    """Include detached Chrome and LocalPythonRuntime process groups."""
    table = subprocess.check_output(
        ["ps", "-axo", "pid=,ppid=,pgid="], text=True, timeout=1,
        stderr=subprocess.DEVNULL,
    )
    children = {}
    for line in table.splitlines():
        pid, parent, group = map(int, line.split())
        children.setdefault(parent, []).append((pid, group))
    groups = {root_pid}
    pending = [root_pid]
    while pending:
        for child, group in children.get(pending.pop(), ()):
            if group > 1 and group != os.getpgrp():
                groups.add(group)
            pending.append(child)
    return groups


def supervise(command, artifacts, case, *, seconds=WATCHDOG_SECONDS):
    started = time.monotonic()
    artifacts.mkdir(mode=0o700, parents=True)
    save(artifacts / "started.json", {"case": case, "model": MODEL, "watchdog_seconds": seconds})
    with (artifacts / "worker.log").open("w") as log:
        try:
            worker = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError:
            (artifacts / "launch-error.txt").write_text(traceback.format_exc())
            raise
        try:
            return worker.wait(timeout=max(0, seconds - (time.monotonic() - started)))
        except subprocess.TimeoutExpired:
            save(artifacts / "watchdog-timeout.json", {"status": "TIMEOUT", "case": case, "limit_seconds": seconds})
            return 124
        finally:
            groups = {worker.pid}
            if worker.poll() is None:
                try:
                    groups = process_groups(worker.pid)
                except (OSError, ValueError, subprocess.SubprocessError):
                    (artifacts / "cleanup-error.txt").write_text(traceback.format_exc())
            for group in groups:
                with suppress(ProcessLookupError):
                    os.killpg(group, signal.SIGTERM)
            with suppress(subprocess.TimeoutExpired):
                worker.wait(timeout=3)
            for group in groups:
                with suppress(ProcessLookupError):
                    os.killpg(group, signal.SIGKILL)
            with suppress(subprocess.TimeoutExpired):
                worker.wait(timeout=1)


def network_interval(timing):
    """Convert Playwright's epoch start and relative end from milliseconds."""
    start = timing["startTime"]
    duration = timing["responseEnd"]
    assert math.isfinite(start) and start > 0, "Missing browser request start time"
    assert math.isfinite(duration) and duration >= 0, "Browser request did not finish"
    return start / 1000, (start + duration) / 1000, duration / 1000


def verify_receipt(status, body, elapsed, thread_id, interrupt_id):
    assert status == 202, f"Approval HTTP status was {status}"
    assert len(body) < 4096, "Approval receipt reached 4096 bytes"
    assert 0 <= elapsed < 2, "Approval receipt did not complete within two seconds"
    assert json.loads(body) == {
        "thread_id": thread_id, "interrupt_id": interrupt_id, "run_state": "running",
    }, "Approval receipt did not match the accepted review"
    return {"status": status, "response_bytes": len(body), "elapsed_seconds": elapsed}


def verify_reads(observations, post_started, post_finished):
    assert {item["reader"] for item in observations} == set(range(4)), "Expected four genuine GET-state readers"
    assert post_started <= post_finished, "Missing valid message POST timing"
    overlapping = [
        item for item in observations
        if item["started_at"] <= post_finished and item["finished_at"] >= post_started
    ]
    assert overlapping, "Concurrent GET-state requests did not overlap the first message POST"
    for item in observations:
        assert item.get("status") == 200, "Concurrent GET-state request failed"
        conversation = item["body"].get("conversation", [])
        assert not conversation or conversation[0]["role"] == "user", "GET-state recovered an unsolicited assistant"
    return len(overlapping)


def checkpoint_values(checkpoint):
    channels = checkpoint.get("channel_values") or {}
    return channels.get("__root__", channels)


def verify_usage(state):
    usage = state.get("agent_usage") or {}
    assert state.get("model_name") == MODEL and usage.get("provider") == "bedrock", "Expected Bedrock Terra"
    assert (usage.get("input_tokens") or 0) > 0 and (usage.get("output_tokens") or 0) > 0, "Missing provider token usage"
    assert "openai.gpt-5.6-terra" in (usage.get("served_model_id") or ""), "Unexpected served model"
    return usage


class Run:
    def __init__(self, artifacts, deadline):
        self.artifacts = artifacts
        self.database = artifacts / "runtime" / "memory.db"
        self.deadline = deadline
        self.thread_id = None

    def remaining(self, limit=30):
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("Smoke workflow deadline expired")
        return min(seconds, limit)

    def timeout(self, limit=30):
        return max(1, int(1000 * self.remaining(limit)))

    def save(self, name, value):
        save(self.artifacts / name, value)

    def get(self, path):
        import requests

        response = requests.get(f"{self.url}{path}", timeout=self.remaining(5))
        response.raise_for_status()
        return response.json()

    def state(self, name="latest-state.json"):
        assert self.thread_id, "Browser did not create a thread"
        state = self.get(f"/api/threads/{self.thread_id}/state")
        self.save(name, state)
        return state

    def checkpoint(self, name):
        from api.runtime import graph_config
        from langgraph.checkpoint.sqlite import SqliteSaver

        assert self.thread_id and self.database.is_file(), "Checkpoint database is unavailable"
        with SqliteSaver.from_conn_string(str(self.database)) as checkpointer:
            record = checkpointer.get_tuple(graph_config(self.thread_id))
        assert record is not None, "Thread checkpoint is unavailable"
        self.save(name, record.checkpoint)
        return record.checkpoint

    def capture_page(self, page, name):
        page.screenshot(path=str(self.artifacts / f"{name}.png"), timeout=2000)
        (self.artifacts / f"{name}-page.txt").write_text(page.locator("body").inner_text(timeout=2000))

    def send(self, page, question, on_created=None):
        create_url = f"{self.url}/api/threads"
        requests = []
        creation_recorded = False

        def is_message(request):
            return request.method == "POST" and request.url.startswith(create_url + "/") and request.url.endswith("/messages")

        def record_request(request):
            if is_message(request):
                requests.append({"url": request.url, "body": request.post_data_json})
                self.save("message-requests.json", requests)

        def record_response(response):
            nonlocal creation_recorded
            request = response.request
            if request.method == "POST" and response.url == create_url and not creation_recorded:
                creation_recorded = True
                body = response.json()
                self.save("thread-creation-response.json", {"status": response.status, "body": body})
                if response.status == 200 and body.get("thread_id"):
                    self.thread_id = body["thread_id"]
                    if on_created is not None:
                        on_created(self.thread_id)

        page.on("request", record_request)
        page.on("response", record_response)
        page.get_by_label(QUESTION_LABEL, exact=True).fill(question, timeout=self.timeout())
        with page.expect_request_finished(is_message, timeout=self.timeout()) as posted:
            page.get_by_role("button", name="Send", exact=True).click(timeout=self.timeout())
        request = posted.value
        response = request.response()
        timing = request.timing
        self.save("first-message-response.json", {
            "status": response.status, "url": response.url, "request_body": request.post_data_json,
            "body": response.text(), "browser_network_timing": timing,
        })
        assert self.thread_id and response.url == f"{create_url}/{self.thread_id}/messages", "Message POST targeted another thread"
        assert len(requests) == 1 and requests[0]["body"]["text"] == question, "Unexpected first message POST"
        assert response.status == 200, f"First message HTTP {response.status}"
        return requests, timing


def run_worker(case, flow, artifacts, environment_root):
    started = time.monotonic()
    run = Run(artifacts, started + 265)
    result = {"status": "FAIL", "case": case}
    process = page = playwright = None
    page_errors = []
    log = None

    def interrupt(_signal, _frame):
        raise TimeoutError("Smoke worker interrupted by process supervisor")

    signal.signal(signal.SIGTERM, interrupt)
    try:
        import requests
        from playwright.sync_api import sync_playwright
        from utils.env_loader import load_app_environment

        assert (ROOT / "frontend/dist/index.html").is_file(), "Build frontend/dist before launching the smoke"
        load_app_environment(environment_root)
        assert os.environ.get("REPORT_AGENT_GUARDED_PYTHON_ACKNOWLEDGED", "").strip() == "1", "Existing Guarded Local acknowledgement is required"
        environment = {key: value for key, value in os.environ.items()
                       if not key.endswith("_API_KEY") or key == "BEDROCK_API_KEY"}
        run.database.parent.mkdir()
        study_root = artifacts / "study-root"
        (study_root / "studies").mkdir(parents=True)
        environment.update(
            PYTHONPATH=str(ROOT), REPORT_AGENT_RUNTIME_ROOT=str(run.database.parent),
            REPORT_AGENT_CHECKPOINT_DB_PATH=str(run.database),
            REPORT_AGENT_STUDY_ROOT=str(study_root), REPORT_AGENT_STATIC_DIR=str(ROOT / "frontend/dist"),
            REPORT_AGENT_AUTH_MODE="local", BEDROCK_ALLOWED_MODELS=MODEL,
            BEDROCK_EXCLUDED_PROVIDERS="anthropic", DB_RAG_EMBEDDING_PROFILE="bedrock-cohere-embed-v4",
            DB_RAG_EMBEDDING_MODEL="Bedrock/cohere-embed-v4-1536",
            REPORT_AGENT_CUSTOM_MODELS_PATH=str(artifacts / "absent-custom-models.json"),
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        run.url = f"http://127.0.0.1:{port}"
        log = (artifacts / "backend.log").open("w")
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "api.app:build_application", "--factory",
             "--host", "127.0.0.1", "--port", str(port)],
            cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT,
        )
        while True:
            assert process.poll() is None, "Backend exited during startup. Inspect backend.log."
            try:
                if requests.get(f"{run.url}/api/health", timeout=run.remaining(1)).ok:
                    break
            except requests.RequestException:
                pass
            time.sleep(0.2)
        run.save("runtime-options.json", run.get("/api/runtime/options"))
        playwright = sync_playwright().start()
        browser = playwright.chromium.launch(channel="chrome", headless=True, timeout=run.timeout())
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.goto(run.url, wait_until="domcontentloaded", timeout=run.timeout())
        model_picker = page.get_by_label("Model", exact=True)
        model_picker.select_option(MODEL, timeout=run.timeout())
        assert model_picker.input_value(timeout=run.timeout()) == MODEL
        run.capture_page(page, "ready")
        result.update(flow(run, page))
        run.capture_page(page, "completed")
        result["status"] = "PASS"
    except BaseException as error:
        detail = traceback.format_exc()
        for key, value in os.environ.items():
            if value and (key.endswith("_API_KEY") or key == "AWS_BEARER_TOKEN_BEDROCK"):
                detail = detail.replace(value, "[redacted]")
        (artifacts / "traceback.txt").write_text(detail)
        result["error_type"] = type(error).__name__
        if page is not None:
            with suppress(Exception):
                run.capture_page(page, "failure")
        if run.thread_id:
            with suppress(Exception):
                run.checkpoint("failure-checkpoint.json")
    finally:
        result.update(elapsed_seconds=round(time.monotonic() - started, 2), thread_id=run.thread_id)
        run.save("result.json", result)
        run.save("page-errors.json", page_errors)
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
        if log is not None:
            log.close()
        if playwright is not None:
            playwright.stop()
    return 0 if result["status"] == "PASS" else 1


def main(case, flow):
    parser = argparse.ArgumentParser(description=f"Once-only native browser smoke for {case}")
    parser.add_argument("--artifact-dir", required=True, type=Path)
    parser.add_argument("--environment-root", required=True, type=Path)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    artifacts = args.artifact_dir.resolve()
    environment_root = args.environment_root.resolve()
    if args.worker:
        if not (artifacts / "started.json").is_file():
            parser.error("Expected an attempt reserved by the external supervisor")
        try:
            with (artifacts / "worker-started").open("x"):
                pass
        except FileExistsError:
            parser.error(f"Attempt already started: {artifacts}")
        return run_worker(case, flow, artifacts, environment_root)

    command = [
        sys.executable, str(Path(sys.argv[0]).resolve()), "--worker",
        "--artifact-dir", str(artifacts), "--environment-root", str(environment_root),
    ]
    try:
        status = supervise(command, artifacts, case)
    except FileExistsError:
        parser.error(f"Evidence directory already exists: {artifacts}")
    print(f"{case} exited with status {status}. Evidence: {artifacts}", flush=True)
    return status
