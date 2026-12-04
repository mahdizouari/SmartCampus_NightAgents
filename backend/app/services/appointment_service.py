"""Deterministic interview slot & appointment scheduler (JARVIS 2.1_Scheduler — SA-83).

Component type: **deterministic code** (SQLAlchemy async + PostgreSQL 16 ``SELECT ... FOR UPDATE``
and unique constraints) — NOT an AI agent.

Key invariants enforced:
1. **Zero double-booking**: Atomic ``FREE -> HELD -> BOOKED`` transitions guarded by
   ``SELECT ... FOR UPDATE`` row locks, ``uq_slot_responsable_start``, and partial unique index
   ``uq_appointment_active_slot``.
2. **Bounded rescheduling (max 2)**: 1st and 2nd reschedules atomically swap slots in sorted UUID
   lock order (preventing deadlocks). A 3rd attempt (``reschedules >= 2``) never violates
   ``CHECK (reschedules BETWEEN 0 AND 2)``; instead it escalates both appointment and candidate
   to ``ESCALATED``, switches ownership to ``RH:unassigned``, opens a ``core.rh_ticket``
   (``reason_code='RESCHEDULE_LIMIT_EXCEEDED'``), writes audit & outbox rows, and raises
   ``422 Unprocessable Entity``.
3. **One-owner rule**: When ``candidate.owner`` starts with ``RH:``, automated JARVIS / candidate
   self-service booking and rescheduling are paused (``409 RH_OWNERSHIP_ACTIVE``) unless performed
   by Human RH or Admin.
4. **Human-in-the-loop (HITL) lock**: Never sets or overwrites ``ADMITTED``, ``WAITLIST``, or
   ``REJECTED``, and never cancels a candidate dossier on appointment cancellation.
5. **Audit & Idempotency**: Every state transition logs an immutable ``core.appointment_event``,
   a PII-free ``core.audit_log`` row (using PG16 dual-CHECK-valid ``actor_type``), and a
   ``core.outbox`` event for downstream ``2.2_Messenger`` / ``2.3_Fixer`` workers.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import CurrentActor, is_candidate_role
from app.models.base import HUMAN_DECISION_VALUES, SCHOOL_CODES
from app.models.scheduling_rh import Appointment, AppointmentEvent, RhTicket, Slot
from app.models.users import AuditLog, Candidate, OutboxEvent
from app.schemas.appointment import (
    AppointmentBookRequest,
    AppointmentCancelRequest,
    AppointmentListResponse,
    AppointmentRescheduleRequest,
    AppointmentResponse,
    SlotHoldRequest,
    SlotHoldResponse,
    SlotListResponse,
    SlotResponse,
)

logger = logging.getLogger(__name__)

MAX_RESCHEDULES = 2
DEFAULT_HOLD_MINUTES = 10
ACTIVE_APPOINTMENT_STATES: frozenset[str] = frozenset({"INVITED", "BOOKED", "REMINDED"})
RESCHEDULABLE_STATES: frozenset[str] = frozenset({"INVITED", "BOOKED", "REMINDED"})
FORBIDDEN_CANCEL_STATES: frozenset[str] = frozenset({"ATTENDED"})


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _normalize_school_code(school_code: str | None) -> str | None:
    if school_code is None:
        return None
    cleaned = school_code.strip().lower()
    if not cleaned or cleaned == "all":
        return None
    if cleaned not in SCHOOL_CODES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "INVALID_SCHOOL_CODE",
                "message": f"Invalid school_code '{school_code}'. Expected one of {SCHOOL_CODES}.",
            },
        )
    return cleaned


def _resolve_audit_actor_type(actor: CurrentActor) -> str:
    """Map JWT role to a value allowed by BOTH PostgreSQL core.audit_log CHECK constraints."""
    role = actor.role.strip().lower()
    if is_candidate_role(role):
        return "STUDENT"
    mapping = {
        "rh": "RH",
        "responsable": "RESPONSABLE",
        "direction": "DIRECTION",
        "admin": "ADMIN",
    }
    return mapping.get(role, "SYSTEM")


def _resolve_event_actor_label(actor: CurrentActor) -> str:
    role = actor.role.strip().lower()
    if is_candidate_role(role):
        cid = actor.candidate_id or actor.account_id
        return f"CANDIDATE:{cid}"[:64]
    if role == "rh":
        return f"RH:{actor.account_id}"[:64]
    if role == "responsable":
        return f"RESPONSABLE:{actor.account_id}"[:64]
    if role == "admin":
        return f"ADMIN:{actor.account_id}"[:64]
    return "JARVIS:2.1_Scheduler"[:64]


def _serialize_slot(slot: Slot) -> SlotResponse:
    """Materialize SlotResponse before commit() to avoid expired-attribute MissingGreenlet."""
    return SlotResponse(
        id=slot.id,
        responsable_id=slot.responsable_id,
        school_code=slot.school_code,  # type: ignore[arg-type]
        start_time=slot.start_time,
        end_time=slot.end_time,
        room_or_link=slot.room_or_link,
        status=slot.status,  # type: ignore[arg-type]
        held_until=slot.held_until,
        held_by_candidate_id=slot.held_by_candidate_id,
        created_at=slot.created_at,
        updated_at=slot.updated_at,
    )


def _serialize_appointment(
    appt: Appointment,
    *,
    slot: Slot | None = None,
    candidate_status: str | None = None,
    candidate_owner: str | None = None,
    released_slot_id: UUID | None = None,
    idempotent_replay: bool = False,
) -> AppointmentResponse:
    """Materialize AppointmentResponse strictly before commit() to avoid MissingGreenlet."""
    reschedules = int(appt.reschedules)
    return AppointmentResponse(
        id=appt.id,
        candidate_id=appt.candidate_id,
        slot_id=appt.slot_id,
        school_code=appt.school_code,  # type: ignore[arg-type]
        state=appt.state,  # type: ignore[arg-type]
        reschedules=reschedules,
        max_reschedules=MAX_RESCHEDULES,
        remaining_reschedules=max(0, MAX_RESCHEDULES - reschedules),
        candidate_status=candidate_status,
        candidate_owner=candidate_owner,
        invited_at=appt.invited_at,
        booked_at=appt.booked_at,
        reminded_at=appt.reminded_at,
        attended_at=appt.attended_at,
        notes=appt.notes,
        slot=_serialize_slot(slot) if slot is not None else None,
        released_slot_id=released_slot_id,
        idempotent_replay=idempotent_replay,
        created_at=appt.created_at,
        updated_at=appt.updated_at,
    )


def _resolve_target_candidate_id(
    actor: CurrentActor,
    requested_candidate_id: UUID | None,
) -> UUID:
    """Enforce strict anti-IDOR for candidates and explicit candidate_id for staff."""
    if is_candidate_role(actor.role):
        if not actor.candidate_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "CANDIDATE_IDENTITY_MISSING",
                    "message": "Authenticated candidate token does not carry a candidate_id.",
                },
            )
        actor_cid = UUID(str(actor.candidate_id))
        if requested_candidate_id is not None and requested_candidate_id != actor_cid:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "FORBIDDEN_CROSS_CANDIDATE",
                    "message": "Candidates can only manage their own appointments.",
                },
            )
        return actor_cid

    if actor.role not in {"rh", "responsable", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "INSUFFICIENT_ROLE",
                "message": f"Role '{actor.role}' is not permitted to mutate appointments.",
            },
        )

    if requested_candidate_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "CANDIDATE_ID_REQUIRED",
                "message": "Staff callers must specify candidate_id explicitly.",
            },
        )
    return requested_candidate_id


def _enforce_responsable_school_scope(
    actor: CurrentActor,
    *,
    school_code: str | None,
    candidate_school_target: str | None = None,
    require_candidate_target: bool = False,
) -> None:
    """Fail-closed school_scope isolation for NAU Responsable actors."""
    if actor.role != "responsable":
        return

    scope = (actor.school_scope or "").strip().lower()
    if scope not in SCHOOL_CODES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "RESPONSABLE_SCOPE_MISSING",
                "message": "Responsable account must declare a valid school_scope.",
            },
        )
    if school_code is not None and school_code.strip().lower() != scope:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "SCHOOL_SCOPE_VIOLATION",
                "message": (
                    f"Responsable scoped to '{scope}' cannot access resources for '{school_code}'."
                ),
            },
        )
    if require_candidate_target:
        cand_school = (candidate_school_target or "").strip().lower()
        if not cand_school or cand_school != scope:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "CANDIDATE_SCHOOL_SCOPE_VIOLATION",
                    "message": (
                        f"Responsable scoped to '{scope}' cannot act on candidate targeting "
                        f"'{candidate_school_target}'."
                    ),
                },
            )


def _enforce_appointment_access(
    actor: CurrentActor,
    appt: Appointment,
    *,
    allow_direction_read: bool = False,
) -> None:
    """Authorize read/write access to an existing Appointment (anti-IDOR + school_scope)."""
    if is_candidate_role(actor.role):
        if not actor.candidate_id or UUID(str(actor.candidate_id)) != appt.candidate_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "FORBIDDEN_CROSS_CANDIDATE",
                    "message": "Candidates can only access their own appointments.",
                },
            )
        return

    allowed_staff = {"rh", "responsable", "admin"}
    if allow_direction_read:
        allowed_staff = allowed_staff | {"direction"}
    if actor.role not in allowed_staff:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "INSUFFICIENT_ROLE",
                "message": f"Role '{actor.role}' cannot access this appointment.",
            },
        )

    _enforce_responsable_school_scope(actor, school_code=appt.school_code)


def _enforce_single_owner_for_automation(actor: CurrentActor, candidate: Candidate) -> None:
    """One-owner rule: if Human RH owns the case ('RH:*'), pause JARVIS/self-service mutations."""
    if candidate.owner.startswith("RH:") and actor.role not in {"rh", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "RH_OWNERSHIP_ACTIVE",
                "message": (
                    "This dossier is currently handled by Human RH. Automated scheduling actions "
                    "are paused until RH resolves or hands the case back to JARVIS."
                ),
                "candidate_owner": candidate.owner,
                "candidate_status": candidate.status,
            },
        )


async def release_expired_holds(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Atomically release any HELD slots whose held_until timestamp has expired."""
    current = now or _utc_now()
    res = await db.execute(
        update(Slot)
        .where(
            and_(
                Slot.status == "HELD",
                Slot.held_until.is_not(None),
                Slot.held_until <= current,
            )
        )
        .values(
            status="FREE",
            held_until=None,
            held_by_candidate_id=None,
            updated_at=current,
        )
    )
    released = int(res.rowcount or 0)
    if released > 0:
        await db.flush()
    return released


async def _lookup_idempotent_event(
    db: AsyncSession,
    idempotency_key: str | None,
    *,
    expected_event_type: str,
) -> AppointmentEvent | None:
    if not idempotency_key:
        return None
    res = await db.execute(
        select(AppointmentEvent).where(
            AppointmentEvent.idempotency_key == idempotency_key,
            AppointmentEvent.event_type == expected_event_type,
        )
    )
    return res.scalar_one_or_none()


async def list_available_slots(
    db: AsyncSession,
    *,
    actor: CurrentActor | None = None,
    school_code: str | None = None,
    responsable_id: UUID | None = None,
    from_time: datetime | None = None,
    to_time: datetime | None = None,
    include_booked: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> SlotListResponse:
    """List interview slots filtered by school_code, automatically releasing expired holds."""
    now = _utc_now()
    normalized_school = _normalize_school_code(school_code)

    if actor is not None and actor.role == "responsable":
        scope = (actor.school_scope or "").strip().lower()
        if scope not in SCHOOL_CODES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "RESPONSABLE_SCOPE_MISSING",
                    "message": "Responsable account must declare a valid school_scope.",
                },
            )
        if normalized_school is not None and normalized_school != scope:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "SCHOOL_SCOPE_VIOLATION",
                    "message": (
                        f"Responsable scoped to '{scope}' cannot list '{normalized_school}'."
                    ),
                },
            )
        normalized_school = scope

    if include_booked and (
        actor is None or actor.role not in {"rh", "responsable", "admin", "direction"}
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "STAFF_ONLY_FILTER",
                "message": "include_booked=true is restricted to authorized NAU staff.",
            },
        )

    released = await release_expired_holds(db, now=now)

    stmt = select(Slot)
    if normalized_school is not None:
        stmt = stmt.where(Slot.school_code == normalized_school)
    if responsable_id is not None:
        stmt = stmt.where(Slot.responsable_id == responsable_id)

    effective_from = from_time if from_time is not None else now
    stmt = stmt.where(Slot.start_time >= effective_from)
    if to_time is not None:
        stmt = stmt.where(Slot.start_time <= to_time)

    if not include_booked:
        # Include FREE slots (and any expired HELD already released above).
        stmt = stmt.where(
            or_(
                Slot.status == "FREE",
                and_(Slot.status == "HELD", Slot.held_until <= now),
            )
        )

    stmt = stmt.order_by(Slot.start_time.asc(), Slot.id.asc())
    all_rows = list((await db.execute(stmt)).scalars().all())
    total = len(all_rows)
    page_rows = all_rows[offset : offset + limit]
    items = [_serialize_slot(row) for row in page_rows]

    if released > 0:
        await db.commit()

    return SlotListResponse(
        total=total,
        school_code=normalized_school,
        released_expired_holds=released,
        items=items,
    )


async def hold_interview_slot(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    slot_id: UUID,
    payload: SlotHoldRequest,
) -> SlotHoldResponse:
    """Atomically transition a slot from FREE -> HELD using SELECT ... FOR UPDATE."""
    now = _utc_now()
    target_candidate_id = _resolve_target_candidate_id(actor, payload.candidate_id)

    cand_res = await db.execute(
        select(Candidate).where(Candidate.id == target_candidate_id).with_for_update()
    )
    candidate = cand_res.scalar_one_or_none()
    if candidate is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "CANDIDATE_NOT_FOUND",
                "message": f"Candidate '{target_candidate_id}' not found.",
            },
        )
    _enforce_single_owner_for_automation(actor, candidate)

    slot_res = await db.execute(select(Slot).where(Slot.id == slot_id).with_for_update())
    slot = slot_res.scalar_one_or_none()
    if slot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "SLOT_NOT_FOUND",
                "message": f"Interview slot '{slot_id}' not found.",
            },
        )

    _enforce_responsable_school_scope(
        actor,
        school_code=slot.school_code,
        candidate_school_target=candidate.school_target,
        require_candidate_target=True,
    )

    if slot.start_time <= now:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "SLOT_IN_PAST",
                "message": "Cannot hold an interview slot that has already started.",
            },
        )

    if slot.status == "BOOKED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "SLOT_UNAVAILABLE",
                "message": "This interview slot is already booked.",
            },
        )
    if (
        slot.status == "HELD"
        and slot.held_until is not None
        and slot.held_until > now
        and slot.held_by_candidate_id != target_candidate_id
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "SLOT_HELD_BY_ANOTHER_CANDIDATE",
                "message": "This interview slot is temporarily held by another candidate.",
            },
        )

    held_until = now + timedelta(minutes=payload.hold_minutes)
    slot.status = "HELD"
    slot.held_by_candidate_id = target_candidate_id
    slot.held_until = held_until
    slot.updated_at = now

    db.add(
        AuditLog(
            actor_type=_resolve_audit_actor_type(actor),
            actor_id=str(actor.account_id)[:64],
            action="SLOT_HELD",
            entity_type="slot",
            entity_id=slot.id,
            reason=f"Temporary hold ({payload.hold_minutes}m) before booking confirmation.",
            event_metadata={
                "slot_id": str(slot.id),
                "candidate_id": str(target_candidate_id),
                "school_code": slot.school_code,
                "held_until": held_until.isoformat(),
            },
        )
    )
    await db.flush()
    slot_response = _serialize_slot(slot)
    await db.commit()

    return SlotHoldResponse(
        slot=slot_response,
        held_by_candidate_id=target_candidate_id,
        held_until=held_until,
        message=f"Slot held for {payload.hold_minutes} minutes (FREE -> HELD).",
    )


async def book_interview_slot(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    payload: AppointmentBookRequest,
) -> AppointmentResponse:
    """Atomically book an interview slot (FREE -> HELD -> BOOKED) with zero double-booking."""
    now = _utc_now()
    target_candidate_id = _resolve_target_candidate_id(actor, payload.candidate_id)

    # 1. Idempotent replay check before locking
    existing_evt = await _lookup_idempotent_event(
        db,
        payload.idempotency_key,
        expected_event_type="BOOKED",
    )
    if existing_evt is not None:
        appt_res = await db.execute(
            select(Appointment).where(Appointment.id == existing_evt.appointment_id)
        )
        existing_appt = appt_res.scalar_one_or_none()
        if existing_appt is not None:
            _enforce_appointment_access(actor, existing_appt)
            slot_obj = None
            if existing_appt.slot_id is not None:
                slot_obj = (
                    await db.execute(select(Slot).where(Slot.id == existing_appt.slot_id))
                ).scalar_one_or_none()
            cand_obj = (
                await db.execute(
                    select(Candidate).where(Candidate.id == existing_appt.candidate_id)
                )
            ).scalar_one_or_none()
            return _serialize_appointment(
                existing_appt,
                slot=slot_obj,
                candidate_status=cand_obj.status if cand_obj else None,
                candidate_owner=cand_obj.owner if cand_obj else None,
                idempotent_replay=True,
            )

    # 2. Lock candidate row + slot row atomically with SELECT ... FOR UPDATE
    cand_res = await db.execute(
        select(Candidate).where(Candidate.id == target_candidate_id).with_for_update()
    )
    candidate = cand_res.scalar_one_or_none()
    if candidate is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "CANDIDATE_NOT_FOUND",
                "message": f"Candidate '{target_candidate_id}' not found.",
            },
        )
    _enforce_single_owner_for_automation(actor, candidate)

    slot_res = await db.execute(select(Slot).where(Slot.id == payload.slot_id).with_for_update())
    slot = slot_res.scalar_one_or_none()
    if slot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "SLOT_NOT_FOUND",
                "message": f"Interview slot '{payload.slot_id}' not found.",
            },
        )

    _enforce_responsable_school_scope(
        actor,
        school_code=slot.school_code,
        candidate_school_target=candidate.school_target,
        require_candidate_target=True,
    )

    if slot.start_time <= now:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "SLOT_IN_PAST",
                "message": "Cannot book an interview slot that has already started.",
            },
        )

    # Prevent candidate from holding multiple simultaneous active appointments
    active_appt_res = await db.execute(
        select(Appointment)
        .where(
            Appointment.candidate_id == target_candidate_id,
            Appointment.state.in_(tuple(ACTIVE_APPOINTMENT_STATES)),
        )
        .with_for_update()
    )
    existing_active = active_appt_res.scalar_one_or_none()
    if existing_active is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "ACTIVE_APPOINTMENT_EXISTS",
                "message": (
                    "Candidate already has an active appointment. "
                    "Use /appointments/{id}/reschedule or /cancel first."
                ),
                "existing_appointment_id": str(existing_active.id),
                "existing_slot_id": str(existing_active.slot_id)
                if existing_active.slot_id
                else None,
            },
        )

    # 3. Verify slot lock eligibility and perform atomic FREE -> HELD -> BOOKED transition
    if slot.status == "BOOKED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "SLOT_UNAVAILABLE",
                "message": "This interview slot is already booked.",
            },
        )

    was_already_held_by_candidate = False
    if slot.status == "HELD":
        is_expired = slot.held_until is not None and slot.held_until <= now
        if not is_expired and slot.held_by_candidate_id != target_candidate_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error_code": "SLOT_HELD_BY_ANOTHER_CANDIDATE",
                    "message": "This interview slot is currently held by another candidate.",
                },
            )
        was_already_held_by_candidate = (
            not is_expired and slot.held_by_candidate_id == target_candidate_id
        )

    try:
        if not was_already_held_by_candidate:
            # Explicit FREE -> HELD intermediate lock inside the atomic transaction
            slot.status = "HELD"
            slot.held_by_candidate_id = target_candidate_id
            slot.held_until = now + timedelta(minutes=DEFAULT_HOLD_MINUTES)
            slot.updated_at = now
            await db.flush()

        # Final HELD -> BOOKED transition
        slot.status = "BOOKED"
        slot.held_until = None
        slot.held_by_candidate_id = target_candidate_id
        slot.updated_at = now

        appointment = Appointment(
            candidate_id=target_candidate_id,
            slot_id=slot.id,
            school_code=slot.school_code,
            state="BOOKED",
            reschedules=0,
            booked_at=now,
            notes=payload.notes,
        )
        db.add(appointment)
        await db.flush()

        # Transition candidate status -> SCHEDULED (never overwrite HITL human decisions)
        previous_candidate_status = candidate.status
        if candidate.status not in HUMAN_DECISION_VALUES:
            candidate.status = "SCHEDULED"
        if candidate.school_target is None:
            candidate.school_target = slot.school_code
        candidate.updated_at = now

        transition_trace = (
            "HELD->BOOKED" if was_already_held_by_candidate else "FREE->HELD->BOOKED"
        )
        actor_label = _resolve_event_actor_label(actor)
        resolved_idem_key = payload.idempotency_key or f"{appointment.id}:BOOKED"

        db.add(
            AppointmentEvent(
                appointment_id=appointment.id,
                event_type="BOOKED",
                from_state=None,
                to_state="BOOKED",
                actor=actor_label,
                idempotency_key=resolved_idem_key,
                reason=payload.notes,
                event_metadata={
                    "slot_id": str(slot.id),
                    "school_code": slot.school_code,
                    "slot_transition": transition_trace,
                    "previous_candidate_status": previous_candidate_status,
                },
            )
        )
        db.add(
            AuditLog(
                actor_type=_resolve_audit_actor_type(actor),
                actor_id=str(actor.account_id)[:64],
                action="APPOINTMENT_BOOKED",
                entity_type="appointment",
                entity_id=appointment.id,
                reason=payload.notes or "Interview slot booked via 2.1_Scheduler.",
                event_metadata={
                    "appointment_id": str(appointment.id),
                    "candidate_id": str(target_candidate_id),
                    "slot_id": str(slot.id),
                    "school_code": slot.school_code,
                    "slot_transition": transition_trace,
                },
            )
        )
        db.add(
            OutboxEvent(
                event_type="appointment_booked",
                aggregate_type="appointment",
                aggregate_id=appointment.id,
                payload={
                    "appointment_id": str(appointment.id),
                    "candidate_id": str(target_candidate_id),
                    "slot_id": str(slot.id),
                    "school_code": slot.school_code,
                    "start_time": slot.start_time.isoformat(),
                    "end_time": slot.end_time.isoformat(),
                },
            )
        )
        await db.flush()

        # Materialize Pydantic payload BEFORE commit() to prevent MissingGreenlet
        response_payload = _serialize_appointment(
            appointment,
            slot=slot,
            candidate_status=candidate.status,
            candidate_owner=candidate.owner,
            idempotent_replay=False,
        )
        await db.commit()
        return response_payload

    except IntegrityError as exc:
        await db.rollback()
        logger.warning("Concurrent booking IntegrityError on slot %s: %s", payload.slot_id, exc)
        # If concurrent retry collided on idempotency_key, return the winning booking idempotently
        if payload.idempotency_key:
            replay_evt = await _lookup_idempotent_event(
                db,
                payload.idempotency_key,
                expected_event_type="BOOKED",
            )
            if replay_evt is not None:
                appt_obj = (
                    await db.execute(
                        select(Appointment).where(Appointment.id == replay_evt.appointment_id)
                    )
                ).scalar_one_or_none()
                if appt_obj is not None:
                    _enforce_appointment_access(actor, appt_obj)
                    slot_obj = (
                        (
                            await db.execute(select(Slot).where(Slot.id == appt_obj.slot_id))
                        ).scalar_one_or_none()
                        if appt_obj.slot_id
                        else None
                    )
                    cand_obj = (
                        await db.execute(
                            select(Candidate).where(Candidate.id == appt_obj.candidate_id)
                        )
                    ).scalar_one_or_none()
                    return _serialize_appointment(
                        appt_obj,
                        slot=slot_obj,
                        candidate_status=cand_obj.status if cand_obj else None,
                        candidate_owner=cand_obj.owner if cand_obj else None,
                        idempotent_replay=True,
                    )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "SLOT_UNAVAILABLE",
                "message": "Interview slot was concurrently booked by another request.",
            },
        ) from exc


async def reschedule_appointment(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    appointment_id: UUID,
    payload: AppointmentRescheduleRequest,
) -> AppointmentResponse:
    """Atomically reschedule an appointment (max 2); a 3rd attempt escalates to Human RH (422)."""
    now = _utc_now()

    # 1. Idempotent replay check
    existing_evt = await _lookup_idempotent_event(
        db,
        payload.idempotency_key,
        expected_event_type="RESCHEDULED",
    )
    if existing_evt is not None and existing_evt.appointment_id == appointment_id:
        appt_obj = (
            await db.execute(select(Appointment).where(Appointment.id == appointment_id))
        ).scalar_one_or_none()
        if appt_obj is not None:
            _enforce_appointment_access(actor, appt_obj)
            slot_obj = (
                (
                    await db.execute(select(Slot).where(Slot.id == appt_obj.slot_id))
                ).scalar_one_or_none()
                if appt_obj.slot_id
                else None
            )
            cand_obj = (
                await db.execute(
                    select(Candidate).where(Candidate.id == appt_obj.candidate_id)
                )
            ).scalar_one_or_none()
            return _serialize_appointment(
                appt_obj,
                slot=slot_obj,
                candidate_status=cand_obj.status if cand_obj else None,
                candidate_owner=cand_obj.owner if cand_obj else None,
                idempotent_replay=True,
            )

    # 2. Lock Appointment and Candidate with SELECT ... FOR UPDATE
    appt_res = await db.execute(
        select(Appointment).where(Appointment.id == appointment_id).with_for_update()
    )
    appointment = appt_res.scalar_one_or_none()
    if appointment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "APPOINTMENT_NOT_FOUND",
                "message": f"Appointment '{appointment_id}' not found.",
            },
        )
    _enforce_appointment_access(actor, appointment)

    cand_res = await db.execute(
        select(Candidate).where(Candidate.id == appointment.candidate_id).with_for_update()
    )
    candidate = cand_res.scalar_one_or_none()
    if candidate is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "CANDIDATE_NOT_FOUND",
                "message": f"Candidate '{appointment.candidate_id}' not found.",
            },
        )
    _enforce_single_owner_for_automation(actor, candidate)

    if appointment.state not in RESCHEDULABLE_STATES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "INVALID_APPOINTMENT_STATE",
                "message": (
                    f"Appointment in state '{appointment.state}' cannot be rescheduled."
                ),
                "current_state": appointment.state,
            },
        )

    # 3. Enforce max-2 reschedules: 3rd attempt escalates to Human RH and returns 422
    if int(appointment.reschedules) >= MAX_RESCHEDULES:
        prev_state = appointment.state
        appt_uuid = appointment.id
        cand_uuid = candidate.id
        school_code = appointment.school_code
        current_reschedules = int(appointment.reschedules)

        appointment.state = "ESCALATED"
        appointment.updated_at = now

        if candidate.status not in HUMAN_DECISION_VALUES:
            candidate.status = "ESCALATED"
        candidate.owner = "RH:unassigned"
        candidate.updated_at = now
        new_cand_status = candidate.status

        ticket = RhTicket(
            candidate_id=cand_uuid,
            school_code=school_code,
            reason_code="RESCHEDULE_LIMIT_EXCEEDED",
            summary=(
                f"Candidate exceeded the maximum of {MAX_RESCHEDULES} automated reschedules "
                f"on appointment {appt_uuid}. Human RH follow-up required."
            ),
            priority="HIGH",
            owner="RH:unassigned",
            status="OPEN",
        )
        db.add(ticket)
        await db.flush()
        ticket_uuid = ticket.id

        actor_label = _resolve_event_actor_label(actor)
        esc_idem_key = (
            payload.idempotency_key
            or f"{appt_uuid}:ESCALATED_RESCHEDULE_LIMIT:{current_reschedules + 1}"
        )
        db.add(
            AppointmentEvent(
                appointment_id=appt_uuid,
                event_type="ESCALATED_RESCHEDULE_LIMIT",
                from_state=prev_state,
                to_state="ESCALATED",
                actor=actor_label,
                idempotency_key=esc_idem_key,
                reason=payload.reason or "Maximum of 2 automated reschedules exceeded.",
                event_metadata={
                    "rh_ticket_id": str(ticket_uuid),
                    "reschedules": current_reschedules,
                    "requested_new_slot_id": str(payload.new_slot_id),
                },
            )
        )
        db.add(
            AuditLog(
                actor_type=_resolve_audit_actor_type(actor),
                actor_id=str(actor.account_id)[:64],
                action="APPOINTMENT_ESCALATED_RESCHEDULE_LIMIT",
                entity_type="appointment",
                entity_id=appt_uuid,
                reason=payload.reason or "3rd reschedule attempt escalated to Human RH.",
                event_metadata={
                    "appointment_id": str(appt_uuid),
                    "candidate_id": str(cand_uuid),
                    "school_code": school_code,
                    "rh_ticket_id": str(ticket_uuid),
                    "reschedules": current_reschedules,
                },
            )
        )
        db.add(
            OutboxEvent(
                event_type="appointment_escalated",
                aggregate_type="appointment",
                aggregate_id=appt_uuid,
                payload={
                    "appointment_id": str(appt_uuid),
                    "candidate_id": str(cand_uuid),
                    "school_code": school_code,
                    "rh_ticket_id": str(ticket_uuid),
                    "reason_code": "RESCHEDULE_LIMIT_EXCEEDED",
                },
            )
        )
        await db.commit()

        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "RESCHEDULE_LIMIT_EXCEEDED",
                "message": (
                    f"Maximum of {MAX_RESCHEDULES} automated reschedules reached. "
                    "Appointment and dossier have been escalated to Human RH."
                ),
                "appointment_id": str(appt_uuid),
                "appointment_state": "ESCALATED",
                "candidate_status": new_cand_status,
                "candidate_owner": "RH:unassigned",
                "reschedules": current_reschedules,
                "max_reschedules": MAX_RESCHEDULES,
                "rh_ticket_id": str(ticket_uuid),
            },
        )

    if appointment.slot_id is not None and payload.new_slot_id == appointment.slot_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "SAME_SLOT",
                "message": "new_slot_id must differ from the currently booked slot.",
            },
        )

    # 4. Lock old and new slots in deterministic sorted UUID order to prevent deadlocks
    slot_ids_to_lock: list[UUID] = [payload.new_slot_id]
    if appointment.slot_id is not None:
        slot_ids_to_lock.append(appointment.slot_id)
    slot_ids_to_lock = sorted(set(slot_ids_to_lock))

    locked_slots_res = await db.execute(
        select(Slot).where(Slot.id.in_(slot_ids_to_lock)).order_by(Slot.id.asc()).with_for_update()
    )
    slots_by_id: dict[UUID, Slot] = {s.id: s for s in locked_slots_res.scalars().all()}

    new_slot = slots_by_id.get(payload.new_slot_id)
    if new_slot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "SLOT_NOT_FOUND",
                "message": f"Target interview slot '{payload.new_slot_id}' not found.",
            },
        )
    old_slot = slots_by_id.get(appointment.slot_id) if appointment.slot_id is not None else None

    if new_slot.school_code != appointment.school_code:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "SLOT_SCHOOL_MISMATCH",
                "message": (
                    f"Cannot reschedule an '{appointment.school_code}' appointment onto a "
                    f"'{new_slot.school_code}' slot."
                ),
            },
        )

    if new_slot.start_time <= now:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "SLOT_IN_PAST",
                "message": "Cannot reschedule onto an interview slot that has already started.",
            },
        )

    if new_slot.status == "BOOKED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "SLOT_UNAVAILABLE",
                "message": "Target interview slot is already booked.",
            },
        )

    was_held_by_same = False
    if new_slot.status == "HELD":
        is_expired = new_slot.held_until is not None and new_slot.held_until <= now
        if not is_expired and new_slot.held_by_candidate_id != appointment.candidate_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error_code": "SLOT_HELD_BY_ANOTHER_CANDIDATE",
                    "message": "Target interview slot is held by another candidate.",
                },
            )
        was_held_by_same = (
            not is_expired and new_slot.held_by_candidate_id == appointment.candidate_id
        )

    prev_state = appointment.state
    released_slot_id = old_slot.id if old_slot is not None else None
    new_reschedule_count = int(appointment.reschedules) + 1

    try:
        # Release old slot first
        if old_slot is not None:
            old_slot.status = "FREE"
            old_slot.held_until = None
            old_slot.held_by_candidate_id = None
            old_slot.updated_at = now

        # Atomic FREE -> HELD -> BOOKED on new slot
        if not was_held_by_same:
            new_slot.status = "HELD"
            new_slot.held_by_candidate_id = appointment.candidate_id
            new_slot.held_until = now + timedelta(minutes=DEFAULT_HOLD_MINUTES)
            new_slot.updated_at = now
            await db.flush()

        new_slot.status = "BOOKED"
        new_slot.held_until = None
        new_slot.held_by_candidate_id = appointment.candidate_id
        new_slot.updated_at = now

        appointment.slot_id = new_slot.id
        appointment.reschedules = new_reschedule_count
        appointment.state = "BOOKED"
        appointment.booked_at = now
        appointment.reminded_at = None
        if payload.reason:
            appointment.notes = payload.reason
        appointment.updated_at = now

        actor_label = _resolve_event_actor_label(actor)
        resolved_idem_key = (
            payload.idempotency_key
            or f"{appointment.id}:RESCHEDULED:{new_reschedule_count}:{new_slot.id}"
        )

        db.add(
            AppointmentEvent(
                appointment_id=appointment.id,
                event_type="RESCHEDULED",
                from_state=prev_state,
                to_state="BOOKED",
                actor=actor_label,
                idempotency_key=resolved_idem_key,
                reason=payload.reason,
                event_metadata={
                    "previous_slot_id": str(released_slot_id) if released_slot_id else None,
                    "new_slot_id": str(new_slot.id),
                    "reschedules": new_reschedule_count,
                    "school_code": appointment.school_code,
                },
            )
        )
        db.add(
            AuditLog(
                actor_type=_resolve_audit_actor_type(actor),
                actor_id=str(actor.account_id)[:64],
                action="APPOINTMENT_RESCHEDULED",
                entity_type="appointment",
                entity_id=appointment.id,
                reason=payload.reason or f"Reschedule #{new_reschedule_count}/{MAX_RESCHEDULES}.",
                event_metadata={
                    "appointment_id": str(appointment.id),
                    "candidate_id": str(appointment.candidate_id),
                    "previous_slot_id": str(released_slot_id) if released_slot_id else None,
                    "new_slot_id": str(new_slot.id),
                    "reschedules": new_reschedule_count,
                    "school_code": appointment.school_code,
                },
            )
        )
        db.add(
            OutboxEvent(
                event_type="appointment_rescheduled",
                aggregate_type="appointment",
                aggregate_id=appointment.id,
                payload={
                    "appointment_id": str(appointment.id),
                    "candidate_id": str(appointment.candidate_id),
                    "previous_slot_id": str(released_slot_id) if released_slot_id else None,
                    "new_slot_id": str(new_slot.id),
                    "reschedules": new_reschedule_count,
                    "school_code": appointment.school_code,
                    "start_time": new_slot.start_time.isoformat(),
                    "end_time": new_slot.end_time.isoformat(),
                },
            )
        )
        await db.flush()

        response_payload = _serialize_appointment(
            appointment,
            slot=new_slot,
            candidate_status=candidate.status,
            candidate_owner=candidate.owner,
            released_slot_id=released_slot_id,
            idempotent_replay=False,
        )
        await db.commit()
        return response_payload

    except IntegrityError as exc:
        await db.rollback()
        logger.warning(
            "Concurrent reschedule IntegrityError on appointment %s -> slot %s: %s",
            appointment_id,
            payload.new_slot_id,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "SLOT_UNAVAILABLE",
                "message": "Target interview slot was concurrently booked by another request.",
            },
        ) from exc


async def cancel_appointment(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    appointment_id: UUID,
    payload: AppointmentCancelRequest,
) -> AppointmentResponse:
    """Cancel an appointment, release its interview slot back to FREE, and log audit trail."""
    now = _utc_now()

    existing_evt = await _lookup_idempotent_event(
        db,
        payload.idempotency_key,
        expected_event_type="CANCELLED",
    )
    if existing_evt is not None and existing_evt.appointment_id == appointment_id:
        appt_obj = (
            await db.execute(select(Appointment).where(Appointment.id == appointment_id))
        ).scalar_one_or_none()
        if appt_obj is not None:
            _enforce_appointment_access(actor, appt_obj)
            cand_obj = (
                await db.execute(
                    select(Candidate).where(Candidate.id == appt_obj.candidate_id)
                )
            ).scalar_one_or_none()
            return _serialize_appointment(
                appt_obj,
                slot=None,
                candidate_status=cand_obj.status if cand_obj else None,
                candidate_owner=cand_obj.owner if cand_obj else None,
                idempotent_replay=True,
            )

    appt_res = await db.execute(
        select(Appointment).where(Appointment.id == appointment_id).with_for_update()
    )
    appointment = appt_res.scalar_one_or_none()
    if appointment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "APPOINTMENT_NOT_FOUND",
                "message": f"Appointment '{appointment_id}' not found.",
            },
        )
    _enforce_appointment_access(actor, appointment)

    if appointment.state in FORBIDDEN_CANCEL_STATES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "CANNOT_CANCEL_ATTENDED",
                "message": "An attended interview appointment cannot be cancelled.",
            },
        )
    if appointment.state == "CANCELLED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "ALREADY_CANCELLED",
                "message": "This appointment has already been cancelled.",
            },
        )

    cand_res = await db.execute(
        select(Candidate).where(Candidate.id == appointment.candidate_id).with_for_update()
    )
    candidate = cand_res.scalar_one_or_none()

    released_slot_id: UUID | None = None
    if appointment.slot_id is not None:
        slot_res = await db.execute(
            select(Slot).where(Slot.id == appointment.slot_id).with_for_update()
        )
        slot = slot_res.scalar_one_or_none()
        if slot is not None:
            released_slot_id = slot.id
            slot.status = "FREE"
            slot.held_until = None
            slot.held_by_candidate_id = None
            slot.updated_at = now

    prev_state = appointment.state
    appointment.state = "CANCELLED"
    appointment.slot_id = None
    if payload.reason:
        appointment.notes = payload.reason
    appointment.updated_at = now

    actor_label = _resolve_event_actor_label(actor)
    resolved_idem_key = payload.idempotency_key or f"{appointment.id}:CANCELLED"

    db.add(
        AppointmentEvent(
            appointment_id=appointment.id,
            event_type="CANCELLED",
            from_state=prev_state,
            to_state="CANCELLED",
            actor=actor_label,
            idempotency_key=resolved_idem_key,
            reason=payload.reason,
            event_metadata={
                "released_slot_id": str(released_slot_id) if released_slot_id else None,
                "school_code": appointment.school_code,
            },
        )
    )
    db.add(
        AuditLog(
            actor_type=_resolve_audit_actor_type(actor),
            actor_id=str(actor.account_id)[:64],
            action="APPOINTMENT_CANCELLED",
            entity_type="appointment",
            entity_id=appointment.id,
            reason=payload.reason or "Appointment cancelled and slot released to FREE.",
            event_metadata={
                "appointment_id": str(appointment.id),
                "candidate_id": str(appointment.candidate_id),
                "released_slot_id": str(released_slot_id) if released_slot_id else None,
                "school_code": appointment.school_code,
                "previous_state": prev_state,
            },
        )
    )
    db.add(
        OutboxEvent(
            event_type="appointment_cancelled",
            aggregate_type="appointment",
            aggregate_id=appointment.id,
            payload={
                "appointment_id": str(appointment.id),
                "candidate_id": str(appointment.candidate_id),
                "released_slot_id": str(released_slot_id) if released_slot_id else None,
                "school_code": appointment.school_code,
                "reason": payload.reason,
            },
        )
    )
    await db.flush()

    response_payload = _serialize_appointment(
        appointment,
        slot=None,
        candidate_status=candidate.status if candidate else None,
        candidate_owner=candidate.owner if candidate else None,
        released_slot_id=released_slot_id,
        idempotent_replay=False,
    )
    await db.commit()
    return response_payload


async def get_appointment_by_id(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    appointment_id: UUID,
) -> AppointmentResponse:
    """Retrieve a single appointment with strict anti-IDOR and school_scope enforcement."""
    appt = (
        await db.execute(select(Appointment).where(Appointment.id == appointment_id))
    ).scalar_one_or_none()
    if appt is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "APPOINTMENT_NOT_FOUND",
                "message": f"Appointment '{appointment_id}' not found.",
            },
        )
    _enforce_appointment_access(actor, appt, allow_direction_read=True)

    slot_obj = (
        (await db.execute(select(Slot).where(Slot.id == appt.slot_id))).scalar_one_or_none()
        if appt.slot_id is not None
        else None
    )
    cand_obj = (
        await db.execute(select(Candidate).where(Candidate.id == appt.candidate_id))
    ).scalar_one_or_none()

    return _serialize_appointment(
        appt,
        slot=slot_obj,
        candidate_status=cand_obj.status if cand_obj else None,
        candidate_owner=cand_obj.owner if cand_obj else None,
    )


async def list_appointments(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    candidate_id: UUID | None = None,
    school_code: str | None = None,
    state: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> AppointmentListResponse:
    """List appointments scoped strictly to the authenticated candidate or staff RBAC scope."""
    normalized_school = _normalize_school_code(school_code)
    stmt = select(Appointment)

    if is_candidate_role(actor.role):
        if not actor.candidate_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "CANDIDATE_IDENTITY_MISSING",
                    "message": "Authenticated candidate token does not carry a candidate_id.",
                },
            )
        actor_cid = UUID(str(actor.candidate_id))
        if candidate_id is not None and candidate_id != actor_cid:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "FORBIDDEN_CROSS_CANDIDATE",
                    "message": "Candidates can only list their own appointments.",
                },
            )
        stmt = stmt.where(Appointment.candidate_id == actor_cid)
    else:
        if actor.role not in {"rh", "responsable", "admin", "direction"}:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "INSUFFICIENT_ROLE",
                    "message": f"Role '{actor.role}' cannot list appointments.",
                },
            )
        if actor.role == "responsable":
            _enforce_responsable_school_scope(actor, school_code=normalized_school)
            normalized_school = (actor.school_scope or "").strip().lower()
        if candidate_id is not None:
            stmt = stmt.where(Appointment.candidate_id == candidate_id)

    if normalized_school is not None:
        stmt = stmt.where(Appointment.school_code == normalized_school)
    if state is not None and state.strip():
        stmt = stmt.where(Appointment.state == state.strip().upper())

    stmt = stmt.order_by(Appointment.created_at.desc(), Appointment.id.desc())
    all_rows = list((await db.execute(stmt)).scalars().all())
    total = len(all_rows)
    page_rows = all_rows[offset : offset + limit]

    slot_ids = [r.slot_id for r in page_rows if r.slot_id is not None]
    slots_by_id: dict[UUID, Slot] = {}
    if slot_ids:
        slot_rows = (await db.execute(select(Slot).where(Slot.id.in_(slot_ids)))).scalars().all()
        slots_by_id = {s.id: s for s in slot_rows}

    cand_ids = list({r.candidate_id for r in page_rows})
    cands_by_id: dict[UUID, Candidate] = {}
    if cand_ids:
        cand_rows = (
            (await db.execute(select(Candidate).where(Candidate.id.in_(cand_ids)))).scalars().all()
        )
        cands_by_id = {c.id: c for c in cand_rows}

    items: list[AppointmentResponse] = []
    for row in page_rows:
        cand = cands_by_id.get(row.candidate_id)
        slot = slots_by_id.get(row.slot_id) if row.slot_id is not None else None
        items.append(
            _serialize_appointment(
                row,
                slot=slot,
                candidate_status=cand.status if cand else None,
                candidate_owner=cand.owner if cand else None,
            )
        )

    return AppointmentListResponse(total=total, items=items)
