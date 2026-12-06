"""REST endpoints for adaptive QCM sessions & evaluation (1.6_Registrar — SA-87/SA-88)."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import CurrentActor, require_roles
from app.schemas.agent import SchoolCodeLower
from app.schemas.qcm import (
    QcmAnswerRequest,
    QcmCandidateEvaluationResponse,
    QcmEvaluateRequest,
    QcmResponsableReportResponse,
    QcmSessionResponse,
    QcmSessionStartRequest,
    QcmSubmitRequest,
)
from app.services import qcm_evaluation_service as eval_svc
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


@router.post(
    "/evaluate",
    response_model=QcmCandidateEvaluationResponse,
    status_code=status.HTTP_200_OK,
    summary="Grade QCM answers, persist results & HITL diagnostic, and set QCM_DONE (SA-88)",
)
async def post_evaluate_qcm(
    payload: QcmEvaluateRequest,
    actor: CurrentActor = Depends(require_roles("student")),
    db: AsyncSession = Depends(get_db),
) -> QcmCandidateEvaluationResponse:
    return await eval_svc.evaluate_and_persist_qcm_attempt(
        db,
        actor=actor,
        payload=payload,
    )


@router.get(
    "/results/{qcm_result_id}/report",
    response_model=QcmResponsableReportResponse,
    status_code=status.HTTP_200_OK,
    summary="Retrieve structured QCM evaluation diagnostic report for NAU Responsable (SA-88)",
)
async def get_qcm_result_report(
    qcm_result_id: UUID,
    school_code: SchoolCodeLower = Query(..., description="School schema scope: iit | isb | isa"),
    actor: CurrentActor = Depends(require_roles("responsable", "admin", "direction")),
    db: AsyncSession = Depends(get_db),
) -> QcmResponsableReportResponse:
    return await eval_svc.get_qcm_evaluation_report(
        db,
        actor=actor,
        qcm_result_id=qcm_result_id,
        school_code=school_code,
    )


@router.get(
    "/candidates/{candidate_id}/report",
    response_model=QcmResponsableReportResponse,
    status_code=status.HTTP_200_OK,
    summary="Retrieve a candidate's latest QCM diagnostic report for NAU Responsable (SA-88)",
)
async def get_candidate_qcm_report(
    candidate_id: UUID,
    school_code: SchoolCodeLower = Query(..., description="School schema scope: iit | isb | isa"),
    actor: CurrentActor = Depends(require_roles("responsable", "admin", "direction")),
    db: AsyncSession = Depends(get_db),
) -> QcmResponsableReportResponse:
    return await eval_svc.get_candidate_qcm_report_for_responsable(
        db,
        actor=actor,
        candidate_id=candidate_id,
        school_code=school_code,
    )
