"""Unit & integration tests for SA-61 hybrid RAG retrieval (pgvector + FTS + RRF + CRAG)."""

from __future__ import annotations

import math
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy.dialects import postgresql

from app.core.config import settings
from app.models.documents_rag import KnowledgeChunk
from app.services import embedding_service as emb_svc
from app.services import llm_service
from app.services import rag_retrieval_service as rag_svc
from app.services.chunking_service import ChunkingConfig, chunk_extraction_result
from app.services.document_extractor_service import extract_document


def _compile_pg_sql(stmt: Any) -> tuple[str, dict[str, Any]]:
    """Compile a SQLAlchemy statement using the PostgreSQL dialect and return (sql, params)."""
    compiled = stmt.compile(dialect=postgresql.dialect())
    return str(compiled), dict(compiled.params)


def _flatten_param_values(params: dict[str, Any]) -> list[Any]:
    flat: list[Any] = []
    for val in params.values():
        if isinstance(val, (list, tuple, set)):
            flat.extend(val)
        else:
            flat.append(val)
    return flat


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na > 0.0 and nb > 0.0 else 0.0


def _make_chunk_row(
    *,
    content: str,
    school: str,
    title: str,
    code: str,
    section_ref: str | None = None,
    page_number: int | None = 1,
    chunk_index: int = 0,
    category: str = "brochure",
) -> tuple[KnowledgeChunk, str, str, str, str]:
    doc_id = uuid.uuid4()
    ver_id = uuid.uuid4()
    chunk = KnowledgeChunk(
        id=uuid.uuid4(),
        document_id=doc_id,
        version_id=ver_id,
        chunk_index=chunk_index,
        content=content,
        section_ref=section_ref,
        token_count=max(1, len(content.split())),
        embedding=[0.05] * 1024,
        chunk_metadata={
            "school_code": school,
            "document_code": code,
            "source_title": title,
            "page_number": page_number,
        },
        is_active=True,
    )
    return chunk, title, code, school, category


class FakeHybridSession:
    """Async session double distinguishing pgvector dense SQL vs PostgreSQL FTS lexical SQL."""

    def __init__(
        self,
        *,
        dense_rows: list[tuple[Any, ...]] | None = None,
        lexical_rows: list[tuple[Any, ...]] | None = None,
    ) -> None:
        self.dense_rows = dense_rows or []
        self.lexical_rows = lexical_rows or []
        self.executed: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, stmt: Any) -> Any:
        sql, params = _compile_pg_sql(stmt)
        self.executed.append((sql, params))
        res = MagicMock()
        if "ts_rank_cd" in sql or "to_tsquery" in sql:
            res.all.return_value = list(self.lexical_rows)
        else:
            res.all.return_value = list(self.dense_rows)
        return res


def test_preprocess_rag_query_multilingual_and_nau_terms():
    """Verify FR, Arabizi, Arabic (with prefixes), NAU term extraction, and tsquery safety."""
    # 1. French official acronyms
    fr = rag_svc.preprocess_rag_query(
        "Bonjour, quelles sont les conditions d'accès à la filière GLID et Passerelle à l'IIT ?"
    )
    assert "glid" in fr.detected_nau_terms
    assert "passerelle" in fr.detected_nau_terms
    assert "iit" in fr.detected_nau_terms
    assert fr.fts_query_expr is not None
    assert "bonjour" not in fr.fts_tokens
    assert "glid" in fr.fts_tokens

    # 2. Arabizi + unaccented French
    arabizi = rag_svc.preprocess_rag_query(
        "3aslema bellehi n7eb na3ref 3la cycle prepa w SDIA fel IIT"
    )
    assert "prepa" in arabizi.detected_nau_terms
    assert "sdia" in arabizi.detected_nau_terms
    assert "iit" in arabizi.detected_nau_terms
    assert "préparatoire" in arabizi.expanded_terms
    assert "prépa" in arabizi.fts_tokens

    # 3. Tunisian Derja / Arabic with definite articles and prepositions (ال، ب)
    ar = rag_svc.preprocess_rag_query("شنوة شروط التسجيل في الهندسة الإعلامية بصفاقس ؟")
    assert "ingénieur" in ar.expanded_terms
    assert "génie" in ar.expanded_terms
    assert "informatique" in ar.expanded_terms
    assert "inscription" in ar.expanded_terms
    assert "sfax" in ar.expanded_terms
    assert "ingenieur" in ar.detected_nau_terms

    # 4. tsquery operator injection sanitization
    unsafe = rag_svc.preprocess_rag_query("GLID; DROP TABLE chunks -- | & ! ( ) ':*")
    assert unsafe.fts_query_expr is not None
    for tok in unsafe.fts_tokens:
        assert all(ch not in tok for ch in ";|&!()':*-")


def test_fuse_dense_and_lexical_hits_rrf_ranking_and_acronym_boost():
    """Verify dual-channel RRF + NAU acronym boost ranks true hybrid match above single-channel."""
    prepared = rag_svc.preprocess_rag_query("Filière GLID Génie Logiciel IIT")

    chunk_glid, t1, c1, s1, cat1 = _make_chunk_row(
        content="La filière GLID (Génie Logiciel et Informatique Décisionnelle) à l'IIT Sfax.",
        school="iit",
        title="Brochure Ingénieur IIT",
        code="IIT-ING",
        section_ref="Filière GLID",
        page_number=4,
    )
    chunk_generic, t2, c2, s2, cat2 = _make_chunk_row(
        content="Présentation générale du campus universitaire et de la vie étudiante.",
        school="iit",
        title="Guide Campus IIT",
        code="IIT-GUIDE",
        section_ref="Vie étudiante",
        page_number=1,
    )
    chunk_lexical_only, t3, c3, s3, cat3 = _make_chunk_row(
        content="Mention brève du diplôme d'ingénieur et des projets étudiants en génie logiciel.",
        school="iit",
        title="FAQ IIT",
        code="IIT-FAQ",
        section_ref="Projets",
        page_number=2,
    )

    dense_hits = [
        emb_svc.VectorSearchHit(
            chunk_id=chunk_generic.id,
            document_id=chunk_generic.document_id,
            version_id=chunk_generic.version_id,
            school_code=s2,
            category=cat2,
            source_title=t2,
            document_code=c2,
            section_ref=chunk_generic.section_ref,
            page_number=1,
            chunk_index=0,
            snippet=chunk_generic.content,
            cosine_score=0.70,
            metadata={},
        ),
        emb_svc.VectorSearchHit(
            chunk_id=chunk_glid.id,
            document_id=chunk_glid.document_id,
            version_id=chunk_glid.version_id,
            school_code=s1,
            category=cat1,
            source_title=t1,
            document_code=c1,
            section_ref=chunk_glid.section_ref,
            page_number=4,
            chunk_index=0,
            snippet=chunk_glid.content,
            cosine_score=0.68,
            metadata={},
        ),
    ]
    lexical_hits = [
        rag_svc.LexicalSearchHit(
            chunk_id=chunk_glid.id,
            document_id=chunk_glid.document_id,
            version_id=chunk_glid.version_id,
            school_code=s1,
            category=cat1,
            source_title=t1,
            document_code=c1,
            section_ref=chunk_glid.section_ref,
            page_number=4,
            chunk_index=0,
            snippet=chunk_glid.content,
            raw_fts_rank=0.31,
            lexical_score=0.92,
            matched_terms=["filiere", "glid", "genie", "logiciel", "iit"],
            metadata={},
        ),
        rag_svc.LexicalSearchHit(
            chunk_id=chunk_lexical_only.id,
            document_id=chunk_lexical_only.document_id,
            version_id=chunk_lexical_only.version_id,
            school_code=s3,
            category=cat3,
            source_title=t3,
            document_code=c3,
            section_ref=chunk_lexical_only.section_ref,
            page_number=2,
            chunk_index=0,
            snippet=chunk_lexical_only.content,
            raw_fts_rank=0.14,
            lexical_score=0.45,
            matched_terms=["genie", "logiciel"],
            metadata={},
        ),
    ]

    fused = rag_svc.fuse_dense_and_lexical_hits(
        prepared=prepared,
        dense_hits=dense_hits,
        lexical_hits=lexical_hits,
        dense_weight=0.55,
        lexical_weight=0.45,
        rrf_k=60,
    )

    assert len(fused) == 3
    assert fused[0].chunk_id == chunk_glid.id
    assert fused[0].source_document == "Brochure Ingénieur IIT"
    assert fused[0].acronym_boost > 0.0
    assert fused[0].score > fused[1].score
    assert 0.0 <= fused[0].score <= 1.0


@pytest.mark.asyncio
async def test_search_knowledge_base_sql_filters_and_school_isolation(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify both dense and lexical SQL queries enforce PUBLISHED, is_active, and school scope."""
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "mock")

    chunk_isb, title, code, school, category = _make_chunk_row(
        content="Licence en Finance et Comptabilité à l'ISB (International School of Business).",
        school="isb",
        title="Brochure ISB Licences",
        code="ISB-LIC-01",
        section_ref="Finance & Comptabilité",
        page_number=3,
    )
    fake_db = FakeHybridSession(
        dense_rows=[(chunk_isb, title, code, school, category, 0.22)],
        lexical_rows=[(chunk_isb, title, code, school, category, 0.28)],
    )

    resp = await rag_svc.search_knowledge_base(
        fake_db,  # type: ignore[arg-type]
        "Licence Finance ISB",
        campus_scope="ISB",
        top_k=5,
        include_nau_common=False,
    )

    assert len(fake_db.executed) == 2
    for sql, params in fake_db.executed:
        assert "knowledge.chunks.is_active IS true" in sql
        assert "core.documents.status =" in sql
        assert "PUBLISHED" in params.values()
        flat_vals = _flatten_param_values(params)
        assert "isb" in flat_vals
        assert "nau_common" not in flat_vals

    assert resp.campus_scope == "ISB"
    assert resp.crag_status == "GROUNDED"
    assert resp.has_grounding is True
    assert len(resp.hits) == 1
    hit = resp.hits[0]
    assert hit.chunk_id == chunk_isb.id
    assert hit.document_id == chunk_isb.document_id
    assert hit.source_document == "Brochure ISB Licences"
    assert hit.school_code == "isb"
    assert hit.page_number == 3
    assert hit.section_ref == "Finance & Comptabilité"
    assert "Finance" in hit.snippet
    assert 0.55 <= hit.score <= 1.0

    # Verify campus_scope="IIT" with include_nau_common=True includes both 'iit' and 'nau_common'
    fake_db_iit = FakeHybridSession(dense_rows=[], lexical_rows=[])
    await rag_svc.search_knowledge_base(
        fake_db_iit,  # type: ignore[arg-type]
        "Cycle Préparatoire IIT",
        campus_scope="IIT",
        include_nau_common=True,
    )
    assert len(fake_db_iit.executed) == 2
    for _, params in fake_db_iit.executed:
        flat_vals = _flatten_param_values(params)
        assert "iit" in flat_vals
        assert "nau_common" in flat_vals

    # Verify campus_scope="all" applies no school IN clause
    fake_db_all = FakeHybridSession(dense_rows=[], lexical_rows=[])
    resp_all = await rag_svc.search_knowledge_base(
        fake_db_all,  # type: ignore[arg-type]
        "Architecture ISA",
        campus_scope="all",
    )
    assert resp_all.campus_scope == "all"
    for sql, _ in fake_db_all.executed:
        assert "core.documents.school IN" not in sql


@pytest.mark.asyncio
async def test_hybrid_search_to_chat_context_chunks_and_llm_citations_interop(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify SA-61 output plugs directly into llm_service._build_citations() for SA-62 / SA-63."""
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "mock")

    chunk_iit, title, code, school, category = _make_chunk_row(
        content="Passerelle Bac+3 vers le cycle ingénieur SDIA à l'IIT Sfax.",
        school="iit",
        title="Règlement Passerelle IIT",
        code="IIT-PASS-01",
        section_ref="Admission Passerelle",
        page_number=5,
    )
    fake_db = FakeHybridSession(
        dense_rows=[(chunk_iit, title, code, school, category, 0.18)],
        lexical_rows=[(chunk_iit, title, code, school, category, 0.30)],
    )

    resp = await rag_svc.search_knowledge_base(
        fake_db,  # type: ignore[arg-type]
        "Passerelle Bac+3 SDIA IIT",
        campus_scope="IIT",
    )
    context_chunks = resp.to_chat_context_chunks()
    citations = llm_service._build_citations(context_chunks)

    assert len(citations) == 1
    cit = citations[0]
    assert cit.chunk_id == str(chunk_iit.id)
    assert cit.documentTitle == "Règlement Passerelle IIT"
    assert cit.source_document == "Règlement Passerelle IIT"
    assert cit.school == "IIT"
    assert cit.section == "Admission Passerelle"
    assert cit.page == 5
    assert "SDIA" in (cit.snippet or "")


@pytest.mark.asyncio
async def test_crag_gate_grounded_low_confidence_and_no_match_traps(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify CRAG gate separates GROUNDED, LOW_CONFIDENCE, and NO_MATCH on out-of-corpus traps."""
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "mock")

    chunk, title, code, school, category = _make_chunk_row(
        content="Présentation du cycle préparatoire intégré à l'IIT Sfax.",
        school="iit",
        title="Brochure Prépa IIT",
        code="IIT-PREPA",
        page_number=1,
    )

    # 1. Out-of-corpus trap -> very low cosine (distance 0.92 => cosine 0.08), 0 lexical -> NO_MATCH
    trap_db = FakeHybridSession(
        dense_rows=[(chunk, title, code, school, category, 0.92)],
        lexical_rows=[],
    )
    trap_resp = await rag_svc.search_knowledge_base(
        trap_db,  # type: ignore[arg-type]
        "Faculté de médecine et pharmacie bourse 100% garantie",
        campus_scope="all",
        min_score=0.25,
    )
    assert trap_resp.hits == []
    assert trap_resp.crag_status == "NO_MATCH"
    assert trap_resp.has_grounding is False

    # 2. Out-of-corpus trap with weak incidental 1-word overlap in both channels -> still NO_MATCH
    incidental_db = FakeHybridSession(
        dense_rows=[(chunk, title, code, school, category, 0.84)],  # cosine = 0.16
        lexical_rows=[(chunk, title, code, school, category, 0.05)],  # incidental 1-word match
    )
    incidental_resp = await rag_svc.search_knowledge_base(
        incidental_db,  # type: ignore[arg-type]
        "Faculté de médecine dentaire pharmacie droit pénal",
        campus_scope="all",
        min_score=0.25,
    )
    assert incidental_resp.hits == []
    assert incidental_resp.crag_status == "NO_MATCH"
    assert incidental_resp.has_grounding is False

    # 3. Moderate match -> passes min_score=0.25, below strong=0.55 -> LOW_CONFIDENCE
    weak_db = FakeHybridSession(
        dense_rows=[(chunk, title, code, school, category, 0.55)],  # cosine = 0.45
        lexical_rows=[],
    )
    weak_resp = await rag_svc.search_knowledge_base(
        weak_db,  # type: ignore[arg-type]
        "Calendrier des examens semestriels",
        campus_scope="all",
        min_score=0.25,
        strong_score_threshold=0.55,
    )
    assert len(weak_resp.hits) == 1
    assert weak_resp.crag_status == "LOW_CONFIDENCE"
    assert weak_resp.has_grounding is True


@pytest.mark.asyncio
async def test_cross_encoder_reranker_callable_and_http_fallback(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify callable reranker reorders hits and HTTP reranker falls back cleanly on error."""
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "mock")

    c1, t1, code1, s1, cat1 = _make_chunk_row(
        content="Filière ARSI Réseaux et Cybersécurité à l'IIT.",
        school="iit",
        title="Brochure ARSI",
        code="IIT-ARSI",
        page_number=2,
    )
    c2, t2, code2, s2, cat2 = _make_chunk_row(
        content="Cycle Ingénieur ARSI : programme détaillé, stages et débouchés cybersécurité.",
        school="iit",
        title="Programme Détaillé ARSI",
        code="IIT-ARSI-PROG",
        page_number=6,
    )
    fake_db = FakeHybridSession(
        dense_rows=[
            (c1, t1, code1, s1, cat1, 0.15),
            (c2, t2, code2, s2, cat2, 0.25),
        ],
        lexical_rows=[
            (c1, t1, code1, s1, cat1, 0.30),
            (c2, t2, code2, s2, cat2, 0.22),
        ],
    )

    async def fake_reranker(query: str, docs: list[str]) -> list[float]:
        assert "ARSI" in query
        return [0.30 if "détaillé" not in d else 0.96 for d in docs]

    resp = await rag_svc.search_knowledge_base(
        fake_db,  # type: ignore[arg-type]
        "Programme détaillé ARSI",
        campus_scope="IIT",
        reranker=fake_reranker,
    )
    assert resp.reranker_used is True
    assert resp.hits[0].chunk_id == c2.id
    assert resp.hits[0].rerank_score == 0.96

    # Explicit enable_rerank=False disables callable
    resp_disabled = await rag_svc.search_knowledge_base(
        fake_db,  # type: ignore[arg-type]
        "Programme détaillé ARSI",
        campus_scope="IIT",
        reranker=fake_reranker,
        enable_rerank=False,
    )
    assert resp_disabled.reranker_used is False
    assert resp_disabled.hits[0].rerank_score is None

    # HTTP reranker transport failure gracefully falls back to RRF ranking
    monkeypatch.setattr(settings, "RERANKER_BASE_URL", "http://localhost:9999")

    class FailingClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FailingClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, *args: Any, **kwargs: Any) -> Any:
            raise httpx.ConnectError("reranker unavailable")

    monkeypatch.setattr(httpx, "AsyncClient", FailingClient)
    resp_fallback = await rag_svc.search_knowledge_base(
        fake_db,  # type: ignore[arg-type]
        "Programme détaillé ARSI",
        campus_scope="IIT",
        enable_rerank=True,
    )
    assert resp_fallback.reranker_used is False
    assert len(resp_fallback.hits) == 2


@pytest.mark.asyncio
async def test_tunable_weights_and_input_validation(monkeypatch: pytest.MonkeyPatch):
    """Verify SA-66 weight sweeps (dense-only / lexical-only) and strict argument validation."""
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "mock")

    fake_db = FakeHybridSession()
    await rag_svc.search_knowledge_base(
        fake_db,  # type: ignore[arg-type]
        "GLID IIT",
        dense_weight=0.0,
        lexical_weight=1.0,
    )
    assert len(fake_db.executed) == 1
    assert "to_tsquery" in fake_db.executed[0][0]

    fake_db_dense = FakeHybridSession()
    await rag_svc.search_knowledge_base(
        fake_db_dense,  # type: ignore[arg-type]
        "GLID IIT",
        dense_weight=1.0,
        lexical_weight=0.0,
    )
    assert len(fake_db_dense.executed) == 1
    assert "to_tsquery" not in fake_db_dense.executed[0][0]

    with pytest.raises(ValueError, match="non-empty"):
        await rag_svc.search_knowledge_base(fake_db, "   ")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Invalid school_scope"):
        await rag_svc.search_knowledge_base(
            fake_db,  # type: ignore[arg-type]
            "GLID",
            campus_scope="HARVARD",
        )
    with pytest.raises(ValueError, match="top_k"):
        await rag_svc.search_knowledge_base(fake_db, "GLID", top_k=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="min_score"):
        await rag_svc.search_knowledge_base(
            fake_db,  # type: ignore[arg-type]
            "GLID",
            min_score=1.2,
        )
    with pytest.raises(ValueError, match="dense_weight"):
        await rag_svc.search_knowledge_base(
            fake_db,  # type: ignore[arg-type]
            "GLID",
            dense_weight=0.0,
            lexical_weight=0.0,
        )
    with pytest.raises(ValueError, match="rrf_k"):
        await rag_svc.search_knowledge_base(fake_db, "GLID", rrf_k=0)  # type: ignore[arg-type]


def test_sa52_sa53_sa54_sa61_real_iit_corpus_hybrid_pipeline():
    """End-to-end check on real scraped iit.tn docs verifying SA-52 -> SA-53 -> SA-54 -> SA-61."""
    corpus_dir = Path(__file__).resolve().parents[1] / "data" / "corpus" / "iit"
    gi_path = corpus_dir / "filieres-ingenieur__genie-informatique-2.md"
    prepa_path = corpus_dir / "prepa.md"
    cyber_path = corpus_dir / "reseaux-et-cybersecurite.md"
    assert gi_path.exists() and prepa_path.exists() and cyber_path.exists()

    corpus_specs = [
        (gi_path, "IIT-GI", "Génie Informatique IIT"),
        (prepa_path, "IIT-PREPA", "Cycle Préparatoire Intégré IIT"),
        (cyber_path, "IIT-CYBER", "Réseaux et Cybersécurité IIT"),
    ]

    indexed_chunks: list[tuple[KnowledgeChunk, str, str, list[float]]] = []
    for path, doc_code, title in corpus_specs:
        extracted = extract_document(path.read_bytes(), "text/markdown", path.name)
        chunks = chunk_extraction_result(
            extracted,
            school_code="iit",
            document_title=title,
            document_code=doc_code,
            config=ChunkingConfig(chunk_size=512, chunk_overlap=64),
        )
        doc_id = uuid.uuid4()
        ver_id = uuid.uuid4()
        for ch in chunks:
            vec = emb_svc.generate_deterministic_mock_embedding(ch.content, dimension=1024)
            row = KnowledgeChunk(
                id=uuid.uuid4(),
                document_id=doc_id,
                version_id=ver_id,
                chunk_index=ch.chunk_index,
                content=ch.content,
                section_ref=ch.section_ref,
                token_count=ch.token_count,
                embedding=vec,
                chunk_metadata=ch.metadata,
                is_active=True,
            )
            indexed_chunks.append((row, title, doc_code, vec))

    # Query in Tunisian Derja / Arabic for Génie Informatique
    prepared = rag_svc.preprocess_rag_query("شنوة الهندسة الإعلامية في IIT ؟")
    q_vec = emb_svc.generate_deterministic_mock_embedding(prepared.dense_query, dimension=1024)

    dense_hits = sorted(
        [
            emb_svc.VectorSearchHit(
                chunk_id=row.id,
                document_id=row.document_id,
                version_id=row.version_id,
                school_code="iit",
                category="brochure",
                source_title=title,
                document_code=code,
                section_ref=row.section_ref,
                page_number=1,
                chunk_index=row.chunk_index,
                snippet=row.content,
                cosine_score=round(_cosine(q_vec, vec), 4),
                metadata={},
            )
            for row, title, code, vec in indexed_chunks
        ],
        key=lambda h: h.cosine_score,
        reverse=True,
    )

    lexical_hits: list[rag_svc.LexicalSearchHit] = []
    for row, title, code, _ in indexed_chunks:
        cov, terms = rag_svc._compute_concept_coverage(
            prepared,
            content=row.content,
            title=title,
            section_ref=row.section_ref,
        )
        if cov > 0.0:
            lexical_hits.append(
                rag_svc.LexicalSearchHit(
                    chunk_id=row.id,
                    document_id=row.document_id,
                    version_id=row.version_id,
                    school_code="iit",
                    category="brochure",
                    source_title=title,
                    document_code=code,
                    section_ref=row.section_ref,
                    page_number=1,
                    chunk_index=row.chunk_index,
                    snippet=row.content,
                    raw_fts_rank=round(0.30 * cov, 4),
                    lexical_score=round(cov, 4),
                    matched_terms=terms,
                    metadata={},
                )
            )
    lexical_hits.sort(key=lambda h: h.lexical_score, reverse=True)

    fused = rag_svc.fuse_dense_and_lexical_hits(
        prepared=prepared,
        dense_hits=dense_hits,
        lexical_hits=lexical_hits,
        dense_weight=0.55,
        lexical_weight=0.45,
        rrf_k=60,
    )
    assert fused[0].document_code == "IIT-GI"
    assert fused[0].score >= 0.55
