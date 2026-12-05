"""Candidate pre-inscription submission and status endpoints (SA-82)."""

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import CurrentActor, require_roles
from app.schemas.preinscription import (
    PreinscriptionCreateRequest,
    PreinscriptionListResponse,
    PreinscriptionResponse,
)
from app.services import preinscription_service as svc

router = APIRouter()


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
