"""REST endpoints for interactive adaptive QCM sessions (1.6_Registrar — SA-87)."""

from uuid import UUID

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import CurrentActor, require_roles
from app.schemas.qcm import (
    QcmAnswerRequest,
    QcmSessionResponse,
    QcmSessionStartRequest,
    QcmSubmitRequest,
)
from app.services import qcm_session_service as svc

router = APIRouter()


@router.post(
    "/sessions/start",
    response_model=QcmSessionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Start an interactive adaptive QCM session for a PREINSCRIBED candidate (SA-87)",
)
async def post_start_qcm_session(
    payload: QcmSessionStartRequest,
    actor: CurrentActor = Depends(require_roles("student")),
    db: AsyncSession = Depends(get_db),
) -> QcmSessionResponse:
    return await svc.start_qcm_session(db, actor=actor, payload=payload)


@router.get(
    "/sessions/{session_id}",
    response_model=QcmSessionResponse,
    status_code=status.HTTP_200_OK,
    summary="Retrieve interactive QCM session state and progress (answer keys stripped)",
)
async def get_qcm_session_state(
    session_id: UUID,
    actor: CurrentActor = Depends(require_roles("student")),
    db: AsyncSession = Depends(get_db),
) -> QcmSessionResponse:
    return await svc.get_qcm_session(db, actor=actor, session_id=session_id)


@router.post(
    "/sessions/{session_id}/answer",
    response_model=QcmSessionResponse,
    status_code=status.HTTP_200_OK,
    summary="Record a progressive QCM answer and adapt difficulty for the next question",
)
async def post_qcm_answer(
    session_id: UUID,
    payload: QcmAnswerRequest,
    actor: CurrentActor = Depends(require_roles("student")),
    db: AsyncSession = Depends(get_db),
) -> QcmSessionResponse:
    return await svc.answer_qcm_question(
        db,
        actor=actor,
        session_id=session_id,
        payload=payload,
    )


@router.post(
    "/sessions/{session_id}/submit",
    response_model=QcmSessionResponse,
    status_code=status.HTTP_200_OK,
    summary="Submit completed QCM session, persist <school>.qcm_results & emit QCM_DONE outbox",
)
async def post_submit_qcm_session(
    session_id: UUID,
    payload: QcmSubmitRequest | None = None,
    actor: CurrentActor = Depends(require_roles("student")),
    db: AsyncSession = Depends(get_db),
) -> QcmSessionResponse:
    return await svc.submit_qcm_session(
        db,
        actor=actor,
        session_id=session_id,
        payload=payload,
    )
