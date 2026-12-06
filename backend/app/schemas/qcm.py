"""Pydantic v2 request and response schemas for adaptive QCM sessions & evaluation (SA-87/SA-88)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.agent import SchoolCodeLower
from app.services.qcm_bank_service import (
    QcmCategory,
    QcmDifficulty,
    QcmFiliere,
    QcmOptionKey,
)

QcmSessionStatus = Literal["IN_PROGRESS", "SUBMITTED"]

HITL_QCM_NOTICE = (
    "Ce QCM est un outil de préparation à l'entretien destiné au Responsable NAU humain. "
    "Aucune IA n'émet de décision d'admission (ADMITTED, WAITLIST ou REJECTED)."
)

HITL_QCM_EVALUATION_NOTICE = (
    "Ce bilan QCM est exclusivement une aide à la préparation d'entretien destinée au "
    "Responsable NAU humain. Aucune IA n'émet de décision d'admission "
    "(ADMITTED, WAITLIST ou REJECTED)."
)


class QcmQuestionPublic(BaseModel):
    """Candidate-facing question projection — strictly excludes correct_option & explanation."""

    model_config = ConfigDict(extra="forbid")

    id: str
    school_code: SchoolCodeLower
    filiere: QcmFiliere
    track_category: QcmCategory
    difficulty: QcmDifficulty
    question_text: str
    options: dict[QcmOptionKey, str]


class QcmSessionStartRequest(BaseModel):
    """Request payload for POST /api/v1/qcm/sessions/start."""

    model_config = ConfigDict(extra="forbid")

    school_code: SchoolCodeLower
    question_count: int = Field(default=8, ge=5, le=10)
    filiere: QcmFiliere | None = None
    seed: int | None = None


class QcmAnswerRequest(BaseModel):
    """Single answer payload for POST /api/v1/qcm/sessions/{session_id}/answer."""

    model_config = ConfigDict(extra="forbid")

    question_id: str = Field(..., min_length=1, max_length=128)
    selected_option: QcmOptionKey


class QcmSubmitRequest(BaseModel):
    """Optional batch answers payload for POST /api/v1/qcm/sessions/{session_id}/submit."""

    model_config = ConfigDict(extra="forbid")

    answers: list[QcmAnswerRequest] | None = None


class QcmCategoryScore(BaseModel):
    """Per-category grading breakdown (SA-88)."""

    model_config = ConfigDict(extra="forbid")

    category: QcmCategory
    label_fr: str
    correct_count: int = Field(..., ge=0)
    total_questions: int = Field(..., ge=0)
    score_pct: float | None = Field(default=None, ge=0.0, le=100.0)


class QcmDifficultyScore(BaseModel):
    """Per-difficulty grading breakdown (SA-88)."""

    model_config = ConfigDict(extra="forbid")

    difficulty: QcmDifficulty
    correct_count: int = Field(..., ge=0)
    total_questions: int = Field(..., ge=0)
    score_pct: float | None = Field(default=None, ge=0.0, le=100.0)


class QcmDiagnosticSummary(BaseModel):
    """Qualitative interview-prep diagnostic for the human NAU Responsable (SA-88 HITL)."""

    model_config = ConfigDict(extra="forbid")

    strengths: list[str]
    areas_to_probe_in_interview: list[str]
    summary_text: str
    is_admission_decision: Literal[False] = False
    admission_decision: Literal[None] = None
    hitl_notice: str = HITL_QCM_EVALUATION_NOTICE


class QcmCandidateEvaluationSummary(BaseModel):
    """Candidate-safe post-submission summary strictly excluding answer keys."""

    model_config = ConfigDict(extra="forbid")

    score_pct: float = Field(..., ge=0.0, le=100.0)
    correct_count: int = Field(..., ge=0)
    total_questions: int = Field(..., ge=1)
    category_scores: dict[QcmCategory, QcmCategoryScore]
    strengths: list[str]
    is_admission_decision: Literal[False] = False
    hitl_notice: str = HITL_QCM_EVALUATION_NOTICE


class QcmSessionResponse(BaseModel):
    """Session progress & post-submission summary returned to the authenticated candidate."""

    model_config = ConfigDict(extra="forbid")

    session_id: UUID
    candidate_id: UUID
    dossier_id: UUID
    preinscription_id: UUID
    school_code: SchoolCodeLower
    status: QcmSessionStatus
    total_questions: int = Field(..., ge=5, le=10)
    answered_count: int = Field(..., ge=0)
    current_difficulty: QcmDifficulty
    current_question: QcmQuestionPublic | None = None
    asked_questions: list[QcmQuestionPublic] = Field(default_factory=list)
    answered_question_ids: list[str] = Field(default_factory=list)
    started_at: datetime
    updated_at: datetime
    submitted_at: datetime | None = None
    qcm_result_id: UUID | None = None
    score_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    candidate_status: str
    hitl_notice: str = HITL_QCM_NOTICE
    evaluation_summary: QcmCandidateEvaluationSummary | None = None


class QcmEvaluateRequest(BaseModel):
    """Request payload for POST /api/v1/qcm/evaluate (SA-88)."""

    model_config = ConfigDict(extra="forbid")

    school_code: SchoolCodeLower
    answers: list[QcmAnswerRequest] = Field(..., min_length=1, max_length=50)
    session_id: UUID | None = None
    filiere: QcmFiliere | None = None


class QcmCandidateEvaluationResponse(BaseModel):
    """Response returned to the candidate after automated QCM grading & persistence (SA-88)."""

    model_config = ConfigDict(extra="forbid")

    qcm_result_id: UUID
    candidate_id: UUID
    dossier_id: UUID
    preinscription_id: UUID
    school_code: SchoolCodeLower
    score_pct: float = Field(..., ge=0.0, le=100.0)
    correct_count: int = Field(..., ge=0)
    total_questions: int = Field(..., ge=1)
    category_scores: dict[QcmCategory, QcmCategoryScore]
    difficulty_breakdown: dict[QcmDifficulty, QcmDifficultyScore]
    diagnostic: QcmDiagnosticSummary
    candidate_status: str
    profile_updated: bool
    completed_at: datetime
    hitl_notice: str = HITL_QCM_EVALUATION_NOTICE


class QcmResponsableReportResponse(BaseModel):
    """Structured QCM evaluation report & interview brief for human NAU Responsable (SA-88)."""

    model_config = ConfigDict(extra="forbid")

    qcm_result_id: UUID
    candidate_id: UUID
    dossier_id: UUID
    school_code: SchoolCodeLower
    candidate_status: str
    score_pct: float = Field(..., ge=0.0, le=100.0)
    correct_count: int = Field(..., ge=0)
    total_questions: int = Field(..., ge=1)
    category_scores: dict[QcmCategory, QcmCategoryScore]
    difficulty_breakdown: dict[QcmDifficulty, QcmDifficultyScore]
    diagnostic: QcmDiagnosticSummary
    completed_at: datetime
    evaluated_at: datetime
    hitl_notice: str = HITL_QCM_EVALUATION_NOTICE
