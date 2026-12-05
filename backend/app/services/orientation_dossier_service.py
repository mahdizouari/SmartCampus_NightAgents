"""Persistence and lifecycle helpers for candidate orientation dossiers (SA-78)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.users import Candidate, CandidateProfile
from app.schemas.agent import assert_vision_status_transition_allowed
from app.schemas.orientation import (
    OrientationDossierResponse,
    OrientationDossierUpsert,
)
from app.services.guest_session_service import _load_guest_state, _persist_guest_state

_PROFILE_FACT_FIELDS = (
    "diploma_level",
    "bac_section",
    "general_average",
    "subject_grades",
    "target_schools",
    "preferred_tracks",
)


def _status_after_profile_update(
    current_status: str,
    payload: OrientationDossierUpsert,
) -> str:
    """Advance profile completion and track selection without assigning eligibility."""
    target_status = current_status
    if current_status in {"ANONYMOUS", "AUTHENTICATED", "DORMANT"}:
        target_status = "PROFILING"
    elif (
        current_status in {"ELIGIBLE", "INELIGIBLE"}
        and "preferred_tracks" in payload.model_fields_set
        and payload.preferred_tracks
    ):
        target_status = "ORIENTED"

    if target_status != current_status:
        assert_vision_status_transition_allowed(target_status, current_status)
    return target_status


def _apply_payload(
    existing: dict[str, Any],
    payload: OrientationDossierUpsert,
) -> dict[str, Any]:
    updated = dict(existing)
    updated.update(payload.model_dump(mode="json", exclude_unset=True))
    for field in _PROFILE_FACT_FIELDS:
        default = [] if field in {"subject_grades", "target_schools", "preferred_tracks"} else None
        updated.setdefault(field, default)
    return updated


def _response(
    data: dict[str, Any],
    *,
    actor_stage: str,
    candidate_id: UUID | None = None,
    session_id: UUID | None = None,
) -> OrientationDossierResponse:
    return OrientationDossierResponse(
        actor_stage=actor_stage,
        candidate_id=candidate_id,
        session_id=session_id,
        status=data["status"],
        diploma_level=data.get("diploma_level"),
        bac_section=data.get("bac_section"),
        general_average=data.get("general_average"),
        subject_grades=data.get("subject_grades") or [],
        target_schools=data.get("target_schools") or [],
        preferred_tracks=data.get("preferred_tracks") or [],
    )


def _candidate_response(
    candidate: Candidate,
    profile: CandidateProfile,
) -> OrientationDossierResponse:
    facts = dict(profile.facts or {})
    data = {
        "status": candidate.status,
        "diploma_level": facts.get("diploma_level", profile.current_education_level),
        "bac_section": facts.get("bac_section"),
        "general_average": facts.get(
            "general_average",
            float(profile.declared_overall_avg)
            if profile.declared_overall_avg is not None
            else None,
        ),
        "subject_grades": facts.get("subject_grades") or [],
        "target_schools": facts.get("target_schools") or [],
        "preferred_tracks": facts.get("preferred_tracks") or [],
    }
    return _response(
        data,
        actor_stage="CANDIDATE",
        candidate_id=candidate.id,
    )


async def get_guest_orientation_dossier(
    session_id: UUID,
    *,
    session_data: dict[str, Any],
) -> OrientationDossierResponse:
    dossier = session_data.get("orientation_dossier")
    if not isinstance(dossier, dict):
        raise LookupError("Orientation dossier not found for this guest session.")
    return _response(
        dossier,
        actor_stage="VISITOR",
        session_id=session_id,
    )


async def upsert_guest_orientation_dossier(
    session_id: UUID,
    *,
    session_data: dict[str, Any],
    payload: OrientationDossierUpsert,
    redis_client: Redis | None = None,
) -> OrientationDossierResponse:
    """Create or partially update a dossier in the signed guest session's Redis hash."""
    existing = session_data.get("orientation_dossier")
    if not isinstance(existing, dict):
        existing = {}
    current_status = str(existing.get("status") or session_data.get("step") or "ANONYMOUS")
    data = _apply_payload(existing, payload)
    data["status"] = _status_after_profile_update(current_status, payload)

    patch: dict[str, Any] = {
        "orientation_dossier": data,
        "step": data["status"],
    }

    declared_facts = session_data.get("declared_facts")
    merged_facts = dict(declared_facts) if isinstance(declared_facts, dict) else {}
    compatibility_fields = {
        "diploma_level": "current_education_level",
        "bac_section": "bac_section",
        "general_average": "declared_overall_avg",
        "subject_grades": "subject_grades",
        "target_schools": "target_schools",
        "preferred_tracks": "preferred_tracks",
    }
    for field, compatibility_field in compatibility_fields.items():
        if field not in payload.model_fields_set:
            continue
        value = data.get(field)
        if value is None:
            merged_facts.pop(compatibility_field, None)
        else:
            merged_facts[compatibility_field] = value
    patch["declared_facts"] = merged_facts

    if "target_schools" in payload.model_fields_set:
        schools = data.get("target_schools") or []
        patch["school_target"] = schools[0] if len(schools) == 1 else None

    await _persist_guest_state(
        session_id,
        patch,
        ttl_seconds=settings.GUEST_SESSION_TTL_SECONDS,
        redis_client=redis_client,
    )
    return _response(data, actor_stage="VISITOR", session_id=session_id)


async def update_guest_orientation_status(
    session_id: UUID,
    target_status: str,
    *,
    redis_client: Redis | None = None,
) -> bool:
    """Apply a deterministic eligibility result to an existing guest dossier."""
    if target_status not in {"ELIGIBLE", "INELIGIBLE"}:
        raise ValueError("Only deterministic eligibility results can update this status.")
    session_data = await _load_guest_state(session_id, redis_client=redis_client)
    if session_data is None:
        return False
    dossier = session_data.get("orientation_dossier")
    if not isinstance(dossier, dict) or dossier.get("status") != "PROFILING":
        return False
    assert_vision_status_transition_allowed(target_status, "PROFILING")
    updated = dict(dossier)
    updated["status"] = target_status
    await _persist_guest_state(
        session_id,
        {"orientation_dossier": updated, "step": target_status},
        ttl_seconds=settings.GUEST_SESSION_TTL_SECONDS,
        redis_client=redis_client,
    )
    return True


async def get_candidate_orientation_dossier(
    db: AsyncSession,
    candidate: Candidate,
) -> OrientationDossierResponse:
    profile = await db.get(CandidateProfile, candidate.id)
    if profile is None:
        raise LookupError("Orientation dossier not found for this candidate.")
    return _candidate_response(candidate, profile)


async def upsert_candidate_orientation_dossier(
    db: AsyncSession,
    candidate: Candidate,
    payload: OrientationDossierUpsert,
) -> OrientationDossierResponse:
    """Create or partially update the candidate's PostgreSQL profile and lifecycle status."""
    profile = await db.get(CandidateProfile, candidate.id)
    if profile is None:
        profile = CandidateProfile(
            candidate_id=candidate.id,
            facts={},
            summary="",
        )
        db.add(profile)

    facts = dict(profile.facts or {})
    updates = payload.model_dump(mode="json", exclude_unset=True)
    facts.update(updates)
    profile.facts = facts
    if "diploma_level" in payload.model_fields_set:
        profile.current_education_level = payload.diploma_level
    if "general_average" in payload.model_fields_set:
        profile.declared_overall_avg = (
            Decimal(str(payload.general_average))
            if payload.general_average is not None
            else None
        )
    if "target_schools" in payload.model_fields_set:
        schools = facts.get("target_schools") or []
        candidate.school_target = schools[0] if len(schools) == 1 else None

    now = datetime.now(UTC)
    profile.updated_at = now
    candidate.status = _status_after_profile_update(candidate.status, payload)
    candidate.updated_at = now
    result = _candidate_response(candidate, profile)
    await db.commit()
    return result


async def update_candidate_orientation_status(
    db: AsyncSession,
    candidate: Candidate,
    target_status: str,
) -> bool:
    """Record an eligibility result only while the candidate is in the profiling stage."""
    if candidate.status != "PROFILING":
        return False
    if target_status not in {"ELIGIBLE", "INELIGIBLE"}:
        raise ValueError("Only deterministic eligibility results can update this status.")
    assert_vision_status_transition_allowed(target_status, candidate.status)
    candidate.status = target_status
    candidate.updated_at = datetime.now(UTC)
    await db.commit()
    return True
