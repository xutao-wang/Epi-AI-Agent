from __future__ import annotations

from datetime import datetime
from itertools import pairwise
from typing import Any, Literal, TypedDict

from epi_agent.artifacts import (
    NHANES_REVIEW_EXECUTION_FIELDS, StoredArtifact, _same_fields, _valid_artifact_identity, dataset_plan_from_artifact,
    has_python_execution_reference, matches_artifact_identity, python_review_evidence_matches,
)
from epi_agent.protocol import ArtifactRef, ArtifactStore, ToolContext
from graph.conversation_events import ensure_conversation_state


class FollowUpRevisionRequest(TypedDict):
    event_id: str
    user_turn_hash: str
    text: str


def _recorded_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return timestamp if timestamp.utcoffset() is not None else None


def _event_position(event: dict[str, Any], role: str) -> tuple[int, datetime] | None:
    seq = event.get("seq")
    timestamp = _recorded_time(event.get("created_at"))
    if event.get("actor_role") != role or type(seq) is not int or seq < 1 or timestamp is None:
        return None
    for key in ("event_id", "user_turn_hash"):
        value = event.get(key)
        if not isinstance(value, str) or not value.strip():
            return None
    return seq, timestamp


def _artifact_file(artifacts: dict[str, Any], artifact: StoredArtifact) -> dict[str, Any] | None:
    files = artifacts.get("files")
    record = files.get(artifact.id) if isinstance(files, dict) else None
    if (
        not isinstance(record, dict)
        or record.get("artifact_id") != artifact.id
        or record.get("kind") != artifact.kind
        or record.get("status") != artifact.status
        or record.get("content") != artifact.model_dump(mode="json")
    ):
        return None
    return record


def _latest_turn_boundary(events: list[Any]) -> list[dict[str, Any]] | None:
    request = completed = None
    intervening = []
    for event in reversed(events):
        if not isinstance(event, dict):
            return None
        if event.get("type") == "user":
            if request is None:
                request = event
            elif completed is not None:
                return [event, completed, *reversed(intervening), request]
            else:
                # An accepted later user message can follow a turn that ended
                # without publishing an assistant completion or a user status.
                intervening.append(event)
        elif event.get("type") == "assistant" and event.get("status") == "done":
            if request is None:
                return None
            if completed is None:
                completed = event
    return None


def open_investigator_turn(events: list[Any]) -> list[dict[str, Any]]:
    """Return the validated, still open turn only if the investigator intervened."""
    segment = []
    for event in reversed(events):
        if not isinstance(event, dict) or (
            event.get("type") == "assistant" and event.get("status") == "done"
        ) or event.get("decision") == "cancel":
            return []
        segment.append(event)
        if event.get("type") == "user":
            break
    else:
        return []
    segment.reverse()
    answers = [event for event in segment if event.get("type") == "clarification_exchange"]
    if not answers and not any(e.get("decision") == "revise" for e in segment):
        return []
    user = segment[0]
    try:
        ensure_conversation_state({"artifacts": {"conversation_events": segment}})
    except (TypeError, ValueError):
        return []
    positions = [_event_position(event, event["actor_role"]) for event in segment]
    if (
        any(position is None for position in positions)
        or user["actor_role"] != "user"
        or user.get("status") not in (None, "done") or not user["text"].strip()
        or any(event["user_turn_hash"] != user["user_turn_hash"] for event in segment)
        or len({event["event_id"] for event in segment}) != len(segment)
        or any(a[0] >= b[0] or a[1] >= b[1] for a, b in pairwise(positions))
        or any(answer["actor_role"] != "review"
               or not all(answer[key].strip() for key in ("answer", "question", "interrupt_id"))
               for answer in answers)
    ):
        return []
    return segment


def _clarification_revision_requests(
    events: list[Any], plan_created: datetime | None = None,
) -> list[FollowUpRevisionRequest]:
    """Validate recorded answers from the open user turn in chronological order."""
    answers = [event for event in open_investigator_turn(events)
               if event.get("type") == "clarification_exchange"]
    return [{
        "event_id": answer["event_id"],
        "user_turn_hash": answer["user_turn_hash"],
        "text": answer["answer"],
    } for answer in answers
        if plan_created is None or plan_created < _recorded_time(answer["created_at"])]


def follow_up_revision_request(
    context: ToolContext, prior: StoredArtifact,
) -> FollowUpRevisionRequest | None:
    """Find an active clarification answer or a request after a completed turn."""
    if (
        prior.kind != "dataset_plan"
        or prior.status != "approved"
        or not context.thread_id
        or (
            "thread_id" in prior.provenance
            and prior.provenance["thread_id"] != context.thread_id
        )
    ):
        return None

    artifacts = context.artifact_store.snapshot()
    events = artifacts.get("conversation_events")
    record = _artifact_file(artifacts, prior)
    if record is None or not isinstance(events, list):
        return None
    plan_created = _recorded_time(record.get("created_at"))
    if plan_created is None:
        return None
    clarifications = _clarification_revision_requests(events, plan_created)
    if clarifications:
        return clarifications[-1]
    boundary = _latest_turn_boundary(events)
    if boundary is None:
        return None
    try:
        ensure_conversation_state({
            "artifacts": {"conversation_events": boundary, "files": {prior.id: record}},
        })
    except (TypeError, ValueError):
        return None

    previous, completed, *intervening, request = boundary
    positions = []
    for event in boundary:
        position = _event_position(event, "assistant" if event is completed else "user")
        if position is None:
            return None
        positions.append(position)
    user_hashes = {event["user_turn_hash"] for event in (previous, *intervening, request)}
    request_text = request["text"]
    if (
        previous.get("status") not in (None, "done")
        or request.get("status") not in (None, "done")
        or not completed["text"].strip()
        or not request_text.strip()
        or any(left[0] >= right[0] or left[1] >= right[1] for left, right in pairwise(positions))
        or not plan_created < positions[1][1]
        or len({event["event_id"] for event in boundary}) != len(boundary)
        or previous["user_turn_hash"] != completed["user_turn_hash"]
        or len(user_hashes) != len(boundary) - 1
    ):
        return None

    return {
        "event_id": request["event_id"],
        "user_turn_hash": request["user_turn_hash"],
        "text": request_text,
    }


def _current_dataset_reviews(events: list[Any]) -> list[dict[str, Any]]:
    """Keep the preceding decision as the lower time bound for each review."""
    decisions = []
    for event in reversed(events):
        if not isinstance(event, dict) or (
            event.get("type") == "assistant" and event.get("status") == "done"
        ):
            break
        if event.get("type") == "user":
            return [event, *reversed(decisions)] if decisions else []
        if (event.get("type") == "review_decision"
                and (event.get("review_kind") == "dataset" or "dataset_revision" in event)):
            decisions.append(event)
    return []


def _identifies_python_review(artifacts: dict[str, Any], references: Any) -> bool:
    """Detect native evidence without letting a bad version or a shadowing file select the execution."""
    if not isinstance(references, dict):
        return False

    def record(entries: Any, key: Any) -> dict[str, Any]:
        value = entries.get(key) if isinstance(entries, dict) and isinstance(key, str) else None
        return value if isinstance(value, dict) else {}

    files = artifacts.get("files")
    feedback = record(record(files, references.get("feedback_id")), "content")
    for details in (references, record(feedback, "content")):
        if has_python_execution_reference(details):
            return True
        dataset_id = details.get("dataset_id")
        dataset = record(artifacts.get("datasets"), dataset_id)
        stored = record(record(files, dataset_id), "content")
        for registration in (dataset, stored, record(stored, "content")):
            lineage = record(registration, "provenance")
            if has_python_execution_reference(lineage) or (
                lineage.get("language") == "python" and (lineage.get("source") == "nhanes_mcp" or lineage.get("nhanes_mcp"))
            ):
                return True
    return False


def _python_review_state(
    store: ArtifactStore, prior: StoredArtifact, feedback: StoredArtifact, report_ref: ArtifactRef,
) -> Literal["pending", "closed", "invalid"]:
    details = feedback.content
    store.require_nhanes_reference(ArtifactRef(id=feedback.id, kind="dataset_review_feedback", version=feedback.version))
    report = store.require_nhanes_reference(report_ref)
    dataset, execution = store.dataset_for_review(details["dataset_id"], details["dataset_version"])
    study_id = prior.provenance["study_id"]
    thread_id = feedback.provenance["thread_id"]
    if (execution != "extraction_code" or report.status != "active"
            or report.provenance.get("sql") is not None
            or report.provenance.get("study_id") != study_id
            or report.provenance.get("thread_id", thread_id) != thread_id):
        return "invalid"
    if not python_review_evidence_matches(
        dataset, feedback, dataset_id=dataset.id, dataset_version=dataset.version,
        plan_id=prior.id, plan_version=prior.version, study_id=study_id, thread_id=thread_id,
    ):
        return "invalid"
    if not matches_artifact_identity(feedback.provenance.get("quality_report"), report.id, report.version):
        return "invalid"
    report_fields = ("dataset_id", "dataset_version", *NHANES_REVIEW_EXECUTION_FIELDS)
    if not _same_fields(report.content, details, report_fields):
        return "invalid"
    for name in ("dataset", "plan", execution):
        if not matches_artifact_identity(report.provenance.get(name), details[f"{name}_id"], details[f"{name}_version"]):
            return "invalid"
    # Approvals are recorded on the datasets, not as new revision events.
    # A completed review cannot authorize an edit or block a fresh plan.
    if dataset.status != "pending_review":
        store.require_nhanes_review_closure(dataset, thread_id=thread_id)
        return "closed"
    # A replacement also inherits every pending ancestor of the reviewed subset.
    store.nhanes_pending_ancestors(dataset.provenance)
    return "pending"


def _review_state(
    store: ArtifactStore, prior: StoredArtifact, feedback: StoredArtifact, *, python_review: bool,
) -> Literal["pending", "closed", "invalid"]:
    details = feedback.content
    execution = "extraction_code" if python_review else "sql"
    for name in ("dataset", "quality_report", execution):
        artifact_id = details.get(f"{name}_id")
        version = details.get(f"{name}_version")
        if not _valid_artifact_identity(artifact_id, version):
            return "invalid"

    try:
        report_ref = ArtifactRef(id=details["quality_report_id"], kind="dataset_quality_report",
                                 version=details["quality_report_version"])
        if execution == "extraction_code":
            return _python_review_state(store, prior, feedback, report_ref)
        dataset = store.require(details["dataset_id"])
        report = store.require(report_ref)
    except (KeyError, TypeError, ValueError):
        return "invalid"

    study_id = prior.provenance.get("study_id")
    if not isinstance(study_id, str) or not study_id.strip():
        return "invalid"
    lineage = {
        "plan_id": prior.id,
        "plan_version": prior.version,
        execution + "_id": details[execution + "_id"],
        execution + "_version": details[execution + "_version"],
    }
    pending = (
        dataset.id == details["dataset_id"] and dataset.version == details["dataset_version"]
        and dataset.kind in {"analysis_dataset", "dataset", "db_rag_result", "subset"}
        and dataset.status == "pending_review"
        and report.id == details["quality_report_id"] and report.status == "active"
        and report.content.get("dataset_id") == dataset.id
        and report.content.get("dataset_version") == dataset.version
        and study_id == feedback.provenance.get("study_id")
        and study_id == dataset.provenance.get("study_id") == report.provenance.get("study_id")
        and all(dataset.provenance.get(key) == report.content.get(key) == value for key, value in lineage.items())
    )
    return "pending" if pending else "invalid"


def has_current_dataset_review_feedback(context: ToolContext, prior: StoredArtifact) -> bool:
    return current_dataset_review_feedback(context, prior) is not None


def current_dataset_review_feedback(
    context: ToolContext, prior: StoredArtifact | None = None, *, strict_unknown_review: bool = True,
    study_id: str | None = None, preferred_plan_id: str | None = None,
) -> StoredArtifact | None:
    """Resolve current feedback, preserving SQL authorization when an unknown review may be ignored."""
    return dataset_feedback_for_turn(context.artifact_store, prior, thread_id=context.thread_id,
                                     strict_unknown_review=strict_unknown_review, study_id=study_id,
                                     preferred_plan_id=preferred_plan_id)


def dataset_feedback_for_turn(store: ArtifactStore, prior: StoredArtifact | None, *, thread_id: str,
                              user_turn_hash: str | None = None, strict_unknown_review: bool = True,
                              study_id: str | None = None, preferred_plan_id: str | None = None) -> StoredArtifact | None:
    """A review for another plan must neither grant nor displace permission."""
    artifacts = store.snapshot()
    events = artifacts.get("conversation_events")
    turn = _current_dataset_reviews(events) if isinstance(events, list) else []
    if not turn:
        return None
    # A replacement has its own plan ID. Prefer its original review over a
    # later request about an unrelated dataset in the same study.
    linked_review = None
    if preferred_plan_id:
        record = (artifacts.get("files") or {}).get(preferred_plan_id) or {}
        linked_review = ((record.get("content") or {}).get("provenance") or {}).get("nhanes_revision_feedback")
    seen = set()
    fallback = None
    for index in range(len(turn) - 1, 0, -1):
        decision = turn[index]
        if decision.get("decision") != "revise" and "dataset_revision" not in decision:
            break
        window = [turn[0], *turn[max(1, index - 1):index + 1]]
        try:
            feedback = _verified_dataset_feedback(store, artifacts, window, thread_id=thread_id,
                                                  user_turn_hash=user_turn_hash,
                                                  strict_unknown_review=strict_unknown_review)
        except ValueError:
            if prior is not None:
                return None
            raise
        identity = decision.get("dataset_revision")
        if feedback is not None:
            key = (feedback.content["plan_id"], feedback.content["plan_version"])
            if key not in seen and (study_id is None or feedback.provenance.get("study_id") == study_id):
                if prior is not None:
                    if key == (prior.id, prior.version):
                        return feedback
                elif (not preferred_plan_id or key[0] == preferred_plan_id
                      or matches_artifact_identity(linked_review, feedback.id, feedback.version)):
                    return feedback
                elif fallback is None:
                    fallback = feedback
        # A legacy decision without exact IDs cannot safely be skipped.
        if not isinstance(identity, dict):
            break
        seen.add((identity["plan_id"], identity["plan_version"]))
        if prior is not None and (prior.id, prior.version) in seen:
            return None
    return fallback


def _verified_dataset_feedback(
    store: ArtifactStore, artifacts: dict[str, Any], review: list[dict[str, Any]], *,
    thread_id: str, user_turn_hash: str | None, strict_unknown_review: bool,
) -> StoredArtifact | None:
    reject_invalid = strict_unknown_review

    def invalid_review() -> None:
        if reject_invalid:
            raise ValueError("The active dataset revision has missing or conflicting review ancestry.")
        return None

    files = artifacts.get("files")
    user, decision = review[0], review[-1]
    identity = decision.get("dataset_revision")
    native_decision = _identifies_python_review(artifacts, identity)
    if native_decision:
        reject_invalid = True
    if not isinstance(files, dict):
        return invalid_review()
    try:
        ensure_conversation_state({"artifacts": {"conversation_events": review}})
    except (TypeError, ValueError):
        return invalid_review()

    positions = [_event_position(event, "user" if event is user else "review") for event in review]
    if (
        any(pos is None for pos in positions)
        or user.get("status") not in (None, "done")
        or len({event["event_id"] for event in review}) != len(review)
        or any(event["user_turn_hash"] != user["user_turn_hash"] for event in review)
        or (user_turn_hash is not None and user["user_turn_hash"] != user_turn_hash)
        or not decision["text"].strip()
    ):
        return invalid_review()
    if any(a[0] >= b[0] or a[1] >= b[1] for a, b in pairwise(positions)):
        return invalid_review()
    started, reviewed = positions[-2][1], positions[-1][1]
    # The event validator requires the complete ID/version triplet when present.
    records = files.items()
    if identity is not None:
        feedback_id = identity["feedback_id"]
        records = [(feedback_id, files.get(feedback_id))]
    candidates = []
    for feedback_id, record in records:
        if not isinstance(record, dict) or record.get("kind") != "dataset_review_feedback":
            continue
        created = _recorded_time(record.get("created_at"))
        if created is None or not started < created < reviewed:
            continue
        try:
            feedback = store.require(feedback_id)
        except (KeyError, TypeError, ValueError):
            continue
        details = feedback.content
        # Historical decisions can identify the reviewed subset only through their audit record.
        native_feedback = native_decision or _identifies_python_review(artifacts, details)
        if native_feedback:
            reject_invalid = True
        if (
            feedback.id != feedback_id or feedback.status != "active"
            or feedback.provenance.get("producer") != "dbrag-request_dataset_review"
            or feedback.provenance.get("thread_id") != thread_id
            or details.get("action") != "revise" or details.get("feedback") != decision["text"]
            or _artifact_file(artifacts, feedback) is None
        ):
            continue
        candidates.append((feedback, native_feedback))
    if len(candidates) != 1:
        return invalid_review()
    feedback, native_feedback = candidates[0]
    details = feedback.content
    if identity is not None and (
        feedback.version != identity["feedback_version"]
        or any(details.get(k) != identity[k] for k in ("dataset_id", "dataset_version", "plan_id", "plan_version"))
    ):
        return invalid_review()
    plan_id, plan_version = details.get("plan_id"), details.get("plan_version")
    if not _valid_artifact_identity(plan_id, plan_version):
        return invalid_review()
    try:
        reference = ArtifactRef(id=plan_id, kind="dataset_plan", version=plan_version)
        if native_feedback:
            prior = store.require_nhanes_reference(reference)
            dataset_plan_from_artifact(prior)
        else:
            prior = store.require(reference)
    except (KeyError, TypeError, ValueError):
        return invalid_review()
    if prior.status != "approved" or prior.provenance.get("thread_id", thread_id) != thread_id:
        return invalid_review()
    state = _review_state(store, prior, feedback, python_review=native_feedback)
    if state == "invalid":
        return invalid_review()
    return feedback if state == "pending" else None
