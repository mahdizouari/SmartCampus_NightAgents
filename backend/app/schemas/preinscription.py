"""Request and response schemas for candidate pre-inscriptions (SA-82)."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.schemas.eligibility import (
    ProgramCompatibilityRecommendation,
)

SchoolCode = Literal["iit", "isb", "isa"]
PreinscriptionStatus = Literal[
    "PREINSCRIBED",
    "QCM_DONE",
    "SCHEDULED",
    "INTERVIEWED",
    "DECIDED",
    "WITHDRAWN",
]


class PreinscriptionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    program_id: UUID
    school_code: SchoolCode


class PreinscriptionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    candidate_id: UUID
    program_id: UUID
    school_code: SchoolCode
    dossier_id: UUID
    status: PreinscriptionStatus
    submitted_at: datetime


class PreinscriptionListResponse(BaseModel):
    total: int
    items: list[PreinscriptionResponse]


class PreinscriptionPrefillGrade(BaseModel):
    """Verified transcript subject grade prepared for the candidate pre-inscription form."""

    model_config = ConfigDict(from_attributes=True)

    diploma_stage: str
    subject_name: str
    grade_value: float
    grade_scale: float
    coefficient: float | None = None
    entry_source: Literal["VLM_CONFIRMED", "RH_CORRECTED"]
    confidence_score: float | None = None


class PreinscriptionPrefillResponse(BaseModel):
    """Candidate-facing pre-inscription fields and rules-based eligibility evaluation."""

    candidate_id: UUID
    bac_section: str | None = None
    diploma_stage: str | None = None
    general_average: float | None = None
    key_subject_grades: list[PreinscriptionPrefillGrade]
    top_eligible_programs: list[ProgramCompatibilityRecommendation]
    eligibility_status: Literal["ELIGIBLE", "CONDITIONAL_REVIEW", "INELIGIBLE"]
    verification_status: Literal["CONFIRMED_BY_STUDENT", "VERIFIED"]
