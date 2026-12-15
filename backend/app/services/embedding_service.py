"""RAG vector embedding generation, pgvector batch indexing & Classic Dense retrieval (SA-54).

Deterministic code component (NOT an AI agent):
- Generates multilingual dense vectors via local Ollama (``BAAI/bge-m3``, 1024d),
  an OpenAI-compatible ``/embeddings`` endpoint, or a CI-safe deterministic local fallback.
- Validates exact vector dimensions and numeric integrity before persisting into
  ``knowledge.chunks`` (PostgreSQL 16 + ``pgvector`` HNSW cosine index).
- Provides the Palier 1 **Classic Dense RAG** cosine retrieval baseline filtered by
  ``school_code`` (``iit``, ``isb``, ``isa``, ``nau_common``) and active/published status,
  serving as the foundation upgraded to Hybrid + Reranking + CRAG in ``SA-61``.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from fastapi import HTTPException, status
from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.documents_rag import (
    DEFAULT_EMBEDDING_DIMENSION,
    CorpusDocument,
    CorpusDocumentVersion,
    KnowledgeChunk,
)

logger = logging.getLogger(__name__)

VALID_SCHOOL_FILTERS: frozenset[str] = frozenset({"iit", "isb", "isa", "nau_common"})
_TOKEN_RE = re.compile(r"[A-Za-z0-9\u0600-\u06FF]+", re.UNICODE)


class ChunkInput(BaseModel):
    """Single semantic text chunk ready to be embedded and indexed in ``knowledge.chunks``.

    Accepts ``ChunkInput``, ``chunking_service.DocumentChunk`` (via ``from_attributes=True``),
    or dict payloads such as ``DocumentChunk.to_knowledge_chunk_dict()``.
    """

    model_config = ConfigDict(populate_by_name=True, from_attributes=True)

    chunk_index: int = Field(ge=0)
    content: str = Field(min_length=1)
    token_count: int = Field(gt=0)
    section_ref: str | None = Field(
        default=None,
        max_length=100,
        validation_alias=AliasChoices("section_ref", "section_title"),
    )
    page_number: int | None = Field(default=None, ge=1)
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("metadata", "chunk_metadata"),
    )


class IndexedChunkResult(BaseModel):
    """Summary returned after batch-indexing chunks for a corpus document version."""

    document_id: uuid.UUID
    version_id: uuid.UUID
    school_code: str
    embedding_model: str
    embedding_provider: str
    embedding_dimension: int
    chunks_indexed: int
    total_tokens: int
    previous_chunks_deactivated: int = 0
    previous_chunks_purged: int = 0
    chunk_ids: list[uuid.UUID] = Field(default_factory=list)


class VectorSearchHit(BaseModel):
    """Ranked dense retrieval hit returned by Classic Dense RAG (SA-54)."""

    chunk_id: uuid.UUID
    document_id: uuid.UUID
    version_id: uuid.UUID
    school_code: str
    category: str
    source_title: str
    document_code: str
    section_ref: str | None = None
    page_number: int | None = None
    chunk_index: int
    snippet: str
    cosine_score: float = Field(ge=-1.0, le=1.0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class EmbeddingHealthResponse(BaseModel):
    """Health/readiness payload for the configured RAG embedding provider."""

    status: Literal["ready", "mock_fallback", "misconfigured"]
    provider: str
    model: str
    dimension: int
    base_url: str
    fallback_to_mock: bool


def validate_embedding_vector(
    vector: Sequence[float],
    *,
    expected_dimension: int | None = None,
) -> list[float]:
    """Validate fixed dimension, finite values, and non-zero L2 norm before pgvector insert."""
    target_dim = expected_dimension or settings.EMBEDDING_DIMENSION or DEFAULT_EMBEDDING_DIMENSION
    if len(vector) != target_dim:
        raise ValueError(
            f"Embedding dimension mismatch: expected {target_dim}, got {len(vector)}."
        )

    floats: list[float] = []
    sq_norm = 0.0
    for idx, val in enumerate(vector):
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError(f"Non-finite embedding value at index {idx}: {val!r}.")
        floats.append(fval)
        sq_norm += fval * fval

    if sq_norm <= 0.0:
        raise ValueError("Zero-norm embedding vector cannot be indexed with cosine distance.")

    return floats


def generate_deterministic_mock_embedding(
    text: str,
    *,
    dimension: int | None = None,
) -> list[float]:
    """Generate a reproducible L2-normalized bag-of-tokens hash vector for offline CI/tests.

    Overlapping French, Arabic, or Arabizi tokens project onto shared coordinates so
    cosine similarity behaves meaningfully even without a live Ollama/HuggingFace model.
    """
    dim = dimension or settings.EMBEDDING_DIMENSION or DEFAULT_EMBEDDING_DIMENSION
    vec = [0.0] * dim
    tokens = _TOKEN_RE.findall(text.lower())
    if not tokens:
        tokens = [text.strip().lower() or "empty"]

    for token in tokens:
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        # Project each token onto 4 signed coordinates to reduce hash collisions.
        for offset in range(0, 16, 4):
            bucket = int.from_bytes(digest[offset : offset + 3], "big") % dim
            sign = 1.0 if (digest[offset + 3] & 1) == 0 else -1.0
            vec[bucket] += sign

    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 0.0:
        vec[0] = 1.0
        return vec
    return [v / norm for v in vec]


async def _call_embeddings_http_api(
    texts: Sequence[str],
    *,
    model: str,
    expected_dimension: int,
) -> tuple[list[list[float]], str]:
    """Call an OpenAI-compatible ``/embeddings`` endpoint (serves local Ollama & cloud APIs)."""
    base_url = settings.effective_embedding_base_url
    url = f"{base_url}/embeddings"

    headers: dict[str, str] = {"Content-Type": "application/json"}
    api_key = settings.effective_embedding_api_key
    if api_key and settings.EMBEDDING_PROVIDER.lower().strip() != "ollama":
        headers["Authorization"] = f"Bearer {api_key}"

    payload = {
        "model": model,
        "input": list(texts),
    }

    try:
        async with httpx.AsyncClient(timeout=settings.EMBEDDING_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, headers=headers, json=payload)
    except httpx.TimeoutException as exc:
        logger.warning(
            "Embedding request timed out after %ss against %s: %s",
            settings.EMBEDDING_TIMEOUT_SECONDS,
            url,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="The embedding service timed out.",
        ) from exc
    except httpx.HTTPError as exc:
        logger.warning("Embedding HTTP transport error against %s: %s", url, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to reach the configured embedding provider.",
        ) from exc

    if resp.status_code != 200:
        logger.warning(
            "Embedding provider returned HTTP %s: %s",
            resp.status_code,
            resp.text[:200],
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Embedding provider returned error status {resp.status_code}.",
        )

    try:
        body = resp.json()
        raw_items = sorted(body["data"], key=lambda item: int(item.get("index", 0)))
        if len(raw_items) != len(texts):
            raise ValueError(
                f"Expected {len(texts)} embedding vectors, received {len(raw_items)}."
            )
        vectors = [
            validate_embedding_vector(
                item["embedding"],
                expected_dimension=expected_dimension,
            )
            for item in raw_items
        ]
        model_used = str(body.get("model") or model)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Malformed or incompatible embedding response: {exc}",
        ) from exc

    return vectors, model_used


async def embed_texts(
    texts: Sequence[str],
    *,
    model: str | None = None,
    expected_dimension: int | None = None,
) -> tuple[list[list[float]], str, str]:
    """Generate validated dense vectors for a batch of texts.

    Returns:
        ``(vectors, provider_used, model_used)``
    """
    cleaned = [t.strip() for t in texts]
    if not cleaned:
        raise ValueError("Cannot generate embeddings for an empty text list.")
    if any(not t for t in cleaned):
        raise ValueError("All chunk texts must be non-empty before embedding.")

    target_dim = expected_dimension or settings.EMBEDDING_DIMENSION or DEFAULT_EMBEDDING_DIMENSION
    target_model = (model or settings.EMBEDDING_MODEL).strip() or "bge-m3"
    provider = settings.EMBEDDING_PROVIDER.lower().strip()

    if provider == "mock":
        return (
            [generate_deterministic_mock_embedding(t, dimension=target_dim) for t in cleaned],
            "mock",
            "smartcampus-mock-embedding-v1",
        )

    can_call_live = provider == "ollama" or (
        provider == "openai_compatible" and bool(settings.effective_embedding_api_key)
    )

    if can_call_live:
        try:
            vectors, model_used = await _call_embeddings_http_api(
                cleaned,
                model=target_model,
                expected_dimension=target_dim,
            )
            return vectors, provider, model_used
        except HTTPException:
            if not settings.EMBEDDING_FALLBACK_TO_MOCK:
                raise
            logger.warning(
                "Falling back to deterministic local embeddings after provider '%s' failure.",
                provider,
            )
    elif not settings.EMBEDDING_FALLBACK_TO_MOCK:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Embedding provider credentials are not configured and mock fallback is off.",
        )

    return (
        [generate_deterministic_mock_embedding(t, dimension=target_dim) for t in cleaned],
        "mock",
        "smartcampus-mock-embedding-v1",
    )


async def embed_query(
    query: str,
    *,
    model: str | None = None,
    expected_dimension: int | None = None,
) -> tuple[list[float], str, str]:
    """Generate a single validated query embedding vector."""
    vectors, provider_used, model_used = await embed_texts(
        [query],
        model=model,
        expected_dimension=expected_dimension,
    )
    return vectors[0], provider_used, model_used


def _normalize_school_filter(school_scope: str | None) -> str | None:
    if school_scope is None:
        return None
    normalized = school_scope.strip().lower()
    if not normalized or normalized == "all":
        return None
    if normalized not in VALID_SCHOOL_FILTERS:
        raise ValueError(
            f"Invalid school_scope '{school_scope}'. "
            f"Expected one of {sorted(VALID_SCHOOL_FILTERS)} or 'all'."
        )
    return normalized


async def index_version_chunks(
    db: AsyncSession,
    *,
    document: CorpusDocument,
    version: CorpusDocumentVersion,
    chunks: Sequence[ChunkInput | Any],
    embedding_model: str | None = None,
    activate: bool = True,
    replace_existing: bool = True,
    purge_previous_chunks: bool = False,
    commit: bool = True,
) -> IndexedChunkResult:
    """Embed semantic chunks and persist them into ``knowledge.chunks`` with pgvector metadata.

    Accepts ``ChunkInput``, ``SA-53`` ``DocumentChunk`` dataclasses, or dict payloads directly.
    Supports ``commit=False`` so downstream ingestion pipelines (``SA-57`` / ``SA-58``) can
    compose chunk indexing with version promotion inside a single atomic PostgreSQL transaction.
    When ``purge_previous_chunks=True``, superseded prior-version chunks for the same document
    are atomically deleted inside the same transaction so zero orphan vectors remain.
    """
    if not chunks:
        raise ValueError("Cannot index an empty chunk list for a document version.")

    normalized_chunks: list[ChunkInput] = [
        chunk if isinstance(chunk, ChunkInput) else ChunkInput.model_validate(chunk)
        for chunk in chunks
    ]

    seen_indices: set[int] = set()
    for chunk in normalized_chunks:
        if chunk.chunk_index in seen_indices:
            raise ValueError(f"Duplicate chunk_index {chunk.chunk_index} in batch.")
        seen_indices.add(chunk.chunk_index)

    target_dim = settings.EMBEDDING_DIMENSION or DEFAULT_EMBEDDING_DIMENSION
    vectors, provider_used, model_used = await embed_texts(
        [chunk.content for chunk in normalized_chunks],
        model=embedding_model,
        expected_dimension=target_dim,
    )

    if replace_existing:
        await db.execute(
            delete(KnowledgeChunk).where(KnowledgeChunk.version_id == version.id)
        )

    previous_deactivated = 0
    previous_purged = 0
    if purge_previous_chunks:
        purge_res = await db.execute(
            delete(KnowledgeChunk).where(
                KnowledgeChunk.document_id == document.id,
                KnowledgeChunk.version_id != version.id,
            )
        )
        previous_purged = max(0, int(getattr(purge_res, "rowcount", 0) or 0))
    elif activate:
        deact_res = await db.execute(
            update(KnowledgeChunk)
            .where(
                KnowledgeChunk.document_id == document.id,
                KnowledgeChunk.version_id != version.id,
                KnowledgeChunk.is_active.is_(True),
            )
            .values(is_active=False)
        )
        previous_deactivated = max(0, int(getattr(deact_res, "rowcount", 0) or 0))

    now = datetime.now(UTC)
    chunk_ids: list[uuid.UUID] = []
    total_tokens = 0

    for chunk, vector in zip(normalized_chunks, vectors, strict=True):
        validated_vec = validate_embedding_vector(vector, expected_dimension=target_dim)
        chunk_id = uuid.uuid4()
        merged_metadata: dict[str, Any] = {
            **chunk.metadata,
            "school_code": document.school,
            "document_code": document.code,
            "source_title": document.title,
            "category": document.category,
            "version_number": version.version_number,
            "embedding_model": model_used,
        }
        if chunk.page_number is not None:
            merged_metadata["page_number"] = chunk.page_number
        if chunk.section_ref:
            merged_metadata["section_ref"] = chunk.section_ref

        row = KnowledgeChunk(
            id=chunk_id,
            document_id=document.id,
            version_id=version.id,
            program_id=document.target_program_id,
            chunk_index=chunk.chunk_index,
            content=chunk.content.strip(),
            section_ref=chunk.section_ref,
            token_count=chunk.token_count,
            embedding=validated_vec,
            chunk_metadata=merged_metadata,
            is_active=activate,
            created_at=now,
        )
        db.add(row)
        chunk_ids.append(chunk_id)
        total_tokens += chunk.token_count

    await db.flush()
    if commit:
        await db.commit()

    return IndexedChunkResult(
        document_id=document.id,
        version_id=version.id,
        school_code=document.school,
        embedding_model=model_used,
        embedding_provider=provider_used,
        embedding_dimension=target_dim,
        chunks_indexed=len(chunk_ids),
        total_tokens=total_tokens,
        previous_chunks_deactivated=previous_deactivated,
        previous_chunks_purged=previous_purged,
        chunk_ids=chunk_ids,
    )


async def search_chunks_dense(
    db: AsyncSession,
    *,
    query: str,
    school_scope: str | None = None,
    category: str | None = None,
    categories: Sequence[str] | None = None,
    top_k: int = 5,
    min_score: float | None = None,
    include_nau_common: bool = True,
) -> list[VectorSearchHit]:
    """Palier 1 — Classic Dense RAG cosine similarity search over ``knowledge.chunks``.

    Filters strictly on ``knowledge.chunks.is_active = TRUE`` and
    ``core.documents.status = 'PUBLISHED'``, with optional school-scope isolation
    (``iit`` / ``isb`` / ``isa``, including shared ``nau_common`` docs by default).
    """
    cleaned_query = query.strip()
    if not cleaned_query:
        raise ValueError("Search query must be non-empty.")
    if top_k < 1 or top_k > 50:
        raise ValueError("top_k must be between 1 and 50.")

    normalized_school = _normalize_school_filter(school_scope)
    query_vec, _, _ = await embed_query(cleaned_query)

    cosine_dist = KnowledgeChunk.embedding.cosine_distance(query_vec)
    stmt = (
        select(
            KnowledgeChunk,
            CorpusDocument.title,
            CorpusDocument.code,
            CorpusDocument.school,
            CorpusDocument.category,
            cosine_dist.label("cosine_distance"),
        )
        .join(CorpusDocument, CorpusDocument.id == KnowledgeChunk.document_id)
        .where(
            KnowledgeChunk.is_active.is_(True),
            CorpusDocument.status == "PUBLISHED",
        )
    )

    if normalized_school is not None:
        allowed_schools = (
            [normalized_school, "nau_common"]
            if include_nau_common and normalized_school != "nau_common"
            else [normalized_school]
        )
        stmt = stmt.where(CorpusDocument.school.in_(allowed_schools))

    normalized_categories = [
        str(c).strip() for c in (categories or ()) if c is not None and str(c).strip()
    ]
    if normalized_categories:
        stmt = stmt.where(CorpusDocument.category.in_(normalized_categories))
    elif category:
        stmt = stmt.where(CorpusDocument.category == category.strip())

    stmt = stmt.order_by(cosine_dist.asc()).limit(top_k)
    rows = (await db.execute(stmt)).all()

    hits: list[VectorSearchHit] = []
    for chunk_row, doc_title, doc_code, doc_school, doc_category, raw_dist in rows:
        score = round(max(-1.0, min(1.0, 1.0 - float(raw_dist))), 4)
        if min_score is not None and score < min_score:
            continue
        meta = dict(chunk_row.chunk_metadata or {})
        raw_page = meta.get("page_number")
        page_num = int(raw_page) if isinstance(raw_page, int) and raw_page >= 1 else None
        hits.append(
            VectorSearchHit(
                chunk_id=chunk_row.id,
                document_id=chunk_row.document_id,
                version_id=chunk_row.version_id,
                school_code=doc_school,
                category=doc_category,
                source_title=doc_title,
                document_code=doc_code,
                section_ref=chunk_row.section_ref,
                page_number=page_num,
                chunk_index=chunk_row.chunk_index,
                snippet=chunk_row.content,
                cosine_score=score,
                metadata=meta,
            )
        )

    return hits


def get_embedding_health() -> EmbeddingHealthResponse:
    """Report current RAG embedding provider configuration and readiness."""
    provider = settings.EMBEDDING_PROVIDER.lower().strip()
    has_key = bool(settings.effective_embedding_api_key)
    if provider == "ollama" or (provider == "openai_compatible" and has_key):
        emb_status: Literal["ready", "mock_fallback", "misconfigured"] = "ready"
    elif provider == "mock" or settings.EMBEDDING_FALLBACK_TO_MOCK:
        emb_status = "mock_fallback"
    else:
        emb_status = "misconfigured"

    return EmbeddingHealthResponse(
        status=emb_status,
        provider=provider,
        model=settings.EMBEDDING_MODEL,
        dimension=settings.EMBEDDING_DIMENSION,
        base_url=settings.effective_embedding_base_url,
        fallback_to_mock=settings.EMBEDDING_FALLBACK_TO_MOCK,
    )
