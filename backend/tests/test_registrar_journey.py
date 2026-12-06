"""Unit tests for SA-84: VISION 1.6_Registrar progressive pre-inscription, QCM & RDV."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import CurrentActor
from app.schemas.appointment import (
    AppointmentListResponse,
    AppointmentResponse,
    SlotListResponse,
    SlotResponse,
)
from app.schemas.chat import ChatMessageRequest
from app.services import (
    appointment_service,
    preinscription_service,
    qcm_session_service,
    registrar_journey_service,
)
from app.services.agent_tools_service import accompany_registrar_turn
from app.services.llm_service import classify_registrar_sub_intent
from app.services.vision_supervisor import VisionSupervisor, VisionTurnInput


def _student_actor() -> CurrentActor:
    return CurrentActor(
        account_id=str(uuid.uuid4()),
        email="student@nau.tn",
        role="STUDENT",
        school_scope="iit",
        candidate_id=str(uuid.uuid4()),
    )


def _visitor_actor() -> CurrentActor:
    return CurrentActor(
        account_id=str(uuid.uuid4()),
        email="visitor@nau.tn",
        role="VISITOR",
        school_scope=None,
    )


def _sample_slots(school_code: str = "iit") -> list[SlotResponse]:
    now = datetime.now(UTC) + timedelta(days=2)
    resp_id = uuid.uuid4()
    return [
        SlotResponse(
            id=uuid.uuid4(),
            responsable_id=resp_id,
            school_code=school_code,  # type: ignore[arg-type]
            start_time=now,
            end_time=now + timedelta(minutes=30),
            status="FREE",
            room_or_link="Salle B12 — Campus IIT",
            created_at=now,
            updated_at=now,
        ),
        SlotResponse(
            id=uuid.uuid4(),
            responsable_id=resp_id,
            school_code=school_code,  # type: ignore[arg-type]
            start_time=now + timedelta(hours=2),
            end_time=now + timedelta(hours=2, minutes=30),
            status="FREE",
            room_or_link="Visio Teams",
            created_at=now,
            updated_at=now,
        ),
    ]


# ---------------------------------------------------------------------------
# 1. Multilingual Intent Classification & Give-or-Keep Auth Prompts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected_intent"),
    [
        ("Je veux commencer ma préinscription en génie logiciel à l'IIT", "START_PREINSCRIPTION"),
        ("Nheb nsajel fi IIT", "START_PREINSCRIPTION"),
        ("Je souhaite réserver un créneau d'entretien", "BOOK_INTERVIEW_SLOT"),
        ("Nheb nekhodh rendez-vous entretien", "BOOK_INTERVIEW_SLOT"),
        ("Je veux replanifier mon rendez-vous d'entretien", "RESCHEDULE_INTERVIEW"),
        ("Nbedel el creneau mte3 el rdv", "RESCHEDULE_INTERVIEW"),
        ("Je veux passer le QCM d'orientation", "START_QCM"),
        ("نحب نعدي اختبار QCM", "START_QCM"),
    ],
)
def test_classify_registrar_intent_multilingual(message: str, expected_intent: str) -> None:
    assert registrar_journey_service.classify_registrar_intent(message) == expected_intent


def test_classify_registrar_sub_intent_give_or_keep() -> None:
    intent, prompt, actions = classify_registrar_sub_intent(
        "Je veux réserver un créneau d'entretien",
        is_authenticated=False,
    )
    assert intent == "BOOK_INTERVIEW_SLOT"
    assert prompt == "AUTH_REQUIRED"
    assert actions

    intent_auth, prompt_auth, _ = classify_registrar_sub_intent(
        "Je veux réserver un créneau d'entretien",
        is_authenticated=True,
    )
    assert intent_auth == "BOOK_INTERVIEW_SLOT"
    assert prompt_auth == "BOOK_SLOT"


# ---------------------------------------------------------------------------
# 2. Give or Keep Rule (Anonymous vs Authenticated)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "expected_intent"),
    [
        ("Je veux faire ma préinscription à l'IIT", "START_PREINSCRIPTION"),
        ("Je souhaite réserver un rendez-vous d'entretien", "BOOK_INTERVIEW_SLOT"),
        ("Je veux reporter mon rendez-vous", "RESCHEDULE_INTERVIEW"),
        ("Je veux démarrer le QCM", "START_QCM"),
    ],
)
async def test_anonymous_user_receives_auth_required(message: str, expected_intent: str) -> None:
    res = await registrar_journey_service.advance_registrar_journey(
        None,
        message=message,
        actor=_visitor_actor(),
        dialect="French",
    )
    assert res.registrar_intent == expected_intent
    assert res.action_prompt == "AUTH_REQUIRED"
    assert res.awaiting_confirmation is False


@pytest.mark.asyncio
async def test_vision_supervisor_anonymous_registrar_gives_auth_required() -> None:
    supervisor = VisionSupervisor()
    out = await supervisor.run_turn(
        VisionTurnInput(
            payload=ChatMessageRequest(
                message="Je veux m'inscrire et réserver un rendez-vous à l'IIT"
            ),
            session_id="test-sa84-anon",
            is_authenticated=False,
            actor_role="guest",
        )
    )
    assert out.response.sub_agent == "1.6_Registrar"
    assert out.response.actionPrompt == "AUTH_REQUIRED"
    assert out.candidate_status not in {"ADMITTED", "WAITLIST", "REJECTED"}


# ---------------------------------------------------------------------------
# 3. Progressive Pre-inscription Flow (Gather -> Recap -> Confirm -> SA-82)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preinscription_progressive_gather_recap_confirm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = _student_actor()
    fake_db = SimpleNamespace()
    monkeypatch.setattr(registrar_journey_service, "_is_async_db_session", lambda db: db is fake_db)

    prog_id = uuid.uuid4()
    monkeypatch.setattr(
        registrar_journey_service,
        "_lookup_program",
        lambda db, program_code: _async_val(SimpleNamespace(id=prog_id, code="GLID")),
    )

    submitted_calls: list[dict] = []

    async def _fake_submit(db: AsyncSession, *, actor: CurrentActor, payload):
        submitted_calls.append({"school": payload.school_code, "program_id": payload.program_id})
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(preinscription_service, "submit_preinscription", _fake_submit)

    # Turn 1: Missing program -> asks for missing info
    turn1 = await registrar_journey_service.advance_registrar_journey(
        fake_db,  # type: ignore[arg-type]
        message="Je veux faire ma préinscription",
        actor=actor,
        declared_facts={},
    )
    assert turn1.registrar_intent == "START_PREINSCRIPTION"
    assert turn1.awaiting_confirmation is False
    assert "école" in turn1.reply_text.lower() or "filière" in turn1.reply_text.lower()

    # Turn 2: Provides school + program -> presents recap and asks confirmation
    turn2 = await registrar_journey_service.advance_registrar_journey(
        fake_db,  # type: ignore[arg-type]
        message="Je choisis IIT en génie logiciel GLID",
        actor=actor,
        declared_facts=turn1.updated_declared_facts,
    )
    assert turn2.awaiting_confirmation is True
    assert "Récapitulatif" in turn2.reply_text
    assert "confirmer" in turn2.reply_text.lower()
    assert submitted_calls == []

    # Turn 3: Explicit confirmation -> submits via SA-82 & suggests QCM / slot
    turn3 = await registrar_journey_service.advance_registrar_journey(
        fake_db,  # type: ignore[arg-type]
        message="Oui, je confirme",
        actor=actor,
        declared_facts=turn2.updated_declared_facts,
        current_status="AUTHENTICATED",
    )
    assert len(submitted_calls) == 1
    assert submitted_calls[0]["school"] == "iit"
    assert turn3.next_status == "PREINSCRIBED"
    assert turn3.action_prompt == "BOOK_SLOT"
    assert any("QCM" in a for a in turn3.suggested_actions)
    assert "ADMITTED" not in turn3.reply_text


# ---------------------------------------------------------------------------
# 4. Interview Slot Proposal, Recap, Confirmation & Booking (SA-83)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slot_booking_propose_select_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    actor = _student_actor()
    fake_db = SimpleNamespace()
    slots = _sample_slots("iit")
    booked_calls: list[uuid.UUID] = []

    monkeypatch.setattr(registrar_journey_service, "_is_async_db_session", lambda db: db is fake_db)

    async def _fake_list_slots(db: AsyncSession, *, school_code=None, limit=5, **kwargs):
        return SlotListResponse(items=slots, total=len(slots))

    async def _fake_book(db: AsyncSession, *, actor: CurrentActor, payload):
        booked_calls.append(payload.slot_id)
        return SimpleNamespace(id=uuid.uuid4(), slot_id=payload.slot_id)

    monkeypatch.setattr(appointment_service, "list_available_slots", _fake_list_slots)
    monkeypatch.setattr(appointment_service, "book_interview_slot", _fake_book)

    # Turn 1: List available slots
    t1 = await registrar_journey_service.advance_registrar_journey(
        fake_db,  # type: ignore[arg-type]
        message="Je veux réserver un créneau d'entretien à l'IIT",
        actor=actor,
        current_status="PREINSCRIBED",
    )
    assert t1.action_prompt == "BOOK_SLOT"
    assert "#1" in t1.reply_text
    assert len(t1.updated_declared_facts["registrar_journey"]["proposed_slots"]) == 2

    # Turn 2: Select #1 -> recap & confirmation prompt
    t2 = await registrar_journey_service.advance_registrar_journey(
        fake_db,  # type: ignore[arg-type]
        message="Je choisis le créneau #1",
        actor=actor,
        declared_facts=t1.updated_declared_facts,
        current_status="PREINSCRIBED",
    )
    assert t2.awaiting_confirmation is True
    assert "Récapitulatif" in t2.reply_text
    assert booked_calls == []

    # Turn 3: Confirm -> atomic SA-83 booking & SCHEDULED transition
    t3 = await registrar_journey_service.advance_registrar_journey(
        fake_db,  # type: ignore[arg-type]
        message="Oui, confirmer",
        actor=actor,
        declared_facts=t2.updated_declared_facts,
        current_status="PREINSCRIBED",
    )
    assert booked_calls == [slots[0].id]
    assert t3.next_status == "SCHEDULED"
    assert "confirmé" in t3.reply_text.lower()


# ---------------------------------------------------------------------------
# 5. Reschedule Limit (Max 2 -> 3rd Escalates to Human RH) & QCM Launch (SA-87)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reschedule_enforces_max_two_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    actor = _student_actor()
    fake_db = SimpleNamespace()
    monkeypatch.setattr(registrar_journey_service, "_is_async_db_session", lambda db: db is fake_db)

    now = datetime.now(UTC)
    existing_appt = AppointmentResponse(
        id=uuid.uuid4(),
        candidate_id=uuid.UUID(actor.candidate_id or str(uuid.uuid4())),
        slot_id=uuid.uuid4(),
        school_code="iit",
        state="BOOKED",
        reschedules=2,
        remaining_reschedules=0,
        created_at=now,
        updated_at=now,
    )

    async def _fake_list_appts(db: AsyncSession, *, actor: CurrentActor):
        return AppointmentListResponse(items=[existing_appt], total=1)

    monkeypatch.setattr(appointment_service, "list_appointments", _fake_list_appts)

    res = await registrar_journey_service.advance_registrar_journey(
        fake_db,  # type: ignore[arg-type]
        message="Je veux replanifier mon rendez-vous",
        actor=actor,
    )
    assert res.registrar_intent == "RESCHEDULE_INTERVIEW"
    assert "2 reports" in res.reply_text
    assert "RH" in res.reply_text


@pytest.mark.asyncio
async def test_start_qcm_invokes_sa87_and_returns_book_slot_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = _student_actor()
    fake_db = SimpleNamespace()
    monkeypatch.setattr(registrar_journey_service, "_is_async_db_session", lambda db: db is fake_db)

    qcm_session_id = uuid.uuid4()
    called: list[str] = []

    async def _fake_start_qcm(
        db: AsyncSession,
        *,
        actor: CurrentActor,
        payload,
        redis_client=None,
    ):
        called.append(payload.school_code)
        return SimpleNamespace(session_id=qcm_session_id)

    monkeypatch.setattr(qcm_session_service, "start_qcm_session", _fake_start_qcm)

    res = await accompany_registrar_turn(
        fake_db,  # type: ignore[arg-type]
        message="Je veux commencer le QCM d'orientation",
        actor=actor,
        campus_scope="iit",
    )
    assert called == ["iit"]
    assert res.registrar_intent == "START_QCM"
    assert str(qcm_session_id) in res.reply_text
    assert res.action_prompt == "BOOK_SLOT"


async def _async_val(val):
    return val


@pytest.mark.asyncio
async def test_registrar_informational_query_not_hijacked() -> None:
    """Informational dossier/document questions must return handled=False so RAG/LLM answers."""
    res = await registrar_journey_service.advance_registrar_journey(
        None,
        message="Quelles sont les pièces requises pour mon dossier ?",
        actor=_student_actor(),
        declared_facts={},
    )
    assert res.handled is False


@pytest.mark.asyncio
async def test_handle_start_qcm_surfaces_http_exception_without_fake_id(monkeypatch) -> None:
    """HTTPException from start_qcm_session must never fabricate a fake qcm-... ID."""
    from fastapi import HTTPException

    class _FakeAsyncSession(AsyncSession):
        def __init__(self) -> None:
            pass

    async def _raise_preinsc(*args, **kwargs):
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": "PREINSCRIPTION_REQUIRED",
                "message": "Complétez d'abord votre préinscription.",
            },
        )

    monkeypatch.setattr(qcm_session_service, "start_qcm_session", _raise_preinsc)
    res = await registrar_journey_service.handle_start_qcm(
        _FakeAsyncSession(),
        actor=_student_actor(),
        declared_facts={"target_school": "iit"},
        dialect="French",
        campus_scope="iit",
    )
    assert "Complétez d'abord votre préinscription." in res.reply_text
    assert "qcm-" not in res.reply_text
    assert res.action_prompt == "UPLOAD_RELEVE"


def test_extract_http_error_message_formats_dict_detail() -> None:
    from fastapi import HTTPException

    exc = HTTPException(
        status_code=409,
        detail={"error_code": "SLOT_TAKEN", "message": "Ce créneau est déjà réservé."},
    )
    assert (
        registrar_journey_service._extract_http_error_message(exc)
        == "Ce créneau est déjà réservé."
    )


@pytest.mark.asyncio
async def test_multiturn_registrar_confirmation_via_vision_supervisor() -> None:
    """Turn 2 'Oui, je confirme' stays on 1.6_Registrar through VisionSupervisor.run_turn()."""
    from unittest.mock import patch

    from app.models.users import Candidate, CandidateProfile
    from tests.test_orientation_journey import InMemoryJourneySession, _InMemoryRedis

    fake_redis = _InMemoryRedis()
    cand_uuid = uuid.uuid4()
    cand_id = str(cand_uuid)
    acc_id = str(uuid.uuid4())
    sid = f"reg-multi-{uuid.uuid4().hex[:8]}"
    cand = Candidate(
        id=cand_uuid,
        candidate_number="NAU-2026-REG",
        email="reg@test.tn",
        status="AUTHENTICATED",
        school_target="iit",
        owner="JARVIS",
    )
    prof = CandidateProfile(candidate_id=cand_uuid, facts={}, summary="")
    fake_db = InMemoryJourneySession(candidates=[cand], profiles=[prof])

    supervisor = VisionSupervisor()
    with (
        patch(
            "app.services.llm_service.HotConversationService",
            lambda redis_client=None, **kw: __import__(
                "app.services.redis_service", fromlist=["HotConversationService"]
            ).HotConversationService(redis_client=fake_redis, **kw),
        ),
        patch(
            "app.services.llm_service.GuestSessionService",
            lambda redis_client=None, **kw: __import__(
                "app.services.redis_service", fromlist=["GuestSessionService"]
            ).GuestSessionService(redis_client=fake_redis, **kw),
        ),
    ):
        r1 = await supervisor.run_turn(
            VisionTurnInput(
                session_id=sid,
                payload=ChatMessageRequest(
                    message="Je veux soumettre ma préinscription IIT GLID"
                ),
                is_authenticated=True,
                actor_role="student",
                account_id=acc_id,
                candidate_id=cand_id,
                candidate_status="AUTHENTICATED",
            ),
            db=fake_db,  # type: ignore[arg-type]
            redis_client=fake_redis,  # type: ignore[arg-type]
        )
        assert r1.response.sub_agent == "1.6_Registrar"
        assert "confirmer" in r1.response.reply.lower()
        assert prof.facts.get("registrar_journey", {}).get("awaiting_confirmation") is True

        # Turn 2: confirmation reloaded from persisted CandidateProfile.facts
        r2 = await supervisor.run_turn(
            VisionTurnInput(
                session_id=sid,
                payload=ChatMessageRequest(message="Oui, je confirme"),
                is_authenticated=True,
                actor_role="student",
                account_id=acc_id,
                candidate_id=cand_id,
                candidate_status="AUTHENTICATED",
            ),
            db=fake_db,  # type: ignore[arg-type]
            redis_client=fake_redis,  # type: ignore[arg-type]
        )
        assert r2.response.sub_agent == "1.6_Registrar"
        assert r2.response.candidate_status == "PREINSCRIBED"
