"""Multi-turn unit & integration tests for SA-74 conversational orientation journey (Steps 1–4)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.rate_limit import clear_rate_limit_store_for_tests
from app.main import app
from app.models.catalog import Program, ProgramPrerequisite
from app.models.users import Candidate, CandidateProfile, DeclaredGrade
from app.schemas.agent import FORBIDDEN_AGENT_STATUSES, VisionTurnInput
from app.schemas.chat import ChatMessageRequest
from app.services.orientation_journey_service import (
    OrientationDialogueManager,
    advance_orientation_journey,
    build_profile_state,
    build_slot_filling_prompt,
    extract_profile_facts_from_message,
    is_explicit_program_comparison,
)
from app.services.redis_service import GuestSessionService, HotConversationService
from app.services.vision_supervisor import VisionSupervisor
from tests.test_eligibility_service import InMemoryEligibilitySession


class _InMemoryRedis:
    """Minimal async Redis double supporting HotConversationService & GuestSessionService."""

    def __init__(self) -> None:
        self.lists: dict[str, list[str]] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.ttls: dict[str, int] = {}

    def pipeline(self, transaction: bool = True) -> Any:
        parent = self

        class _Pipe:
            def __init__(self) -> None:
                self._ops: list[Any] = []

            async def __aenter__(self) -> _Pipe:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            def lpush(self, key: str, value: str) -> None:
                self._ops.append(("lpush", key, value))

            def ltrim(self, key: str, start: int, end: int) -> None:
                self._ops.append(("ltrim", key, start, end))

            def hset(self, key: str, mapping: dict[str, str]) -> None:
                self._ops.append(("hset", key, dict(mapping)))

            def expire(self, key: str, ttl: int) -> None:
                self._ops.append(("expire", key, ttl))

            async def execute(self) -> list[Any]:
                results: list[Any] = []
                for op in self._ops:
                    kind = op[0]
                    if kind == "lpush":
                        _, key, value = op
                        parent.lists.setdefault(key, []).insert(0, value)
                        results.append(len(parent.lists[key]))
                    elif kind == "ltrim":
                        _, key, start, end = op
                        parent.lists[key] = parent.lists.get(key, [])[start : end + 1]
                        results.append(True)
                    elif kind == "hset":
                        _, key, mapping = op
                        parent.hashes.setdefault(key, {}).update(mapping)
                        results.append(len(mapping))
                    elif kind == "expire":
                        _, key, ttl = op
                        parent.ttls[key] = ttl
                        results.append(True)
                return results

        return _Pipe()

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        return list(self.lists.get(key, [])[start : end + 1])

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def hget(self, key: str, field: str) -> str | None:
        return self.hashes.get(key, {}).get(field)

    async def expire(self, key: str, ttl: int) -> bool:
        if key in self.lists or key in self.hashes:
            self.ttls[key] = ttl
            return True
        return False

    async def delete(self, key: str) -> int:
        existed = (key in self.lists) or (key in self.hashes)
        self.lists.pop(key, None)
        self.hashes.pop(key, None)
        return 1 if existed else 0


class InMemoryJourneySession(InMemoryEligibilitySession):
    """Extends InMemoryEligibilitySession with db.get/add/commit/rollback for Candidate rows."""

    def __init__(
        self,
        *,
        programs: list[Program] | None = None,
        prereqs: list[ProgramPrerequisite] | None = None,
        candidates: list[Candidate] | None = None,
        profiles: list[CandidateProfile] | None = None,
        grades: list[DeclaredGrade] | None = None,
    ) -> None:
        super().__init__(
            programs=programs,
            prereqs=prereqs,
            candidates=candidates,
            profiles=profiles,
            grades=grades,
        )
        self.commit_count = 0
        self.rollback_count = 0

    async def get(self, model: type[Any], pk: Any) -> Any:
        if model is Candidate:
            return next((c for c in self.candidates if c.id == pk), None)
        if model is CandidateProfile:
            return next((p for p in self.profiles if p.candidate_id == pk), None)
        return None

    def add(self, obj: Any) -> None:
        if isinstance(obj, CandidateProfile):
            self.profiles.append(obj)
        elif isinstance(obj, Candidate):
            self.candidates.append(obj)

    async def commit(self) -> None:
        self.commit_count += 1

    async def rollback(self) -> None:
        self.rollback_count += 1


@pytest.fixture(autouse=True)
def _clear_rate_limits():
    clear_rate_limit_store_for_tests()
    yield
    clear_rate_limit_store_for_tests()


# ---------------------------------------------------------------------------
# 1. Multilingual Fact Extraction, Completeness & Guard Tests
# ---------------------------------------------------------------------------


def test_extract_profile_facts_multilingual_fr_ar_derja_arabizi() -> None:
    # French full sentence with subject grades, average & interests
    fr_facts, fr_new = extract_profile_facts_from_message(
        "J'ai un Bac Mathématiques avec 15.5/20 de moyenne, 17 en maths et 18 en informatique, "
        "je m'intéresse à l'IA et au développement logiciel à l'IIT."
    )
    assert fr_facts["diploma_type"] == "BAC"
    assert fr_facts["bac_section"] == "MATH"
    assert fr_facts["average"] == 15.5
    assert len(fr_facts["subjects"]) == 2
    assert fr_facts["preferred_school"] == "iit"
    assert "average" in fr_new and "subjects" in fr_new and "interests" in fr_new

    # Modern Standard Arabic
    ar_facts, _ = extract_profile_facts_from_message(
        "لدي بكالوريا رياضيات بمعدل 15.25 وأحب الذكاء الاصطناعي والبرمجة"
    )
    assert ar_facts["diploma_type"] == "BAC"
    assert ar_facts["bac_section"] == "MATH"
    assert ar_facts["average"] == 15.25
    assert ar_facts.get("interests")

    # Tunisian Derja (Arabic script)
    derja_facts, _ = extract_profile_facts_from_message(
        "عندي باك علوم تجريبية بمعدل 13.5 ونحب الداتا والطاقة"
    )
    assert derja_facts["bac_section"] == "SCIENCES_EXP"
    assert derja_facts["average"] == 13.5

    # Arabizi
    arabizi_facts, _ = extract_profile_facts_from_message(
        "3andi bac i9tisad w moyenne 14.5, nheb maliya w a3mal"
    )
    assert arabizi_facts["bac_section"] == "ECONOMIE_GESTION"
    assert arabizi_facts["average"] == 14.5
    assert arabizi_facts.get("interests")


def test_extract_facts_guards_l1_l2_and_program_comparisons() -> None:
    # L2 student must NOT be classified as Bac+3
    l2_facts, _ = extract_profile_facts_from_message("Je suis en L2 informatique.")
    l2_state = build_profile_state(l2_facts)
    assert l2_state.diploma_type == "L2"
    assert l2_state.entry_track == "bac"
    assert "bac_section" in l2_state.missing_required_fields
    assert l2_state.is_ready_for_scoring is False

    # Program comparison query must NOT invent current diploma facts
    cmp_msg = "Compare Prépa vs Licence à l'IIT"
    assert is_explicit_program_comparison(cmp_msg) is True
    cmp_facts, cmp_new = extract_profile_facts_from_message(cmp_msg)
    assert "diploma_type" not in cmp_new
    assert cmp_facts.get("diploma_type") is None

    # Subject-only grade "17/20 en maths" must NOT overwrite general average
    subj_only, _ = extract_profile_facts_from_message("J'ai 17/20 en maths et 18/20 en info.")
    assert subj_only.get("average") is None
    assert len(subj_only["subjects"]) == 2


def test_slot_filling_prompts_match_all_four_registers(monkeypatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "LLM_FORCE_FRENCH_OUTPUT", False)
    empty_profile = build_profile_state({})
    for lang_code, dialect, expected_cue in (
        ("fr", "French", "sans créer de compte"),
        ("ar", "Tunisian_Derja", "دون الحاجة لإنشاء حساب"),
        ("ar-TN", "Tunisian_Derja", "من غير ما تعمل كونت"),
        ("ar-TN-arabizi", "Arabizi", "men ghir ma ta3mel compte"),
    ):
        prompt, awaiting, actions = build_slot_filling_prompt(
            empty_profile,
            lang_code=lang_code,
            dialect=dialect,  # type: ignore[arg-type]
        )
        assert expected_cue in prompt
        assert awaiting == "diploma_type"
        assert len(actions) >= 2


# ---------------------------------------------------------------------------
# 2. Full Multi-Turn VISION Progression (ANONYMOUS -> PROFILING -> ELIGIBLE -> ORIENTED)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multiturn_french_anonymous_visitor_greeting_to_shortlist() -> None:
    """Verify full Steps 1–4 progression without forcing login (Give or Keep)."""
    fake_redis = _InMemoryRedis()
    fake_db = InMemoryJourneySession()
    supervisor = VisionSupervisor()
    sid = f"guest-fr-{uuid.uuid4().hex[:8]}"

    with (
        patch("app.services.llm_service.HotConversationService", HotConversationService),
        patch("app.services.llm_service.GuestSessionService", GuestSessionService),
    ):
        # Turn 1 (Step 1): Initial greeting -> ANONYMOUS
        t1 = await supervisor.run_turn(
            VisionTurnInput(
                payload=ChatMessageRequest(message="Bonjour VISION"),
                session_id=sid,
                is_authenticated=False,
            ),
            redis_client=fake_redis,
            db=fake_db,  # type: ignore[arg-type]
        )
        assert t1.response.sub_agent == "1.1_Listener"
        assert t1.candidate_status == "ANONYMOUS"
        assert t1.response.actionPrompt is None

        # Turn 2 (Step 2): Orientation request with no profile facts -> PROFILING
        t2 = await supervisor.run_turn(
            VisionTurnInput(
                payload=ChatMessageRequest(
                    message="Je veux m'orienter, je ne sais pas quelle filière choisir."
                ),
                session_id=sid,
                is_authenticated=False,
            ),
            redis_client=fake_redis,
            db=fake_db,  # type: ignore[arg-type]
        )
        assert t2.candidate_status == "PROFILING"
        assert t2.response.actionPrompt is None  # Give or Keep: no login prompt yet
        reply_low = t2.response.reply_text.lower()
        assert "diplôme" in reply_low or "bac" in reply_low

        # Turn 3 (Step 2 continued): Student provides Bac section only -> still PROFILING
        t3 = await supervisor.run_turn(
            VisionTurnInput(
                payload=ChatMessageRequest(message="J'ai un Bac Mathématiques."),
                session_id=sid,
                is_authenticated=False,
            ),
            redis_client=fake_redis,
            db=fake_db,  # type: ignore[arg-type]
        )
        assert t3.candidate_status == "PROFILING"
        assert t3.response.actionPrompt is None
        assert "moyenne" in t3.response.reply_text.lower()
        assert "Bac Mathématiques" in t3.response.reply_text

        # Turn 4 (Steps 3 & 4): Student provides average, grades & interests -> ELIGIBLE -> ORIENTED
        t4 = await supervisor.run_turn(
            VisionTurnInput(
                payload=ChatMessageRequest(
                    message=(
                        "Ma moyenne est de 15.5/20, j'ai 17 en maths et 18 en informatique, "
                        "j'adore l'IA et le développement logiciel."
                    )
                ),
                session_id=sid,
                is_authenticated=False,
            ),
            redis_client=fake_redis,
            db=fake_db,  # type: ignore[arg-type]
        )
        assert t4.candidate_status == "ORIENTED"
        assert t4.response.sub_agent == "1.5_Advisor"
        assert t4.response.actionPrompt == "CONFIRM_SHORTLIST"
        assert t4.response.actor_stage == "VISITOR"
        assert len(t4.response.citations) >= 2
        assert "IIT-ING-GLID" in t4.response.reply_text or "IIT-ING-DSIA" in t4.response.reply_text
        assert "NAU Responsable" in t4.response.reply_text
        assert t4.candidate_status not in FORBIDDEN_AGENT_STATUSES
        tool_names = [tc.tool_name for tc in t4.tool_calls if tc.status == "EXECUTED"]
        assert "evaluate_eligibility_tool" in tool_names
        assert "compute_compatibility_score_tool" in tool_names

        # Verify persisted Redis guest session captured complete journey & status_history
        guest_svc = GuestSessionService(redis_client=fake_redis)  # type: ignore[arg-type]
        saved = await guest_svc.get_session(sid)
        assert saved is not None
        assert saved["step"] == "ORIENTED"
        journey_meta = saved["declared_facts"]["orientation_journey"]
        assert journey_meta["status_history"] == ["ANONYMOUS", "PROFILING", "ELIGIBLE", "ORIENTED"]
        assert 2 <= len(journey_meta["shortlist"]) <= 3


@pytest.mark.asyncio
async def test_multiturn_arabizi_and_derja_orientation_journeys() -> None:
    """Verify Arabizi & Derja multi-turn slot-filling (including standalone numeric replies)."""
    fake_redis = _InMemoryRedis()
    fake_db = InMemoryJourneySession()
    supervisor = VisionSupervisor()

    with (
        patch("app.services.llm_service.HotConversationService", HotConversationService),
        patch("app.services.llm_service.GuestSessionService", GuestSessionService),
    ):
        # 1. Arabizi Business/Finance journey
        sid_ab = f"guest-ab-{uuid.uuid4().hex[:8]}"
        ab1 = await supervisor.run_turn(
            VisionTurnInput(
                payload=ChatMessageRequest(message="manich 3aref chnowa na9ra"),
                session_id=sid_ab,
                is_authenticated=False,
            ),
            redis_client=fake_redis,
            db=fake_db,  # type: ignore[arg-type]
        )
        assert ab1.candidate_status == "PROFILING"
        assert ab1.response.detected_language == "ar-TN-arabizi"

        ab2 = await supervisor.run_turn(
            VisionTurnInput(
                payload=ChatMessageRequest(message="3andi bac i9tisad"),
                session_id=sid_ab,
                is_authenticated=False,
            ),
            redis_client=fake_redis,
            db=fake_db,  # type: ignore[arg-type]
        )
        assert ab2.candidate_status == "PROFILING"
        assert ab2.response.needs_reformulation is False

        ab3 = await supervisor.run_turn(
            VisionTurnInput(
                payload=ChatMessageRequest(message="moyenne 14.5 w nheb maliya w a3mal"),
                session_id=sid_ab,
                is_authenticated=False,
            ),
            redis_client=fake_redis,
            db=fake_db,  # type: ignore[arg-type]
        )
        assert ab3.candidate_status == "ORIENTED"
        assert "ISB-LIC-FINANCE" in ab3.response.reply_text
        assert "ISB-LIC-BUSINESS" in ab3.response.reply_text

        # 2. Tunisian Derja (Arabic script) with concise slot replies ("باك رياضيات" -> "15.5")
        sid_tn = f"guest-tn-{uuid.uuid4().hex[:8]}"
        tn1 = await supervisor.run_turn(
            VisionTurnInput(
                payload=ChatMessageRequest(message="ما نعرفش شنوة نقرا"),
                session_id=sid_tn,
                is_authenticated=False,
            ),
            redis_client=fake_redis,
            db=fake_db,  # type: ignore[arg-type]
        )
        assert tn1.candidate_status == "PROFILING"
        assert tn1.response.detected_language == "ar-TN"

        tn2 = await supervisor.run_turn(
            VisionTurnInput(
                payload=ChatMessageRequest(message="باك رياضيات"),
                session_id=sid_tn,
                is_authenticated=False,
            ),
            redis_client=fake_redis,
            db=fake_db,  # type: ignore[arg-type]
        )
        assert tn2.candidate_status == "PROFILING"
        assert tn2.response.needs_reformulation is False

        tn3 = await supervisor.run_turn(
            VisionTurnInput(
                payload=ChatMessageRequest(message="15.5"),
                session_id=sid_tn,
                is_authenticated=False,
            ),
            redis_client=fake_redis,
            db=fake_db,  # type: ignore[arg-type]
        )
        assert tn3.candidate_status == "ORIENTED"
        assert len(tn3.response.citations) >= 2


@pytest.mark.asyncio
async def test_multiturn_ineligible_progression_never_emits_rejected() -> None:
    """Low average transitions PROFILING -> INELIGIBLE with cited reasons and HITL notice."""
    fake_db = InMemoryJourneySession()
    turn1 = await advance_orientation_journey(
        fake_db,  # type: ignore[arg-type]
        message="Je veux vérifier mon éligibilité.",
        existing_facts={},
        current_status="ANONYMOUS",
        lang_code="fr",
        dialect="French",
        is_authenticated=False,
    )
    assert turn1.next_status == "PROFILING"

    turn2 = await advance_orientation_journey(
        fake_db,  # type: ignore[arg-type]
        message="J'ai un Bac Mathématiques avec 8.5/20 de moyenne.",
        existing_facts=turn1.updated_declared_facts,
        current_status=turn1.next_status,
        lang_code="fr",
        dialect="French",
        is_authenticated=False,
    )
    assert turn2.next_status == "INELIGIBLE"
    assert turn2.intermediate_eligibility_status == "INELIGIBLE"
    assert turn2.next_status not in FORBIDDEN_AGENT_STATUSES
    assert turn2.profile.status_history == ["ANONYMOUS", "PROFILING", "INELIGIBLE"]
    assert turn2.profile.shortlist == []
    assert len(turn2.citations) >= 1
    assert "NAU Responsable" in turn2.reply_text


@pytest.mark.asyncio
async def test_authenticated_candidate_persists_to_postgres_without_regression() -> None:
    """Authenticated journey updates CandidateProfile & Candidate.status without regressing."""
    cand_id = uuid.uuid4()
    cand = Candidate(
        id=cand_id,
        candidate_number="NAU-2026-SA74",
        email="etudiant.sa74@test.tn",
        status="AUTHENTICATED",
        school_target=None,
        owner="JARVIS",
    )
    prof = CandidateProfile(
        candidate_id=cand_id,
        facts={},
        summary="",
    )
    fake_db = InMemoryJourneySession(candidates=[cand], profiles=[prof])
    manager = OrientationDialogueManager()

    # Turn 1: Bac+3 without average -> PROFILING persisted to PostgreSQL
    r1 = await manager.process_turn(
        fake_db,  # type: ignore[arg-type]
        session_id=str(cand_id),
        message="J'ai une Licence Informatique.",
        is_authenticated=True,
        candidate_id=str(cand_id),
    )
    assert r1.next_status == "PROFILING"
    assert cand.status == "PROFILING"
    assert prof.current_education_level == "BAC+3"

    # Turn 2: Average + interests -> ELIGIBLE -> ORIENTED persisted to PostgreSQL
    r2 = await manager.process_turn(
        fake_db,  # type: ignore[arg-type]
        session_id=str(cand_id),
        message="Ma moyenne est de 13.5 et j'aime l'IA et le logiciel.",
        is_authenticated=True,
        candidate_id=str(cand_id),
    )
    assert r2.next_status == "ORIENTED"
    assert cand.status == "ORIENTED"
    assert prof.declared_overall_avg == Decimal("13.50")
    assert len(prof.facts["orientation_journey"]["shortlist"]) >= 2

    # Turn 3: If candidate already reached PREINSCRIBED, re-evaluating MUST NOT regress status
    cand.status = "PREINSCRIBED"
    cand.updated_at = datetime.now(UTC)
    r3 = await manager.process_turn(
        fake_db,  # type: ignore[arg-type]
        session_id=str(cand_id),
        message="J'ai 14.0 de moyenne finalement.",
        is_authenticated=True,
        candidate_id=str(cand_id),
    )
    assert r3.next_status == "PREINSCRIBED"
    assert cand.status == "PREINSCRIBED"


def test_http_chat_message_multiturn_anonymous_orientation_give_or_keep() -> None:
    """POST /api/v1/chat/message drives multi-turn anonymous orientation via X-Session-ID."""
    fake_redis = _InMemoryRedis()
    fake_db = InMemoryJourneySession()
    sid = f"http-guest-{uuid.uuid4().hex[:8]}"

    async def _override_db():
        yield fake_db

    app.dependency_overrides[get_db] = _override_db
    try:
        with (
            patch(
                "app.services.llm_service.HotConversationService",
                lambda redis_client=None, **kw: HotConversationService(
                    redis_client=fake_redis, **kw  # type: ignore[arg-type]
                ),
            ),
            patch(
                "app.services.llm_service.GuestSessionService",
                lambda redis_client=None, **kw: GuestSessionService(
                    redis_client=fake_redis, **kw  # type: ignore[arg-type]
                ),
            ),
            TestClient(app) as client,
        ):
            r1 = client.post(
                "/api/v1/chat/message",
                headers={"X-Session-ID": sid},
                json={"message": "Je veux m'orienter pour mes études."},
            )
            assert r1.status_code == 200, r1.text
            b1 = r1.json()
            assert b1["candidate_status"] == "PROFILING"
            assert b1["actor_stage"] == "VISITOR"
            assert b1["actionPrompt"] is None

            r2 = client.post(
                "/api/v1/chat/message",
                headers={"X-Session-ID": sid},
                json={
                    "message": (
                        "Bac Sciences Expérimentales, moyenne 13.5, "
                        "j'aime l'énergie et la data."
                    )
                },
            )
            assert r2.status_code == 200, r2.text
            b2 = r2.json()
            assert b2["candidate_status"] == "ORIENTED"
            assert b2["actor_stage"] == "VISITOR"
            assert b2["sub_agent"] == "1.5_Advisor"
            assert b2["actionPrompt"] == "CONFIRM_SHORTLIST"
            assert len(b2["citations"]) >= 2
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_factual_policy_query_does_not_mutate_orientation_journey_state() -> None:
    """Pure factual academic policy queries must not inject awaiting_slot / orientation_journey."""
    fake_redis = _InMemoryRedis()
    fake_db = InMemoryJourneySession()
    sid = f"policy-anon-{uuid.uuid4().hex[:8]}"
    supervisor = VisionSupervisor()

    with (
        patch(
            "app.services.llm_service.HotConversationService",
            lambda redis_client=None, **kw: HotConversationService(
                redis_client=fake_redis, **kw  # type: ignore[arg-type]
            ),
        ),
        patch(
            "app.services.llm_service.GuestSessionService",
            lambda redis_client=None, **kw: GuestSessionService(
                redis_client=fake_redis, **kw  # type: ignore[arg-type]
            ),
        ),
    ):
        res = await supervisor.run_turn(
            VisionTurnInput(
                session_id=sid,
                payload=ChatMessageRequest(
                    message="Quelle est la moyenne minimale exigée pour la passerelle Bac+3 ?"
                ),
            ),
            db=fake_db,  # type: ignore[arg-type]
            redis_client=fake_redis,  # type: ignore[arg-type]
        )

    assert res.response.actionPrompt is None
    guest_state = await GuestSessionService(redis_client=fake_redis).get_session(sid)  # type: ignore[arg-type]
    if guest_state:
        assert not (guest_state.get("declared_facts") or {}).get("orientation_journey")


@pytest.mark.asyncio
async def test_vision_supervisor_lazily_creates_missing_candidate_profile() -> None:
    """_node_persist_memory creates CandidateProfile if an authenticated Candidate lacks one."""
    fake_redis = _InMemoryRedis()
    cand_id = uuid.uuid4()
    cand = Candidate(
        id=cand_id,
        candidate_number="NAU-2026-LAZY",
        email="lazy.profile@test.tn",
        status="AUTHENTICATED",
        school_target=None,
        owner="JARVIS",
    )
    fake_db = InMemoryJourneySession(candidates=[cand], profiles=[])
    assert fake_db.profiles == []
    supervisor = VisionSupervisor()

    with (
        patch(
            "app.services.llm_service.HotConversationService",
            lambda redis_client=None, **kw: HotConversationService(
                redis_client=fake_redis, **kw  # type: ignore[arg-type]
            ),
        ),
        patch(
            "app.services.llm_service.GuestSessionService",
            lambda redis_client=None, **kw: GuestSessionService(
                redis_client=fake_redis, **kw  # type: ignore[arg-type]
            ),
        ),
    ):
        res = await supervisor.run_turn(
            VisionTurnInput(
                session_id=f"auth-{cand_id}",
                payload=ChatMessageRequest(
                    message="Je veux m'orienter, j'ai une Licence Informatique."
                ),
                is_authenticated=True,
                actor_role="student",
                candidate_id=str(cand_id),
                candidate_status="AUTHENTICATED",
            ),
            db=fake_db,  # type: ignore[arg-type]
            redis_client=fake_redis,  # type: ignore[arg-type]
        )

    assert res.response.candidate_status == "PROFILING"
    assert cand.status == "PROFILING"
    assert len(fake_db.profiles) == 1
    created_profile = fake_db.profiles[0]
    assert created_profile.candidate_id == cand_id
    assert created_profile.current_education_level == "BAC+3"
    assert created_profile.facts.get("orientation_journey", {}).get("stage") == "PROFILING"
