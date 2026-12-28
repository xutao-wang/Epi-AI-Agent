from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any

from db_rag.catalog import load_full_schema_catalog


_MetadataIndex = dict[tuple[str, str], dict[str, Any]]


@lru_cache(maxsize=8)
def _schema_variable_catalog_for_path(
    catalog_path: str,
) -> _MetadataIndex:
    return _schema_variable_catalog(
        load_full_schema_catalog(Path(catalog_path))
    )


def _schema_variable_catalog(
    catalog: dict[str, Any],
) -> _MetadataIndex:
    by_pair: dict[tuple[str, str], dict[str, Any]] = {}
    for raw_entry in list(catalog.get("columns") or []):
        if not isinstance(raw_entry, dict) or raw_entry.get("runtime_available") is False:
            continue
        table = str(raw_entry.get("table") or "").strip()
        column = str(raw_entry.get("column") or "").strip()
        if not table or not column:
            continue
        entry: dict[str, Any] = {
            "table": table,
            "column": column,
            "description": str(raw_entry.get("description") or "").strip(),
            "values": raw_entry.get("values"),
            "depends_on": raw_entry.get("depends_on"),
            "condition": raw_entry.get("condition"),
            "section_context": raw_entry.get("section_context"),
        }
        by_pair[(table, column)] = entry
    return by_pair


def _lookup_schema_variable_metadata(
    table: str,
    column: str,
    *,
    catalog_path: str | Path | None = None,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Only the exact, available field can supply a definition or value coding."""
    if catalog is not None:
        index = _schema_variable_catalog(catalog)
    elif catalog_path is not None:
        index = _schema_variable_catalog_for_path(str(catalog_path))
    else:
        return None
    return deepcopy(index.get((str(table or "").strip(), str(column or "").strip())))
