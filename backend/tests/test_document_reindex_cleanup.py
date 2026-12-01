"""Unit & integration tests for SA-58 atomic re-indexing and cascade vector cleanup.

Verifies:
1. Atomic update re-indexing (new SHA-256 hash) replaces old `knowledge.chunks` rows
   in a single DB transaction without leaving orphan vectors, and rolls back cleanly on error.
2. Deleting, archiving (`PUBLISHED -> ARCHIVED` and `DRAFT -> ARCHIVED`), or unpublishing
   (`PUBLISHED -> DRAFT`) immediately removes chunks from SA-61 hybrid RAG retrieval
   (`search_knowledge_base`) and SA-54 dense search (`search_chunks_dense`).
3. Direct `cleanup_document_vectors(..., purge=False|True)` handler cancels pending jobs,
   deactivates or purges chunks, and records sync logs + audit trail.
4. Admin endpoint `POST /api/v1/knowledge/documents/{document_id}/reindex` enforces strict
   RBAC (401/403), school-scope isolation for `responsable`, and rejects `DELETED` docs (409).
"""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import CurrentActor, create_access_token
from app.main import app
from app.models.documents_rag import (
    CorpusDocument,
    CorpusDocumentVersion,
    DocumentSyncJob,
    KnowledgeChunk,
)
from app.models.users import Account
from app.schemas.knowledge import DocumentUpdate, IndexStatusEnum, SyncJobStatusEnum
from app.services import document_sync_service as sync_svc
from app.services import embedding_service as emb_svc
from app.services import file_storage_service as storage_svc
from app.services import rag_retrieval_service as rag_svc
from tests.test_document_indexing_pipeline import InMemoryPipelineSession, _FakeResult

ADMIN_ID = uuid.UUID("00000000-0000-0000-0000-000000000601")
RESP_IIT_ID = uuid.UUID("00000000-0000-0000-0000-000000000602")
RESP_ISB_ID = uuid.UUID("00000000-0000-0000-0000-000000000603")
STUDENT_ID = uuid.UUID("00000000-0000-0000-0000-000000000604")

BROCHURE_V1 = (
    "# Brochure IIT 2024 — Cycle Ingénieur GLID\n\n"
    "Ancien règlement 2024 : l'inscription à la filière GLID utilise l'ancien portail "
    "OBSOLETE_PORTAL_2024 et couvre les bases du génie logiciel.\n"
).encode()

BROCHURE_V2 = (
    "# Brochure IIT 2026 — Cycle Ingénieur GLID\n\n"
    "Nouveau règlement 2026 : la filière GLID intègre désormais l'IA générative et le "
    "nouveau portail UPDATED_PORTAL_2026 pour toutes les préinscriptions.\n"
).encode()


def _cosine_distance(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    sim = dot / (na * nb) if na > 0.0 and nb > 0.0 else 0.0
    return 1.0 - sim


class RetrievalCapablePipelineSession(InMemoryPipelineSession):
    """Extends InMemoryPipelineSession with snapshot rollback and SA-61/SA-54 RAG search."""

    def __init__(self) -> None:
        super().__init__()
        self.accounts[ADMIN_ID] = Account(
            id=ADMIN_ID,
            email="admin.sa58@smartcampus.tn",
            full_name="Admin SA-58",
            auth_provider="EMAIL_OTP",
            is_active=True,
        )
        self.accounts[RESP_IIT_ID] = Account(
            id=RESP_IIT_ID,
            email="resp.iit.sa58@smartcampus.tn",
            full_name="Resp IIT SA-58",
            auth_provider="EMAIL_OTP",
            is_active=True,
        )
        self.accounts[RESP_ISB_ID] = Account(
            id=RESP_ISB_ID,
            email="resp.isb.sa58@smartcampus.tn",
            full_name="Resp ISB SA-58",
            auth_provider="EMAIL_OTP",
            is_active=True,
        )
        self._committed_chunks_snapshot: dict[uuid.UUID, KnowledgeChunk] = {}

    async def commit(self) -> None:
        await super().commit()
        self._committed_chunks_snapshot = dict(self.chunks)

    async def rollback(self) -> None:
        # True atomic transaction rollback: restore chunk map to last committed snapshot
        self.chunks = dict(self._committed_chunks_snapshot)
        self._pending.clear()

    async def execute(self, stmt: Any) -> _FakeResult:
        compiled = stmt.compile(dialect=postgresql.dialect())
        sql_lower = str(compiled).lower()
        params = dict(compiled.params)

        # SA-54 Dense / SA-61 Lexical RAG queries joining knowledge.chunks + core.documents
        if "from knowledge.chunks" in sql_lower and "join core.documents" in sql_lower:
            # Extract allowed schools filter if present
            allowed_schools: set[str] | None = None
            for k, val in params.items():
                if "school" in k and isinstance(val, (list, tuple, set)):
                    allowed_schools = {str(s).lower() for s in val}

            eligible: list[tuple[KnowledgeChunk, CorpusDocument]] = []
            for ch in self.chunks.values():
                if not ch.is_active:
                    continue
                doc = self.documents.get(ch.document_id)
                if doc is None or doc.status != "PUBLISHED":
                    continue
                if allowed_schools is not None and doc.school.lower() not in allowed_schools:
                    continue
                eligible.append((ch, doc))

            # Dense cosine search query
            if "cosine_distance" in sql_lower:
                query_vec = next(
                    (v for v in params.values() if isinstance(v, list) and len(v) == 1024),
                    None,
                )
                scored_dense = []
                for ch, doc in eligible:
                    dist = _cosine_distance(ch.embedding, query_vec) if query_vec else 0.5
                    scored_dense.append(
                        (ch, doc.title, doc.code, doc.school, doc.category, dist)
                    )
                scored_dense.sort(key=lambda r: r[5])
                return _FakeResult(scored_dense)

            # Lexical FTS search query (SA-61)
            if "lexical_rank" in sql_lower or "ts_rank" in sql_lower:
                query_terms = [
                    str(v).lower()
                    for k, v in params.items()
                    if isinstance(v, str)
                    and "status" not in k
                    and "school" not in k
                    and v.lower() != "french"
                ]
                scored_lex = []
                for ch, doc in eligible:
                    text_l = ch.content.lower()
                    hits = sum(
                        1
                        for term in query_terms
                        for tok in term.replace("|", " ").replace("&", " ").split()
                        if len(tok) >= 3 and tok in text_l
                    )
                    if hits > 0:
                        scored_lex.append(
                            (ch, doc.title, doc.code, doc.school, doc.category, float(hits))
                        )
                scored_lex.sort(key=lambda r: r[5], reverse=True)
                return _FakeResult(scored_lex)

        return await super().execute(stmt)


def _create_published_doc(
    db: RetrievalCapablePipelineSession,
    tmp_path: Path,
    *,
    code: str = "IIT-SA58-GLID",
    title: str = "Brochure GLID IIT",
    school: str = "iit",
    raw_bytes: bytes = BROCHURE_V1,
    doc_status: str = "PUBLISHED",
) -> tuple[CorpusDocument, CorpusDocumentVersion, DocumentSyncJob]:
    canonical = sync_svc.prepare_bytes_for_storage(raw_bytes, "text/markdown")
    sub_path = sync_svc.build_versioned_sub_path(school, code, 1, "brochure.md")
    meta = storage_svc.save_document_bytes(
        canonical,
        filename="brochure.md",
        bucket=settings.STORAGE_BUCKET_KNOWLEDGE,
        sub_path=sub_path,
        declared_mime_type="text/markdown",
        storage_root=tmp_path,
    )
    doc = CorpusDocument(
        id=uuid.uuid4(),
        code=code,
        title=title,
        school=school,
        category="brochure",
        status=doc_status,
        created_by=ADMIN_ID,
    )
    ver = CorpusDocumentVersion(
        id=uuid.uuid4(),
        document_id=doc.id,
        version_number=1,
        file_name=meta.file_name,
        file_path_storage=meta.storage_path,
        mime_type=meta.mime_type,
        file_size_bytes=meta.file_size_bytes,
        file_hash_sha256=meta.file_hash_sha256,
        uploaded_by=ADMIN_ID,
        is_active=True,
    )
    doc.current_version_id = ver.id
    job = DocumentSyncJob(
        id=uuid.uuid4(),
        version_id=ver.id,
        action_type="INGEST",
        pipeline_stage="PARSING",
        status=SyncJobStatusEnum.PENDING.value,
    )
    db.add(doc)
    db.add(ver)
    db.add(job)
    return doc, ver, job


@pytest.fixture(autouse=True)
def _offline_embeddings(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "mock")
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSION", 1024)
    monkeypatch.setattr(settings, "RERANKER_ENABLED", False)


# ---------------------------------------------------------------------------
# 1. Atomic Update Re-Indexing (Zero Orphan Vectors & Rollback Atomicity)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_reindexing_atomically_replaces_old_chunks_without_orphans(tmp_path: Path):
    """Updating v1 -> v2 purges all v1 chunks atomically so SA-61 only returns v2 content."""
    db = RetrievalCapablePipelineSession()
    actor = CurrentActor(account_id=str(ADMIN_ID), role="admin")
    doc, ver1, _ = _create_published_doc(db, tmp_path)

    # Index v1
    r1 = await sync_svc.process_and_index_document(doc.id, db, storage_root=tmp_path)
    assert r1.index_status == IndexStatusEnum.INDEXED.value
    v1_chunk_count = r1.chunks_indexed
    assert v1_chunk_count >= 1

    # SA-61 search finds v1 content before update
    rag_before = await rag_svc.search_knowledge_base(
        db, "OBSOLETE_PORTAL_2024 GLID IIT", campus_scope="IIT", min_score=0.0
    )
    assert any("OBSOLETE_PORTAL_2024" in h.snippet for h in rag_before.hits)

    # Upload v2 with new SHA-256 hash and trigger atomic re-indexing
    v2_resp = await sync_svc.create_document_version(
        db,
        document_id=doc.id,
        actor=actor,
        file_bytes=BROCHURE_V2,
        filename="brochure_v2.md",
        declared_mime_type="text/markdown",
        activate_immediately=False,
        storage_root=tmp_path,
    )
    assert v2_resp.created is True

    r2 = await sync_svc.reindex_document_atomically(
        doc.id, db, actor=actor, purge_superseded_chunks=True, storage_root=tmp_path
    )
    assert r2.index_status == IndexStatusEnum.INDEXED.value
    assert r2.version_number == 2
    assert r2.previous_chunks_purged == v1_chunk_count
    assert doc.current_version_id == v2_resp.version.id

    # Zero orphan v1 vectors remain in knowledge.chunks
    assert not any(c.version_id == ver1.id for c in db.chunks.values())
    assert all(c.version_id == v2_resp.version.id and c.is_active for c in db.chunks.values())

    # SA-61 retrieval returns ONLY v2 content and never stale v1 content
    rag_after = await rag_svc.search_knowledge_base(
        db, "UPDATED_PORTAL_2026 GLID IIT", campus_scope="IIT", min_score=0.0
    )
    assert len(rag_after.hits) >= 1
    assert any("UPDATED_PORTAL_2026" in h.snippet for h in rag_after.hits)
    assert all("OBSOLETE_PORTAL_2024" not in h.snippet for h in rag_after.hits)


@pytest.mark.asyncio
async def test_failed_atomic_reindex_preserves_existing_active_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """If an error occurs mid-reindex, DB rollback preserves all previously active v1 chunks."""
    db = RetrievalCapablePipelineSession()
    actor = CurrentActor(account_id=str(ADMIN_ID), role="admin")
    doc, ver1, _ = _create_published_doc(db, tmp_path, code="IIT-ATOMIC-ROLLBACK")

    r1 = await sync_svc.process_and_index_document(doc.id, db, storage_root=tmp_path)
    assert r1.chunks_indexed >= 1
    original_chunk_ids = set(db.chunks.keys())

    # Simulate failure AFTER index_version_chunks deletes old rows (during db.flush)
    orig_index = emb_svc.index_version_chunks

    async def _failing_mid_tx(*args: Any, **kwargs: Any) -> Any:
        await orig_index(*args, **kwargs)
        raise RuntimeError("Simulated DB failure after chunk replacement")

    monkeypatch.setattr("app.services.embedding_service.index_version_chunks", _failing_mid_tx)

    r_fail = await sync_svc.reindex_document_atomically(
        doc.id, db, actor=actor, storage_root=tmp_path
    )
    assert r_fail.job_status == SyncJobStatusEnum.FAILED.value
    # Rollback restored exact previous active v1 chunks (zero data loss)
    assert set(db.chunks.keys()) == original_chunk_ids
    assert all(c.version_id == ver1.id and c.is_active for c in db.chunks.values())


# ---------------------------------------------------------------------------
# 2. Cascade Cleanup on Archive, Unpublish & Delete (SA-61 Retrieval Exclusion)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_archive_and_unpublish_immediately_exclude_chunks_from_rag_search(tmp_path: Path):
    """Archiving (PUBLISHED->ARCHIVED and DRAFT->ARCHIVED) and unpublishing remove RAG hits."""
    db = RetrievalCapablePipelineSession()
    actor = CurrentActor(account_id=str(ADMIN_ID), role="admin")

    # Case A: PUBLISHED -> ARCHIVED
    doc_pub, _, _ = _create_published_doc(db, tmp_path, code="IIT-ARCHIVE-PUB")
    await sync_svc.process_and_index_document(doc_pub.id, db, storage_root=tmp_path)
    rag_live = await rag_svc.search_knowledge_base(
        db, "GLID IIT génie logiciel", campus_scope="IIT", min_score=0.0
    )
    assert len(rag_live.hits) >= 1

    await sync_svc.record_document_metadata_change(
        db, doc=doc_pub, payload=DocumentUpdate(status="ARCHIVED"), actor=actor
    )
    assert all(not c.is_active for c in db.chunks.values() if c.document_id == doc_pub.id)
    rag_archived = await rag_svc.search_knowledge_base(
        db, "GLID IIT génie logiciel", campus_scope="IIT", min_score=0.0
    )
    assert rag_archived.hits == []
    assert rag_archived.crag_status == "NO_MATCH"

    # Case B: DRAFT -> ARCHIVED (must also deactivate indexed draft chunks!)
    doc_draft, _, _ = _create_published_doc(
        db, tmp_path, code="IIT-ARCHIVE-DRAFT", doc_status="DRAFT"
    )
    await sync_svc.process_and_index_document(doc_draft.id, db, storage_root=tmp_path)
    assert any(c.is_active for c in db.chunks.values() if c.document_id == doc_draft.id)

    await sync_svc.record_document_metadata_change(
        db, doc=doc_draft, payload=DocumentUpdate(status="ARCHIVED"), actor=actor
    )
    assert all(not c.is_active for c in db.chunks.values() if c.document_id == doc_draft.id)

    # Case C: PUBLISHED -> DRAFT (unpublish)
    doc_unpub, _, _ = _create_published_doc(db, tmp_path, code="IIT-UNPUB-01")
    await sync_svc.process_and_index_document(doc_unpub.id, db, storage_root=tmp_path)
    await sync_svc.record_document_metadata_change(
        db, doc=doc_unpub, payload=DocumentUpdate(is_published=False), actor=actor
    )
    assert all(not c.is_active for c in db.chunks.values() if c.document_id == doc_unpub.id)
    rag_unpub = await rag_svc.search_knowledge_base(
        db, "GLID IIT génie logiciel", campus_scope="IIT", min_score=0.0
    )
    assert rag_unpub.hits == []


@pytest.mark.asyncio
async def test_delete_soft_and_hard_purge_cleanup_vectors_and_rag_search(tmp_path: Path):
    """Soft-delete immediately removes RAG hits; purge_storage=True physically deletes chunks."""
    db = RetrievalCapablePipelineSession()
    actor = CurrentActor(account_id=str(ADMIN_ID), role="admin")

    # Soft delete (purge_storage=False) -> immediate deactivation
    doc_soft, _, _ = _create_published_doc(db, tmp_path, code="IIT-SOFT-DEL")
    await sync_svc.process_and_index_document(doc_soft.id, db, storage_root=tmp_path)
    await sync_svc.record_document_deletion(
        db, doc=doc_soft, actor=actor, purge_storage=False, storage_root=tmp_path
    )
    assert all(not c.is_active for c in db.chunks.values() if c.document_id == doc_soft.id)
    rag_after_soft = await rag_svc.search_knowledge_base(
        db, "GLID IIT génie logiciel", campus_scope="IIT", min_score=0.0
    )
    assert rag_after_soft.hits == []

    # Hard delete (purge_storage=True) -> physical chunk deletion + disk unlink
    doc_hard, ver_hard, _ = _create_published_doc(db, tmp_path, code="IIT-HARD-PURGE")
    await sync_svc.process_and_index_document(doc_hard.id, db, storage_root=tmp_path)
    assert any(c.document_id == doc_hard.id for c in db.chunks.values())

    await sync_svc.record_document_deletion(
        db, doc=doc_hard, actor=actor, purge_storage=True, storage_root=tmp_path
    )
    assert not any(c.document_id == doc_hard.id for c in db.chunks.values())
    assert not (tmp_path / ver_hard.file_path_storage).exists()


@pytest.mark.asyncio
async def test_cleanup_document_vectors_deactivate_and_purge(tmp_path: Path):
    """Direct SA-58 `cleanup_document_vectors` handles deactivate & physical purge cleanly."""
    db = RetrievalCapablePipelineSession()
    actor = CurrentActor(account_id=str(ADMIN_ID), role="admin")
    doc, ver, _ = _create_published_doc(db, tmp_path, code="IIT-CLEANUP-HELPER")
    r1 = await sync_svc.process_and_index_document(doc.id, db, storage_root=tmp_path)

    # Enqueue a pending REINDEX job to confirm cleanup cancels it
    pending_job, _ = await sync_svc.enqueue_sync_job(
        db, version_id=ver.id, action_type="REINDEX"
    )
    assert pending_job.status == SyncJobStatusEnum.PENDING.value

    # Deactivate mode
    deact = await sync_svc.cleanup_document_vectors(
        doc.id, db, purge=False, reason="Archived brochure", actor=actor, storage_root=tmp_path
    )
    assert deact.chunks_deactivated == r1.chunks_indexed
    assert deact.chunks_purged == 0
    assert deact.pending_jobs_cancelled == 1
    assert pending_job.status == SyncJobStatusEnum.CANCELLED.value
    assert all(not c.is_active for c in db.chunks.values())

    # Physical purge mode
    purged = await sync_svc.cleanup_document_vectors(
        doc.id, db, purge=True, reason="GDPR/Retention purge", actor=actor, storage_root=tmp_path
    )
    assert purged.chunks_purged == r1.chunks_indexed
    assert len(db.chunks) == 0
    assert any(a.action == "knowledge.document.vectors_cleaned" for a in db.audit_logs)


# ---------------------------------------------------------------------------
# 3. Admin Endpoint POST /api/v1/knowledge/documents/{document_id}/reindex
# ---------------------------------------------------------------------------


def test_reindex_endpoint_rbac_school_scope_and_deleted_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """POST /api/v1/knowledge/documents/{id}/reindex enforces RBAC, school scope, and 409."""
    monkeypatch.setattr(settings, "STORAGE_ROOT", str(tmp_path))

    shared_db = RetrievalCapablePipelineSession()
    doc, ver1, _ = _create_published_doc(shared_db, tmp_path, code="IIT-REINDEX-API", school="iit")
    # Pre-seed an older stale chunk for a dummy old version to confirm purge on /reindex
    stale_ver_id = uuid.uuid4()
    shared_db.chunks[uuid.uuid4()] = KnowledgeChunk(
        id=uuid.uuid4(),
        document_id=doc.id,
        version_id=stale_ver_id,
        chunk_index=0,
        content="Stale orphan chunk",
        token_count=3,
        embedding=[0.05] * 1024,
        chunk_metadata={},
        is_active=True,
        created_at=datetime.now(UTC),
    )

    async def _override_get_db():
        yield shared_db

    app.dependency_overrides[get_db] = _override_get_db
    admin_tok = create_access_token(account_id=str(ADMIN_ID), role="admin")
    resp_iit_tok = create_access_token(
        account_id=str(RESP_IIT_ID), role="responsable", school_scope="iit"
    )
    resp_isb_tok = create_access_token(
        account_id=str(RESP_ISB_ID), role="responsable", school_scope="isb"
    )
    student_tok = create_access_token(account_id=str(STUDENT_ID), role="student")

    try:
        with TestClient(app) as client:
            url = f"/api/v1/knowledge/documents/{doc.id}/reindex"

            # 401 unauthenticated
            assert client.post(url).status_code == status.HTTP_401_UNAUTHORIZED

            # 403 student
            assert (
                client.post(url, headers={"Authorization": f"Bearer {student_tok}"}).status_code
                == status.HTTP_403_FORBIDDEN
            )

            # 403 cross-school responsable (ISB trying to reindex IIT doc)
            assert (
                client.post(url, headers={"Authorization": f"Bearer {resp_isb_tok}"}).status_code
                == status.HTTP_403_FORBIDDEN
            )

            # 200 matching-school responsable (IIT) -> atomically replaces & purges stale chunk
            res_iit = client.post(url, headers={"Authorization": f"Bearer {resp_iit_tok}"})
            assert res_iit.status_code == status.HTTP_200_OK
            body = res_iit.json()
            assert body["index_status"] == IndexStatusEnum.INDEXED.value
            assert body["skipped"] is False
            assert body["chunks_indexed"] >= 1
            assert body["previous_chunks_purged"] == 1
            assert not any(c.version_id == stale_ver_id for c in shared_db.chunks.values())
            assert all(c.version_id == ver1.id for c in shared_db.chunks.values())

            # Archive doc -> /reindex must reject with 409 Conflict
            arch_res = client.patch(
                f"/api/v1/knowledge/documents/{doc.id}",
                json={"status": "ARCHIVED"},
                headers={"Authorization": f"Bearer {admin_tok}"},
            )
            assert arch_res.status_code == status.HTTP_200_OK

            res_archived = client.post(url, headers={"Authorization": f"Bearer {admin_tok}"})
            assert res_archived.status_code == status.HTTP_409_CONFLICT
            assert "archived" in res_archived.json()["detail"].lower()

            # Soft-delete doc -> /reindex must reject with 409 Conflict
            del_res = client.delete(
                f"/api/v1/knowledge/documents/{doc.id}",
                headers={"Authorization": f"Bearer {admin_tok}"},
            )
            assert del_res.status_code == status.HTTP_204_NO_CONTENT

            res_deleted = client.post(url, headers={"Authorization": f"Bearer {admin_tok}"})
            assert res_deleted.status_code == status.HTTP_409_CONFLICT
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_force_reindex_after_unpublish_cancels_pending_deactivate_and_reindexes(
    tmp_path: Path,
):
    """PUBLISHED -> DRAFT queues PENDING DEACTIVATE; immediate reindex cancels it & re-indexes."""
    db = RetrievalCapablePipelineSession()
    actor = CurrentActor(account_id=str(ADMIN_ID), role="admin")
    doc, _, _ = _create_published_doc(db, tmp_path, code="IIT-UNPUB-REINDEX")

    r1 = await sync_svc.process_and_index_document(doc.id, db, storage_root=tmp_path)
    assert r1.index_status == IndexStatusEnum.INDEXED.value

    # Unpublish (PUBLISHED -> DRAFT) -> deactivates chunks & enqueues PENDING DEACTIVATE
    _, _, deactivate_job = await sync_svc.record_document_metadata_change(
        db, doc=doc, payload=DocumentUpdate(is_published=False), actor=actor
    )
    assert deactivate_job is not None
    assert deactivate_job.action_type == "DEACTIVATE"
    assert deactivate_job.status == SyncJobStatusEnum.PENDING.value

    # Immediately call reindex_document_atomically (force_reindex=True, job_id=None)
    r_reindex = await sync_svc.reindex_document_atomically(
        doc.id, db, actor=actor, storage_root=tmp_path
    )
    assert r_reindex.action_type == "REINDEX"
    assert r_reindex.job_status == SyncJobStatusEnum.SYNCED.value
    assert r_reindex.index_status == IndexStatusEnum.INDEXED.value
    assert r_reindex.chunks_indexed >= 1
    assert deactivate_job.status == SyncJobStatusEnum.CANCELLED.value
    assert any(c.is_active for c in db.chunks.values() if c.document_id == doc.id)

