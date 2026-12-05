"""Transactional candidate pre-inscription submission and retrieval (SA-82)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import CurrentActor, is_candidate_role
from app.models.base import SCHOOL_CODES
from app.models.catalog import Program, School
from app.models.preinscription import Preinscription
from app.models.schools import SCHOOL_MODELS
from app.models.users import (
    AuditLog,
    Candidate,
    CandidateDocument,
    CandidateProfile,
    Consent,
)
from app.schemas.agent import assert_vision_status_transition_allowed
from app.schemas.preinscription import (
    PreinscriptionCreateRequest,
    PreinscriptionListResponse,
    PreinscriptionResponse,
)
from app.services.vision_supervisor import (
    build_outbox_handoff_spec,
    enqueue_jarvis_outbox_event,
)

logger = logging.getLogger(__name__)

# Authenticated candidates who progressed through SA-78 orientation (PROFILING -> ELIGIBLE ->
# ORIENTED) remain authenticated and must be allowed to submit their pre-inscription without
# regressing back to AUTHENTICATED. Unauthenticated (ANONYMOUS), INELIGIBLE, WITHDRAWN,
# ESCALATED, and terminal human-decided statuses stay strictly blocked.
AUTHENTICATED_PREINSCRIPTION_READY_STATUSES: frozenset[str] = frozenset(
    {"PROFILING", "ELIGIBLE", "ORIENTED"}
)


def assert_authenticated_preinscription_status_allowed(current_status: str) -> None:
    """Validate candidate lifecycle readiness for an authenticated pre-inscription."""
    effective_status = (
        "AUTHENTICATED"
        if current_status in AUTHENTICATED_PREINSCRIPTION_READY_STATUSES
        else current_status
    )
    assert_vision_status_transition_allowed(
        "PREINSCRIBED",
        current_status=effective_status,
        require_current_status=True,
    )


def _candidate_identity(actor: CurrentActor) -> tuple[UUID, UUID]:
    if not is_candidate_role(actor.role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only authenticated candidates can access pre-inscriptions.",
        )
    try:
        candidate_id = UUID(str(actor.candidate_id))
        account_id = UUID(actor.account_id)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The authenticated account is not linked to a candidate profile.",
        ) from exc
    return candidate_id, account_id


async def _load_owned_candidate(
    db: AsyncSession,
    actor: CurrentActor,
    *,
    for_update: bool = False,
) -> Candidate:
    candidate_id, account_id = _candidate_identity(actor)
    statement = select(Candidate).where(Candidate.id == candidate_id)
    if for_update:
        statement = statement.with_for_update()
    result = await db.execute(statement)
    candidate = result.scalar_one_or_none()
    if candidate is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Candidate profile not found.",
        )
    if candidate.account_id != account_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Candidates can only access their own pre-inscriptions.",
        )
    return candidate


async def submit_preinscription(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    payload: PreinscriptionCreateRequest,
) -> PreinscriptionResponse:
    """Validate requirements and atomically persist the core and school records."""
    candidate = await _load_owned_candidate(db, actor, for_update=True)

    try:
        assert_authenticated_preinscription_status_allowed(candidate.status)
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "CANDIDATE_STATUS_NOT_READY",
                "message": "The candidate status does not allow pre-inscription.",
            },
        ) from exc

    duplicate_result = await db.execute(
        select(Preinscription).where(
            Preinscription.candidate_id == candidate.id,
            Preinscription.school_code == payload.school_code,
        )
    )
    if duplicate_result.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "PREINSCRIPTION_ALREADY_EXISTS",
                "message": "A pre-inscription already exists for this candidate and school.",
            },
        )

    school = await db.get(School, payload.school_code)
    program = await db.get(Program, payload.program_id)
    if (
        school is None
        or not school.is_active
        or program is None
        or not program.is_active
        or program.school_code != payload.school_code
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "PROGRAM_SCHOOL_MISMATCH",
                "message": "The selected active program does not belong to the requested school.",
            },
        )

    consent_result = await db.execute(
        select(Consent)
        .where(
            Consent.candidate_id == candidate.id,
            Consent.purpose == "ADMISSION_FOLLOWUP",
        )
        .order_by(Consent.given_at.desc(), Consent.id.desc())
        .limit(1)
    )
    consent = consent_result.scalar_one_or_none()
    if consent is None or not consent.granted or consent.revoked_at is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "ADMISSION_CONSENT_REQUIRED",
                "message": "A current INPDP admission-follow-up consent is required.",
            },
        )

    profile = await db.get(CandidateProfile, candidate.id)
    if profile is None or not (profile.current_education_level or "").strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "PROFILE_INCOMPLETE",
                "message": "The candidate's current education level is required.",
            },
        )

    document_result = await db.execute(
        select(CandidateDocument)
        .where(
            CandidateDocument.candidate_id == candidate.id,
            CandidateDocument.type.in_(("RELEVE_BAC", "RELEVE_UNIVERSITAIRE")),
            CandidateDocument.verification_status.in_(("CONFIRMED_BY_STUDENT", "VERIFIED")),
        )
        .order_by(CandidateDocument.uploaded_at.desc(), CandidateDocument.id.desc())
        .limit(1)
    )
    document = document_result.scalar_one_or_none()
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "CONFIRMED_TRANSCRIPT_REQUIRED",
                "message": "A transcript confirmed by the candidate is required.",
            },
        )

    dossier_model = SCHOOL_MODELS[payload.school_code].dossier
    dossier = dossier_model(
        dossier_number=f"{payload.school_code.upper()}-{uuid4().hex[:16].upper()}",
        candidate_id=candidate.id,
        program_id=program.id,
        document_id=document.id,
        confirmed_profile={
            "current_education_level": profile.current_education_level,
            "current_specialty": profile.current_specialty,
            "declared_overall_avg": (
                str(profile.declared_overall_avg)
                if profile.declared_overall_avg is not None
                else None
            ),
        },
        status="PREINSCRIBED",
    )
    now = datetime.now(UTC)
    candidate.status = "PREINSCRIBED"
    candidate.updated_at = now

    try:
        db.add(dossier)
        await db.flush()

        preinscription = Preinscription(
            candidate_id=candidate.id,
            program_id=program.id,
            school_code=payload.school_code,
            dossier_id=dossier.id,
            status="PREINSCRIBED",
            submitted_at=now,
        )
        db.add(preinscription)
        await db.flush()

        db.add(
            AuditLog(
                actor_type="CANDIDATE",
                actor_id=str(candidate.account_id),
                action="preinscription.submitted",
                entity_type="preinscription",
                entity_id=preinscription.id,
                reason="Candidate submitted an INPDP-consented pre-inscription.",
                event_metadata={
                    "school_code": payload.school_code,
                    "program_id": str(program.id),
                    "dossier_id": str(dossier.id),
                    "document_id": str(document.id),
                },
            )
        )
        handoff = build_outbox_handoff_spec(
            candidate_id=candidate.id,
            target_status="PREINSCRIBED",
            school_code=payload.school_code,
            payload={
                "preinscription_id": str(preinscription.id),
                "program_id": str(program.id),
                "dossier_id": str(dossier.id),
                "submitted_via": "1.6_Registrar",
            },
        )
        await enqueue_jarvis_outbox_event(db, handoff, commit=False)

        response = PreinscriptionResponse(
            id=preinscription.id,
            candidate_id=candidate.id,
            program_id=program.id,
            school_code=payload.school_code,
            dossier_id=dossier.id,
            status="PREINSCRIBED",
            submitted_at=now,
        )
        await db.commit()
        return response
    except IntegrityError as exc:
        await db.rollback()
        original_error = getattr(exc.orig, "orig", exc.orig)
        constraint_name = getattr(
            getattr(exc.orig, "diag", None),
            "constraint_name",
            None,
        ) or getattr(original_error, "constraint_name", None)
        sqlstate = getattr(original_error, "sqlstate", None)
        logger.warning(
            "Pre-inscription transaction failed an integrity constraint "
            "(sqlstate=%s, constraint=%s)",
            sqlstate,
            constraint_name,
        )
        if sqlstate != "23505":
            raise
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "PREINSCRIPTION_CONFLICT",
                "message": "The pre-inscription conflicts with an existing record.",
            },
        ) from exc


async def list_candidate_preinscriptions(
    db: AsyncSession,
    *,
    actor: CurrentActor,
) -> PreinscriptionListResponse:
    """Return only the caller's applications with status from the school dossier."""
    candidate = await _load_owned_candidate(db, actor)
    result = await db.execute(
        select(Preinscription)
        .where(Preinscription.candidate_id == candidate.id)
        .order_by(Preinscription.submitted_at.desc(), Preinscription.id.desc())
    )
    preinscriptions = result.scalars().all()
    dossier_ids_by_school: dict[str, list[UUID]] = {}
    for preinscription in preinscriptions:
        dossier_ids_by_school.setdefault(preinscription.school_code, []).append(
            preinscription.dossier_id
        )

    statuses: dict[tuple[str, UUID], str] = {}
    for school_code, dossier_ids in dossier_ids_by_school.items():
        if school_code not in SCHOOL_CODES:
            raise RuntimeError("Pre-inscription contains an unsupported school code.")
        dossier_model = SCHOOL_MODELS[school_code].dossier
        dossier_result = await db.execute(
            select(dossier_model.id, dossier_model.status).where(dossier_model.id.in_(dossier_ids))
        )
        for dossier_id, dossier_status in dossier_result.all():
            statuses[(school_code, dossier_id)] = dossier_status

    items: list[PreinscriptionResponse] = []
    for preinscription in preinscriptions:
        dossier_status = statuses.get((preinscription.school_code, preinscription.dossier_id))
        if dossier_status is None:
            logger.error(
                "Pre-inscription %s references a missing school dossier",
                preinscription.id,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "error_code": "PREINSCRIPTION_DOSSIER_MISSING",
                    "message": "A pre-inscription dossier could not be loaded.",
                },
            )
        items.append(
            PreinscriptionResponse(
                id=preinscription.id,
                candidate_id=preinscription.candidate_id,
                program_id=preinscription.program_id,
                school_code=preinscription.school_code,
                dossier_id=preinscription.dossier_id,
                status=dossier_status,
                submitted_at=preinscription.submitted_at,
            )
        )

    return PreinscriptionListResponse(total=len(items), items=items)
