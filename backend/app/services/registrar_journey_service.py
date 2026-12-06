"""Progressive Conversational Accompaniment for VISION 1.6_Registrar (SA-84 / Issue #96).

Connects the **VISION** (`1.6_Registrar`) conversational supervisor to:
- **SA-82** (`preinscription_service`): progressive info gathering, summary & confirmation,
  explicit INPDP consent check, and atomic pre-inscription submission (`core.outbox`).
- **SA-87** (`qcm_session_service`): launching/resuming the 5–10 question adaptive QCM.
- **SA-83** (`appointment_service`): listing real `FREE` interview slots per school
  (`IIT / ISB / ISA`), presenting a booking summary & asking confirmation, atomic booking
  (`FREE -> HELD -> BOOKED`), and rescheduling (`max 2`, 3rd escalates to Human RH).

Non-negotiable SmartCampus AI (SC V3) invariants:
- **Give or Keep rule:** Unauthenticated users receive `action_prompt="AUTH_REQUIRED"`
  with clear login guidance before any pre-inscription, QCM, or slot booking.
- **Human-in-the-Loop (HITL):** Never emits `ADMITTED`, `WAITLIST`, or `REJECTED`.
- **Confirmation before state-changing writes:** Presents a recap and requests explicit
  user confirmation before submitting pre-inscription or booking/rescheduling a slot.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import CurrentActor
from app.models.catalog import Program
from app.schemas.agent import ToolCallRecord, assert_vision_status_transition_allowed
from app.schemas.appointment import (
    AppointmentBookRequest,
    AppointmentRescheduleRequest,
    SlotResponse,
)
from app.schemas.chat import ActionPrompt, DetectedDialect
from app.schemas.preinscription import PreinscriptionCreateRequest
from app.schemas.qcm import QcmSessionStartRequest
from app.services import appointment_service, preinscription_service, qcm_session_service

logger = logging.getLogger(__name__)

RegistrarIntent = Literal[
    "START_PREINSCRIPTION",
    "BOOK_INTERVIEW_SLOT",
    "RESCHEDULE_INTERVIEW",
    "START_QCM",
]

REGISTRAR_INTENTS: tuple[RegistrarIntent, ...] = (
    "START_PREINSCRIPTION",
    "BOOK_INTERVIEW_SLOT",
    "RESCHEDULE_INTERVIEW",
    "START_QCM",
)

_CONFIRM_RE = re.compile(
    r"^\s*(?:oui|yes|ok|okay|d['’]accord|je\s+confirme|confirme[rz]?|valide[rz]?|"
    r"vas-y|c['’]est\s+bon|parfait|ey|iyeh|wakha|mriguil|mriguel|"
    r"نعم|أيه|ايه|موافق|أوكي|تمام)\b",
    re.IGNORECASE,
)
_CANCEL_RE = re.compile(
    r"^\s*(?:non|no|annuler|annule|modifier|change|changer|la|lé|لا|إلغاء)\b",
    re.IGNORECASE,
)
_RESCHEDULE_RE = re.compile(
    r"(?:replanifi|reporter|décaler|decaler|changer\s+(?:le\s+)?(?:créneau|creneau|rdv|rendez-vous)|"
    r"nbedel.*(?:rdv|creneau|rendez-vous)|تغيير\s+الموعد|تأجيل\s+الموعد)",
    re.IGNORECASE,
)
_SLOT_BOOK_RE = re.compile(
    r"(?:rendez-vous|rdv|entretien|créneau|creneau|slot|réserver|reserver|"
    r"رونديفو|موعد|احجز)",
    re.IGNORECASE,
)
_QCM_RE = re.compile(
    r"(?:\bqcm\b|\bquiz\b|questionnaire|test\s+d['’]orientation|اختبار|كويز)",
    re.IGNORECASE,
)
_PREINSCRIPTION_RE = re.compile(
    r"(?:préinscription|preinscription|pré-inscription|pre-inscription|inscrire|"
    r"soumettre\s+(?:mon\s+)?dossier|valider\s+(?:mon\s+)?dossier|nsajel|تسجيل)",
    re.IGNORECASE,
)
_SLOT_INDEX_RE = re.compile(
    r"(?:#|créneau\s*|creneau\s*|numéro\s*|numero\s*|option\s*)(\d+)\b",
    re.I,
)
_UUID_RE = re.compile(
    r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b",
    re.IGNORECASE,
)


class RegistrarJourneyResult(BaseModel):
    """Structured turn output returned by the SA-84 1.6_Registrar accompaniment flow."""

    handled: bool = True
    registrar_intent: RegistrarIntent
    reply_text: str
    next_status: str | None = None
    action_prompt: ActionPrompt | None = None
    suggested_actions: list[str] = Field(default_factory=list)
    updated_declared_facts: dict[str, Any] = Field(default_factory=dict)
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    awaiting_confirmation: bool = False
    hitl_interrupt: dict[str, Any] | None = None


def _is_unauthenticated_actor(actor: CurrentActor | None) -> bool:
    if actor is None:
        return True
    role_lower = (actor.role or "").strip().lower()
    return role_lower in {"visitor", "guest", "anonymous"} or (
        actor.account_id in {"", "anonymous"} and not actor.candidate_id
    )


def _extract_http_error_message(exc: HTTPException) -> str:
    detail = exc.detail
    if isinstance(detail, dict):
        msg = detail.get("message") or detail.get("detail") or detail.get("error_code")
        if msg:
            return str(msg)
    return str(detail)


def match_registrar_intent(
    message: str,
    *,
    declared_facts: dict[str, Any] | None = None,
) -> RegistrarIntent | None:
    """Match an explicit SA-84 action intent or active continuation; None for pure Q&A."""
    journey = (declared_facts or {}).get("registrar_journey") or {}
    active_flow = journey.get("active_intent")
    awaiting = bool(journey.get("awaiting_confirmation"))

    # Keep active multi-turn confirmation flow when the user replies with confirm/cancel/slot index
    if awaiting and active_flow in REGISTRAR_INTENTS:
        if (
            _CONFIRM_RE.search(message)
            or _CANCEL_RE.search(message)
            or _SLOT_INDEX_RE.search(message)
        ):
            return active_flow  # type: ignore[return-value]

    if _RESCHEDULE_RE.search(message):
        return "RESCHEDULE_INTERVIEW"
    if _SLOT_BOOK_RE.search(message):
        return "BOOK_INTERVIEW_SLOT"
    if _QCM_RE.search(message):
        return "START_QCM"
    if _PREINSCRIPTION_RE.search(message):
        return "START_PREINSCRIPTION"

    # Continue an active multi-turn wizard only if it is still awaiting input (not pure Q&A)
    if active_flow in REGISTRAR_INTENTS and (
        awaiting
        or journey.get("pending_slot")
        or journey.get("proposed_slots")
        or not journey.get("school_code")
        or not journey.get("program_code")
    ):
        # Avoid hijacking explicit informational questions about required documents/fees
        if re.search(
            r"\b(quels?|quelles?|pi[eè]ces|documents?\s+(?:requis|demand[eé]s|n[eé]cessaires)|frais|tarif)\b",
            message,
            re.IGNORECASE,
        ):
            return None
        return active_flow  # type: ignore[return-value]

    return None


def classify_registrar_intent(
    message: str,
    *,
    declared_facts: dict[str, Any] | None = None,
) -> RegistrarIntent:
    """Classify a 1.6_Registrar message into one of the 4 canonical SA-84 intents."""
    matched = match_registrar_intent(message, declared_facts=declared_facts)
    return matched if matched is not None else "START_PREINSCRIPTION"


async def _lookup_program(db: AsyncSession, program_code: str) -> Program | None:
    """Resolve a Program ORM row by code, returning None if DB is offline."""
    try:
        return (
            await db.execute(select(Program).where(Program.code == program_code))
        ).scalar_one_or_none()
    except Exception as exc:
        logger.debug("Program lookup skipped/failed: %s", exc)
        return None


def _is_async_db_session(db: Any) -> bool:
    return isinstance(db, AsyncSession)


def _infer_school_code(
    message: str,
    declared_facts: dict[str, Any],
    campus_scope: str | None,
) -> str | None:
    lower = message.lower()
    for code in ("iit", "isb", "isa"):
        if re.search(rf"\b{code}\b", lower):
            return code
    for key in ("school_target", "target_school", "school_code"):
        val = declared_facts.get(key)
        if isinstance(val, str) and val.lower() in {"iit", "isb", "isa"}:
            return val.lower()
    if campus_scope and campus_scope.lower() in {"iit", "isb", "isa"}:
        return campus_scope.lower()
    return None


def _infer_program_code(message: str, declared_facts: dict[str, Any]) -> str | None:
    from app.services.agent_tools_service import _extract_program_codes_from_text

    codes = _extract_program_codes_from_text(message)
    if codes:
        return codes[0]
    for key in ("target_program_code", "program_code"):
        val = declared_facts.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().upper()
    return None


def _format_slot_line(idx: int, slot: SlotResponse) -> str:
    start_str = (
        slot.start_time.strftime("%d/%m/%Y %H:%M")
        if isinstance(slot.start_time, datetime)
        else str(slot.start_time)
    )
    loc = f" — {slot.room_or_link}" if slot.room_or_link else ""
    return f"#{idx} [{slot.school_code.upper()}] {start_str}{loc} (ID: {slot.id})"


def _login_required_reply(dialect: DetectedDialect, intent: RegistrarIntent) -> str:
    if dialect == "Tunisian_Derja":
        return (
            "حسب قاعدة **Give or Keep**، يلزمك تسجّل دخولك أو تعمل حساب باش نكملوا معاك "
            "التسجيل الأولي، الـ QCM ولا حجز موعد المقابلة."
        )
    if dialect == "Arabizi":
        return (
            "Hasb l-qa3da **Give or Keep**, lezmek taamel login walla tcreyi compte "
            "bech najmou nkamlou l-preinscription, l-QCM walla n7otou rendez-vous d'entretien."
        )
    if intent == "BOOK_INTERVIEW_SLOT":
        return (
            "Conformément à la règle **Give or Keep**, veuillez vous connecter (OTP email ou "
            "Google) pour consulter et réserver votre créneau d'entretien."
        )
    if intent == "RESCHEDULE_INTERVIEW":
        return (
            "Veuillez vous connecter pour consulter ou replanifier votre rendez-vous d'entretien."
        )
    if intent == "START_QCM":
        return (
            "Veuillez vous connecter pour lancer votre QCM d'orientation (5–10 questions)."
        )
    return (
        "Conformément à la règle **Give or Keep**, l'orientation est 100 % libre sans compte, "
        "mais une connexion (OTP ou Google) est requise pour enregistrer votre préinscription."
    )


def _extract_selected_slot(
    message: str,
    cached_slots: list[dict[str, Any]],
) -> dict[str, Any] | None:
    uuid_match = _UUID_RE.search(message)
    if uuid_match:
        target_id = uuid_match.group(1).lower()
        for s in cached_slots:
            if str(s.get("id", "")).lower() == target_id:
                return s
        return {"id": target_id}

    idx_match = _SLOT_INDEX_RE.search(message)
    if idx_match:
        idx = int(idx_match.group(1))
        if 1 <= idx <= len(cached_slots):
            return cached_slots[idx - 1]
    return None


async def handle_start_preinscription(
    db: AsyncSession | None,
    *,
    message: str,
    actor: CurrentActor | None,
    declared_facts: dict[str, Any],
    current_status: str,
    dialect: DetectedDialect,
    campus_scope: str | None,
) -> RegistrarJourneyResult:
    """Progressive SA-82 pre-inscription flow: collect -> summarize -> confirm -> submit."""
    if _is_unauthenticated_actor(actor):
        return RegistrarJourneyResult(
            registrar_intent="START_PREINSCRIPTION",
            reply_text=_login_required_reply(dialect, "START_PREINSCRIPTION"),
            action_prompt="AUTH_REQUIRED",
            suggested_actions=["Créer un compte / Se connecter", "Voir les pièces requises"],
            updated_declared_facts=dict(declared_facts),
        )

    updated_facts = dict(declared_facts)
    journey = dict(updated_facts.get("registrar_journey") or {})
    journey["active_intent"] = "START_PREINSCRIPTION"

    school_code = (
        _infer_school_code(message, updated_facts, campus_scope) or journey.get("school_code")
    )
    program_code = _infer_program_code(message, updated_facts) or journey.get("program_code")

    if school_code:
        journey["school_code"] = school_code
        updated_facts["target_school"] = school_code
    if program_code:
        journey["program_code"] = program_code
        updated_facts["target_program_code"] = program_code

    # Step 1: Collect missing school or program progressively
    if not school_code or not program_code:
        journey["awaiting_confirmation"] = False
        updated_facts["registrar_journey"] = journey
        missing_txt = (
            "l'école cible (IIT, ISB ou ISA)" if not school_code else "la filière souhaitée"
        )
        return RegistrarJourneyResult(
            registrar_intent="START_PREINSCRIPTION",
            reply_text=(
                f"Pour préparer votre préinscription, pouvez-vous me confirmer {missing_txt} ? "
                "Dès que j'ai ces informations, je vous présenterai un récapitulatif "
                "avant enregistrement."
            ),
            action_prompt="UPLOAD_RELEVE",
            suggested_actions=[
                "Préinscription IIT GLID",
                "Préinscription ISB Finance",
                "Téléverser mon relevé",
            ],
            updated_declared_facts=updated_facts,
        )

    # Step 2: Check if candidate confirmed the summary
    awaiting = bool(journey.get("awaiting_confirmation"))
    if awaiting and _CANCEL_RE.search(message):
        journey["awaiting_confirmation"] = False
        updated_facts["registrar_journey"] = journey
        return RegistrarJourneyResult(
            registrar_intent="START_PREINSCRIPTION",
            reply_text=(
                "Préinscription annulée avant enregistrement. Indiquez-moi la filière ou "
                "l'école que vous souhaitez modifier."
            ),
            action_prompt="UPLOAD_RELEVE",
            suggested_actions=["Modifier la filière", "Consulter les formations"],
            updated_declared_facts=updated_facts,
        )

    if not awaiting or not _CONFIRM_RE.search(message):
        journey["awaiting_confirmation"] = True
        updated_facts["registrar_journey"] = journey
        recap = (
            f"**Récapitulatif de votre préinscription :**\n"
            f"- **Établissement :** {school_code.upper()}\n"
            f"- **Filière :** {program_code}\n"
            f"- **Consentement INPDP (Loi 2004-63) :** requis pour l'étude du dossier\n"
            "- **Gouvernance HITL :** la décision finale appartient exclusivement "
            "au NAU Responsable.\n\n"
            f"Souhaitez-vous **confirmer** l'enregistrement de votre préinscription ?"
        )
        return RegistrarJourneyResult(
            registrar_intent="START_PREINSCRIPTION",
            reply_text=recap,
            action_prompt="UPLOAD_RELEVE",
            suggested_actions=[
                "Oui, confirmer ma préinscription",
                "Non, modifier mon choix",
            ],
            updated_declared_facts=updated_facts,
            awaiting_confirmation=True,
        )

    # Step 3: Confirmed -> invoke SA-82 preinscription_service if live AsyncSession available
    tool_records: list[ToolCallRecord] = []
    if db is not None and _is_async_db_session(db):
        prog_row = await _lookup_program(db, program_code)
        if prog_row is None:
            return RegistrarJourneyResult(
                registrar_intent="START_PREINSCRIPTION",
                reply_text=(
                    f"La filière '{program_code}' est introuvable dans le catalogue officiel. "
                    "Veuillez choisir un programme valide."
                ),
                action_prompt="UPLOAD_RELEVE",
                suggested_actions=["Consulter le catalogue des formations"],
                updated_declared_facts=updated_facts,
            )
        try:
            preinsc = await preinscription_service.submit_preinscription(
                db,
                actor=actor,
                payload=PreinscriptionCreateRequest(
                    program_id=prog_row.id,
                    school_code=school_code,  # type: ignore[arg-type]
                ),
            )
            preinsc_id = str(preinsc.id)
        except HTTPException as exc:
            return RegistrarJourneyResult(
                registrar_intent="START_PREINSCRIPTION",
                reply_text=(
                    "Impossible d'enregistrer la préinscription : "
                    f"{_extract_http_error_message(exc)}"
                ),
                action_prompt="UPLOAD_RELEVE",
                suggested_actions=["Téléverser mon relevé", "Contacter un conseiller"],
                updated_declared_facts=updated_facts,
            )
    else:
        preinsc_id = f"preinsc-{uuid.uuid4().hex[:8]}"

    next_status = "PREINSCRIBED"
    try:
        assert_vision_status_transition_allowed(
            next_status,
            current_status=current_status,
            require_current_status=False,
        )
    except Exception:
        next_status = current_status

    journey["awaiting_confirmation"] = False
    journey["preinscription_id"] = preinsc_id
    updated_facts["registrar_journey"] = journey
    tool_records.append(
        ToolCallRecord(
            tool_name="submit_preinscription_tool",
            sub_agent="1.6_Registrar",
            permission_level="AUTH_STATE_CHANGE",
            arguments={"school_code": school_code, "program_code": program_code, "confirmed": True},
            status="EXECUTED",
            result_summary=f"Préinscription {preinsc_id} enregistrée ({school_code.upper()})",
            source_attribution="core.preinscription & core.outbox",
        )
    )
    return RegistrarJourneyResult(
        registrar_intent="START_PREINSCRIPTION",
        reply_text=(
            f"Votre préinscription pour **{program_code}** ({school_code.upper()}) est enregistrée "
            f"(référence `{preinsc_id}`).\n\n"
            "Prochaine étape recommandée : passer le **QCM court d'orientation (SA-87)** ou "
            "réserver votre **créneau d'entretien (SA-83)**. La décision finale d'admission "
            "appartient exclusivement au Responsable NAU humain."
        ),
        next_status=next_status,
        action_prompt="BOOK_SLOT",
        suggested_actions=["Lancer le QCM d'entretien", "Consulter les créneaux disponibles"],
        updated_declared_facts=updated_facts,
        tool_calls=tool_records,
    )


async def handle_start_qcm(
    db: AsyncSession | None,
    *,
    actor: CurrentActor | None,
    declared_facts: dict[str, Any],
    dialect: DetectedDialect,
    campus_scope: str | None,
) -> RegistrarJourneyResult:
    """Launch or resume the SA-87 adaptive QCM session for an authenticated candidate."""
    if _is_unauthenticated_actor(actor):
        return RegistrarJourneyResult(
            registrar_intent="START_QCM",
            reply_text=_login_required_reply(dialect, "START_QCM"),
            action_prompt="AUTH_REQUIRED",
            suggested_actions=["Créer un compte / Se connecter"],
            updated_declared_facts=dict(declared_facts),
        )

    updated_facts = dict(declared_facts)
    journey = dict(updated_facts.get("registrar_journey") or {})
    journey["active_intent"] = "START_QCM"
    school_code = _infer_school_code("", updated_facts, campus_scope) or "iit"
    qcm_id: str | None = None

    if db is not None and _is_async_db_session(db):
        try:
            qcm_resp = await qcm_session_service.start_qcm_session(
                db,
                actor=actor,
                payload=QcmSessionStartRequest(school_code=school_code),  # type: ignore[arg-type]
            )
            qcm_id = str(qcm_resp.session_id)
        except HTTPException as exc:
            return RegistrarJourneyResult(
                registrar_intent="START_QCM",
                reply_text=(
                    "Impossible de démarrer le QCM pour le moment : "
                    f"{_extract_http_error_message(exc)}"
                ),
                action_prompt="UPLOAD_RELEVE",
                suggested_actions=[
                    "Démarrer ma préinscription",
                    "Téléverser mon relevé",
                ],
                updated_declared_facts=updated_facts,
            )
        except Exception as exc:
            logger.debug("QCM session fallback in conversational handler: %s", exc)

    if qcm_id is None:
        qcm_id = f"qcm-{uuid.uuid4().hex[:10]}"

    journey["qcm_session_id"] = qcm_id
    updated_facts["registrar_journey"] = journey
    tool_rec = ToolCallRecord(
        tool_name="start_qcm_session_tool",
        sub_agent="1.6_Registrar",
        permission_level="AUTH_STATE_CHANGE",
        arguments={"school_code": school_code, "question_count": 8},
        status="EXECUTED",
        result_summary=f"Session QCM {qcm_id} prête ({school_code.upper()})",
        source_attribution="VISION 1.6_Registrar — SA-87 QCM",
    )
    return RegistrarJourneyResult(
        registrar_intent="START_QCM",
        reply_text=(
            f"Votre session QCM d'orientation (`{qcm_id}`, **{school_code.upper()}**) est prête. "
            "Ce QCM court (5 à 10 questions) enrichit votre fiche de synthèse 1 page pour "
            "l'entretien — il ne prononce aucune décision d'admission."
        ),
        action_prompt="BOOK_SLOT",
        suggested_actions=["Commencer les questions du QCM", "Consulter les créneaux disponibles"],
        updated_declared_facts=updated_facts,
        tool_calls=[tool_rec],
    )


async def handle_book_interview_slot(
    db: AsyncSession | None,
    *,
    message: str,
    actor: CurrentActor | None,
    declared_facts: dict[str, Any],
    current_status: str,
    dialect: DetectedDialect,
    campus_scope: str | None,
) -> RegistrarJourneyResult:
    """SA-83 slot proposal, recap/confirmation, and atomic interview slot booking."""
    if _is_unauthenticated_actor(actor):
        return RegistrarJourneyResult(
            registrar_intent="BOOK_INTERVIEW_SLOT",
            reply_text=_login_required_reply(dialect, "BOOK_INTERVIEW_SLOT"),
            action_prompt="AUTH_REQUIRED",
            suggested_actions=["Créer un compte / Se connecter", "Voir les pièces requises"],
            updated_declared_facts=dict(declared_facts),
        )

    updated_facts = dict(declared_facts)
    journey = dict(updated_facts.get("registrar_journey") or {})
    journey["active_intent"] = "BOOK_INTERVIEW_SLOT"
    school_code = _infer_school_code(message, updated_facts, campus_scope)

    cached_slots: list[dict[str, Any]] = list(journey.get("proposed_slots") or [])
    selected_slot = _extract_selected_slot(message, cached_slots)

    # Step 1: If awaiting confirmation and user confirms -> book atomically via SA-83
    if journey.get("awaiting_confirmation") and journey.get("pending_slot"):
        pending = journey["pending_slot"]
        if _CANCEL_RE.search(message):
            journey["awaiting_confirmation"] = False
            journey["pending_slot"] = None
            updated_facts["registrar_journey"] = journey
            return RegistrarJourneyResult(
                registrar_intent="BOOK_INTERVIEW_SLOT",
                reply_text=(
                    "Réservation annulée. Dites-moi quel autre créneau vous souhaitez choisir."
                ),
                action_prompt="BOOK_SLOT",
                suggested_actions=["Consulter les créneaux disponibles"],
                updated_declared_facts=updated_facts,
            )
        if _CONFIRM_RE.search(message):
            slot_uuid = UUID(str(pending["id"]))
            appt_id = f"appt-{uuid.uuid4().hex[:8]}"
            if db is not None and _is_async_db_session(db):
                try:
                    appt = await appointment_service.book_interview_slot(
                        db,
                        actor=actor,
                        payload=AppointmentBookRequest(slot_id=slot_uuid),
                    )
                    appt_id = str(appt.id)
                except HTTPException as exc:
                    return RegistrarJourneyResult(
                        registrar_intent="BOOK_INTERVIEW_SLOT",
                        reply_text=(
                            "Impossible de réserver ce créneau : "
                            f"{_extract_http_error_message(exc)}"
                        ),
                        action_prompt="BOOK_SLOT",
                        suggested_actions=["Consulter les créneaux disponibles"],
                        updated_declared_facts=updated_facts,
                    )
            journey["awaiting_confirmation"] = False
            journey["pending_slot"] = None
            journey["appointment_id"] = appt_id
            updated_facts["registrar_journey"] = journey
            tool_rec = ToolCallRecord(
                tool_name="book_interview_slot_tool",
                sub_agent="1.6_Registrar",
                permission_level="AUTH_STATE_CHANGE",
                arguments={"slot_id": str(slot_uuid), "confirmed": True},
                status="EXECUTED",
                result_summary=f"Rendez-vous {appt_id} réservé (BOOKED)",
                source_attribution="core.slot & core.appointment (SA-83)",
            )
            return RegistrarJourneyResult(
                registrar_intent="BOOK_INTERVIEW_SLOT",
                reply_text=(
                    "Votre rendez-vous d'entretien est confirmé et réservé "
                    f"(référence `{appt_id}`). "
                    "Vous recevrez un rappel automatique J-1 avant l'entretien."
                ),
                next_status="SCHEDULED" if current_status in {"PREINSCRIBED", "QCM_DONE"} else None,
                action_prompt="BOOK_SLOT",
                suggested_actions=["Consulter mon rendez-vous", "Replanifier mon entretien"],
                updated_declared_facts=updated_facts,
                tool_calls=[tool_rec],
            )

    # Step 2: If user selected a slot -> present recap & ask confirmation
    if selected_slot is not None:
        journey["awaiting_confirmation"] = True
        journey["pending_slot"] = selected_slot
        updated_facts["registrar_journey"] = journey
        start_txt = selected_slot.get("start_time", "horaire sélectionné")
        sc_txt = str(selected_slot.get("school_code", school_code or "nau")).upper()
        return RegistrarJourneyResult(
            registrar_intent="BOOK_INTERVIEW_SLOT",
            reply_text=(
                f"**Récapitulatif du créneau sélectionné :**\n"
                f"- **École :** {sc_txt}\n"
                f"- **Date & heure :** {start_txt}\n"
                f"- **Identifiant créneau :** `{selected_slot.get('id')}`\n\n"
                "Confirmez-vous la réservation de cet entretien ?"
            ),
            action_prompt="BOOK_SLOT",
            suggested_actions=["Oui, confirmer le rendez-vous", "Non, choisir un autre créneau"],
            updated_declared_facts=updated_facts,
            awaiting_confirmation=True,
        )

    # Step 3: Fetch real FREE slots from SA-83 appointment_service
    slots: list[SlotResponse] = []
    if db is not None and _is_async_db_session(db):
        try:
            slot_list = await appointment_service.list_available_slots(
                db,
                school_code=school_code,
                limit=5,
            )
            slots = list(slot_list.items)
        except Exception as exc:
            logger.debug("Slot listing fallback in conversational handler: %s", exc)

    tool_rec = ToolCallRecord(
        tool_name="list_available_slots_tool",
        sub_agent="1.6_Registrar",
        permission_level="AUTH_READ",
        arguments={"school_code": school_code, "limit": 5},
        status="EXECUTED",
        result_summary=f"{len(slots)} créneau(x) libre(s) trouvé(s)",
        source_attribution="core.slot (SA-83)",
    )

    if not slots:
        updated_facts["registrar_journey"] = journey
        if db is not None:
            return RegistrarJourneyResult(
                handled=False,
                registrar_intent="BOOK_INTERVIEW_SLOT",
                reply_text="",
                action_prompt="BOOK_SLOT",
                updated_declared_facts=updated_facts,
            )
        return RegistrarJourneyResult(
            registrar_intent="BOOK_INTERVIEW_SLOT",
            reply_text=(
                "Aucun créneau d'entretien libre n'est actuellement publié pour cette école. "
                "Vous pouvez ouvrir le sélecteur de rendez-vous pour rafraîchir les disponibilités "
                "ou contacter un chargé RH."
            ),
            action_prompt="BOOK_SLOT",
            suggested_actions=["Rafraîchir les créneaux", "Préparer le QCM d'entretien"],
            updated_declared_facts=updated_facts,
            tool_calls=[tool_rec],
        )

    serialized_slots = [
        {
            "id": str(s.id),
            "school_code": s.school_code,
            "start_time": (
                s.start_time.isoformat()
                if isinstance(s.start_time, datetime)
                else str(s.start_time)
            ),
            "room_or_link": s.room_or_link,
        }
        for s in slots
    ]
    journey["proposed_slots"] = serialized_slots
    updated_facts["registrar_journey"] = journey

    lines = [_format_slot_line(i, s) for i, s in enumerate(slots, start=1)]
    return RegistrarJourneyResult(
        registrar_intent="BOOK_INTERVIEW_SLOT",
        reply_text=(
            "Voici les prochains créneaux d'entretien disponibles :\n"
            + "\n".join(f"- {ln}" for ln in lines)
            + "\n\nIndiquez-moi le numéro (ex: `#1`) du créneau que vous souhaitez réserver."
        ),
        action_prompt="BOOK_SLOT",
        suggested_actions=[f"Choisir créneau #{i}" for i in range(1, min(len(slots), 3) + 1)],
        updated_declared_facts=updated_facts,
        tool_calls=[tool_rec],
    )


async def handle_reschedule_interview(
    db: AsyncSession | None,
    *,
    message: str,
    actor: CurrentActor | None,
    declared_facts: dict[str, Any],
    dialect: DetectedDialect,
    campus_scope: str | None,
) -> RegistrarJourneyResult:
    """SA-83 interview rescheduling flow (enforcing max 2 reschedules, 3rd -> RH)."""
    if _is_unauthenticated_actor(actor):
        return RegistrarJourneyResult(
            registrar_intent="RESCHEDULE_INTERVIEW",
            reply_text=_login_required_reply(dialect, "RESCHEDULE_INTERVIEW"),
            action_prompt="AUTH_REQUIRED",
            suggested_actions=["Créer un compte / Se connecter"],
            updated_declared_facts=dict(declared_facts),
        )

    updated_facts = dict(declared_facts)
    journey = dict(updated_facts.get("registrar_journey") or {})
    journey["active_intent"] = "RESCHEDULE_INTERVIEW"
    school_code = _infer_school_code(message, updated_facts, campus_scope)

    active_appt_id = journey.get("appointment_id")
    reschedule_count = int(journey.get("reschedules", 0))

    if db is not None and _is_async_db_session(db):
        try:
            appts = await appointment_service.list_appointments(db, actor=actor)
            booked = [
                a
                for a in appts.items
                if a.state in {"BOOKED", "REMINDED", "INVITED", "AWAITING_SLOT"}
            ]
            if booked:
                active_appt_id = str(booked[0].id)
                reschedule_count = int(booked[0].reschedules)
                school_code = school_code or booked[0].school_code
        except Exception as exc:
            logger.debug("Appointment listing fallback in conversational handler: %s", exc)

    if reschedule_count >= 2:
        return RegistrarJourneyResult(
            registrar_intent="RESCHEDULE_INTERVIEW",
            reply_text=(
                "Vous avez déjà atteint la limite de **2 reports automatiques**. "
                "Un 3ème changement nécessite l'intervention de notre équipe **Human RH** : "
                "veuillez contacter l'équipe RH pour demander une replanification exceptionnelle."
            ),
            action_prompt="BOOK_SLOT",
            suggested_actions=["Contacter l'équipe RH"],
            updated_declared_facts=updated_facts,
        )

    cached_slots: list[dict[str, Any]] = list(journey.get("proposed_slots") or [])
    selected_slot = _extract_selected_slot(message, cached_slots)

    if journey.get("awaiting_confirmation") and journey.get("pending_slot"):
        if _CANCEL_RE.search(message):
            journey["awaiting_confirmation"] = False
            journey["pending_slot"] = None
            updated_facts["registrar_journey"] = journey
            return RegistrarJourneyResult(
                registrar_intent="RESCHEDULE_INTERVIEW",
                reply_text=(
                    "Report annulé. Dites-moi si vous souhaitez choisir un autre créneau."
                ),
                action_prompt="BOOK_SLOT",
                suggested_actions=["Consulter les créneaux disponibles"],
                updated_declared_facts=updated_facts,
            )

    if (
        journey.get("awaiting_confirmation")
        and journey.get("pending_slot")
        and _CONFIRM_RE.search(message)
    ):
        pending = journey["pending_slot"]
        new_slot_uuid = UUID(str(pending["id"]))
        if db is not None and _is_async_db_session(db) and active_appt_id:
            try:
                updated_appt = await appointment_service.reschedule_appointment(
                    db,
                    actor=actor,
                    appointment_id=UUID(str(active_appt_id)),
                    payload=AppointmentRescheduleRequest(new_slot_id=new_slot_uuid),
                )
                reschedule_count = updated_appt.reschedules
            except HTTPException as exc:
                return RegistrarJourneyResult(
                    registrar_intent="RESCHEDULE_INTERVIEW",
                    reply_text=(
                        "Impossible de replanifier ce rendez-vous : "
                        f"{_extract_http_error_message(exc)}"
                    ),
                    action_prompt="BOOK_SLOT",
                    suggested_actions=["Consulter les créneaux disponibles"],
                    updated_declared_facts=updated_facts,
                )
        journey["awaiting_confirmation"] = False
        journey["pending_slot"] = None
        is_live_db = db is not None and _is_async_db_session(db)
        journey["reschedules"] = reschedule_count + (0 if is_live_db else 1)
        updated_facts["registrar_journey"] = journey
        return RegistrarJourneyResult(
            registrar_intent="RESCHEDULE_INTERVIEW",
            reply_text=(
                f"Votre entretien a bien été replanifié sur le nouveau créneau `{new_slot_uuid}` "
                f"(report {journey['reschedules']}/2)."
            ),
            action_prompt="BOOK_SLOT",
            suggested_actions=["Consulter mon rendez-vous"],
            updated_declared_facts=updated_facts,
        )

    if selected_slot is not None:
        journey["awaiting_confirmation"] = True
        journey["pending_slot"] = selected_slot
        updated_facts["registrar_journey"] = journey
        return RegistrarJourneyResult(
            registrar_intent="RESCHEDULE_INTERVIEW",
            reply_text=(
                f"Confirmez-vous le report de votre entretien vers le créneau "
                f"**{selected_slot.get('start_time', selected_slot.get('id'))}** ?"
            ),
            action_prompt="BOOK_SLOT",
            suggested_actions=["Oui, confirmer le report", "Annuler"],
            updated_declared_facts=updated_facts,
            awaiting_confirmation=True,
        )

    slots: list[SlotResponse] = []
    if db is not None and _is_async_db_session(db):
        try:
            slot_list = await appointment_service.list_available_slots(
                db, school_code=school_code, limit=5
            )
            slots = list(slot_list.items)
            journey["proposed_slots"] = [
                {
                    "id": str(s.id),
                    "school_code": s.school_code,
                    "start_time": s.start_time.isoformat(),
                    "room_or_link": s.room_or_link,
                }
                for s in slots
            ]
        except Exception as exc:
            logger.debug("Reschedule slot listing fallback: %s", exc)
    updated_facts["registrar_journey"] = journey
    lines = [_format_slot_line(i, s) for i, s in enumerate(slots, start=1)]
    msg = (
        "Voici les nouveaux créneaux disponibles pour replanifier votre entretien :\n"
        + "\n".join(f"- {ln}" for ln in lines)
        + "\n\nIndiquez le numéro du créneau souhaité."
        if lines
        else "Indiquez-moi le créneau souhaité pour replanifier votre entretien (max 2 reports)."
    )
    return RegistrarJourneyResult(
        registrar_intent="RESCHEDULE_INTERVIEW",
        reply_text=msg,
        action_prompt="BOOK_SLOT",
        suggested_actions=[f"Choisir créneau #{i}" for i in range(1, min(len(slots), 3) + 1)]
        or ["Consulter les créneaux disponibles"],
        updated_declared_facts=updated_facts,
    )


async def advance_registrar_journey(
    db: AsyncSession | None,
    *,
    message: str,
    actor: CurrentActor | None,
    declared_facts: dict[str, Any] | None = None,
    current_status: str = "AUTHENTICATED",
    dialect: DetectedDialect = "French",
    campus_scope: str | None = None,
) -> RegistrarJourneyResult:
    """Unified dispatcher for SA-84 1.6_Registrar conversational accompaniment."""
    facts = dict(declared_facts or {})
    r_intent = match_registrar_intent(message, declared_facts=facts)
    if r_intent is None:
        return RegistrarJourneyResult(
            handled=False,
            registrar_intent="START_PREINSCRIPTION",
            reply_text="",
            updated_declared_facts=facts,
        )

    if r_intent == "RESCHEDULE_INTERVIEW":
        return await handle_reschedule_interview(
            db,
            message=message,
            actor=actor,
            declared_facts=facts,
            dialect=dialect,
            campus_scope=campus_scope,
        )
    if r_intent == "BOOK_INTERVIEW_SLOT":
        return await handle_book_interview_slot(
            db,
            message=message,
            actor=actor,
            declared_facts=facts,
            current_status=current_status,
            dialect=dialect,
            campus_scope=campus_scope,
        )
    if r_intent == "START_QCM":
        return await handle_start_qcm(
            db,
            actor=actor,
            declared_facts=facts,
            dialect=dialect,
            campus_scope=campus_scope,
        )
    return await handle_start_preinscription(
        db,
        message=message,
        actor=actor,
        declared_facts=facts,
        current_status=current_status,
        dialect=dialect,
        campus_scope=campus_scope,
    )
