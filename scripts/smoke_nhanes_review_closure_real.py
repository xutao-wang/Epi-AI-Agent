#!/usr/bin/env python3.12
"""Replay actual local NHANES checkpoints through the production plan tool.

Pass runtime/checkpoints.db files from local single-thread runs that requested a
dataset revision and subsequently approved that dataset or a replacement.
No provider requests, writes to the checkpoint, or dataset execution.
"""
import argparse
import json
from pathlib import Path
import signal
import sqlite3
import sys
from tempfile import TemporaryDirectory

import ormsgpack

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from epi_agent.artifacts import StateArtifactStore
from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.nhanes_mcp.provider import bind_studies
from epi_agent.plan_revisions import current_dataset_review_feedback
from epi_agent.protocol import ToolContext
from epi_agent.studies import StudyRegistry
from utils.user_storage import UserStorageLayout


def replay(path, studies, registry):
    pending = set()
    checked = set()
    # Only restore the plain artifact records. Never instantiate serialized messages.
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        for tid, blob in db.execute("SELECT thread_id, checkpoint FROM checkpoints ORDER BY rowid"):
            values = ormsgpack.unpackb(blob, ext_hook=lambda code, data: None)["channel_values"]
            artifacts = values.get("artifacts") or {}
            events = artifacts.get("conversation_events") or []
            identity = next((e["dataset_revision"] for e in reversed(events) if "dataset_revision" in e), None)
            if not identity:
                continue
            key = tid, identity["feedback_id"]
            if key in checked:
                continue
            store = StateArtifactStore(artifacts)
            ctx = ToolContext(studies=studies, artifact_store=store, thread_id=tid, policy=None,
                              thread_storage=UserStorageLayout(path.parent).thread("local-user", tid))
            dataset = store.require(identity["dataset_id"])
            feedback = current_dataset_review_feedback(ctx)
            if dataset.status == "pending_review":
                if feedback and feedback.id == identity["feedback_id"]:
                    pending.add(key)
                continue
            if key not in pending:
                continue
            assert dataset.status in {"active", "superseded"} and feedback is None
            plan = store.require(identity["plan_id"])
            original = store.snapshot()
            draft, = registry.invoke("dbrag-save_dataset_plan", {"plan": plan.content}, context=ctx).artifacts
            assert draft.id != plan.id and store.require(draft).status == "draft"
            assert "nhanes_revision_feedback" not in store.require(draft).provenance
            assert store.require(dataset.id) == dataset and store.require(plan.id) == plan
            assert store.snapshot()["conversation_events"] == original["conversation_events"]
            checked.add(key)
            print(json.dumps({"checkpoint": str(path), "closed_as": dataset.status, "new_plan": "draft"}))
    assert checked, "No pending-to-approved NHANES review sequence in this checkpoint"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoints", nargs="+", type=Path)
    args = parser.parse_args()
    signal.alarm(290)
    with TemporaryDirectory() as tmp:
        studies = bind_studies(StudyRegistry(), {"EPI_NHANES_MCP_ONLY": "1", "EPI_NHANES_MCP_CYCLES": "all",
                                                 "NHANES_MCP_CACHE": tmp})
        registry = build_db_rag_tool_registry(studies=studies)
        for path in args.checkpoints:
            replay(path, studies, registry)


if __name__ == "__main__":
    main()
