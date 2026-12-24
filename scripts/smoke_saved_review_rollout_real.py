#!/usr/bin/env python3.12
"""Run the maintenance startup gate against an isolated production graph."""

import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
import traceback

from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Interrupt

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.app import build_application
from api.auth import LOCAL_REQUEST_IDENTITY
from api.review_rollout import SavedReviewError
from api.runtime import graph_config
from utils.env_loader import load_app_environment


def exercise(root: Path) -> None:
    load_app_environment()
    marker = root / "maintenance"
    db = root / "checkpoints.db"
    common = {
        "REPORT_AGENT_RUNTIME_ROOT": str(root / "runtime"),
        "REPORT_AGENT_STUDY_ROOT": str(root / "studies"),
        "REPORT_AGENT_CHECKPOINT_DB_PATH": str(db),
        "REPORT_AGENT_MAINTENANCE_FILE": str(marker),
    }
    old = build_application(environ={**common, "OPENAI_API_KEY": os.environ["OPENAI_API_KEY"]})
    runtime = old.state.report_agent_runtime
    owner = LOCAL_REQUEST_IDENTITY
    thread = runtime.create_thread(owner)
    config = graph_config(thread, owner_user_id=owner.owner_user_id)
    graph, _ = runtime._ensure_graph(owner, runtime._thread(owner, thread))
    try:
        # Enter the real approval node directly, without spending a turn's token ceiling.
        graph.update_state(config, {"model_output_state": {"phase": "awaiting_user"}}, as_node="model")
        assert graph.get_state(config).next == ("model_output_gate",)
        graph.invoke(None, config)
        event, = graph.get_state(config).interrupts
        assert event.value["type"] == "model_output_limit"
        assert runtime.history_store.promote_pending(owner.owner_user_id, thread)
        marker.touch()
        with TestClient(old) as client:
            status = client.get("/api/ops/deployment-status").json()
            assert status["maintenance"] and status["active_runs"] == 0
    finally:
        graph.checkpointer.conn.close()

    candidate = {**common, "ANTHROPIC_API_KEY": os.environ["ANTHROPIC_API_KEY"]}
    with TestClient(build_application(environ=candidate)) as client:
        assert client.get("/api/readiness").status_code == 503
        options = client.get("/api/runtime/options").json()["models"]
        assert options and all(option["id"] != event.value["model_id"] for option in options)
        response = client.get(f"/api/threads/{thread}/state")
        (root / "state.json").write_bytes(response.content)
        response.raise_for_status()
        state = response.json()
        assert state["active_interrupt"]["id"] == event.id
        assert state["model_replacement_required"] and state["model_name"] == event.value["model_id"]
        marker.unlink()
        assert client.get("/api/readiness").status_code == 200

    # Damage only the disposable checkpoint to simulate a removed review format.
    marker.touch()
    with SqliteSaver.from_conn_string(str(db)) as saver:
        saved = saver.get_tuple(config)
        task, = [task for task, channel, _ in saved.pending_writes if channel == "__interrupt__"]
        unknown = Interrupt(value={"type": "obsolete-review"}, id=event.id)
        saver.put_writes(saved.config, [("__interrupt__", (unknown,))], task)
    try:
        build_application(environ=candidate)
    except SavedReviewError as exc:
        assert "incompatible" in str(exc) and event.id not in str(exc)
        assert marker.is_file()
    else:
        raise AssertionError("Candidate accepted an incompatible saved review")


def timeout(*_args):
    raise SystemExit("Saved review rollout smoke timed out")


if __name__ == "__main__":
    root = Path(tempfile.mkdtemp(prefix="saved-review-rollout-"))
    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(280)
    try:
        exercise(root)
    except BaseException:
        (root / "traceback.log").write_text(traceback.format_exc())
        print(f"Saved review rollout smoke artifacts at {root}", file=sys.stderr)
        raise
    finally:
        signal.alarm(0)
    shutil.rmtree(root)
    print("Saved review rollout passed. Explicit replacement remained available and incompatible startup was refused.")
