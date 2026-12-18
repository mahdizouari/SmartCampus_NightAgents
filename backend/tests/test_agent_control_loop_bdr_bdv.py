"""Unit tests for BDR-first SQL routing, regulatory BDV RAG filtering & bounded control loop."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.schemas.agent import ToolExecutionContext
from app.services import agent_tools_service
from app.services.agent_tools_service import (
    AgentControlLoopResult,
    AgentToolDispatcher,
    is_regulatory_policy_query,
    reset_default_action_guard,
    reset_default_tool_dispatcher,
)
from app.services.rag_retrieval_service import (
    REGULATORY_RAG_CATEGORIES,
    HybridSearchHit,
    HybridSearchResponse,
)


class _FakeAsyncSession(AsyncSession):
    def __init__(self) -> None:
        self.execute = AsyncMock()
        self.scalar = AsyncMock()
        self.get = AsyncMock()
        self.add = MagicMock()
        self.flush = AsyncMock()
        self.commit = AsyncMock()
        self.rollback = AsyncMock()


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "mock")
    monkeypatch.setattr(settings, "LLM_FALLBACK_TO_MOCK", True)
    monkeypatch.setattr(settings, "AGENT_LLM_TOOL_CALLING_ENABLED", False)
    reset_default_tool_dispatcher()
    reset_default_action_guard()
    yield
    reset_default_tool_dispatcher()
    reset_default_action_guard()


def _make_fake_program(code: str = "IIT-ING-GLID") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        code=code,
        school_code="iit",
        title="Génie Logiciel et Informatique Décisionnelle (GLID)",
        degree_level="cycle_ingenieur",
        degree_title="Diplôme National d'Ingénieur",
        duration_years=3,
        description="Formation d'ingénieur logiciel.",
        study_modes=["plein_temps"],
        is_active=True,
        source_document="https://iit.tn/formation/glid/",
    )


def _make_fake_prereq(program_id: object) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        program_id=program_id,
        entry_track="licence",
        required_diploma="Licence en Informatique",
        min_average=Decimal("12.00"),
        notes="Admission sur étude de dossier.",
        source_document="https://iit.tn/procedure-et-frais-dinscription/",
    )


def _make_fake_fee(program_id: object) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        program_id=program_id,
        academic_year="2026-2027",
        tuition_amount=Decimal("778.00"),
        currency="TND",
        payment_schedule="Paiement annuel.",
        source_document="https://iit.tn/procedure-et-frais-dinscription/",
    )


def test_bdr_first_routing_skips_rag_for_structured_fee_and_list_queries(
    monkeypatch: pytest.MonkeyPatch,
):
    """When AGENT_BDR_FIRST_ROUTING=True, catalog/fee queries use BDR SQL tools without BDV RAG."""
    monkeypatch.setattr(settings, "AGENT_BDR_FIRST_ROUTING", True)
    monkeypatch.setattr(settings, "RAG_REGULATORY_ONLY", True)
    dispatcher = AgentToolDispatcher()
    ctx = ToolExecutionContext(session_id="sess-bdr", campus_scope="IIT", db=_FakeAsyncSession())

    fee_calls = dispatcher.select_tools_deterministic(
        sub_agent="1.2_Librarian",
        message="9adech les frais mte3 GLID fi IIT ?",
        intent="INQUIRE_PROGRAMS",
        campus_scope="IIT",
        context=ctx,
    )
    assert [c.tool_name for c in fee_calls] == ["get_program_prerequisites_and_fees_tool"]

    list_calls = dispatcher.select_tools_deterministic(
        sub_agent="1.2_Librarian",
        message="Quelles sont les filières disponibles à l'IIT ?",
        intent="INQUIRE_PROGRAMS",
        campus_scope="IIT",
        context=ctx,
    )
    assert [c.tool_name for c in list_calls] == ["list_school_programs_tool"]


def test_regulatory_queries_select_bdv_rag_with_regulatory_only_filter(
    monkeypatch: pytest.MonkeyPatch,
):
    """Policy/regulation queries route to rag_hybrid_search_tool scoped to regulatory docs."""
    monkeypatch.setattr(settings, "AGENT_BDR_FIRST_ROUTING", True)
    monkeypatch.setattr(settings, "RAG_REGULATORY_ONLY", True)
    assert is_regulatory_policy_query("Quel est le règlement intérieur sur les absences ?")
    assert is_regulatory_policy_query("Chniya chrout el min7a w équivalence ?")
    assert not is_regulatory_policy_query("Quel est le prix du cycle ingénieur GLID ?")

    dispatcher = AgentToolDispatcher()
    ctx = ToolExecutionContext(session_id="sess-reg", campus_scope="IIT", db=_FakeAsyncSession())
    calls = dispatcher.select_tools_deterministic(
        sub_agent="1.2_Librarian",
        message="Quel est le règlement intérieur concernant les absences aux examens ?",
        intent="INQUIRE_PROGRAMS",
        campus_scope="IIT",
        context=ctx,
    )
    assert [c.tool_name for c in calls] == ["rag_hybrid_search_tool"]
    assert calls[0].arguments["regulatory_only"] is True


@pytest.mark.asyncio
async def test_rag_hybrid_search_tool_applies_regulatory_categories_in_db_search(
    monkeypatch: pytest.MonkeyPatch,
):
    """When regulatory_only=True or RAG_REGULATORY_ONLY=True, use REGULATORY categories."""
    dispatcher = AgentToolDispatcher()
    ctx = ToolExecutionContext(session_id="sess-bdv", campus_scope="IIT", db=_FakeAsyncSession())

    reg_hit = HybridSearchHit(
        chunk_id=uuid4(),
        document_id=uuid4(),
        version_id=uuid4(),
        document_code="IIT-REGLEMENT-01",
        source_document="https://iit.tn/reglement-interieur/",
        school_code="iit",
        category="reglement",
        section_ref="Absences et Examens",
        page_number=2,
        chunk_index=0,
        snippet="Le règlement intérieur de l'IIT encadre les absences et examens.",
        score=0.88,
        dense_score=0.85,
        lexical_score=0.84,
        rrf_score=0.033,
    )
    reg_res = HybridSearchResponse(
        query="règlement intérieur absences examens",
        normalized_query="reglement interieur absences examens",
        campus_scope="IIT",
        hits=[reg_hit],
        crag_status="GROUNDED",
        has_grounding=True,
        total_candidates=1,
        dense_weight=0.55,
        lexical_weight=0.45,
        rrf_k=60,
    )

    mock_search = AsyncMock(return_value=reg_res)
    monkeypatch.setattr(settings, "RAG_REGULATORY_ONLY", True)
    with patch.object(
        agent_tools_service.rag_retrieval_service,
        "search_knowledge_base",
        new=mock_search,
    ):
        res = await dispatcher.dispatch(
            "1.2_Librarian",
            "rag_hybrid_search_tool",
            {"query": "Quel est le règlement intérieur sur les absences ?", "campus_scope": "IIT"},
            ctx,
        )

    assert res.ok is True
    assert res.data["crag_status"] == "GROUNDED"
    assert mock_search.await_count == 1
    assert mock_search.await_args.kwargs["categories"] == REGULATORY_RAG_CATEGORIES


@pytest.mark.asyncio
async def test_bounded_control_loop_bdr_only_single_iteration_no_bdv(
    monkeypatch: pytest.MonkeyPatch,
):
    """Structured BDR SQL query stops at iteration 1 and never triggers BDV vector RAG."""
    monkeypatch.setattr(settings, "AGENT_BDR_FIRST_ROUTING", True)
    monkeypatch.setattr(settings, "RAG_REGULATORY_ONLY", True)

    dispatcher = AgentToolDispatcher()
    ctx = ToolExecutionContext(session_id="sess-loop-1", campus_scope="IIT", db=_FakeAsyncSession())
    glid = _make_fake_program("IIT-ING-GLID")
    prereq = _make_fake_prereq(glid.id)
    fee = _make_fake_fee(glid.id)

    rag_spy = AsyncMock()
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
            agent_tools_service.rag_retrieval_service,
            "search_knowledge_base",
            new=rag_spy,
        ),
    ):
        loop_res: AgentControlLoopResult = await dispatcher.run_bounded_control_loop(
            sub_agent="1.2_Librarian",
            message="Quel est le prix du programme GLID à l'IIT ?",
            intent="INQUIRE_PROGRAMS",
            campus_scope="IIT",
            context=ctx,
        )

    assert loop_res.iterations_executed == 1
    assert loop_res.data_sources_used == ("BDR_SQL",)
    assert len(loop_res.records) == 1
    assert loop_res.records[0].tool_name == "get_program_prerequisites_and_fees_tool"
    assert rag_spy.await_count == 0


@pytest.mark.asyncio
async def test_bounded_control_loop_falls_back_to_regulatory_bdv_in_iteration_2(
    monkeypatch: pytest.MonkeyPatch,
):
    """When BDR has no structured match, bounded control loop falls back to regulatory BDV RAG."""
    monkeypatch.setattr(settings, "AGENT_BDR_FIRST_ROUTING", True)
    monkeypatch.setattr(settings, "RAG_REGULATORY_ONLY", True)

    dispatcher = AgentToolDispatcher()
    ctx = ToolExecutionContext(session_id="sess-loop-2", campus_scope="IIT", db=_FakeAsyncSession())

    reg_hit = HybridSearchHit(
        chunk_id=uuid4(),
        document_id=uuid4(),
        version_id=uuid4(),
        document_code="IIT-REGLEMENT-02",
        source_document="https://iit.tn/guide-reglement/",
        school_code="iit",
        category="reglement",
        section_ref="Filières",
        page_number=1,
        chunk_index=0,
        snippet="Règles générales d'accès aux filières de l'IIT.",
        score=0.81,
        dense_score=0.79,
        lexical_score=0.80,
        rrf_score=0.031,
    )
    reg_res = HybridSearchResponse(
        query="Quelles sont les filières disponibles à l'IIT ?",
        normalized_query="quelles sont filieres disponibles iit",
        campus_scope="IIT",
        hits=[reg_hit],
        crag_status="GROUNDED",
        has_grounding=True,
        total_candidates=1,
        dense_weight=0.55,
        lexical_weight=0.45,
        rrf_k=60,
    )
    mock_rag = AsyncMock(return_value=reg_res)

    # Iteration 1 tries BDR list_school_programs_tool -> returns (0, []) empty match ->
    # Iteration 2 automatically falls back to rag_hybrid_search_tool(regulatory_only=True).
    with (
        patch.object(
            agent_tools_service.catalog_service,
            "list_programs",
            new=AsyncMock(return_value=(0, [])),
        ),
        patch.object(
            agent_tools_service.rag_retrieval_service,
            "search_knowledge_base",
            new=mock_rag,
        ),
    ):
        loop_res = await dispatcher.run_bounded_control_loop(
            sub_agent="1.2_Librarian",
            message="Quelles sont les filières disponibles à l'IIT ?",
            intent="INQUIRE_PROGRAMS",
            campus_scope="IIT",
            context=ctx,
            max_iterations=2,
        )

    assert loop_res.iterations_executed == 2
    assert "BDV_RAG" in loop_res.data_sources_used
    assert loop_res.crag_status == "GROUNDED"
    assert mock_rag.await_count == 1
    assert mock_rag.await_args.kwargs["categories"] == REGULATORY_RAG_CATEGORIES


@pytest.mark.asyncio
async def test_multi_agent_rbac_isolation_and_hitl_enforcement():
    """Sub-agents stay strictly isolated by role/RBAC and cannot emit admission decisions."""
    dispatcher = AgentToolDispatcher()
    ctx = ToolExecutionContext(
        session_id="sess-rbac",
        campus_scope="IIT",
        actor_role="guest",
        is_authenticated=False,
        db=_FakeAsyncSession(),
    )
    res, rec = await dispatcher.execute_secured(
        "1.2_Librarian",
        "submit_preinscription_tool",
        {"school_code": "iit", "program_id": str(uuid4()), "consent_granted": True},
        ctx,
    )
    assert res.ok is False
    assert rec.status == "BLOCKED_RBAC"
    assert "ADMITTED" not in str(res.data)


@pytest.mark.asyncio
async def test_vision_supervisor_executes_bounded_control_loop_when_bdr_first_enabled(
    monkeypatch: pytest.MonkeyPatch,
):
    """VisionSupervisor wires run_bounded_control_loop() live when AGENT_BDR_FIRST_ROUTING=True."""
    from app.schemas.chat import ChatMessageRequest
    from app.services.vision_supervisor import VisionSupervisor

    monkeypatch.setattr(settings, "AGENT_BDR_FIRST_ROUTING", True)
    monkeypatch.setattr(settings, "RAG_REGULATORY_ONLY", True)

    dispatcher = AgentToolDispatcher()
    supervisor = VisionSupervisor(tool_dispatcher=dispatcher, auto_select_tools=True)
    ctx = ToolExecutionContext(
        session_id="sess-vision-bdr",
        campus_scope="IIT",
        db=_FakeAsyncSession(),
    )
    req_payload = ChatMessageRequest(
        message="Quel est le prix du programme GLID à l'IIT ?",
        campus_scope="IIT",
    )
    state = {
        "user_message": req_payload.message,
        "intent": "INQUIRE_PROGRAMS",
        "declared_facts": {},
        "needs_reformulation": False,
        "input_blocked": False,
    }
    config = {
        "configurable": {
            "tool_context": ctx,
            "tool_dispatcher": dispatcher,
            "request_payload": req_payload,
        }
    }

    glid = _make_fake_program("IIT-ING-GLID")
    prereq = _make_fake_prereq(glid.id)
    fee = _make_fake_fee(glid.id)
    rag_spy = AsyncMock()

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
            agent_tools_service.rag_retrieval_service,
            "search_knowledge_base",
            new=rag_spy,
        ),
    ):
        records, collected_chunks, gate_prompt, rag_meta = await supervisor._run_subagent_tools(
            sub_agent="1.2_Librarian",
            state=state,
            context=ctx,
            config=config,
        )

    assert rag_meta["control_loop_iterations"] == 1
    assert rag_meta["data_sources_used"] == ["BDR_SQL"]
    assert rag_meta["executed"] is False
    assert gate_prompt is None
    assert len(records) == 1
    assert records[0]["tool_name"] == "get_program_prerequisites_and_fees_tool"
    assert len(collected_chunks) >= 1
    assert rag_spy.await_count == 0


def test_corpus_indexer_infers_reglement_and_bourse_categories():
    """Verify corpus indexer assigns reglement and bourse files to regulatory categories."""
    from app.services.corpus_indexer_service import _infer_category_from_filename

    assert _infer_category_from_filename("guide-reglement-interieur.md") == "reglement"
    assert _infer_category_from_filename("bourses.md") == "admission_rules"
    assert _infer_category_from_filename("procedure-et-frais-dinscription.md") == "fees_schedule"


def test_default_bdr_bdv_flags_and_consolidated_isb_aliases():
    """Bonus-S3-2 (#159): verify production flags default True and all ISB aliases resolve."""
    from app.services.agent_tools_service import _extract_program_codes_from_text

    assert settings.AGENT_BDR_FIRST_ROUTING is True
    assert settings.RAG_REGULATORY_ONLY is True

    alias_cases = [
        ("Quels sont les prérequis du MBA à l'ISB ?", ["ISB-MASTER-MGMT"]),
        ("Parle-moi du programme LBA", ["ISB-LIC-BUSINESS"]),
        ("Licence Business Intelligence ISB", ["ISB-LIC-BI"]),
        ("Master of Science in Finance MSF", ["ISB-MASTER-MSF"]),
        ("Mastère finance islamique ISB", ["ISB-MASTER-FIN-ISL"]),
        ("Mastère audit interne ISB", ["ISB-MASTER-AUDIT"]),
        ("Master marketing digital en anglais MMD-EN", ["ISB-MASTER-MMD-EN"]),
        ("Mastère marketing agroalimentaire", ["ISB-MASTER-AGRO"]),
        ("Licence droit des affaires ISB", ["ISB-LIC-DROIT-AFF"]),
        ("Comparer MSF et Licence Finance", ["ISB-MASTER-MSF", "ISB-LIC-FINANCE"]),
    ]
    for query, expected_codes in alias_cases:
        assert _extract_program_codes_from_text(query, school_code="isb") == expected_codes


@pytest.mark.asyncio
async def test_off_catalog_trap_triggers_bdv_fallback_even_with_program_code(
    monkeypatch: pytest.MonkeyPatch,
):
    """Off-catalog concept (Mars parking) + GLID must not terminate on Iteration 1 BDR SQL."""
    monkeypatch.setattr(settings, "AGENT_BDR_FIRST_ROUTING", True)
    monkeypatch.setattr(settings, "RAG_REGULATORY_ONLY", True)

    dispatcher = AgentToolDispatcher()
    fake_db = _FakeAsyncSession()
    ctx = ToolExecutionContext(session_id="sess-mars", campus_scope="IIT", db=fake_db)
    glid = _make_fake_program("IIT-ING-GLID")
    prereq = _make_fake_prereq(glid.id)
    fee = _make_fake_fee(glid.id)
    empty_rag = HybridSearchResponse(
        query="Quel est le tarif du parking souterrain sur Mars pour GLID à l'IIT ?",
        normalized_query="Quel est le tarif du parking souterrain sur Mars pour GLID à l'IIT ?",
        campus_scope="IIT",
        crag_status="NO_MATCH",
        has_grounding=False,
        top_score=0.0,
        dense_weight=0.55,
        lexical_weight=0.45,
        rrf_k=60,
        hits=[],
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
        ) as rag_spy,
    ):
        res = await dispatcher.run_bounded_control_loop(
            sub_agent="1.2_Librarian",
            message="Quel est le tarif du parking souterrain sur Mars pour GLID à l'IIT ?",
            intent="INQUIRE_PROGRAMS",
            campus_scope="IIT",
            context=ctx,
        )

    assert res.iterations_executed == 2
    assert res.crag_status == "NO_MATCH"
    assert rag_spy.await_count == 1


@pytest.mark.asyncio
async def test_regulatory_only_corpus_filtering_and_manifest_classification():
    """Verify official manifests classify ISA reglement & IIT policy docs and filter cleanly."""
    from pathlib import Path

    from app.services.corpus_indexer_service import discover_corpus_entries

    corpus_root = Path(__file__).resolve().parents[1] / "data" / "corpus"
    _, all_entries = discover_corpus_entries(corpus_root)
    by_code = {e["code"]: e for e in all_entries}

    assert by_code["ISA-WEB-GUIDE-REGLEMENT-INTERIEUR"]["doc_type"] == "reglement"
    assert by_code["IIT-WEB-BOURSE"]["doc_type"] == "admission_rules"
    assert by_code["IIT-WEB-PROCEDURE-ET-FRAIS-DINSCRIPTION"]["doc_type"] == "admission_rules"

    reg_entries = [e for e in all_entries if e["doc_type"] in REGULATORY_RAG_CATEGORIES]
    reg_schools = {e["school"] for e in reg_entries}
    assert reg_schools == {"iit", "isb", "isa"}
    assert len(reg_entries) == 11


def test_multilevel_catalog_query_and_arabic_isa_alias():
    """Mixed 'licences et masters' keeps degree_level=None; Arabic ISA resolves ISA-ARCHI-1."""
    from app.services.agent_tools_service import (
        ProgramSummaryToolItem,
        _extract_program_codes_from_text,
        _extract_requested_degree_level,
        _format_catalog_structured_snippet,
    )

    mixed_q = "Quelles sont les licences et masters disponibles à l'ISB ?"
    assert _extract_requested_degree_level(mixed_q) is None
    assert _extract_requested_degree_level("Quelles sont les licences de l'ISB ?") == "licence"
    assert (
        _extract_program_codes_from_text("ما هي رسوم الهندسة المعمارية في ISA؟", school_code="isa")
        == ["ISA-ARCHI-1"]
    )

    summary = ProgramSummaryToolItem(
        code="ISB-MASTER-MGMT",
        school_code="isb",
        title="Master of Business Administration (MBA)",
        degree_level="master",
        degree_title="MBA",
        duration_years=2,
        study_modes=["PRESENTIEL"],
        source_document="https://isb.tn/program-mba/",
    )
    snippet = _format_catalog_structured_snippet(summary, fees=[])
    assert "Aucun tarif publié" in snippet


@pytest.mark.asyncio
async def test_grouped_catalog_citations_when_more_than_six_mixed_programs():
    """list_school_programs_tool emits grouped citations by degree_level when total > 6."""
    fake_programs = [
        SimpleNamespace(
            id=uuid4(),
            code=f"ISB-LIC-{i}",
            school_code="isb",
            title=f"Licence ISB {i}",
            degree_level="licence",
            degree_title=f"Licence ISB {i}",
            duration_years=3,
            study_modes=["PRESENTIEL"],
            source_document="https://isb.tn/",
        )
        for i in range(4)
    ] + [
        SimpleNamespace(
            id=uuid4(),
            code=f"ISB-MASTER-{i}",
            school_code="isb",
            title=f"Master ISB {i}",
            degree_level="master",
            degree_title=f"Master ISB {i}",
            duration_years=2,
            study_modes=["PRESENTIEL"],
            source_document="https://isb.tn/",
        )
        for i in range(4)
    ]
    dispatcher = AgentToolDispatcher()
    fake_db = _FakeAsyncSession()
    ctx = ToolExecutionContext(session_id="sess-grouped", campus_scope="ISB", db=fake_db)

    with patch.object(
        agent_tools_service.catalog_service,
        "list_programs",
        new=AsyncMock(return_value=(len(fake_programs), fake_programs)),
    ):
        res = await dispatcher.dispatch(
            "1.2_Librarian",
            "list_school_programs_tool",
            {"school_code": "isb", "limit": 30},
            ctx,
        )

    assert res.ok is True
    assert len(res.citations) == 2
    combined_snippets = " ".join(c.snippet or "" for c in res.citations)
    assert "ISB-LIC-0" in combined_snippets
    assert "ISB-MASTER-3" in combined_snippets


