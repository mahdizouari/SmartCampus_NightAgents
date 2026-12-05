"""Pydantic v2 request and response schemas for interactive adaptive QCM sessions (SA-87)."""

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
