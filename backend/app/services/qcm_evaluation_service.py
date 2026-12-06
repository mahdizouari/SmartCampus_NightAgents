"""Automated QCM evaluation and interview-prep diagnostic summary service (SA-88 / #75).

Grades submitted candidate QCM responses deterministically against the official SA-86
question bank (`qcm_bank_service.py`), computes global and per-category / per-difficulty
scores, persists `<school>.qcm_results` + `core.candidate_profile.facts`, transitions
the candidate lifecycle to `QCM_DONE`, and builds a qualitative interview-preparation
diagnostic strictly for the human **NAU Responsable** (HITL).

Governance (Non-Negotiable):
- Humans decide admissions (HITL): this service NEVER emits or triggers `ADMITTED`,
  `WAITLIST`, or `REJECTED`. Every summary explicitly states it is an interview aid only.
- Strict anti-IDOR ownership for candidates and fail-closed `school_scope` isolation
  for `Responsable` staff endpoints.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import CurrentActor, is_candidate_role
from app.models.preinscription import Preinscription
from app.models.schools import SCHOOL_MODELS
from app.models.users import AuditLog, Candidate, CandidateProfile
from app.schemas.agent import SchoolCodeLower, assert_vision_status_transition_allowed
from app.schemas.qcm import (
    HITL_QCM_EVALUATION_NOTICE,
    QcmAnswerRequest,
    QcmCandidateEvaluationResponse,
    QcmCandidateEvaluationSummary,
    QcmCategoryScore,
    QcmDiagnosticSummary,
    QcmDifficultyScore,
    QcmEvaluateRequest,
    QcmResponsableReportResponse,
)
from app.services.qcm_bank_service import (
    QCM_CATEGORIES,
    QCM_DIFFICULTIES,
    QCM_FILIERES_BY_SCHOOL,
    QcmCategory,
    QcmDifficulty,
    QcmOptionKey,
    QcmQuestion,
    QcmSchoolCode,
    query_question_bank,
)
from app.services.vision_supervisor import (
    build_outbox_handoff_spec,
    enqueue_jarvis_outbox_event,
)

logger = logging.getLogger(__name__)

_VALID_OPTION_KEYS = frozenset({"A", "B", "C", "D"})
FORBIDDEN_ADMISSION_DECISIONS = frozenset({"ADMITTED", "WAITLIST", "REJECTED"})

CATEGORY_LABELS_FR: dict[QcmCategory, str] = {
    "logical_reasoning": "Raisonnement logique",
    "domain_prerequisites": "Prérequis académiques",
    "academic_motivation": "Motivation académique",
}

_CATEGORY_PROBE_GUIDANCE_FR: dict[QcmCategory, str] = {
    "logical_reasoning": (
        "Vérifier la démarche de résolution de problèmes sur un cas concret lors de l'entretien"
    ),
    "domain_prerequisites": (
        "Approfondir en entretien les bases académiques et prérequis attendus de la filière"
    ),
    "academic_motivation": (
        "Clarifier le projet d'études, les attentes vis-à-vis de la filière et "
        "la motivation en entretien"
    ),
}

_SCHOOL_LABELS_UPPER: dict[str, str] = {
    "iit": "IIT",
    "isb": "ISB",
    "isa": "ISA",
}


@dataclass(frozen=True)
class QcmGradingResult:
    """Deterministic grading output computed strictly against the official SA-86 answer key."""

    school_code: QcmSchoolCode
    total_questions: int
    correct_count: int
    score_pct: float
    category_scores: dict[QcmCategory, QcmCategoryScore]
    difficulty_breakdown: dict[QcmDifficulty, QcmDifficultyScore]
    graded_answers: list[dict[str, Any]]
    filieres_covered: tuple[str, ...]


def _extract_answer_pair(item: QcmAnswerRequest | Mapping[str, Any]) -> tuple[str, str, str | None]:
    if isinstance(item, QcmAnswerRequest):
        return item.question_id.strip(), item.selected_option, None
    if isinstance(item, Mapping):
        qid = str(item.get("question_id") or "").strip()
        opt = str(item.get("selected_option") or "").strip().upper()
        raw_ts = item.get("answered_at")
        answered_at = str(raw_ts) if raw_ts else None
        return qid, opt, answered_at
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail={
            "error_code": "INVALID_ANSWER_PAYLOAD",
            "message": "Each submitted QCM answer must provide question_id and selected_option.",
        },
    )


def grade_qcm_answers(
    school_code: QcmSchoolCode,
    submitted_answers: Sequence[QcmAnswerRequest | Mapping[str, Any]],
) -> QcmGradingResult:
    """Grade candidate QCM answers strictly against the official SA-86 question bank."""
    if not submitted_answers:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "QCM_EMPTY_ANSWERS",
                "message": "At least one QCM answer is required for evaluation.",
            },
        )

    pool: tuple[QcmQuestion, ...] = query_question_bank(school_code=school_code)
    bank_by_id: dict[str, QcmQuestion] = {q.id: q for q in pool}

    seen_ids: set[str] = set()
    graded_answers: list[dict[str, Any]] = []
    cat_totals: dict[str, int] = dict.fromkeys(QCM_CATEGORIES, 0)
    cat_correct: dict[str, int] = dict.fromkeys(QCM_CATEGORIES, 0)
    diff_totals: dict[str, int] = dict.fromkeys(QCM_DIFFICULTIES, 0)
    diff_correct: dict[str, int] = dict.fromkeys(QCM_DIFFICULTIES, 0)
    filieres_seen: list[str] = []
    now_iso = datetime.now(UTC).isoformat()

    for item in submitted_answers:
        question_id, selected_raw, answered_at = _extract_answer_pair(item)
        if not question_id or question_id not in bank_by_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "error_code": "UNKNOWN_OR_CROSS_SCHOOL_QUESTION",
                    "message": (
                        f"Question '{question_id}' does not belong to the validated "
                        f"{school_code.upper()} QCM bank."
                    ),
                },
            )
        if question_id in seen_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "error_code": "DUPLICATE_QUESTION_ID",
                    "message": f"Duplicate answer submitted for question '{question_id}'.",
                },
            )
        if selected_raw not in _VALID_OPTION_KEYS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "error_code": "INVALID_OPTION_KEY",
                    "message": "selected_option must be one of A, B, C, or D.",
                },
            )

        seen_ids.add(question_id)
        question = bank_by_id[question_id]
        selected_option: QcmOptionKey = selected_raw  # type: ignore[assignment]
        # Never trust any client-supplied correctness flag — always recompute against answer key
        is_correct = selected_option == question.correct_option

        cat_totals[question.track_category] += 1
        diff_totals[question.difficulty] += 1
        if is_correct:
            cat_correct[question.track_category] += 1
            diff_correct[question.difficulty] += 1

        if question.filiere not in filieres_seen:
            filieres_seen.append(question.filiere)

        graded_answers.append(
            {
                "question_id": question.id,
                "selected_option": selected_option,
                "difficulty": question.difficulty,
                "track_category": question.track_category,
                "filiere": question.filiere,
                "is_correct": is_correct,
                "answered_at": answered_at or now_iso,
            }
        )

    total_questions = len(graded_answers)
    correct_count = sum(1 for entry in graded_answers if entry["is_correct"])
    score_pct = round((correct_count / total_questions) * 100.0, 2)

    category_scores: dict[QcmCategory, QcmCategoryScore] = {}
    for cat in QCM_CATEGORIES:
        cat_key: QcmCategory = cat  # type: ignore[assignment]
        tot = cat_totals[cat]
        corr = cat_correct[cat]
        pct = round((corr / tot) * 100.0, 2) if tot > 0 else None
        category_scores[cat_key] = QcmCategoryScore(
            category=cat_key,
            label_fr=CATEGORY_LABELS_FR[cat_key],
            correct_count=corr,
            total_questions=tot,
            score_pct=pct,
        )

    difficulty_breakdown: dict[QcmDifficulty, QcmDifficultyScore] = {}
    for diff in QCM_DIFFICULTIES:
        diff_key: QcmDifficulty = diff  # type: ignore[assignment]
        tot = diff_totals[diff]
        corr = diff_correct[diff]
        pct = round((corr / tot) * 100.0, 2) if tot > 0 else None
        difficulty_breakdown[diff_key] = QcmDifficultyScore(
            difficulty=diff_key,
            correct_count=corr,
            total_questions=tot,
            score_pct=pct,
        )

    return QcmGradingResult(
        school_code=school_code,
        total_questions=total_questions,
        correct_count=correct_count,
        score_pct=score_pct,
        category_scores=category_scores,
        difficulty_breakdown=difficulty_breakdown,
        graded_answers=graded_answers,
        filieres_covered=tuple(filieres_seen),
    )


def build_qcm_diagnostic_summary(
    grading: QcmGradingResult,
    *,
    filiere: str | None = None,
) -> QcmDiagnosticSummary:
    """Build deterministic HITL interview-preparation diagnostic (never an admission decision)."""
    evaluated_cats = [
        cat_score for cat_score in grading.category_scores.values() if cat_score.total_questions > 0
    ]
    strengths: list[str] = []
    areas_to_probe: list[str] = []

    for cat_score in evaluated_cats:
        pct = cat_score.score_pct if cat_score.score_pct is not None else 0.0
        ratio = f"{cat_score.correct_count}/{cat_score.total_questions}"
        if pct >= 70.0:
            strengths.append(f"Maîtrise solide en {cat_score.label_fr} ({pct:.1f} %, {ratio}).")
        elif pct < 60.0:
            guidance = _CATEGORY_PROBE_GUIDANCE_FR[cat_score.category]
            areas_to_probe.append(f"{guidance} ({pct:.1f} %, {ratio}).")

    hard_stats = grading.difficulty_breakdown.get("hard")
    if (
        hard_stats is not None
        and hard_stats.total_questions > 0
        and hard_stats.score_pct is not None
        and hard_stats.score_pct >= 66.0
    ):
        strengths.append(
            f"Bonne réussite sur les questions de niveau avancé "
            f"({hard_stats.score_pct:.1f} %, {hard_stats.correct_count}/"
            f"{hard_stats.total_questions})."
        )

    if not strengths:
        best_cat = max(evaluated_cats, key=lambda c: c.score_pct or 0.0)
        best_pct = best_cat.score_pct or 0.0
        if best_pct >= 50.0:
            strengths.append(
                f"Bases intermédiaires observées en {best_cat.label_fr} "
                f"({best_pct:.1f} %, {best_cat.correct_count}/{best_cat.total_questions})."
            )
        else:
            strengths.append(
                f"Évaluation complète réalisée ({grading.total_questions} questions) "
                "fournissant des repères ciblés pour l'entretien humain."
            )

    missing_cats = [
        cat_score
        for cat_score in grading.category_scores.values()
        if cat_score.total_questions == 0
    ]
    for missing in missing_cats:
        areas_to_probe.append(
            f"Axe {missing.label_fr} non couvert dans cet extrait : "
            "à explorer oralement lors de l'entretien."
        )

    if not areas_to_probe:
        areas_to_probe.append(
            "Approfondir la cohérence du projet académique, les expériences pratiques "
            "et les objectifs professionnels lors de l'entretien individuel."
        )

    school_upper = _SCHOOL_LABELS_UPPER.get(grading.school_code, grading.school_code.upper())
    best_cat = max(evaluated_cats, key=lambda c: c.score_pct or 0.0)
    filiere_clause = f" (filière {filiere})" if filiere else ""
    summary_text = (
        f"Bilan QCM {school_upper}{filiere_clause} : {grading.score_pct:.1f} % "
        f"({grading.correct_count}/{grading.total_questions} réponses exactes). "
        f"Point fort principal : {best_cat.label_fr} ({best_cat.score_pct or 0.0:.1f} %). "
        "Synthèse préparatoire destinée uniquement à éclairer l'entretien du "
        "Responsable NAU humain."
    )

    return QcmDiagnosticSummary(
        strengths=strengths,
        areas_to_probe_in_interview=areas_to_probe,
        summary_text=summary_text,
        is_admission_decision=False,
        admission_decision=None,
        hitl_notice=HITL_QCM_EVALUATION_NOTICE,
    )


def build_candidate_evaluation_summary(
    grading: QcmGradingResult,
    diagnostic: QcmDiagnosticSummary,
) -> QcmCandidateEvaluationSummary:
    """Build candidate-safe evaluation summary strictly free of answer keys."""
    return QcmCandidateEvaluationSummary(
        score_pct=grading.score_pct,
        correct_count=grading.correct_count,
        total_questions=grading.total_questions,
        category_scores=grading.category_scores,
        strengths=list(diagnostic.strengths),
        is_admission_decision=False,
        hitl_notice=HITL_QCM_EVALUATION_NOTICE,
    )


def _candidate_identity(actor: CurrentActor) -> tuple[UUID, UUID]:
    if not is_candidate_role(actor.role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only authenticated candidates can submit QCM evaluations.",
        )
    try:
        candidate_id = UUID(str(actor.candidate_id))
        account_id = UUID(actor.account_id)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The authenticated account is not linked to a candidate profile.",
        ) from exc
    return candidate_id, account_id


async def _load_owned_candidate(
    db: AsyncSession,
    actor: CurrentActor,
    *,
    for_update: bool = False,
) -> Candidate:
    candidate_id, account_id = _candidate_identity(actor)
    stmt = select(Candidate).where(Candidate.id == candidate_id)
    if for_update:
        stmt = stmt.with_for_update()
    res = await db.execute(stmt)
    candidate = res.scalar_one_or_none()
    if candidate is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Candidate profile not found.",
        )
    if candidate.account_id != account_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Candidates can only evaluate their own QCM attempts.",
        )
    return candidate


def _assert_responsable_school_scope(actor: CurrentActor, school_code: str) -> None:
    """Enforce fail-closed school_scope isolation for human NAU Responsable access."""
    role = (actor.role or "").strip().lower()
    if role == "responsable":
        actor_scope = (actor.school_scope or "").strip().lower()
        if not actor_scope or actor_scope != school_code.lower():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "SCHOOL_SCOPE_FORBIDDEN",
                    "message": (
                        f"Access denied: your school scope ('{actor_scope or 'unset'}') "
                        f"cannot inspect {school_code.upper()} QCM reports."
                    ),
                },
            )
        return
    if role in {"admin", "direction"}:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Only authorized NAU staff can access Responsable QCM diagnostic reports.",
    )


def _serialize_category_scores(
    category_scores: dict[QcmCategory, QcmCategoryScore],
) -> dict[str, dict[str, Any]]:
    return {cat: score.model_dump() for cat, score in category_scores.items()}


def _serialize_difficulty_scores(
    difficulty_breakdown: dict[QcmDifficulty, QcmDifficultyScore],
) -> dict[str, dict[str, Any]]:
    return {diff: score.model_dump() for diff, score in difficulty_breakdown.items()}


def build_qcm_profile_snapshot(
    *,
    school_code: SchoolCodeLower,
    qcm_result_id: UUID,
    grading: QcmGradingResult,
    diagnostic: QcmDiagnosticSummary,
    evaluated_at: datetime,
) -> dict[str, Any]:
    """Build the canonical CandidateProfile.facts snapshot for a completed QCM."""
    return {
        "qcm_result_id": str(qcm_result_id),
        "school_code": school_code,
        "score_pct": grading.score_pct,
        "correct_count": grading.correct_count,
        "total_questions": grading.total_questions,
        "category_scores": _serialize_category_scores(grading.category_scores),
        "difficulty_breakdown": _serialize_difficulty_scores(grading.difficulty_breakdown),
        "diagnostic": diagnostic.model_dump(),
        "evaluated_at": evaluated_at.isoformat(),
    }


async def upsert_candidate_profile_qcm_facts(
    db: AsyncSession,
    *,
    candidate_id: UUID,
    school_code: SchoolCodeLower,
    qcm_result_id: UUID,
    grading: QcmGradingResult,
    diagnostic: QcmDiagnosticSummary,
    evaluated_at: datetime,
) -> dict[str, Any]:
    """Sync CandidateProfile.facts['qcm_evaluation'] and per-school snapshots."""
    qcm_snapshot = build_qcm_profile_snapshot(
        school_code=school_code,
        qcm_result_id=qcm_result_id,
        grading=grading,
        diagnostic=diagnostic,
        evaluated_at=evaluated_at,
    )
    profile = await db.get(CandidateProfile, candidate_id)
    if profile is None:
        profile = CandidateProfile(
            candidate_id=candidate_id,
            facts={
                "qcm_evaluation": qcm_snapshot,
                "qcm_evaluations_by_school": {school_code: qcm_snapshot},
            },
            summary="",
            updated_at=evaluated_at,
        )
        db.add(profile)
    else:
        updated_facts = dict(profile.facts or {})
        by_school = dict(updated_facts.get("qcm_evaluations_by_school") or {})
        by_school[school_code] = qcm_snapshot
        updated_facts["qcm_evaluation"] = qcm_snapshot
        updated_facts["qcm_evaluations_by_school"] = by_school
        profile.facts = updated_facts
        profile.updated_at = evaluated_at
    return qcm_snapshot


async def evaluate_and_persist_qcm_attempt(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    payload: QcmEvaluateRequest,
) -> QcmCandidateEvaluationResponse:
    """Grade submitted QCM answers, persist results/profile, transition to QCM_DONE & outbox."""
    candidate = await _load_owned_candidate(db, actor, for_update=True)
    school_code: QcmSchoolCode = payload.school_code
    if (
        payload.filiere is not None
        and payload.filiere not in QCM_FILIERES_BY_SCHOOL[school_code]
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "INVALID_QCM_FILIERE",
                "message": (
                    f"Filiere '{payload.filiere}' does not belong to school "
                    f"'{school_code}'."
                ),
            },
        )

    pre_res = await db.execute(
        select(Preinscription).where(
            Preinscription.candidate_id == candidate.id,
            Preinscription.school_code == school_code,
        )
    )
    preinscription = pre_res.scalar_one_or_none()
    if preinscription is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "PREINSCRIPTION_REQUIRED",
                "message": (
                    f"An active {school_code.upper()} pre-inscription is required "
                    "before QCM evaluation."
                ),
            },
        )
    if preinscription.status != "PREINSCRIBED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "QCM_ALREADY_COMPLETED_OR_NOT_READY",
                "message": (
                    f"Pre-inscription status '{preinscription.status}' does not allow "
                    "QCM evaluation."
                ),
            },
        )

    school_models = SCHOOL_MODELS[school_code]
    dossier = await db.get(school_models.dossier, preinscription.dossier_id)
    if dossier is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Associated school dossier record not found.",
        )

    effective_status = "PREINSCRIBED" if candidate.status == "QCM_DONE" else candidate.status
    try:
        assert_vision_status_transition_allowed(
            "QCM_DONE",
            current_status=effective_status,
            require_current_status=True,
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "CANDIDATE_STATUS_NOT_READY",
                "message": "The candidate status does not allow QCM evaluation.",
            },
        ) from exc

    # Deterministic grading + HITL interview-prep summary (raises 422 on bad question IDs/options)
    grading = grade_qcm_answers(school_code, payload.answers)
    filiere_hint = payload.filiere or (
        grading.filieres_covered[0] if len(grading.filieres_covered) == 1 else None
    )
    diagnostic = build_qcm_diagnostic_summary(grading, filiere=filiere_hint)
    now = datetime.now(UTC)

    try:
        qcm_result = school_models.qcm_result(
            dossier_id=dossier.id,
            candidate_id=candidate.id,
            score=Decimal(f"{grading.score_pct:.2f}"),
            total_questions=grading.total_questions,
            answers=grading.graded_answers,
            completed_at=now,
        )
        db.add(qcm_result)
        await db.flush()

        qcm_snapshot = await upsert_candidate_profile_qcm_facts(
            db,
            candidate_id=candidate.id,
            school_code=school_code,
            qcm_result_id=qcm_result.id,
            grading=grading,
            diagnostic=diagnostic,
            evaluated_at=now,
        )

        dossier.status = "QCM_DONE"
        dossier.updated_at = now
        preinscription.status = "QCM_DONE"
        candidate.status = "QCM_DONE"
        candidate.updated_at = now

        db.add(
            AuditLog(
                actor_type="CANDIDATE",
                actor_id=str(candidate.account_id),
                action="qcm.evaluated",
                entity_type="qcm_result",
                entity_id=qcm_result.id,
                reason=(
                    "Deterministic QCM grading and HITL interview-prep summary generated (SA-88)."
                ),
                event_metadata={
                    "school_code": school_code,
                    "dossier_id": str(dossier.id),
                    "session_id": str(payload.session_id) if payload.session_id else None,
                    "score_pct": grading.score_pct,
                    "correct_count": grading.correct_count,
                    "total_questions": grading.total_questions,
                },
            )
        )

        handoff = build_outbox_handoff_spec(
            candidate_id=candidate.id,
            target_status="QCM_DONE",
            school_code=school_code,
            payload={
                "qcm_result_id": str(qcm_result.id),
                "qcm_session_id": str(payload.session_id) if payload.session_id else None,
                "dossier_id": str(dossier.id),
                "preinscription_id": str(preinscription.id),
                "score_pct": grading.score_pct,
                "correct_count": grading.correct_count,
                "total_questions": grading.total_questions,
                "category_scores": qcm_snapshot["category_scores"],
                "strengths": diagnostic.strengths,
                "areas_to_probe_in_interview": diagnostic.areas_to_probe_in_interview,
                "hitl_notice": HITL_QCM_EVALUATION_NOTICE,
                "evaluated_via": "1.6_Registrar_SA88",
            },
        )
        await enqueue_jarvis_outbox_event(db, handoff, commit=False)
        await db.commit()
    except HTTPException:
        raise
    except Exception:
        if isinstance(db, AsyncSession):
            try:
                await db.rollback()
            except Exception:
                logger.exception(
                    "Failed rolling back DB session during QCM evaluation persistence."
                )
        raise

    return QcmCandidateEvaluationResponse(
        qcm_result_id=qcm_result.id,
        candidate_id=candidate.id,
        dossier_id=dossier.id,
        preinscription_id=preinscription.id,
        school_code=school_code,
        score_pct=grading.score_pct,
        correct_count=grading.correct_count,
        total_questions=grading.total_questions,
        category_scores=grading.category_scores,
        difficulty_breakdown=grading.difficulty_breakdown,
        diagnostic=diagnostic,
        candidate_status=candidate.status,
        profile_updated=True,
        completed_at=qcm_result.completed_at or now,
        hitl_notice=HITL_QCM_EVALUATION_NOTICE,
    )


async def _build_responsable_report_from_record(
    db: AsyncSession,
    *,
    school_code: SchoolCodeLower,
    qcm_result: Any,
) -> QcmResponsableReportResponse:
    candidate = await db.get(Candidate, qcm_result.candidate_id)
    if candidate is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Candidate associated with this QCM result was not found.",
        )

    raw_answers = list(getattr(qcm_result, "answers", None) or [])
    grading = grade_qcm_answers(school_code, raw_answers)
    filiere_hint = grading.filieres_covered[0] if len(grading.filieres_covered) == 1 else None
    diagnostic = build_qcm_diagnostic_summary(grading, filiere=filiere_hint)

    now = datetime.now(UTC)
    completed_at = getattr(qcm_result, "completed_at", None) or now
    return QcmResponsableReportResponse(
        qcm_result_id=qcm_result.id,
        candidate_id=qcm_result.candidate_id,
        dossier_id=qcm_result.dossier_id,
        school_code=school_code,
        candidate_status=candidate.status,
        score_pct=grading.score_pct,
        correct_count=grading.correct_count,
        total_questions=grading.total_questions,
        category_scores=grading.category_scores,
        difficulty_breakdown=grading.difficulty_breakdown,
        diagnostic=diagnostic,
        completed_at=completed_at,
        evaluated_at=now,
        hitl_notice=HITL_QCM_EVALUATION_NOTICE,
    )


async def get_qcm_evaluation_report(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    qcm_result_id: UUID,
    school_code: SchoolCodeLower,
) -> QcmResponsableReportResponse:
    """Retrieve a structured QCM diagnostic report by result ID for an authorized Responsable."""
    _assert_responsable_school_scope(actor, school_code)
    qcm_model = SCHOOL_MODELS[school_code].qcm_result
    qcm_result = await db.get(qcm_model, qcm_result_id)
    if qcm_result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="QCM result not found for the requested school.",
        )
    return await _build_responsable_report_from_record(
        db,
        school_code=school_code,
        qcm_result=qcm_result,
    )


async def get_candidate_qcm_report_for_responsable(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    candidate_id: UUID,
    school_code: SchoolCodeLower,
) -> QcmResponsableReportResponse:
    """Retrieve a candidate's latest QCM diagnostic report for an authorized Responsable."""
    _assert_responsable_school_scope(actor, school_code)
    qcm_model = SCHOOL_MODELS[school_code].qcm_result
    res = await db.execute(
        select(qcm_model)
        .where(qcm_model.candidate_id == candidate_id)
        .order_by(qcm_model.completed_at.desc())
        .limit(1)
    )
    qcm_result = res.scalar_one_or_none()
    if qcm_result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No completed QCM result found for this candidate in the requested school.",
        )
    return await _build_responsable_report_from_record(
        db,
        school_code=school_code,
        qcm_result=qcm_result,
    )
