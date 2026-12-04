"""Pydantic schemas eligibility evaluation (1.3_Gatekeeper) & scoring (1.5_Advisor)"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

EligibilityVerdict = Literal["ELIGIBLE", "CONDITIONAL_REVIEW", "INELIGIBLE"]
EntryTrack = Literal["bac", "prepa", "licence", "passerelle"]
SchoolScopeFilter = Literal["all", "iit", "isb", "isa"]


class SubjectGradeInput(BaseModel):
    """Single academic subject grade (declared in chat/form or confirmed via VLM transcript)."""

    subject_name: str = Field(..., min_length=1, max_length=128)
    grade: float = Field(..., ge=0.0)
    grade_scale: float = Field(default=20.0, gt=0.0)
    coefficient: float | None = Field(default=None, gt=0.0, le=20.0)
    entry_source: str | None = Field(default=None, max_length=32)

    @field_validator("subject_name")
    @classmethod
    def _strip_subject_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("subject_name must not be empty.")
        return cleaned

    @model_validator(mode="after")
    def _validate_grade_within_scale(self) -> SubjectGradeInput:
        if self.grade > self.grade_scale:
            raise ValueError(
                f"grade ({self.grade}) cannot exceed grade_scale ({self.grade_scale})."
            )
        return self

    def normalized_grade_out_of_20(self) -> float:
        """Convert grade onto the standard Tunisian /20 scale."""
        scaled = (self.grade / self.grade_scale) * 20.0
        return round(max(0.0, min(20.0, scaled)), 2)


class EligibilityEvaluationRequest(BaseModel):
    """Input payload for POST /api/v1/orientation/evaluate-eligibility (SA-79).

    Supports both anonymous Give-or-Keep orientation evaluations (supplying academic facts
    directly) and authenticated candidate evaluations (optionally loading persisted profile
    and VLM-confirmed grades via ``candidate_id``).
    """

    candidate_id: UUID | None = Field(
        default=None,
        description="Optional candidate UUID (requires authenticated self or staff JWT).",
    )
    entry_track: EntryTrack | None = Field(
        default=None,
        description="Entry track: bac, prepa, licence, or passerelle (auto-inferred if omitted).",
    )
    current_diploma_level: str | None = Field(
        default=None,
        max_length=64,
        description="Current academic level, e.g. BAC, PREPA, L3, LICENCE, BAC+3, DUT.",
    )
    bac_section: str | None = Field(
        default=None,
        max_length=64,
        description="Tunisian Bac section, e.g. Mathématiques, Sciences Exp, Info, Eco/Gestion.",
    )
    diploma_specialty: str | None = Field(
        default=None,
        max_length=128,
        description="University or Prepa specialty for passerelle/licence/prepa tracks.",
    )
    general_average: float | None = Field(
        default=None,
        ge=0.0,
        le=20.0,
        description="Overall academic average on /20 scale.",
    )
    subjects: list[SubjectGradeInput] = Field(
        default_factory=list,
        description="Optional per-subject grades & coefficients for 1.5_Advisor scoring.",
    )
    interests: list[str] = Field(
        default_factory=list,
        description="Declared academic or career domain interests (FR / EN / Derja).",
    )
    school_scope: SchoolScopeFilter = Field(
        default="all",
        description="Filter evaluation by school: all, iit, isb, or isa.",
    )
    target_program_codes: list[str] = Field(
        default_factory=list,
        description="Optional subset of official core.program.code values to evaluate.",
    )
    top_n: int = Field(
        default=3,
        ge=1,
        le=10,
        description="Maximum number of top recommended tracks returned by 1.5_Advisor.",
    )

    @field_validator("school_scope", mode="before")
    @classmethod
    def _normalize_school_scope(cls, value: str | None) -> str:
        if value is None:
            return "all"
        cleaned = str(value).strip().lower()
        return cleaned or "all"

    @field_validator("entry_track", mode="before")
    @classmethod
    def _normalize_entry_track(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip().lower()
        return cleaned or None

    @field_validator("target_program_codes", mode="before")
    @classmethod
    def _normalize_program_codes(cls, value: list[str] | None) -> list[str]:
        if not value:
            return []
        return [str(code).strip().upper() for code in value if str(code).strip()]


class RuleCheckResult(BaseModel):
    """Single deterministic prerequisite check produced by 1.3_Gatekeeper."""

    rule_name: Literal[
        "entry_track",
        "allowed_bac_sections",
        "min_degree_level",
        "passerelle_eligible",
        "diploma_specialty",
        "min_average_threshold",
        "additional_requirement",
    ]
    passed: bool | None = Field(
        default=None,
        description="True=satisfied, False=failed, None=requires manual review/missing info.",
    )
    expected: str
    actual: str
    detail: str
    source_document: str


class ProgramGatekeeperResult(BaseModel):
    """Deterministic 1.3_Gatekeeper eligibility verdict for a single official program."""

    model_config = ConfigDict(from_attributes=True)

    program_id: UUID
    program_code: str
    program_title: str
    school_code: str
    degree_level: str
    verdict: EligibilityVerdict
    matched_entry_track: str | None = None
    matched_required_diploma: str | None = None
    min_average_threshold: float | None = None
    allowed_bac_sections: list[str] = Field(default_factory=list)
    min_degree_level: str
    passerelle_eligible: bool = False
    rule_checks: list[RuleCheckResult] = Field(default_factory=list)
    summary_reason: str
    source_document: str


class CriterionScoreBreakdown(BaseModel):
    """Transparent per-criterion contribution inside 1.5_Advisor score_compatibilite()."""

    criterion: Literal[
        "subject_alignment",
        "general_average",
        "domain_interests",
        "eligibility_alignment",
    ]
    weight: float = Field(..., ge=0.0, le=1.0)
    raw_score: float = Field(..., ge=0.0, le=100.0)
    weighted_points: float = Field(..., ge=0.0, le=100.0)
    detail: str


class SubjectMatchDetail(BaseModel):
    """Breakdown of how an individual subject grade factored into compatibility scoring."""

    subject_name: str
    normalized_subject: str
    grade_out_of_20: float = Field(..., ge=0.0, le=20.0)
    effective_weight: float = Field(..., gt=0.0)
    relevant_to_program: bool


class ProgramCompatibilityRecommendation(BaseModel):
    """Ranked track recommendation produced by 1.5_Advisor score_compatibilite()."""

    rank: int = Field(..., ge=1)
    program_id: UUID
    program_code: str
    program_title: str
    school_code: str
    degree_level: str
    degree_title: str
    duration_years: int
    eligibility_verdict: EligibilityVerdict
    compatibility_score: float = Field(..., ge=0.0, le=100.0)
    score_breakdown: list[CriterionScoreBreakdown] = Field(default_factory=list)
    subject_matches: list[SubjectMatchDetail] = Field(default_factory=list)
    explanation: str
    source_document: str


class EligibilityEvaluationResponse(BaseModel):
    """Full response returned by POST /api/v1/orientation/evaluate-eligibility (SA-79)."""

    overall_status: EligibilityVerdict
    normalized_entry_track: EntryTrack
    normalized_bac_section: str | None = None
    evaluated_average: float | None = None
    total_programs_evaluated: int = 0
    eligible_count: int = 0
    conditional_review_count: int = 0
    ineligible_count: int = 0
    recommendations: list[ProgramCompatibilityRecommendation] = Field(default_factory=list)
    gatekeeper_results: list[ProgramGatekeeperResult] = Field(default_factory=list)
    missing_profile_fields: list[str] = Field(default_factory=list)
    hitl_notice: str = (
        "Pré-évaluation indicative générée à partir des règles officielles du catalogue NAU "
        "(1.3_Gatekeeper & 1.5_Advisor). La décision finale d'admission (ADMITTED / WAITLIST / "
        "REJECTED) appartient exclusivement au NAU Responsable humain."
    )
