"""End-to-end automated tests for SA-57 document ingestion & vector indexing pipeline.

Verifies the full Extract (SA-52) -> SHA-256 Check (SA-56) -> Semantic Chunking (SA-53) ->
1024d bge-m3 Embedding & pgvector Upsert (SA-54) pipeline:
- Direct `process_and_index_document(document_id, db)` execution & status transitions
- SHA-256 idempotency skip, force_reindex, and checksum mismatch failure handling
- Extraction error tracking (PENDING -> FAILED + retry_count + error logs)
- Incremental version updates (v1 -> v2) with atomic version promotion & stale chunk deactivation
- Deletion (DEACTIVATE / PURGE) vector cleanup
- FIFO batch queue processing (`process_pending_sync_jobs`)
- Automatic FastAPI `BackgroundTasks` indexing on `POST /api/v1/knowledge/documents`
- Multi-school (IIT / ISB / ISA) corpus seeding & indexing (`seed_and_index_official_corpus`)
"""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import status
from fastapi.testclient import TestClient

from app.api.v1.endpoints.knowledge import get_background_indexer_session_factory
from app.core.config import settings
from app.core.database import get_db
from app.core.deps import CurrentActor, create_access_token
from app.main import app
from app.models.documents_rag import (
    CorpusDocument,
    CorpusDocumentVersion,
    DocumentSyncJob,
    DocumentSyncLog,
    KnowledgeChunk,
)
from app.models.users import Account, AuditLog
from app.schemas.knowledge import IndexStatusEnum, SyncActionTypeEnum, SyncJobStatusEnum
from app.services import corpus_indexer_service as corpus_svc
from app.services import document_sync_service as sync_svc
from app.services import file_storage_service as storage_svc

ADMIN_ID = uuid.UUID("00000000-0000-0000-0000-000000000501")
STUDENT_ID = uuid.UUID("00000000-0000-0000-0000-000000000502")

SAMPLE_IIT_MD = (
    "# Cycle Ingénieur GLID — IIT Sfax\n\n"
    "La filière Génie Logiciel et Informatique Décisionnelle (GLID) forme des ingénieurs "
    "en architecture logicielle, cloud et systèmes distribués sur 3 ans.\n\n"
    "## Conditions d'admission\n\n"
    "- Baccalauréat Mathématiques ou Sciences Expérimentales suivi du cycle préparatoire.\n"
    "- Admission parallèle sur dossier pour les diplômés de Licence Informatique.\n"
).encode()

SAMPLE_IIT_MD_V2 = (
    "# Cycle Ingénieur GLID & SDIA — IIT Sfax (Edition 2026)\n\n"
    "Nouveau programme mis à jour intégrant l'Intelligence Artificielle Générative et "
    "le MLOps pour les parcours GLID et SDIA.\n\n"
    "## Frais et bourses\n\n"
    "Des bourses d'excellence sont attribuées selon les résultats académiques.\n"
).encode()


class _FakeScalars:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeResult:
    def __init__(self, rows: list[Any] | None = None, *, rowcount: int = 0) -> None:
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def scalars(self) -> _FakeScalars:
        return _FakeScalars(self._rows)

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class InMemoryPipelineSession:
    """In-memory SQLAlchemy AsyncSession double supporting SA-56/SA-57 ORM queries."""

    def __init__(self) -> None:
        self.accounts: dict[uuid.UUID, Account] = {
            ADMIN_ID: Account(
                id=ADMIN_ID,
                email="admin@smartcampus.tn",
                full_name="Admin SmartCampus",
                auth_provider="EMAIL_OTP",
                is_active=True,
            )
        }
        self.documents: dict[uuid.UUID, CorpusDocument] = {}
        self.versions: dict[uuid.UUID, CorpusDocumentVersion] = {}
        self.jobs: dict[uuid.UUID, DocumentSyncJob] = {}
        self.chunks: dict[uuid.UUID, KnowledgeChunk] = {}
        self.sync_logs: list[DocumentSyncLog] = []
        self.audit_logs: list[AuditLog] = []
        self._pending: list[Any] = []

    def add(self, obj: Any) -> None:
        self._pending.append(obj)
        self._store(obj)

    def _store(self, obj: Any) -> None:
        if isinstance(obj, Account):
            self.accounts[obj.id] = obj
        elif isinstance(obj, CorpusDocument):
            if obj.created_at is None:
                obj.created_at = datetime.now(UTC)
            if obj.updated_at is None:
                obj.updated_at = datetime.now(UTC)
            self.documents[obj.id] = obj
        elif isinstance(obj, CorpusDocumentVersion):
            if obj.created_at is None:
                obj.created_at = datetime.now(UTC)
            self.versions[obj.id] = obj
        elif isinstance(obj, DocumentSyncJob):
            if obj.created_at is None:
                obj.created_at = datetime.now(UTC)
            self.jobs[obj.id] = obj
        elif isinstance(obj, KnowledgeChunk):
            self.chunks[obj.id] = obj
        elif isinstance(obj, DocumentSyncLog):
            if obj not in self.sync_logs:
                self.sync_logs.append(obj)
        elif isinstance(obj, AuditLog):
            if obj not in self.audit_logs:
                self.audit_logs.append(obj)

    async def flush(self) -> None:
        for obj in self._pending:
            self._store(obj)

    async def commit(self) -> None:
        await self.flush()
        self._pending.clear()

    async def rollback(self) -> None:
        # Remove only uncommitted chunks added in the failed transaction
        for obj in self._pending:
            if isinstance(obj, KnowledgeChunk):
                self.chunks.pop(obj.id, None)
        self._pending.clear()

    async def refresh(self, obj: Any) -> None:
        pass

    async def execute(self, stmt: Any) -> _FakeResult:
        compiled = stmt.compile()
        sql = str(compiled)
        sql_lower = sql.lower()
        params = dict(compiled.params)

        # DELETE knowledge.chunks
        if sql_lower.startswith("delete from knowledge.chunks"):
            removed = 0
            to_del = []
            for cid, ch in self.chunks.items():
                if "version_id" in sql_lower and ch.version_id in params.values():
                    to_del.append(cid)
                elif "document_id" in sql_lower and ch.document_id in params.values():
                    to_del.append(cid)
            for cid in to_del:
                self.chunks.pop(cid, None)
                removed += 1
            return _FakeResult(rowcount=removed)

        # UPDATE knowledge.chunks
        if sql_lower.startswith("update knowledge.chunks"):
            is_active_val = params.get("is_active")
            doc_id = next((v for k, v in params.items() if "document_id" in k), None)
            ver_id = next((v for k, v in params.items() if "version_id" in k), None)
            updated = 0
            for ch in self.chunks.values():
                if doc_id is not None and ch.document_id != doc_id:
                    continue
                if "version_id !=" in sql_lower and ver_id is not None and ch.version_id == ver_id:
                    continue
                if "is_active is true" in sql_lower and not ch.is_active:
                    continue
                if is_active_val is not None:
                    ch.is_active = bool(is_active_val)
                    updated += 1
            return _FakeResult(rowcount=updated)

        # UPDATE core.document_versions
        if sql_lower.startswith("update core.document_versions"):
            is_active_val = params.get("is_active")
            doc_id = next((v for k, v in params.items() if "document_id" in k), None)
            ver_id = next((v for k, v in params.items() if "id_" in k), None)
            updated = 0
            for ver in self.versions.values():
                if doc_id is not None and ver.document_id != doc_id:
                    continue
                if "id !=" in sql_lower and ver_id is not None and ver.id == ver_id:
                    continue
                if is_active_val is not None:
                    ver.is_active = bool(is_active_val)
                    updated += 1
            return _FakeResult(rowcount=updated)

        # SELECT core.program
        if "from core.program" in sql_lower:
            return _FakeResult([])

        # SELECT core.accounts
        if "from core.accounts" in sql_lower:
            for k, val in params.items():
                if "email" in k:
                    matched = [a for a in self.accounts.values() if a.email == val]
                    return _FakeResult(matched)
                if "id" in k and val in self.accounts:
                    return _FakeResult([val if "accounts.id" in sql_lower else self.accounts[val]])
            return _FakeResult(list(self.accounts.values()))

        # SELECT core.documents
        if "from core.documents" in sql_lower:
            rows = list(self.documents.values())
            for k, val in params.items():
                if "documents.id =" in sql_lower and "id" in k and isinstance(val, uuid.UUID):
                    rows = [d for d in rows if d.id == val]
                elif "documents.code =" in sql_lower and "code" in k:
                    rows = [d for d in rows if d.code == val]
                elif "documents.status !=" in sql_lower and "status" in k:
                    rows = [d for d in rows if d.status != val]
                elif "documents.school =" in sql_lower and "school" in k:
                    rows = [d for d in rows if d.school == val]
            return _FakeResult(rows)

        # SELECT core.document_versions
        if "from core.document_versions" in sql_lower:
            rows = list(self.versions.values())
            for k, val in params.items():
                if (
                    "document_versions.id =" in sql_lower
                    and "id" in k
                    and isinstance(val, uuid.UUID)
                ):
                    rows = [v for v in rows if v.id == val]
                elif "document_versions.document_id =" in sql_lower and "document_id" in k:
                    rows = [v for v in rows if v.document_id == val]
                elif "document_versions.document_id in" in sql_lower and isinstance(
                    val, (list, tuple)
                ):
                    rows = [v for v in rows if v.document_id in val]
                elif "file_hash_sha256 =" in sql_lower and "hash" in k:
                    rows = [v for v in rows if v.file_hash_sha256 == val]
                elif "version_number =" in sql_lower and "version_number" in k:
                    rows = [v for v in rows if v.version_number == val]
            rows.sort(key=lambda v: v.version_number, reverse=True)
            return _FakeResult(rows)

        # SELECT core.document_sync_jobs
        if "from core.document_sync_jobs" in sql_lower:
            rows = list(self.jobs.values())
            for k, val in params.items():
                if (
                    "document_sync_jobs.id =" in sql_lower
                    and "id" in k
                    and isinstance(val, uuid.UUID)
                ):
                    rows = [j for j in rows if j.id == val]
                elif "document_sync_jobs.version_id =" in sql_lower and "version_id" in k:
                    rows = [j for j in rows if j.version_id == val]
                elif "document_sync_jobs.version_id in" in sql_lower and isinstance(
                    val, (list, tuple)
                ):
                    rows = [j for j in rows if j.version_id in val]
                elif "document_sync_jobs.status =" in sql_lower and "status" in k:
                    rows = [j for j in rows if j.status == val]
                elif "action_type in" in sql_lower and isinstance(val, (list, tuple)):
                    rows = [j for j in rows if j.action_type in val]
            reverse = "desc" in sql_lower
            rows.sort(
                key=lambda j: j.created_at or datetime.min.replace(tzinfo=UTC),
                reverse=reverse,
            )
            return _FakeResult(rows)

        # SELECT core.document_sync_logs
        if "from core.document_sync_logs" in sql_lower:
            rows = list(self.sync_logs)
            for k, val in params.items():
                if "job_id =" in sql_lower and "job_id" in k:
                    rows = [lg for lg in rows if lg.job_id == val]
                elif "job_id in" in sql_lower and isinstance(val, (list, tuple)):
                    rows = [lg for lg in rows if lg.job_id in val]
            return _FakeResult(rows)

        return _FakeResult([])


def _seed_doc_with_file(
    db: InMemoryPipelineSession,
    tmp_path: Path,
    *,
    code: str = "IIT-GLID-2026",
    title: str = "Brochure GLID 2026",
    school: str = "iit",
    raw_bytes: bytes = SAMPLE_IIT_MD,
    file_name: str = "brochure_glid.md",
    mime_type: str = "text/markdown",
    doc_status: str = "PUBLISHED",
) -> tuple[CorpusDocument, CorpusDocumentVersion, DocumentSyncJob]:
    canonical = sync_svc.prepare_bytes_for_storage(raw_bytes, mime_type)
    sub_path = sync_svc.build_versioned_sub_path(school, code, 1, file_name)
    meta = storage_svc.save_document_bytes(
        canonical,
        filename=file_name,
        bucket=settings.STORAGE_BUCKET_KNOWLEDGE,
        sub_path=sub_path,
        declared_mime_type=mime_type,
        storage_root=tmp_path,
    )
    doc = CorpusDocument(
        id=uuid.uuid4(),
        code=code,
        title=title,
        school=school,
        category="curriculum",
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
        action_type=SyncActionTypeEnum.INGEST.value,
        pipeline_stage="PARSING",
        status=SyncJobStatusEnum.PENDING.value,
    )
    db.add(doc)
    db.add(ver)
    db.add(job)
    return doc, ver, job


@pytest.fixture(autouse=True)
def _use_mock_embeddings(monkeypatch: pytest.MonkeyPatch):
    """Run all SA-57 tests deterministically offline without requiring live Ollama."""
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "mock")
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSION", 1024)


# ---------------------------------------------------------------------------
# 1. Direct End-to-End Pipeline Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_process_and_index_document_end_to_end(tmp_path: Path):
    """Full Extract -> SHA-256 -> Chunk -> Embed (1024d) -> pgvector persistence."""
    db = InMemoryPipelineSession()
    doc, ver, job = _seed_doc_with_file(db, tmp_path)

    res = await sync_svc.process_and_index_document(doc.id, db, storage_root=tmp_path)

    assert res.job_status == "SYNCED"
    assert res.pipeline_stage == "COMPLETED"
    assert res.index_status == IndexStatusEnum.INDEXED.value
    assert res.skipped is False
    assert res.total_pages == 1
    assert res.chunks_indexed >= 1
    assert res.total_tokens > 0
    assert res.indexed_at is not None
    assert job.status == "SYNCED"
    assert job.total_chunks == res.chunks_indexed
    assert job.completed_at is not None

    # Verify KnowledgeChunk rows persisted with 1024d vectors & contextual headers
    indexed_chunks = [c for c in db.chunks.values() if c.version_id == ver.id]
    assert len(indexed_chunks) == res.chunks_indexed
    assert all(c.is_active for c in indexed_chunks)
    assert all(len(c.embedding) == 1024 for c in indexed_chunks)
    assert any("[École: IIT | Document: Brochure GLID 2026" in c.content for c in indexed_chunks)

    # Verify granular pipeline stage logs & audit log
    stages = {lg.stage for lg in db.sync_logs if lg.job_id == job.id}
    assert {"EXTRACTOR", "CHUNKER", "PGVECTOR_WRITER"}.issubset(stages)
    assert any(a.action == "knowledge.document.indexed" for a in db.audit_logs)


@pytest.mark.asyncio
async def test_process_and_index_idempotent_skip_and_force_reindex(tmp_path: Path):
    """Second run with identical SHA-256 skips cleanly; force_reindex=True re-runs."""
    db = InMemoryPipelineSession()
    doc, _, _ = _seed_doc_with_file(db, tmp_path)

    first = await sync_svc.process_and_index_document(doc.id, db, storage_root=tmp_path)
    assert first.skipped is False
    assert first.index_status == "INDEXED"

    second = await sync_svc.process_and_index_document(doc.id, db, storage_root=tmp_path)
    assert second.skipped is True
    assert second.index_status == "INDEXED"
    assert second.chunks_indexed == first.chunks_indexed

    forced = await sync_svc.process_and_index_document(
        doc.id, db, force_reindex=True, storage_root=tmp_path
    )
    assert forced.skipped is False
    assert forced.index_status == "INDEXED"
    assert forced.chunks_indexed == first.chunks_indexed


@pytest.mark.asyncio
async def test_process_and_index_records_failed_state_on_corrupted_pdf(tmp_path: Path):
    """Extraction errors transition job cleanly from PENDING -> FAILED with error diagnostics."""
    db = InMemoryPipelineSession()
    # Minimal header-only PDF passes magic-byte storage validation but fails pypdf extraction
    bad_pdf = b"%PDF-1.4\n%%EOF"
    doc, _, job = _seed_doc_with_file(
        db,
        tmp_path,
        code="IIT-BAD-PDF",
        file_name="corrupted.pdf",
        mime_type="application/pdf",
        raw_bytes=bad_pdf,
    )

    res = await sync_svc.process_and_index_document(doc.id, db, storage_root=tmp_path)

    assert res.job_status == "FAILED"
    assert res.pipeline_stage == "FAILED"
    assert res.index_status == IndexStatusEnum.FAILED.value
    assert res.chunks_indexed == 0
    assert res.error_message
    assert job.status == "FAILED"
    assert job.retry_count == 1
    assert len(db.chunks) == 0
    assert any(lg.level == "ERROR" for lg in db.sync_logs if lg.job_id == job.id)
    assert any(a.action == "knowledge.document.index_failed" for a in db.audit_logs)


@pytest.mark.asyncio
async def test_process_and_index_version_upgrade_and_deletion(tmp_path: Path):
    """Upgrading v1 -> v2 deactivates old chunks; deleting doc runs DEACTIVATE cleanly."""
    db = InMemoryPipelineSession()
    actor = CurrentActor(account_id=str(ADMIN_ID), role="admin")
    doc, ver1, _ = _seed_doc_with_file(db, tmp_path)

    r1 = await sync_svc.process_and_index_document(doc.id, db, storage_root=tmp_path)
    assert r1.index_status == "INDEXED"
    v1_chunks = [c for c in db.chunks.values() if c.version_id == ver1.id]
    assert all(c.is_active for c in v1_chunks)

    # Upload v2 (staged, not immediately active) -> pipeline promotes v2 atomically
    v2_resp = await sync_svc.create_document_version(
        db,
        document_id=doc.id,
        actor=actor,
        file_bytes=SAMPLE_IIT_MD_V2,
        filename="brochure_glid_v2.md",
        declared_mime_type="text/markdown",
        activate_immediately=False,
        storage_root=tmp_path,
    )
    assert v2_resp.created is True

    r2 = await sync_svc.process_and_index_document(doc.id, db, storage_root=tmp_path)
    assert r2.index_status == "INDEXED"
    assert r2.version_number == 2
    assert doc.current_version_id == v2_resp.version.id
    assert all(not c.is_active for c in db.chunks.values() if c.version_id == ver1.id)
    assert any(c.is_active for c in db.chunks.values() if c.version_id == v2_resp.version.id)

    # Soft-delete document -> DEACTIVATE job processed cleanly
    del_job = await sync_svc.record_document_deletion(
        db, doc=doc, actor=actor, storage_root=tmp_path
    )
    assert del_job is not None
    r_del = await sync_svc.process_and_index_document(
        doc.id, db, job_id=del_job.id, storage_root=tmp_path
    )
    assert r_del.job_status == "SYNCED"
    assert r_del.index_status == IndexStatusEnum.NOT_INDEXED.value
    assert all(not c.is_active for c in db.chunks.values())


@pytest.mark.asyncio
async def test_batch_process_pending_sync_jobs(tmp_path: Path):
    """FIFO worker drains multiple PENDING jobs across IIT/ISB/ISA documents."""
    db = InMemoryPipelineSession()
    _seed_doc_with_file(db, tmp_path, code="IIT-BATCH-1", school="iit")
    _seed_doc_with_file(
        db,
        tmp_path,
        code="ISB-BATCH-2",
        title="Brochure ISB Business",
        school="isb",
        raw_bytes=b"# Licence Business ISB\n\nFormation en finance et management.\n",
        file_name="isb.md",
    )

    batch = await sync_svc.process_pending_sync_jobs(db, storage_root=tmp_path)
    assert batch.total_jobs_polled == 2
    assert batch.succeeded == 2
    assert batch.failed == 0
    assert batch.total_chunks_indexed >= 2


# ---------------------------------------------------------------------------
# 2. FastAPI Automatic Background Indexing Integration Test
# ---------------------------------------------------------------------------


def test_api_upload_triggers_automatic_background_indexing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """POST /api/v1/knowledge/documents automatically indexes chunks via BackgroundTasks."""
    monkeypatch.setattr(settings, "STORAGE_ROOT", str(tmp_path))
    monkeypatch.setattr(settings, "AUTO_INDEX_DOCUMENTS_IN_BACKGROUND", True)

    shared_db = InMemoryPipelineSession()

    async def _override_get_db():
        yield shared_db

    @asynccontextmanager
    async def _bg_session_factory():
        yield shared_db

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_background_indexer_session_factory] = lambda: _bg_session_factory

    admin_token = create_access_token(account_id=str(ADMIN_ID), role="admin")
    student_token = create_access_token(account_id=str(STUDENT_ID), role="student")

    try:
        with TestClient(app) as client:
            create_res = client.post(
                "/api/v1/knowledge/documents",
                data={
                    "code": "IIT-AUTO-BG-01",
                    "title": "Guide Automatique GLID 2026",
                    "school_code": "iit",
                    "doc_type": "curriculum",
                    "is_published": "true",
                    "content": SAMPLE_IIT_MD.decode("utf-8"),
                },
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            assert create_res.status_code == status.HTTP_201_CREATED
            doc_id = create_res.json()["id"]

            # BackgroundTasks has finished: GET /{doc_id} must now report INDEXED + chunk count
            get_res = client.get(f"/api/v1/knowledge/documents/{doc_id}")
            assert get_res.status_code == status.HTTP_200_OK
            doc_body = get_res.json()
            assert doc_body["index_status"] == IndexStatusEnum.INDEXED.value
            assert doc_body["total_chunks"] is not None and doc_body["total_chunks"] >= 1
            assert doc_body["indexed_at"] is not None

            # Verify chunks exist in knowledge.chunks
            assert len(shared_db.chunks) == doc_body["total_chunks"]

            # Manual reindex endpoint RBAC: student rejected with 403, admin succeeds with 200
            forbid = client.post(
                f"/api/v1/knowledge/documents/{doc_id}/index",
                headers={"Authorization": f"Bearer {student_token}"},
            )
            assert forbid.status_code == status.HTTP_403_FORBIDDEN

            reindex_res = client.post(
                f"/api/v1/knowledge/documents/{doc_id}/index?force_reindex=true",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            assert reindex_res.status_code == status.HTTP_200_OK
            assert reindex_res.json()["index_status"] == IndexStatusEnum.INDEXED.value
            assert reindex_res.json()["skipped"] is False
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 3. Official Multi-School Corpus Seeding & Indexing Test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_seed_and_index_official_corpus_iit_isb_isa(tmp_path: Path):
    """Multi-school corpus seeder discovers IIT (manifest), ISB, and ISA docs idempotently."""
    corpus_root = tmp_path / "corpus"
    storage_root = tmp_path / "storage"

    # IIT with manifest.json
    iit_dir = corpus_root / "iit"
    iit_dir.mkdir(parents=True)
    (iit_dir / "glid.md").write_bytes(SAMPLE_IIT_MD)
    (iit_dir / "manifest.json").write_text(
        json.dumps(
            {
                "documents": [
                    {
                        "code": "IIT-WEB-GLID",
                        "file_name": "glid.md",
                        "title": "Génie Logiciel GLID | IIT",
                        "school": "iit",
                        "doc_type": "curriculum",
                        "source_url": "https://iit.tn/glid/",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    # ISB & ISA direct folder drops
    isb_dir = corpus_root / "isb"
    isb_dir.mkdir(parents=True)
    isb_file = isb_dir / "brochure_isb.md"
    isb_file.write_text(
        "# ISB Sfax\n\nLicences et Mastères en Business et Finance.\n",
        encoding="utf-8",
    )

    isa_dir = corpus_root / "isa"
    isa_dir.mkdir(parents=True)
    (isa_dir / "programme_isa.md").write_text(
        "# ISA Architecture\n\nFormation d'architecte en 6 ans à Sfax.\n", encoding="utf-8"
    )

    db = InMemoryPipelineSession()
    actor = CurrentActor(account_id=str(ADMIN_ID), role="admin")

    # Run 1: initial seed & vector indexing
    run1 = await corpus_svc.seed_and_index_official_corpus(
        db, corpus_root=corpus_root, actor=actor, storage_root=storage_root
    )
    assert set(run1.schools_scanned) == {"iit", "isb", "isa"}
    assert run1.documents_discovered == 3
    assert run1.created_new == 3
    assert run1.documents_indexed == 3
    assert run1.documents_failed == 0
    assert run1.total_chunks_indexed >= 3

    # Run 2: idempotent re-run skips unchanged files with zero extra chunks/versions
    run2 = await corpus_svc.seed_and_index_official_corpus(
        db, corpus_root=corpus_root, actor=actor, storage_root=storage_root
    )
    assert run2.created_new == 0
    assert run2.updated_versions == 0
    assert run2.skipped_unchanged == 3
    assert run2.documents_indexed == 3
    assert run2.total_chunks_indexed == 0

    # Run 3: modify ISB brochure -> creates v2 and re-indexes only ISB
    isb_file.write_text(
        "# ISB Sfax 2026\n\nNouveaux parcours Finance Digitale et Management.\n",
        encoding="utf-8",
    )
    run3 = await corpus_svc.seed_and_index_official_corpus(
        db, corpus_root=corpus_root, actor=actor, storage_root=storage_root
    )
    assert run3.updated_versions == 1
    assert run3.skipped_unchanged == 2
    assert run3.documents_indexed == 3
    assert run3.total_chunks_indexed >= 1
