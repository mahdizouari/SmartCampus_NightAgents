"""Interview slot & appointment scheduling endpoints (JARVIS 2.1_Scheduler — SA-83)."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import CurrentActor, decode_hs256_jwt, get_current_actor
from app.schemas.appointment import (
    AppointmentBookRequest,
    AppointmentCancelRequest,
    AppointmentListResponse,
    AppointmentRescheduleRequest,
    AppointmentResponse,
    SlotHoldRequest,
    SlotHoldResponse,
    SlotListResponse,
)
from app.services import appointment_service as svc

router = APIRouter()
_optional_bearer = HTTPBearer(auto_error=False)


async def _get_optional_actor(
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> CurrentActor | None:
    """Parse optional Bearer JWT for Give-or-Keep read endpoints (slot browsing)."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        return None
    payload = decode_hs256_jwt(credentials.credentials, expected_type="access")
    return CurrentActor(
        account_id=str(payload["sub"]),
        role=str(payload["role"]).lower(),
        school_scope=payload.get("school_scope"),
        candidate_id=payload.get("candidate_id"),
        email=payload.get("email"),
    )


@router.get(
    "/slots",
    response_model=SlotListResponse,
    status_code=status.HTTP_200_OK,
    summary="List available interview slots filtered by school_code (2.1_Scheduler)",
)
async def get_available_slots(
    school_code: str | None = Query(
        default=None,
        description="Optional school filter: iit, isb, isa, or all.",
    ),
    responsable_id: UUID | None = Query(
        default=None,
        description="Optional filter by NAU Responsable account UUID.",
    ),
    from_time: datetime | None = Query(
        default=None,
        description="Minimum slot start_time (ISO-8601 UTC; defaults to NOW()).",
    ),
    to_time: datetime | None = Query(
        default=None,
        description="Optional maximum slot start_time (ISO-8601 UTC).",
    ),
    include_booked: bool = Query(
        default=False,
        description="Staff-only flag to include HELD and BOOKED slots.",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    actor: CurrentActor | None = Depends(_get_optional_actor),
    db: AsyncSession = Depends(get_db),
) -> SlotListResponse:
    """List available interview slots, automatically releasing expired temporary holds.

    Give-or-Keep access:
    - Anonymous visitors and authenticated candidates can read FREE slots (no PII exposed).
    - ``responsable`` callers are automatically isolated to their ``school_scope``.
    - ``include_booked=true`` requires staff privileges (``rh``, ``responsable``,
      ``direction``, ``admin``).
    """
    return await svc.list_available_slots(
        db,
        actor=actor,
        school_code=school_code,
        responsable_id=responsable_id,
        from_time=from_time,
        to_time=to_time,
        include_booked=include_booked,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/slots/{slot_id}/hold",
    response_model=SlotHoldResponse,
    status_code=status.HTTP_200_OK,
    summary="Atomically hold a FREE interview slot (FREE -> HELD)",
)
async def post_hold_slot(
    slot_id: UUID,
    payload: SlotHoldRequest | None = None,
    actor: CurrentActor = Depends(get_current_actor),
    db: AsyncSession = Depends(get_db),
) -> SlotHoldResponse:
    """Lock a FREE slot temporarily (``FREE -> HELD``) via ``SELECT ... FOR UPDATE``."""
    return await svc.hold_interview_slot(
        db,
        actor=actor,
        slot_id=slot_id,
        payload=payload or SlotHoldRequest(),
    )


@router.post(
    "/book",
    response_model=AppointmentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Atomically book an interview slot (FREE -> HELD -> BOOKED)",
)
async def post_book_appointment(
    payload: AppointmentBookRequest,
    actor: CurrentActor = Depends(get_current_actor),
    db: AsyncSession = Depends(get_db),
) -> AppointmentResponse:
    """Atomically book an interview slot with zero double-booking guarantees.

    Requires authentication (Give-or-Keep rule). Transitions the slot through
    ``FREE -> HELD -> BOOKED`` (or ``HELD -> BOOKED`` for the same candidate),
    updates candidate status to ``SCHEDULED`` (without touching HITL final decisions),
    and logs ``core.appointment_event``, ``core.audit_log``, and ``core.outbox``.
    """
    return await svc.book_interview_slot(db, actor=actor, payload=payload)


@router.get(
    "/my",
    response_model=AppointmentListResponse,
    status_code=status.HTTP_200_OK,
    summary="List appointments for the authenticated candidate or staff scope",
)
async def get_my_appointments(
    candidate_id: UUID | None = Query(
        default=None,
        description="Optional candidate UUID (staff filter; students restricted to self).",
    ),
    school_code: str | None = Query(
        default=None,
        description="Optional school filter: iit, isb, or isa.",
    ),
    state: str | None = Query(
        default=None,
        description="Optional appointment state filter (BOOKED, CANCELLED, ESCALATED, etc.).",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    actor: CurrentActor = Depends(get_current_actor),
    db: AsyncSession = Depends(get_db),
) -> AppointmentListResponse:
    """List appointments scoped to the authenticated candidate (anti-IDOR) or staff RBAC."""
    return await svc.list_appointments(
        db,
        actor=actor,
        candidate_id=candidate_id,
        school_code=school_code,
        state=state,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{appointment_id}",
    response_model=AppointmentResponse,
    status_code=status.HTTP_200_OK,
    summary="Retrieve a single appointment by UUID",
)
async def get_appointment(
    appointment_id: UUID,
    actor: CurrentActor = Depends(get_current_actor),
    db: AsyncSession = Depends(get_db),
) -> AppointmentResponse:
    """Retrieve a single appointment with strict anti-IDOR and school_scope checks."""
    return await svc.get_appointment_by_id(
        db,
        actor=actor,
        appointment_id=appointment_id,
    )


@router.post(
    "/{appointment_id}/reschedule",
    response_model=AppointmentResponse,
    status_code=status.HTTP_200_OK,
    summary="Reschedule an appointment (max 2; 3rd attempt escalates to Human RH)",
)
async def post_reschedule_appointment(
    appointment_id: UUID,
    payload: AppointmentRescheduleRequest,
    actor: CurrentActor = Depends(get_current_actor),
    db: AsyncSession = Depends(get_db),
) -> AppointmentResponse:
    """Atomically reschedule an appointment up to 2 times (deadlock-safe sorted slot locks).

    On the 3rd reschedule attempt (``reschedules >= 2``), escalates the appointment and
    candidate to ``ESCALATED``, sets ``candidate.owner = 'RH:unassigned'``, opens an
    ``OPEN`` ticket in ``core.rh_ticket`` (``RESCHEDULE_LIMIT_EXCEEDED``), and returns
    ``422 Unprocessable Entity``.
    """
    return await svc.reschedule_appointment(
        db,
        actor=actor,
        appointment_id=appointment_id,
        payload=payload,
    )


@router.post(
    "/{appointment_id}/cancel",
    response_model=AppointmentResponse,
    status_code=status.HTTP_200_OK,
    summary="Cancel an appointment and release its slot back to FREE",
)
async def post_cancel_appointment(
    appointment_id: UUID,
    payload: AppointmentCancelRequest | None = None,
    actor: CurrentActor = Depends(get_current_actor),
    db: AsyncSession = Depends(get_db),
) -> AppointmentResponse:
    """Cancel an appointment, release its slot to ``FREE``, and write audit/outbox trails."""
    return await svc.cancel_appointment(
        db,
        actor=actor,
        appointment_id=appointment_id,
        payload=payload or AppointmentCancelRequest(),
    )
