from __future__ import annotations

import json
import logging
from typing import Any

from db_rag.structural_fields import catalog_design_for
from epi_agent.optional_provider import is_nhanes_source, source_for
from epi_agent.runtime import ContextPromptError
from epi_agent.studies import StudyBundle, StudyDataSource, StudyRegistry


_MAX_ERROR_CHARS = 300
_DEFAULT_MAX_CONTEXT_CHARS = 262_144
_LOGGER = logging.getLogger(__name__)


class StudyRoutingContextError(ContextPromptError):
    """Installed study evidence cannot be represented safely."""


def _unavailable(error: str) -> dict[str, Any]:
    return {
        "overview_available": False,
        "error": str(error).strip()[:_MAX_ERROR_CHARS],
    }


def _overview_evidence(study: StudyBundle, *, discovery: bool) -> dict[str, Any]:
    provider = study.study_overview
    if not study.matches_design(provider):
        return _unavailable("Study overview belongs to another study or package version.")
    render_context = getattr(provider, "render_context", None)
    # Providers may supply a neutral summary for discovery and other
    # backends. Ordinary package overviews always render in full.
    if discovery or provider is not source_for(study) or len(study.data_sources) > 1:
        render_context = getattr(provider, "render_discovery_context", render_context)
    if not callable(render_context):
        return _unavailable(
            "This installed study does not provide overview.md routing evidence.",
        )
    try:
        overview = str(render_context() or "").strip()
    except Exception:
        _LOGGER.warning(
            "Unable to render installed study overview for routing",
            extra={"study_id": study.study_id},
            exc_info=True,
        )
        return _unavailable("overview_unreadable")
    if not overview:
        return _unavailable("The installed study overview is empty.")
    return {
        "overview_available": True,
        "overview": overview,
    }


def _source_provider_kind(source: StudyDataSource) -> str | None:
    if is_nhanes_source(source):
        return "nhanes_mcp"
    # SQL execution resolves its approved source by the path attribute.
    if getattr(source, "path", None) is not None:
        return "sql"
    return None


def _entry(study: StudyBundle, *, discovery: bool) -> dict[str, Any]:
    sources = {
        source_id: _source_provider_kind(source)
        for source_id, source in study.data_sources.items()
    }
    # Catalog search dispatch checks for an MCP binding before the SQL catalog.
    discovery_provider_kind = None
    if source_for(study) is not None:
        discovery_provider_kind = "nhanes_mcp"
    elif callable(getattr(study.catalog, "search_many", None)):
        discovery_provider_kind = "sql"
    design = catalog_design_for(study)
    return {
        **({"catalog_support": design.options()} if design and discovery_provider_kind == "sql" else {}),
        "study_id": study.study_id,
        **({"package_version": study.package_version} if study.package_version else {}),
        "label": study.label,
        "primary_source_id": study.source_id if study.source_id in sources else None,
        "discovery_provider_kind": discovery_provider_kind,
        "sources": sources,
        **_overview_evidence(study, discovery=discovery),
    }


def render_installed_study_context(
    studies: StudyRegistry,
    *,
    max_chars: int = _DEFAULT_MAX_CONTEXT_CHARS,
) -> str:
    payload = {
        "context_kind": "installed_study_routing_evidence",
        "study_count": len(studies.values),
        "studies": [
            _entry(study, discovery=len(studies.values) > 1)
            for study in sorted(
                studies.values,
                key=lambda item: item.study_id,
            )
        ],
    }
    def encode(value):
        return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)

    rendered = encode(payload)
    if len(rendered) > max_chars:
        # Preserve every complete overview. Drop whole optional dictionaries,
        # largest first, so one package cannot crowd out all smaller ones.
        optional = sorted(
            (entry for entry in payload["studies"] if "catalog_support" in entry),
            key=lambda entry: len(encode(entry["catalog_support"])), reverse=True,
        )
        for entry in optional:
            del entry["catalog_support"]
            _LOGGER.warning("Routing limit omitted catalog support for %s", entry["study_id"])
            rendered = encode(payload)
            if len(rendered) <= max_chars:
                break
    if len(rendered) > max_chars:
        raise StudyRoutingContextError(
            "Complete installed-study routing context exceeds the configured "
            f"{max_chars}-character input ceiling; no overview was omitted."
        )
    return rendered


__all__ = [
    "StudyRoutingContextError",
    "render_installed_study_context",
]
