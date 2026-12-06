"""Orientation eligibility (1.3_Gatekeeper) & scoring (1.5_Advisor) endpoints (SA-79)."""

from __future__ import annotations

from typing import NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import (
    STAFF_ROLE_ALIASES,
    CurrentActor,
    decode_hs256_jwt,
    is_candidate_role,
    require_roles,
)
from app.core.rate_limit import enforce_guest_chat_rate_limit
from app.models.users import Candidate, CandidateProfile
from app.schemas.eligibility import (
    EligibilityEvaluationRequest,
    EligibilityEvaluationResponse,
)
from app.schemas.orientation import OrientationDossierResponse, OrientationDossierUpsert
from app.schemas.orientation_report import StudentOrientationReportResponse
from app.schemas.session import GuestSessionIssuedResponse
from app.services import eligibility_service as svc
from app.services import orientation_dossier_service as dossier_svc
from app.services import orientation_report_service as report_svc
from app.services.guest_session_service import validate_and_touch_guest_session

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


async def _resolve_dossier_actor(
    request: Request,
    response: Response,
    credentials: HTTPAuthorizationCredentials | None,
    db: AsyncSession,
) -> tuple[Candidate | None, GuestSessionIssuedResponse | None]:
    """Resolve a candidate JWT or the caller's signed visitor session."""
    if credentials is not None:
        if credentials.scheme.lower() != "bearer":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Bearer authentication is required.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        claims = decode_hs256_jwt(credentials.credentials, expected_type="access")
        role = str(claims.get("role") or "").lower()
        if not is_candidate_role(role):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only candidates can access an orientation dossier.",
            )
        candidate_id = claims.get("candidate_id")
        try:
            candidate_uuid = UUID(str(candidate_id))
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Candidate token must be linked to a candidate dossier.",
            ) from exc
        candidate = await db.get(Candidate, candidate_uuid)
        if candidate is None or str(candidate.account_id) != str(claims["sub"]):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Candidates can only access their own orientation dossier.",
            )
        return candidate, None

    await enforce_guest_chat_rate_limit(request, response)
    guest_session = await validate_and_touch_guest_session(request, response, db=db)
    return None, guest_session


def _raise_dossier_not_found(exc: LookupError) -> NoReturn:
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/dossier",
    response_model=OrientationDossierResponse,
    status_code=status.HTTP_200_OK,
    summary="Create or update the caller's orientation dossier (SA-78)",
)
async def post_orientation_dossier(
    payload: OrientationDossierUpsert,
    request: Request,
    response: Response,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
    db: AsyncSession = Depends(get_db),
) -> OrientationDossierResponse:
    candidate, guest_session = await _resolve_dossier_actor(request, response, credentials, db)
    if candidate is not None:
        return await dossier_svc.upsert_candidate_orientation_dossier(db, candidate, payload)

    assert guest_session is not None
    return await dossier_svc.upsert_guest_orientation_dossier(
        guest_session.session_id,
        session_data=guest_session.session_data,
        payload=payload,
    )


@router.get(
    "/dossier",
    response_model=OrientationDossierResponse,
    summary="Retrieve the caller's orientation dossier (SA-78)",
)
async def get_orientation_dossier(
    request: Request,
    response: Response,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
    db: AsyncSession = Depends(get_db),
) -> OrientationDossierResponse:
    candidate, guest_session = await _resolve_dossier_actor(request, response, credentials, db)
    try:
        if candidate is not None:
            return await dossier_svc.get_candidate_orientation_dossier(db, candidate)
        assert guest_session is not None
        return await dossier_svc.get_guest_orientation_dossier(
            guest_session.session_id,
            session_data=guest_session.session_data,
        )
    except LookupError as exc:
        _raise_dossier_not_found(exc)


@router.patch(
    "/dossier",
    response_model=OrientationDossierResponse,
    summary="Update the caller's orientation dossier (SA-78)",
)
async def patch_orientation_dossier(
    payload: OrientationDossierUpsert,
    request: Request,
    response: Response,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
    db: AsyncSession = Depends(get_db),
) -> OrientationDossierResponse:
    candidate, guest_session = await _resolve_dossier_actor(request, response, credentials, db)
    try:
        if candidate is not None:
            profile = await db.get(CandidateProfile, candidate.id)
            if profile is None:
                raise LookupError("Orientation dossier not found for this candidate.")
            return await dossier_svc.upsert_candidate_orientation_dossier(db, candidate, payload)

        assert guest_session is not None
        if not isinstance(guest_session.session_data.get("orientation_dossier"), dict):
            raise LookupError("Orientation dossier not found for this guest session.")
        return await dossier_svc.upsert_guest_orientation_dossier(
            guest_session.session_id,
            session_data=guest_session.session_data,
            payload=payload,
        )
    except LookupError as exc:
        _raise_dossier_not_found(exc)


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
    actor_role: str | None = None

    if credentials is not None and credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Bearer authentication is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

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

    evaluation = await svc.evaluate_eligibility_and_compatibility(db, effective_payload)

    if (
        credentials is not None
        and actor_role is not None
        and is_candidate_role(actor_role)
        and effective_payload.candidate_id is not None
        and evaluation.overall_status in {"ELIGIBLE", "INELIGIBLE"}
    ):
        candidate_result = await db.execute(
            select(Candidate).where(Candidate.id == effective_payload.candidate_id)
        )
        candidate = candidate_result.scalar_one_or_none()
        if candidate is not None:
            await dossier_svc.update_candidate_orientation_status(
                db,
                candidate,
                evaluation.overall_status,
            )
    elif (
        credentials is None
        and evaluation.overall_status in {"ELIGIBLE", "INELIGIBLE"}
        and (
            request.cookies.get(settings.GUEST_SESSION_COOKIE_NAME)
            or request.headers.get("X-Session-ID")
        )
    ):
        try:
            guest_session = await validate_and_touch_guest_session(request, response, db=db)
        except HTTPException:
            guest_session = None
        if guest_session is not None:
            await dossier_svc.update_guest_orientation_status(
                guest_session.session_id,
                evaluation.overall_status,
            )

    return evaluation


@router.get(
    "/report/{candidate_id}",
    response_model=StudentOrientationReportResponse,
    status_code=status.HTTP_200_OK,
    summary="Generate student-facing orientation report with shortlist, rules & document checklist",
)
async def get_student_orientation_report_endpoint(
    candidate_id: UUID,
    actor: CurrentActor = Depends(
        require_roles("student", "responsable", "rh", "direction", "admin")
    ),
    db: AsyncSession = Depends(get_db),
) -> StudentOrientationReportResponse:
    """Return the candidate's structured orientation report (SA-80).

    Access control:
    - Authenticated candidates can access ONLY their own ``candidate_id`` (anti-IDOR).
    - ``responsable`` actors are restricted fail-closed to their ``actor.school_scope``.
    - ``admin``, ``rh``, and ``direction`` may inspect any existing candidate.
    """
    return await report_svc.generate_student_orientation_report(
        db,
        actor=actor,
        candidate_id=candidate_id,
    )
