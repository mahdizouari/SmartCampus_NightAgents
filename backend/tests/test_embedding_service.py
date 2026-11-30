"""Unit & integration tests for SA-54 embeddings, pgvector indexing, and Ollama LLM/VLM upgrades."""

from __future__ import annotations

import math
import uuid
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import HTTPException

from app.core.config import settings
from app.models.documents_rag import (
    DEFAULT_EMBEDDING_DIMENSION,
    CorpusDocument,
    CorpusDocumentVersion,
    KnowledgeChunk,
)
from app.services import embedding_service as emb_svc


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb)


class FakeEmbeddingSession:
    """Lightweight async session double verifying batch KnowledgeChunk persistence & search."""

    def __init__(self) -> None:
        self.added: list[Any] = []
        self.executed: list[Any] = []
        self.flushed = False
        self.committed = False
        self.search_rows: list[tuple[Any, ...]] = []
        self.deactivated_rowcount = 0

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushed = True

    async def commit(self) -> None:
        self.committed = True

    async def execute(self, stmt: Any) -> Any:
        self.executed.append(stmt)
        sql = str(stmt)
        res = MagicMock()
        if sql.lstrip().upper().startswith("UPDATE"):
            res.rowcount = self.deactivated_rowcount
        elif sql.lstrip().upper().startswith("SELECT"):
            res.all.return_value = list(self.search_rows)
        else:
            res.rowcount = 0
        return res


def test_deterministic_mock_embedding_dimension_and_semantic_overlap():
    """Verify CI-safe mock vectors have exact 1024d, unit L2 norm, and preserve lexical overlap."""
    assert DEFAULT_EMBEDDING_DIMENSION == 1024
    v1 = emb_svc.generate_deterministic_mock_embedding(
        "Cycle Ingénieur Génie Logiciel GLID IIT Sfax"
    )
    v2 = emb_svc.generate_deterministic_mock_embedding(
        "Conditions admission Génie Logiciel GLID IIT"
    )
    v3 = emb_svc.generate_deterministic_mock_embedding(
        "Finance Comptabilité Audit ISB Business"
    )

    assert len(v1) == 1024
    assert math.isclose(sum(x * x for x in v1), 1.0, rel_tol=1e-6)
    assert v1 == emb_svc.generate_deterministic_mock_embedding(
        "Cycle Ingénieur Génie Logiciel GLID IIT Sfax"
    )
    assert _cosine(v1, v2) > _cosine(v1, v3)


def test_validate_embedding_vector_rejects_bad_dimension_nan_and_zero():
    """Verify strict vector validation prevents corrupt pgvector inserts."""
    with pytest.raises(ValueError, match="dimension mismatch"):
        emb_svc.validate_embedding_vector([0.1] * 1536, expected_dimension=1024)

    bad_nan = [0.1] * 1024
    bad_nan[7] = float("nan")
    with pytest.raises(ValueError, match="Non-finite"):
        emb_svc.validate_embedding_vector(bad_nan, expected_dimension=1024)

    with pytest.raises(ValueError, match="Zero-norm"):
        emb_svc.validate_embedding_vector([0.0] * 1024, expected_dimension=1024)


@pytest.mark.asyncio
async def test_embed_texts_keyless_ollama_success(monkeypatch: pytest.MonkeyPatch):
    """Verify EMBEDDING_PROVIDER=ollama calls /embeddings without Authorization header."""
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "ollama")
    monkeypatch.setattr(settings, "EMBEDDING_BASE_URL", "http://host.docker.internal:11434/v1")
    monkeypatch.setattr(settings, "EMBEDDING_API_KEY", "")
    monkeypatch.setattr(settings, "EMBEDDING_MODEL", "bge-m3")
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSION", 1024)

    captured: dict[str, Any] = {}
    vec_a = [0.05] * 1024
    vec_b = [0.08] * 1024

    class DummyClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> DummyClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, headers: dict[str, str], json: dict[str, Any]) -> Any:
            captured["url"] = url
            captured["headers"] = headers
            captured["json"] = json
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {
                "model": "bge-m3",
                "data": [
                    {"index": 1, "embedding": vec_b},
                    {"index": 0, "embedding": vec_a},
                ],
            }
            return resp

    monkeypatch.setattr(httpx, "AsyncClient", DummyClient)
    vectors, provider_used, model_used = await emb_svc.embed_texts(
        ["Premier chunk", "Second chunk"]
    )

    assert captured["url"] == "http://host.docker.internal:11434/v1/embeddings"
    assert "Authorization" not in captured["headers"]
    assert captured["json"] == {"model": "bge-m3", "input": ["Premier chunk", "Second chunk"]}
    assert provider_used == "ollama"
    assert model_used == "bge-m3"
    assert vectors == [vec_a, vec_b]


@pytest.mark.asyncio
async def test_embed_texts_fallback_and_strict_mode(monkeypatch: pytest.MonkeyPatch):
    """Verify mock fallback on transport error and strict 502 when fallback is disabled."""
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "ollama")
    monkeypatch.setattr(settings, "EMBEDDING_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setattr(settings, "EMBEDDING_FALLBACK_TO_MOCK", True)

    async def _raise_http(*args: Any, **kwargs: Any) -> Any:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx.AsyncClient, "post", _raise_http)
    vectors, provider_used, _ = await emb_svc.embed_texts(["Brochure IIT"])
    assert provider_used == "mock"
    assert len(vectors[0]) == 1024

    monkeypatch.setattr(settings, "EMBEDDING_FALLBACK_TO_MOCK", False)
    with pytest.raises(HTTPException) as exc_info:
        await emb_svc.embed_texts(["Brochure IIT"])
    assert exc_info.value.status_code == 502


@pytest.mark.asyncio
async def test_index_version_chunks_persists_metadata_and_deactivates_old(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify SA-54 batch persistence populates knowledge.chunks with school/page metadata."""
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "mock")
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSION", 1024)

    doc_id = uuid.uuid4()
    ver_id = uuid.uuid4()
    prog_id = uuid.uuid4()
    doc = CorpusDocument(
        id=doc_id,
        code="IIT_GUIDE_2026",
        title="Guide Officiel IIT",
        school="iit",
        category="curriculum",
        target_program_id=prog_id,
        status="PUBLISHED",
        created_by=uuid.uuid4(),
    )
    ver = CorpusDocumentVersion(
        id=ver_id,
        document_id=doc_id,
        version_number=2,
        file_name="guide_iit_v2.pdf",
        file_path_storage="knowledge/iit/IIT_GUIDE_2026/v2/guide_iit_v2.pdf",
        mime_type="application/pdf",
        file_size_bytes=4096,
        file_hash_sha256="a" * 64,
        uploaded_by=uuid.uuid4(),
        is_active=True,
    )

    fake_db = FakeEmbeddingSession()
    fake_db.deactivated_rowcount = 3

    result = await emb_svc.index_version_chunks(
        fake_db,  # type: ignore[arg-type]
        document=doc,
        version=ver,
        chunks=[
            emb_svc.ChunkInput(
                chunk_index=0,
                content="Le cycle préparatoire intégré à l'IIT dure 2 ans.",
                token_count=12,
                section_ref="Cycle Préparatoire",
                page_number=3,
            ),
            emb_svc.ChunkInput(
                chunk_index=1,
                content="Le cycle ingénieur GLID forme des ingénieurs en génie logiciel.",
                token_count=14,
                section_title="Filière GLID",
                page_number=7,
            ),
        ],
        activate=True,
        replace_existing=True,
        commit=True,
    )

    assert result.chunks_indexed == 2
    assert result.total_tokens == 26
    assert result.embedding_dimension == 1024
    assert result.previous_chunks_deactivated == 3
    assert fake_db.flushed is True
    assert fake_db.committed is True
    assert len(fake_db.added) == 2

    first_chunk: KnowledgeChunk = fake_db.added[0]
    assert first_chunk.document_id == doc_id
    assert first_chunk.version_id == ver_id
    assert first_chunk.program_id == prog_id
    assert first_chunk.is_active is True
    assert len(first_chunk.embedding) == 1024
    assert first_chunk.chunk_metadata["school_code"] == "iit"
    assert first_chunk.chunk_metadata["source_title"] == "Guide Officiel IIT"
    assert first_chunk.chunk_metadata["page_number"] == 3
    assert first_chunk.chunk_metadata["section_ref"] == "Cycle Préparatoire"


@pytest.mark.asyncio
async def test_search_chunks_dense_school_filtering_and_min_score(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify Classic Dense RAG applies school-scope pgvector filtering and min_score."""
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "mock")
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSION", 1024)

    doc_id = uuid.uuid4()
    ver_id = uuid.uuid4()
    chunk_hit = KnowledgeChunk(
        id=uuid.uuid4(),
        document_id=doc_id,
        version_id=ver_id,
        chunk_index=0,
        content="Passerelle Licence Informatique vers Cycle Ingénieur IIT.",
        section_ref="Passerelles",
        token_count=10,
        embedding=emb_svc.generate_deterministic_mock_embedding("Passerelle IIT", dimension=1024),
        chunk_metadata={"page_number": 5, "school_code": "iit"},
        is_active=True,
    )
    chunk_low = KnowledgeChunk(
        id=uuid.uuid4(),
        document_id=doc_id,
        version_id=ver_id,
        chunk_index=1,
        content="Règlement intérieur parking.",
        section_ref="Campus",
        token_count=6,
        embedding=emb_svc.generate_deterministic_mock_embedding("Parking", dimension=1024),
        chunk_metadata={"page_number": 12, "school_code": "nau_common"},
        is_active=True,
    )

    fake_db = FakeEmbeddingSession()
    fake_db.search_rows = [
        (chunk_hit, "Brochure IIT", "IIT_BROCHURE", "iit", "admission_rules", 0.12),
        (chunk_low, "Règlement NAU", "NAU_REG", "nau_common", "reglement", 0.85),
    ]

    hits = await emb_svc.search_chunks_dense(
        fake_db,  # type: ignore[arg-type]
        query="passerelle licence ingénieur IIT",
        school_scope="IIT",
        top_k=5,
        min_score=0.30,
    )

    assert len(hits) == 1
    assert hits[0].school_code == "iit"
    assert hits[0].source_title == "Brochure IIT"
    assert hits[0].page_number == 5
    assert hits[0].cosine_score == pytest.approx(0.88)

    executed_sql = str(fake_db.executed[0])
    assert "knowledge.chunks" in executed_sql
    assert "core.documents.school IN" in executed_sql

    with pytest.raises(ValueError, match="Invalid school_scope"):
        await emb_svc.search_chunks_dense(
            fake_db,  # type: ignore[arg-type]
            query="test",
            school_scope="invalid_school",
        )


def test_embedding_health_defaults_to_host_ollama(monkeypatch: pytest.MonkeyPatch):
    """Verify EMBEDDING_PROVIDER=ollama defaults to host.docker.internal when LLM uses cloud."""
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "ollama")
    monkeypatch.setattr(settings, "EMBEDDING_BASE_URL", "")
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai_compatible")
    monkeypatch.setattr(settings, "LLM_BASE_URL", "https://api.groq.com/openai/v1")

    emb_health = emb_svc.get_embedding_health()
    assert emb_health.status == "ready"
    assert emb_health.dimension == 1024
    assert emb_health.base_url == "http://host.docker.internal:11434/v1"


@pytest.mark.asyncio
async def test_sa52_sa53_sa54_end_to_end_real_iit_corpus_pipeline(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify SA-52 extract_document -> SA-53 chunking -> SA-54 pgvector indexing."""
    from pathlib import Path

    from app.services.chunking_service import ChunkingConfig, chunk_extraction_result
    from app.services.document_extractor_service import extract_document

    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "mock")
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSION", 1024)

    corpus_file = Path("data/corpus/iit/filieres-ingenieur__genie-informatique-2.md")
    if not corpus_file.exists():
        corpus_file = Path("backend/data/corpus/iit/filieres-ingenieur__genie-informatique-2.md")
    assert corpus_file.exists(), "Expected official scraped IIT Markdown file in corpus"

    extracted = extract_document(corpus_file.read_bytes(), "text/markdown", corpus_file.name)
    sa53_chunks = chunk_extraction_result(
        extracted,
        school_code="iit",
        document_title="Génie Informatique — IIT",
        document_code="IIT-ING-INFO",
        config=ChunkingConfig(chunk_size=512, chunk_overlap=64),
    )
    assert len(sa53_chunks) >= 1

    # Also validate dict interop via SA-53 to_knowledge_chunk_dict()
    from_dict = emb_svc.ChunkInput.model_validate(sa53_chunks[0].to_knowledge_chunk_dict())
    assert from_dict.chunk_index == 0
    assert from_dict.metadata.get("school_code") == "iit"

    doc = CorpusDocument(
        id=uuid.uuid4(),
        code="IIT-ING-INFO",
        title="Génie Informatique — IIT",
        school="iit",
        category="brochure",
        status="PUBLISHED",
        created_by=uuid.uuid4(),
    )
    ver = CorpusDocumentVersion(
        id=uuid.uuid4(),
        document_id=doc.id,
        version_number=1,
        file_name=corpus_file.name,
        file_path_storage=f"knowledge/iit/{corpus_file.name}",
        mime_type="text/markdown",
        file_size_bytes=corpus_file.stat().st_size,
        file_hash_sha256="b" * 64,
        uploaded_by=doc.created_by,
        is_active=True,
    )

    fake_db = FakeEmbeddingSession()
    result = await emb_svc.index_version_chunks(
        fake_db,  # type: ignore[arg-type]
        document=doc,
        version=ver,
        chunks=sa53_chunks,
    )

    assert result.chunks_indexed == len(sa53_chunks)
    assert result.embedding_dimension == 1024
    assert result.school_code == "iit"
    assert len(fake_db.added) == len(sa53_chunks)
    assert all(len(row.embedding) == 1024 for row in fake_db.added)
    assert all(row.chunk_metadata["school_code"] == "iit" for row in fake_db.added)
    assert fake_db.committed is True
