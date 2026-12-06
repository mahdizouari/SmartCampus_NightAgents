"""Pydantic v2 schemas for SA-80 student orientation reports & 1-page executive briefs."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.agent import CandidateStatus, SchoolCodeLower
from app.schemas.eligibility import (
    EligibilityVerdict,
    ProgramCompatibilityRecommendation,
    RuleCheckResult,
)

SchoolCodeUpper = Literal["IIT", "ISB", "ISA"]
HumanDecisionValue = Literal["ADMITTED", "WAITLIST", "REJECTED"]

HITL_REPORT_NOTICE = (
    "Rapport indicatif généré à partir du catalogue officiel NAU et des données du candidat "
    "(1.3_Gatekeeper & 1.5_Advisor). La décision finale d'admission (ADMITTED / WAITLIST / "
    "REJECTED) appartient exclusivement au NAU Responsable humain."
)

HITL_BRIEF_NOTICE = (
    "Fiche synthétique d'aide à la décision (VISION 1.6_Registrar). Ce document fournit des "
    "indicateurs objectifs et pistes d'entretien sans jamais statuer sur l'admission : seule "
    "la signature humaine du NAU Responsable fixe ADMITTED, WAITLIST ou REJECTED."
)


class AcademicProfileSnapshot(BaseModel):
    """Consolidated candidate academic profile combining declared facts & VLM extraction."""

    current_education_level: str | None = None
    current_specialty: str | None = None
    bac_section: str | None = None
    declared_overall_avg: float | None = None
    extracted_overall_avg: float | None = None
    interests: list[str] = Field(default_factory=list)
    preferred_language: str | None = None
    summary: str = ""


class GradeComparisonItem(BaseModel):
    """Declared vs. VLM-extracted subject grade comparison for transparency & RH audit."""

    subject_name: str
    diploma_stage: str | None = None
    declared_grade: float | None = None
    extracted_grade: float | None = None
    grade_scale: float = 20.0
    coefficient: float | None = None
    confidence_score: float | None = Field(default=None, ge=0.0, le=1.0)
    entry_source: str | None = None
    delta: float | None = None
    discrepancy_flagged: bool = False


class ProgramEligibilitySummary(BaseModel):
    """Compact per-program eligibility rule check summary for the student report."""

    program_id: UUID
    program_code: str
    program_title: str
    school_code: str
    verdict: EligibilityVerdict
    matched_entry_track: str | None = None
    min_average_threshold: float | None = None
    summary_reason: str
    rule_checks: list[RuleCheckResult] = Field(default_factory=list)
    source_document: str


class RequiredDocumentItem(BaseModel):
    """Checklist item describing a required or recommended pre-inscription prerequisite."""

    document_code: str
    label: str
    required: bool = True
    status: Literal[
        "MISSING",
        "PENDING",
        "CONFIRMED_BY_STUDENT",
        "MISMATCH_RH",
        "VERIFIED",
        "GRANTED",
        "COMPLETE",
        "UPLOADED",
        "RECOMMENDED",
    ]
    detail: str


class VlmVerificationSummary(BaseModel):
    """Aggregated VLM transcript extraction & verification status (VISION 1.4_Reader)."""

    has_transcript: bool = False
    document_id: UUID | None = None
    document_type: str | None = None
    verification_status: str | None = None
    min_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    overall_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    discrepancy_detected: bool = False
    needs_manual_review: bool = False
    low_confidence_fields: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class QcmCategoryScore(BaseModel):
    """Per-category QCM accuracy breakdown for interview preparation."""

    category: str
    correct: int = Field(default=0, ge=0)
    total: int = Field(default=0, ge=0)
    accuracy_pct: float = Field(default=0.0, ge=0.0, le=100.0)


class QcmBriefSummary(BaseModel):
    """Aggregated adaptive QCM performance from `<school>.qcm_results` (SA-87/SA-88)."""

    completed: bool = False
    school_code: SchoolCodeLower | None = None
    qcm_result_id: UUID | None = None
    score_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    score_out_of_10: float | None = Field(default=None, ge=0.0, le=10.0)
    correct_count: int = Field(default=0, ge=0)
    total_questions: int = Field(default=0, ge=0)
    category_breakdown: list[QcmCategoryScore] = Field(default_factory=list)
    completed_at: datetime | None = None


class InterviewSlotSummary(BaseModel):
    """Scheduled interview slot summary compatible with frontend `CandidateDossier`."""

    date: str
    startTime: str
    status: str
    responsableName: str


class HumanDecisionSummary(BaseModel):
    """Read-only reflection of an already-signed human NAU Responsable decision."""

    decidedBy: str
    decision: HumanDecisionValue
    notes: str
    decidedAt: str


class StudentOrientationReportResponse(BaseModel):
    """Student-facing orientation summary returned by GET /api/v1/orientation/report/{id}."""

    candidate_id: UUID
    candidate_number: str
    candidate_status: CandidateStatus
    school_target: SchoolCodeLower | None = None
    academic_profile: AcademicProfileSnapshot
    overall_eligibility_status: EligibilityVerdict
    shortlist: list[ProgramCompatibilityRecommendation] = Field(default_factory=list)
    eligibility_rules_summary: list[ProgramEligibilitySummary] = Field(default_factory=list)
    grade_comparisons: list[GradeComparisonItem] = Field(default_factory=list)
    required_documents: list[RequiredDocumentItem] = Field(default_factory=list)
    missing_profile_fields: list[str] = Field(default_factory=list)
    generated_at: datetime
    hitl_notice: str = HITL_REPORT_NOTICE


class ResponsableDossierItem(BaseModel):
    """Candidate dossier card aligned verbatim with frontend `CandidateDossier` interface."""

    model_config = ConfigDict(populate_by_name=True)

    id: str
    candidateId: str
    dossierId: str | None = None
    candidateNumber: str
    fullName: str
    email: str
    phone: str = ""
    targetSchool: SchoolCodeUpper
    targetTrack: str
    status: CandidateStatus
    declaredOrientationScore: float | None = None
    releveOcrConfidence: float | None = None
    qcmScore: float | None = None
    qcmScorePct: float | None = None
    qcmTotalQuestions: int | None = None
    interviewSlot: InterviewSlotSummary | None = None
    briefSummary: str | None = None
    humanDecision: HumanDecisionSummary | None = None
    submittedAt: str


class CandidateExecutiveBriefResponse(BaseModel):
    """1-Page Executive Brief returned by GET /api/v1/responsable/dossiers/{id}/brief."""

    brief_id: UUID | None = None
    candidate_id: UUID
    dossier_id: UUID | None = None
    candidate_number: str
    full_name: str
    email: str
    school_code: SchoolCodeLower | None = None
    target_school: SchoolCodeUpper | None = None
    candidate_status: CandidateStatus
    academic_profile: AcademicProfileSnapshot
    vlm_verification: VlmVerificationSummary
    grade_comparisons: list[GradeComparisonItem] = Field(default_factory=list)
    eligibility_verdict: EligibilityVerdict
    top_recommended_tracks: list[ProgramCompatibilityRecommendation] = Field(default_factory=list)
    qcm_summary: QcmBriefSummary
    interview_slot: InterviewSlotSummary | None = None
    interview_talking_points: list[str] = Field(default_factory=list)
    decision_support_flags: list[str] = Field(default_factory=list)
    executive_summary_markdown: str
    existing_human_decision: HumanDecisionSummary | None = None
    generated_by: str = "VISION_1.6"
    generated_at: datetime
    hitl_notice: str = HITL_BRIEF_NOTICE
