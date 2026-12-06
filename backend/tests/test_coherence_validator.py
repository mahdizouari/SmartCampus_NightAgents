"""Unit & HTTP tests for Bonus-S2-3: documentary coherence validator (MISMATCH_RH)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.deps import create_access_token
from app.main import app
from app.models.users import AuditLog, Candidate, CandidateDocument, CandidateProfile, DeclaredGrade
from app.services.preinscription_service import validate_transcript_vs_preinscription


class _FakeResult:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def scalar_one_or_none(self) -> Any:
        return self._items[0] if self._items else None

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._items)


class _FakeCoherenceDb:
    def __init__(
        self,
        *,
        candidate: Candidate,
        profile: CandidateProfile | None,
        document: CandidateDocument | None,
        grades: list[DeclaredGrade] | None = None,
    ) -> None:
        self.candidate = candidate
        self.profile = profile
        self.document = document
        self.grades = list(grades or [])
        self.audits: list[AuditLog] = []
        self.commits = 0

    async def get(self, model: type[Any], key: Any) -> Any:
        if model is Candidate and key == self.candidate.id:
            return self.candidate
        if (
            model is CandidateProfile
            and self.profile is not None
            and key == self.profile.candidate_id
        ):
            return self.profile
        return None

    async def execute(self, statement: Any) -> _FakeResult:
        sql = str(statement)
        if "core.candidate_profile" in sql:
            return _FakeResult([self.profile] if self.profile is not None else [])
        if "core.document" in sql:
            return _FakeResult([self.document] if self.document is not None else [])
        if "core.declared_grades" in sql:
            return _FakeResult(self.grades)
        if "core.candidate" in sql:
            return _FakeResult([self.candidate])
        return _FakeResult([])

    def add(self, obj: Any) -> None:
        if isinstance(obj, AuditLog):
            self.audits.append(obj)

    async def commit(self) -> None:
        self.commits += 1


def _seed_world(
    *,
    extracted_avg: float = 14.00,
    extracted_section: str = "Mathématiques",
    verification_status: str = "CONFIRMED_BY_STUDENT",
    grade_conf: float = 0.96,
):
    cand_id = uuid.uuid4()
    acc_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    cand = Candidate(
        id=cand_id,
        account_id=acc_id,
        candidate_number="NAU-2026-COH",
        email="coh@example.tn",
        status="ORIENTED",
        owner="JARVIS",
    )
    prof = CandidateProfile(
        candidate_id=cand_id,
        current_education_level="BAC",
        current_specialty=extracted_section,
        declared_overall_avg=Decimal(f"{extracted_avg:.2f}"),
        facts={},
        summary="",
    )
    doc = CandidateDocument(
        id=doc_id,
        candidate_id=cand_id,
        type="RELEVE_BAC",
        uri="s3://coh/bac.pdf",
        verification_status=verification_status,
        min_confidence=Decimal(f"{grade_conf:.3f}"),
        ocr_json={
            "document_type": "RELEVE_BAC",
            "diploma_stage": "BAC",
            "bac_section": extracted_section,
            "session_year": "2025",
            "general_average": extracted_avg,
        },
        uploaded_at=datetime.now(UTC),
    )
    grade = DeclaredGrade(
        id=uuid.uuid4(),
        candidate_id=cand_id,
        diploma_stage="BAC",
        subject_name="Mathématiques",
        grade_value=Decimal("15.00"),
        grade_scale=Decimal("20.00"),
        entry_source="VLM_CONFIRMED",
        source_document_id=doc_id,
        confidence_score=Decimal(f"{grade_conf:.3f}"),
    )
    db_inst = _FakeCoherenceDb(candidate=cand, profile=prof, document=doc, grades=[grade])
    return db_inst, acc_id, cand_id


@pytest.mark.asyncio
async def test_coherence_validator_matching_dossier_stays_confirmed() -> None:
    db, acc_id, cand_id = _seed_world(extracted_avg=14.10, extracted_section="Mathématiques")
    report = await validate_transcript_vs_preinscription(
        cand_id,
        {
            "declared_average": 14.00,  # delta 0.10 <= 0.25
            "declared_bac_section": "Mathématiques",
            "declared_diploma_stage": "BAC",
            "declared_session_year": "2025",
        },
        db,  # type: ignore[arg-type]
        actor_id=str(acc_id),
    )
    assert report.requires_rh_review is False
    assert report.average_mismatch is False
    assert report.section_mismatch is False
    assert report.verification_status == "CONFIRMED_BY_STUDENT"
    assert report.is_admission_decision is False
    assert db.document is not None and db.document.verification_status == "CONFIRMED_BY_STUDENT"


@pytest.mark.asyncio
async def test_coherence_validator_average_discrepancy_flags_mismatch_rh() -> None:
    db, acc_id, cand_id = _seed_world(extracted_avg=14.00, extracted_section="Mathématiques")
    report = await validate_transcript_vs_preinscription(
        cand_id,
        {
            "declared_average": 15.50,  # delta 1.50 > 0.25
            "declared_bac_section": "Mathématiques",
        },
        db,  # type: ignore[arg-type]
        actor_id=str(acc_id),
    )
    assert report.requires_rh_review is True
    assert report.average_mismatch is True
    assert report.average_delta == pytest.approx(1.5)
    assert report.verification_status == "MISMATCH_RH"
    assert report.is_admission_decision is False
    assert db.document is not None and db.document.verification_status == "MISMATCH_RH"
    assert db.candidate.status == "ORIENTED"  # HITL: never auto-rejected
    assert db.profile is not None and db.profile.facts["coherence_report"]["requires_rh_review"]
    assert len(db.audits) == 1
    assert db.audits[0].action == "PREINSCRIPTION_COHERENCE_CHECK"


@pytest.mark.asyncio
async def test_coherence_validator_section_mismatch_flags_mismatch_rh() -> None:
    db, acc_id, cand_id = _seed_world(extracted_avg=14.00, extracted_section="Mathématiques")
    report = await validate_transcript_vs_preinscription(
        cand_id,
        {
            "declared_average": 14.00,
            "declared_bac_section": "Économie et Gestion",
        },
        db,  # type: ignore[arg-type]
        actor_id=str(acc_id),
    )
    assert report.requires_rh_review is True
    assert report.section_mismatch is True
    assert report.average_mismatch is False
    assert report.verification_status == "MISMATCH_RH"


def test_http_coherence_check_endpoint_and_rbac() -> None:
    db, acc_id, cand_id = _seed_world(extracted_avg=13.00, extracted_section="Mathématiques")

    async def _override_db():
        yield db

    app.dependency_overrides[get_db] = _override_db
    try:
        with TestClient(app) as client:
            # 401 anonymous, 403 staff
            assert (
                client.post("/api/v1/preinscriptions/coherence-check", json={}).status_code == 401
            )
            admin_tok = create_access_token(account_id=str(uuid.uuid4()), role="admin")
            assert (
                client.post(
                    "/api/v1/preinscriptions/coherence-check",
                    headers={"Authorization": f"Bearer {admin_tok}"},
                    json={},
                ).status_code
                == 403
            )

            stu_tok = create_access_token(
                account_id=str(acc_id),
                role="student",
                candidate_id=str(cand_id),
            )
            resp = client.post(
                "/api/v1/preinscriptions/coherence-check",
                headers={"Authorization": f"Bearer {stu_tok}"},
                json={"declared_average": 14.5, "declared_bac_section": "Mathématiques"},
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["requires_rh_review"] is True
            assert body["average_mismatch"] is True
            assert body["verification_status"] == "MISMATCH_RH"
            assert body["is_admission_decision"] is False
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_responsable_brief_surfaces_coherence_mismatch_rh_alert() -> None:
    from app.schemas.eligibility import EligibilityEvaluationResponse
    from app.services.orientation_report_service import (
        AcademicProfileSnapshot,
        QcmBriefSummary,
        VlmVerificationSummary,
        _build_interview_talking_points_and_flags,
    )

    points, flags = _build_interview_talking_points_and_flags(
        profile=AcademicProfileSnapshot(
            current_education_level="BAC",
            current_specialty="Mathématiques",
            declared_overall_avg=14.0,
        ),
        vlm=VlmVerificationSummary(has_transcript=True, verification_status="MISMATCH_RH"),
        grades=[],
        evaluation=EligibilityEvaluationResponse(
            overall_status="ELIGIBLE",
            normalized_entry_track="bac",
            recommendations=[],
        ),
        qcm=QcmBriefSummary(),
        coherence_report={
            "requires_rh_review": True,
            "discrepancy_reasons": ["Écart de moyenne déclarée (15.50) vs relevé VLM (14.00)."],
        },
    )
    assert "VLM_MISMATCH_RH" in flags
    assert "PREINSCRIPTION_COHERENCE_MISMATCH_RH" in flags
    assert any("MISMATCH_RH" in p for p in points)
