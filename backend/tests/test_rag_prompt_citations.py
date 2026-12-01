"""Unit and integration tests for SA-62 RAG prompt augmentation & citations (1.2_Librarian)."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.schemas.chat import ChatMessageRequest
from app.services.llm_service import (
    _build_messages,
    _estimate_token_count,
    format_rag_context_for_prompt,
    generate_chat_reply,
)
from app.services.rag_retrieval_service import (
    HybridSearchHit,
    HybridSearchResponse,
)
from app.services.rag_retrieval_service import (
    format_rag_context_for_prompt as rag_format_fn,
)


def _make_sample_hit(
    *,
    source_document: str = "Brochure_IIT_2026.pdf",
    school_code: str = "iit",
    page_number: int | None = 4,
    section_ref: str | None = "Cycle Ingénieur",
    snippet: str = "Le cycle ingénieur Génie Logiciel (GLID) dure 3 ans à l'IIT Sfax.",
    score: float = 0.88,
) -> HybridSearchHit:
    return HybridSearchHit(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        version_id=uuid.uuid4(),
        source_document=source_document,
        document_code="IIT_BROCHURE_2026",
        school_code=school_code,
        category="brochure",
        section_ref=section_ref,
        page_number=page_number,
        chunk_index=0,
        snippet=snippet,
        score=score,
        dense_score=score,
        lexical_score=0.75,
        rrf_score=0.03,
    )


def test_format_rag_context_for_prompt_markers_and_reexport():
    chunks = [
        {
            "source_document": "Brochure_IIT_2026.pdf",
            "page": 4,
            "section": "Conditions d'accès",
            "school": "iit",
            "content": "Admission sur dossier pour les titulaires d'une Licence informatique.",
        },
        _make_sample_hit(
            source_document="Tarifs_ISB_2026.pdf",
            school_code="isb",
            page_number=2,
            section_ref=None,
            snippet="Les frais annuels de Licence Gestion sont publiés dans la grille officielle.",
        ),
    ]

    formatted = format_rag_context_for_prompt(chunks, max_tokens=1500)
    assert rag_format_fn(chunks, max_tokens=1500) == formatted
    assert "[Source 1: Brochure_IIT_2026.pdf, p.4, §Conditions d'accès – École: IIT]" in formatted
    assert "[Source 2: Tarifs_ISB_2026.pdf, p.2 – École: ISB]" in formatted
    assert "Admission sur dossier" in formatted
    assert "frais annuels" in formatted


def test_format_rag_context_respects_strict_token_budget():
    short_words = " ".join(["un", "de", "en", "et", "le"] * 80)  # 400 short words
    chunks = [
        {
            "source_document": f"Doc_{i}.pdf",
            "page": i,
            "school": "iit",
            "content": short_words,
        }
        for i in range(1, 6)
    ]

    formatted = format_rag_context_for_prompt(chunks, max_tokens=1500)
    assert formatted
    assert _estimate_token_count(formatted) <= 1500
    assert "[Source 5:" not in formatted

    # Tiny budget truncates cleanly without exceeding limit
    small = format_rag_context_for_prompt(chunks, max_tokens=120)
    assert _estimate_token_count(small) <= 120
    assert "[Source 1: Doc_1.pdf, p.1 – École: IIT]" in small
    assert small.endswith("...")
    assert "[Source 2:" not in small


def test_format_rag_context_sequential_numbering_skips_empty_chunks():
    chunks = [
        {"source_document": "Empty.pdf", "page": 1, "school": "iit", "content": "   "},
        {"source_document": "Valid.pdf", "page": 2, "school": "iit", "content": "Contenu valide."},
    ]
    formatted = format_rag_context_for_prompt(chunks, max_tokens=1500)
    assert "[Source 1: Valid.pdf, p.2 – École: IIT]" in formatted
    assert "[Source 2:" not in formatted


def test_build_messages_injects_guardrail_when_all_chunks_are_empty():
    payload = ChatMessageRequest(
        message="Quels sont les frais de l'IIT ?",
        context_chunks=[{"source_document": "Empty.pdf", "content": "   "}],
    )
    messages = _build_messages(payload, "fr", "French", "INQUIRE_PROGRAMS")
    system_prompt = messages[0]["content"]

    assert "Aucun extrait spécifique fourni pour ce tour" in system_prompt
    assert "CONSIGNE DE CITATION OBLIGATOIRE" not in system_prompt


def test_format_rag_context_handles_empty_inputs():
    assert format_rag_context_for_prompt([]) == ""
    assert format_rag_context_for_prompt(None) == ""
    assert format_rag_context_for_prompt([{"source_document": "A.pdf", "content": "   "}]) == ""
    assert format_rag_context_for_prompt([{"source_document": "A.pdf", "content": "x"}], 0) == ""


def test_build_messages_injects_citations_and_mandatory_attribution():
    payload = ChatMessageRequest(
        message="Quelles sont les conditions d'accès en GLID à l'IIT ?",
        context_chunks=[
            {
                "source_document": "Brochure_IIT_2026.pdf",
                "page": 4,
                "school": "iit",
                "snippet": "Le cycle ingénieur GLID est accessible après une prépa ou licence.",
            }
        ],
    )
    messages = _build_messages(payload, "fr", "French", "INQUIRE_PROGRAMS")
    system_prompt = messages[0]["content"]

    assert "[CONTEXTE OFFICIEL RAG / CATALOGUE]" in system_prompt
    assert "CONSIGNE DE CITATION OBLIGATOIRE" in system_prompt
    assert "[Source 1: Brochure_IIT_2026.pdf, p.4 – École: IIT]" in system_prompt
    assert "Le cycle ingénieur GLID est accessible" in system_prompt


@pytest.mark.asyncio
async def test_generate_chat_reply_auto_wires_sa61_when_context_empty():
    hit = _make_sample_hit()
    mock_rag_response = HybridSearchResponse(
        query="Quelles sont les filières ingénieur à l'IIT ?",
        normalized_query="quelles sont les filieres ingenieur a l iit",
        campus_scope="all",
        total_candidates=1,
        dense_candidates=1,
        lexical_candidates=1,
        hits=[hit],
        crag_status="GROUNDED",
        has_grounding=True,
        dense_weight=0.6,
        lexical_weight=0.4,
        rrf_k=60,
    )
    mock_db = MagicMock()
    payload = ChatMessageRequest(
        message="Quelles sont les filières ingénieur à l'IIT ?",
        campus_scope="IIT",
    )

    with (
        patch("app.core.config.settings.LLM_PROVIDER", "mock"),
        patch(
            "app.services.rag_retrieval_service.search_knowledge_base",
            new=AsyncMock(return_value=mock_rag_response),
        ) as mock_search,
    ):
        response = await generate_chat_reply(
            payload,
            session_id="test-sa62-session",
            db=mock_db,
        )

    mock_search.assert_awaited_once()
    assert len(response.citations) == 1
    assert response.citations[0].source_document == "Brochure_IIT_2026.pdf"
    assert response.citations[0].page == 4
    assert response.citations[0].school == "IIT"


@pytest.mark.asyncio
async def test_generate_chat_reply_skips_sa61_when_chunks_provided_or_greeting():
    mock_db = MagicMock()

    # 1. Explicit context_chunks already provided -> do not call search_knowledge_base
    payload_with_chunks = ChatMessageRequest(
        message="Parle-moi du programme GLID à l'IIT.",
        context_chunks=[
            {
                "source_document": "Manual_Chunk.pdf",
                "school": "IIT",
                "snippet": "Contenu déjà fourni.",
            }
        ],
    )
    with (
        patch("app.core.config.settings.LLM_PROVIDER", "mock"),
        patch(
            "app.services.rag_retrieval_service.search_knowledge_base",
            new=AsyncMock(),
        ) as mock_search,
    ):
        res1 = await generate_chat_reply(
            payload_with_chunks,
            session_id="test-sa62-explicit",
            db=mock_db,
        )
        mock_search.assert_not_called()
        assert len(res1.citations) == 1
        assert res1.citations[0].source_document == "Manual_Chunk.pdf"

    # 2. Pure greeting -> do not call search_knowledge_base
    greeting_payload = ChatMessageRequest(message="Bonjour")
    with (
        patch("app.core.config.settings.LLM_PROVIDER", "mock"),
        patch(
            "app.services.rag_retrieval_service.search_knowledge_base",
            new=AsyncMock(),
        ) as mock_search,
    ):
        res2 = await generate_chat_reply(
            greeting_payload,
            session_id="test-sa62-greeting",
            db=mock_db,
        )
        mock_search.assert_not_called()
        assert res2.citations == []


@pytest.mark.asyncio
async def test_generate_chat_reply_triggers_sa61_on_track_recommendation_and_caps_citations():
    huge_text = " ".join(["programme"] * 500)
    hits = [
        _make_sample_hit(
            source_document=f"Doc_{i}.pdf",
            snippet=huge_text,
        )
        for i in range(1, 6)
    ]
    mock_rag_response = HybridSearchResponse(
        query="J'hésite entre GLID et SDIA à l'IIT, quelle filière me recommandes-tu ?",
        normalized_query="j hesite entre glid et sdia a l iit quelle filiere me recommandes tu",
        campus_scope="IIT",
        total_candidates=5,
        dense_candidates=5,
        lexical_candidates=5,
        hits=hits,
        crag_status="GROUNDED",
        has_grounding=True,
        dense_weight=0.6,
        lexical_weight=0.4,
        rrf_k=60,
    )
    mock_db = MagicMock()
    payload = ChatMessageRequest(
        message="J'hésite entre GLID et SDIA à l'IIT, quelle filière me recommandes-tu ?",
        campus_scope="IIT",
    )

    with (
        patch("app.core.config.settings.LLM_PROVIDER", "mock"),
        patch(
            "app.services.rag_retrieval_service.search_knowledge_base",
            new=AsyncMock(return_value=mock_rag_response),
        ) as mock_search,
    ):
        response = await generate_chat_reply(
            payload,
            session_id="test-sa62-track-rec",
            db=mock_db,
        )

    mock_search.assert_awaited_once()
    assert response.intent == "TRACK_RECOMMENDATION"
    # Budget 1500 tokens caps the 5 huge hits so uninjected sources do not leak into citations
    assert 1 <= len(response.citations) < 5
