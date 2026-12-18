"""Automated Official Corpus Seeding & Vector Indexing Service (SA-57).

Discovers official IIT / ISB / ISA / NAU documents under ``backend/data/corpus/<school>/``
(supporting both ``manifest.json`` directories like ``iit/`` and direct ``.md``/``.txt``/
``.pdf``/``.docx`` files), registers new/modified versions idempotently via SA-56 SHA-256
checks, and chains the full SA-57 pipeline (Extract -> Hash -> Chunk -> Embed -> pgvector).

Can be invoked either:
- From the CLI (`python scripts/index_corpus.py`)
- Automatically on FastAPI startup when ``AUTO_SEED_CORPUS_ON_STARTUP=true``
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.deps import CurrentActor
from app.models.catalog import Program, School
from app.models.documents_rag import (
    CorpusDocument,
    CorpusDocumentVersion,
    DocumentSyncJob,
    KnowledgeChunk,
)
from app.models.users import Account, AccountRole, Role
from app.schemas.knowledge import (
    ALLOWED_MIME_TYPES,
    ChangeTypeEnum,
    DocumentCategoryEnum,
    DocumentStatusEnum,
    SchoolCodeEnum,
    SyncActionTypeEnum,
    SyncJobStatusEnum,
    SyncLogLevelEnum,
    SyncPipelineStageEnum,
)
from app.services import document_sync_service as sync_svc
from app.services import file_storage_service as storage_svc
from app.services.rag_retrieval_service import REGULATORY_RAG_CATEGORIES

logger = logging.getLogger(__name__)

DEFAULT_CORPUS_ROOT = Path(__file__).resolve().parents[2] / "data" / "corpus"
SUPPORTED_SCHOOL_DIRS: tuple[str, ...] = (
    SchoolCodeEnum.IIT.value,
    SchoolCodeEnum.ISB.value,
    SchoolCodeEnum.ISA.value,
    SchoolCodeEnum.NAU_COMMON.value,
)
_EXT_TO_MIME: dict[str, str] = {
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
_VALID_CATEGORIES: frozenset[str] = frozenset(c.value for c in DocumentCategoryEnum)
_CODE_CLEAN_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass
class CorpusIndexingSummary:
    """Aggregated result of seeding and indexing the official IIT/ISB/ISA corpus."""

    corpus_root: str
    schools_scanned: list[str] = field(default_factory=list)
    regulatory_only: bool = False
    documents_discovered: int = 0
    created_new: int = 0
    updated_versions: int = 0
    metadata_updated: int = 0
    skipped_unchanged: int = 0
    documents_indexed: int = 0
    documents_failed: int = 0
    total_chunks_indexed: int = 0
    pruned_non_regulatory_docs: int = 0
    pruned_non_regulatory_chunks: int = 0
    errors: list[str] = field(default_factory=list)


def _derive_code_from_filename(school: str, file_name: str) -> str:
    stem = Path(file_name).stem.upper()
    cleaned = _CODE_CLEAN_RE.sub("-", stem).strip("-") or "DOC"
    return f"{school.upper()}-{cleaned}"[:64]


def _derive_title_from_filename(school: str, file_name: str) -> str:
    stem = Path(file_name).stem.replace("__", " — ").replace("_", " ").replace("-", " ").strip()
    pretty = " ".join(stem.split()).title() if stem else file_name
    return f"{pretty} | {school.upper()}"[:255]


def _infer_category_from_filename(file_name: str) -> str:
    lower = file_name.lower()
    if any(k in lower for k in ("reglement", "règlement")):
        return DocumentCategoryEnum.REGLEMENT.value
    if any(k in lower for k in ("frais", "fee", "tarif")):
        return DocumentCategoryEnum.FEES_SCHEDULE.value
    if any(k in lower for k in ("admission", "inscription", "bourse")):
        return DocumentCategoryEnum.ADMISSION_RULES.value
    if any(k in lower for k in ("faq",)):
        return DocumentCategoryEnum.FAQ.value
    if any(k in lower for k in ("filiere", "programme", "licence", "mastere", "prepa", "genie")):
        return DocumentCategoryEnum.CURRICULUM.value
    if any(k in lower for k in ("equivalence", "équivalence")):
        return DocumentCategoryEnum.EQUIVALENCE_GRID.value
    return DocumentCategoryEnum.GENERAL_BROCHURE.value


def discover_corpus_entries(
    corpus_root: Path = DEFAULT_CORPUS_ROOT,
    *,
    schools: list[str] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Discover official documents across IIT/ISB/ISA/NAU folders (manifest or file scan)."""
    if not corpus_root.exists():
        return [], []

    allowed_schools = (
        [s.strip().lower() for s in schools if s.strip()]
        if schools
        else list(SUPPORTED_SCHOOL_DIRS)
    )
    schools_scanned: list[str] = []
    entries: list[dict[str, Any]] = []

    for school in allowed_schools:
        if school not in SUPPORTED_SCHOOL_DIRS:
            continue
        school_dir = corpus_root / school
        if not school_dir.is_dir():
            continue
        schools_scanned.append(school)

        manifest_path = school_dir / "manifest.json"
        if manifest_path.exists():
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            docs = payload.get("documents")
            if isinstance(docs, list):
                for item in docs:
                    file_name = str(item["file_name"])
                    doc_path = school_dir / file_name
                    if not doc_path.exists():
                        continue
                    ext = doc_path.suffix.lower()
                    mime = _EXT_TO_MIME.get(ext, "text/markdown")
                    doc_type = str(item.get("doc_type") or DocumentCategoryEnum.GENERAL_BROCHURE)
                    if doc_type not in _VALID_CATEGORIES:
                        doc_type = DocumentCategoryEnum.GENERAL_BROCHURE.value
                    entries.append(
                        {
                            "school": str(item.get("school") or school).lower(),
                            "code": str(item["code"])[:64],
                            "title": str(item["title"])[:255],
                            "description": (
                                f"Source officielle {school.upper()} ({item['source_url']})"
                                if item.get("source_url")
                                else f"Document officiel {school.upper()}"
                            ),
                            "doc_type": doc_type,
                            "target_program_code": item.get("target_program_code"),
                            "file_name": file_name,
                            "file_path": doc_path,
                            "mime_type": mime,
                            "source_url": item.get("source_url"),
                        }
                    )
                continue

        # Direct directory discovery (supports ISB / ISA / NAU drops without manifest.json)
        for doc_path in sorted(school_dir.iterdir()):
            if not doc_path.is_file():
                continue
            ext = doc_path.suffix.lower()
            if ext not in _EXT_TO_MIME:
                continue
            entries.append(
                {
                    "school": school,
                    "code": _derive_code_from_filename(school, doc_path.name),
                    "title": _derive_title_from_filename(school, doc_path.name),
                    "description": f"Document officiel {school.upper()} ({doc_path.name})",
                    "doc_type": _infer_category_from_filename(doc_path.name),
                    "target_program_code": None,
                    "file_name": doc_path.name,
                    "file_path": doc_path,
                    "mime_type": _EXT_TO_MIME[ext],
                    "source_url": None,
                }
            )

    return schools_scanned, entries


async def _resolve_or_bootstrap_system_actor(db: AsyncSession) -> CurrentActor:
    """Resolve an existing admin/responsable account or bootstrap one on a blank DB."""
    for email, role_name in (
        ("admin@smartcampus.tn", "admin"),
        ("responsable.iit@smartcampus.tn", "responsable"),
    ):
        res = await db.execute(select(Account).where(Account.email == email))
        acc = res.scalar_one_or_none()
        if acc is not None:
            return CurrentActor(
                account_id=str(acc.id),
                role=role_name,
                school_scope=None,
                email=acc.email,
            )

    any_res = await db.execute(select(Account).limit(1))
    any_acc = any_res.scalar_one_or_none()
    if any_acc is not None:
        return CurrentActor(
            account_id=str(any_acc.id),
            role="admin",
            school_scope=None,
            email=any_acc.email,
        )

    # Blank DB bootstrap using canonical admin@smartcampus.tn
    for code, name, is_ext in (
        ("iit", "Institut International de Technologie", False),
        ("isb", "International School of Business", False),
        ("isa", "International School of Architecture", True),
    ):
        sch = (await db.execute(select(School).where(School.code == code))).scalar_one_or_none()
        if sch is None:
            db.add(School(code=code, name=name, is_extension=is_ext, is_active=True))
    await db.flush()

    role_obj = (await db.execute(select(Role).where(Role.code == "admin"))).scalar_one_or_none()
    if role_obj is None:
        role_obj = Role(
            code="admin",
            label="Administrateur Plateforme",
            description="Administrateur technique SmartCampus AI.",
        )
        db.add(role_obj)
        await db.flush()

    admin_acc = Account(
        id=uuid.uuid4(),
        email="admin@smartcampus.tn",
        full_name="Admin SmartCampus",
        auth_provider="EMAIL_OTP",
        department="Direction Système",
        is_active=True,
    )
    db.add(admin_acc)
    await db.flush()

    db.add(
        AccountRole(
            id=uuid.uuid4(),
            account_id=admin_acc.id,
            role_id=role_obj.id,
            school_scope=None,
            responsibility_scope="ALL",
        )
    )
    await db.commit()

    return CurrentActor(
        account_id=str(admin_acc.id),
        role="admin",
        school_scope=None,
        email=admin_acc.email,
    )


async def _register_initial_document(
    db: AsyncSession,
    *,
    actor: CurrentActor,
    entry: dict[str, Any],
    raw_bytes: bytes,
    target_program_id: uuid.UUID | None,
    storage_root: Path | None = None,
) -> tuple[CorpusDocument, DocumentSyncJob]:
    user_uuid = uuid.UUID(actor.account_id)
    school = entry["school"]
    code = entry["code"]
    mime_type = entry["mime_type"]
    safe_name = storage_svc.sanitize_filename(entry["file_name"])
    canonical_bytes = sync_svc.prepare_bytes_for_storage(raw_bytes, mime_type)
    sub_path = sync_svc.build_versioned_sub_path(school, code, 1, safe_name)

    meta = storage_svc.save_document_bytes(
        canonical_bytes,
        filename=safe_name,
        bucket=settings.STORAGE_BUCKET_KNOWLEDGE,
        sub_path=sub_path,
        declared_mime_type=mime_type,
        allowed_mime_types=ALLOWED_MIME_TYPES,
        storage_root=storage_root,
    )

    try:
        doc = CorpusDocument(
            id=uuid.uuid4(),
            code=code,
            title=entry["title"],
            description=entry["description"],
            school=school,
            category=entry["doc_type"],
            target_program_id=target_program_id,
            status=DocumentStatusEnum.PUBLISHED.value,
            created_by=user_uuid,
        )
        db.add(doc)
        await db.flush()

        version = CorpusDocumentVersion(
            id=uuid.uuid4(),
            document_id=doc.id,
            version_number=1,
            file_name=meta.file_name,
            file_path_storage=meta.storage_path,
            mime_type=meta.mime_type,
            file_size_bytes=meta.file_size_bytes,
            file_hash_sha256=meta.file_hash_sha256,
            uploaded_by=user_uuid,
            changelog="Initial official corpus seed (SA-57)",
            is_active=True,
        )
        db.add(version)
        await db.flush()
        doc.current_version_id = version.id

        job = DocumentSyncJob(
            id=uuid.uuid4(),
            version_id=version.id,
            action_type=SyncActionTypeEnum.INGEST.value,
            pipeline_stage=SyncPipelineStageEnum.PARSING.value,
            status=SyncJobStatusEnum.PENDING.value,
        )
        db.add(job)
        await db.flush()

        sync_svc.append_sync_log(
            db,
            job_id=job.id,
            stage=sync_svc.SYNC_LOG_STAGE_CHANGE_DETECTOR,
            level=SyncLogLevelEnum.INFO.value,
            message=f"Seeded official corpus document '{code}' v1 (NEW_DOCUMENT).",
            details={
                "change_type": ChangeTypeEnum.NEW_DOCUMENT.value,
                "document_id": str(doc.id),
                "school": school,
                "file_hash_sha256": meta.file_hash_sha256,
            },
        )
        await db.commit()
        return doc, job
    except Exception:
        await db.rollback()
        storage_svc.delete_document_bytes(meta.storage_path, storage_root=storage_root)
        raise


async def _prune_non_regulatory_bdv_chunks(
    db: AsyncSession,
    *,
    schools: list[str] | None = None,
) -> tuple[int, int]:
    """Delete vector chunks for non-regulatory categories and archive those documents."""
    stmt = select(CorpusDocument).where(
        CorpusDocument.category.notin_(REGULATORY_RAG_CATEGORIES)
    )
    if schools:
        normalized_schools = [s.strip().lower() for s in schools if s.strip()]
        if normalized_schools:
            stmt = stmt.where(CorpusDocument.school.in_(normalized_schools))

    non_reg_docs = list((await db.execute(stmt)).scalars().all())
    if not non_reg_docs:
        return 0, 0

    doc_ids = [doc.id for doc in non_reg_docs]
    del_res = await db.execute(
        delete(KnowledgeChunk).where(KnowledgeChunk.document_id.in_(doc_ids))
    )
    pruned_chunks = int(getattr(del_res, "rowcount", 0) or 0)
    pruned_docs = 0
    for doc in non_reg_docs:
        if doc.status != DocumentStatusEnum.ARCHIVED.value:
            doc.status = DocumentStatusEnum.ARCHIVED.value
            pruned_docs += 1
    await db.commit()
    return pruned_docs, pruned_chunks


async def seed_and_index_official_corpus(
    db: AsyncSession,
    *,
    corpus_root: Path = DEFAULT_CORPUS_ROOT,
    schools: list[str] | None = None,
    actor: CurrentActor | None = None,
    force_reindex: bool = False,
    regulatory_only: bool = False,
    prune_non_regulatory: bool = False,
    storage_root: Path | None = None,
) -> CorpusIndexingSummary:
    """Idempotently register and vector-index official IIT/ISB/ISA corpus docs (SA-57 / BDV)."""
    schools_scanned, entries = discover_corpus_entries(corpus_root, schools=schools)
    if regulatory_only:
        entries = [
            entry
            for entry in entries
            if entry.get("doc_type") in REGULATORY_RAG_CATEGORIES
        ]
    summary = CorpusIndexingSummary(
        corpus_root=str(corpus_root),
        schools_scanned=schools_scanned,
        regulatory_only=regulatory_only,
        documents_discovered=len(entries),
    )

    if prune_non_regulatory:
        pruned_docs, pruned_chunks = await _prune_non_regulatory_bdv_chunks(
            db,
            schools=schools_scanned or schools,
        )
        summary.pruned_non_regulatory_docs = pruned_docs
        summary.pruned_non_regulatory_chunks = pruned_chunks

    if not entries:
        return summary

    effective_actor = actor or await _resolve_or_bootstrap_system_actor(db)

    prog_res = await db.execute(select(Program.code, Program.id))
    program_id_by_code = {str(code): prog_id for code, prog_id in prog_res.all()}

    docs_to_index: list[tuple[uuid.UUID, uuid.UUID | None]] = []

    for entry in entries:
        code = entry["code"]
        raw_bytes = Path(entry["file_path"]).read_bytes()
        prog_code = entry.get("target_program_code")
        target_prog_id = program_id_by_code.get(str(prog_code)) if prog_code else None

        existing_res = await db.execute(select(CorpusDocument).where(CorpusDocument.code == code))
        existing_doc = existing_res.scalar_one_or_none()

        if existing_doc is None:
            try:
                doc, job = await _register_initial_document(
                    db,
                    actor=effective_actor,
                    entry=entry,
                    raw_bytes=raw_bytes,
                    target_program_id=target_prog_id,
                    storage_root=storage_root,
                )
            except Exception as exc:
                summary.documents_failed += 1
                summary.errors.append(f"{code}: {exc}")
                continue
            summary.created_new += 1
            docs_to_index.append((doc.id, job.id))
            continue

        metadata_changed = False
        if existing_doc.status != DocumentStatusEnum.PUBLISHED.value:
            existing_doc.status = DocumentStatusEnum.PUBLISHED.value
            metadata_changed = True
        if existing_doc.category != entry["doc_type"]:
            existing_doc.category = entry["doc_type"]
            metadata_changed = True
        if existing_doc.title != entry["title"]:
            existing_doc.title = entry["title"]
            metadata_changed = True
        if existing_doc.description != entry["description"]:
            existing_doc.description = entry["description"]
            metadata_changed = True
        if target_prog_id is not None and existing_doc.target_program_id != target_prog_id:
            existing_doc.target_program_id = target_prog_id
            metadata_changed = True
        if metadata_changed:
            await db.commit()
            summary.metadata_updated += 1

        try:
            ver_resp = await sync_svc.create_document_version(
                db,
                document_id=existing_doc.id,
                actor=effective_actor,
                file_bytes=raw_bytes,
                filename=entry["file_name"],
                declared_mime_type=entry["mime_type"],
                changelog="Updated official corpus seed (SA-57)",
                activate_immediately=True,
                storage_root=storage_root,
            )
            if ver_resp.skipped or not ver_resp.created:
                summary.skipped_unchanged += 1
                # Still ensure any previously unindexed/PENDING version gets indexed
                docs_to_index.append((existing_doc.id, None))
            else:
                summary.updated_versions += 1
                docs_to_index.append(
                    (existing_doc.id, ver_resp.sync_job.id if ver_resp.sync_job else None)
                )
        except HTTPException as exc:
            if exc.status_code != 409:
                summary.documents_failed += 1
                summary.errors.append(f"{code}: {exc.detail}")
                continue
            docs_to_index.append((existing_doc.id, None))

    for doc_id, job_id in docs_to_index:
        idx_res = await sync_svc.process_and_index_document(
            doc_id,
            db,
            job_id=job_id,
            force_reindex=force_reindex,
            storage_root=storage_root,
        )
        if idx_res.job_status == SyncJobStatusEnum.SYNCED.value:
            summary.documents_indexed += 1
            if not idx_res.skipped:
                summary.total_chunks_indexed += idx_res.chunks_indexed
        else:
            summary.documents_failed += 1
            if idx_res.error_message:
                summary.errors.append(f"{idx_res.document_code}: {idx_res.error_message}")

    return summary
