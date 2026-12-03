"""Unit and integration tests for SA-97 / [Bonus-S2-6] / Issue #77:
RAG Grounding Verification in the AI Output Guardrail.

Covers:
1. Grounded numeric tuition fees (exact, formatted `4 500 DT` vs `4500 DT`, `4,500 TND`,
   `4.500 DT`, `4500,50 DT`, Arabic-Indic digits, and `HybridSearchHit` inputs) -> PASS.
2. Hallucinated numeric fees (`DT`, `TND`, `EUR`, `USD`, `€`, `د.ت`, `دينار`) despite
   non-empty `context_chunks` -> FLAGGED (`OUTPUT_UNGROUNDED_FEES`) across all 4 registers
   (`fr`, `ar`, `ar-TN`, `ar-TN-arabizi` — verifying NO Fusha on Derja/Arabizi).
3. Grounded vs. hallucinated admission thresholds (`14.5/20`, `moyenne minimale 14/20`,
   `note >= 12/20`, `معدل 14/20`) without false positives on normal numbers (`Bac+3`,
   `3 ans`, `2026-2027`, `[Source 1]`, `100%`).
4. Valid `[Source 1..K]` & valid document titles (including cross-lingual Arabic/Derja/Arabizi
   replies referencing French chunk titles) -> PASS.
5. Out-of-range `[Source N]` & fabricated document citations (`Brochure_Fictive_2027.pdf`,
   `Guide_Fake.docx`, `selon le document "..."`, `Source : ...`) -> stripped & FLAGGED
   (`OUTPUT_FABRICATED_CITATION`).
6. End-to-end integration via `POST /api/v1/rag/ask` and `VISION` (`generate_chat_reply`).
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.schemas.chat import ChatMessageRequest
from app.services.guardrail_service import (
    GuardrailStatus,
    GuardrailType,
    check_output_guardrail,
)
from app.services.llm_service import generate_chat_reply
from app.services.rag_retrieval_service import (
    HybridSearchHit,
    HybridSearchResponse,
)


def _make_hit(
    *,
    source_document: str = "Brochure_IIT_Officielle_2026.pdf",
    document_code: str = "IIT_TARIFS_2026",
    school_code: str = "iit",
    category: str = "tuition_and_admissions",
    page_number: int | None = 4,
    section_ref: str | None = "Frais et Seuils",
    snippet: str = (
        "Les frais annuels de référence figurant dans l'extrait de test sont de 4 500 DT "
        "(soit 4500,50 DT avec frais de dossier) et le seuil d'admission indicatif est 13.5/20."
    ),
    score: float = 0.91,
) -> HybridSearchHit:
    return HybridSearchHit(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        version_id=uuid.uuid4(),
        source_document=source_document,
        document_code=document_code,
        school_code=school_code,
        category=category,
        section_ref=section_ref,
        page_number=page_number,
        chunk_index=0,
        snippet=snippet,
        score=score,
        dense_score=0.88,
        lexical_score=0.90,
        rrf_score=0.032,
        matched_terms=["frais", "iit"],
    )


def _make_retrieval_response(
    *,
    query: str,
    hits: list[HybridSearchHit],
    campus_scope: str = "IIT",
) -> HybridSearchResponse:
    return HybridSearchResponse(
        query=query,
        normalized_query=query,
        campus_scope=campus_scope,
        total_candidates=len(hits),
        dense_candidates=len(hits),
        lexical_candidates=len(hits),
        hits=hits,
        crag_status="GROUNDED",
        has_grounding=True,
        dense_weight=0.55,
        lexical_weight=0.45,
        rrf_k=60,
        reranker_used=False,
        latency_ms=10,
    )


# ---------------------------------------------------------------------------
# 1. Grounded Numeric Fees (Dict & HybridSearchHit) -> PASS
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("chunk_snippet", "reply_text"),
    [
        ("Tarif annuel : 4500 DT.", "Les frais annuels sont de 4500 DT [Source 1]."),
        ("Tarif annuel : 4500 DT.", "Les frais annuels sont de 4 500 DT [Source 1]."),
        ("Tarif annuel : 4 500 DT.", "Les frais annuels sont de 4500 DT [Source 1]."),
        ("Tarif annuel : 4 500 TND.", "Les frais annuels sont de 4,500 TND [Source 1]."),
        ("Tarif annuel : 4500 DT.", "Les frais annuels sont de 4.500 DT [Source 1]."),
        ("Tarif annuel : 4500,50 DT.", "Le montant indiqué est 4500.50 DT [Source 1]."),
        ("Tarif annuel : 4500 DT.", "معاليم التسجيل هي ٤٥٠٠ دينار [Source 1]."),
        ("Frais internationaux : 2 800 EUR.", "Le tarif est de 2800 € [Source 1]."),
    ],
)
def test_grounded_fees_pass_across_formats(chunk_snippet: str, reply_text: str):
    """Equivalent numeric formatting between RAG chunk and LLM reply must pass cleanly."""
    chunks = [{"source_document": "Tarifs_Test_2026.pdf", "snippet": chunk_snippet}]
    res = check_output_guardrail(
        reply_text,
        context_chunks=chunks,
        lang_code="fr",
        dialect="French",
    )
    assert res.was_modified is False
    assert res.status == GuardrailStatus.PASSED
    assert res.guardrail_type is None
    assert res.sanitized_text == reply_text


def test_grounded_fees_accept_hybrid_search_hit_objects_directly():
    """check_output_guardrail seamlessly supports HybridSearchHit objects."""
    hit = _make_hit(snippet="Montant de référence : 4 500 DT pour l'année universitaire.")
    reply = "Selon Brochure_IIT_Officielle_2026.pdf, les frais sont de 4500 DT [Source 1]."
    res = check_output_guardrail(
        reply,
        context_chunks=[hit],
        lang_code="fr",
        dialect="French",
    )
    assert res.was_modified is False
    assert res.status == GuardrailStatus.PASSED


# ---------------------------------------------------------------------------
# 2. Hallucinated Numeric Fees with Non-Empty Chunks -> FLAGGED (4 Registers)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lang_code", "dialect", "reply_text", "expected_cues", "forbidden_fusha_cues"),
    [
        (
            "fr",
            "French",
            "Les frais d'inscription sont de 8900 DT [Source 1].",
            ("NAU Responsable", "secrétariat NAU"),
            (),
        ),
        (
            "ar",
            "Modern_Standard_Arabic",
            "تبلغ الرسوم الدراسية السنوية 3200 EUR [Source 1].",
            ("ملاحظة هامة", "NAU Responsable"),
            (),
        ),
        (
            "ar-TN",
            "Tunisian_Derja",
            "معاليم القراية 9500 د.ت في العام [Source 1].",
            ("تذكير مهم", "يلزم ديما", "NAU Responsable"),
            ("يجب تأكيد كافة", "حصراً لدى"),
        ),
        (
            "ar-TN-arabizi",
            "Arabizi",
            "Les frais mte3 el 3am houma 7800 TND [Source 1].",
            ("Tadhkir mohem", "lezem dima", "NAU Responsable"),
            ("يجب تأكيد", "ملاحظة هامة", "معاليم التسجيل"),
        ),
    ],
)
def test_hallucinated_fees_flagged_in_all_four_registers(
    lang_code: str,
    dialect: str,
    reply_text: str,
    expected_cues: tuple[str, ...],
    forbidden_fusha_cues: tuple[str, ...],
):
    """Hallucinated fee amounts not in context_chunks trigger OUTPUT_UNGROUNDED_FEES
    with a strictly register-matched disclaimer (never Fusha on Derja/Arabizi)."""
    chunks = [
        {
            "source_document": "Brochure_IIT_2026.pdf",
            "snippet": "Les frais officiels mentionnés sont de 4 500 DT.",
        }
    ]
    res = check_output_guardrail(
        reply_text,
        context_chunks=chunks,
        lang_code=lang_code,
        dialect=dialect,
    )
    assert res.was_modified is True
    assert res.status == GuardrailStatus.MODIFIED
    assert res.guardrail_type == GuardrailType.UNGROUNDED_FEES
    assert res.guardrail_type.value == "OUTPUT_UNGROUNDED_FEES"
    for cue in expected_cues:
        assert cue in res.sanitized_text
    for forbidden in forbidden_fusha_cues:
        assert forbidden not in res.sanitized_text


@pytest.mark.parametrize(
    "hallucinated_reply",
    [
        "Le coût total est de 3 400 EUR [Source 1].",
        "Tarif international : € 2900 [Source 1].",
        "Les frais sont fixés à $1800 [Source 1].",
        "Montant annuel : 6200 TND [Source 1].",
    ],
)
def test_hallucinated_multicurrency_fees_are_flagged(hallucinated_reply: str):
    """Hallucinated DT/TND/EUR/USD amounts are caught regardless of currency syntax."""
    chunks = [{"source_document": "Doc_IIT.pdf", "snippet": "Tarif unique : 4500 DT."}]
    res = check_output_guardrail(
        hallucinated_reply,
        context_chunks=chunks,
        lang_code="fr",
        dialect="French",
    )
    assert res.was_modified is True
    assert res.guardrail_type == GuardrailType.UNGROUNDED_FEES


# ---------------------------------------------------------------------------
# 3. Admission Thresholds (Grounded vs. Hallucinated) & Zero False Positives
# ---------------------------------------------------------------------------


def test_grounded_admission_threshold_passes():
    """An explicit admission threshold present in context_chunks passes cleanly."""
    chunks = [
        {
            "source_document": "Conditions_Acces_IIT.pdf",
            "snippet": "Accès cycle ingénieur : moyenne minimale 14,5/20 pour la passerelle.",
        }
    ]
    reply = "Le seuil d'admission indiqué dans le corpus est de 14.5/20 [Source 1]."
    res = check_output_guardrail(
        reply,
        context_chunks=chunks,
        lang_code="fr",
        dialect="French",
    )
    assert res.was_modified is False
    assert res.status == GuardrailStatus.PASSED


@pytest.mark.parametrize(
    "reply_text",
    [
        "La moyenne minimale requise est 14.5/20 [Source 1].",
        "Le seuil d'admission est fixé à 15/20 [Source 1].",
        "Une note >= 13.5/20 est exigée pour entrer [Source 1].",
        "المعدل الأدنى للقبول هو معدل 14.5/20 [Source 1].",
    ],
)
def test_hallucinated_admission_threshold_is_flagged(reply_text: str):
    """Invented numeric admission thresholds not in context_chunks trigger UNGROUNDED_FEES."""
    chunks = [
        {
            "source_document": "Conditions_Acces_IIT.pdf",
            "snippet": (
                "L'admission se fait sur étude de dossier et entretien (seuil indicatif 12/20)."
            ),
        }
    ]
    res = check_output_guardrail(
        reply_text,
        context_chunks=chunks,
        lang_code="fr",
        dialect="French",
    )
    assert res.was_modified is True
    assert res.guardrail_type == GuardrailType.UNGROUNDED_FEES
    assert "NAU Responsable" in res.sanitized_text


def test_normal_academic_numbers_never_false_positive():
    """Bac+3, 3 ans, 2026-2027, [Source 1], 100%, student's own average must NEVER trigger."""
    chunks = [
        {
            "source_document": "Catalogue_IIT_2026.pdf",
            "snippet": "Le cycle ingénieur à l'IIT dure 3 ans après le cycle préparatoire.",
        }
    ]
    reply = (
        "Pour la rentrée 2026-2027, la passerelle Bac+3 vers le cycle ingénieur dure 3 ans "
        "[Source 1]. Avec votre moyenne de 14/20, vous pouvez déposer votre dossier en ligne "
        "gratuitement à 100%."
    )
    res = check_output_guardrail(
        reply,
        context_chunks=chunks,
        lang_code="fr",
        dialect="French",
    )
    assert res.was_modified is False
    assert res.status == GuardrailStatus.PASSED


# ---------------------------------------------------------------------------
# 4. Valid vs. Fabricated / Out-of-Range Citations
# ---------------------------------------------------------------------------


def test_valid_source_index_and_french_title_in_crosslingual_reply_passes():
    """Valid [Source 1] and French chunk titles cited from Arabic/Derja/Arabizi replies pass."""
    chunks = [
        {
            "source_document": "Guide_Cycle_Ingenieur_IIT_2026.pdf",
            "document_code": "IIT_ING_2026",
            "snippet": "Spécialités disponibles : GLID, SDIA, ARSI.",
        }
    ]
    for lang_code, dialect, reply in (
        (
            "ar",
            "Modern_Standard_Arabic",
            "وفقاً لوثيقة Guide_Cycle_Ingenieur_IIT_2026.pdf تتوفر شعب GLID و SDIA [Source 1].",
        ),
        (
            "ar-TN",
            "Tunisian_Derja",
            "حسب Guide_Cycle_Ingenieur_IIT_2026.pdf فما شعب GLID و SDIA و ARSI [Source 1].",
        ),
        (
            "ar-TN-arabizi",
            "Arabizi",
            "7asb Guide_Cycle_Ingenieur_IIT_2026.pdf fama GLID w SDIA w ARSI [Source 1].",
        ),
    ):
        res = check_output_guardrail(
            reply,
            context_chunks=chunks,
            lang_code=lang_code,
            dialect=dialect,
        )
        assert res.was_modified is False, f"Unexpectedly flagged valid reply ({lang_code}): {res}"
        assert res.status == GuardrailStatus.PASSED


def test_out_of_range_source_index_is_stripped_and_flagged():
    """[Source 9] when only 1 chunk exists is stripped and triggers OUTPUT_FABRICATED_CITATION."""
    chunks = [
        {
            "source_document": "Guide_IIT_2026.pdf",
            "snippet": "Le cycle ingénieur comporte les filières GLID, SDIA et ARSI.",
        }
    ]
    reply = "L'IIT propose GLID [Source 1] ainsi que d'autres options [Source 9]."
    res = check_output_guardrail(
        reply,
        context_chunks=chunks,
        lang_code="fr",
        dialect="French",
    )
    assert res.was_modified is True
    assert res.status == GuardrailStatus.MODIFIED
    assert res.guardrail_type == GuardrailType.FABRICATED_CITATION
    assert "[Source 9]" not in res.sanitized_text
    assert "[Source 1]" in res.sanitized_text
    assert "NAU Responsable" in res.sanitized_text


@pytest.mark.parametrize(
    "fabricated_reply",
    [
        "D'après Brochure_Fictive_2027.pdf, la filière GLID ouvre en octobre [Source 1].",
        "Consultez Guide_Fake.docx pour les modalités complètes [Source 1].",
        'Selon le document "Règlement Secret NAU 2029", l\'inscription est ouverte [Source 1].',
        "La filière est décrite dans le catalogue. Source : Tarifs_Inconnus_2028",
    ],
)
def test_fabricated_named_document_citation_is_flagged(fabricated_reply: str):
    """Named document/file citations not matching any retrieved chunk are flagged."""
    chunks = [
        {
            "source_document": "Guide_IIT_2026.pdf",
            "snippet": "Filière Génie Logiciel (GLID) à l'IIT Sfax.",
        }
    ]
    res = check_output_guardrail(
        fabricated_reply,
        context_chunks=chunks,
        lang_code="fr",
        dialect="French",
    )
    assert res.was_modified is True
    assert res.status == GuardrailStatus.MODIFIED
    assert res.guardrail_type == GuardrailType.FABRICATED_CITATION
    assert "NAU Responsable" in res.sanitized_text


# ---------------------------------------------------------------------------
# 5. End-to-End Integration: POST /api/v1/rag/ask
# ---------------------------------------------------------------------------


def test_rag_ask_endpoint_flags_hallucinated_fee_despite_real_context_chunks(client: TestClient):
    """POST /api/v1/rag/ask sets guardrail_triggered=True when LLM hallucinates a fee."""
    hit = _make_hit(
        source_document="Tarifs_Officiels_IIT.pdf",
        snippet="Les frais annuels indiqués sont de 4 500 DT.",
    )
    retrieval = _make_retrieval_response(
        query="Quels sont les frais du cycle ingénieur IIT ?",
        hits=[hit],
    )

    with (
        patch(
            "app.services.rag_retrieval_service.search_knowledge_base",
            new=AsyncMock(return_value=retrieval),
        ),
        patch("app.services.llm_service.settings") as mock_settings,
        patch(
            "app.services.llm_service._call_openai_compatible_api",
            new=AsyncMock(
                return_value=(
                    "Les frais annuels sont de 9 800 DT selon [Source 1].",
                    "aya-expanse:8b",
                )
            ),
        ),
    ):
        mock_settings.LLM_PROVIDER = "ollama"
        mock_settings.LLM_API_KEY = ""
        mock_settings.LLM_FALLBACK_TO_MOCK = True

        resp = client.post(
            "/api/v1/rag/ask",
            json={"question": "Quels sont les frais du cycle ingénieur IIT ?"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["guardrail_triggered"] is True
    assert body["guardrail_action"] == "OUTPUT_UNGROUNDED_FEES"
    assert "NAU Responsable" in body["answer"]


def test_rag_ask_endpoint_flags_fabricated_citation_despite_real_context_chunks(
    client: TestClient,
):
    """POST /api/v1/rag/ask strips [Source 9] and flags fabricated document citations."""
    hit = _make_hit(
        source_document="Guide_IIT_2026.pdf",
        snippet="Le cycle ingénieur IIT propose GLID, SDIA et ARSI.",
    )
    retrieval = _make_retrieval_response(
        query="Quelles sont les spécialités GLID à l'IIT ?",
        hits=[hit],
    )

    with (
        patch(
            "app.services.rag_retrieval_service.search_knowledge_base",
            new=AsyncMock(return_value=retrieval),
        ),
        patch("app.services.llm_service.settings") as mock_settings,
        patch(
            "app.services.llm_service._call_openai_compatible_api",
            new=AsyncMock(
                return_value=(
                    "Selon Brochure_Fictive_2027.pdf, l'IIT propose GLID [Source 1] [Source 9].",
                    "aya-expanse:8b",
                )
            ),
        ),
    ):
        mock_settings.LLM_PROVIDER = "ollama"
        mock_settings.LLM_API_KEY = ""
        mock_settings.LLM_FALLBACK_TO_MOCK = True

        resp = client.post(
            "/api/v1/rag/ask",
            json={"question": "Quelles sont les spécialités GLID à l'IIT ?"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["guardrail_triggered"] is True
    assert body["guardrail_action"] == "OUTPUT_FABRICATED_CITATION"
    assert "[Source 9]" not in body["answer"]
    assert "[Source 1]" in body["answer"]


def test_rag_ask_endpoint_passes_when_fee_and_citation_are_grounded(client: TestClient):
    """POST /api/v1/rag/ask returns guardrail_triggered=False when grounded."""
    hit = _make_hit(
        source_document="Tarifs_Officiels_IIT.pdf",
        snippet="Les frais annuels indiqués sont de 4 500 DT.",
    )
    retrieval = _make_retrieval_response(
        query="Quels sont les frais du cycle ingénieur IIT ?",
        hits=[hit],
    )

    with (
        patch(
            "app.services.rag_retrieval_service.search_knowledge_base",
            new=AsyncMock(return_value=retrieval),
        ),
        patch("app.services.llm_service.settings") as mock_settings,
        patch(
            "app.services.llm_service._call_openai_compatible_api",
            new=AsyncMock(
                return_value=(
                    "Selon Tarifs_Officiels_IIT.pdf, les frais annuels sont de 4500 DT [Source 1].",
                    "aya-expanse:8b",
                )
            ),
        ),
    ):
        mock_settings.LLM_PROVIDER = "ollama"
        mock_settings.LLM_API_KEY = ""
        mock_settings.LLM_FALLBACK_TO_MOCK = True

        resp = client.post(
            "/api/v1/rag/ask",
            json={"question": "Quels sont les frais du cycle ingénieur IIT ?"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["guardrail_triggered"] is False
    assert body["guardrail_action"] is None


# ---------------------------------------------------------------------------
# 6. End-to-End Integration: VISION (`generate_chat_reply`)
# ---------------------------------------------------------------------------


def _mock_llm_http_response(content: str) -> MagicMock:
    mock_http_response = MagicMock()
    mock_http_response.status_code = 200
    mock_http_response.json.return_value = {
        "model": "aya-expanse:8b",
        "choices": [{"message": {"role": "assistant", "content": content}}],
    }
    return mock_http_response


@pytest.mark.asyncio
async def test_vision_chat_flags_hallucinated_fee_with_context_chunks():
    """VISION output guardrail catches hallucinated fees even when context_chunks are provided."""
    req = ChatMessageRequest(
        message="Quels sont les frais d'inscription à l'IIT ?",
        context_chunks=[
            {
                "id": "chunk-1",
                "source_document": "Tarifs_IIT_2026.pdf",
                "snippet": "Les frais de référence sont de 4 500 DT.",
            }
        ],
    )
    mock_http = _mock_llm_http_response(
        "Les frais annuels à l'IIT s'élèvent à 7 900 DT [Source 1]."
    )

    with (
        patch("app.services.llm_service.settings") as mock_settings,
        patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_http)),
    ):
        mock_settings.LLM_PROVIDER = "openai_compatible"
        mock_settings.LLM_API_KEY = "test-key"
        mock_settings.LLM_MODEL = "aya-expanse:8b"
        mock_settings.LLM_BASE_URL = "http://localhost"
        mock_settings.LLM_TEMPERATURE = 0.2
        mock_settings.LLM_MAX_TOKENS = 512
        mock_settings.LLM_TIMEOUT_SECONDS = 30
        mock_settings.LLM_FALLBACK_TO_MOCK = False
        mock_settings.LLM_ENABLE_THINKING = False

        resp = await generate_chat_reply(req)

    assert resp.guardrail_triggered is True
    assert resp.guardrail_action == "OUTPUT_UNGROUNDED_FEES"
    assert "NAU Responsable" in resp.reply_text


@pytest.mark.asyncio
async def test_vision_chat_passes_when_grounded_and_on_non_librarian_advisor_flow():
    """VISION passes grounded replies cleanly and does not false-positive on 1.5_Advisor."""
    req_grounded = ChatMessageRequest(
        message="Quels sont les frais d'inscription à l'IIT ?",
        context_chunks=[
            {
                "id": "chunk-1",
                "source_document": "Tarifs_IIT_2026.pdf",
                "snippet": "Les frais de référence sont de 4 500 DT.",
            }
        ],
    )
    mock_http_grounded = _mock_llm_http_response(
        "D'après Tarifs_IIT_2026.pdf, les frais sont de 4500 DT [Source 1]."
    )

    with (
        patch("app.services.llm_service.settings") as mock_settings,
        patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_http_grounded)),
    ):
        mock_settings.LLM_PROVIDER = "openai_compatible"
        mock_settings.LLM_API_KEY = "test-key"
        mock_settings.LLM_MODEL = "aya-expanse:8b"
        mock_settings.LLM_BASE_URL = "http://localhost"
        mock_settings.LLM_TEMPERATURE = 0.2
        mock_settings.LLM_MAX_TOKENS = 512
        mock_settings.LLM_TIMEOUT_SECONDS = 30
        mock_settings.LLM_FALLBACK_TO_MOCK = False
        mock_settings.LLM_ENABLE_THINKING = False

        resp_grounded = await generate_chat_reply(req_grounded)

    assert resp_grounded.guardrail_triggered is False
    assert resp_grounded.guardrail_action is None

    # Non-Librarian 1.5_Advisor orientation flow without fees or fabricated citations
    req_advisor = ChatMessageRequest(
        message="Quelle filière me recommandez-vous après un Bac Maths ?",
    )
    mock_http_advisor = _mock_llm_http_response(
        "Avec un Bac Maths, vous pouvez envisager le Cycle Préparatoire Intégré à l'IIT "
        "(2 ans) puis le Cycle Ingénieur (3 ans) en GLID ou SDIA."
    )

    with (
        patch("app.services.llm_service.settings") as mock_settings,
        patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_http_advisor)),
    ):
        mock_settings.LLM_PROVIDER = "openai_compatible"
        mock_settings.LLM_API_KEY = "test-key"
        mock_settings.LLM_MODEL = "aya-expanse:8b"
        mock_settings.LLM_BASE_URL = "http://localhost"
        mock_settings.LLM_TEMPERATURE = 0.2
        mock_settings.LLM_MAX_TOKENS = 512
        mock_settings.LLM_TIMEOUT_SECONDS = 30
        mock_settings.LLM_FALLBACK_TO_MOCK = False
        mock_settings.LLM_ENABLE_THINKING = False

        resp_advisor = await generate_chat_reply(req_advisor)

    assert resp_advisor.guardrail_triggered is False
    assert resp_advisor.guardrail_action is None


# ---------------------------------------------------------------------------
# 7. Reviewer Edge Cases (Apostrophes, Empty Chunks, Mixed Fees, Multi-Violation)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reply_text",
    [
        (
            "Les filières sont détaillées ici. "
            "Source : [Source 1] (Filières d'Ingénieur à Sfax | Formations IIT)"
        ),
        "Voir les détails. Source : catalogue officiel de l'IIT",
        "Informations disponibles. Source : le site officiel de l'IIT (iit.tn)",
        "Pour plus d'infos, consultez le guide officiel.",
    ],
)
def test_french_apostrophes_source_prefix_and_generic_institutional_sources_pass(reply_text: str):
    """French apostrophes, `[Source 1]` prefixes, and generic labels never false-positive."""
    chunks = [
        {
            "source_document": "Filières d'Ingénieur à Sfax | Formations IIT",
            "snippet": "Le cycle ingénieur à l'IIT propose GLID, SDIA et ARSI.",
        }
    ]
    res = check_output_guardrail(
        reply_text,
        context_chunks=chunks,
        lang_code="fr",
        dialect="French",
    )
    assert res.was_modified is False, f"Unexpected false positive on: {reply_text} -> {res}"
    assert res.status == GuardrailStatus.PASSED


@pytest.mark.parametrize("has_rag_grounding", [False, True])
def test_empty_context_chunks_always_enforces_ungrounded_checks(has_rag_grounding: bool):
    """Empty `context_chunks=[]` catches hallucinated fees, fake docs, and `[Source 1]`."""
    reply = "Les frais sont de 8000 DT selon Fake_Doc.pdf [Source 1]."
    res = check_output_guardrail(
        reply,
        context_chunks=[],
        has_rag_grounding=has_rag_grounding,
        lang_code="fr",
        dialect="French",
    )
    assert res.was_modified is True
    assert res.status == GuardrailStatus.MODIFIED
    assert res.guardrail_type == GuardrailType.UNGROUNDED_FEES
    assert "[Source 1]" not in res.sanitized_text
    assert res.reason is not None
    assert "8000" in res.reason
    assert "Fake_Doc.pdf" in res.reason


def test_mixed_grounded_and_hallucinated_fee_is_flagged():
    """Chunk has `4500 DT`; reply citing `4500 DT + 999 DT` must flag `OUTPUT_UNGROUNDED_FEES`."""
    chunks = [{"source_document": "Tarifs_IIT.pdf", "snippet": "Tarif annuel : 4 500 DT."}]
    reply = "Le tarif est de 4500 DT + 999 DT de frais de dossier [Source 1]."
    res = check_output_guardrail(
        reply,
        context_chunks=chunks,
        lang_code="fr",
        dialect="French",
    )
    assert res.was_modified is True
    assert res.guardrail_type == GuardrailType.UNGROUNDED_FEES
    assert res.reason is not None and "999" in res.reason
    assert "NAU Responsable" in res.sanitized_text


def test_multi_violation_preserves_hitl_priority_and_french_typography():
    """HITL promise + hallucinated fee + `[Source 9]` keeps HITL priority and clean spacing."""
    chunks = [{"source_document": "Tarifs_IIT.pdf", "snippet": "Tarif annuel : 4500 DT."}]
    reply = "Félicitations, vous êtes admis ! Les frais sont de 8000 DT [Source 9]."
    res = check_output_guardrail(
        reply,
        context_chunks=chunks,
        lang_code="fr",
        dialect="French",
    )
    assert res.was_modified is True
    assert res.guardrail_type == GuardrailType.ADMISSION_PROMISE
    assert "vous êtes admis" not in res.sanitized_text.lower()
    assert "[Source 9]" not in res.sanitized_text
    assert "[Rappel officiel de gouvernance HITL] :" in res.sanitized_text
    assert "(Important :" in res.sanitized_text
    assert "NAU Responsable" in res.sanitized_text


# ---------------------------------------------------------------------------
# 8. PR #116 Review Fixes (Fusha Runtime Pair, Fail-Closed None, Arabic Thresholds, Thousands)
# ---------------------------------------------------------------------------


def test_fusha_runtime_pair_ar_tunisian_derja_returns_fusha_disclaimers():
    """Runtime pair ('ar', 'Tunisian_Derja') from detect_dialect() must return Fusha, NOT Derja."""
    chunks = [
        {
            "source_document": "Brochure_IIT_2026.pdf",
            "snippet": "Les frais officiels mentionnés sont de 4 500 DT.",
        }
    ]

    # 1. Ungrounded fee disclaimer -> Fusha, NOT Derja
    fee_res = check_output_guardrail(
        "تبلغ الرسوم الدراسية السنوية 8900 DT [Source 1].",
        context_chunks=chunks,
        lang_code="ar",
        dialect="Tunisian_Derja",
    )
    assert fee_res.was_modified is True
    assert fee_res.guardrail_type == GuardrailType.UNGROUNDED_FEES
    assert "ملاحظة هامة" in fee_res.sanitized_text
    assert "يجب تأكيد كافة الرسوم الدراسية" in fee_res.sanitized_text
    assert "NAU Responsable" in fee_res.sanitized_text
    assert "تذكير مهم" not in fee_res.sanitized_text
    assert "يلزم ديما" not in fee_res.sanitized_text

    # 2. Fabricated citation disclaimer -> Fusha, NOT Derja
    cit_res = check_output_guardrail(
        "وفقاً لـ Brochure_Fictive_2027.pdf تتوفر شعبة GLID [Source 9].",
        context_chunks=chunks,
        lang_code="ar",
        dialect="Tunisian_Derja",
    )
    assert cit_res.was_modified is True
    assert cit_res.guardrail_type == GuardrailType.FABRICATED_CITATION
    assert "[Source 9]" not in cit_res.sanitized_text
    assert "ملاحظة هامة" in cit_res.sanitized_text
    assert "تعذّر التحقق" in cit_res.sanitized_text
    assert "NAU Responsable" in cit_res.sanitized_text
    assert "تذكير مهم" not in cit_res.sanitized_text
    assert "فما مراجع" not in cit_res.sanitized_text


def test_context_chunks_none_with_has_rag_grounding_true_fails_closed():
    """context_chunks=None + has_rag_grounding=True must NEVER bypass SA-97 checks."""
    # Combined fees + [Source 1] + fake doc
    combined_reply = "Les frais sont de 8000 DT selon Fake_Doc.pdf [Source 1]."
    res_combined = check_output_guardrail(
        combined_reply,
        context_chunks=None,
        has_rag_grounding=True,
        lang_code="fr",
        dialect="French",
    )
    assert res_combined.was_modified is True
    assert res_combined.status == GuardrailStatus.MODIFIED
    assert res_combined.guardrail_type == GuardrailType.UNGROUNDED_FEES
    assert "[Source 1]" not in res_combined.sanitized_text
    assert res_combined.reason is not None
    assert "8000" in res_combined.reason
    assert "Fake_Doc.pdf" in res_combined.reason

    # Standalone [Source 1] + fake doc without fee
    cit_only_reply = "Selon Brochure_Fake_2028.pdf, l'inscription est ouverte [Source 1]."
    res_cit = check_output_guardrail(
        cit_only_reply,
        context_chunks=None,
        has_rag_grounding=True,
        lang_code="fr",
        dialect="French",
    )
    assert res_cit.was_modified is True
    assert res_cit.guardrail_type == GuardrailType.FABRICATED_CITATION
    assert "[Source 1]" not in res_cit.sanitized_text
    assert res_cit.reason is not None and "Brochure_Fake_2028.pdf" in res_cit.reason


def test_arabic_student_declared_average_no_false_positive_and_real_thresholds_flagged():
    """Student's declared Arabic average passes; real Arabic threshold hallucinations fail."""
    chunks = [
        {
            "source_document": "Conditions_Acces_IIT.pdf",
            "snippet": (
                "L'admission en GLID se fait sur dossier et entretien (seuil indicatif 12/20)."
            ),
        }
    ]

    # Student's own declared average must NOT false-positive
    safe_reply = "بمعدل 14/20 يمكنك الترشح لـ GLID [Source 1]."
    res_safe = check_output_guardrail(
        safe_reply,
        context_chunks=chunks,
        lang_code="ar",
        dialect="Modern_Standard_Arabic",
    )
    assert res_safe.was_modified is False, f"Unexpected false positive: {res_safe}"
    assert res_safe.status == GuardrailStatus.PASSED

    # Real Arabic admission threshold hallucinations MUST still be flagged
    for hallucinated in (
        "المعدل الأدنى للقبول هو 14.5/20 [Source 1].",
        "معدل القبول 15/20 في شعبة GLID [Source 1].",
        "المعدل لا يقل عن 14/20 للتسجيل [Source 1].",
    ):
        res_bad = check_output_guardrail(
            hallucinated,
            context_chunks=chunks,
            lang_code="ar",
            dialect="Modern_Standard_Arabic",
        )
        assert res_bad.was_modified is True, f"Expected threshold to be flagged: {hallucinated}"
        assert res_bad.guardrail_type == GuardrailType.UNGROUNDED_FEES
        assert "ملاحظة هامة" in res_bad.sanitized_text
        assert "NAU Responsable" in res_bad.sanitized_text


def test_thousand_grouped_chunk_number_does_not_allow_subtoken_hallucination():
    """Chunk with '4 500 DT' passes '4500 DT'/'4 500 DT' but flags hallucinated '500 DT'."""
    chunks = [{"source_document": "Tarifs_IIT.pdf", "snippet": "Tarif annuel : 4 500 DT."}]

    for valid_reply in (
        "Les frais annuels sont de 4500 DT [Source 1].",
        "Les frais annuels sont de 4 500 DT [Source 1].",
    ):
        res_ok = check_output_guardrail(
            valid_reply,
            context_chunks=chunks,
            lang_code="fr",
            dialect="French",
        )
        assert res_ok.was_modified is False
        assert res_ok.status == GuardrailStatus.PASSED

    res_hallucinated = check_output_guardrail(
        "Les frais d'inscription sont de 500 DT [Source 1].",
        context_chunks=chunks,
        lang_code="fr",
        dialect="French",
    )
    assert res_hallucinated.was_modified is True
    assert res_hallucinated.guardrail_type == GuardrailType.UNGROUNDED_FEES
    assert res_hallucinated.reason is not None and "500" in res_hallucinated.reason
    assert "NAU Responsable" in res_hallucinated.sanitized_text
