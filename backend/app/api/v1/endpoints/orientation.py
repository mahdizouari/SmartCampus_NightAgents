"""Orientation eligibility (1.3_Gatekeeper) & scoring (1.5_Advisor) endpoints (SA-79)."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import (
    STAFF_ROLE_ALIASES,
    decode_hs256_jwt,
    is_candidate_role,
)
from app.core.rate_limit import enforce_guest_chat_rate_limit
from app.models.users import Candidate
from app.schemas.eligibility import (
    EligibilityEvaluationRequest,
    EligibilityEvaluationResponse,
)
from app.services import eligibility_service as svc

router = APIRouter()
_optional_bearer = HTTPBearer(auto_error=False)
_VALID_SCHOOL_SCOPES = frozenset({"iit", "isb", "isa"})


async def _authorize_candidate_hydration(
    db: AsyncSession,
    *,
    requested_candidate_id: UUID,
    actor_role: str,
    actor_candidate_id: str | None,
    actor_school_scope: str | None,
) -> None:
    """Enforce anti-IDOR ownership for students and fail-closed school_scope for responsables."""
    if is_candidate_role(actor_role):
        if not actor_candidate_id or str(actor_candidate_id) != str(requested_candidate_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Candidates can only evaluate eligibility using their own candidate_id.",
            )
        return

    if actor_role not in STAFF_ROLE_ALIASES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions to access a candidate dossier.",
        )

    # Consistent 404 across all staff roles (admin, rh, direction, responsable)
    cand_res = await db.execute(
        select(Candidate).where(Candidate.id == requested_candidate_id)
    )
    candidate = cand_res.scalar_one_or_none()
    if candidate is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Candidate '{requested_candidate_id}' not found.",
        )

    if actor_role == "responsable":
        if not actor_school_scope or actor_school_scope not in _VALID_SCHOOL_SCOPES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Responsable account must declare a valid school_scope.",
            )
        # Fail-closed: unassigned candidates (school_target is None) or other-school targets
        # cannot be hydrated by a school-scoped responsable.
        if not candidate.school_target or candidate.school_target.lower() != actor_school_scope:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Responsable scoped to '{actor_school_scope}' cannot inspect candidate "
                    f"targeting '{candidate.school_target or 'unassigned'}'."
                ),
            )


def _enforce_responsable_program_scope(
    payload: EligibilityEvaluationRequest,
    *,
    actor_school_scope: str | None,
) -> EligibilityEvaluationRequest:
    """Restrict responsable program evaluations strictly to actor.school_scope."""
    if not actor_school_scope or actor_school_scope not in _VALID_SCHOOL_SCOPES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Responsable account must declare a valid school_scope.",
        )
    if payload.school_scope == "all":
        return payload.model_copy(update={"school_scope": actor_school_scope})
    if payload.school_scope != actor_school_scope:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"Responsable scoped to '{actor_school_scope}' cannot evaluate programs "
                f"for '{payload.school_scope}'."
            ),
        )
    return payload


@router.post(
    "/evaluate-eligibility",
    response_model=EligibilityEvaluationResponse,
    status_code=status.HTTP_200_OK,
    summary="Evaluate deterministic eligibility (1.3_Gatekeeper) & compatibility (1.5_Advisor)",
)
async def post_evaluate_eligibility(
    payload: EligibilityEvaluationRequest,
    request: Request,
    response: Response,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
    db: AsyncSession = Depends(get_db),
) -> EligibilityEvaluationResponse:
    """Evaluate eligibility against PostgreSQL prerequisites and rank top recommended tracks.

    Give-or-Keep access rules:
    - Anonymous ``VISITOR`` requests work without authentication (subject to guest rate limiting)
      when academic facts are supplied directly in the request body.
    - Supplying ``candidate_id`` to hydrate persisted ``CandidateProfile`` / ``DeclaredGrade``
      records requires a valid Bearer JWT (self-only for students; fail-closed school-scoped
      for responsables; consistent 404 on unknown candidate UUID for staff).
    """
    effective_payload = payload

    if credentials is not None and credentials.scheme.lower() == "bearer":
        claims = decode_hs256_jwt(credentials.credentials, expected_type="access")
        actor_role = str(claims.get("role") or "student").lower()
        raw_cand_id = claims.get("candidate_id")
        actor_candidate_id = str(raw_cand_id) if raw_cand_id else None
        raw_scope = claims.get("school_scope")
        actor_school_scope = str(raw_scope).strip().lower() if raw_scope else None

        if actor_role == "responsable":
            effective_payload = _enforce_responsable_program_scope(
                effective_payload,
                actor_school_scope=actor_school_scope,
            )

        if effective_payload.candidate_id is not None:
            await _authorize_candidate_hydration(
                db,
                requested_candidate_id=effective_payload.candidate_id,
                actor_role=actor_role,
                actor_candidate_id=actor_candidate_id,
                actor_school_scope=actor_school_scope,
            )
    else:
        if effective_payload.candidate_id is not None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required to evaluate eligibility using candidate_id.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        await enforce_guest_chat_rate_limit(request, response)

    return await svc.evaluate_eligibility_and_compatibility(db, effective_payload)
