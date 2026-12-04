"""Pydantic v2 schemas for interview slots & appointment scheduling (2.1_Scheduler — SA-83)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

SchoolCode = Literal["iit", "isb", "isa"]
SlotStatus = Literal["FREE", "HELD", "BOOKED"]
AppointmentState = Literal[
    "AWAITING_SLOT",
    "INVITED",
    "BOOKED",
    "REMINDED",
    "ATTENDED",
    "CANCELLED",
    "NO_SHOW",
    "ESCALATED",
    "WITHDRAWN",
]


class SlotResponse(BaseModel):
    """Interview availability slot published for a school's NAU Responsable."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    responsable_id: UUID
    school_code: SchoolCode
    start_time: datetime
    end_time: datetime
    room_or_link: str | None = None
    status: SlotStatus
    held_until: datetime | None = None
    held_by_candidate_id: UUID | None = None
    created_at: datetime
    updated_at: datetime


class SlotListResponse(BaseModel):
    """Paginated list of interview slots returned by GET /api/v1/appointments/slots."""

    total: int = Field(ge=0)
    school_code: str | None = None
    released_expired_holds: int = Field(default=0, ge=0)
    items: list[SlotResponse] = Field(default_factory=list)


class SlotHoldRequest(BaseModel):
    """Request body for POST /api/v1/appointments/slots/{slot_id}/hold (FREE -> HELD)."""

    candidate_id: UUID | None = Field(
        default=None,
        description=(
            "Target candidate UUID. Optional for authenticated students (resolved from JWT); "
            "required when staff holds a slot on behalf of a candidate."
        ),
    )
    hold_minutes: int = Field(
        default=10,
        ge=1,
        le=60,
        description="Temporary hold TTL in minutes before automatic release.",
    )


class SlotHoldResponse(BaseModel):
    """Response returned when a slot is atomically held (FREE -> HELD)."""

    slot: SlotResponse
    held_by_candidate_id: UUID
    held_until: datetime
    message: str


class AppointmentBookRequest(BaseModel):
    """Request body for POST /api/v1/appointments/book (atomic FREE -> HELD -> BOOKED)."""

    slot_id: UUID = Field(..., description="UUID of the core.slot to book atomically.")
    candidate_id: UUID | None = Field(
        default=None,
        description=(
            "Target candidate UUID. Optional for authenticated students (resolved from JWT); "
            "required when staff books on behalf of a candidate."
        ),
    )
    notes: str | None = Field(
        default=None,
        max_length=1000,
        description="Optional booking note (never store sensitive PII).",
    )
    idempotency_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Optional caller idempotency key preventing duplicate bookings on retry.",
    )

    @field_validator("idempotency_key", "notes", mode="before")
    @classmethod
    def _strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None


class AppointmentRescheduleRequest(BaseModel):
    """Request body for POST /api/v1/appointments/{appointment_id}/reschedule (max 2)."""

    new_slot_id: UUID = Field(..., description="UUID of the new FREE/HELD slot to move to.")
    reason: str | None = Field(
        default=None,
        max_length=500,
        description="Optional candidate/staff reason for rescheduling.",
    )
    idempotency_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Optional idempotency key to prevent duplicate reschedule processing.",
    )

    @field_validator("idempotency_key", "reason", mode="before")
    @classmethod
    def _strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None


class AppointmentCancelRequest(BaseModel):
    """Request body for POST /api/v1/appointments/{appointment_id}/cancel."""

    reason: str | None = Field(
        default=None,
        max_length=500,
        description="Optional cancellation reason logged to appointment_event & audit_log.",
    )
    idempotency_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Optional idempotency key for safe cancel retries.",
    )

    @field_validator("idempotency_key", "reason", mode="before")
    @classmethod
    def _strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None


class AppointmentResponse(BaseModel):
    """Canonical representation of an interview appointment with slot snapshot."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    candidate_id: UUID
    slot_id: UUID | None = None
    school_code: SchoolCode
    state: AppointmentState
    reschedules: int = Field(ge=0, le=2)
    max_reschedules: int = 2
    remaining_reschedules: int = Field(ge=0, le=2)
    candidate_status: str | None = None
    candidate_owner: str | None = None
    invited_at: datetime | None = None
    booked_at: datetime | None = None
    reminded_at: datetime | None = None
    attended_at: datetime | None = None
    notes: str | None = None
    slot: SlotResponse | None = None
    released_slot_id: UUID | None = None
    idempotent_replay: bool = False
    created_at: datetime
    updated_at: datetime


class AppointmentListResponse(BaseModel):
    """List of appointments for a candidate or school scope."""

    total: int = Field(ge=0)
    items: list[AppointmentResponse] = Field(default_factory=list)
