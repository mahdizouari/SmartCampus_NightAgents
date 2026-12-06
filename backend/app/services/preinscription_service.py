"""Transactional candidate pre-inscription submission and retrieval (SA-82)."""

from __future__ import annotations

import logging
import unicodedata
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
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
    DeclaredGrade,
)
from app.schemas.agent import assert_vision_status_transition_allowed
from app.schemas.eligibility import EligibilityEvaluationRequest, SubjectGradeInput
from app.schemas.preinscription import (
    CoherenceCheckReport,
    CoherenceCheckRequest,
    PreinscriptionCreateRequest,
    PreinscriptionListResponse,
    PreinscriptionPrefillGrade,
    PreinscriptionPrefillResponse,
    PreinscriptionResponse,
)
from app.services.eligibility_service import (
    evaluate_eligibility_and_compatibility,
    extract_interests_from_profile_facts,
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

    has_declared_fields = any(
        val is not None
        for val in (
            payload.declared_average,
            payload.declared_bac_section,
            payload.declared_diploma_stage,
            payload.declared_session_year,
        )
    )
    coherence_report: CoherenceCheckReport | None = None
    if has_declared_fields:
        coherence_report = await validate_transcript_vs_preinscription(
            candidate.id,
            {
                "declared_average": payload.declared_average,
                "declared_bac_section": payload.declared_bac_section,
                "declared_diploma_stage": payload.declared_diploma_stage,
                "declared_session_year": payload.declared_session_year,
            },
            db,
            document=document,
            profile=profile,
            actor_id=str(candidate.account_id),
            persist=True,
        )

    confirmed_profile_payload: dict[str, Any] = {
        "current_education_level": profile.current_education_level,
        "current_specialty": profile.current_specialty,
        "declared_overall_avg": (
            str(profile.declared_overall_avg)
            if profile.declared_overall_avg is not None
            else None
        ),
    }
    if coherence_report is not None:
        confirmed_profile_payload["coherence_report"] = coherence_report.model_dump(mode="json")

    dossier_model = SCHOOL_MODELS[payload.school_code].dossier
    dossier = dossier_model(
        dossier_number=f"{payload.school_code.upper()}-{uuid4().hex[:16].upper()}",
        candidate_id=candidate.id,
        program_id=program.id,
        document_id=document.id,
        confirmed_profile=confirmed_profile_payload,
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
            coherence_report=coherence_report,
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


async def get_candidate_preinscription_prefill(
    db: AsyncSession,
    *,
    actor: CurrentActor,
) -> PreinscriptionPrefillResponse:
    """Build pre-inscription fields and eligibility only from the latest confirmed transcript."""
    candidate = await _load_owned_candidate(db, actor)
    document_result = await db.execute(
        select(CandidateDocument)
        .where(
            CandidateDocument.candidate_id == candidate.id,
            CandidateDocument.type.in_(("RELEVE_BAC", "RELEVE_UNIVERSITAIRE")),
        )
        .order_by(CandidateDocument.uploaded_at.desc(), CandidateDocument.id.desc())
        .limit(1)
    )
    document = document_result.scalar_one_or_none()
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "CONFIRMED_TRANSCRIPT_REQUIRED",
                "message": "A transcript must be uploaded and confirmed before prefill.",
            },
        )
    if document.verification_status not in {"CONFIRMED_BY_STUDENT", "VERIFIED"}:
        error_code = (
            "TRANSCRIPT_REVIEW_REQUIRED"
            if document.verification_status == "MISMATCH_RH"
            else "TRANSCRIPT_CONFIRMATION_REQUIRED"
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": error_code,
                "message": "The latest transcript must be confirmed before eligibility scoring.",
            },
        )

    profile_result = await db.execute(
        select(CandidateProfile).where(CandidateProfile.candidate_id == candidate.id)
    )
    profile = profile_result.scalar_one_or_none()
    extraction = document.ocr_json if isinstance(document.ocr_json, dict) else {}
    profile_facts = profile.facts if profile and isinstance(profile.facts, dict) else {}
    profile_extraction = profile_facts.get("transcript_extraction")
    profile_matches_document = (
        isinstance(profile_extraction, dict)
        and profile_extraction.get("last_document_id") == str(document.id)
    )

    diploma_stage = extraction.get("diploma_stage")
    if not diploma_stage and profile_matches_document and profile is not None:
        diploma_stage = profile.current_education_level
    bac_section = extraction.get("bac_section") if document.type == "RELEVE_BAC" else None
    specialty = extraction.get("program_title") if document.type == "RELEVE_UNIVERSITAIRE" else None
    if not specialty:
        specialty = bac_section
    if not specialty and profile_matches_document and profile is not None:
        specialty = profile.current_specialty

    general_average = extraction.get("general_average")
    if general_average is None:
        general_average = extraction.get("calculated_average")
    if (
        general_average is None
        and profile_matches_document
        and profile is not None
        and profile.declared_overall_avg is not None
    ):
        general_average = float(profile.declared_overall_avg)

    grades_result = await db.execute(
        select(DeclaredGrade)
        .where(
            DeclaredGrade.candidate_id == candidate.id,
            DeclaredGrade.source_document_id == document.id,
            DeclaredGrade.entry_source.in_(("VLM_CONFIRMED", "RH_CORRECTED")),
        )
        .order_by(DeclaredGrade.subject_name.asc())
    )
    grade_rows = list(grades_result.scalars().all())
    prefill_grades = [
        PreinscriptionPrefillGrade(
            diploma_stage=grade.diploma_stage,
            subject_name=grade.subject_name,
            grade_value=float(grade.grade_value),
            grade_scale=float(grade.grade_scale),
            coefficient=float(grade.coefficient) if grade.coefficient is not None else None,
            entry_source=grade.entry_source,
            confidence_score=(
                float(grade.confidence_score)
                if grade.confidence_score is not None
                else None
            ),
        )
        for grade in grade_rows
    ]

    evaluation_request = EligibilityEvaluationRequest(
        current_diploma_level=diploma_stage,
        bac_section=bac_section,
        diploma_specialty=specialty,
        general_average=general_average,
        subjects=[
            SubjectGradeInput(
                subject_name=grade.subject_name,
                grade=grade.grade_value,
                grade_scale=grade.grade_scale,
                coefficient=grade.coefficient,
                entry_source=grade.entry_source,
            )
            for grade in prefill_grades
        ],
        interests=extract_interests_from_profile_facts(profile_facts),
        school_scope="all",
        top_n=10,
    )
    eligibility = await evaluate_eligibility_and_compatibility(db, evaluation_request)

    return PreinscriptionPrefillResponse(
        candidate_id=candidate.id,
        bac_section=bac_section,
        diploma_stage=diploma_stage,
        general_average=general_average,
        key_subject_grades=prefill_grades,
        top_eligible_programs=[
            recommendation
            for recommendation in eligibility.recommendations
            if recommendation.eligibility_verdict == "ELIGIBLE"
        ],
        eligibility_status=eligibility.overall_status,
        verification_status=document.verification_status,
    )


def _normalize_compare_token(value: str | None) -> str:
    if not value:
        return ""
    folded = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode("ascii")
    return " ".join(folded.lower().strip().split())


async def validate_transcript_vs_preinscription(
    candidate_id: UUID,
    declared_payload: CoherenceCheckRequest | dict[str, Any] | None,
    db: AsyncSession,
    *,
    document: CandidateDocument | None = None,
    profile: CandidateProfile | None = None,
    actor_id: str | None = None,
    persist: bool = True,
) -> CoherenceCheckReport:
    """Compare declared pre-inscription fields against VLM-extracted transcript data (Bonus-S2-3).

    Never auto-rejects the candidate (HITL): flags discrepancies (> 0.25 on average or section /
    stage / session mismatch) as ``MISMATCH_RH`` for human NAU Responsable / RH review.
    """
    payload_dict = (
        declared_payload.model_dump()
        if isinstance(declared_payload, CoherenceCheckRequest)
        else dict(declared_payload or {})
    )

    if document is None:
        doc_res = await db.execute(
            select(CandidateDocument)
            .where(
                CandidateDocument.candidate_id == candidate_id,
                CandidateDocument.type.in_(("RELEVE_BAC", "RELEVE_UNIVERSITAIRE")),
            )
            .order_by(CandidateDocument.uploaded_at.desc(), CandidateDocument.id.desc())
            .limit(1)
        )
        document = doc_res.scalar_one_or_none()

    if profile is None:
        profile = await db.get(CandidateProfile, candidate_id)

    if document is None:
        return CoherenceCheckReport(
            candidate_id=candidate_id,
            document_id=None,
            requires_rh_review=False,
            verification_status="PENDING",
            discrepancy_reasons=[],
        )

    ocr = document.ocr_json if isinstance(document.ocr_json, dict) else {}

    # Resolve declared values (explicit form payload first, then CandidateProfile fallback)
    declared_avg = payload_dict.get("declared_average")
    if declared_avg is None and profile is not None and profile.declared_overall_avg is not None:
        declared_avg = float(profile.declared_overall_avg)

    declared_section = payload_dict.get("declared_bac_section")
    if not declared_section and profile is not None and document.type == "RELEVE_BAC":
        declared_section = profile.current_specialty

    declared_stage = payload_dict.get("declared_diploma_stage")
    if not declared_stage and profile is not None:
        declared_stage = profile.current_education_level

    declared_year = payload_dict.get("declared_session_year")

    extracted_avg_raw = ocr.get("general_average")
    if extracted_avg_raw is None:
        extracted_avg_raw = ocr.get("calculated_average")
    extracted_avg = float(extracted_avg_raw) if extracted_avg_raw is not None else None

    average_delta: float | None = None
    average_mismatch = False
    reasons: list[str] = []
    if declared_avg is not None and extracted_avg is not None:
        average_delta = round(abs(float(declared_avg) - extracted_avg), 3)
        if average_delta > 0.25:
            average_mismatch = True
            reasons.append(
                f"Écart de moyenne déclarée ({float(declared_avg):.2f}) vs relevé VLM "
                f"({extracted_avg:.2f}) : delta={average_delta:.2f} > 0.25."
            )

    extracted_section = ocr.get("bac_section")
    norm_decl_sec = _normalize_compare_token(declared_section)
    norm_extr_sec = _normalize_compare_token(extracted_section)
    section_mismatch = bool(
        norm_decl_sec
        and norm_extr_sec
        and norm_extr_sec != "autre"
        and norm_decl_sec != norm_extr_sec
    )
    if section_mismatch:
        reasons.append(
            f"Section Bac déclarée ('{declared_section}') différente du relevé VLM "
            f"('{extracted_section}')."
        )

    extracted_stage = ocr.get("diploma_stage")
    norm_decl_stage = _normalize_compare_token(declared_stage)
    norm_extr_stage = _normalize_compare_token(extracted_stage)
    diploma_stage_mismatch = bool(
        norm_decl_stage and norm_extr_stage and norm_decl_stage != norm_extr_stage
    )
    if diploma_stage_mismatch:
        reasons.append(
            f"Niveau d'études déclaré ('{declared_stage}') différent du relevé VLM "
            f"('{extracted_stage}')."
        )

    extracted_year = ocr.get("session_year")
    norm_decl_yr = _normalize_compare_token(declared_year)
    norm_extr_yr = _normalize_compare_token(extracted_year)
    session_year_mismatch = bool(norm_decl_yr and norm_extr_yr and norm_decl_yr != norm_extr_yr)
    if session_year_mismatch:
        reasons.append(
            f"Année de session déclarée ('{declared_year}') différente du relevé VLM "
            f"('{extracted_year}')."
        )

    threshold = settings.VLM_CONFIDENCE_THRESHOLD
    grades_res = await db.execute(
        select(DeclaredGrade).where(
            DeclaredGrade.candidate_id == candidate_id,
            DeclaredGrade.source_document_id == document.id,
        )
    )
    low_conf_subjects = [
        g.subject_name
        for g in grades_res.scalars().all()
        if g.confidence_score is not None and float(g.confidence_score) < threshold
    ]
    if low_conf_subjects:
        reasons.append(
            f"Matières VLM sous le seuil de confiance ({threshold:.2f}) : "
            + ", ".join(low_conf_subjects[:5])
        )

    requires_rh_review = bool(
        average_mismatch
        or section_mismatch
        or diploma_stage_mismatch
        or session_year_mismatch
        or low_conf_subjects
        or document.verification_status == "MISMATCH_RH"
    )
    next_verification = "MISMATCH_RH" if requires_rh_review else document.verification_status

    report = CoherenceCheckReport(
        candidate_id=candidate_id,
        document_id=document.id,
        average_delta=average_delta,
        average_mismatch=average_mismatch,
        section_mismatch=section_mismatch,
        diploma_stage_mismatch=diploma_stage_mismatch,
        session_year_mismatch=session_year_mismatch,
        low_confidence_subjects=low_conf_subjects,
        requires_rh_review=requires_rh_review,
        verification_status=next_verification,  # type: ignore[arg-type]
        discrepancy_reasons=reasons,
    )

    if persist and requires_rh_review:
        document.verification_status = "MISMATCH_RH"
        if profile is not None:
            facts = dict(profile.facts) if isinstance(profile.facts, dict) else {}
            facts["coherence_report"] = report.model_dump(mode="json")
            profile.facts = facts
            profile.updated_at = datetime.now(UTC)
        db.add(
            AuditLog(
                actor_type="CANDIDATE" if actor_id else "SYSTEM",
                actor_id=actor_id or str(candidate_id),
                action="PREINSCRIPTION_COHERENCE_CHECK",
                entity_type="document",
                entity_id=document.id,
                reason="VLM transcript vs pre-inscription coherence check flagged MISMATCH_RH.",
                event_metadata={
                    "candidate_id": str(candidate_id),
                    "document_id": str(document.id),
                    "average_delta": average_delta,
                    "average_mismatch": average_mismatch,
                    "section_mismatch": section_mismatch,
                    "diploma_stage_mismatch": diploma_stage_mismatch,
                    "session_year_mismatch": session_year_mismatch,
                    "requires_rh_review": True,
                },
            )
        )

    return report


async def run_candidate_coherence_check(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    payload: CoherenceCheckRequest,
) -> CoherenceCheckReport:
    """Authenticated student endpoint handler for POST /api/v1/preinscriptions/coherence-check."""
    candidate = await _load_owned_candidate(db, actor)
    report = await validate_transcript_vs_preinscription(
        candidate.id,
        payload,
        db,
        actor_id=str(actor.account_id),
        persist=True,
    )
    if report.requires_rh_review:
        await db.commit()
    return report
