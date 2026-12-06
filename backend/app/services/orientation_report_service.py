"""Student Orientation Report & NAU Responsable 1-Page Executive Brief Service (SA-80 / #83).

Aggregates strictly verified PostgreSQL records across:
- ``core.candidate``, ``core.accounts``, ``core.candidate_profile``
- ``core.declared_grades`` & ``core.document`` (VLM 1.4_Reader extraction status & confidence)
- ``core.consent`` (INPDP Law 2004-63 pre-inscription readiness)
- ``core.program`` & ``core.program_prerequisite`` via SA-79 ``1.3_Gatekeeper`` / ``1.5_Advisor``
- School-isolated ``<school>.dossiers``, ``<school>.qcm_results``, ``<school>.briefs``,
  and read-only ``<school>.decisions`` (``iit | isb | isa``)
- ``core.appointment`` & ``core.slot`` (scheduled interview slot metadata)

Non-negotiable governance invariants (SC V3 & AGENTS.md):
- **Human-in-the-Loop (HITL):** Never sets, proposes, or signs ``ADMITTED``, ``WAITLIST``,
  or ``REJECTED``. Provides strictly decision-support metrics, flags, and interview prompts.
- **School-scope RBAC isolation:** Every ``responsable`` query filters strictly by
  ``actor.school_scope`` (fail-closed on unassigned or cross-school candidates).
- **Async SQLAlchemy safety:** Captures plain Python scalars before any ``await db.commit()``
  or ``await db.rollback()`` to prevent ``MissingGreenlet`` crashes on live PostgreSQL 16.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import STAFF_ROLE_ALIASES, CurrentActor, is_candidate_role
from app.models.base import SCHOOL_CODES
from app.models.catalog import Program
from app.models.scheduling_rh import Appointment, Slot
from app.models.schools import SCHOOL_MODELS
from app.models.users import (
    Account,
    Candidate,
    CandidateDocument,
    CandidateProfile,
    Consent,
    DeclaredGrade,
)
from app.schemas.agent import SchoolCodeLower
from app.schemas.eligibility import EligibilityEvaluationRequest, EligibilityEvaluationResponse
from app.schemas.orientation_report import (
    HITL_BRIEF_NOTICE,
    HITL_REPORT_NOTICE,
    AcademicProfileSnapshot,
    CandidateExecutiveBriefResponse,
    GradeComparisonItem,
    HumanDecisionSummary,
    InterviewSlotSummary,
    ProgramEligibilitySummary,
    QcmBriefSummary,
    QcmCategoryScore,
    RequiredDocumentItem,
    ResponsableDossierItem,
    SchoolCodeUpper,
    StudentOrientationReportResponse,
    VlmVerificationSummary,
)
from app.services import eligibility_service as elig_svc

logger = logging.getLogger(__name__)

_VALID_SCHOOL_CODES: frozenset[str] = frozenset(SCHOOL_CODES)
_DISCREPANCY_THRESHOLD = 0.25


# ---------------------------------------------------------------------------
# Authorization & Candidate Resolution Helpers (Strict Anti-IDOR & School Scope)
# ---------------------------------------------------------------------------


def _normalize_school_code(raw: str | None) -> SchoolCodeLower | None:
    if not raw:
        return None
    cleaned = str(raw).strip().lower()
    if cleaned in _VALID_SCHOOL_CODES:
        return cleaned  # type: ignore[return-value]
    return None


def _require_responsable_scope(actor: CurrentActor) -> SchoolCodeLower:
    scope = _normalize_school_code(actor.school_scope)
    if scope is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Responsable account must declare a valid school_scope (iit, isb, or isa).",
        )
    return scope


async def _find_school_dossier_for_candidate(
    db: AsyncSession,
    candidate_id: UUID,
    preferred_school: str | None = None,
) -> tuple[SchoolCodeLower | None, Any | None]:
    """Locate the candidate's `<school>.dossiers` row if pre-inscription was submitted."""
    ordered_schools: list[str] = []
    norm_pref = _normalize_school_code(preferred_school)
    if norm_pref:
        ordered_schools.append(norm_pref)
    for sc in SCHOOL_CODES:
        if sc not in ordered_schools:
            ordered_schools.append(sc)

    for sc in ordered_schools:
        dossier_model = SCHOOL_MODELS[sc].dossier
        res = await db.execute(
            select(dossier_model).where(dossier_model.candidate_id == candidate_id)
        )
        row = res.scalar_one_or_none()
        if row is not None:
            return sc, row  # type: ignore[return-value]
    return None, None


async def _resolve_candidate_by_id_or_dossier(
    db: AsyncSession,
    identifier: UUID,
    *,
    allowed_schools: tuple[str, ...] = SCHOOL_CODES,
) -> tuple[Candidate, SchoolCodeLower | None, Any | None]:
    """Resolve a candidate UUID or `<school>.dossiers.id` into `(Candidate, school, dossier)`."""
    cand_res = await db.execute(select(Candidate).where(Candidate.id == identifier))
    candidate = cand_res.scalar_one_or_none()
    if candidate is not None:
        sc, dossier = await _find_school_dossier_for_candidate(
            db,
            candidate.id,
            preferred_school=candidate.school_target,
        )
        resolved_school = sc or _normalize_school_code(candidate.school_target)
        return candidate, resolved_school, dossier

    # Fallback: caller may have passed a `<school>.dossiers.id` from the `/responsable` UI
    for sc in allowed_schools:
        dossier_model = SCHOOL_MODELS[sc].dossier
        d_res = await db.execute(select(dossier_model).where(dossier_model.id == identifier))
        dossier = d_res.scalar_one_or_none()
        if dossier is not None:
            c_res = await db.execute(select(Candidate).where(Candidate.id == dossier.candidate_id))
            cand = c_res.scalar_one_or_none()
            if cand is not None:
                return cand, sc, dossier  # type: ignore[return-value]

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Candidate or dossier '{identifier}' not found.",
    )


def _enforce_report_access(
    *,
    actor: CurrentActor,
    candidate: Candidate,
    effective_school: SchoolCodeLower | None,
) -> None:
    """Enforce anti-IDOR ownership for students and fail-closed school_scope for responsables."""
    if is_candidate_role(actor.role):
        if not actor.candidate_id or str(actor.candidate_id) != str(candidate.id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Candidates can only access their own orientation report.",
            )
        return

    if actor.role not in STAFF_ROLE_ALIASES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions to access candidate reports.",
        )

    if actor.role == "responsable":
        scope = _require_responsable_scope(actor)
        if effective_school is None or effective_school != scope:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Responsable scoped to '{scope}' cannot access candidate "
                    f"targeting '{effective_school or 'unassigned'}'."
                ),
            )


def _enforce_responsable_staff_access(
    *,
    actor: CurrentActor,
    effective_school: SchoolCodeLower | None,
) -> None:
    """Enforce staff-only access and fail-closed school_scope isolation on /responsable routes."""
    if actor.role not in STAFF_ROLE_ALIASES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only NAU staff (responsable, rh, direction, admin) may access dossiers.",
        )
    if actor.role == "responsable":
        scope = _require_responsable_scope(actor)
        if effective_school is None or effective_school != scope:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Responsable scoped to '{scope}' cannot access dossier "
                    f"for school '{effective_school or 'unassigned'}'."
                ),
            )


# ---------------------------------------------------------------------------
# Data Hydration & Aggregation Helpers
# ---------------------------------------------------------------------------


def _build_academic_profile_snapshot(
    profile: CandidateProfile | None,
    transcript_doc: CandidateDocument | None,
) -> AcademicProfileSnapshot:
    facts = dict(profile.facts) if (profile and isinstance(profile.facts, dict)) else {}
    interests = elig_svc.extract_interests_from_profile_facts(facts)

    extracted_avg: float | None = None
    if transcript_doc and isinstance(transcript_doc.ocr_json, dict):
        raw_ext = transcript_doc.ocr_json.get("general_average")
        if raw_ext is not None:
            try:
                extracted_avg = round(float(raw_ext), 2)
            except (TypeError, ValueError):
                extracted_avg = None

    bac_section = facts.get("bac_section")
    if not bac_section and profile and profile.current_specialty:
        edu = profile.current_education_level or ""
        if "bac" in elig_svc._fold_text(edu):
            bac_section = profile.current_specialty

    return AcademicProfileSnapshot(
        current_education_level=(
            profile.current_education_level
            if profile and profile.current_education_level
            else facts.get("diploma_level") or facts.get("diploma_type")
        ),
        current_specialty=(
            profile.current_specialty
            if profile and profile.current_specialty
            else facts.get("diploma_specialty")
        ),
        bac_section=str(bac_section) if bac_section else None,
        declared_overall_avg=(
            round(float(profile.declared_overall_avg), 2)
            if profile and profile.declared_overall_avg is not None
            else None
        ),
        extracted_overall_avg=extracted_avg,
        interests=interests,
        preferred_language=profile.preferred_language if profile else None,
        summary=(profile.summary or "") if profile else "",
    )


def _build_vlm_verification_summary(
    transcript_doc: CandidateDocument | None,
    profile: CandidateProfile | None,
) -> VlmVerificationSummary:
    if transcript_doc is None:
        return VlmVerificationSummary(has_transcript=False)

    ocr = transcript_doc.ocr_json if isinstance(transcript_doc.ocr_json, dict) else {}
    min_conf = (
        round(float(transcript_doc.min_confidence), 3)
        if transcript_doc.min_confidence is not None
        else None
    )
    overall_conf_raw = ocr.get("overall_confidence")
    overall_conf: float | None = None
    if overall_conf_raw is not None:
        try:
            overall_conf = round(float(overall_conf_raw), 3)
        except (TypeError, ValueError):
            overall_conf = min_conf
    else:
        overall_conf = min_conf

    discrepancy = bool(
        ocr.get("discrepancy_detected") or transcript_doc.verification_status == "MISMATCH_RH"
    )
    needs_review = bool(
        ocr.get("needs_manual_review")
        or discrepancy
        or (min_conf is not None and min_conf < 0.85)
    )

    low_fields: list[str] = []
    seen_low: set[str] = set()

    def _add_low_field(raw_val: Any) -> None:
        if isinstance(raw_val, dict):
            label = str(raw_val.get("field") or raw_val.get("subject_name") or "").strip()
        else:
            label = str(raw_val or "").strip()
        if label and label not in seen_low:
            seen_low.add(label)
            low_fields.append(label)

    if profile and isinstance(profile.facts, dict):
        te = profile.facts.get("transcript_extraction")
        if isinstance(te, dict) and isinstance(te.get("low_confidence_fields"), list):
            for f in te["low_confidence_fields"]:
                _add_low_field(f)

    for key in ("low_confidence_fields", "low_confidence_flags"):
        raw_list = ocr.get(key)
        if isinstance(raw_list, list):
            for f in raw_list:
                _add_low_field(f)

    for raw_subj in ocr.get("subjects") or []:
        if isinstance(raw_subj, dict) and raw_subj.get("confidence") is not None:
            try:
                if float(raw_subj["confidence"]) < 0.85:
                    _add_low_field(raw_subj.get("name") or raw_subj.get("subject_name"))
            except (TypeError, ValueError):
                pass

    warnings = [str(w) for w in (ocr.get("warnings") or []) if str(w).strip()]
    return VlmVerificationSummary(
        has_transcript=True,
        document_id=transcript_doc.id,
        document_type=transcript_doc.type,
        verification_status=transcript_doc.verification_status,
        min_confidence=min_conf,
        overall_confidence=overall_conf,
        discrepancy_detected=discrepancy,
        needs_manual_review=needs_review,
        low_confidence_fields=low_fields,
        warnings=warnings,
    )


def _build_grade_comparisons(
    db_grades: list[DeclaredGrade],
    transcript_doc: CandidateDocument | None,
) -> list[GradeComparisonItem]:
    """Compare declared orientation grades vs. VLM-extracted transcript grades per subject."""
    by_norm: dict[str, dict[str, Any]] = {}

    for gr in db_grades:
        norm = elig_svc.normalize_subject_name(gr.subject_name)
        key = norm if norm != "OTHER" else elig_svc._fold_text(gr.subject_name)
        slot = by_norm.setdefault(
            key,
            {
                "subject_name": gr.subject_name,
                "diploma_stage": gr.diploma_stage,
                "declared_grade": None,
                "extracted_grade": None,
                "grade_scale": float(gr.grade_scale) if gr.grade_scale else 20.0,
                "coefficient": float(gr.coefficient) if gr.coefficient is not None else None,
                "confidence_score": (
                    float(gr.confidence_score) if gr.confidence_score is not None else None
                ),
                "entry_source": gr.entry_source,
            },
        )
        val = round(float(gr.grade_value), 2)
        if gr.entry_source in {"VLM_CONFIRMED", "RH_CORRECTED"}:
            slot["extracted_grade"] = val
            slot["entry_source"] = gr.entry_source
            if gr.confidence_score is not None:
                slot["confidence_score"] = round(float(gr.confidence_score), 3)
        else:
            slot["declared_grade"] = val

    # Also pull raw VLM subjects from ocr_json if not yet mirrored in DeclaredGrade
    if transcript_doc and isinstance(transcript_doc.ocr_json, dict):
        for raw_subj in transcript_doc.ocr_json.get("subjects") or []:
            if not isinstance(raw_subj, dict):
                continue
            name = str(raw_subj.get("name") or raw_subj.get("subject_name") or "").strip()
            grade_raw = raw_subj.get("grade")
            if not name or grade_raw is None:
                continue
            try:
                grade_val = round(float(grade_raw), 2)
            except (TypeError, ValueError):
                continue
            norm = elig_svc.normalize_subject_name(name)
            key = norm if norm != "OTHER" else elig_svc._fold_text(name)
            slot = by_norm.setdefault(
                key,
                {
                    "subject_name": name,
                    "diploma_stage": transcript_doc.ocr_json.get("diploma_stage"),
                    "declared_grade": None,
                    "extracted_grade": grade_val,
                    "grade_scale": float(raw_subj.get("grade_scale") or 20.0),
                    "coefficient": (
                        float(raw_subj["coefficient"])
                        if raw_subj.get("coefficient") is not None
                        else None
                    ),
                    "confidence_score": (
                        round(float(raw_subj["confidence"]), 3)
                        if raw_subj.get("confidence") is not None
                        else None
                    ),
                    "entry_source": "VLM_EXTRACTED",
                },
            )
            if slot["extracted_grade"] is None:
                slot["extracted_grade"] = grade_val
            if slot["confidence_score"] is None and raw_subj.get("confidence") is not None:
                slot["confidence_score"] = round(float(raw_subj["confidence"]), 3)

    comparisons: list[GradeComparisonItem] = []
    for entry in by_norm.values():
        dec = entry["declared_grade"]
        ext = entry["extracted_grade"]
        delta = round(ext - dec, 2) if (dec is not None and ext is not None) else None
        flagged = bool(delta is not None and abs(delta) > _DISCREPANCY_THRESHOLD)
        comparisons.append(
            GradeComparisonItem(
                subject_name=entry["subject_name"],
                diploma_stage=entry["diploma_stage"],
                declared_grade=dec,
                extracted_grade=ext,
                grade_scale=entry["grade_scale"],
                coefficient=entry["coefficient"],
                confidence_score=entry["confidence_score"],
                entry_source=entry["entry_source"],
                delta=delta,
                discrepancy_flagged=flagged,
            )
        )
    comparisons.sort(key=lambda item: item.subject_name.lower())
    return comparisons


def _build_required_documents_checklist(
    *,
    profile: CandidateProfile | None,
    transcript_doc: CandidateDocument | None,
    consent: Consent | None,
    extra_docs: list[CandidateDocument],
    entry_track: str,
) -> list[RequiredDocumentItem]:
    """Build concrete pre-inscription checklist strictly matching SA-82 requirements."""
    items: list[RequiredDocumentItem] = []

    # 1. Academic Profile completeness (SA-82: current_education_level required)
    has_level = bool(profile and (profile.current_education_level or "").strip())
    items.append(
        RequiredDocumentItem(
            document_code="ACADEMIC_PROFILE",
            label="Profil académique déclaré (diplôme / section & moyenne)",
            required=True,
            status="COMPLETE" if has_level else "MISSING",
            detail=(
                f"Niveau enregistré : {profile.current_education_level}."
                if has_level and profile is not None
                else "Veuillez renseigner votre diplôme actuel et votre section."
            ),
        )
    )

    # 2. Official Transcript VLM verified/confirmed (SA-82: RELEVE_BAC | RELEVE_UNIVERSITAIRE)
    if transcript_doc is not None:
        tx_status = transcript_doc.verification_status
        tx_detail = {
            "VERIFIED": "Relevé officiel vérifié.",
            "CONFIRMED_BY_STUDENT": "Relevé extrait par VLM et confirmé par le candidat.",
            "MISMATCH_RH": "Écart détecté entre moyenne déclarée et relevé — revue RH requise.",
            "PENDING": "Relevé téléversé en attente de confirmation des champs extraits.",
        }.get(tx_status, f"Statut relevé : {tx_status}.")
        items.append(
            RequiredDocumentItem(
                document_code=transcript_doc.type,
                label="Relevé de notes officiel (Bac ou Universitaire — extraction VLM)",
                required=True,
                status=tx_status,  # type: ignore[arg-type]
                detail=tx_detail,
            )
        )
    else:
        doc_code = (
            "RELEVE_UNIVERSITAIRE"
            if entry_track in {"licence", "passerelle"}
            else "RELEVE_BAC"
        )
        items.append(
            RequiredDocumentItem(
                document_code=doc_code,
                label="Relevé de notes officiel (Bac ou Universitaire — extraction VLM)",
                required=True,
                status="MISSING",
                detail="Requis avant soumission de la préinscription (PDF, PNG, JPEG ou WEBP).",
            )
        )

    # 3. Explicit INPDP Consent (Loi n° 2004-63 — ADMISSION_FOLLOWUP)
    consent_ok = bool(consent and consent.granted and consent.revoked_at is None)
    items.append(
        RequiredDocumentItem(
            document_code="INPDP_CONSENT",
            label="Consentement explicite INPDP (Loi n° 2004-63 — Suivi d'admission)",
            required=True,
            status="GRANTED" if consent_ok else "MISSING",
            detail=(
                "Consentement ADMISSION_FOLLOWUP actif."
                if consent_ok
                else "Requis avant de soumettre le dossier de préinscription."
            ),
        )
    )

    # 4. Passerelle / Licence supporting diploma / equivalence attestation (recommended)
    if entry_track in {"licence", "passerelle"}:
        has_diploma = any(
            d.type in {"DIPLOME", "ATTESTATION_EQUIVALENCE"} for d in extra_docs
        )
        items.append(
            RequiredDocumentItem(
                document_code="DIPLOME_OU_EQUIVALENCE",
                label="Copie du diplôme Bac+3 / attestation d'équivalence (voie passerelle)",
                required=False,
                status="UPLOADED" if has_diploma else "RECOMMENDED",
                detail=(
                    "Document complémentaire joint au dossier."
                    if has_diploma
                    else "Recommandé pour accélérer la revue d'équivalence par le NAU Responsable."
                ),
            )
        )

    return items


def _build_qcm_summary(
    qcm_row: Any | None,
    school_code: SchoolCodeLower | None,
) -> QcmBriefSummary:
    if qcm_row is None:
        return QcmBriefSummary(completed=False, school_code=school_code)

    score_pct = round(float(qcm_row.score), 2)
    total_q = int(qcm_row.total_questions)
    answers = qcm_row.answers if isinstance(qcm_row.answers, list) else []

    cat_correct: dict[str, int] = defaultdict(int)
    cat_total: dict[str, int] = defaultdict(int)
    correct_count = 0

    for item in answers:
        if not isinstance(item, dict):
            continue
        is_ok = bool(item.get("is_correct"))
        if is_ok:
            correct_count += 1
        cat = str(item.get("track_category") or item.get("category") or "general")
        cat_total[cat] += 1
        if is_ok:
            cat_correct[cat] += 1

    if not answers and total_q > 0:
        correct_count = round((score_pct / 100.0) * total_q)

    breakdown = [
        QcmCategoryScore(
            category=cat,
            correct=cat_correct[cat],
            total=cat_total[cat],
            accuracy_pct=round((cat_correct[cat] / cat_total[cat]) * 100.0, 1),
        )
        for cat in sorted(cat_total.keys())
    ]

    return QcmBriefSummary(
        completed=True,
        school_code=school_code,
        qcm_result_id=qcm_row.id,
        score_pct=score_pct,
        score_out_of_10=round((score_pct / 100.0) * 10.0, 1),
        correct_count=correct_count,
        total_questions=total_q,
        category_breakdown=breakdown,
        completed_at=qcm_row.completed_at,
    )


def _build_interview_talking_points_and_flags(
    *,
    profile: AcademicProfileSnapshot,
    vlm: VlmVerificationSummary,
    grades: list[GradeComparisonItem],
    evaluation: EligibilityEvaluationResponse,
    qcm: QcmBriefSummary,
    coherence_report: dict[str, Any] | None = None,
) -> tuple[list[str], list[str]]:
    """Generate objective, zero-hallucination interview prompts & decision-support flags."""
    points: list[str] = []
    flags: list[str] = []

    # 1. VLM transcript verification & discrepancy flags
    if not vlm.has_transcript:
        flags.append("TRANSCRIPT_PENDING")
        points.append(
            "Vérifier l'original du relevé de notes lors de l'entretien (aucun relevé VLM "
            "téléversé à ce stade)."
        )
    else:
        if vlm.discrepancy_detected or any(g.discrepancy_flagged for g in grades):
            flags.append("VLM_MISMATCH_RH")
            points.append(
                "Clarifier l'écart constaté entre les notes déclarées et le relevé extrait "
                "par VLM (drapeau MISMATCH_RH)."
            )
        if vlm.needs_manual_review or (
            vlm.min_confidence is not None and vlm.min_confidence < 0.85
        ):
            flags.append("LOW_VLM_CONFIDENCE")
            fields_str = ", ".join(vlm.low_confidence_fields[:3]) or "champs à faible confiance"
            points.append(
                f"Contrôler visuellement sur le relevé original les champs signalés ({fields_str})."
            )
    if isinstance(coherence_report, dict) and coherence_report.get("requires_rh_review"):
        if "VLM_MISMATCH_RH" not in flags:
            flags.append("VLM_MISMATCH_RH")
        flags.append("PREINSCRIPTION_COHERENCE_MISMATCH_RH")
        reasons = coherence_report.get("discrepancy_reasons") or []
        detail = " ; ".join(str(r) for r in reasons[:2]) if reasons else "écart déclaré vs VLM"
        points.append(
            f"Alerte cohérence préinscription vs relevé VLM (MISMATCH_RH) : {detail}."
        )

    # 2. Eligibility status & borderline rules
    if evaluation.overall_status == "CONDITIONAL_REVIEW":
        flags.append("BORDERLINE_AVERAGE")
        points.append(
            "Dossier en revue conditionnelle (moyenne proche du seuil indicatif ou équivalence "
            "à valider) : évaluer la progression académique et la motivation."
        )
    elif evaluation.overall_status == "INELIGIBLE":
        flags.append("PREREQUISITE_GAP")
        points.append(
            "Discuter des prérequis non satisfaits en accès direct et explorer une éventuelle "
            "passerelle ou réorientation encadrée."
        )

    # 3. Top recommended tracks & subject alignment
    if evaluation.recommendations:
        top = evaluation.recommendations[0]
        points.append(
            f"Explorer le projet professionnel autour du parcours n°1 recommandé : "
            f"{top.program_title} ({top.program_code}, compatibilité "
            f"{top.compatibility_score:.1f}%)."
        )
        strong_subjs = [
            m for m in top.subject_matches if m.relevant_to_program and m.grade_out_of_20 >= 14.0
        ]
        if strong_subjs:
            names = ", ".join(
                f"{m.subject_name} ({m.grade_out_of_20}/20)" for m in strong_subjs[:3]
            )
            points.append(f"Valoriser les points forts académiques identifiés : {names}.")

    # 4. QCM performance talking points
    if qcm.completed and qcm.score_pct is not None:
        weak_cats = [c for c in qcm.category_breakdown if c.accuracy_pct < 60.0]
        if weak_cats:
            flags.append("QCM_REVIEW_TOPICS")
            weak_str = ", ".join(f"{c.category} ({c.accuracy_pct:.0f}%)" for c in weak_cats[:2])
            points.append(
                f"Approfondir en entretien les axes QCM perfectibles : {weak_str} "
                f"(score global QCM : {qcm.score_pct:.1f}%)."
            )
        else:
            points.append(
                f"Résultats QCM solides ({qcm.score_pct:.1f}% · {qcm.correct_count}/"
                f"{qcm.total_questions}) : poser une mise en situation concrète liée à la filière."
            )
    else:
        flags.append("QCM_PENDING")
        points.append(
            "Le QCM d'orientation n'est pas encore complété ; vérifier le niveau technique."
        )

    # 5. Declared interests & motivation
    if profile.interests:
        points.append(
            f"Valider l'adéquation entre les centres d'intérêt déclarés "
            f"({', '.join(profile.interests[:4])}) et le programme pédagogique."
        )

    return points[:6], flags


def _render_executive_brief_markdown(
    *,
    candidate_number: str,
    full_name: str,
    target_school: str | None,
    candidate_status: str,
    profile: AcademicProfileSnapshot,
    vlm: VlmVerificationSummary,
    evaluation: EligibilityEvaluationResponse,
    qcm: QcmBriefSummary,
    talking_points: list[str],
    flags: list[str],
) -> str:
    """Render a crisp 1-page Markdown synthesis for the NAU Responsable cockpit modal."""
    decl_avg_label = (
        f"{profile.declared_overall_avg:.2f}/20"
        if profile.declared_overall_avg is not None
        else "N/A"
    )
    lines: list[str] = [
        f"# Fiche Synthétique Candidat (1-Page Brief) — {candidate_number}",
        f"**Candidat :** {full_name} | **École cible :** {target_school or 'Non assignée'} | "
        f"**Statut :** `{candidate_status}`",
        "",
        "## 1. Profil Académique & Relevé VLM",
        f"- **Niveau / Spécialité :** {profile.current_education_level or 'Non renseigné'} — "
        f"{profile.bac_section or profile.current_specialty or 'Non renseigné'}",
        f"- **Moyenne déclarée :** {decl_avg_label}"
        + (
            f" | **Moyenne extraite VLM :** {profile.extracted_overall_avg:.2f}/20"
            if profile.extracted_overall_avg is not None
            else ""
        ),
        (
            f"- **Vérification VLM (`1.4_Reader`) :** `{vlm.verification_status}` "
            f"(confiance min : {round((vlm.min_confidence or 0.0) * 100)}%"
            + (", écart détecté)" if vlm.discrepancy_detected else ")")
            if vlm.has_transcript
            else "- **Vérification VLM (`1.4_Reader`) :** Aucun relevé téléversé"
        ),
        "",
        "## 2. Éligibilité (`1.3_Gatekeeper`) & Compatibilité (`1.5_Advisor`)",
        f"- **Verdict d'éligibilité indicatif :** `{evaluation.overall_status}` "
        f"({evaluation.eligible_count} éligible(s), {evaluation.conditional_review_count} "
        f"conditionnelle(s), {evaluation.ineligible_count} non éligible(s))",
    ]

    for rec in evaluation.recommendations[:3]:
        lines.append(
            f"  {rec.rank}. **{rec.program_title}** (`{rec.program_code}`, "
            f"{rec.school_code.upper()}) — **{rec.compatibility_score:.1f}/100** "
            f"({rec.eligibility_verdict})"
        )

    lines.append("")
    lines.append("## 3. Résultats QCM (`SA-87 / SA-88`)")
    if qcm.completed and qcm.score_pct is not None:
        lines.append(
            f"- **Score QCM :** {qcm.score_pct:.1f}% ({qcm.score_out_of_10}/10 · "
            f"{qcm.correct_count}/{qcm.total_questions} bonnes réponses)"
        )
        for cat in qcm.category_breakdown:
            lines.append(
                f"  - `{cat.category}` : {cat.correct}/{cat.total} ({cat.accuracy_pct:.0f}%)"
            )
    else:
        lines.append("- QCM non encore réalisé.")

    if flags:
        lines.append("")
        lines.append(f"**Points d'attention :** {', '.join(f'`{f}`' for f in flags)}")

    lines.append("")
    lines.append("## 4. Pistes d'Entretien (Aide à la Décision)")
    for pt in talking_points:
        lines.append(f"- {pt}")

    lines.append("")
    lines.append(f"> {HITL_BRIEF_NOTICE}")
    return "\n".join(lines)


async def _load_candidate_bundle(
    db: AsyncSession,
    candidate: Candidate,
    *,
    school_code: SchoolCodeLower | None,
    dossier: Any | None,
) -> dict[str, Any]:
    """Load account, profile, grades, documents, consent, QCM, appointment & decision."""
    account: Account | None = None
    if candidate.account_id is not None:
        acc_res = await db.execute(select(Account).where(Account.id == candidate.account_id))
        account = acc_res.scalar_one_or_none()

    prof_res = await db.execute(
        select(CandidateProfile).where(CandidateProfile.candidate_id == candidate.id)
    )
    profile = prof_res.scalar_one_or_none()

    grades_res = await db.execute(
        select(DeclaredGrade).where(DeclaredGrade.candidate_id == candidate.id)
    )
    db_grades = list(grades_res.scalars().all())

    docs_res = await db.execute(
        select(CandidateDocument)
        .where(CandidateDocument.candidate_id == candidate.id)
        .order_by(CandidateDocument.uploaded_at.desc())
    )
    all_docs = list(docs_res.scalars().all())
    transcript_doc = next(
        (d for d in all_docs if d.type in {"RELEVE_BAC", "RELEVE_UNIVERSITAIRE"}),
        None,
    )

    consent_res = await db.execute(
        select(Consent)
        .where(
            Consent.candidate_id == candidate.id,
            Consent.purpose == "ADMISSION_FOLLOWUP",
        )
        .order_by(Consent.given_at.desc())
        .limit(1)
    )
    consent = consent_res.scalar_one_or_none()

    # School-isolated QCM result, persisted brief, decision, and target Program
    qcm_row: Any | None = None
    existing_brief: Any | None = None
    decision_row: Any | None = None
    decider_name: str | None = None
    dossier_program: Program | None = None

    if school_code is not None:
        sm = SCHOOL_MODELS[school_code]
        q_res = await db.execute(
            select(sm.qcm_result)
            .where(sm.qcm_result.candidate_id == candidate.id)
            .order_by(sm.qcm_result.completed_at.desc())
            .limit(1)
        )
        qcm_row = q_res.scalar_one_or_none()

        if dossier is not None:
            p_res = await db.execute(select(Program).where(Program.id == dossier.program_id))
            dossier_program = p_res.scalar_one_or_none()

            b_res = await db.execute(
                select(sm.brief).where(sm.brief.dossier_id == dossier.id)
            )
            existing_brief = b_res.scalar_one_or_none()

            dec_res = await db.execute(
                select(sm.decision).where(sm.decision.dossier_id == dossier.id)
            )
            decision_row = dec_res.scalar_one_or_none()
            if decision_row is not None:
                dec_acc_res = await db.execute(
                    select(Account).where(Account.id == decision_row.decided_by)
                )
                dec_acc = dec_acc_res.scalar_one_or_none()
                decider_name = dec_acc.full_name if dec_acc else str(decision_row.decided_by)

    # Latest interview appointment & slot (scoped by school_code when available)
    interview_slot: InterviewSlotSummary | None = None
    appt_stmt = select(Appointment).where(Appointment.candidate_id == candidate.id)
    if school_code is not None:
        appt_stmt = appt_stmt.where(Appointment.school_code == school_code)
    appt_res = await db.execute(
        appt_stmt.order_by(Appointment.created_at.desc()).limit(1)
    )
    appt = appt_res.scalar_one_or_none()
    if appt is not None and appt.slot_id is not None:
        slot_res = await db.execute(select(Slot).where(Slot.id == appt.slot_id))
        slot = slot_res.scalar_one_or_none()
        if slot is not None:
            resp_acc_res = await db.execute(
                select(Account).where(Account.id == slot.responsable_id)
            )
            resp_acc = resp_acc_res.scalar_one_or_none()
            interview_slot = InterviewSlotSummary(
                date=slot.start_time.strftime("%Y-%m-%d"),
                startTime=slot.start_time.strftime("%H:%M"),
                status=appt.state,
                responsableName=resp_acc.full_name if resp_acc else "NAU Responsable",
            )

    return {
        "account": account,
        "profile": profile,
        "db_grades": db_grades,
        "all_docs": all_docs,
        "transcript_doc": transcript_doc,
        "consent": consent,
        "qcm_row": qcm_row,
        "existing_brief": existing_brief,
        "decision_row": decision_row,
        "decider_name": decider_name,
        "dossier_program": dossier_program,
        "interview_slot": interview_slot,
    }


def _display_name(candidate: Candidate, account: Account | None) -> str:
    if account and account.full_name and account.full_name.strip():
        return account.full_name.strip()
    local_part = candidate.email.split("@")[0].replace(".", " ").replace("_", " ").strip()
    return local_part.title() if local_part else candidate.candidate_number


# ---------------------------------------------------------------------------
# Public Service APIs (SA-80)
# ---------------------------------------------------------------------------


async def generate_student_orientation_report(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    candidate_id: UUID,
) -> StudentOrientationReportResponse:
    """Generate the student-facing orientation report with shortlist, rules & checklist."""
    if is_candidate_role(actor.role):
        if not actor.candidate_id or str(actor.candidate_id) != str(candidate_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Candidates can only access their own orientation report.",
            )

    allowed_schools = (
        (_require_responsable_scope(actor),) if actor.role == "responsable" else SCHOOL_CODES
    )
    candidate, school_code, dossier = await _resolve_candidate_by_id_or_dossier(
        db,
        candidate_id,
        allowed_schools=allowed_schools,
    )
    _enforce_report_access(actor=actor, candidate=candidate, effective_school=school_code)

    bundle = await _load_candidate_bundle(
        db,
        candidate,
        school_code=school_code,
        dossier=dossier,
    )
    profile: CandidateProfile | None = bundle["profile"]
    transcript_doc: CandidateDocument | None = bundle["transcript_doc"]
    academic = _build_academic_profile_snapshot(profile, transcript_doc)
    grade_comparisons = _build_grade_comparisons(bundle["db_grades"], transcript_doc)

    eval_req = EligibilityEvaluationRequest(
        candidate_id=candidate.id,
        school_scope=school_code if school_code else "all",
        top_n=3,
    )
    evaluation = await elig_svc.evaluate_eligibility_and_compatibility(db, eval_req)

    rules_summary = [
        ProgramEligibilitySummary(
            program_id=gk.program_id,
            program_code=gk.program_code,
            program_title=gk.program_title,
            school_code=gk.school_code,
            verdict=gk.verdict,
            matched_entry_track=gk.matched_entry_track,
            min_average_threshold=gk.min_average_threshold,
            summary_reason=gk.summary_reason,
            rule_checks=gk.rule_checks,
            source_document=gk.source_document,
        )
        for gk in evaluation.gatekeeper_results
    ]

    required_docs = _build_required_documents_checklist(
        profile=profile,
        transcript_doc=transcript_doc,
        consent=bundle["consent"],
        extra_docs=bundle["all_docs"],
        entry_track=evaluation.normalized_entry_track,
    )

    return StudentOrientationReportResponse(
        candidate_id=candidate.id,
        candidate_number=candidate.candidate_number,
        candidate_status=candidate.status,  # type: ignore[arg-type]
        school_target=school_code,
        academic_profile=academic,
        overall_eligibility_status=evaluation.overall_status,
        shortlist=evaluation.recommendations[:3],
        eligibility_rules_summary=rules_summary,
        grade_comparisons=grade_comparisons,
        required_documents=required_docs,
        missing_profile_fields=evaluation.missing_profile_fields,
        generated_at=datetime.now(UTC),
        hitl_notice=HITL_REPORT_NOTICE,
    )


async def generate_executive_candidate_brief(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    candidate_or_dossier_id: UUID,
    persist_brief: bool = True,
) -> CandidateExecutiveBriefResponse:
    """Generate the NAU Responsable's 1-Page Executive Brief (strictly HITL decision-support)."""
    allowed_schools = (
        (_require_responsable_scope(actor),) if actor.role == "responsable" else SCHOOL_CODES
    )
    candidate, school_code, dossier = await _resolve_candidate_by_id_or_dossier(
        db,
        candidate_or_dossier_id,
        allowed_schools=allowed_schools,
    )
    _enforce_responsable_staff_access(actor=actor, effective_school=school_code)

    # Capture scalars before any potential DB flush/commit (prevents asyncpg MissingGreenlet)
    cand_id = candidate.id
    cand_number = candidate.candidate_number
    cand_email = candidate.email
    cand_status = candidate.status
    dossier_id = dossier.id if dossier is not None else None

    bundle = await _load_candidate_bundle(
        db,
        candidate,
        school_code=school_code,
        dossier=dossier,
    )
    profile: CandidateProfile | None = bundle["profile"]
    transcript_doc: CandidateDocument | None = bundle["transcript_doc"]
    full_name = _display_name(candidate, bundle["account"])

    academic = _build_academic_profile_snapshot(profile, transcript_doc)
    vlm_summary = _build_vlm_verification_summary(transcript_doc, profile)
    grade_comparisons = _build_grade_comparisons(bundle["db_grades"], transcript_doc)
    qcm_summary = _build_qcm_summary(bundle["qcm_row"], school_code)

    eval_req = EligibilityEvaluationRequest(
        candidate_id=cand_id,
        school_scope=school_code if school_code else "all",
        top_n=3,
    )
    evaluation = await elig_svc.evaluate_eligibility_and_compatibility(db, eval_req)

    coherence_data = (
        profile.facts.get("coherence_report")
        if (profile and isinstance(profile.facts, dict))
        else None
    )
    talking_points, flags = _build_interview_talking_points_and_flags(
        profile=academic,
        vlm=vlm_summary,
        grades=grade_comparisons,
        evaluation=evaluation,
        qcm=qcm_summary,
        coherence_report=coherence_data if isinstance(coherence_data, dict) else None,
    )

    target_school_upper: SchoolCodeUpper | None = (
        school_code.upper()  # type: ignore[assignment]
        if school_code in _VALID_SCHOOL_CODES
        else None
    )
    summary_md = _render_executive_brief_markdown(
        candidate_number=cand_number,
        full_name=full_name,
        target_school=target_school_upper,
        candidate_status=cand_status,
        profile=academic,
        vlm=vlm_summary,
        evaluation=evaluation,
        qcm=qcm_summary,
        talking_points=talking_points,
        flags=flags,
    )

    human_decision: HumanDecisionSummary | None = None
    decision_row = bundle["decision_row"]
    if decision_row is not None:
        human_decision = HumanDecisionSummary(
            decidedBy=bundle["decider_name"] or str(decision_row.decided_by),
            decision=decision_row.decision,
            notes=decision_row.interviewer_notes or "",
            decidedAt=decision_row.decided_at.isoformat(),
        )

    now = datetime.now(UTC)
    brief_id: UUID | None = (
        bundle["existing_brief"].id if bundle["existing_brief"] is not None else None
    )

    # Persist/refresh `<school>.briefs` when a submitted `<school>.dossiers` row exists
    if persist_brief and dossier_id is not None and school_code is not None:
        top_score = (
            Decimal(f"{evaluation.recommendations[0].compatibility_score:.2f}")
            if evaluation.recommendations
            else None
        )
        academic_json = {
            "profile": academic.model_dump(mode="json"),
            "vlm_verification": vlm_summary.model_dump(mode="json"),
            "qcm_summary": qcm_summary.model_dump(mode="json"),
            "decision_support_flags": flags,
            "interview_talking_points": talking_points,
        }
        try:
            existing_brief = bundle["existing_brief"]
            if existing_brief is not None:
                existing_brief.summary_markdown = summary_md
                existing_brief.academic_summary = academic_json
                existing_brief.compatibility_score = top_score
                existing_brief.generated_by = "VISION_1.6"
                existing_brief.generated_at = now
                await db.flush()
                brief_id = existing_brief.id
            else:
                brief_model = SCHOOL_MODELS[school_code].brief
                new_brief = brief_model(
                    dossier_id=dossier_id,
                    candidate_id=cand_id,
                    summary_markdown=summary_md,
                    academic_summary=academic_json,
                    compatibility_score=top_score,
                    generated_by="VISION_1.6",
                    generated_at=now,
                )
                db.add(new_brief)
                await db.flush()
                brief_id = new_brief.id
            await db.commit()
        except Exception as exc:
            logger.warning("Unable to persist <school>.briefs for dossier %s: %s", dossier_id, exc)
            try:
                await db.rollback()
            except Exception:
                pass

    return CandidateExecutiveBriefResponse(
        brief_id=brief_id,
        candidate_id=cand_id,
        dossier_id=dossier_id,
        candidate_number=cand_number,
        full_name=full_name,
        email=cand_email,
        school_code=school_code,
        target_school=target_school_upper,
        candidate_status=cand_status,  # type: ignore[arg-type]
        academic_profile=academic,
        vlm_verification=vlm_summary,
        grade_comparisons=grade_comparisons,
        eligibility_verdict=evaluation.overall_status,
        top_recommended_tracks=evaluation.recommendations[:3],
        qcm_summary=qcm_summary,
        interview_slot=bundle["interview_slot"],
        interview_talking_points=talking_points,
        decision_support_flags=flags,
        executive_summary_markdown=summary_md,
        existing_human_decision=human_decision,
        generated_by="VISION_1.6",
        generated_at=now,
        hitl_notice=HITL_BRIEF_NOTICE,
    )


async def _build_responsable_dossier_item(
    db: AsyncSession,
    candidate: Candidate,
    *,
    school_code: SchoolCodeLower,
    dossier: Any | None,
    item_id: str | None = None,
) -> ResponsableDossierItem:
    """Assemble one frontend-compatible `CandidateDossier` item for `/responsable`."""
    bundle = await _load_candidate_bundle(
        db,
        candidate,
        school_code=school_code,
        dossier=dossier,
    )
    account: Account | None = bundle["account"]
    profile: CandidateProfile | None = bundle["profile"]
    transcript_doc: CandidateDocument | None = bundle["transcript_doc"]
    qcm_summary = _build_qcm_summary(bundle["qcm_row"], school_code)
    vlm_summary = _build_vlm_verification_summary(transcript_doc, profile)

    eval_req = EligibilityEvaluationRequest(
        candidate_id=candidate.id,
        school_scope=school_code,
        top_n=3,
    )
    evaluation = await elig_svc.evaluate_eligibility_and_compatibility(db, eval_req)

    top_rec = evaluation.recommendations[0] if evaluation.recommendations else None
    orientation_score: float | None = None
    if bundle["existing_brief"] and bundle["existing_brief"].compatibility_score is not None:
        orientation_score = round(float(bundle["existing_brief"].compatibility_score), 1)
    elif top_rec is not None:
        orientation_score = round(top_rec.compatibility_score, 1)

    target_track = "En cours d'orientation"
    if bundle["dossier_program"] is not None:
        target_track = bundle["dossier_program"].title
    elif top_rec is not None:
        target_track = top_rec.program_title

    brief_summary: str | None = None
    if bundle["existing_brief"] and bundle["existing_brief"].summary_markdown:
        brief_summary = bundle["existing_brief"].summary_markdown
    else:
        academic = _build_academic_profile_snapshot(profile, transcript_doc)
        grade_comparisons = _build_grade_comparisons(bundle["db_grades"], transcript_doc)
        coherence_data = (
            profile.facts.get("coherence_report")
            if (profile and isinstance(profile.facts, dict))
            else None
        )
        talking_points, flags = _build_interview_talking_points_and_flags(
            profile=academic,
            vlm=vlm_summary,
            grades=grade_comparisons,
            evaluation=evaluation,
            qcm=qcm_summary,
            coherence_report=coherence_data if isinstance(coherence_data, dict) else None,
        )
        brief_summary = _render_executive_brief_markdown(
            candidate_number=candidate.candidate_number,
            full_name=_display_name(candidate, account),
            target_school=school_code.upper(),
            candidate_status=candidate.status,
            profile=academic,
            vlm=vlm_summary,
            evaluation=evaluation,
            qcm=qcm_summary,
            talking_points=talking_points,
            flags=flags,
        )

    human_decision: HumanDecisionSummary | None = None
    decision_row = bundle["decision_row"]
    if decision_row is not None:
        human_decision = HumanDecisionSummary(
            decidedBy=bundle["decider_name"] or str(decision_row.decided_by),
            decision=decision_row.decision,
            notes=decision_row.interviewer_notes or "",
            decidedAt=decision_row.decided_at.isoformat(),
        )

    submitted_dt = (
        dossier.submitted_at
        if dossier is not None and getattr(dossier, "submitted_at", None) is not None
        else candidate.created_at
    )
    submitted_iso = (
        submitted_dt.isoformat() if submitted_dt is not None else datetime.now(UTC).isoformat()
    )

    return ResponsableDossierItem(
        id=item_id or str(candidate.id),
        candidateId=str(candidate.id),
        dossierId=str(dossier.id) if dossier is not None else None,
        candidateNumber=(
            dossier.dossier_number
            if dossier is not None and getattr(dossier, "dossier_number", None)
            else candidate.candidate_number
        ),
        fullName=_display_name(candidate, account),
        email=candidate.email,
        phone=(account.phone or "") if account else "",
        targetSchool=school_code.upper(),  # type: ignore[arg-type]
        targetTrack=target_track,
        status=candidate.status,  # type: ignore[arg-type]
        declaredOrientationScore=orientation_score,
        releveOcrConfidence=vlm_summary.overall_confidence,
        qcmScore=qcm_summary.score_out_of_10,
        qcmScorePct=qcm_summary.score_pct,
        qcmTotalQuestions=qcm_summary.total_questions if qcm_summary.completed else None,
        interviewSlot=bundle["interview_slot"],
        briefSummary=brief_summary,
        humanDecision=human_decision,
        submittedAt=submitted_iso,
    )


async def list_responsable_dossiers(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    school: str | None = None,
    status_filter: str | None = None,
) -> list[ResponsableDossierItem]:
    """List live candidate dossiers scoped strictly by actor.school_scope for `/responsable`."""
    if actor.role not in STAFF_ROLE_ALIASES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only NAU staff (responsable, rh, direction, admin) may list dossiers.",
        )

    requested_school: SchoolCodeLower | None = None
    if school and school.strip().lower() not in {"all", ""}:
        requested_school = _normalize_school_code(school)
        if requested_school is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid school filter '{school}'. Expected IIT, ISB, ISA, or ALL.",
            )

    if actor.role == "responsable":
        scope = _require_responsable_scope(actor)
        if requested_school is not None and requested_school != scope:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Responsable scoped to '{scope}' cannot list dossiers for "
                    f"'{requested_school}'."
                ),
            )
        target_schools: tuple[SchoolCodeLower, ...] = (scope,)
    elif requested_school is not None:
        target_schools = (requested_school,)
    else:
        target_schools = tuple(SCHOOL_CODES)  # type: ignore[assignment]

    # 1. Collect school-partitioned `<school>.dossiers` rows first (authoritative pre-inscriptions)
    dossiers_by_candidate: dict[UUID, list[tuple[SchoolCodeLower, Any]]] = defaultdict(list)
    for sc in target_schools:
        dossier_model = SCHOOL_MODELS[sc].dossier
        d_res = await db.execute(select(dossier_model).order_by(dossier_model.submitted_at.desc()))
        for d_row in d_res.scalars().all():
            dossiers_by_candidate[d_row.candidate_id].append((sc, d_row))

    # 2. Load candidates matching target_schools at the SQL layer (school_target OR dossier)
    dossier_cand_ids = list(dossiers_by_candidate.keys())
    if dossier_cand_ids:
        cand_filter = or_(
            Candidate.school_target.in_(target_schools),
            Candidate.id.in_(dossier_cand_ids),
        )
    else:
        cand_filter = Candidate.school_target.in_(target_schools)
    cand_stmt = select(Candidate).where(cand_filter).order_by(Candidate.created_at.desc())
    c_res = await db.execute(cand_stmt)
    all_candidates = list(c_res.scalars().all())

    items: list[ResponsableDossierItem] = []
    norm_status_filter = status_filter.strip().upper() if status_filter else None

    for cand in all_candidates:
        if norm_status_filter and cand.status.upper() != norm_status_filter:
            continue

        paired_list = dossiers_by_candidate.get(cand.id)
        if paired_list:
            for cand_school, dossier in paired_list:
                item = await _build_responsable_dossier_item(
                    db,
                    cand,
                    school_code=cand_school,
                    dossier=dossier,
                    item_id=str(dossier.id) if len(paired_list) > 1 else str(cand.id),
                )
                items.append(item)
        else:
            cand_school_opt = _normalize_school_code(cand.school_target)
            if cand_school_opt is None or cand_school_opt not in target_schools:
                continue
            item = await _build_responsable_dossier_item(
                db,
                cand,
                school_code=cand_school_opt,
                dossier=None,
            )
            items.append(item)

    return items


async def get_responsable_dossier_detail(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    candidate_or_dossier_id: UUID,
) -> ResponsableDossierItem:
    """Retrieve a single candidate dossier card for `/responsable` with fail-closed RBAC."""
    allowed_schools = (
        (_require_responsable_scope(actor),) if actor.role == "responsable" else SCHOOL_CODES
    )
    candidate, school_code, dossier = await _resolve_candidate_by_id_or_dossier(
        db,
        candidate_or_dossier_id,
        allowed_schools=allowed_schools,
    )
    _enforce_responsable_staff_access(actor=actor, effective_school=school_code)
    if school_code is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Candidate '{candidate.id}' is not assigned to any school dossier yet.",
        )
    return await _build_responsable_dossier_item(
        db,
        candidate,
        school_code=school_code,
        dossier=dossier,
    )
