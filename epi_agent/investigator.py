"""Current investigator instructions and the reviewed work they can change."""
from __future__ import annotations

from collections.abc import Iterator
import json
from typing import Any

from epi_agent.artifacts import (
    DatasetPlan, StoredArtifact, _same_fields, _valid_artifact_identity, dataset_plan_from_artifact,
)
from epi_agent.plan_revisions import (
    FollowUpRevisionRequest, _artifact_file, _recorded_time, open_investigator_turn,
)
from epi_agent.protocol import ArtifactRef, ToolContext


def reviewed_results(context: ToolContext) -> Iterator[tuple[StoredArtifact, dict[str, Any]]]:
    """Pair decisions in order, newest first. A later review only retires its own input."""
    if not context.analysis_review_feedback_history or not context.thread_id:
        return
    artifacts = context.artifact_store.snapshot()
    turn = open_investigator_turn(artifacts.get("conversation_events") or [])
    events = [e for e in turn if e.get("review_kind") == "analysis_result" and e.get("decision") == "revise"]
    seen = set()
    entries = reversed(context.analysis_review_feedback_history)
    for index, entry in zip(reversed(range(len(events))), entries):
        event = events[index]
        lower = events[index - 1] if index else turn[0]
        run = _verified_result(context, artifacts, entry, event, lower)
        if run is None:
            return
        source = run.content.get("dataset") or {}
        if not isinstance(source, dict):
            return
        identity = (source.get("id"), source.get("version"))
        if source and not _valid_artifact_identity(*identity):
            return
        if identity not in seen and entry.get("replacement_analysis_run") is None:
            yield run, event
        seen.add(identity)


def _verified_result(
    context: ToolContext, artifacts: dict[str, Any], entry: dict[str, Any],
    event: dict[str, Any], lower: dict[str, Any],
) -> StoredArtifact | None:
    run_id, version = entry.get("analysis_run_id"), entry.get("analysis_run_version")
    if entry.get("action") != "revise" or not _valid_artifact_identity(run_id, version):
        return None
    feedback = entry.get("feedback")
    timestamp = _recorded_time(entry.get("timestamp"))
    if (event.get("actor_role") != "review" or event.get("decision") != "revise"
            or not isinstance(feedback, str) or not feedback.strip() or feedback != event.get("text")
            or timestamp is None or not _recorded_time(lower["created_at"]) < timestamp < _recorded_time(event["created_at"])):
        return None
    try:
        run = context.artifact_store.require(ArtifactRef(id=run_id, kind="analysis_run", version=version))
    except (KeyError, TypeError, ValueError):
        return None
    record = _artifact_file(artifacts, run)
    history = run.provenance.get("status_transitions")
    transition = {
        "actor": "analysis-request_result_review", "decision": "revise", "thread_id": context.thread_id,
        "timestamp": entry["timestamp"], "from_status": "pending_review", "to_status": "rejected",
        "feedback": feedback,
    }
    if (run.id != run_id or run.status != "rejected" or run.provenance.get("thread_id") != context.thread_id
            or not record or not isinstance(history, list) or not history or history[-1] != transition):
        return None
    return run


def result_revision_request(
    context: ToolContext, prior: StoredArtifact,
) -> tuple[FollowUpRevisionRequest, dict[str, Any]] | None:
    """A result review can propose a draft only for the result's active input."""
    if prior.kind != "dataset_plan" or prior.status != "approved":
        return None
    for run, event in reviewed_results(context):
        if _uses_plan(context, run, prior):
            return ({"event_id": event["event_id"], "user_turn_hash": event["user_turn_hash"], "text": event["text"]},
                    {"id": run.id, "kind": run.kind, "version": run.version})
    return None


def _uses_plan(context: ToolContext, run: StoredArtifact, prior: StoredArtifact) -> bool:
    source = run.content.get("dataset")
    if (not isinstance(source, dict) or not _valid_artifact_identity(source.get("id"), source.get("version"))
            or not isinstance(source.get("kind"), str) or source != run.provenance.get("dataset")
            or prior.provenance.get("thread_id") != context.thread_id
            or not _artifact_file(context.artifact_store.snapshot(), prior)):
        return False
    try:
        dataset, execution = context.artifact_store.dataset_for_review(
            source["id"], source["version"], kind=source["kind"])
        if execution == "extraction_code":
            context.artifact_store.require_nhanes_review_closure(dataset, thread_id=context.thread_id)
    except (KeyError, TypeError, ValueError):
        return False
    expected = {"plan_id": prior.id, "plan_version": prior.version, "study_id": prior.provenance.get("study_id")}
    if (dataset.status != "active" or dataset.provenance.get("thread_id", context.thread_id) != context.thread_id
            or not _same_fields(dataset.provenance, expected, tuple(expected))):
        return False
    return True


def _intervention_turn(artifacts: dict[str, Any]) -> list[dict[str, Any]]:
    """Automatic delegation supplies no revised objective. Keep its original behavior."""
    turn = open_investigator_turn(artifacts.get("conversation_events") or [])
    return [e for e in turn if e.get("type") != "clarification_exchange" or e.get("answer") != "Let the agent decide."]


def _replacements(files: dict[str, Any], thread_id: str, turn: list[dict[str, Any]]) -> dict[str, str]:
    """Follow review edits back to the immutable root draft of each approved revision."""
    replaced = {}
    for key, record in files.items():
        if record.get("kind") != "dataset_plan" or record.get("status") != "approved":
            continue
        plan = record.get("content") or {}
        if (plan.get("provenance") or {}).get("thread_id") != thread_id:
            continue
        created = _recorded_time(record.get("created_at"))
        if not created or created <= _recorded_time(turn[0]["created_at"]):
            continue
        while plan:
            lineage = plan.get("provenance") or {}
            version = plan.get("version")
            if type(version) is not int or version < 2:
                break
            parent = lineage.get("revision_of")
            if isinstance(parent, dict):
                original = files.get(parent.get("id")) or {}
                predecessor = original.get("content") or {}
                if (parent.get("version") == version - 1 and parent.get("kind") == "dataset_plan"
                        and original.get("status") == "approved" and original.get("kind") == "dataset_plan"
                        and predecessor.get("version") == version - 1
                        and predecessor.get("provenance", {}).get("thread_id", thread_id) == thread_id):
                    replaced[parent["id"]] = key
                break
            ancestor = files.get(lineage.get("supersedes")) or {}
            plan = ancestor.get("content") or {}
            if ancestor.get("status") != "superseded" or plan.get("version") != version - 1:
                break
    return replaced


def revision_input_matches(
    context: ToolContext, run: StoredArtifact, source: dict[str, Any] | None,
) -> bool:
    """Match an unchanged input or one extracted from its approved successor."""
    original = run.content.get("dataset")
    if not isinstance(original, dict) or source is None:
        return original is None and source is None
    store = context.artifact_store
    try:
        old = store.require(ArtifactRef(**original))
        new = store.require(ArtifactRef(**source))
    except (KeyError, TypeError, ValueError):
        return False
    if new.status != "active":
        return False
    artifacts = store.snapshot()
    turn = open_investigator_turn(artifacts.get("conversation_events") or [])
    if not turn:
        return False
    links = _replacements(artifacts.get("files") or {}, context.thread_id, turn)
    current = old.provenance.get("plan_id")
    if current not in links:
        return original == source
    while current in links:
        current = links[current]
    return new.provenance.get("plan_id") == current


def displaced_plan(context: ToolContext, plan: DatasetPlan | None, prior_id: str | None) -> StoredArtifact | None:
    """Resolve an approved successor by ID, optionally catching exact replays of displaced work."""
    artifacts = context.artifact_store.snapshot()
    turn = _intervention_turn(artifacts)
    if not any(e.get("decision") == "revise" or e.get("type") == "clarification_exchange" for e in turn):
        return None
    files = artifacts.get("files") or {}
    replaced = _replacements(files, context.thread_id, turn)
    for old_id, current in replaced.items():
        if old_id != prior_id:
            if plan is None:
                continue
            try:
                if dataset_plan_from_artifact(context.artifact_store.require(old_id)) != plan:
                    continue
            except (KeyError, TypeError, ValueError):
                continue
        while current in replaced:
            current = replaced[current]
        if prior_id != current:
            return context.artifact_store.require(current)
    return None


def investigator_context(state: dict[str, Any]) -> str:
    """Keep goal changes visible through model context trimming without changing ordinary turns."""
    artifacts = state.get("artifacts") or {}
    turn = _intervention_turn(artifacts)
    if not turn:
        return ""
    files = artifacts.get("files") or {}
    meta = state.get("meta") or {}
    thread_id = meta.get("thread_id")
    if meta.get("last_user_message_hash", turn[0]["user_turn_hash"]) != turn[0]["user_turn_hash"]:
        return ""
    approved = {key: record for key, record in files.items()
                if record.get("kind") == "dataset_plan" and record.get("status") == "approved"
                and (record["content"].get("provenance") or {}).get("thread_id") == thread_id}
    changes = []
    result_entries = iter(reversed(state.get("analysis_review_feedback_history") or []))
    result_events = {
        event["event_id"]: entry
        for event, entry in zip((e for e in reversed(turn) if e.get("review_kind") == "analysis_result"),
                                result_entries)
        if event.get("text") == entry.get("feedback")
    }
    for event in turn:
        if event.get("type") == "review_decision" and event.get("decision") == "revise":
            change = {"stage": event["review_kind"], "feedback": event["text"][:1600]}
            if identity := event.get("dataset_revision"):
                change.update(dataset_id=identity["dataset_id"], input_plan_id=identity["plan_id"])
            if entry := result_events.get(event["event_id"]):
                run = files.get(entry.get("analysis_run_id"), {}).get("content", {})
                source = run.get("content", {}).get("dataset") or {}
                dataset = (artifacts.get("datasets") or {}).get(source.get("id")) or {}
                plan_id = dataset.get("provenance", {}).get("plan_id")
                if plan_id in approved and run.get("provenance", {}).get("thread_id") == thread_id:
                    change.update(dataset_id=source["id"], input_plan_id=plan_id)
                replacement = entry.get("replacement_analysis_run")
                if isinstance(replacement, dict):
                    saved = files.get(replacement.get("id")) or {}
                    result = saved.get("content") or {}
                    if (saved.get("status") == "active" and saved.get("kind") == "analysis_run"
                            and result.get("version") == replacement.get("version")
                            and result.get("provenance", {}).get("revision_of", {}).get("id") == run.get("id")):
                        change["approved_replacement"] = replacement["id"]
            changes.append(change)
        elif event.get("type") == "clarification_exchange" and (
                changes or any((_recorded_time(r.get("created_at")) or _recorded_time(event["created_at"]))
                               < _recorded_time(event["created_at"]) for r in approved.values())):
            changes.append({"question": event["question"][:400], "answer": event["answer"][:1600]})
    if not changes:
        return ""
    replaced = _replacements(files, thread_id, turn)
    for change in changes:
        key = change.get("input_plan_id")
        if key in replaced:
            while key in replaced:
                key = replaced[key]
            change["revised_plan_id"] = key
    plans = [
        {"prior_id": key, "prior_version": r["content"]["version"],
         "study": r["content"]["content"].get("study_id"), "goal": str(r["content"]["content"].get("goal", ""))[:400]}
        for key, r in approved.items() if key not in replaced
    ]
    return (
        "Investigator instructions for this turn, oldest first. These came AFTER the original user question. "
        "Use the latest instruction on each point, including the population and outcome. Keep the remaining "
        "objectives, including other requested groups and releases. "
        "Distinguish changes to exported fields from changes to eligibility or grouping. Recheck filters, "
        "joins and the calculation against the clarified objective. For comparisons, verify that every "
        "group can pass the filters. Do not combine mutually exclusive group criteria with AND. "
        "Check group counts before reporting. Reuse compatible approved data. "
        "If inputs must change, use dbrag-save_dataset_plan with the affected plan's prior_id and "
        "prior_version, then review only the changed plan, dataset and results. Use the correction "
        "through the final answer. A diagnostic alone does not answer a request for estimates. "
        "An approved_replacement has already passed review. If it fulfills the remaining request, report "
        "it now with the revised population and labels. Do not rerun it to satisfy the original wording.\n"
        + json.dumps({"changes": changes[-6:], "current_plans": plans[-8:]}, ensure_ascii=True, separators=(",", ":"))
    )
