"""Keep SQL installations independent of the optional NHANES package and MCP client."""
from __future__ import annotations

from collections.abc import Mapping

from epi_agent.studies import StudyBundle, StudyRegistry


class NhanesSource:
    """Marker for bound sources, independent of their study and source IDs."""


def is_nhanes_source(source: object) -> bool:
    return isinstance(source, NhanesSource)


def source_for(study: StudyBundle):
    return next((source for source in study.data_sources.values() if is_nhanes_source(source)), None)


def planning_provider(studies: StudyRegistry | None):
    """Resolve the optional backend once across its installed releases."""
    if studies is not None and any(source_for(s) is not None for s in studies.values):
        from epi_agent.nhanes_mcp import provider
        return provider
    return None


def source_for_plan(study: StudyBundle, plan):
    if source_for(study) is None:
        return None
    from epi_agent.nhanes_mcp.provider import source_for_plan as resolve_plan

    return resolve_plan(study, plan)


def _configured_provider(environment: Mapping[str, str]):
    cycles = environment.get("EPI_NHANES_MCP_CYCLES", "").split(",")
    if environment.get("EPI_NHANES_MCP_ONLY", "").strip() != "1" and not any(c.strip() for c in cycles):
        return None
    try:
        from epi_agent.nhanes_mcp import provider
    except ModuleNotFoundError as error:
        if error.name != "epi_agent.nhanes_mcp":
            raise
        raise RuntimeError(
            "NHANES MCP is enabled but epi_agent.nhanes_mcp is missing. "
            "Install the provider or unset EPI_NHANES_MCP_CYCLES and EPI_NHANES_MCP_ONLY."
        ) from error
    return provider


def metadata_only_study_ids(environment: Mapping[str, str]) -> frozenset[str]:
    provider = _configured_provider(environment)
    return provider.metadata_only_study_ids(environment) if provider else frozenset()


def bind_studies(studies: StudyRegistry, environment: Mapping[str, str]) -> StudyRegistry:
    provider = _configured_provider(environment)
    return provider.bind_studies(studies, environment) if provider else studies
