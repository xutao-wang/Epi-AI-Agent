"""Interpret optional, study-owned catalog expansion metadata."""

from collections.abc import Set
from itertools import zip_longest
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .catalog_relationships import parse_catalog_relationships


def interleave(groups):
    return [item for row in zip_longest(*groups) for item in row if item is not None]


class _Declaration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class DimensionValue(_Declaration):
    dimension: str = Field(min_length=1, max_length=128)
    value: str = Field(min_length=1, max_length=256)


class CatalogSupport(_Declaration):
    """Structured choices made during decomposition, scoped to the selected study."""

    roles: list[str] = Field(default_factory=list, max_length=12)
    tags: list[DimensionValue] = Field(default_factory=list, max_length=32)
    linkage: bool = False


class Rule(_Declaration):
    description: str = ""
    # Accept earlier package formats. Legacy triggers never select fields.
    role: str = Field(min_length=1)
    terms: list[str] = Field(default_factory=list)
    prefixes: list[str] = Field(default_factory=list)
    varying: bool = False
    best_match_only: bool = False
    limit: int = Field(ge=1, le=12)


class Table(_Declaration):
    fields: dict[str, str]
    tags: dict[str, list[str]] = Field(default_factory=dict)


class RetrievalDesign(_Declaration):
    version: Literal[1]
    study_id: str
    source_id: str
    candidate_depth: int = Field(ge=1, le=30)
    keep: int = Field(ge=0, le=12)
    max_additions: int = Field(ge=1, le=12)
    rules: list[Rule]
    linkage: bool = False
    link_terms: list[str] = Field(default_factory=list)
    dimensions: dict[str, dict[str, list[str]]] = Field(default_factory=dict)
    tables: dict[str, Table]

    @model_validator(mode="after")
    def validate_declarations(self):
        roles = {r.role for r in self.rules}
        if len(roles) != len(self.rules) or self.keep + self.max_additions > 12:
            raise ValueError("Invalid role or field budget")
        for rule in self.rules:
            if rule.varying and rule.role not in self.dimensions:
                raise ValueError("A varying role requires a dimension")
        for table in self.tables.values():
            if not table.fields.keys() <= roles:
                raise ValueError("Undeclared field role")
            for dimension, tags in table.tags.items():
                if dimension not in self.dimensions or not set(tags) <= self.dimensions[dimension].keys():
                    raise ValueError("Undeclared table tag")
        return self

    def options(self) -> dict[str, Any]:
        return {
            "roles": [r.role for r in self.rules],
            "definitions": {r.role: r.description for r in self.rules if r.description},
            "dimensions": self.dimensions,
            "linkage_available": self.linkage or bool(self.link_terms),
        }

    def accepts(self, support: CatalogSupport) -> bool:
        return (
            set(support.roles) <= {rule.role for rule in self.rules}
            and all(t.value in self.dimensions.get(t.dimension, {}) for t in support.tags)
            and (not support.linkage or self.linkage or bool(self.link_terms))
        )

    def select(self, support: CatalogSupport, tables: list[str], catalog: dict[str, Any],
               available: Set[tuple[str, str]]) -> list[tuple[str, str]]:
        if not self.accepts(support):
            return []
        pairs = []
        if support.linkage:
            try:
                relationships = parse_catalog_relationships(catalog).relationships
            except ValueError:
                relationships = ()
            for rel in relationships:
                keys = [(e.table, e.column) for e in (rel.from_endpoint, rel.to_endpoint)]
                if any(t in tables for t, _ in keys) and all(k in available for k in keys):
                    pairs.extend(keys)

        requested: dict[str, set[str]] = {}
        for tag in support.tags:
            requested.setdefault(tag.dimension, set()).add(tag.value)

        def priority(name):
            tags = self.tables[name].tags
            return sum(not wanted.isdisjoint(tags.get(dim, ()))
                       for dim, wanted in requested.items())

        # Stable sorting retains the original rank for equally supported tables.
        ordered = sorted((t for t in tables if t in self.tables), key=priority, reverse=True)
        groups = []
        for rule in self.rules:
            if rule.role not in support.roles:
                continue
            candidates = []
            for name in ordered:
                table = self.tables[name]
                field = table.fields.get(rule.role)
                if rule.varying and len(set(table.tags.get(rule.role, []))) < 2:
                    continue
                if field and (name, field) in available:
                    if rule.best_match_only and candidates and priority(name) < priority(candidates[0][0]):
                        break
                    candidates.append((name, field))
            groups.append(candidates[:rule.limit])
        return list(dict.fromkeys(pairs + interleave(groups)))


def catalog_design_for(study: Any) -> RetrievalDesign | None:
    """Only expose choices for the bound study and its primary SQL source."""
    design = getattr(study.catalog, "retrieval_design", None)
    if design and (design.study_id, design.source_id) == (study.study_id, study.source_id):
        return design
    return None


def load_retrieval_design(root: Path, study_id: str, source_id: str,
                          catalog: dict[str, Any] | None) -> RetrievalDesign | None:
    path = root / "retrieval.json"
    if path.is_symlink():
        raise ValueError("retrieval.json cannot be a symlink")
    if not path.exists():
        return None
    try:
        if not path.is_file() or path.stat().st_size > 1_048_576:
            raise ValueError("Expected a regular file up to 1 MiB")
        design = RetrievalDesign.model_validate_json(path.read_bytes())
        if (design.study_id, design.source_id) != (study_id, source_id):
            raise ValueError("Study or source identity mismatch")
        if catalog is not None:
            available = {
                (row.get("table"), row.get("column"))
                for row in catalog.get("columns", []) if isinstance(row, dict)
                and row.get("runtime_available") is not False
                and (row.get("source") or row.get("source_id") or source_id) == source_id
            }
            available_tables = {name for name, _ in available}
            for name, table in design.tables.items():
                if name not in available_tables:
                    raise ValueError(f"Unavailable catalog table {name}")
                for field in table.fields.values():
                    if (name, field) not in available:
                        raise ValueError(f"Unavailable catalog field {name}.{field}")
        return design
    except (ValueError, OSError) as error:
        raise ValueError(f"Invalid study-design/retrieval.json: {error}") from error
