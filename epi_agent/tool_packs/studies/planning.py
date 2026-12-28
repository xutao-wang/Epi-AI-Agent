"""Resolve a planning view from exact evidence in this turn, never from question text."""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

from pydantic import BaseModel, ConfigDict

from epi_agent.artifacts import StoredArtifact, dataset_plan_from_artifact, plan_package_matches
from epi_agent.metadata_evidence import METADATA_KINDS, source_binding_is_current
from epi_agent.optional_provider import source_for, source_for_plan
from epi_agent.protocol import ToolContext, ToolExecutionError, ToolResult, ToolSpec
from epi_agent.studies import StudyRegistry


@dataclass(frozen=True)
class PlanningScope:
    mode: Literal["sql", "provider", "discovery", "none"]
    study_id: str | None = None

    def visible_studies(self, installed: StudyRegistry) -> StudyRegistry:
        if self.study_id is None:
            return installed
        study = installed.require(self.study_id)
        provider = source_for(study)
        if provider is not None and len(study.data_sources) > 1:
            # If the same installation supports two execution routes, scope
            # discovery as well as extraction to the verified plan source.
            sources = {key: value for key, value in study.data_sources.items()
                       if (value is provider) == (self.mode == "provider")}
            primary = study.source_id if study.source_id in sources else next(iter(sources), "")
            study = replace(study, data_sources=sources, source_id=primary,
                            catalog=study.catalog if self.mode == "sql" else None)
        return StudyRegistry([study])


_RESET = "study_routing_reset"
_EVIDENCE = METADATA_KINDS | {"study_design_evidence", "relationship_profile", "dataset_plan", _RESET}


def initial_scope(studies: StudyRegistry) -> PlanningScope:
    """A homogeneous installation can advertise its full interface immediately."""
    modes = set()
    for study in studies.values:
        provider = source_for(study)
        if provider is not None:
            modes.add("provider")
        if any(s is not provider for s in study.data_sources.values()) or (
            provider is None and callable(getattr(study.catalog, "search_many", None))
        ):
            modes.add("sql")
    return PlanningScope("discovery" if len(modes) > 1 else next(iter(modes), "none"))


def planning_scope(state: dict, studies: StudyRegistry) -> PlanningScope:
    # The API resets this reference list for each new question. Never use a
    # transcript, a model-proposed study ID, or another turn's file inventory.
    files = (state.get("artifacts") or {}).get("files") or {}
    design_fallback = None
    for ref in reversed(state.get("current_turn_artifact_refs") or []):
        if not isinstance(ref, dict) or not isinstance(ref.get("kind"), str) or ref["kind"] not in _EVIDENCE:
            continue
        if not isinstance(ref.get("id"), str) or type(ref.get("version")) is not int:
            break
        record = files.get(ref["id"])
        raw = record.get("content") if isinstance(record, dict) else None
        if not isinstance(raw, dict) or any(raw.get(k) != ref.get(k) for k in ("id", "version", "kind")):
            break
        try:
            item = StoredArtifact.model_validate(raw)
        except ValueError:
            break
        if item.kind == _RESET:
            break
        name = item.provenance.get("study_id")
        study = studies.get(name) if isinstance(name, str) else None
        if study is None or (design_fallback and design_fallback.study_id != study.study_id):
            break
        if item.kind == "dataset_plan":
            if not plan_package_matches(item, study.package_version):
                break
        elif item.provenance.get("package_version", "") != study.package_version:
            break
        if item.kind in METADATA_KINDS and not source_binding_is_current(item, study):
            break
        if item.kind == "study_design_evidence" and (
            study.study_design is None or not study.matches_design(study.study_design)
            or item.content.get("study_id") != study.study_id
        ):
            break
        if item.kind == "dataset_plan":
            # A dual-source study can discover with one provider but execute a
            # previously reviewed plan through another.
            from epi_agent.db_rag.tools import _plan_reference_keys
            try:
                plan = dataset_plan_from_artifact(item)
                sources = {key[0] for key in _plan_reference_keys(plan)}
            except (ValueError, ToolExecutionError):
                break
            if not sources or not sources.issubset(study.data_sources):
                break
            bound = source_for_plan(study, plan)
            if bound is not None and sources != {bound.source_id}:
                break
            if bound is None and (plan.source_codebooks or plan.cycle_mappings or plan.pool_derivations):
                break
            mode = "provider" if bound is not None else "sql"
        elif item.kind == "relationship_profile":
            from epi_agent.db_rag.tools import _relationship_is_current
            source = item.content.get("source")
            if (not isinstance(source, str) or not source or not _relationship_is_current(item, study, source)
                    or study.data_sources[source] is source_for(study)):
                break
            mode = "sql"
        elif item.kind in {"catalog_search", "table_profile"}:
            mode = "sql"
        elif item.kind == "study_design_evidence":
            # Design describes the study, not a switch between two backends.
            # Keep the sources visible when the search was issued.
            sources = item.provenance.get("source_ids", list(study.data_sources))
            if not isinstance(sources, list) or any(
                not isinstance(s, str) or s not in study.data_sources for s in sources
            ):
                break
            visible = replace(study, data_sources={s: study.data_sources[s] for s in sources})
            mode = initial_scope(StudyRegistry([visible])).mode
            if mode == "discovery":
                # A read-only batch can include design and plan validation
                # in either order. Prefer exact source evidence from this
                # selection, stopping at a reset or a different study.
                design_fallback = PlanningScope("provider", study.study_id)
                continue
        else:
            mode = "provider"
        return PlanningScope(mode, study.study_id)
    return design_fallback or initial_scope(studies)


class _ReconsiderArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReconsiderStudies:
    """Return to overview-based discovery without changing plans or approvals."""

    spec = ToolSpec(
        name="studies-reconsider",
        description="Return to all installed overviews only for a user-requested study change or comparison. Call alone.",
        args_model=_ReconsiderArguments,
        read_only=False,
        evidence_capabilities=("route",),
    )

    def invoke(self, arguments: dict, context: ToolContext) -> ToolResult:
        reference = context.artifact_store.save_artifact(
            kind=_RESET, content={}, provenance={"producer": self.spec.name, "thread_id": context.thread_id},
            summary="Reconsider installed studies for this request.",
        )
        return ToolResult(message="Compare the live study overviews again. Existing approvals have not changed.",
                          artifacts=(reference,))
