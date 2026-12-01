"""Shared once-only real browser runner for the two researcher regressions."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
MODEL = "bedrock:openai.gpt-5.6-terra"
QUESTIONS = {
    "cholesterol": "Among adults aged 20 or older represented in the prescription-medication records, how does total cholesterol differ between those with a recorded generic drug name of atorvastatin and those without such a record, after adjusting for age and sex? Count each participant once regardless of their number of medication records. Report the adjusted difference in mg/dL and its 95% confidence interval, and explain why this comparison does not establish a causal medication effect.",
    "copd": "Among adults aged 40 or older, what is the age- and sex-adjusted association between current versus never cigarette smoking and reporting a professional diagnosis of COPD? Use the smoking definitions in Question 4 and exclude former smokers. Use the questionnaire item specifically asking about COPD, rather than substituting symptoms or another respiratory condition. Report the adjusted odds ratio from survey-weighted logistic regression and its 95% confidence interval.",
}


def save(path, value):
    path.write_text(json.dumps(value, indent=2, default=lambda x: x.model_dump(mode="json") if hasattr(x, "model_dump") else repr(x)) + "\n")


def run_case(case):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", type=Path, required=True)
    parser.add_argument("--environment-root", type=Path, required=True)
    parser.add_argument("--nhanes-archive", type=Path, required=True)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.worker:
        # The external process-tree deadline covers startup, inference, browser,
        # diagnostics, and cleanup. No failure automatically starts another run.
        worker = subprocess.Popen([sys.executable, str(Path(sys.argv[0]).resolve()), *sys.argv[1:], "--worker"], start_new_session=True)
        try:
            return worker.wait(timeout=295)
        except subprocess.TimeoutExpired:
            args.artifact_dir.mkdir(parents=True, exist_ok=True)
            save(args.artifact_dir / "watchdog-timeout.json", {"status": "TIMEOUT", "case": case, "limit_seconds": 300})
            return 124
        finally:
            try:
                os.killpg(worker.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                worker.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(worker.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    from api.auth import LOCAL_SESSION_ID
    from api.runtime import graph_config
    from epi_agent.artifacts import StateArtifactStore
    from langgraph.checkpoint.sqlite import SqliteSaver
    from playwright.sync_api import sync_playwright
    import requests
    from study_package.installer import install_study_archives
    from utils.env_loader import load_app_environment

    artifacts = args.artifact_dir.resolve()
    artifacts.mkdir(parents=True, exist_ok=False)
    artifacts.chmod(0o700)
    started = time.monotonic()
    deadline = started + 280
    save(artifacts / "started.json", {"case": case, "question": QUESTIONS[case], "model": MODEL, "dependency_stubs": False})
    runtime = artifacts / "runtime"
    runtime.mkdir()
    checkpoint_path = runtime / "memory.db"
    process = page = log = browser = playwright = None
    page_errors = []
    state = None
    decisions = []
    result = {"status": "FAIL", "case": case, "live_cognito_verified": False}

    def remaining():
        return max(1, min(30_000, int((deadline - time.monotonic()) * 1000)))

    def api(path):
        response = requests.get(url + path, headers={"X-Epi-Session-ID": LOCAL_SESSION_ID}, timeout=5)
        response.raise_for_status()
        return response.json()

    try:
        load_app_environment(args.environment_root.resolve())
        environment = dict(os.environ)
        assert environment.get("REPORT_AGENT_GUARDED_PYTHON_ACKNOWLEDGED") == "1", "Existing Guarded Local acknowledgement is required"
        for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
            environment.pop(key, None)
        install_study_archives([args.nhanes_archive.resolve()], artifacts / "studies")
        environment.update(
            PYTHONPATH=str(ROOT), REPORT_AGENT_RUNTIME_ROOT=str(runtime),
            REPORT_AGENT_CHECKPOINT_DB_PATH=str(checkpoint_path),
            REPORT_AGENT_STUDY_ROOT=str(artifacts), REPORT_AGENT_STATIC_DIR=str(ROOT / "frontend/dist"),
            REPORT_AGENT_AUTH_MODE="local", REPORT_AGENT_EXECUTION_BACKEND="local",
            REPORT_AGENT_AI_BUDGET_ENABLED="false", BEDROCK_ALLOWED_MODELS=MODEL,
            BEDROCK_EXCLUDED_PROVIDERS="anthropic", DB_RAG_EMBEDDING_PROFILE="bedrock-cohere-embed-v4",
            DB_RAG_EMBEDDING_MODEL="Bedrock/cohere-embed-v4-1536",
            REPORT_AGENT_CUSTOM_MODELS_PATH=str(artifacts / "absent-custom-models.json"),
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        log = (artifacts / "backend.log").open("w")
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "api.app:build_application", "--factory", "--host", "127.0.0.1", "--port", str(port)],
            cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT,
        )
        while time.monotonic() < deadline:
            assert process.poll() is None, "Backend exited during startup; inspect backend.log"
            try:
                if requests.get(url + "/api/health", timeout=1).ok:
                    break
            except requests.RequestException:
                pass
            time.sleep(0.2)
        playwright = sync_playwright().start()
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.goto(url, wait_until="networkidle", timeout=remaining())
        options = api("/api/runtime/options")
        save(artifacts / "runtime-options.json", options)
        embedding = options["embedding_startup_status"]
        assert embedding["available"] and embedding["profile_id"] == "bedrock-cohere-embed-v4", embedding
        page.get_by_label("Model", exact=True).select_option(MODEL, timeout=remaining())
        page.get_by_label("Ask a question about your dataset!", exact=True).fill(QUESTIONS[case])
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/messages"), timeout=remaining()) as response:
            page.get_by_role("button", name="Send", exact=True).click(timeout=remaining())
        posted = response.value
        assert posted.ok, posted.status
        thread = posted.url.split("/threads/", 1)[1].split("/", 1)[0]
        result["thread_id"] = thread
        handled = set()
        while time.monotonic() < deadline:
            state = api(f"/api/threads/{thread}/state")
            save(artifacts / "latest-state.json", state)
            assert state["run"]["state"] not in {"error", "timeout", "cancelled"}, state["run"]
            interrupt = state.get("active_interrupt")
            if interrupt and interrupt["id"] not in handled:
                kind = interrupt["type"]
                save(artifacts / f"review-{len(decisions):02d}.json", interrupt)
                if kind == "dataset_plan_review":
                    page.get_by_role("button", name="All concepts", exact=True).click(timeout=remaining())
                    page.get_by_role("button", name="Approve plan and extract", exact=True).click(timeout=remaining())
                    action = "approve_plan"
                elif kind == "dataset_review":
                    page.get_by_role("button", name="Approve", exact=True).click(timeout=remaining())
                    action = "approve_dataset"
                elif kind == "analysis_result_review":
                    page.get_by_role("button", name="Approve Results", exact=True).click(timeout=remaining())
                    action = "approve_results"
                elif kind == "agent_clarification":
                    page.get_by_role("radio", name="Let the agent decide", exact=True).check(timeout=remaining())
                    page.get_by_role("button", name="Continue", exact=True).click(timeout=remaining())
                    action = "delegate_clarification"
                else:
                    raise AssertionError(f"Unexpected review: {kind}")
                handled.add(interrupt["id"])
                decisions.append({"interrupt_id": interrupt["id"], "kind": kind, "action": action})
                save(artifacts / "decisions.json", decisions)
            if state["run"]["state"] == "done" and not interrupt:
                break
            page.wait_for_timeout(250)
        assert state and state["run"]["state"] == "done" and not state.get("active_interrupt"), "Original question did not reach a terminal answer"
        with SqliteSaver.from_conn_string(str(checkpoint_path)) as checkpointer:
            checkpoint = checkpointer.get_tuple(graph_config(thread)).checkpoint
        save(artifacts / "checkpoint.json", checkpoint)
        channels = checkpoint.get("channel_values") or {}
        values = channels.get("__root__", channels)
        store = StateArtifactStore.from_state(values)
        analyses = store.list_artifacts(kind="analysis_run")
        accepted = [
            a for a in analyses if a.status == "active" and any(
                transition.get("actor") == "analysis-request_result_review"
                and transition.get("decision") == "approve"
                and transition.get("to_status") == "active"
                for transition in a.provenance.get("status_transitions", [])
            )
        ]
        assert accepted, "No actual approved numerical analysis artifact"
        assert any(re.search(r"\d", a.content.get("output_text", "")) for a in accepted), "Native analysis has no numerical output"
        for artifact in accepted:
            save(artifacts / f"analysis-{artifact.id}.json", artifact.model_dump(mode="json"))
        final = str(values.get("final_response") or "")
        assert re.search(r"\d", final) and ("mg/dl" in final.lower() if case == "cholesterol" else re.search(r"odds|\bOR\b", final)), final
        assert "95" in final and re.search(r"\bCI\b|confidence interval", final, re.I), "Requested interval is absent from the final answer"
        assert any("95" in a.content.get("output_text", "") for a in accepted), "Native analysis output has no requested interval"
        (artifacts / "final-answer.txt").write_text(final)
        critical = []
        for message in values.get("messages") or []:
            if getattr(message, "type", "") != "tool":
                continue
            try:
                error = json.loads(message.content).get("error", {})
            except (TypeError, ValueError, AttributeError):
                continue
            if error.get("code") in {"DATASET_PERSISTENCE_FAILED", "ARTIFACT_NOT_FOUND", "REPEATED_TOOL_CALL_REJECTED"}:
                critical.append(error)
        assert not critical, critical
        assert all(any(d["kind"] == kind for d in decisions) for kind in ("dataset_plan_review", "dataset_review", "analysis_result_review")), decisions
        assistant = page.locator(".message-bounded.message-assistant").last
        assistant.wait_for(timeout=remaining())
        prefix = " ".join(re.sub(r"[*_`#]", "", final).split())[:70]
        page.wait_for_function(
            "prefix => [...document.querySelectorAll('.message-bounded.message-assistant')].some(e => e.innerText.replace(/\\s+/g, ' ').includes(prefix))",
            arg=prefix, timeout=remaining(),
        )
        assert re.search(r"\d", assistant.inner_text(timeout=remaining())), "Final numerical answer was not rendered"
        result.update(status="PASS", analysis_ids=[a.id for a in accepted], decisions=decisions, observed_target_failures=critical,
                      verification_scope="Real execution and reviews; numerical correctness requires inspection/refit of captured artifacts.")
        page.screenshot(path=str(artifacts / "completed.png"), full_page=True, timeout=remaining())
        (artifacts / "page.txt").write_text(page.locator("body").inner_text(timeout=remaining()))
        browser.close()
        browser = None
    except BaseException as error:
        detail = traceback.format_exc()
        for key, value in os.environ.items():
            if value and (key.endswith("_API_KEY") or key == "AWS_BEARER_TOKEN_BEDROCK"):
                detail = detail.replace(value, "[redacted]")
        (artifacts / "traceback.txt").write_text(detail)
        result.update(error_type=type(error).__name__, error=str(error)[:1500])
        if page is not None:
            for capture in (
                lambda: page.screenshot(path=str(artifacts / "failure.png"), full_page=True, timeout=2000),
                lambda: (artifacts / "failure-page.txt").write_text(page.locator("body").inner_text(timeout=2000)),
            ):
                try:
                    capture()
                except Exception:
                    pass
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
        if log:
            log.close()
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass
        save(artifacts / "page-errors.json", page_errors)
        result["elapsed_seconds"] = round(time.monotonic() - started, 2)
        save(artifacts / "result.json", result)
    print(json.dumps({"status": result["status"], "case": case, "elapsed_seconds": result["elapsed_seconds"], "artifacts": str(artifacts)}), flush=True)
    return 0 if result["status"] == "PASS" else 1
