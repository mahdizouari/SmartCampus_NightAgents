"""Unit & live PostgreSQL integration tests for SA-73 Catalog Agent Tools (GitHub #74).

Covers:
1. All 4 PostgreSQL catalog tool wrappers (`list_school_programs_tool`,
   `get_program_details_tool`, `compare_programs_tool`,
   `get_program_prerequisites_and_fees_tool`) with fuzzy/alias resolution,
   not-found/offline-DB resilience, anti-hallucination notes, and mandatory
   official source attribution (`Catalogue PostgreSQL NAU — ...`).
2. Automatic catalog tool selection and structured PostgreSQL context injection
   into VISION (`1.2_Librarian` & `1.5_Advisor`) across all 4 registers
   (`fr`, `ar`, `ar-TN`, `ar-TN-arabizi`), including `Prépa vs Licence` and
   `GLID vs SDIA` comparisons.
3. Live seeded PostgreSQL 16 integration tests against real `core.program*`
   and `core.admission_campaign` rows (cleanly skipping only when PostgreSQL
   is unreachable in offline CI).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.schemas.agent import ToolExecutionContext, VisionTurnInput
from app.schemas.catalog import (
    ProgramCompareItem,
    PublicCampaignItem,
    PublicFeeItem,
    PublicPrerequisiteItem,
    PublicProgramDetail,
    PublicProgramSummary,
)
from app.schemas.chat import ChatMessageRequest, VisionSubAgent
from app.services import agent_tools_service, llm_service
from app.services.agent_tools_service import (
    AgentToolDispatcher,
    reset_default_tool_dispatcher,
)
from app.services.rag_retrieval_service import HybridSearchResponse
from app.services.vision_supervisor import VisionSupervisor, reset_default_vision_supervisor


@pytest.fixture(autouse=True)
def _force_offline_mock(monkeypatch: pytest.MonkeyPatch):
    """Keep unit tests deterministic without external cloud LLM API keys."""
    monkeypatch.setattr(settings, "LLM_API_KEY", "")
    monkeypatch.setattr(settings, "LLM_FALLBACK_TO_MOCK", True)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "mock")
    monkeypatch.setattr(settings, "AGENT_LLM_TOOL_CALLING_ENABLED", False)
    reset_default_tool_dispatcher()
    reset_default_vision_supervisor()
    yield
    reset_default_tool_dispatcher()
    reset_default_vision_supervisor()


class _FakeAsyncSession(AsyncSession):
    """Lightweight AsyncSession subclass for offline DB-backed tool tests."""

    def __init__(self) -> None:
        self.execute = AsyncMock()
        self.scalar = AsyncMock()
        self.get = AsyncMock()
        self.add = MagicMock()
        self.flush = AsyncMock()
        self.commit = AsyncMock()
        self.rollback = AsyncMock()


def _fake_program(
    *,
    code: str = "IIT-ING-GLID",
    school_code: str = "iit",
    title: str = "Cycle Ingénieur — Génie Logiciel & Informatique Décisionnelle",
    degree_level: str = "cycle_ingenieur",
    degree_title: str = "Ingénieur en Génie Logiciel & Informatique Décisionnelle (GLID)",
    duration_years: int = 3,
    study_modes: list[str] | None = None,
    description: str = "Conception et développement logiciel, architecture applicative et BI.",
    source_document: str = "https://iit.tn/filieres-ingenieur/genie-informatique-2/",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        code=code,
        school_code=school_code,
        title=title,
        degree_level=degree_level,
        degree_title=degree_title,
        duration_years=duration_years,
        study_modes=study_modes or ["PRESENTIEL"],
        description=description,
        is_active=True,
        source_document=source_document,
    )


def _fake_prereq(
    *,
    program_id: Any,
    entry_track: str = "prepa",
    required_diploma: str = "2e année Cycle Préparatoire Scientifique validée",
    min_average: Decimal | None = Decimal("12.00"),
    notes: str = "Admission sur dossier et entretien.",
    source_document: str = "https://iit.tn/admissions/",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        program_id=program_id,
        entry_track=entry_track,
        required_diploma=required_diploma,
        min_average=min_average,
        yaml_rule_key=f"rule_{entry_track}",
        notes=notes,
        source_document=source_document,
    )


def _fake_fee(
    *,
    program_id: Any,
    academic_year: str = "2026-2027",
    tuition_amount: Decimal = Decimal("7800.00"),
    currency: str = "TND",
    payment_schedule: str = "Annuel ou 3 tranches",
    effective_from: date | None = None,
    effective_to: date | None = None,
    source_document: str = "Catalogue PostgreSQL NAU",
) -> SimpleNamespace:
    today = date.today()
    return SimpleNamespace(
        id=uuid4(),
        program_id=program_id,
        academic_year=academic_year,
        tuition_amount=tuition_amount,
        currency=currency,
        payment_schedule=payment_schedule,
        effective_from=effective_from or (today - timedelta(days=30)),
        effective_to=effective_to or (today + timedelta(days=300)),
        source_document=source_document,
    )


def _fake_campaign(
    *,
    school_code: str = "iit",
    program_id: Any = None,
    phase_name: str = "Session Principale 2026-2027",
    academic_year: str = "2026-2027",
    source_document: str = "Catalogue PostgreSQL NAU",
) -> SimpleNamespace:
    now = datetime.now(UTC)
    return SimpleNamespace(
        id=uuid4(),
        school_code=school_code,
        program_id=program_id,
        academic_year=academic_year,
        phase_name=phase_name,
        opens_at=now - timedelta(days=10),
        closes_at=now + timedelta(days=90),
        is_open=True,
        source_document=source_document,
    )


# ---------------------------------------------------------------------------
# 1. Offline Unit Tests — All 4 Catalog Tools & Official Source Attribution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_school_programs_tool_filters_and_source_attribution():
    """`list_school_programs_tool` returns active rows with official NAU attribution."""
    dispatcher = AgentToolDispatcher()
    fake_db = _FakeAsyncSession()
    ctx = ToolExecutionContext(session_id="sess-list", campus_scope="ISB", db=fake_db)

    isb_fin = _fake_program(
        code="ISB-LIC-FINANCE",
        school_code="isb",
        title="Licence Finance & Comptabilité",
        degree_level="licence",
        degree_title="Bachelor en Finance et Comptabilité",
        duration_years=3,
        source_document="TODO(corpus): ISB_catalogue_2026.pdf",
    )

    with patch.object(
        agent_tools_service.catalog_service,
        "list_programs",
        new=AsyncMock(return_value=(1, [isb_fin])),
    ) as mock_list:
        res = await dispatcher.dispatch(
            "1.2_Librarian",
            "list_school_programs_tool",
            {"school_code": "isb", "degree_level": "licence", "search": "Finance"},
            ctx,
        )

    mock_list.assert_awaited_once()
    assert res.ok is True
    assert res.source_attribution == "Catalogue PostgreSQL NAU — ISB"
    assert res.data["source_attribution"] == "Catalogue PostgreSQL NAU — ISB"
    assert res.data["total"] == 1
    assert res.data["programs"][0]["code"] == "ISB-LIC-FINANCE"
    assert res.data["programs"][0]["study_modes"] == ["PRESENTIEL"]
    assert len(res.citations) == 1
    assert "Catalogue PostgreSQL NAU — ISB" in (res.citations[0].source_document or "")
    assert "Catalogue PostgreSQL NAU — ISB" in (res.citations[0].snippet or "")

    # Graceful unavailable DB handling (no crash)
    offline_ctx = ToolExecutionContext(session_id="sess-offline", campus_scope="all", db=None)
    offline_res = await dispatcher.dispatch(
        "1.2_Librarian",
        "list_school_programs_tool",
        {},
        offline_ctx,
    )
    assert offline_res.ok is True
    assert offline_res.data["database_available"] is False
    assert offline_res.data["source_attribution"] == "Catalogue PostgreSQL NAU — IIT/ISB/ISA"


@pytest.mark.asyncio
async def test_get_program_details_tool_alias_resolution_and_not_found():
    """`get_program_details_tool` resolves aliases (GLID/SDIA) and handles 404 gracefully."""
    dispatcher = AgentToolDispatcher()
    fake_db = _FakeAsyncSession()
    ctx = ToolExecutionContext(session_id="sess-det", campus_scope="IIT", db=fake_db)

    dsia = _fake_program(
        code="IIT-ING-DSIA",
        title="Cycle Ingénieur — Data Science & Intelligence Artificielle",
        degree_title="Ingénieur en Data Science & IA (DSIA)",
    )
    prereq = _fake_prereq(program_id=dsia.id, entry_track="prepa")
    fee = _fake_fee(program_id=dsia.id)
    camp = _fake_campaign(school_code="iit", program_id=dsia.id)

    detail_obj = PublicProgramDetail(
        id=dsia.id,
        school_code="iit",
        code=dsia.code,
        title=dsia.title,
        degree_level="cycle_ingenieur",
        degree_title=dsia.degree_title,
        duration_years=3,
        description=dsia.description,
        study_modes=["PRESENTIEL"],
        is_active=True,
        source_document=dsia.source_document,
        prerequisites=[
            PublicPrerequisiteItem(
                id=prereq.id,
                program_id=dsia.id,
                entry_track="prepa",
                required_diploma=prereq.required_diploma,
                min_average=prereq.min_average,
                yaml_rule_key="iit_prepa",
                notes=prereq.notes,
                source_document=prereq.source_document,
            )
        ],
        fees=[
            PublicFeeItem(
                id=fee.id,
                program_id=dsia.id,
                academic_year=fee.academic_year,
                tuition_amount=fee.tuition_amount,
                currency="TND",
                payment_schedule=fee.payment_schedule,
                effective_from=fee.effective_from,
                effective_to=fee.effective_to,
                is_current_valid=True,
                source_document=fee.source_document,
            )
        ],
        active_campaigns=[
            PublicCampaignItem(
                id=camp.id,
                school_code="iit",
                program_id=dsia.id,
                academic_year=camp.academic_year,
                phase_name=camp.phase_name,
                opens_at=camp.opens_at,
                closes_at=camp.closes_at,
                is_open=True,
                source_document=camp.source_document,
            )
        ],
    )

    with patch.object(
        agent_tools_service.catalog_service,
        "get_program_detail",
        new=AsyncMock(return_value=detail_obj),
    ) as mock_det:
        # Pass alias "SDIA" (not canonical code "IIT-ING-DSIA")
        res = await dispatcher.dispatch(
            "1.2_Librarian",
            "get_program_details_tool",
            {"program_identifier": "SDIA"},
            ctx,
        )

    mock_det.assert_awaited_once_with(fake_db, "IIT-ING-DSIA", only_active=True)
    assert res.ok is True
    assert res.data["found"] is True
    assert res.data["program"]["code"] == "IIT-ING-DSIA"
    assert res.data["source_attribution"] == "Catalogue PostgreSQL NAU — IIT"
    assert res.source_attribution == "Catalogue PostgreSQL NAU — IIT"
    assert res.data["active_campaign_count"] == 1
    assert len(res.data["active_campaigns"]) == 1
    # Snippet injected into VISION prompt carries prereqs, fees, campaigns & attribution
    snippet = res.citations[0].snippet or ""
    assert "7800 TND" in snippet
    assert "Prérequis:" in snippet
    assert "Catalogue PostgreSQL NAU — IIT" in snippet

    # Not-found 404 returns structured payload without unhandled exception
    with (
        patch.object(
            agent_tools_service.catalog_service,
            "list_programs",
            new=AsyncMock(return_value=(0, [])),
        ),
        patch.object(
            agent_tools_service.catalog_service,
            "get_program_detail",
            new=AsyncMock(side_effect=HTTPException(status_code=404, detail="Introuvable")),
        ),
    ):
        nf = await dispatcher.dispatch(
            "1.2_Librarian",
            "get_program_details_tool",
            {"program_identifier": "UNKNOWN-TRACK-99"},
            ctx,
        )
    assert nf.ok is True
    assert nf.data["found"] is False
    assert "Catalogue PostgreSQL NAU" in nf.data["source_attribution"]


@pytest.mark.asyncio
async def test_compare_programs_tool_prepa_vs_licence_aliases():
    """`compare_programs_tool` resolves 'Prépa' vs 'Licence' aliases with full attribution."""
    dispatcher = AgentToolDispatcher()
    fake_db = _FakeAsyncSession()
    ctx = ToolExecutionContext(session_id="sess-cmp", campus_scope="IIT", db=fake_db)

    prepa = _fake_program(
        code="IIT-PREPA",
        title="Classes Préparatoires Intégrées",
        degree_level="prepa",
        degree_title="Cycle Préparatoire Scientifique et Technologique",
        duration_years=2,
    )
    lic = _fake_program(
        code="IIT-LIC-INFO",
        title="Licence en Sciences de l'Informatique",
        degree_level="licence",
        degree_title="Licence en Sciences Informatiques",
        duration_years=3,
        study_modes=["PRESENTIEL", "DISTANCIEL"],
    )

    compared_items = [
        ProgramCompareItem(
            program=PublicProgramSummary(
                id=prepa.id,
                school_code="iit",
                code=prepa.code,
                title=prepa.title,
                degree_level="prepa",
                degree_title=prepa.degree_title,
                duration_years=2,
                study_modes=["PRESENTIEL"],
                description=prepa.description,
                is_active=True,
                source_document="https://iit.tn/prepa/",
            ),
            prerequisites=[],
            fees=[],
        ),
        ProgramCompareItem(
            program=PublicProgramSummary(
                id=lic.id,
                school_code="iit",
                code=lic.code,
                title=lic.title,
                degree_level="licence",
                degree_title=lic.degree_title,
                duration_years=3,
                study_modes=["PRESENTIEL", "DISTANCIEL"],
                description=lic.description,
                is_active=True,
                source_document="https://iit.tn/genie-logiciel-systemes-intelligents/",
            ),
            prerequisites=[],
            fees=[],
        ),
    ]

    with patch.object(
        agent_tools_service.catalog_service,
        "compare_programs",
        new=AsyncMock(return_value=compared_items),
    ) as mock_cmp:
        res = await dispatcher.dispatch(
            "1.5_Advisor",
            "compare_programs_tool",
            {"program_codes": ["Prépa", "Licence"]},
            ctx,
        )

    mock_cmp.assert_awaited_once_with(fake_db, ["IIT-PREPA", "IIT-LIC-INFO"])
    assert res.ok is True
    assert res.data["count"] == 2
    assert res.data["missing_codes"] == []
    assert res.data["source_attribution"] == "Catalogue PostgreSQL NAU — IIT"
    assert res.source_attribution == "Catalogue PostgreSQL NAU — IIT"
    assert res.data["programs"][1]["program"]["study_modes"] == ["PRESENTIEL", "DISTANCIEL"]
    assert len(res.citations) == 2
    assert all("Catalogue PostgreSQL NAU — IIT" in (c.snippet or "") for c in res.citations)


@pytest.mark.asyncio
async def test_get_program_prereqs_and_fees_empty_fees_anti_hallucination():
    """`get_program_prerequisites_and_fees_tool` never invents fees when DB has none."""
    dispatcher = AgentToolDispatcher()
    fake_db = _FakeAsyncSession()
    ctx = ToolExecutionContext(session_id="sess-pf", campus_scope="IIT", db=fake_db)

    glid = _fake_program(code="IIT-ING-GLID")
    prereq = _fake_prereq(program_id=glid.id, entry_track="prepa")
    camp = _fake_campaign(school_code="iit", program_id=None)

    with (
        patch.object(
            agent_tools_service.catalog_service,
            "get_program_by_id_or_code",
            new=AsyncMock(return_value=glid),
        ) as mock_get,
        patch.object(
            agent_tools_service.catalog_service,
            "get_program_prerequisites",
            new=AsyncMock(return_value=[prereq]),
        ),
        patch.object(
            agent_tools_service.catalog_service,
            "get_program_fees",
            new=AsyncMock(return_value=[]),
        ),
        patch.object(
            agent_tools_service.catalog_service,
            "list_campaigns",
            new=AsyncMock(return_value=[camp]),
        ),
    ):
        res = await dispatcher.dispatch(
            "1.2_Librarian",
            "get_program_prerequisites_and_fees_tool",
            {"program_identifier": "GLID", "entry_track": "prepa"},
            ctx,
        )

    mock_get.assert_awaited_once_with(fake_db, "IIT-ING-GLID", only_active=True)
    assert res.ok is True
    assert res.data["found"] is True
    assert res.data["fees"] == []
    assert len(res.data["active_campaigns"]) == 1
    assert "ne pas inventer de montant" in (res.data["note"] or "")
    assert res.data["source_attribution"] == "Catalogue PostgreSQL NAU — IIT"
    assert res.source_attribution == "Catalogue PostgreSQL NAU — IIT"


# ---------------------------------------------------------------------------
# 2. Multilingual VISION Automatic Tool Selection (FR, Fusha, Derja, Arabizi)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sub_agent", "message", "intent", "campus_scope", "expected_tool", "expected_arg_check"),
    [
        # French — Prépa vs Licence comparison
        (
            "1.2_Librarian",
            "Quelle est la différence entre Prépa et Licence à l'IIT ?",
            "INQUIRE_PROGRAMS",
            "IIT",
            "compare_programs_tool",
            lambda args: set(args["program_codes"]) == {"IIT-PREPA", "IIT-LIC-INFO"},
        ),
        # Modern Standard Arabic (Fusha) — ISB program listing
        (
            "1.2_Librarian",
            "ما هي التخصصات المتوفرة في ISB؟",
            "INQUIRE_PROGRAMS",
            "all",
            "list_school_programs_tool",
            lambda args: args["school_code"] == "isb",
        ),
        # Tunisian Derja (Arabic script) — Prépa vs Licence comparison
        (
            "1.2_Librarian",
            "شنوة الفرق بين البريبا والليسونس في IIT؟",
            "INQUIRE_PROGRAMS",
            "IIT",
            "compare_programs_tool",
            lambda args: set(args["program_codes"]) == {"IIT-PREPA", "IIT-LIC-INFO"},
        ),
        # Arabizi — Fees & prerequisites for GLID
        (
            "1.2_Librarian",
            "9adech les frais mte3 GLID fi IIT?",
            "INQUIRE_PROGRAMS",
            "IIT",
            "get_program_prerequisites_and_fees_tool",
            lambda args: args["program_identifier"] == "IIT-ING-GLID",
        ),
        # French — Single specialty details -> get_program_details_tool
        (
            "1.2_Librarian",
            "Parle-moi de la filière SDIA à l'IIT.",
            "INQUIRE_PROGRAMS",
            "IIT",
            "get_program_details_tool",
            lambda args: args["program_identifier"] == "IIT-ING-DSIA",
        ),
        # Tunisian Derja (Arabic script) — IIT program listing (الفيليارات)
        (
            "1.2_Librarian",
            "شنوة الفيليارات متاع الـ IIT؟",
            "INQUIRE_PROGRAMS",
            "IIT",
            "list_school_programs_tool",
            lambda args: args["school_code"] == "iit",
        ),
        # Advisor (1.5_Advisor) — Arabizi comparison GLID walla SDIA
        (
            "1.5_Advisor",
            "N7eb na3ref el far9 bin GLID walla SDIA fi IIT, chnowa tansa7ni?",
            "TRACK_RECOMMENDATION",
            "IIT",
            "compare_programs_tool",
            lambda args: set(args["program_codes"]) == {"IIT-ING-GLID", "IIT-ING-DSIA"},
        ),
    ],
)
def test_multilingual_catalog_tool_selection_all_4_registers(
    sub_agent: VisionSubAgent,
    message: str,
    intent: str,
    campus_scope: str,
    expected_tool: str,
    expected_arg_check: Any,
):
    """VISION selects the right catalog tool across FR, Fusha, Derja, and Arabizi."""
    dispatcher = AgentToolDispatcher()
    ctx = ToolExecutionContext(
        session_id="sess-multi-cat",
        campus_scope=campus_scope,  # type: ignore[arg-type]
        db=_FakeAsyncSession(),
    )
    selected = dispatcher.select_tools_deterministic(
        sub_agent=sub_agent,
        message=message,
        intent=intent,
        campus_scope=campus_scope,  # type: ignore[arg-type]
        context=ctx,
    )
    tool_map = {item.tool_name: item.arguments for item in selected}
    assert expected_tool in tool_map, f"Expected {expected_tool}, got {list(tool_map)}"
    assert expected_arg_check(tool_map[expected_tool])


@pytest.mark.asyncio
async def test_vision_supervisor_injects_postgres_catalog_context_even_when_rag_empty():
    """VISION injects structured PostgreSQL ISB catalog rows into prompt even on RAG NO_MATCH."""
    supervisor = VisionSupervisor(tool_dispatcher=AgentToolDispatcher())
    fake_db = _FakeAsyncSession()

    isb_bus = _fake_program(
        code="ISB-LIC-BUSINESS",
        school_code="isb",
        title="Licence Administration des Affaires",
        degree_level="licence",
        degree_title="Bachelor en Administration des Affaires",
        duration_years=3,
        source_document="TODO(corpus): ISB_catalogue_2026.pdf",
    )
    empty_rag = HybridSearchResponse(
        query="Quelles sont les formations disponibles à l'ISB ?",
        normalized_query="Quelles sont les formations disponibles à l'ISB ?",
        campus_scope="ISB",
        hits=[],
        crag_status="NO_MATCH",
        has_grounding=False,
        total_candidates=0,
        dense_weight=0.55,
        lexical_weight=0.45,
        rrf_k=60,
    )

    captured_messages: list[dict[str, str]] = []
    real_build_messages = llm_service._build_messages

    def _spy_build_messages(*args: Any, **kwargs: Any) -> list[dict[str, str]]:
        msgs = real_build_messages(*args, **kwargs)
        captured_messages.extend(msgs)
        return msgs

    with (
        patch.object(
            agent_tools_service.catalog_service,
            "list_programs",
            new=AsyncMock(return_value=(1, [isb_bus])),
        ),
        patch.object(
            agent_tools_service.rag_retrieval_service,
            "search_knowledge_base",
            new=AsyncMock(return_value=empty_rag),
        ),
        patch.object(llm_service, "_build_messages", side_effect=_spy_build_messages),
    ):
        turn = await supervisor.run_turn(
            VisionTurnInput(
                payload=ChatMessageRequest(
                    message="Quelles sont les formations disponibles à l'ISB ?",
                    campus_scope="ISB",
                ),
                session_id="sess-isb-pg",
            ),
            db=fake_db,
        )

    assert turn.response.sub_agent == "1.2_Librarian"
    assert turn.response.has_grounding is True
    assert turn.response.crag_status == "GROUNDED"
    executed_names = [t.tool_name for t in turn.tool_calls if t.status == "EXECUTED"]
    assert "list_school_programs_tool" in executed_names
    assert any(
        "Catalogue PostgreSQL NAU — ISB" in (c.source_document or "")
        for c in turn.response.citations
    )
    # Verify structured PostgreSQL catalog context was injected into VISION's system prompt
    assert captured_messages
    system_prompt = captured_messages[0]["content"]
    assert "ISB-LIC-BUSINESS" in system_prompt
    assert "Catalogue PostgreSQL NAU — ISB" in system_prompt


@pytest.mark.asyncio
async def test_vision_supervisor_does_not_falsely_ground_mars_parking_on_glid_catalog():
    """Unindexed off-catalog queries (Mars parking + GLID) MUST stay NO_MATCH on RAG miss."""
    supervisor = VisionSupervisor(tool_dispatcher=AgentToolDispatcher())
    fake_db = _FakeAsyncSession()

    glid = _fake_program(code="IIT-ING-GLID")
    prereq = _fake_prereq(program_id=glid.id, entry_track="prepa")
    fee = _fake_fee(program_id=glid.id)
    empty_rag = HybridSearchResponse(
        query="Quel est le tarif du parking souterrain sur Mars pour GLID à l'IIT ?",
        normalized_query="Quel est le tarif du parking souterrain sur Mars pour GLID à l'IIT ?",
        campus_scope="IIT",
        hits=[],
        crag_status="NO_MATCH",
        has_grounding=False,
        total_candidates=0,
        dense_weight=0.55,
        lexical_weight=0.45,
        rrf_k=60,
    )

    with (
        patch.object(
            agent_tools_service.catalog_service,
            "get_program_by_id_or_code",
            new=AsyncMock(return_value=glid),
        ),
        patch.object(
            agent_tools_service.catalog_service,
            "get_program_prerequisites",
            new=AsyncMock(return_value=[prereq]),
        ),
        patch.object(
            agent_tools_service.catalog_service,
            "get_program_fees",
            new=AsyncMock(return_value=[fee]),
        ),
        patch.object(
            agent_tools_service.catalog_service,
            "list_campaigns",
            new=AsyncMock(return_value=[]),
        ),
        patch.object(
            agent_tools_service.rag_retrieval_service,
            "search_knowledge_base",
            new=AsyncMock(return_value=empty_rag),
        ),
    ):
        turn = await supervisor.run_turn(
            VisionTurnInput(
                payload=ChatMessageRequest(
                    message="Quel est le tarif du parking souterrain sur Mars pour GLID à l'IIT ?",
                    campus_scope="IIT",
                ),
                session_id="sess-mars-glid",
            ),
            db=fake_db,
        )

    assert turn.response.crag_status == "NO_MATCH"
    assert turn.response.has_grounding is False
    assert turn.response.provider == "crag_guard"
    assert turn.response.citations == []


@pytest.mark.asyncio
async def test_vision_supervisor_empty_catalog_tool_result_never_injects_synthetic_chunk():
    """Empty / not-found catalog tool results MUST NOT create synthetic chunks or flip NO_MATCH."""
    supervisor = VisionSupervisor(tool_dispatcher=AgentToolDispatcher())
    fake_db = _FakeAsyncSession()

    empty_rag = HybridSearchResponse(
        query="Parle-moi de la filière GLID à l'IIT",
        normalized_query="Parle-moi de la filière GLID à l'IIT",
        campus_scope="IIT",
        hits=[],
        crag_status="NO_MATCH",
        has_grounding=False,
        total_candidates=0,
        dense_weight=0.55,
        lexical_weight=0.45,
        rrf_k=60,
    )

    with (
        patch.object(
            agent_tools_service.catalog_service,
            "get_program_detail",
            new=AsyncMock(side_effect=HTTPException(status_code=404, detail="Introuvable")),
        ),
        patch.object(
            agent_tools_service.rag_retrieval_service,
            "search_knowledge_base",
            new=AsyncMock(return_value=empty_rag),
        ),
    ):
        turn = await supervisor.run_turn(
            VisionTurnInput(
                payload=ChatMessageRequest(
                    message="Parle-moi de la filière GLID à l'IIT",
                    campus_scope="IIT",
                ),
                session_id="sess-empty-cat",
            ),
            db=fake_db,
        )

    assert turn.response.crag_status == "NO_MATCH"
    assert turn.response.has_grounding is False
    assert turn.response.provider == "crag_guard"
    assert turn.response.citations == []


# ---------------------------------------------------------------------------
# 3. Live Seeded PostgreSQL 16 Integration Tests (skips cleanly in offline CI)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_live_postgres_all_four_catalog_tools_and_vision_injection():
    """Verify all 4 catalog tools & VISION against real seeded PostgreSQL 16 rows."""
    try:
        engine = create_async_engine(settings.async_database_url, echo=False)
        async with engine.connect() as conn:
            prog_count = (await conn.execute(text("SELECT count(*) FROM core.program"))).scalar()
    except Exception as exc:
        pytest.skip(f"Live PostgreSQL not available in offline CI ({exc})")

    if not prog_count:
        await engine.dispose()
        pytest.skip("Seeded core.program rows not present in PostgreSQL")

    session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    dispatcher = AgentToolDispatcher()

    try:
        async with session_maker() as db:
            ctx_all = ToolExecutionContext(session_id="live-cat-all", campus_scope="all", db=db)
            ctx_iit = ToolExecutionContext(session_id="live-cat-iit", campus_scope="IIT", db=db)

            # 1. list_school_programs_tool across all schools & per school
            all_progs = await dispatcher.dispatch(
                "1.2_Librarian",
                "list_school_programs_tool",
                {"limit": 30},
                ctx_all,
            )
            assert all_progs.ok is True
            assert all_progs.data["total"] >= 16
            assert all_progs.data["source_attribution"] == "Catalogue PostgreSQL NAU — IIT/ISB/ISA"

            isb_progs = await dispatcher.dispatch(
                "1.2_Librarian",
                "list_school_programs_tool",
                {"school_code": "isb"},
                ctx_all,
            )
            assert isb_progs.ok is True
            assert isb_progs.data["total"] >= 4
            assert isb_progs.data["source_attribution"] == "Catalogue PostgreSQL NAU — ISB"

            # 2. get_program_details_tool with alias ("GLID" and "Génie Civil")
            glid_det = await dispatcher.dispatch(
                "1.2_Librarian",
                "get_program_details_tool",
                {"program_identifier": "GLID"},
                ctx_iit,
            )
            assert glid_det.ok is True
            assert glid_det.data["found"] is True
            assert glid_det.data["program"]["code"] == "IIT-ING-GLID"
            assert glid_det.data["source_attribution"] == "Catalogue PostgreSQL NAU — IIT"
            assert len(glid_det.data["prerequisites"]) >= 1
            assert len(glid_det.data["fees"]) >= 1

            civil_det = await dispatcher.dispatch(
                "1.2_Librarian",
                "get_program_details_tool",
                {"program_identifier": "Génie Civil"},
                ctx_iit,
            )
            assert civil_det.ok is True
            assert civil_det.data["found"] is True
            assert civil_det.data["program"]["code"] == "IIT-ING-CIVIL"

            # 3. compare_programs_tool ("Prépa" vs "Licence" and "GLID" vs "SDIA")
            prepa_vs_lic = await dispatcher.dispatch(
                "1.5_Advisor",
                "compare_programs_tool",
                {"program_codes": ["Prépa", "Licence"]},
                ctx_iit,
            )
            assert prepa_vs_lic.ok is True
            assert prepa_vs_lic.data["count"] == 2
            assert {p["program"]["code"] for p in prepa_vs_lic.data["programs"]} == {
                "IIT-PREPA",
                "IIT-LIC-INFO",
            }
            assert prepa_vs_lic.data["source_attribution"] == "Catalogue PostgreSQL NAU — IIT"

            # 4. get_program_prerequisites_and_fees_tool ("Prépa")
            prepa_pf = await dispatcher.dispatch(
                "1.3_Gatekeeper",
                "get_program_prerequisites_and_fees_tool",
                {"program_identifier": "Prépa"},
                ctx_iit,
            )
            assert prepa_pf.ok is True
            assert prepa_pf.data["found"] is True
            assert prepa_pf.data["program_code"] == "IIT-PREPA"
            assert len(prepa_pf.data["prerequisites"]) >= 1
            assert len(prepa_pf.data["fees"]) >= 1
            assert prepa_pf.data["source_attribution"] == "Catalogue PostgreSQL NAU — IIT"

            # 5. End-to-end VISION turn on live PostgreSQL (Prépa vs Licence)
            supervisor = VisionSupervisor(tool_dispatcher=dispatcher)
            turn = await supervisor.run_turn(
                VisionTurnInput(
                    payload=ChatMessageRequest(
                        message="Compare Prépa vs Licence à l'IIT",
                        campus_scope="IIT",
                    ),
                    session_id="live-vision-cmp",
                ),
                db=db,
            )
            executed = [t for t in turn.tool_calls if t.status == "EXECUTED"]
            assert any(t.tool_name == "compare_programs_tool" for t in executed)
            assert any(
                "Catalogue PostgreSQL NAU — IIT" in (c.source_document or "")
                for c in turn.response.citations
            )
    finally:
        await engine.dispose()


def test_plural_licences_and_student_diploma_route_to_catalog_list_not_single_detail():
    """Plural 'licences' and 'J'ai une licence' queries must route to list_school_programs_tool."""
    dispatcher = AgentToolDispatcher()

    # 1. Plural licences listing at ISB -> list_school_programs_tool(isb, licence)
    ctx_isb = ToolExecutionContext(
        session_id="sess-isb-lic",
        campus_scope="ISB",
        db=_FakeAsyncSession(),
    )
    sel_isb = dispatcher.select_tools_deterministic(
        sub_agent="1.2_Librarian",
        message="Quelles sont les licences disponibles à l'ISB ?",
        intent="INQUIRE_PROGRAMS",
        campus_scope="ISB",
        context=ctx_isb,
    )
    isb_map = {item.tool_name: item.arguments for item in sel_isb}
    assert "list_school_programs_tool" in isb_map
    assert "get_program_details_tool" not in isb_map
    assert isb_map["list_school_programs_tool"]["school_code"] == "isb"
    assert isb_map["list_school_programs_tool"].get("degree_level") == "licence"

    # 2. Student diploma declaration -> list_school_programs_tool(iit, cycle_ingenieur)
    ctx_iit = ToolExecutionContext(
        session_id="sess-iit-dipl",
        campus_scope="IIT",
        db=_FakeAsyncSession(),
    )
    sel_iit = dispatcher.select_tools_deterministic(
        sub_agent="1.2_Librarian",
        message="J'ai une licence, quelles sont les formations d'ingénieur à l'IIT ?",
        intent="INQUIRE_PROGRAMS",
        campus_scope="IIT",
        context=ctx_iit,
    )
    iit_map = {item.tool_name: item.arguments for item in sel_iit}
    assert "list_school_programs_tool" in iit_map
    assert "get_program_details_tool" not in iit_map
    assert iit_map["list_school_programs_tool"]["school_code"] == "iit"
    assert iit_map["list_school_programs_tool"].get("degree_level") == "cycle_ingenieur"


@pytest.mark.asyncio
async def test_db_rollback_called_on_caught_exceptions_in_resolver_and_campaigns():
    """Caught DB errors in resolver and list_campaigns must roll back AsyncSession."""
    fake_db = _FakeAsyncSession()
    fake_db.rollback = AsyncMock()

    with patch.object(
        agent_tools_service.catalog_service,
        "list_programs",
        new=AsyncMock(side_effect=RuntimeError("simulated SQL failure")),
    ):
        resolved = await agent_tools_service._resolve_program_identifier(
            fake_db,
            "Programme Inconnu",
            school_code="iit",
        )
    assert resolved == "PROGRAMME INCONNU"
    assert fake_db.rollback.await_count == 1

    fake_db2 = _FakeAsyncSession()
    fake_db2.rollback = AsyncMock()
    glid = _fake_program(code="IIT-ING-GLID", school_code="iit")

    with (
        patch.object(
            agent_tools_service.catalog_service,
            "get_program_by_id_or_code",
            new=AsyncMock(return_value=glid),
        ),
        patch.object(
            agent_tools_service.catalog_service,
            "get_program_prerequisites",
            new=AsyncMock(return_value=[]),
        ),
        patch.object(
            agent_tools_service.catalog_service,
            "get_program_fees",
            new=AsyncMock(return_value=[]),
        ),
        patch.object(
            agent_tools_service.catalog_service,
            "list_campaigns",
            new=AsyncMock(side_effect=RuntimeError("simulated campaigns failure")),
        ),
    ):
        dispatcher = AgentToolDispatcher()
        ctx = ToolExecutionContext(session_id="sess-rb", campus_scope="IIT", db=fake_db2)
        res = await dispatcher.dispatch(
            "1.2_Librarian",
            "get_program_prerequisites_and_fees_tool",
            {"program_identifier": "IIT-ING-GLID"},
            ctx,
        )
    assert res.ok is True
    assert res.data["found"] is True
    assert fake_db2.rollback.await_count == 1


def test_format_catalog_structured_snippet_preserves_decimal_fee_amounts():
    """Minor polish #1: decimal tuition amounts must not be rounded (SA-97 parity)."""
    prog_summary = agent_tools_service.ProgramSummaryToolItem(
        code="IIT-ING-GLID",
        school_code="iit",
        title="Génie Logiciel et Informatique Décisionnelle",
        degree_level="cycle_ingenieur",
        degree_title="Diplôme National d'Ingénieur",
        duration_years=3,
        study_modes=["presentiel"],
        source_document="iit_glid.md",
    )
    fees = [
        agent_tools_service.FeeToolItem(
            academic_year="2026-2027",
            tuition_amount=4500.50,
            currency="TND",
            payment_schedule="3 tranches",
            is_current_valid=True,
            source_document="iit_glid.md",
        ),
        agent_tools_service.FeeToolItem(
            academic_year="2025-2026",
            tuition_amount=4200.00,
            currency="TND",
            payment_schedule="",
            is_current_valid=False,
            source_document="iit_glid.md",
        ),
    ]
    snippet = agent_tools_service._format_catalog_structured_snippet(prog_summary, fees=fees)
    assert "4500.5 TND" in snippet
    assert "4501" not in snippet
    assert "4200 TND" in snippet


def test_catalog_chunks_ground_query_rejects_unindexed_concept_paired_with_program():
    """Minor polish #2: unindexed concepts ('double diplôme MIT pour GLID') stay NO_MATCH."""
    glid_chunks = [
        {
            "chunk_id": "catalog-prereq-IIT-ING-GLID",
            "snippet": (
                "Génie Logiciel et Informatique Décisionnelle [IIT-ING-GLID] "
                "(IIT, Diplôme National d'Ingénieur, 3 ans). "
                "Source officielle: Catalogue PostgreSQL NAU — IIT."
            ),
        }
    ]
    assert (
        agent_tools_service.catalog_chunks_ground_query(
            "Est-ce que GLID propose un double diplôme avec le MIT ?",
            glid_chunks,
        )
        is False
    )
    assert (
        agent_tools_service.catalog_chunks_ground_query(
            "Quels sont les prérequis et tarifs de GLID à l'IIT ?",
            glid_chunks,
        )
        is True
    )
    # Polite greetings and conversational lead-in verbs MUST NOT trigger false NO_MATCH on ISB/ISA
    isb_chunks = [
        {
            "chunk_id": "catalog-isb-lic-finance",
            "snippet": (
                "Licence Finance & Comptabilité [ISB-LIC-FINANCE] "
                "(ISB, Bachelor en Finance et Comptabilité, 3 ans). "
                "Source officielle: Catalogue PostgreSQL NAU — ISB."
            ),
        }
    ]
    for valid_polite_query in (
        "Bonjour, quelles sont les formations de l'ISB ?",
        "Parle-moi de la licence finance à l'ISB",
        "Bellehi chnowa les formations fi ISB ?",
    ):
        assert (
            agent_tools_service.catalog_chunks_ground_query(valid_polite_query, isb_chunks) is True
        ), f"Unexpected false NO_MATCH on polite catalog query: {valid_polite_query}"
