#!/usr/bin/env python3.12
"""Check the real planner's unchanged-draft response, retry limit and review interrupt."""
import argparse
import json
from pathlib import Path
from shutil import copytree
import signal
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from langchain_core.messages import AIMessage

from db_rag.session_studies import bind_session_studies
from epi_agent.agent import build_general_agent_config
from epi_agent.artifacts import StateArtifactStore
from epi_agent.runtime import _execute_tools, _tool_failure_recovery_required
from scripts.smoke_study_planning_scope import Check, REPORT, SAVE
from study_package.registry import discover_studies
from utils.attachment_artifacts import LocalAttachmentStore
from utils.attachment_readers import AttachmentReaderService
from utils.model_runtime_profiles import model_runtime_profile


def rejected_save(check, args):
    history = check.state["messages"]
    call = dict(id=f"step-{len(history)}", name=SAVE, args=args)
    history.append(AIMessage(content="", tool_calls=[call]))
    patch = _execute_tools(check.state, check.options, agent_config=check.config)
    reply, = patch.pop("messages")
    assert reply.status == "error" and not patch.get("terminal_error"), reply
    check.state.update(patch)
    history.append(reply)
    return json.loads(reply.content)["error"]


def verify(studies, root):
    config = build_general_agent_config(
        service=AttachmentReaderService(LocalAttachmentStore(root), runtime_root=root),
        studies=bind_session_studies(studies).studies, runtime_root=root,
        model_profile=model_runtime_profile("gpt-5.4"),
    )
    plan = dict(study_id=REPORT, goal="Identify enrolled contacts", tables=[
        dict(names=["Enrollment Cohort B"], columns=["SUBJID", "INDEXPID"], join="anchor"),
    ])
    for action in ("review", "repeat"):
        check = Check(config, action, "Identify enrolled household contacts in RePORT India.")
        check.call("dbrag-search_catalog", dict(study_id=REPORT, queries=["INDEXPID"]))
        ref, = check.call(SAVE, {"plan": plan})
        before = StateArtifactStore.from_state(check.state).tracking_manifest()
        args = dict(plan=plan, prior_id=ref.id, prior_version=ref.version)
        error = rejected_save(check, args)
        assert error["code"] == "PLAN_DRAFT_UNCHANGED" and error["recoverable"]
        assert "dbrag-request_dataset_plan_review" in error["message"]
        assert StateArtifactStore.from_state(check.state).tracking_manifest() == before
        if action == "review":
            check.call("dbrag-validate_dataset_plan", dict(plan_id=ref.id, plan_version=ref.version))
            view = check.call("dbrag-request_dataset_plan_review",
                              dict(plan_id=ref.id, version=ref.version), review=True)
            assert view["selected_fields"]
            assert StateArtifactStore.from_state(check.state).require(ref).status == "draft"
        else:
            for recoverable in (True, False):
                error = rejected_save(check, args)
                assert error["code"] == "REPEATED_TOOL_CALL_REJECTED" and error["recoverable"] == recoverable
            assert _tool_failure_recovery_required(check.state["failure_signatures"])
            assert StateArtifactStore.from_state(check.state).tracking_manifest() == before
    print("PASS. The original draft reaches review. Repeated saves stop without creating versions.")


if __name__ == "__main__":
    signal.alarm(280)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--studies", type=Path, required=True)
    with TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        verify(discover_studies(copytree(parser.parse_args().studies, root / "studies")), root)
