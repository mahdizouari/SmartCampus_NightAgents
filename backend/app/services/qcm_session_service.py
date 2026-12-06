"""Interactive adaptive QCM session service (1.6_Registrar step 7 — SA-87).

Allows an authenticated pre-inscribed candidate (`PREINSCRIBED`) to:
1. Start a 5-10 question adaptive QCM tailored to their target school (`iit | isb | isa`)
   drawn from the validated SA-86 question bank (`qcm_bank_service.py`), strictly stripping
   `correct_option` and `explanation` from all client payloads (anti-cheating).
2. Answer questions progressively via `POST /api/v1/qcm/sessions/{session_id}/answer`,
   adapting difficulty (`easy <-> medium <-> hard`) server-side based on correctness while
   balancing categories (`logical_reasoning`, `domain_prerequisites`, `academic_motivation`).
3. Submit final answers via `POST /api/v1/qcm/sessions/{session_id}/submit`, atomically
   persisting `<school>.qcm_results`, transitioning status to `QCM_DONE`, recording a
   PII-free `core.audit_log`, and emitting a transactional `core.outbox` `"qcm_completed"`
   event for JARVIS (with an injectable hook for SA-88 post-QCM evaluation).

Governance (Non-Negotiable):
- Humans decide admissions (HITL): this service NEVER assigns `ADMITTED`, `WAITLIST`,
  or `REJECTED`.
- Strict anti-IDOR ownership: candidates may only access and submit their own QCM sessions.
"""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from random import Random
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import CurrentActor, is_candidate_role
from app.core.rate_limit import (
    is_redis_temporarily_unavailable,
    mark_redis_unavailable_temporarily,
)
from app.core.redis import get_redis_client
from app.models.preinscription import Preinscription
from app.models.schools import SCHOOL_MODELS
from app.models.users import AuditLog, Candidate
from app.schemas.agent import assert_vision_status_transition_allowed
from app.schemas.qcm import (
    HITL_QCM_NOTICE,
    QcmAnswerRequest,
    QcmCandidateEvaluationSummary,
    QcmQuestionPublic,
    QcmSessionResponse,
    QcmSessionStartRequest,
    QcmSubmitRequest,
)
from app.services.qcm_bank_service import (
    QCM_CATEGORIES,
    QCM_DIFFICULTIES,
    QCM_FILIERES_BY_SCHOOL,
    QcmDifficulty,
    QcmQuestion,
    QcmSchoolCode,
    query_question_bank,
)
from app.services.qcm_evaluation_service import (
    build_candidate_evaluation_summary,
    build_qcm_diagnostic_summary,
    grade_qcm_answers,
    upsert_candidate_profile_qcm_facts,
)
from app.services.vision_supervisor import (
    build_outbox_handoff_spec,
    enqueue_jarvis_outbox_event,
)

logger = logging.getLogger(__name__)

QCM_SESSION_TTL_SECONDS = 7200  # 2 hours active window
_DIFFICULTY_LADDER: tuple[QcmDifficulty, ...] = ("easy", "medium", "hard")

# In-memory TTL fallback store used when Redis is unreachable (e.g., offline unit tests)
_LOCAL_QCM_SESSIONS: dict[str, tuple[dict[str, Any], float]] = {}

QcmEvaluationHook = Callable[[dict[str, Any], list[dict[str, Any]]], Awaitable[None] | None]


def clear_local_qcm_sessions_for_tests() -> None:
    """Clear local fallback QCM session store between test runs."""
    _LOCAL_QCM_SESSIONS.clear()


def _qcm_redis_key(session_id: UUID | str) -> str:
    return f"qcm:session:{session_id}"


async def _save_session_state(
    session_id: UUID,
    state: dict[str, Any],
    *,
    redis_client: Redis | None = None,
) -> None:
    sid = str(session_id)
    _LOCAL_QCM_SESSIONS[sid] = (dict(state), time.time() + QCM_SESSION_TTL_SECONDS)
    if redis_client is None and is_redis_temporarily_unavailable():
        return
    try:
        client = redis_client or get_redis_client()
        await client.setex(
            _qcm_redis_key(sid),
            QCM_SESSION_TTL_SECONDS,
            json.dumps(state),
        )
    except Exception as exc:
        logger.debug("QCM Redis save failed for %s; using local fallback: %s", sid, exc)
        if redis_client is None:
            mark_redis_unavailable_temporarily(30.0)


async def _load_session_state(
    session_id: UUID,
    *,
    redis_client: Redis | None = None,
) -> dict[str, Any] | None:
    sid = str(session_id)
    if redis_client is not None or not is_redis_temporarily_unavailable():
        try:
            client = redis_client or get_redis_client()
            raw = await client.get(_qcm_redis_key(sid))
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    _LOCAL_QCM_SESSIONS[sid] = (dict(parsed), time.time() + QCM_SESSION_TTL_SECONDS)
                    return parsed
        except Exception as exc:
            logger.debug("QCM Redis load failed for %s; checking local fallback: %s", sid, exc)
            if redis_client is None:
                mark_redis_unavailable_temporarily(30.0)

    local = _LOCAL_QCM_SESSIONS.get(sid)
    if local is None:
        return None
    data, expires_at = local
    if expires_at < time.time():
        _LOCAL_QCM_SESSIONS.pop(sid, None)
        return None
    return dict(data)


def _candidate_identity(actor: CurrentActor) -> tuple[UUID, UUID]:
    if not is_candidate_role(actor.role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only authenticated candidates can access QCM sessions.",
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
            detail="Candidates can only access their own QCM sessions.",
        )
    return candidate


def _to_public_question(question: QcmQuestion) -> QcmQuestionPublic:
    """Strictly project question without correct_option or explanation."""
    return QcmQuestionPublic(
        id=question.id,
        school_code=question.school_code,
        filiere=question.filiere,
        track_category=question.track_category,
        difficulty=question.difficulty,
        question_text=question.question_text,
        options=dict(question.options),
    )


def _adapt_difficulty(current: QcmDifficulty, *, is_correct: bool) -> QcmDifficulty:
    idx = _DIFFICULTY_LADDER.index(current)
    if is_correct:
        return _DIFFICULTY_LADDER[min(idx + 1, len(_DIFFICULTY_LADDER) - 1)]
    return _DIFFICULTY_LADDER[max(idx - 1, 0)]


def _select_next_question(
    pool: tuple[QcmQuestion, ...],
    *,
    asked_ids: list[str],
    target_difficulty: QcmDifficulty,
    preferred_filiere: str | None,
    seed: int | None,
) -> QcmQuestion | None:
    """Pick the next unasked question matching adapted difficulty while balancing categories."""
    asked_set = set(asked_ids)
    remaining = [q for q in pool if q.id not in asked_set]
    if not remaining:
        return None

    asked_by_id = {q.id: q for q in pool}
    cat_counts: Counter[str] = Counter(
        asked_by_id[qid].track_category for qid in asked_ids if qid in asked_by_id
    )
    for cat in QCM_CATEGORIES:
        cat_counts.setdefault(cat, 0)

    target_idx = _DIFFICULTY_LADDER.index(target_difficulty)
    rng = Random((seed or 0) + len(asked_ids) * 31) if seed is not None else Random()

    def _priority(q: QcmQuestion) -> tuple[int, int, int, float]:
        diff_dist = abs(_DIFFICULTY_LADDER.index(q.difficulty) - target_idx)
        cat_count = cat_counts[q.track_category]
        filiere_penalty = 0 if (preferred_filiere is None or q.filiere == preferred_filiere) else 1
        return (diff_dist, cat_count, filiere_penalty, rng.random())

    return min(remaining, key=_priority)


def _build_session_response(
    state: dict[str, Any],
    *,
    bank_by_id: dict[str, QcmQuestion],
    candidate_status: str,
) -> QcmSessionResponse:
    asked_ids: list[str] = list(state.get("asked_question_ids") or [])
    answers_map: dict[str, dict[str, Any]] = dict(state.get("answers") or {})
    asked_public = [
        _to_public_question(bank_by_id[qid]) for qid in asked_ids if qid in bank_by_id
    ]

    current_qid: str | None = state.get("current_question_id")
    current_public = (
        _to_public_question(bank_by_id[current_qid])
        if (
            state.get("status") == "IN_PROGRESS"
            and current_qid
            and current_qid in bank_by_id
            and current_qid not in answers_map
        )
        else None
    )

    raw_summary = state.get("evaluation_summary") if state.get("status") == "SUBMITTED" else None
    evaluation_summary = (
        QcmCandidateEvaluationSummary.model_validate(raw_summary)
        if raw_summary is not None
        else None
    )

    return QcmSessionResponse(
        session_id=UUID(str(state["session_id"])),
        candidate_id=UUID(str(state["candidate_id"])),
        dossier_id=UUID(str(state["dossier_id"])),
        preinscription_id=UUID(str(state["preinscription_id"])),
        school_code=state["school_code"],
        status=state["status"],
        total_questions=int(state["total_questions"]),
        answered_count=len(answers_map),
        current_difficulty=state["current_difficulty"],
        current_question=current_public,
        asked_questions=asked_public,
        answered_question_ids=list(answers_map.keys()),
        started_at=datetime.fromisoformat(state["started_at"]),
        updated_at=datetime.fromisoformat(state["updated_at"]),
        submitted_at=(
            datetime.fromisoformat(state["submitted_at"])
            if state.get("submitted_at")
            else None
        ),
        qcm_result_id=(
            UUID(str(state["qcm_result_id"])) if state.get("qcm_result_id") else None
        ),
        score_pct=float(state["score_pct"]) if state.get("score_pct") is not None else None,
        candidate_status=candidate_status,
        hitl_notice=HITL_QCM_NOTICE,
        evaluation_summary=evaluation_summary,
    )


def _assert_session_owner(state: dict[str, Any], candidate: Candidate) -> None:
    if str(state.get("candidate_id")) != str(candidate.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Candidates can only access their own QCM sessions.",
        )


async def start_qcm_session(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    payload: QcmSessionStartRequest,
    redis_client: Redis | None = None,
) -> QcmSessionResponse:
    """Start a 5-10 question adaptive QCM session for a PREINSCRIBED candidate."""
    candidate = await _load_owned_candidate(db, actor)

    if payload.filiere is not None and payload.filiere not in QCM_FILIERES_BY_SCHOOL[
        payload.school_code
    ]:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "INVALID_QCM_FILIERE",
                "message": (
                    f"Filiere '{payload.filiere}' does not belong to school "
                    f"'{payload.school_code}'."
                ),
            },
        )

    pre_res = await db.execute(
        select(Preinscription).where(
            Preinscription.candidate_id == candidate.id,
            Preinscription.school_code == payload.school_code,
        )
    )
    preinscription = pre_res.scalar_one_or_none()
    if preinscription is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "PREINSCRIPTION_REQUIRED",
                "message": (
                    f"A submitted pre-inscription for '{payload.school_code}' is required "
                    "before starting the QCM."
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
                    "starting a new QCM session."
                ),
            },
        )

    pool = query_question_bank(school_code=payload.school_code)
    bank_by_id = {q.id: q for q in pool}
    initial_difficulty: QcmDifficulty = "medium"
    first_question = _select_next_question(
        pool,
        asked_ids=[],
        target_difficulty=initial_difficulty,
        preferred_filiere=payload.filiere,
        seed=payload.seed,
    )
    if first_question is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="QCM question bank is empty for the requested school.",
        )

    now_iso = datetime.now(UTC).isoformat()
    session_id = uuid4()
    state: dict[str, Any] = {
        "session_id": str(session_id),
        "candidate_id": str(candidate.id),
        "dossier_id": str(preinscription.dossier_id),
        "preinscription_id": str(preinscription.id),
        "school_code": payload.school_code,
        "filiere": payload.filiere,
        "seed": payload.seed,
        "status": "IN_PROGRESS",
        "total_questions": payload.question_count,
        "current_difficulty": initial_difficulty,
        "current_question_id": first_question.id,
        "asked_question_ids": [first_question.id],
        "answers": {},
        "started_at": now_iso,
        "updated_at": now_iso,
        "submitted_at": None,
        "qcm_result_id": None,
        "score_pct": None,
    }
    await _save_session_state(session_id, state, redis_client=redis_client)
    return _build_session_response(state, bank_by_id=bank_by_id, candidate_status=candidate.status)


async def get_qcm_session(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    session_id: UUID,
    redis_client: Redis | None = None,
) -> QcmSessionResponse:
    """Retrieve QCM session state & progress (owner-only, answer keys stripped)."""
    candidate = await _load_owned_candidate(db, actor)
    state = await _load_session_state(session_id, redis_client=redis_client)
    if state is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="QCM session not found or expired.",
        )
    _assert_session_owner(state, candidate)
    pool = query_question_bank(school_code=state["school_code"])
    bank_by_id = {q.id: q for q in pool}
    return _build_session_response(state, bank_by_id=bank_by_id, candidate_status=candidate.status)


def _record_answer_in_state(
    state: dict[str, Any],
    *,
    answer: QcmAnswerRequest,
    pool: tuple[QcmQuestion, ...],
    bank_by_id: dict[str, QcmQuestion],
) -> None:
    if state.get("status") == "SUBMITTED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "SESSION_ALREADY_SUBMITTED",
                "message": "This QCM session has already been submitted.",
            },
        )

    asked_ids: list[str] = list(state.get("asked_question_ids") or [])
    if answer.question_id not in asked_ids or answer.question_id not in bank_by_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "QUESTION_NOT_IN_SESSION",
                "message": "The submitted question_id is not part of this QCM session.",
            },
        )

    answers_map: dict[str, dict[str, Any]] = dict(state.get("answers") or {})
    if answer.question_id in answers_map:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "QUESTION_ALREADY_ANSWERED",
                "message": "An answer has already been recorded for this question.",
            },
        )

    question = bank_by_id[answer.question_id]
    is_correct = answer.selected_option == question.correct_option
    now_iso = datetime.now(UTC).isoformat()

    answers_map[answer.question_id] = {
        "question_id": answer.question_id,
        "selected_option": answer.selected_option,
        "difficulty": question.difficulty,
        "track_category": question.track_category,
        "filiere": question.filiere,
        "is_correct": is_correct,
        "answered_at": now_iso,
    }
    state["answers"] = answers_map
    state["updated_at"] = now_iso

    # Adapt difficulty for next question without exposing correctness to the client
    current_diff: QcmDifficulty = state["current_difficulty"]
    if current_diff not in QCM_DIFFICULTIES:
        current_diff = "medium"
    next_diff = _adapt_difficulty(current_diff, is_correct=is_correct)
    state["current_difficulty"] = next_diff

    total_questions = int(state["total_questions"])
    if len(asked_ids) < total_questions:
        next_question = _select_next_question(
            pool,
            asked_ids=asked_ids,
            target_difficulty=next_diff,
            preferred_filiere=state.get("filiere"),
            seed=state.get("seed"),
        )
        if next_question is not None:
            asked_ids.append(next_question.id)
            state["asked_question_ids"] = asked_ids
            state["current_question_id"] = next_question.id
        else:
            state["current_question_id"] = None
    else:
        unanswered = [qid for qid in asked_ids if qid not in answers_map]
        state["current_question_id"] = unanswered[0] if unanswered else None


async def answer_qcm_question(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    session_id: UUID,
    payload: QcmAnswerRequest,
    redis_client: Redis | None = None,
) -> QcmSessionResponse:
    """Record a single progressive QCM answer and adapt difficulty for the next question."""
    candidate = await _load_owned_candidate(db, actor)
    state = await _load_session_state(session_id, redis_client=redis_client)
    if state is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="QCM session not found or expired.",
        )
    _assert_session_owner(state, candidate)

    pool = query_question_bank(school_code=state["school_code"])
    bank_by_id = {q.id: q for q in pool}
    _record_answer_in_state(state, answer=payload, pool=pool, bank_by_id=bank_by_id)

    await _save_session_state(session_id, state, redis_client=redis_client)
    return _build_session_response(state, bank_by_id=bank_by_id, candidate_status=candidate.status)


async def submit_qcm_session(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    session_id: UUID,
    payload: QcmSubmitRequest | None = None,
    redis_client: Redis | None = None,
    evaluator_hook: QcmEvaluationHook | None = None,
) -> QcmSessionResponse:
    """Finalize QCM session, persist `<school>.qcm_results`, transition to QCM_DONE & outbox."""
    candidate = await _load_owned_candidate(db, actor, for_update=True)
    state = await _load_session_state(session_id, redis_client=redis_client)
    if state is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="QCM session not found or expired.",
        )
    _assert_session_owner(state, candidate)
    if state.get("status") == "SUBMITTED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "SESSION_ALREADY_SUBMITTED",
                "message": "This QCM session has already been submitted.",
            },
        )

    school_code: str = state["school_code"]
    pool = query_question_bank(school_code=school_code)
    bank_by_id = {q.id: q for q in pool}

    # Support optional batch answers in /submit alongside progressive /answer calls
    if payload is not None and payload.answers:
        for ans in payload.answers:
            _record_answer_in_state(state, answer=ans, pool=pool, bank_by_id=bank_by_id)

    total_questions = int(state["total_questions"])
    answers_map: dict[str, dict[str, Any]] = dict(state.get("answers") or {})
    if len(answers_map) < total_questions:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "QCM_SESSION_INCOMPLETE",
                "message": (
                    f"All {total_questions} questions must be answered before submission "
                    f"({len(answers_map)}/{total_questions} answered)."
                ),
            },
        )

    preinscription_id = UUID(str(state["preinscription_id"]))
    dossier_id = UUID(str(state["dossier_id"]))
    pre_res = await db.execute(
        select(Preinscription).where(Preinscription.id == preinscription_id)
    )
    preinscription = pre_res.scalar_one_or_none()
    if preinscription is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Associated pre-inscription record not found.",
        )

    school_models = SCHOOL_MODELS[school_code]
    dossier = await db.get(school_models.dossier, dossier_id)
    if dossier is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Associated school dossier record not found.",
        )

    # Enforce VISION lifecycle & HITL locks (PREINSCRIBED -> QCM_DONE, never ADMITTED/REJECTED)
    effective_candidate_status = (
        "PREINSCRIBED" if candidate.status == "QCM_DONE" else candidate.status
    )
    try:
        assert_vision_status_transition_allowed(
            "QCM_DONE",
            current_status=effective_candidate_status,
            require_current_status=True,
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "CANDIDATE_STATUS_NOT_READY",
                "message": "The candidate status does not allow QCM completion.",
            },
        ) from exc

    ordered_answers = [
        answers_map[qid] for qid in state["asked_question_ids"] if qid in answers_map
    ]
    typed_school: QcmSchoolCode = school_code  # type: ignore[assignment]
    grading = grade_qcm_answers(typed_school, ordered_answers)
    diagnostic = build_qcm_diagnostic_summary(grading, filiere=state.get("filiere"))
    candidate_summary = build_candidate_evaluation_summary(grading, diagnostic)
    correct_count = grading.correct_count
    score_pct = grading.score_pct
    category_scores_payload = {
        cat: item.model_dump() for cat, item in grading.category_scores.items()
    }
    now = datetime.now(UTC)

    qcm_result = school_models.qcm_result(
        dossier_id=dossier.id,
        candidate_id=candidate.id,
        score=Decimal(f"{score_pct:.2f}"),
        total_questions=total_questions,
        answers=ordered_answers,
        completed_at=now,
    )
    db.add(qcm_result)
    await db.flush()

    await upsert_candidate_profile_qcm_facts(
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
            action="qcm.submitted",
            entity_type="qcm_result",
            entity_id=qcm_result.id,
            reason="Candidate completed interactive adaptive QCM session (SA-87).",
            event_metadata={
                "session_id": str(session_id),
                "school_code": school_code,
                "dossier_id": str(dossier.id),
                "total_questions": total_questions,
                "score_pct": score_pct,
            },
        )
    )

    handoff = build_outbox_handoff_spec(
        candidate_id=candidate.id,
        target_status="QCM_DONE",
        school_code=school_code,  # type: ignore[arg-type]
        payload={
            "qcm_session_id": str(session_id),
            "qcm_result_id": str(qcm_result.id),
            "dossier_id": str(dossier.id),
            "preinscription_id": str(preinscription.id),
            "total_questions": total_questions,
            "correct_count": correct_count,
            "score_pct": score_pct,
            "category_scores": category_scores_payload,
            "strengths": diagnostic.strengths,
            "areas_to_probe_in_interview": diagnostic.areas_to_probe_in_interview,
            "hitl_notice": diagnostic.hitl_notice,
            "submitted_via": "1.6_Registrar",
        },
    )
    await enqueue_jarvis_outbox_event(db, handoff, commit=False)
    await db.commit()

    state["status"] = "SUBMITTED"
    state["current_question_id"] = None
    state["submitted_at"] = now.isoformat()
    state["updated_at"] = now.isoformat()
    state["qcm_result_id"] = str(qcm_result.id)
    state["score_pct"] = score_pct
    state["evaluation_summary"] = candidate_summary.model_dump()
    await _save_session_state(session_id, state, redis_client=redis_client)

    if evaluator_hook is not None:
        hook_res = evaluator_hook(state, ordered_answers)
        if hook_res is not None:
            await hook_res

    return _build_session_response(state, bank_by_id=bank_by_id, candidate_status=candidate.status)
