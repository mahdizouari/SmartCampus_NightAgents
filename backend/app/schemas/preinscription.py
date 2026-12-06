"""Request and response schemas for candidate pre-inscriptions (SA-82)."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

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
    declared_average: float | None = Field(default=None, ge=0.0, le=20.0)
    declared_bac_section: str | None = Field(default=None, max_length=64)
    declared_diploma_stage: str | None = Field(default=None, max_length=32)
    declared_session_year: str | None = Field(default=None, max_length=32)


class CoherenceCheckRequest(BaseModel):
    """Optional declared pre-inscription fields checked against VLM transcript data."""

    model_config = ConfigDict(extra="forbid")

    declared_average: float | None = Field(default=None, ge=0.0, le=20.0)
    declared_bac_section: str | None = Field(default=None, max_length=64)
    declared_diploma_stage: str | None = Field(default=None, max_length=32)
    declared_session_year: str | None = Field(default=None, max_length=32)


class CoherenceCheckReport(BaseModel):
    """Automated documentary coherence report comparing declared form vs VLM transcript."""

    candidate_id: UUID
    document_id: UUID | None = None
    average_delta: float | None = None
    average_mismatch: bool = False
    section_mismatch: bool = False
    diploma_stage_mismatch: bool = False
    session_year_mismatch: bool = False
    low_confidence_subjects: list[str] = Field(default_factory=list)
    requires_rh_review: bool = False
    verification_status: Literal["CONFIRMED_BY_STUDENT", "VERIFIED", "MISMATCH_RH", "PENDING"]
    discrepancy_reasons: list[str] = Field(default_factory=list)
    is_admission_decision: Literal[False] = False
    hitl_notice: str = (
        "Contrôle documentaire automatisé uniquement : un écart signale le dossier "
        "pour vérification humaine (MISMATCH_RH) et ne prononce jamais de rejet."
    )


class PreinscriptionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    candidate_id: UUID
    program_id: UUID
    school_code: SchoolCode
    dossier_id: UUID
    status: PreinscriptionStatus
    submitted_at: datetime
    coherence_report: CoherenceCheckReport | None = None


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
