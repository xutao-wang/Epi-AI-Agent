"""Check saved reviews while the installer still holds admission closed."""

from contextlib import closing
from collections.abc import Iterable, Iterator
import logging
from pathlib import Path
import sqlite3

from langchain_core.messages import AIMessage
from langgraph.checkpoint.sqlite import SqliteSaver

from api.runtime import ReadOnlyCheckpointSnapshot, _active_interrupt, graph_config
from api.schemas import ActiveInterrupt
from epi_agent import open_weight_tools
from epi_agent.artifacts import StateArtifactStore, dataset_plan_from_artifact
from epi_agent.dataset_requirements import clarification_facts
from epi_agent.db_rag.quality_handoff import resolve_quality_report
from epi_agent.db_rag.reviews import RequestDatasetPlanReviewTool, RequestDatasetReviewTool
from epi_agent.db_rag.tools import _validate_dataset_plan
from epi_agent.protocol import ToolContext, ToolExecutionError
from epi_agent.registry import ToolRegistry
from epi_agent.studies import StudyRegistry
from epi_agent.tool_packs.analysis.review import AnalysisResultReviewTool, _analysis_run
from epi_agent.tool_packs.general.clarification import RequestClarificationTool
from utils.model_availability import ModelAvailability
from utils.model_runtime_profiles import ModelRuntimeProfile
from utils.user_storage import ThreadStorageScope, UserStorageLayout


_LOGGER = logging.getLogger(__name__)
_REVIEW_TOOLS = {
    "agent_clarification": RequestClarificationTool.spec,
    "analysis_result_review": AnalysisResultReviewTool.spec,
    "dataset_plan_review": RequestDatasetPlanReviewTool.spec,
    "dataset_review": RequestDatasetReviewTool.spec,
}

# Use the same latest root checkpoint as SqliteSaver.get_tuple. Older writes
# survive a resume. Avoid decoding the histories of completed conversations.
_HAS_CURRENT_INTERRUPT = """
    SELECT 1 FROM writes
    WHERE thread_id = ?1 AND checkpoint_ns = '' AND channel = '__interrupt__'
      AND checkpoint_id = (
          SELECT checkpoint_id FROM checkpoints
          WHERE thread_id = ?1 AND checkpoint_ns = ''
          ORDER BY checkpoint_id DESC LIMIT 1
      )
    LIMIT 1
"""


class SavedReviewError(RuntimeError):
    """Safe to surface in candidate startup diagnostics."""


def _matches_review(
    review: ActiveInterrupt, args: dict, context: ToolContext, ready_study_ids: set[str],
) -> bool:
    """Check the inputs used before the tool pauses, without invoking a tool."""
    if review.type == "agent_clarification":
        question, reason = clarification_facts(args, context)
        return (
            (question.strip(), reason.strip()) == (review.question, review.reason)
            and args["options"] == [option.model_dump() for option in review.options]
        )
    identity = (review.artifact.id, review.artifact.version)
    if review.type == "analysis_result_review":
        ref, _, _ = _analysis_run(args, context)
        return (ref.id, ref.version) == identity
    if not ready_study_ids:
        return False  # The graph omits both DB-RAG tools.
    store = context.artifact_store
    if review.type == "dataset_plan_review":
        if (args["plan_id"], args["version"]) != identity:
            return False
        stored = store.require(review.artifact.id)
        if (stored.provenance.get("review_context") or {}).get("selection_empty"):
            return False
        if dataset_plan_from_artifact(stored).study_id not in ready_study_ids:
            return False
        _validate_dataset_plan({"plan_id": args["plan_id"], "plan_version": args["version"]}, context)
        return True
    if review.type == "dataset_review" and (args["dataset_id"], args["dataset_version"]) == identity:
        dataset, _ = store.dataset_for_review(*identity)
        report = resolve_quality_report(
            context, dataset, report_id=args["quality_report_id"], report_version=args["quality_report_version"],
        )
        return review.view.provenance.get("quality_report") == {"id": report.id, "version": report.version}
    return False


def _compatible_interrupt(
    snapshot: ReadOnlyCheckpointSnapshot,
    profiles: Iterable[ModelRuntimeProfile],
    storage: ThreadStorageScope,
    studies: StudyRegistry,
    ready_study_ids: set[str],
    registry: ToolRegistry,
) -> bool:
    # The current graph pauses one node at a time. A displayable review on
    # a retired node cannot be resumed by the candidate's graph.
    if len(snapshot.interrupts) != 1:
        return False
    review = _active_interrupt(snapshot, snapshot.values)
    if review is None or review.id != snapshot.interrupts[0].id:
        return False
    output_state = snapshot.values.get("model_output_state") or {}
    if review.type == "model_output_limit":
        return (
            snapshot.next == ("model_output_gate",)
            and output_state.get("phase") == "awaiting_user"
            and not output_state.get("user_increment_consumed")
        )
    messages = snapshot.values.get("messages")
    if snapshot.next != ("tools",) or not messages or not isinstance(messages[-1], AIMessage):
        return False
    calls = messages[-1].tool_calls
    if len(calls) != 1 or calls[0]["name"] != _REVIEW_TOOLS[review.type].name or not calls[0]["id"]:
        return False
    try:
        spec = registry.spec(calls[0]["name"])
    except ToolExecutionError:
        return False
    if not spec.interrupting:
        return False
    context = ToolContext(
        studies=studies, artifact_store=StateArtifactStore.from_state(snapshot.values),
        thread_id=storage.thread_id, thread_storage=storage, policy=None,
    )
    # When the original model has retired, every offered replacement must
    # be able to replay the same call. Only the formatting policy can differ.
    formats = {open_weight_tools.enabled_for_call(profile, output_state) for profile in profiles}
    try:
        for normalize in formats:
            args = calls[0]["args"]
            if normalize:
                args = open_weight_tools.normalize(args, spec.args_model)
            validated = spec.args_model.model_validate(args, context=context)
            if not _matches_review(review, validated.model_dump(), context, ready_study_ids):
                return False
    except (ValueError, KeyError, TypeError, ToolExecutionError):
        return False
    return True


def _pending_reviews(
    connection: sqlite3.Connection,
) -> Iterator[tuple[str, str, str, ReadOnlyCheckpointSnapshot]]:
    connection.execute("BEGIN")
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    # Activity is best effort and keyed only by thread. Use it as a signal of
    # missing data, never as the source of a review or its owner.
    waiting = {
        row[0] for row in connection.execute(
            "SELECT thread_id FROM agent_activity_runs WHERE state = 'waiting' "
            "AND thread_id IN (SELECT thread_id FROM conversation_history WHERE owner_user_id IS NOT NULL)"
        )
    }
    if tables.isdisjoint({"checkpoints", "writes"}) and not waiting:
        return  # First startup, before LangGraph has created its tables.

    saver = SqliteSaver(connection)
    saver.is_setup = True  # Skip the saver's schema creation and journal-mode change.
    for owner, thread, model in connection.execute(
        "SELECT owner_user_id, thread_id, model_name FROM conversation_history WHERE owner_user_id IS NOT NULL"
    ):
        config = graph_config(thread, owner_user_id=owner)
        key = config["configurable"]["thread_id"]
        pending = connection.execute(_HAS_CURRENT_INTERRUPT, (key,)).fetchone()
        if not pending and thread not in waiting:
            continue
        saved = saver.get_tuple(config)
        if saved is None:
            continue  # Unresolved waiting entries are rejected below.
        snapshot = ReadOnlyCheckpointSnapshot.from_saved(saved)
        if not pending:
            if not snapshot.next:
                # The graph already finished, but the activity update was lost.
                waiting.discard(thread)
            continue
        waiting.discard(thread)
        yield owner, thread, model, snapshot
    if waiting:
        raise SavedReviewError("Saved review is missing its checkpoint or interrupt.")


def check_saved_reviews(
    db_path: Path, catalog: ModelAvailability, *, studies: StudyRegistry,
    ready_study_ids: set[str], runtime_root: Path, registry: ToolRegistry,
) -> None:
    """Read one consistent snapshot without binding a graph or changing any model."""
    try:
        available = {name: catalog.registered_profiles[name] for name in catalog.available_model_ids
                     if name in catalog.registered_profiles}
        storage = UserStorageLayout(runtime_root)
        checked = replacements = 0
        uri = db_path.expanduser().resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            for owner, thread, model, snapshot in _pending_reviews(connection):
                if not available:
                    raise SavedReviewError("Saved review has no available replacement model.")
                profiles = [available[model]] if model in available else available.values()
                if not _compatible_interrupt(
                    snapshot, profiles, storage.thread(owner, thread), studies, ready_study_ids, registry,
                ):
                    raise SavedReviewError("Saved review is incompatible with this release.")
                checked += 1
                replacements += model not in available
        _LOGGER.info("Validated %d saved reviews. %d require explicit model selection.", checked, replacements)
    except SavedReviewError:
        raise
    except Exception:
        # Deserializers and validators can include persisted user content in errors.
        raise SavedReviewError("Saved review compatibility could not be verified.") from None
