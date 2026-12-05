"""Candidate orientation dossier request and response schemas (SA-78)."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.agent import CandidateStatus

OrientationSchool = Literal["iit", "isb", "isa"]


class OrientationSubjectGrade(BaseModel):
    """A candidate-declared grade used for indicative orientation."""

    subject_name: str = Field(..., min_length=1, max_length=128)
    grade: float = Field(..., ge=0.0)
    grade_scale: float = Field(default=20.0, gt=0.0)
    coefficient: float | None = Field(default=None, gt=0.0)

    @field_validator("subject_name")
    @classmethod
    def _strip_subject_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("subject_name must not be empty.")
        return cleaned

    @model_validator(mode="after")
    def _validate_grade_within_scale(self) -> "OrientationSubjectGrade":
        if self.grade > self.grade_scale:
            raise ValueError("grade cannot exceed grade_scale.")
        return self


class OrientationDossierUpsert(BaseModel):
    """Partial orientation profile payload accepted by POST and PATCH."""

    model_config = ConfigDict(extra="forbid")

    diploma_level: str | None = Field(default=None, max_length=64)
    bac_section: str | None = Field(default=None, max_length=64)
    general_average: float | None = Field(default=None, ge=0.0, le=20.0)
    subject_grades: list[OrientationSubjectGrade] | None = None
    target_schools: list[OrientationSchool] | None = None
    preferred_tracks: list[str] | None = None

    @field_validator("diploma_level", "bac_section")
    @classmethod
    def _strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Value must not be empty.")
        return cleaned

    @field_validator("target_schools", mode="before")
    @classmethod
    def _normalize_target_schools(
        cls, value: list[str] | None
    ) -> list[str] | None:
        if value is None:
            return None
        return [str(school).strip().lower() for school in value]

    @field_validator("preferred_tracks", mode="before")
    @classmethod
    def _clean_preferred_tracks(
        cls, value: list[str] | None
    ) -> list[str] | None:
        if value is None:
            return None
        cleaned = [str(track).strip() for track in value]
        if any(not track for track in cleaned):
            raise ValueError("preferred_tracks entries must not be empty.")
        if any(len(track) > 128 for track in cleaned):
            raise ValueError("preferred_tracks entries must be at most 128 characters.")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("preferred_tracks entries must be unique.")
        return cleaned

    @model_validator(mode="after")
    def _validate_unique_subjects(self) -> "OrientationDossierUpsert":
        if self.subject_grades is not None:
            names = [grade.subject_name.casefold() for grade in self.subject_grades]
            if len(set(names)) != len(names):
                raise ValueError("subject_grades entries must have unique subject_name values.")
        if self.target_schools is not None and len(set(self.target_schools)) != len(
            self.target_schools
        ):
            raise ValueError("target_schools entries must be unique.")
        return self


class OrientationDossierResponse(BaseModel):
    """Orientation profile returned for the authenticated candidate or guest session."""

    actor_stage: Literal["VISITOR", "CANDIDATE"]
    session_id: UUID | None = None
    candidate_id: UUID | None = None
    status: CandidateStatus
    diploma_level: str | None = None
    bac_section: str | None = None
    general_average: float | None = None
    subject_grades: list[OrientationSubjectGrade] = Field(default_factory=list)
    target_schools: list[OrientationSchool] = Field(default_factory=list)
    preferred_tracks: list[str] = Field(default_factory=list)
