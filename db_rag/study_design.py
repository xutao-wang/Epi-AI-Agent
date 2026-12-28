from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


_DESIGN_SUFFIX = ".study-design.json"


class StudyPopulation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    canonical_label: str = Field(min_length=1)
    aliases: tuple[str, ...] = Field(min_length=1)
    definition: str = Field(min_length=1)


class StudyRelationship(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        populate_by_name=True,
    )

    type: str = Field(min_length=1)
    from_population: str = Field(alias="from", min_length=1)
    to_population: str = Field(alias="to", min_length=1)
    description: str = Field(min_length=1)

StudyPopulations = dict[str, StudyPopulation]


class StudyDesignDocument(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        populate_by_name=True,
    )

    schema_ref: str = Field(alias="$schema", min_length=1)
    schema_version: str = Field(min_length=1)
    study_id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    study_purpose: str = Field(min_length=1)
    populations: StudyPopulations = Field(min_length=1)
    relationships: tuple[StudyRelationship, ...] = ()
    authoritative_for: tuple[str, ...] = Field(min_length=1)
    enrollment_criteria: tuple[str, ...] = ()
    follow_up_timepoints: tuple[str, ...] = ()
    outcomes: tuple[str, ...] = ()
    specimen_domains: tuple[str, ...] = ()
    linkage_rules: tuple[str, ...] = ()
    terminology: dict[str, str] = Field(default_factory=dict)
    analysis_constraints: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_relationship_populations(self) -> "StudyDesignDocument":
        known_populations = self.populations.keys()
        if any(
            relationship.from_population not in known_populations
            or relationship.to_population not in known_populations
            for relationship in self.relationships
        ):
            raise ValueError("relationships must reference defined populations")
        return self


class LocalStudyDesign:
    def __init__(self, document: StudyDesignDocument, *, source_path: Path) -> None:
        self._document = document
        self.source_path = source_path

    @classmethod
    def from_root(cls, root: Path) -> "LocalStudyDesign":
        resolved = Path(root).expanduser().resolve()
        files = [p for p in resolved.glob("*" + _DESIGN_SUFFIX) if p.is_file() and not p.is_symlink()]
        if len(files) != 1:
            raise ValueError(f"Study design path must contain one design document: {resolved}")
        return cls.from_path(files[0])

    @classmethod
    def from_path(cls, path: Path) -> "LocalStudyDesign":
        resolved = Path(path).expanduser().resolve()
        try:
            payload = json.loads(resolved.read_text(encoding="utf-8"))
            document = StudyDesignDocument.model_validate(payload)
        except (OSError, json.JSONDecodeError, TypeError, ValidationError, ValueError) as error:
            raise ValueError(
                f"Study design path must contain a valid document: {resolved}"
            ) from error
        return cls(document, source_path=resolved)

    @property
    def study_id(self) -> str:
        return self._document.study_id

    @property
    def label(self) -> str:
        return self._document.label

    @property
    def document(self) -> StudyDesignDocument:
        return self._document

    def render_context(self) -> str:
        populations = " ".join(
            f"{p.canonical_label} ({', '.join(p.aliases)}): {p.definition}"
            for p in self._document.populations.values()
        )
        relationships = " ".join(
            relationship.description
            for relationship in self._document.relationships
        )
        authoritative_for = ", ".join(self._document.authoritative_for)
        return (
            "Authoritative study design for the active study "
            f"{self._document.label} ({self._document.study_id}): "
            f"{self._document.study_purpose} "
            f"{populations} "
            f"Relationship: {relationships} "
            f"Use this design as authoritative for: {authoritative_for}."
        )


__all__ = [
    "LocalStudyDesign",
    "StudyDesignDocument",
    "StudyPopulation",
    "StudyPopulations",
    "StudyRelationship",
]
