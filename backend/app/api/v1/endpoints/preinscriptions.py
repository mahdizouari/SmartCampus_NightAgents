"""Candidate pre-inscription submission and status endpoints (SA-82)."""

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import CurrentActor, require_roles
from app.schemas.preinscription import (
    CoherenceCheckReport,
    CoherenceCheckRequest,
    PreinscriptionCreateRequest,
    PreinscriptionListResponse,
    PreinscriptionPrefillResponse,
    PreinscriptionResponse,
)
from app.services import preinscription_service as svc

router = APIRouter()


@router.get(
    "/prefill",
    response_model=PreinscriptionPrefillResponse,
    status_code=status.HTTP_200_OK,
    summary="Prefill authenticated candidate pre-inscription from confirmed transcript",
)
async def get_preinscription_prefill(
    actor: CurrentActor = Depends(require_roles("student")),
    db: AsyncSession = Depends(get_db),
) -> PreinscriptionPrefillResponse:
    return await svc.get_candidate_preinscription_prefill(db, actor=actor)


@router.post(
    "/coherence-check",
    response_model=CoherenceCheckReport,
    status_code=status.HTTP_200_OK,
    summary="Check documentary coherence between pre-inscription and VLM transcript",
)
async def post_preinscription_coherence_check(
    payload: CoherenceCheckRequest,
    actor: CurrentActor = Depends(require_roles("student")),
    db: AsyncSession = Depends(get_db),
) -> CoherenceCheckReport:
    return await svc.run_candidate_coherence_check(db, actor=actor, payload=payload)


@router.post(
    "",
    response_model=PreinscriptionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Submit an authenticated candidate pre-inscription (1.6_Registrar)",
)
async def post_preinscription(
    payload: PreinscriptionCreateRequest,
    actor: CurrentActor = Depends(require_roles("student")),
    db: AsyncSession = Depends(get_db),
) -> PreinscriptionResponse:
    return await svc.submit_preinscription(db, actor=actor, payload=payload)


@router.get(
    "/me",
    response_model=PreinscriptionListResponse,
    status_code=status.HTTP_200_OK,
    summary="List the authenticated candidate's pre-inscriptions",
)
async def get_my_preinscriptions(
    actor: CurrentActor = Depends(require_roles("student")),
    db: AsyncSession = Depends(get_db),
) -> PreinscriptionListResponse:
    return await svc.list_candidate_preinscriptions(db, actor=actor)
