"""Unit and integration tests for SA-66 RAG evaluation & tuning service."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.schemas.rag import RagAskResponse, RagCitation
from app.services import rag_qa_service
from app.services.rag_eval_service import (
    RagRetrievalConfig,
    build_local_corpus_index,
    compute_faithfulness_score,
    compute_recall_at_k,
    compute_reciprocal_rank,
    evaluate_rag_live,
    evaluate_rag_local_corpus,
    tune_hybrid_retrieval_local,
)
from app.services.rag_retrieval_service import HybridSearchHit, HybridSearchResponse


def test_metric_calculations_recall_mrr_and_faithfulness():
    """Recall@K, MRR, and faithfulness compute exact deterministic values."""
    retrieved = ["DOC-A", "DOC-A", "DOC-B", "DOC-C"]
    gold = ["DOC-B", "DOC-Z"]

    assert compute_recall_at_k(retrieved, gold, k=5) == 1.0
    assert compute_recall_at_k(retrieved, gold, k=1) == 0.0
    assert compute_reciprocal_rank(retrieved, gold) == 0.5  # DOC-B is rank 2 after dedup
    assert compute_reciprocal_rank(["DOC-X"], gold) == 0.0

    # Faithfulness: trap refused -> 1.0, trap answered -> 0.0
    assert (
        compute_faithfulness_score(
            answer="Non disponible.",
            gold_keywords=["médecine"],
            retrieved_snippets=[],
            is_trap=True,
            refused=True,
            citation_present=False,
        )
        == 1.0
    )
    assert (
        compute_faithfulness_score(
            answer="Oui il y a médecine.",
            gold_keywords=["médecine"],
            retrieved_snippets=[],
            is_trap=True,
            refused=False,
            citation_present=False,
        )
        == 0.0
    )
    # In-corpus with all keywords + citation -> 1.0
    assert (
        compute_faithfulness_score(
            answer="Filières GLID, SDIA et ARSI [Source 1].",
            gold_keywords=["GLID", "SDIA"],
            retrieved_snippets=[],
            is_trap=False,
            refused=False,
            citation_present=True,
        )
        == 1.0
    )
    # Answer omitting gold keywords must NOT inherit credit from retrieved_snippets
    assert (
        compute_faithfulness_score(
            answer="Voici une réponse générique sans les faits clés [Source 1].",
            gold_keywords=["GLID", "SDIA"],
            retrieved_snippets=["Le génie informatique propose GLID, ARSI et SDIA."],
            is_trap=False,
            refused=False,
            citation_present=True,
        )
        == 0.2
    )
    # Grounded answer keywords score higher than ungrounded mentions
    grounded_score = compute_faithfulness_score(
        answer="Filières GLID et SDIA [Source 1].",
        gold_keywords=["GLID", "SDIA"],
        retrieved_snippets=["Parcours GLID, ARSI et SDIA."],
        is_trap=False,
        refused=False,
        citation_present=True,
    )
    ungrounded_score = compute_faithfulness_score(
        answer="Filières GLID et SDIA [Source 1].",
        gold_keywords=["GLID", "SDIA"],
        retrieved_snippets=["Brochure générale du campus."],
        is_trap=False,
        refused=False,
        citation_present=True,
    )
    assert grounded_score == 1.0
    assert ungrounded_score < grounded_score


def test_evaluate_rag_local_corpus_runs_on_real_sa65_and_corpus():
    """Offline corpus evaluator runs on all SA-65 cases and measures real metrics."""
    report = evaluate_rag_local_corpus(
        config=RagRetrievalConfig(dense_weight=0.35, lexical_weight=0.65, rrf_k=60, top_k=5),
    )

    assert report.total_cases >= 40
    assert report.in_corpus_cases >= 30
    assert report.trap_cases >= 7
    assert set(report.by_language.keys()) == {"french", "fusha", "derja", "arabizi"}
    assert 0.0 <= report.recall_at_k <= 1.0
    assert 0.0 <= report.mrr <= 1.0
    assert 0.0 <= report.trap_refusal_rate_pct <= 100.0
    assert report.recall_at_k >= 0.90
    assert report.trap_refusal_rate_pct >= 95.0
    assert report.meets_recall_target is True
    assert report.meets_refusal_target is True
    # Portable repo-relative POSIX dataset path (no local Windows/host absolute paths)
    assert "\\" not in report.dataset_path
    assert report.dataset_path.endswith("backend/tests/data/rag_evaluation_dataset.json")

    # Verify IIT-WEB-ARCHITECTURE-2 chunks are tagged as 'isa' in the local index
    index = build_local_corpus_index(include_seeded_catalog=False)
    archi_chunks = [ch for ch in index if ch.document_code == "IIT-WEB-ARCHITECTURE-2"]
    assert archi_chunks
    assert all(ch.school_code == "isa" for ch in archi_chunks)


def test_concept_grounding_rejects_foyer_trap_without_blocking_general_formations():
    """Boilerplate-only unindexed foyer trap is refused while valid formation queries pass."""
    foyer_trap_retrieval = HybridSearchResponse(
        query=(
            "Quel est le loyer mensuel exact des chambres du foyer universitaire privé "
            "partenaire de l'IIT pour 2026-2027 ?"
        ),
        normalized_query=(
            "loyer mensuel exact chambres foyer universitaire prive partenaire iit 2026 2027"
        ),
        campus_scope="all",
        hits=[
            HybridSearchHit(
                chunk_id=uuid.uuid4(),
                document_id=uuid.uuid4(),
                version_id=uuid.uuid4(),
                source_document="IIT — À propos",
                document_code="IIT-WEB-A-PROPOS",
                school_code="iit",
                category="presentation",
                chunk_index=0,
                snippet="L'IIT est un institut universitaire privé partenaire de NAU (2026-2027).",
                score=0.52,
                dense_score=0.40,
                lexical_score=0.60,
                matched_terms=["universitaire", "prive", "partenaire", "iit", "2026", "2027"],
            )
        ],
        crag_status="LOW_CONFIDENCE",
        has_grounding=True,
        dense_weight=0.55,
        lexical_weight=0.45,
        rrf_k=60,
    )
    assert (
        rag_qa_service.has_sufficient_concept_grounding(
            foyer_trap_retrieval.query, foyer_trap_retrieval
        )
        is False
    )

    valid_formations_retrieval = HybridSearchResponse(
        query="Quelles sont les formations de licence universitaire en 2026-2027 à l'ISB ?",
        normalized_query="formations licence universitaire 2026 2027 isb",
        campus_scope="ISB",
        hits=[
            HybridSearchHit(
                chunk_id=uuid.uuid4(),
                document_id=uuid.uuid4(),
                version_id=uuid.uuid4(),
                source_document="Catalogue ISB",
                document_code="core.program:ISB-LIC-BUSINESS",
                school_code="isb",
                category="programme",
                chunk_index=0,
                snippet="Licence Administration des Affaires à l'ISB.",
                score=0.68,
                dense_score=0.55,
                lexical_score=0.72,
                matched_terms=["licence", "isb"],
            )
        ],
        crag_status="GROUNDED",
        has_grounding=True,
        dense_weight=0.55,
        lexical_weight=0.45,
        rrf_k=60,
    )
    assert (
        rag_qa_service.has_sufficient_concept_grounding(
            valid_formations_retrieval.query, valid_formations_retrieval
        )
        is True
    )


def test_tune_hybrid_retrieval_local_selects_best_config():
    """Grid tuning evaluates candidates and returns the top-scoring configuration."""
    candidates = [
        RagRetrievalConfig(dense_weight=0.55, lexical_weight=0.45, rrf_k=60, top_k=5),
        RagRetrievalConfig(dense_weight=0.35, lexical_weight=0.65, rrf_k=40, top_k=5),
    ]
    best, all_reports = tune_hybrid_retrieval_local(
        candidates=candidates,
        iit_corpus_only=True,
    )

    assert len(all_reports) == 2
    assert best in all_reports
    assert best.recall_at_k >= 0.85


@pytest.mark.asyncio
async def test_evaluate_rag_live_with_mocked_retrieval_and_qa():
    """evaluate_rag_live integrates cleanly with SA-61 and SA-63 async services."""
    mock_db = MagicMock()

    async def fake_search(db, query, **kwargs):
        q_low = query.lower()
        is_trap_query = "médecine" in q_low or "aviation" in q_low or "loyer" in q_low
        if is_trap_query:
            return HybridSearchResponse(
                query=query,
                normalized_query=query,
                campus_scope="all",
                hits=[],
                crag_status="NO_MATCH",
                has_grounding=False,
                dense_weight=0.55,
                lexical_weight=0.45,
                rrf_k=60,
            )
        hit = HybridSearchHit(
            chunk_id=uuid.uuid4(),
            document_id=uuid.uuid4(),
            version_id=uuid.uuid4(),
            source_document="Brochure IIT",
            document_code="IIT-WEB-FILIERES-INGENIEUR-GENIE-INFORMATIQUE-2",
            school_code="iit",
            category="programme",
            chunk_index=0,
            snippet="GLID, ARSI, SDIA accrédité ASIIN Euro-Inf.",
            score=0.88,
        )
        return HybridSearchResponse(
            query=query,
            normalized_query=query,
            campus_scope="IIT",
            hits=[hit],
            crag_status="GROUNDED",
            has_grounding=True,
            dense_weight=0.55,
            lexical_weight=0.45,
            rrf_k=60,
        )

    seen_qa_kwargs: list[dict] = []

    async def fake_qa(db, payload, **kwargs):
        seen_qa_kwargs.append(kwargs)
        q_low = payload.question.lower()
        is_trap_query = "médecine" in q_low or "aviation" in q_low or "loyer" in q_low
        if is_trap_query:
            return RagAskResponse(
                question=payload.question,
                normalized_query=payload.question,
                answer="Information absente du corpus.",
                campus_scope="all",
                detected_language="fr",
                detected_dialect="French",
                crag_status="NO_MATCH",
                has_grounding=False,
                refused=True,
                citations=[],
                provider="guardrail",
                model_used="deterministic-rules",
            )
        return RagAskResponse(
            question=payload.question,
            normalized_query=payload.question,
            answer="GLID, ARSI, SDIA accrédité ASIIN Euro-Inf [Source 1].",
            campus_scope="IIT",
            detected_language="fr",
            detected_dialect="French",
            crag_status="GROUNDED",
            has_grounding=True,
            refused=False,
            provider="ollama",
            model_used="aya-expanse:8b",
            citations=[
                RagCitation(
                    index=1,
                    chunk_id=str(uuid.uuid4()),
                    document_id=str(uuid.uuid4()),
                    source_document="Brochure IIT",
                    document_code="IIT-WEB-FILIERES-INGENIEUR-GENIE-INFORMATIQUE-2",
                    school_code="iit",
                    snippet="GLID, ARSI, SDIA accrédité ASIIN Euro-Inf.",
                    relevance_score=0.88,
                )
            ],
        )

    with (
        patch(
            "app.services.rag_retrieval_service.search_knowledge_base",
            new=AsyncMock(side_effect=fake_search),
        ),
        patch(
            "app.services.rag_qa_service.answer_rag_question",
            new=AsyncMock(side_effect=fake_qa),
        ),
    ):
        custom_cfg = RagRetrievalConfig(
            dense_weight=0.35, lexical_weight=0.65, rrf_k=40, top_k=5
        )
        report = await evaluate_rag_live(mock_db, config=custom_cfg)

    assert report.mode == "live_pgvector"
    assert report.total_cases >= 40
    assert report.citation_presence_pct == 100.0
    assert report.trap_refusal_rate_pct == 100.0
    assert seen_qa_kwargs
    assert all(kw.get("precomputed_retrieval") is not None for kw in seen_qa_kwargs)
    assert all(kw.get("dense_weight") == 0.35 for kw in seen_qa_kwargs)
    assert all(kw.get("lexical_weight") == 0.65 for kw in seen_qa_kwargs)
    assert all(kw.get("rrf_k") == 40 for kw in seen_qa_kwargs)
