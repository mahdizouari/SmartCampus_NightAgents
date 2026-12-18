"""Unit and integration tests for SA-70 Agentic Tool Registry, Selection & Calling (GitHub #66).

All tests are 100% offline / CI-safe (no external cloud API keys required) and verify:
1. Full registry completeness across all 12 canonical VISION sub-agent tools and OpenAI JSON
   Schema export (`to_openai_tools`).
2. Strict VISION <-> JARVIS decoupling AST audit on `agent_tools_service.py`.
3. Strict Pydantic v2 input/output validation and unauthorized-tool / unknown-tool rejection.
4. Execution of all 12 tools: RAG hybrid search, catalog listing/detail/compare/fees,
   deterministic eligibility evaluation, VLM transcript status (with anti-IDOR), compatibility
   scoring, pre-inscription prefill & HITL/INPDP submission, QCM initialization, and read-only
   `core.slot` availability lookup.
5. OpenAI-compatible function calling (`_call_openai_compatible_with_tools` +
   `select_tools_with_llm`) with hallucinated-tool filtering and graceful HTTP error fallback
   to the multilingual deterministic router across French, Fusha, Tunisian Derja, and Arabizi.
6. End-to-end `VisionSupervisor` and `POST /api/v1/chat/message` integration verifying
   structured `tool_calls` traces, single-pass RAG propagation, CRAG `NO_MATCH` refusal,
   Give-or-Keep auth gating, and clean per-turn trace reset.
"""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.deps import create_access_token
from app.schemas.agent import ToolExecutionContext, VisionTurnInput
from app.schemas.catalog import (
    ProgramCompareItem,
    PublicFeeItem,
    PublicPrerequisiteItem,
    PublicProgramDetail,
    PublicProgramSummary,
)
from app.schemas.chat import ChatMessageRequest, VisionSubAgent
from app.schemas.preinscription import PreinscriptionResponse
from app.services import agent_tools_service
from app.services.agent_tools_service import (
    AgentToolDispatcher,
    ListSchoolProgramsInput,
    ListSchoolProgramsOutput,
    _ToolHandlerOutcome,
    get_default_tool_dispatcher,
    reset_default_tool_dispatcher,
)
from app.services.rag_retrieval_service import HybridSearchHit, HybridSearchResponse
from app.services.vision_supervisor import (
    DEFAULT_SUBAGENT_CONFIGS,
    VisionSupervisor,
    reset_default_vision_supervisor,
)


@pytest.fixture(autouse=True)
def _force_offline_mock(monkeypatch: pytest.MonkeyPatch):
    """Keep tests strictly offline and deterministic (zero external cloud calls)."""
    monkeypatch.setattr(settings, "LLM_API_KEY", "")
    monkeypatch.setattr(settings, "LLM_FALLBACK_TO_MOCK", True)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "mock")
    monkeypatch.setattr(settings, "AGENT_LLM_TOOL_CALLING_ENABLED", False)
    reset_default_tool_dispatcher()
    yield
    reset_default_tool_dispatcher()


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


def _make_fake_program(
    *,
    code: str = "IIT-ING-GLID",
    school_code: str = "iit",
    title: str = "Génie Logiciel et Informatique Décisionnelle (GLID)",
    degree_level: str = "cycle_ingenieur",
    degree_title: str = "Diplôme National d'Ingénieur",
    duration_years: int = 3,
    description: str = "Cycle ingénieur en développement logiciel, architectures web et cloud.",
    source_document: str = "https://iit.tn/formations/cycle-ingenieur/genie-logiciel",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        code=code,
        school_code=school_code,
        title=title,
        degree_level=degree_level,
        degree_title=degree_title,
        duration_years=duration_years,
        description=description,
        study_modes=["presentiel"],
        is_active=True,
        source_document=source_document,
    )


def _make_fake_prereq(
    *,
    program_id: Any,
    entry_track: str = "bac",
    required_diploma: str = "Baccalauréat Scientifique (Maths, Sciences Exp, Info, Tech)",
    min_average: Decimal | None = Decimal("12.00"),
    notes: str = "Seuil indicatif à confirmer par le NAU Responsable.",
    source_document: str = "https://iit.tn/admissions/conditions",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        program_id=program_id,
        entry_track=entry_track,
        required_diploma=required_diploma,
        min_average=min_average,
        notes=notes,
        source_document=source_document,
    )


def _make_fake_fee(
    *,
    program_id: Any,
    academic_year: str = "2026-2027",
    tuition_amount: Decimal = Decimal("7500.00"),
    currency: str = "TND",
    payment_schedule: str = "Paiement annuel ou en 3 tranches.",
    source_document: str = "Catalogue PostgreSQL NAU (démo)",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        program_id=program_id,
        academic_year=academic_year,
        tuition_amount=tuition_amount,
        currency=currency,
        payment_schedule=payment_schedule,
        source_document=source_document,
    )


# ---------------------------------------------------------------------------
# 1. Registry Completeness, OpenAI JSON Schemas & VISION/JARVIS Decoupling
# ---------------------------------------------------------------------------


def test_default_dispatcher_registers_all_twelve_canonical_vision_tools():
    """All 12 SC V3 VISION tools are registered and align with DEFAULT_SUBAGENT_CONFIGS."""
    dispatcher = get_default_tool_dispatcher()
    all_specs = dispatcher.list_all_tools()
    registered_names = {spec.name for spec in all_specs}

    expected_names = {
        "rag_hybrid_search_tool",
        "list_school_programs_tool",
        "get_program_details_tool",
        "compare_programs_tool",
        "get_program_prerequisites_and_fees_tool",
        "evaluate_eligibility_tool",
        "get_transcript_extraction_status_tool",
        "compute_compatibility_score_tool",
        "prefill_preinscription_tool",
        "submit_preinscription_tool",
        "start_qcm_session_tool",
        "list_available_slots_tool",
    }
    assert registered_names == expected_names
    assert len(all_specs) == 12

    # Every tool declared in DEFAULT_SUBAGENT_CONFIGS must exist and permit that sub-agent
    for sub_agent, cfg in DEFAULT_SUBAGENT_CONFIGS.items():
        allowed_from_dispatcher = {
            spec.name for spec in dispatcher.list_tools_for_subagent(sub_agent)
        }
        assert set(cfg.allowed_tools).issubset(allowed_from_dispatcher), (
            f"Sub-agent {sub_agent} expects {cfg.allowed_tools}, got {allowed_from_dispatcher}"
        )


def test_to_openai_tools_exports_valid_json_schemas_per_subagent():
    """OpenAI-compatible `tools` payloads contain valid function JSON schemas per sub-agent."""
    dispatcher = AgentToolDispatcher()

    assert dispatcher.to_openai_tools("1.1_Listener") == []

    librarian_tools = dispatcher.to_openai_tools("1.2_Librarian")
    lib_names = {t["function"]["name"] for t in librarian_tools}
    assert lib_names == {
        "rag_hybrid_search_tool",
        "list_school_programs_tool",
        "get_program_details_tool",
        "compare_programs_tool",
        "get_program_prerequisites_and_fees_tool",
    }
    for tool_def in librarian_tools:
        assert tool_def["type"] == "function"
        fn = tool_def["function"]
        assert isinstance(fn["name"], str) and len(fn["name"]) >= 2
        assert isinstance(fn["description"], str) and len(fn["description"]) >= 5
        assert fn["parameters"]["type"] == "object"
        assert "properties" in fn["parameters"]

    # Explicit subset filtering via allowed_names
    filtered = dispatcher.to_openai_tools(
        "1.2_Librarian",
        allowed_names=("rag_hybrid_search_tool",),
    )
    assert [t["function"]["name"] for t in filtered] == ["rag_hybrid_search_tool"]

    registrar_names = {t["function"]["name"] for t in dispatcher.to_openai_tools("1.6_Registrar")}
    assert registrar_names == {
        "prefill_preinscription_tool",
        "submit_preinscription_tool",
        "start_qcm_session_tool",
        "list_available_slots_tool",
    }


def test_agent_tools_service_respects_vision_jarvis_decoupling():
    """Static AST check: `agent_tools_service.py` never imports JARVIS/scheduling/Celery modules."""
    module_path = Path(agent_tools_service.__file__).resolve()
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    forbidden_tokens = ("scheduling_rh", "appointment", "jarvis", "scheduler", "celery")

    imported_names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_names.append(node.module)

    for imp in imported_names:
        lower_imp = imp.lower()
        for token in forbidden_tokens:
            assert token not in lower_imp, (
                f"VISION/JARVIS decoupling violation: '{imp}' imported in {module_path.name}"
            )


# ---------------------------------------------------------------------------
# 2. Strict Pydantic Input / Output Validation & Permission Enforcement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sub_agent", "tool_name", "bad_args", "expected_substr"),
    [
        ("1.2_Librarian", "list_school_programs_tool", {"school_code": "hec"}, "school_code"),
        ("1.2_Librarian", "rag_hybrid_search_tool", {"query": "", "top_k": 5}, "query"),
        ("1.2_Librarian", "rag_hybrid_search_tool", {"query": "IIT", "top_k": 99}, "top_k"),
        ("1.2_Librarian", "compare_programs_tool", {"program_codes": ["IIT-ING-GLID"]}, "program"),
        ("1.3_Gatekeeper", "evaluate_eligibility_tool", {"declared_average": 25.0}, "average"),
        ("1.5_Advisor", "compute_compatibility_score_tool", {"top_n": 12}, "top_n"),
        ("1.6_Registrar", "start_qcm_session_tool", {"question_count": 2}, "question_count"),
        ("1.6_Registrar", "list_available_slots_tool", {"limit": 0}, "limit"),
    ],
)
async def test_dispatcher_rejects_invalid_pydantic_inputs(
    sub_agent: VisionSubAgent,
    tool_name: str,
    bad_args: dict[str, Any],
    expected_substr: str,
):
    """Invalid arguments fail Pydantic v2 validation cleanly without raising."""
    dispatcher = AgentToolDispatcher()
    ctx = ToolExecutionContext(session_id="sess-val", is_authenticated=True, actor_role="student")

    result = await dispatcher.dispatch(sub_agent, tool_name, bad_args, ctx)
    assert result.ok is False
    assert result.error is not None
    assert "Invalid input" in result.error
    assert expected_substr in result.error.lower()


@pytest.mark.asyncio
async def test_dispatcher_rejects_unknown_and_unauthorized_tools():
    """Unknown tools and cross-sub-agent calls are rejected cleanly."""
    dispatcher = AgentToolDispatcher()
    ctx = ToolExecutionContext(session_id="sess-unauth")

    unknown = await dispatcher.dispatch("1.2_Librarian", "non_existent_tool", {}, ctx)
    assert unknown.ok is False
    assert "not registered" in (unknown.error or "")

    cross_agent = await dispatcher.dispatch(
        "1.2_Librarian",
        "submit_preinscription_tool",
        {"school_code": "iit", "program_code": "IIT-ING-GLID"},
        ctx,
    )
    assert cross_agent.ok is False
    assert cross_agent.blocked_reason is not None
    assert "not permitted" in cross_agent.blocked_reason


@pytest.mark.asyncio
async def test_dispatcher_validates_tool_output_schema():
    """Corrupted handler output failing Pydantic output schema returns ok=False cleanly."""
    dispatcher = AgentToolDispatcher(register_defaults=False)

    class _DummyOut(BaseModel):
        total: int

    async def _broken_handler(
        params: ListSchoolProgramsInput,
        ctx: ToolExecutionContext,
    ) -> _ToolHandlerOutcome:
        return _ToolHandlerOutcome(output={"total": "not-an-int"}, citations=[])  # type: ignore[arg-type]

    dispatcher.register_tool(
        name="broken_output_tool",
        description="Test tool returning invalid Pydantic output.",
        allowed_sub_agents=("1.2_Librarian",),
        permission_level="PUBLIC_READ",
        input_model=ListSchoolProgramsInput,
        output_model=ListSchoolProgramsOutput,
        handler=_broken_handler,
    )

    res = await dispatcher.dispatch(
        "1.2_Librarian",
        "broken_output_tool",
        {"school_code": "iit"},
        ToolExecutionContext(session_id="sess-out"),
    )
    assert res.ok is False
    assert "execution error" in (res.error or "").lower()


# ---------------------------------------------------------------------------
# 3. Concrete Tool Execution Tests (All 12 Canonical VISION Tools)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_catalog_tools_list_detail_compare_and_prereqs_fees():
    """All 4 SA-73 catalog tools execute against catalog_service and attach official citations."""
    dispatcher = AgentToolDispatcher()
    fake_db = _FakeAsyncSession()
    ctx = ToolExecutionContext(session_id="sess-cat", campus_scope="IIT", db=fake_db)

    glid = _make_fake_program(code="IIT-ING-GLID", title="Génie Logiciel (GLID)")
    dsia = _make_fake_program(
        code="IIT-ING-DSIA",
        title="Data Science & Intelligence Artificielle (DSIA)",
        description="Formation ingénieur en IA, data science et machine learning.",
    )
    prereq = _make_fake_prereq(program_id=glid.id, entry_track="prepa", min_average=Decimal("12.0"))
    fee = _make_fake_fee(program_id=glid.id, tuition_amount=Decimal("7800.00"))

    with (
        patch.object(
            agent_tools_service.catalog_service,
            "list_programs",
            new=AsyncMock(return_value=(2, [glid, dsia])),
        ),
        patch.object(
            agent_tools_service.catalog_service,
            "get_program_detail",
            new=AsyncMock(
                return_value=PublicProgramDetail(
                    id=glid.id,
                    school_code="iit",
                    code=glid.code,
                    title=glid.title,
                    degree_level="cycle_ingenieur",
                    degree_title=glid.degree_title,
                    duration_years=3,
                    description=glid.description,
                    study_modes=["presentiel"],
                    is_active=True,
                    source_document=glid.source_document,
                    prerequisites=[
                        PublicPrerequisiteItem(
                            id=prereq.id,
                            program_id=glid.id,
                            entry_track="prepa",
                            required_diploma=prereq.required_diploma,
                            min_average=prereq.min_average,
                            yaml_rule_key="iit_prepa_ing",
                            notes=prereq.notes,
                            source_document=prereq.source_document,
                        )
                    ],
                    fees=[
                        PublicFeeItem(
                            id=fee.id,
                            program_id=glid.id,
                            academic_year=fee.academic_year,
                            tuition_amount=fee.tuition_amount,
                            currency="TND",
                            payment_schedule=fee.payment_schedule,
                            effective_from=date(2026, 9, 1),
                            effective_to=date(2027, 8, 31),
                            is_current_valid=True,
                            source_document=fee.source_document,
                        )
                    ],
                    active_campaigns=[],
                )
            ),
        ),
        patch.object(
            agent_tools_service.catalog_service,
            "compare_programs",
            new=AsyncMock(
                return_value=[
                    ProgramCompareItem(
                        program=PublicProgramSummary(
                            id=glid.id,
                            school_code="iit",
                            code=glid.code,
                            title=glid.title,
                            degree_level="cycle_ingenieur",
                            degree_title=glid.degree_title,
                            duration_years=3,
                            study_modes=["presentiel"],
                            description=glid.description,
                            is_active=True,
                            source_document=glid.source_document,
                        ),
                        prerequisites=[],
                        fees=[],
                    ),
                    ProgramCompareItem(
                        program=PublicProgramSummary(
                            id=dsia.id,
                            school_code="iit",
                            code=dsia.code,
                            title=dsia.title,
                            degree_level="cycle_ingenieur",
                            degree_title=dsia.degree_title,
                            duration_years=3,
                            study_modes=["presentiel"],
                            description=dsia.description,
                            is_active=True,
                            source_document=dsia.source_document,
                        ),
                        prerequisites=[],
                        fees=[],
                    ),
                ]
            ),
        ),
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
    ):
        # 1. list_school_programs_tool
        list_res = await dispatcher.dispatch(
            "1.2_Librarian",
            "list_school_programs_tool",
            {"school_code": "iit", "limit": 10},
            ctx,
        )
        assert list_res.ok is True
        assert list_res.data["total"] == 2
        assert [p["code"] for p in list_res.data["programs"]] == ["IIT-ING-GLID", "IIT-ING-DSIA"]
        assert len(list_res.citations) == 2

        # 2. get_program_details_tool
        det_res = await dispatcher.dispatch(
            "1.2_Librarian",
            "get_program_details_tool",
            {"program_identifier": "IIT-ING-GLID"},
            ctx,
        )
        assert det_res.ok is True
        assert det_res.data["found"] is True
        assert det_res.data["program"]["code"] == "IIT-ING-GLID"
        assert det_res.data["fees"][0]["tuition_amount"] == 7800.0
        assert len(det_res.citations) == 1

        # 3. compare_programs_tool (including a missing code)
        cmp_res = await dispatcher.dispatch(
            "1.5_Advisor",
            "compare_programs_tool",
            {"program_codes": ["IIT-ING-GLID", "IIT-ING-DSIA", "IIT-UNKNOWN"]},
            ctx,
        )
        assert cmp_res.ok is True
        assert cmp_res.data["count"] == 2
        assert cmp_res.data["missing_codes"] == ["IIT-UNKNOWN"]
        assert len(cmp_res.citations) == 2

        # 4. get_program_prerequisites_and_fees_tool
        pf_res = await dispatcher.dispatch(
            "1.3_Gatekeeper",
            "get_program_prerequisites_and_fees_tool",
            {"program_identifier": "IIT-ING-GLID", "entry_track": "prepa"},
            ctx,
        )
        assert pf_res.ok is True
        assert pf_res.data["found"] is True
        assert pf_res.data["prerequisites"][0]["min_average"] == 12.0
        assert pf_res.data["fees"][0]["currency"] == "TND"
        assert "NAU Responsable" in (pf_res.data["note"] or "")


@pytest.mark.asyncio
async def test_rag_hybrid_search_tool_grounded_and_mars_no_match():
    """`rag_hybrid_search_tool` returns enriched citations when grounded and NO_MATCH on Mars."""
    dispatcher = AgentToolDispatcher()
    fake_db = MagicMock()
    ctx = ToolExecutionContext(session_id="sess-rag", campus_scope="IIT", db=fake_db)

    grounded_hit = HybridSearchHit(
        chunk_id=uuid4(),
        document_id=uuid4(),
        version_id=uuid4(),
        document_code="IIT-WEB-GLID",
        source_document="https://iit.tn/genie-logiciel",
        school_code="iit",
        category="program",
        section_ref="Cycle Ingénieur GLID",
        page_number=1,
        chunk_index=0,
        snippet="Le cycle ingénieur Génie Logiciel (GLID) à l'IIT forme des ingénieurs logiciels.",
        score=0.84,
        dense_score=0.82,
        lexical_score=0.79,
        rrf_score=0.032,
    )
    grounded_result = HybridSearchResponse(
        query="Parle-moi du cycle ingénieur GLID à l'IIT",
        normalized_query="Parle-moi du cycle ingénieur GLID à l'IIT",
        campus_scope="IIT",
        hits=[grounded_hit],
        crag_status="GROUNDED",
        has_grounding=True,
        total_candidates=1,
        dense_weight=0.55,
        lexical_weight=0.45,
        rrf_k=60,
    )

    with patch.object(
        agent_tools_service.rag_retrieval_service,
        "search_knowledge_base",
        new=AsyncMock(return_value=grounded_result),
    ):
        res = await dispatcher.dispatch(
            "1.2_Librarian",
            "rag_hybrid_search_tool",
            {"query": "Parle-moi du cycle ingénieur GLID à l'IIT", "campus_scope": "IIT"},
            ctx,
        )
    assert res.ok is True
    assert res.data["crag_status"] == "GROUNDED"
    assert res.data["has_grounding"] is True
    assert len(res.data["hits"]) == 1
    assert len(res.citations) == 1
    assert res.citations[0].document_id == str(grounded_hit.document_id)
    assert res.citations[0].school_code == "iit"

    # Out-of-corpus Mars boilerplate hit must be rejected by has_sufficient_concept_grounding
    mars_hit = HybridSearchHit(
        chunk_id=uuid4(),
        document_id=uuid4(),
        version_id=uuid4(),
        document_code="IIT-WEB-HOME",
        source_document="https://iit.tn/accueil",
        school_code="iit",
        category="faq",
        section_ref="Accueil",
        page_number=None,
        chunk_index=0,
        snippet="L'Institut International de Technologie (IIT) à Sfax propose des formations.",
        score=0.55,
        dense_score=0.55,
        lexical_score=0.25,
        rrf_score=0.015,
        matched_terms=["iit"],
    )
    mars_result = HybridSearchResponse(
        query="Quel est le prix du parking pour vaisseaux spatiaux sur Mars à l'IIT ?",
        normalized_query="Quel est le prix du parking pour vaisseaux spatiaux sur Mars à l'IIT ?",
        campus_scope="IIT",
        hits=[mars_hit],
        crag_status="LOW_CONFIDENCE",
        has_grounding=True,
        total_candidates=1,
        dense_weight=0.55,
        lexical_weight=0.45,
        rrf_k=60,
    )
    with patch.object(
        agent_tools_service.rag_retrieval_service,
        "search_knowledge_base",
        new=AsyncMock(return_value=mars_result),
    ):
        mars_res = await dispatcher.dispatch(
            "1.2_Librarian",
            "rag_hybrid_search_tool",
            {
                "query": "Quel est le prix du parking pour vaisseaux spatiaux sur Mars à l'IIT ?",
                "campus_scope": "IIT",
            },
            ctx,
        )
    assert mars_res.ok is True
    assert mars_res.data["crag_status"] == "NO_MATCH"
    assert mars_res.data["has_grounding"] is False
    assert mars_res.data["hits"] == []
    assert mars_res.citations == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("declared_avg", "expected_verdict"),
    [
        (15.5, "ELIGIBLE"),
        (11.4, "BORDERLINE_CONFIRM_RESPONSABLE"),
        (9.2, "INELIGIBLE"),
        (None, "MISSING_PROFILE_INFO"),
    ],
)
async def test_evaluate_eligibility_tool_all_verdicts(
    declared_avg: float | None,
    expected_verdict: str,
):
    """`evaluate_eligibility_tool` deterministically produces all 4 indicative verdicts."""
    dispatcher = AgentToolDispatcher()
    fake_db = _FakeAsyncSession()
    prepa = _make_fake_program(code="IIT-PREPA", title="Cycle Préparatoire Intégré")
    prereq = _make_fake_prereq(program_id=prepa.id, entry_track="bac", min_average=Decimal("12.00"))

    exec_result = MagicMock()
    exec_result.all.return_value = [(prepa, prereq)]
    fake_db.execute.return_value = exec_result

    ctx = ToolExecutionContext(session_id="sess-elig", campus_scope="IIT", db=fake_db)
    res = await dispatcher.dispatch(
        "1.3_Gatekeeper",
        "evaluate_eligibility_tool",
        {
            "entry_track": "bac",
            "declared_average": declared_avg,
            "school_code": "iit",
            "target_program_code": "IIT-PREPA",
        },
        ctx,
    )
    assert res.ok is True
    assert res.data["overall_verdict"] == expected_verdict
    assert res.data["assessments"][0]["program_code"] == "IIT-PREPA"
    assert "NAU Responsable" in res.data["hitl_note"]
    assert len(res.citations) == 1


@pytest.mark.asyncio
async def test_get_transcript_status_tool_low_confidence_and_anti_idor():
    """`1.4_Reader` tool flags low-confidence transcripts and enforces anti-IDOR."""
    dispatcher = AgentToolDispatcher()
    fake_db = _FakeAsyncSession()
    cand_id = str(uuid4())
    other_cand_id = str(uuid4())

    doc_row = SimpleNamespace(
        id=uuid4(),
        type="releve_notes",
        verification_status="PENDING",
        min_confidence=Decimal("0.68"),
        uploaded_at=datetime.now(UTC),
    )
    exec_result = MagicMock()
    exec_result.scalars.return_value.all.return_value = [doc_row]
    fake_db.execute.return_value = exec_result
    fake_db.scalar.return_value = 6

    ctx = ToolExecutionContext(
        session_id=cand_id,
        candidate_id=cand_id,
        is_authenticated=True,
        actor_role="student",
        db=fake_db,
    )
    res = await dispatcher.dispatch(
        "1.4_Reader",
        "get_transcript_extraction_status_tool",
        {"candidate_id": cand_id},
        ctx,
    )
    assert res.ok is True
    assert res.data["has_uploaded_transcript"] is True
    assert res.data["declared_grades_count"] == 6
    assert res.data["needs_confirmation"] is True
    assert res.action_prompt == "UPLOAD_RELEVE"

    # Anti-IDOR: student requesting a different candidate's transcript must be blocked
    idor = await dispatcher.dispatch(
        "1.4_Reader",
        "get_transcript_extraction_status_tool",
        {"candidate_id": other_cand_id},
        ctx,
    )
    assert idor.ok is False
    assert "Anti-IDOR" in (idor.blocked_reason or "")


@pytest.mark.asyncio
async def test_compute_compatibility_score_tool_ranks_matching_tracks():
    """`1.5_Advisor` compatibility tool transparently scores and ranks top tracks without bias."""
    dispatcher = AgentToolDispatcher()
    fake_db = _FakeAsyncSession()

    dsia = _make_fake_program(
        code="IIT-ING-DSIA",
        title="Data Science & Intelligence Artificielle (DSIA)",
        description="Spécialité data science, intelligence artificielle et machine learning.",
    )
    civil = _make_fake_program(
        code="IIT-ING-CIVIL",
        title="Génie Civil",
        description="Structures, bâtiment et travaux publics.",
    )
    prepa = _make_fake_program(
        code="IIT-PREPA",
        title="Classes Préparatoires Intégrées",
        degree_level="prepa",
        description="Deux années préparatoires intensives en mathématiques et physique.",
    )
    indus = _make_fake_program(
        code="IIT-ING-INDUS",
        title="Génie Industriel",
        description="Formation d'ingénieurs en optimisation des processus industriels.",
    )
    prereq_dsia = _make_fake_prereq(
        program_id=dsia.id, entry_track="prepa", min_average=Decimal("12.50")
    )
    prereq_civil = _make_fake_prereq(
        program_id=civil.id, entry_track="prepa", min_average=Decimal("11.50")
    )

    exec_result = MagicMock()
    exec_result.scalars.return_value.all.return_value = [prereq_dsia, prereq_civil]
    fake_db.execute.return_value = exec_result

    ctx = ToolExecutionContext(session_id="sess-adv", campus_scope="IIT", db=fake_db)
    with patch.object(
        agent_tools_service.catalog_service,
        "list_programs",
        new=AsyncMock(return_value=(4, [prepa, indus, civil, dsia])),
    ):
        res = await dispatcher.dispatch(
            "1.5_Advisor",
            "compute_compatibility_score_tool",
            {
                "school_code": "iit",
                "entry_track": "prepa",
                "declared_average": 15.0,
                "interests": ["data_ai"],
                "top_n": 2,
            },
            ctx,
        )

    assert res.ok is True
    assert res.action_prompt == "CONFIRM_SHORTLIST"
    recs = res.data["recommendations"]
    assert len(recs) == 2
    assert recs[0]["program_code"] == "IIT-ING-DSIA"
    assert recs[0]["interest_fit_score"] > recs[1]["interest_fit_score"]
    assert recs[0]["compatibility_score"] > recs[1]["compatibility_score"]
    assert "aucune variable démographique" in res.data["bias_guard_note"]
    assert len(res.citations) == 2


@pytest.mark.asyncio
async def test_registrar_tools_prefill_submit_qcm_and_readonly_slots():
    """All 4 `1.6_Registrar` tools enforce INPDP/HITL locks and query `core.slot` read-only."""
    dispatcher = AgentToolDispatcher()
    fake_db = _FakeAsyncSession()
    cand_id = str(uuid4())
    account_id = str(uuid4())
    ctx = ToolExecutionContext(
        session_id=cand_id,
        candidate_id=cand_id,
        account_id=account_id,
        is_authenticated=True,
        actor_role="student",
        campus_scope="IIT",
        candidate_status="AUTHENTICATED",
        db=fake_db,
    )

    # 1. prefill_preinscription_tool
    fake_db.get.side_effect = [
        SimpleNamespace(status="AUTHENTICATED", school_target="iit"),
        SimpleNamespace(
            current_education_level="prepa",
            current_specialty="Maths-Physique",
            declared_overall_avg=Decimal("14.50"),
        ),
    ]
    fake_db.scalar.return_value = 0
    dsia = _make_fake_program(code="IIT-ING-DSIA", title="Data Science & IA (DSIA)")
    with patch.object(
        agent_tools_service.catalog_service,
        "get_program_by_id_or_code",
        new=AsyncMock(return_value=dsia),
    ):
        prefill = await dispatcher.dispatch(
            "1.6_Registrar",
            "prefill_preinscription_tool",
            {"candidate_id": cand_id, "target_program_code": "IIT-ING-DSIA"},
            ctx,
        )
    assert prefill.ok is True
    assert prefill.data["target_program_code"] == "IIT-ING-DSIA"
    assert prefill.data["ready_for_confirmation"] is False
    assert "official_transcript_upload" in prefill.data["missing_requirements"]
    assert prefill.action_prompt == "UPLOAD_RELEVE"

    # 2. submit_preinscription_tool WITHOUT consent -> blocked until confirmed
    blocked_sub = await dispatcher.dispatch(
        "1.6_Registrar",
        "submit_preinscription_tool",
        {
            "candidate_id": cand_id,
            "school_code": "iit",
            "program_code": "IIT-ING-DSIA",
            "consent_granted": False,
            "confirmed": False,
        },
        ctx,
    )
    assert blocked_sub.ok is True
    assert blocked_sub.data["submitted"] is False
    assert blocked_sub.data["requires_hitl_confirmation"] is True
    assert blocked_sub.data["outbox_event_type"] is None

    # 3. submit_preinscription_tool WITH consent & confirmation -> PREINSCRIBED + outbox handoff
    saved_preinscription = PreinscriptionResponse(
        id=uuid4(),
        candidate_id=UUID(cand_id),
        program_id=dsia.id,
        school_code="iit",
        dossier_id=uuid4(),
        status="PREINSCRIBED",
        submitted_at=datetime.now(UTC),
    )
    with (
        patch.object(
            agent_tools_service.catalog_service,
            "get_program_by_id_or_code",
            new=AsyncMock(return_value=dsia),
        ),
        patch(
            "app.services.preinscription_service.submit_preinscription",
            new=AsyncMock(return_value=saved_preinscription),
        ) as submit_preinscription,
    ):
        ok_sub = await dispatcher.dispatch(
            "1.6_Registrar",
            "submit_preinscription_tool",
            {
                "candidate_id": cand_id,
                "school_code": "iit",
                "program_code": "IIT-ING-DSIA",
                "consent_granted": True,
                "confirmed": True,
            },
            ctx,
        )
    assert ok_sub.ok is True
    assert ok_sub.data["submitted"] is True
    assert ok_sub.data["candidate_status"] == "PREINSCRIBED"
    assert ok_sub.data["preinscription_id"] == str(saved_preinscription.id)
    assert ok_sub.data["outbox_event_type"] == "pre-inscription submitted"
    assert ok_sub.action_prompt == "BOOK_SLOT"
    submit_preinscription.assert_awaited_once()
    fake_db.add.assert_not_called()
    fake_db.flush.assert_not_awaited()

    # 4. submit_preinscription_tool from ANONYMOUS status -> blocked by HITL/transition rules
    anon_ctx = ToolExecutionContext(
        session_id="guest-1",
        is_authenticated=False,
        actor_role="guest",
        candidate_status="ANONYMOUS",
    )
    bad_transition = await dispatcher.dispatch(
        "1.6_Registrar",
        "submit_preinscription_tool",
        {
            "school_code": "iit",
            "program_code": "IIT-ING-DSIA",
            "consent_granted": True,
            "confirmed": True,
        },
        anon_ctx,
    )
    assert bad_transition.ok is False
    assert bad_transition.blocked_reason is not None

    # 5. start_qcm_session_tool
    qcm = await dispatcher.dispatch(
        "1.6_Registrar",
        "start_qcm_session_tool",
        {"candidate_id": cand_id, "school_code": "iit", "program_code": "IIT-ING-DSIA"},
        ctx,
    )
    assert qcm.ok is True
    assert qcm.data["status"] == "READY"
    assert 5 <= qcm.data["question_count"] <= 10
    assert qcm.data["qcm_session_id"].startswith("qcm-")

    # 6. list_available_slots_tool (read-only core.slot)
    slot_id = uuid4()
    start_dt = datetime.now(UTC) + timedelta(days=2)
    end_dt = start_dt + timedelta(minutes=30)
    slot_exec = MagicMock()
    slot_exec.mappings.return_value.all.return_value = [
        {
            "id": slot_id,
            "school_code": "iit",
            "start_time": start_dt,
            "end_time": end_dt,
            "room_or_link": "Salle B12 — IIT Sfax",
            "status": "FREE",
        }
    ]
    fake_db.execute.return_value = slot_exec

    slots = await dispatcher.dispatch(
        "1.6_Registrar",
        "list_available_slots_tool",
        {"school_code": "iit", "limit": 5},
        ctx,
    )
    assert slots.ok is True
    assert slots.data["total_available"] == 1
    assert slots.data["slots"][0]["slot_id"] == str(slot_id)
    assert slots.data["slots"][0]["room_or_link"] == "Salle B12 — IIT Sfax"
    assert slots.action_prompt == "BOOK_SLOT"


# ---------------------------------------------------------------------------
# 4. OpenAI Function Calling & Multilingual Deterministic Router
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openai_compatible_tool_calling_and_hallucinated_tool_filtering(
    monkeypatch: pytest.MonkeyPatch,
):
    """`_call_openai_compatible_with_tools` + `select_tools_with_llm` parse valid tool_calls."""
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai_compatible")
    monkeypatch.setattr(settings, "LLM_API_KEY", "test-key")
    monkeypatch.setattr(settings, "LLM_BASE_URL", "http://mock-llm.local/v1")
    monkeypatch.setattr(settings, "LLM_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setattr(settings, "AGENT_LLM_TOOL_CALLING_ENABLED", True)

    captured_payload: dict[str, Any] = {}

    async def _fake_post(self_client: Any, url: str, headers: dict, json: dict) -> httpx.Response:
        captured_payload["url"] = url
        captured_payload["json"] = json
        return httpx.Response(
            status_code=200,
            json={
                "model": "openai/gpt-oss-120b",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "<think>select compare tool</think>",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "compare_programs_tool",
                                        "arguments": (
                                            '{"program_codes": ["IIT-ING-GLID", "IIT-ING-DSIA"]}'
                                        ),
                                    },
                                },
                                {
                                    "id": "call_hallucinated",
                                    "type": "function",
                                    "function": {
                                        "name": "admit_student_immediately_tool",
                                        "arguments": "{}",
                                    },
                                },
                                {
                                    "id": "call_bad_json",
                                    "type": "function",
                                    "function": {
                                        "name": "rag_hybrid_search_tool",
                                        "arguments": "{invalid json",
                                    },
                                },
                            ],
                        }
                    }
                ],
            },
            request=httpx.Request("POST", url),
        )

    dispatcher = AgentToolDispatcher()
    with patch.object(httpx.AsyncClient, "post", new=_fake_post):
        selected = await dispatcher.select_tools_with_llm(
            sub_agent="1.2_Librarian",
            message="Compare GLID et DSIA à l'IIT",
            intent="INQUIRE_PROGRAMS",
            campus_scope="IIT",
        )

    assert captured_payload["url"] == "http://mock-llm.local/v1/chat/completions"
    assert captured_payload["json"]["tool_choice"] == "auto"
    assert len(captured_payload["json"]["tools"]) == 5
    # Only the valid allowlisted tool with valid JSON arguments survives
    assert len(selected) == 1
    assert selected[0].tool_name == "compare_programs_tool"
    assert selected[0].arguments == {"program_codes": ["IIT-ING-GLID", "IIT-ING-DSIA"]}
    assert selected[0].selection_source == "llm_tool_call"
    assert selected[0].call_id == "call_1"


@pytest.mark.asyncio
async def test_select_tools_with_llm_falls_back_on_http_400(monkeypatch: pytest.MonkeyPatch):
    """When an Ollama model does not support tools (HTTP 400), router falls back cleanly."""
    monkeypatch.setattr(settings, "LLM_PROVIDER", "ollama")
    monkeypatch.setattr(settings, "LLM_BASE_URL", "http://ollama.local/v1")
    monkeypatch.setattr(settings, "LLM_MODEL", "aya-expanse:8b")
    monkeypatch.setattr(settings, "AGENT_LLM_TOOL_CALLING_ENABLED", True)

    async def _fail_400(self_client: Any, url: str, headers: dict, json: dict) -> httpx.Response:
        return httpx.Response(
            status_code=400,
            text='{"error":"registry.ollama.ai/library/aya-expanse:8b does not support tools"}',
            request=httpx.Request("POST", url),
        )

    dispatcher = AgentToolDispatcher()
    ctx = ToolExecutionContext(session_id="sess-fb", campus_scope="IIT", db=_FakeAsyncSession())
    with patch.object(httpx.AsyncClient, "post", new=_fail_400):
        selected_bdr = await dispatcher.select_tools_with_llm(
            sub_agent="1.2_Librarian",
            message="Quelle est la différence entre GLID et DSIA à l'IIT ?",
            intent="INQUIRE_PROGRAMS",
            campus_scope="IIT",
            context=ctx,
        )

    assert "compare_programs_tool" in [s.tool_name for s in selected_bdr]

    monkeypatch.setattr(settings, "AGENT_BDR_FIRST_ROUTING", False)
    with patch.object(httpx.AsyncClient, "post", new=_fail_400):
        selected_legacy = await dispatcher.select_tools_with_llm(
            sub_agent="1.2_Librarian",
            message="Quelle est la différence entre GLID et DSIA à l'IIT ?",
            intent="INQUIRE_PROGRAMS",
            campus_scope="IIT",
            context=ctx,
        )

    tool_names = [s.tool_name for s in selected_legacy]
    assert "compare_programs_tool" in tool_names
    assert "rag_hybrid_search_tool" in tool_names
    assert all(s.selection_source == "deterministic_router" for s in selected_legacy)


@pytest.mark.parametrize(
    ("sub_agent", "message", "intent", "expected_tool"),
    [
        (
            "1.2_Librarian",
            "Quelle est la différence entre GLID et DSIA à l'IIT ?",
            "INQUIRE_PROGRAMS",
            "compare_programs_tool",
        ),
        (
            "1.2_Librarian",
            "9adech les frais mte3 prepa fi IIT ?",
            "INQUIRE_PROGRAMS",
            "get_program_prerequisites_and_fees_tool",
        ),
        (
            "1.2_Librarian",
            "ما هي قائمة التخصصات المتوفرة في IIT؟",
            "INQUIRE_PROGRAMS",
            "list_school_programs_tool",
        ),
        (
            "1.3_Gatekeeper",
            "عندي معدل 15 في الباك رياضيات، نقبل في البريبا IIT؟",
            "CHECK_ELIGIBILITY",
            "evaluate_eligibility_tool",
        ),
        (
            "1.4_Reader",
            "Vérifie l'extraction OCR de mon relevé de notes.",
            "TRANSCRIPT_OCR_EXTRACTION",
            "get_transcript_extraction_status_tool",
        ),
        (
            "1.5_Advisor",
            "Je veux une recommandation en IA et data science à l'IIT avec 14.5/20.",
            "TRACK_RECOMMENDATION",
            "compute_compatibility_score_tool",
        ),
        (
            "1.6_Registrar",
            "وقتاش مواعيد المقابلة المتوفرة في IIT؟",
            "INTERVIEW_SCHEDULING",
            "list_available_slots_tool",
        ),
        (
            "1.6_Registrar",
            "Je veux démarrer le QCM d'orientation pour DSIA.",
            "PREINSCRIPTION",
            "start_qcm_session_tool",
        ),
        (
            "1.6_Registrar",
            "Prépare mon dossier de préinscription pour GLID à l'IIT.",
            "PREINSCRIPTION",
            "prefill_preinscription_tool",
        ),
    ],
)
def test_multilingual_deterministic_tool_selection(
    sub_agent: VisionSubAgent,
    message: str,
    intent: str,
    expected_tool: str,
):
    """Deterministic router selects the right tool across FR, Fusha, Derja & Arabizi."""
    dispatcher = AgentToolDispatcher()
    ctx = ToolExecutionContext(
        session_id="sess-multi",
        candidate_id=str(uuid4()),
        is_authenticated=True,
        actor_role="student",
        campus_scope="IIT",
        db=_FakeAsyncSession(),
    )
    selected = dispatcher.select_tools_deterministic(
        sub_agent=sub_agent,
        message=message,
        intent=intent,
        campus_scope="IIT",
        context=ctx,
    )
    selected_names = [item.tool_name for item in selected]
    assert expected_tool in selected_names

    if expected_tool == "get_program_prerequisites_and_fees_tool":
        pf_call = next(
            i for i in selected if i.tool_name == "get_program_prerequisites_and_fees_tool"
        )
        assert pf_call.arguments["program_identifier"] == "IIT-PREPA"
        assert pf_call.arguments["entry_track"] is None

    if expected_tool == "evaluate_eligibility_tool":
        elig_call = next(i for i in selected if i.tool_name == "evaluate_eligibility_tool")
        assert elig_call.arguments["declared_average"] == 15.0
        assert elig_call.arguments["entry_track"] == "bac"
        assert elig_call.arguments["target_program_code"] == "IIT-PREPA"


# ---------------------------------------------------------------------------
# 5. End-to-End VisionSupervisor & POST /api/v1/chat/message Integration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vision_supervisor_invokes_rag_tool_once_and_attaches_tool_trace():
    """VISION runs `rag_hybrid_search_tool` once, attaches trace, and avoids double RAG."""
    supervisor = VisionSupervisor(tool_dispatcher=AgentToolDispatcher())
    fake_db = MagicMock()

    grounded_hit = HybridSearchHit(
        chunk_id=uuid4(),
        document_id=uuid4(),
        version_id=uuid4(),
        document_code="IIT-WEB-GLID",
        source_document="https://iit.tn/formations/glid",
        school_code="iit",
        category="program",
        section_ref="Cycle Ingénieur GLID",
        page_number=1,
        chunk_index=0,
        snippet="Le cycle ingénieur GLID à l'IIT dure 3 ans après prépa ou licence.",
        score=0.86,
        dense_score=0.84,
        lexical_score=0.81,
        rrf_score=0.033,
    )
    rag_mock = AsyncMock(
        return_value=HybridSearchResponse(
            query="Parle-moi de la filière GLID à l'IIT",
            normalized_query="Parle-moi de la filière GLID à l'IIT",
            campus_scope="IIT",
            hits=[grounded_hit],
            crag_status="GROUNDED",
            has_grounding=True,
            total_candidates=1,
            dense_weight=0.55,
            lexical_weight=0.45,
            rrf_k=60,
        )
    )

    with patch.object(
        agent_tools_service.rag_retrieval_service,
        "search_knowledge_base",
        new=rag_mock,
    ):
        turn = await supervisor.run_turn(
            VisionTurnInput(
                payload=ChatMessageRequest(
                    message="Parle-moi de la filière GLID à l'IIT",
                    campus_scope="IIT",
                ),
                session_id="sess-vision-rag",
            ),
            db=fake_db,
        )

    # Search executed exactly once via rag_hybrid_search_tool (no duplicate fallback query)
    assert rag_mock.await_count == 1
    assert turn.response.sub_agent == "1.2_Librarian"
    assert turn.response.crag_status == "GROUNDED"
    assert turn.response.has_grounding is True
    assert len(turn.tool_calls) == 1
    assert turn.tool_calls[0].tool_name == "rag_hybrid_search_tool"
    assert turn.tool_calls[0].status == "EXECUTED"
    assert len(turn.response.tool_calls) == 1
    assert turn.response.tool_calls[0].tool_name == "rag_hybrid_search_tool"
    assert len(turn.response.citations) == 1

    # Turn 2 greeting on same thread resets tool_calls cleanly (no stale turn-1 traces)
    turn2 = await supervisor.run_turn(
        VisionTurnInput(
            payload=ChatMessageRequest(
                message="Bonjour",
                session_id="sess-vision-rag",
            ),
            session_id="sess-vision-rag",
        ),
        db=fake_db,
    )
    assert turn2.response.sub_agent == "1.1_Listener"
    assert turn2.tool_calls == []
    assert turn2.response.tool_calls == []


@pytest.mark.asyncio
async def test_vision_supervisor_rag_tool_no_match_returns_crag_refusal_with_trace():
    """When `rag_hybrid_search_tool` returns NO_MATCH, VISION emits crag_guard refusal."""
    supervisor = VisionSupervisor(tool_dispatcher=AgentToolDispatcher())
    fake_db = MagicMock()

    empty_rag = HybridSearchResponse(
        query="Existe-t-il un master en astronomie martienne à l'IIT ?",
        normalized_query="Existe-t-il un master en astronomie martienne à l'IIT ?",
        campus_scope="IIT",
        hits=[],
        crag_status="NO_MATCH",
        has_grounding=False,
        total_candidates=0,
        dense_weight=0.55,
        lexical_weight=0.45,
        rrf_k=60,
    )

    with patch.object(
        agent_tools_service.rag_retrieval_service,
        "search_knowledge_base",
        new=AsyncMock(return_value=empty_rag),
    ):
        turn = await supervisor.run_turn(
            VisionTurnInput(
                payload=ChatMessageRequest(
                    message="Existe-t-il un master en astronomie martienne à l'IIT ?",
                    campus_scope="IIT",
                ),
                session_id="sess-vision-nomatch",
            ),
            db=fake_db,
        )

    assert turn.response.crag_status == "NO_MATCH"
    assert turn.response.has_grounding is False
    assert turn.response.provider == "crag_guard"
    assert turn.response.citations == []
    assert len(turn.response.tool_calls) == 1
    assert turn.response.tool_calls[0].tool_name == "rag_hybrid_search_tool"
    assert turn.response.tool_calls[0].status == "EXECUTED"


def test_chat_message_http_endpoint_returns_tool_calls_and_enforces_give_or_keep():
    """`POST /api/v1/chat/message` returns structured `tool_calls` and protects `1.6_Registrar`."""
    from app.core.database import get_db
    from app.main import app

    fake_db = _FakeAsyncSession()
    slot_id = uuid4()
    start_dt = datetime.now(UTC) + timedelta(days=3)
    end_dt = start_dt + timedelta(minutes=30)

    slot_exec = MagicMock()
    slot_exec.mappings.return_value.all.return_value = [
        {
            "id": slot_id,
            "school_code": "iit",
            "start_time": start_dt,
            "end_time": end_dt,
            "room_or_link": "Salle A04 — IIT",
            "status": "FREE",
        }
    ]
    fake_db.execute.return_value = slot_exec
    fake_db.get.return_value = None

    async def _override_get_db():
        yield fake_db

    app.dependency_overrides[get_db] = _override_get_db
    try:
        client = TestClient(app)

        # 1. Guest asking for interview slots -> AUTH_REQUIRED, zero auth tools executed
        guest_resp = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quels créneaux d'entretien sont disponibles à l'IIT ?",
                "campus_scope": "IIT",
            },
        )
        assert guest_resp.status_code == 200
        guest_body = guest_resp.json()
        assert guest_body["sub_agent"] == "1.6_Registrar"
        assert guest_body["actionPrompt"] == "AUTH_REQUIRED"
        assert guest_body["tool_calls"] == []

        # 2. Authenticated student -> `list_available_slots_tool` executed & traced in response
        cand_id = str(uuid4())
        token = create_access_token(
            account_id=str(uuid4()),
            role="student",
            candidate_id=cand_id,
        )
        auth_resp = client.post(
            "/api/v1/chat/message",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "message": "Quels créneaux d'entretien sont disponibles à l'IIT ?",
                "campus_scope": "IIT",
            },
        )
        assert auth_resp.status_code == 200
        auth_body = auth_resp.json()
        assert auth_body["sub_agent"] == "1.6_Registrar"
        assert auth_body["actionPrompt"] == "BOOK_SLOT"
        assert len(auth_body["tool_calls"]) == 1
        trace = auth_body["tool_calls"][0]
        assert trace["tool_name"] == "list_available_slots_tool"
        assert trace["status"] == "EXECUTED"
        assert trace["permission_level"] == "AUTH_READ"
        assert "'total_available': 1" in (trace["result_summary"] or "")
        assert str(slot_id) in (trace["result_summary"] or "")
    finally:
        app.dependency_overrides.pop(get_db, None)
        reset_default_vision_supervisor()
