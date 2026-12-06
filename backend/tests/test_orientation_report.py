"""Unit & API tests for SA-80 (#83): Orientation Report, /responsable Dossiers & 1-Page Brief.

Covers:
1. Student Orientation Report (`GET /api/v1/orientation/report/{candidate_id}`)
2. Responsable Dossier List & Detail (`GET /api/v1/responsable/dossiers`, `/{candidate_id}`)
3. 1-Page Executive Candidate Brief (`GET /api/v1/responsable/dossiers/{candidate_id}/brief`
   and contract alias `GET /api/v1/responsable/candidates/{candidate_id}/brief`)
4. Strict RBAC, anti-IDOR ownership, and fail-closed `actor.school_scope` isolation
5. Strict HITL compliance (never emits/persists `ADMITTED`, `WAITLIST`, or `REJECTED`)
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.deps import create_access_token
from app.core.rate_limit import clear_rate_limit_store_for_tests
from app.main import app
from app.models.base import SCHOOL_CODES
from app.models.catalog import Program, ProgramPrerequisite
from app.models.scheduling_rh import Appointment, Slot
from app.models.schools import (
    SCHOOL_MODELS,
    IitBrief,
    IitDecision,
    IitDossier,
    IitQcmResult,
    IsbDossier,
)
from app.models.users import (
    Account,
    Candidate,
    CandidateDocument,
    CandidateProfile,
    Consent,
    DeclaredGrade,
)
from tests.test_eligibility_service import _build_seeded_catalog

FORBIDDEN_HITL_DECISIONS = {"ADMITTED", "WAITLIST", "REJECTED"}


# ---------------------------------------------------------------------------
# In-Memory Async Session Covering Core + School-Partitioned Tables
# ---------------------------------------------------------------------------


class _FakeScalars:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _FakeScalars:
        return _FakeScalars(self._rows)

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class InMemoryReportSession:
    """Async SQLAlchemy stub serving core + `<school>.*` ORM models for SA-80 tests."""

    def __init__(
        self,
        *,
        programs: list[Program] | None = None,
        prereqs: list[ProgramPrerequisite] | None = None,
        accounts: list[Account] | None = None,
        candidates: list[Candidate] | None = None,
        profiles: list[CandidateProfile] | None = None,
        grades: list[DeclaredGrade] | None = None,
        documents: list[CandidateDocument] | None = None,
        consents: list[Consent] | None = None,
        appointments: list[Appointment] | None = None,
        slots: list[Slot] | None = None,
        dossiers: dict[str, list[Any]] | None = None,
        qcm_results: dict[str, list[Any]] | None = None,
        briefs: dict[str, list[Any]] | None = None,
        decisions: dict[str, list[Any]] | None = None,
    ) -> None:
        seeded_progs, seeded_prereqs = _build_seeded_catalog()
        self.programs = programs if programs is not None else seeded_progs
        self.prereqs = prereqs if prereqs is not None else seeded_prereqs
        self.accounts = accounts or []
        self.candidates = candidates or []
        self.profiles = profiles or []
        self.grades = grades or []
        self.documents = documents or []
        self.consents = consents or []
        self.appointments = appointments or []
        self.slots = slots or []
        self.dossiers: dict[str, list[Any]] = {
            sc: list((dossiers or {}).get(sc, [])) for sc in SCHOOL_CODES
        }
        self.qcm_results: dict[str, list[Any]] = {
            sc: list((qcm_results or {}).get(sc, [])) for sc in SCHOOL_CODES
        }
        self.briefs: dict[str, list[Any]] = {
            sc: list((briefs or {}).get(sc, [])) for sc in SCHOOL_CODES
        }
        self.decisions: dict[str, list[Any]] = {
            sc: list((decisions or {}).get(sc, [])) for sc in SCHOOL_CODES
        }
        self.added_objects: list[Any] = []
        self.commit_count = 0
        self.rollback_count = 0

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        self.added_objects.append(obj)
        for sc in SCHOOL_CODES:
            sm = SCHOOL_MODELS[sc]
            if isinstance(obj, sm.brief):
                self.briefs[sc].append(obj)
                return
            if isinstance(obj, sm.decision):
                raise AssertionError(
                    "HITL VIOLATION: Report/brief service tried to add a decision!"
                )

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commit_count += 1

    async def rollback(self) -> None:
        self.rollback_count += 1

    async def execute(self, stmt: Any) -> _FakeResult:
        entity = stmt.column_descriptions[0]["entity"]
        compiled = stmt.compile()
        params = dict(compiled.params)

        if entity is Program:
            rows = list(self.programs)
            for key, val in params.items():
                if "is_active" in key and isinstance(val, bool):
                    rows = [p for p in rows if p.is_active == val]
                elif "id" in key and isinstance(val, uuid.UUID):
                    rows = [p for p in rows if p.id == val]
                elif "school_code" in key and isinstance(val, str):
                    rows = [p for p in rows if p.school_code == val]
                elif "code" in key and isinstance(val, (list, tuple, set)):
                    allowed = set(val)
                    rows = [p for p in rows if p.code in allowed]
            rows.sort(key=lambda p: (p.school_code, p.code))
            return _FakeResult(rows)

        if entity is ProgramPrerequisite:
            rows = list(self.prereqs)
            for key, val in params.items():
                if "program_id" in key and isinstance(val, (list, tuple, set)):
                    allowed_ids = set(val)
                    rows = [pr for pr in rows if pr.program_id in allowed_ids]
            return _FakeResult(rows)

        if entity is Account:
            target_id = next(iter(params.values()), None)
            return _FakeResult([a for a in self.accounts if a.id == target_id])

        if entity is Candidate:
            if not params:
                rows = list(self.candidates)
            else:
                school_targets: set[str] | None = None
                id_set: set[uuid.UUID] | None = None
                exact_id: uuid.UUID | None = None
                for key, val in params.items():
                    if "school_target" in key and isinstance(val, (list, tuple, set)):
                        school_targets = set(val)
                    elif "id" in key and isinstance(val, (list, tuple, set)):
                        id_set = set(val)
                    elif "id" in key and isinstance(val, uuid.UUID):
                        exact_id = val

                if exact_id is not None:
                    rows = [c for c in self.candidates if c.id == exact_id]
                elif school_targets is not None or id_set is not None:
                    rows = [
                        c
                        for c in self.candidates
                        if (school_targets and c.school_target in school_targets)
                        or (id_set and c.id in id_set)
                    ]
                else:
                    rows = list(self.candidates)
            rows.sort(
                key=lambda c: c.created_at or datetime.min.replace(tzinfo=UTC),
                reverse=True,
            )
            return _FakeResult(rows)

        if entity is CandidateProfile:
            target_id = next(iter(params.values()), None)
            return _FakeResult([cp for cp in self.profiles if cp.candidate_id == target_id])

        if entity is DeclaredGrade:
            target_id = next(iter(params.values()), None)
            return _FakeResult([gr for gr in self.grades if gr.candidate_id == target_id])

        if entity is CandidateDocument:
            target_id = next(iter(params.values()), None)
            rows = [d for d in self.documents if d.candidate_id == target_id]
            rows.sort(
                key=lambda d: d.uploaded_at or datetime.min.replace(tzinfo=UTC),
                reverse=True,
            )
            return _FakeResult(rows)

        if entity is Consent:
            rows = list(self.consents)
            for key, val in params.items():
                if "candidate_id" in key:
                    rows = [c for c in rows if c.candidate_id == val]
                elif "purpose" in key:
                    rows = [c for c in rows if c.purpose == val]
            rows.sort(
                key=lambda c: c.given_at or datetime.min.replace(tzinfo=UTC),
                reverse=True,
            )
            return _FakeResult(rows[:1])

        if entity is Appointment:
            rows = list(self.appointments)
            for key, val in params.items():
                if "candidate_id" in key:
                    rows = [a for a in rows if a.candidate_id == val]
                elif "school_code" in key:
                    rows = [a for a in rows if a.school_code == val]
            rows.sort(
                key=lambda a: a.created_at or datetime.min.replace(tzinfo=UTC),
                reverse=True,
            )
            return _FakeResult(rows[:1])

        if entity is Slot:
            target_id = next(iter(params.values()), None)
            return _FakeResult([s for s in self.slots if s.id == target_id])

        for sc in SCHOOL_CODES:
            sm = SCHOOL_MODELS[sc]
            if entity is sm.dossier:
                rows = list(self.dossiers[sc])
                for key, val in params.items():
                    if "candidate_id" in key:
                        rows = [d for d in rows if d.candidate_id == val]
                    elif "id" in key:
                        rows = [d for d in rows if d.id == val]
                rows.sort(
                    key=lambda d: d.submitted_at or datetime.min.replace(tzinfo=UTC),
                    reverse=True,
                )
                return _FakeResult(rows)

            if entity is sm.qcm_result:
                target_id = next(iter(params.values()), None)
                rows = [q for q in self.qcm_results[sc] if q.candidate_id == target_id]
                rows.sort(
                    key=lambda q: q.completed_at or datetime.min.replace(tzinfo=UTC),
                    reverse=True,
                )
                return _FakeResult(rows[:1])

            if entity is sm.brief:
                target_id = next(iter(params.values()), None)
                rows = [b for b in self.briefs[sc] if b.dossier_id == target_id]
                return _FakeResult(rows)

            if entity is sm.decision:
                target_id = next(iter(params.values()), None)
                rows = [d for d in self.decisions[sc] if d.dossier_id == target_id]
                return _FakeResult(rows)

        raise AssertionError(f"Unexpected SQLAlchemy entity queried: {entity}")


# ---------------------------------------------------------------------------
# Fixture Builder (Rich Multi-School Scenario: IIT, ISB & Unassigned)
# ---------------------------------------------------------------------------


def _build_fixture_world(*, with_human_decision: bool = False) -> tuple[
    InMemoryReportSession,
    dict[str, uuid.UUID],
]:
    now = datetime.now(UTC)
    programs, prereqs = _build_seeded_catalog()
    prog_by_code = {p.code: p for p in programs}

    # Accounts
    iit_resp_acc_id = uuid.uuid4()
    iit_cand_acc_id = uuid.uuid4()
    isb_cand_acc_id = uuid.uuid4()
    unassigned_acc_id = uuid.uuid4()

    accounts = [
        Account(
            id=iit_resp_acc_id,
            email="resp.iit@nau.tn",
            phone="+216 74 000 001",
            full_name="Dr. Karim Trabelsi",
            auth_provider="SSO",
        ),
        Account(
            id=iit_cand_acc_id,
            email="sami.benali@example.tn",
            phone="+216 22 111 222",
            full_name="Sami Ben Ali",
            auth_provider="EMAIL_OTP",
        ),
        Account(
            id=isb_cand_acc_id,
            email="ines.gharbi@example.tn",
            phone="+216 55 333 444",
            full_name="Ines Gharbi",
            auth_provider="EMAIL_OTP",
        ),
        Account(
            id=unassigned_acc_id,
            email="youssef.guest@example.tn",
            phone="+216 99 000 111",
            full_name="Youssef Mansour",
            auth_provider="EMAIL_OTP",
        ),
    ]

    # Candidates
    iit_cand_id = uuid.uuid4()
    isb_cand_id = uuid.uuid4()
    unassigned_cand_id = uuid.uuid4()

    candidates = [
        Candidate(
            id=iit_cand_id,
            account_id=iit_cand_acc_id,
            candidate_number="CAND-2026-1001",
            email="sami.benali@example.tn",
            status="QCM_DONE",
            school_target="iit",
            owner="JARVIS",
            created_at=now - timedelta(days=2),
        ),
        Candidate(
            id=isb_cand_id,
            account_id=isb_cand_acc_id,
            candidate_number="CAND-2026-2002",
            email="ines.gharbi@example.tn",
            status="PREINSCRIBED",
            school_target="isb",
            owner="JARVIS",
            created_at=now - timedelta(days=1),
        ),
        Candidate(
            id=unassigned_cand_id,
            account_id=unassigned_acc_id,
            candidate_number="CAND-2026-3003",
            email="youssef.guest@example.tn",
            status="PROFILING",
            school_target=None,
            owner="JARVIS",
            created_at=now,
        ),
    ]

    # Profiles
    profiles = [
        CandidateProfile(
            candidate_id=iit_cand_id,
            facts={
                "bac_section": "Bac Mathématiques",
                "interests": ["IA", "Data Science", "Logiciel"],
            },
            current_education_level="BAC",
            current_specialty="Mathématiques",
            declared_overall_avg=Decimal("15.60"),
            preferred_language="FR",
            summary="Bac Maths, passionné par l'IA et le génie logiciel.",
        ),
        CandidateProfile(
            candidate_id=isb_cand_id,
            facts={
                "bac_section": "Bac Économie et Gestion",
                "interests": ["Finance", "Management"],
            },
            current_education_level="LICENCE",
            current_specialty="Sciences de Gestion",
            declared_overall_avg=Decimal("13.80"),
            preferred_language="FR",
            summary="Licence gestion visant ISB Master Management.",
        ),
        CandidateProfile(
            candidate_id=unassigned_cand_id,
            facts={"bac_section": "Bac Sciences Expérimentales"},
            current_education_level="BAC",
            current_specialty="Sciences Expérimentales",
            declared_overall_avg=Decimal("12.40"),
            preferred_language="DERJA",
            summary="",
        ),
    ]

    # VLM Documents
    iit_doc_id = uuid.uuid4()
    isb_doc_id = uuid.uuid4()
    documents = [
        CandidateDocument(
            id=iit_doc_id,
            candidate_id=iit_cand_id,
            type="RELEVE_BAC",
            uri="minio://docs/sami_bac.pdf",
            ocr_json={
                "general_average": 15.20,
                "overall_confidence": 0.93,
                "min_confidence": 0.81,
                "discrepancy_detected": True,
                "needs_manual_review": True,
                "low_confidence_fields": ["physique"],
                "subjects": [
                    {"subject_name": "Mathématiques", "grade": 17.5, "confidence": 0.96},
                    {"subject_name": "Informatique", "grade": 18.0, "confidence": 0.94},
                    {"subject_name": "Physique", "grade": 14.0, "confidence": 0.81},
                ],
            },
            min_confidence=Decimal("0.810"),
            verification_status="CONFIRMED_BY_STUDENT",
            uploaded_at=now - timedelta(hours=36),
        ),
        CandidateDocument(
            id=isb_doc_id,
            candidate_id=isb_cand_id,
            type="RELEVE_UNIVERSITAIRE",
            uri="minio://docs/ines_licence.pdf",
            ocr_json={
                "general_average": 13.80,
                "overall_confidence": 0.95,
                "min_confidence": 0.91,
                "discrepancy_detected": False,
                "needs_manual_review": False,
                "low_confidence_fields": [],
                "subjects": [
                    {"subject_name": "Économie", "grade": 15.0, "confidence": 0.95},
                    {"subject_name": "Gestion", "grade": 14.5, "confidence": 0.92},
                ],
            },
            min_confidence=Decimal("0.910"),
            verification_status="CONFIRMED_BY_STUDENT",
            uploaded_at=now - timedelta(hours=12),
        ),
    ]

    # Declared & VLM grades (note: Physique declared 15.5 vs VLM 14.0 -> delta 1.5 > 0.25)
    grades = [
        DeclaredGrade(
            id=uuid.uuid4(),
            candidate_id=iit_cand_id,
            diploma_stage="BAC",
            subject_name="Mathématiques",
            grade_value=Decimal("17.50"),
            grade_scale=Decimal("20.00"),
            coefficient=Decimal("4.00"),
            entry_source="DECLARED_CHAT",
        ),
        DeclaredGrade(
            id=uuid.uuid4(),
            candidate_id=iit_cand_id,
            diploma_stage="BAC",
            subject_name="Mathématiques",
            grade_value=Decimal("17.50"),
            grade_scale=Decimal("20.00"),
            coefficient=Decimal("4.00"),
            entry_source="VLM_CONFIRMED",
            source_document_id=iit_doc_id,
            confidence_score=Decimal("0.960"),
        ),
        DeclaredGrade(
            id=uuid.uuid4(),
            candidate_id=iit_cand_id,
            diploma_stage="BAC",
            subject_name="Informatique",
            grade_value=Decimal("18.00"),
            grade_scale=Decimal("20.00"),
            coefficient=Decimal("2.00"),
            entry_source="VLM_CONFIRMED",
            source_document_id=iit_doc_id,
            confidence_score=Decimal("0.940"),
        ),
        DeclaredGrade(
            id=uuid.uuid4(),
            candidate_id=iit_cand_id,
            diploma_stage="BAC",
            subject_name="Physique",
            grade_value=Decimal("15.50"),
            grade_scale=Decimal("20.00"),
            coefficient=Decimal("3.00"),
            entry_source="DECLARED_CHAT",
        ),
        DeclaredGrade(
            id=uuid.uuid4(),
            candidate_id=iit_cand_id,
            diploma_stage="BAC",
            subject_name="Physique",
            grade_value=Decimal("14.00"),
            grade_scale=Decimal("20.00"),
            coefficient=Decimal("3.00"),
            entry_source="VLM_CONFIRMED",
            source_document_id=iit_doc_id,
            confidence_score=Decimal("0.810"),
        ),
    ]

    # Consents (IIT candidate granted; ISB & unassigned have none)
    consents = [
        Consent(
            id=uuid.uuid4(),
            candidate_id=iit_cand_id,
            purpose="ADMISSION_FOLLOWUP",
            version="v1.0",
            granted=True,
            given_at=now - timedelta(hours=30),
            revoked_at=None,
        ),
    ]

    # School-partitioned Dossiers
    iit_dossier_id = uuid.uuid4()
    isb_dossier_id = uuid.uuid4()
    iit_dossier = IitDossier(
        id=iit_dossier_id,
        dossier_number="IIT-2026-0042",
        candidate_id=iit_cand_id,
        program_id=prog_by_code["IIT-ING-DSIA"].id,
        document_id=iit_doc_id,
        confirmed_profile={"bac_section": "Bac Mathématiques"},
        status="QCM_DONE",
        submitted_at=now - timedelta(hours=24),
    )
    isb_dossier = IsbDossier(
        id=isb_dossier_id,
        dossier_number="ISB-2026-0018",
        candidate_id=isb_cand_id,
        program_id=prog_by_code["ISB-MASTER-MGMT"].id,
        document_id=isb_doc_id,
        confirmed_profile={"current_education_level": "LICENCE"},
        status="PREINSCRIBED",
        submitted_at=now - timedelta(hours=10),
    )

    # School-partitioned QCM Result for IIT candidate (7/10 -> 70%, 7.0/10, 1 weak category)
    qcm_answers = [
        {"question_id": "q1", "track_category": "logical_reasoning", "is_correct": True},
        {"question_id": "q2", "track_category": "logical_reasoning", "is_correct": True},
        {"question_id": "q3", "track_category": "logical_reasoning", "is_correct": True},
        {"question_id": "q4", "track_category": "logical_reasoning", "is_correct": True},
        {"question_id": "q5", "track_category": "domain_prerequisites", "is_correct": True},
        {"question_id": "q6", "track_category": "domain_prerequisites", "is_correct": False},
        {"question_id": "q7", "track_category": "domain_prerequisites", "is_correct": False},
        {"question_id": "q8", "track_category": "domain_prerequisites", "is_correct": False},
        {"question_id": "q9", "track_category": "academic_motivation", "is_correct": True},
        {"question_id": "q10", "track_category": "academic_motivation", "is_correct": True},
    ]
    iit_qcm = IitQcmResult(
        id=uuid.uuid4(),
        dossier_id=iit_dossier_id,
        candidate_id=iit_cand_id,
        score=Decimal("70.00"),
        total_questions=10,
        answers=qcm_answers,
        completed_at=now - timedelta(hours=6),
    )

    # Scheduled interview appointment & slot for IIT candidate
    slot_id = uuid.uuid4()
    slot = Slot(
        id=slot_id,
        responsable_id=iit_resp_acc_id,
        school_code="iit",
        start_time=datetime(2026, 7, 15, 10, 30, tzinfo=UTC),
        end_time=datetime(2026, 7, 15, 11, 0, tzinfo=UTC),
        status="BOOKED",
    )
    appt = Appointment(
        id=uuid.uuid4(),
        candidate_id=iit_cand_id,
        slot_id=slot_id,
        school_code="iit",
        state="BOOKED",
        reschedules=0,
        created_at=now - timedelta(hours=4),
    )

    decisions: dict[str, list[Any]] = {}
    if with_human_decision:
        decisions["iit"] = [
            IitDecision(
                id=uuid.uuid4(),
                dossier_id=iit_dossier_id,
                candidate_id=iit_cand_id,
                decision="ADMITTED",
                assigned_program_id=prog_by_code["IIT-ING-DSIA"].id,
                interviewer_notes="Excellent entretien technique et projet IA solide.",
                decided_by=iit_resp_acc_id,
                decided_at=now - timedelta(hours=1),
            )
        ]

    db = InMemoryReportSession(
        programs=programs,
        prereqs=prereqs,
        accounts=accounts,
        candidates=candidates,
        profiles=profiles,
        grades=grades,
        documents=documents,
        consents=consents,
        appointments=[appt],
        slots=[slot],
        dossiers={"iit": [iit_dossier], "isb": [isb_dossier]},
        qcm_results={"iit": [iit_qcm]},
        decisions=decisions,
    )
    ids = {
        "iit_cand_id": iit_cand_id,
        "isb_cand_id": isb_cand_id,
        "unassigned_cand_id": unassigned_cand_id,
        "iit_dossier_id": iit_dossier_id,
        "isb_dossier_id": isb_dossier_id,
        "iit_resp_acc_id": iit_resp_acc_id,
    }
    return db, ids


def _make_client(db: InMemoryReportSession) -> TestClient:
    clear_rate_limit_store_for_tests()

    async def _override_get_db():
        yield db

    app.dependency_overrides[get_db] = _override_get_db
    return TestClient(app)


def _auth_header(
    role: str,
    *,
    account_id: str | None = None,
    candidate_id: uuid.UUID | None = None,
    school_scope: str | None = None,
) -> dict[str, str]:
    token = create_access_token(
        account_id=account_id or str(uuid.uuid4()),
        role=role,
        candidate_id=str(candidate_id) if candidate_id else None,
        school_scope=school_scope,
    )
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# 1. Student Orientation Report Tests (GET /api/v1/orientation/report/{id})
# ---------------------------------------------------------------------------


def test_student_orientation_report_full_payload_and_checklist():
    db, ids = _build_fixture_world()
    client = _make_client(db)
    try:
        headers = _auth_header("student", candidate_id=ids["iit_cand_id"])
        resp = client.get(f"/api/v1/orientation/report/{ids['iit_cand_id']}", headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()

        assert body["candidate_id"] == str(ids["iit_cand_id"])
        assert body["candidate_number"] == "CAND-2026-1001"
        assert body["school_target"] == "iit"
        assert body["overall_eligibility_status"] == "ELIGIBLE"

        # Top 2-3 ranked shortlist from SA-79 scoped to IIT
        assert 2 <= len(body["shortlist"]) <= 3
        assert all(rec["school_code"] == "iit" for rec in body["shortlist"])
        assert body["shortlist"][0]["rank"] == 1
        assert body["shortlist"][0]["compatibility_score"] > 0

        # Eligibility rules breakdown present
        assert len(body["eligibility_rules_summary"]) >= 3
        assert all(
            rule["verdict"] not in FORBIDDEN_HITL_DECISIONS
            for rule in body["eligibility_rules_summary"]
        )

        # Grade comparison detects Physique mismatch (15.5 declared vs 14.0 VLM -> delta -1.5)
        by_subj = {g["subject_name"]: g for g in body["grade_comparisons"]}
        assert "Physique" in by_subj
        assert by_subj["Physique"]["discrepancy_flagged"] is True
        assert by_subj["Physique"]["delta"] == -1.5
        assert by_subj["Mathématiques"]["discrepancy_flagged"] is False

        # Pre-inscription checklist: profile, confirmed Bac transcript & INPDP consent ready
        docs_by_code = {d["document_code"]: d for d in body["required_documents"]}
        assert docs_by_code["ACADEMIC_PROFILE"]["status"] == "COMPLETE"
        assert docs_by_code["RELEVE_BAC"]["status"] == "CONFIRMED_BY_STUDENT"
        assert docs_by_code["INPDP_CONSENT"]["status"] == "GRANTED"

        # HITL disclaimer present
        assert "NAU Responsable" in body["hitl_notice"]
        assert "ADMITTED" in body["hitl_notice"]
    finally:
        app.dependency_overrides.clear()


def test_student_orientation_report_passerelle_missing_documents_checklist():
    db, ids = _build_fixture_world()
    client = _make_client(db)
    try:
        # ISB candidate has Licence + confirmed transcript, but NO INPDP consent or DIPLOME
        headers = _auth_header("student", candidate_id=ids["isb_cand_id"])
        resp = client.get(f"/api/v1/orientation/report/{ids['isb_cand_id']}", headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()

        docs_by_code = {d["document_code"]: d for d in body["required_documents"]}
        assert docs_by_code["RELEVE_UNIVERSITAIRE"]["status"] == "CONFIRMED_BY_STUDENT"
        assert docs_by_code["INPDP_CONSENT"]["status"] == "MISSING"
        assert docs_by_code["DIPLOME_OU_EQUIVALENCE"]["status"] == "RECOMMENDED"
    finally:
        app.dependency_overrides.clear()


def test_student_orientation_report_rbac_anti_idor_and_school_scope():
    db, ids = _build_fixture_world()
    client = _make_client(db)
    try:
        # 1. Anonymous visitor -> 401
        r_anon = client.get(f"/api/v1/orientation/report/{ids['iit_cand_id']}")
        assert r_anon.status_code == 401

        # 2. Student accessing another student's report -> 403 (anti-IDOR)
        other_student = _auth_header("student", candidate_id=ids["isb_cand_id"])
        r_idor = client.get(
            f"/api/v1/orientation/report/{ids['iit_cand_id']}",
            headers=other_student,
        )
        assert r_idor.status_code == 403

        # 3. Student probing nonexistent UUID -> 403 (no UUID enumeration)
        r_enum = client.get(
            f"/api/v1/orientation/report/{uuid.uuid4()}",
            headers=other_student,
        )
        assert r_enum.status_code == 403

        # 4. Responsable (iit) accessing IIT candidate -> 200
        resp_iit = _auth_header("responsable", school_scope="iit")
        r_ok = client.get(f"/api/v1/orientation/report/{ids['iit_cand_id']}", headers=resp_iit)
        assert r_ok.status_code == 200

        # 5. Responsable (iit) accessing ISB candidate -> 403
        r_cross = client.get(f"/api/v1/orientation/report/{ids['isb_cand_id']}", headers=resp_iit)
        assert r_cross.status_code == 403

        # 6. Responsable (iit) accessing unassigned candidate (school_target=None) -> 403
        r_unassigned = client.get(
            f"/api/v1/orientation/report/{ids['unassigned_cand_id']}",
            headers=resp_iit,
        )
        assert r_unassigned.status_code == 403

        # 7. Responsable missing school_scope -> 403
        resp_noscope = _auth_header("responsable", school_scope=None)
        r_noscope = client.get(
            f"/api/v1/orientation/report/{ids['iit_cand_id']}",
            headers=resp_noscope,
        )
        assert r_noscope.status_code == 403

        # 8. Admin accessing unknown UUID -> 404
        admin_hdr = _auth_header("admin")
        r_404 = client.get(f"/api/v1/orientation/report/{uuid.uuid4()}", headers=admin_hdr)
        assert r_404.status_code == 404
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 2. Responsable Dossiers List & Detail (/api/v1/responsable/dossiers)
# ---------------------------------------------------------------------------


def test_responsable_dossiers_list_frontend_contract_and_school_isolation():
    db, ids = _build_fixture_world()
    client = _make_client(db)
    try:
        # Anonymous -> 401; Student -> 403
        assert client.get("/api/v1/responsable/dossiers").status_code == 401
        student_hdr = _auth_header("student", candidate_id=ids["iit_cand_id"])
        assert client.get("/api/v1/responsable/dossiers", headers=student_hdr).status_code == 403

        # IIT Responsable sees ONLY IIT dossiers (zero ISB or unassigned candidates)
        resp_iit = _auth_header("responsable", school_scope="iit")
        r_list = client.get("/api/v1/responsable/dossiers", headers=resp_iit)
        assert r_list.status_code == 200, r_list.text
        items = r_list.json()
        assert isinstance(items, list)
        assert len(items) == 1

        card = items[0]
        # Verify exact camelCase fields consumed by Next.js ResponsableDashboard.tsx
        assert card["id"] == str(ids["iit_cand_id"])
        assert card["candidateId"] == str(ids["iit_cand_id"])
        assert card["dossierId"] == str(ids["iit_dossier_id"])
        assert card["candidateNumber"] == "IIT-2026-0042"
        assert card["fullName"] == "Sami Ben Ali"
        assert card["email"] == "sami.benali@example.tn"
        assert card["phone"] == "+216 22 111 222"
        assert card["targetSchool"] == "IIT"
        assert "Data Science" in card["targetTrack"]
        assert card["status"] == "QCM_DONE"
        assert card["declaredOrientationScore"] is not None
        assert card["releveOcrConfidence"] == 0.93
        assert card["qcmScore"] == 7.0  # /10 scale for `{d.qcmScore}/10` UI display
        assert card["qcmScorePct"] == 70.0
        assert card["qcmTotalQuestions"] == 10
        assert card["interviewSlot"] == {
            "date": "2026-07-15",
            "startTime": "10:30",
            "status": "BOOKED",
            "responsableName": "Dr. Karim Trabelsi",
        }
        assert "Fiche Synthétique Candidat" in card["briefSummary"]
        assert card["humanDecision"] is None
        assert card["submittedAt"]

        # IIT Responsable requesting ?school=ISB -> 403
        r_cross = client.get("/api/v1/responsable/dossiers?school=ISB", headers=resp_iit)
        assert r_cross.status_code == 403

        # Responsable with missing school_scope -> 403
        r_noscope = client.get(
            "/api/v1/responsable/dossiers",
            headers=_auth_header("responsable", school_scope=None),
        )
        assert r_noscope.status_code == 403

        # Admin sees both IIT & ISB (never unassigned), supports ?school and ?status filters
        admin_hdr = _auth_header("admin")
        r_all = client.get("/api/v1/responsable/dossiers", headers=admin_hdr)
        assert r_all.status_code == 200
        assert {item["targetSchool"] for item in r_all.json()} == {"IIT", "ISB"}

        r_isb = client.get("/api/v1/responsable/dossiers?school=ISB", headers=admin_hdr)
        assert r_isb.status_code == 200
        assert len(r_isb.json()) == 1
        assert r_isb.json()[0]["targetSchool"] == "ISB"

        r_status = client.get("/api/v1/responsable/dossiers?status=QCM_DONE", headers=admin_hdr)
        assert r_status.status_code == 200
        assert [item["candidateId"] for item in r_status.json()] == [str(ids["iit_cand_id"])]

        # Invalid school filter -> 422
        r_bad = client.get("/api/v1/responsable/dossiers?school=INVALID", headers=admin_hdr)
        assert r_bad.status_code == 422
    finally:
        app.dependency_overrides.clear()


def test_responsable_single_dossier_detail_by_candidate_and_dossier_id():
    db, ids = _build_fixture_world()
    client = _make_client(db)
    try:
        resp_iit = _auth_header("responsable", school_scope="iit")
        r_by_cand = client.get(
            f"/api/v1/responsable/dossiers/{ids['iit_cand_id']}",
            headers=resp_iit,
        )
        assert r_by_cand.status_code == 200
        assert r_by_cand.json()["dossierId"] == str(ids["iit_dossier_id"])

        r_by_dossier = client.get(
            f"/api/v1/responsable/dossiers/{ids['iit_dossier_id']}",
            headers=resp_iit,
        )
        assert r_by_dossier.status_code == 200
        assert r_by_dossier.json()["candidateId"] == str(ids["iit_cand_id"])

        # Cross-school candidate -> 403; cross-school dossier_id -> 404 (zero cross-school leak)
        assert (
            client.get(
                f"/api/v1/responsable/dossiers/{ids['isb_cand_id']}",
                headers=resp_iit,
            ).status_code
            == 403
        )
        assert (
            client.get(
                f"/api/v1/responsable/dossiers/{ids['isb_dossier_id']}",
                headers=resp_iit,
            ).status_code
            == 404
        )

        # Admin requesting unassigned candidate on /dossiers/{id} -> clean 404 (not 500)
        admin_hdr = _auth_header("admin")
        assert (
            client.get(
                f"/api/v1/responsable/dossiers/{ids['unassigned_cand_id']}",
                headers=admin_hdr,
            ).status_code
            == 404
        )
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 3. 1-Page Executive Brief Tests (/dossiers/{id}/brief & /candidates/{id}/brief)
# ---------------------------------------------------------------------------


def test_executive_brief_aggregates_vlm_grades_qcm_tracks_and_persists_brief():
    db, ids = _build_fixture_world()
    client = _make_client(db)
    try:
        resp_iit = _auth_header("responsable", school_scope="iit")
        r_brief = client.get(
            f"/api/v1/responsable/dossiers/{ids['iit_cand_id']}/brief",
            headers=resp_iit,
        )
        assert r_brief.status_code == 200, r_brief.text
        body = r_brief.json()

        assert body["candidate_id"] == str(ids["iit_cand_id"])
        assert body["dossier_id"] == str(ids["iit_dossier_id"])
        assert body["target_school"] == "IIT"
        assert body["full_name"] == "Sami Ben Ali"
        assert body["brief_id"] is not None

        # VLM verification summary
        vlm = body["vlm_verification"]
        assert vlm["has_transcript"] is True
        assert vlm["verification_status"] == "CONFIRMED_BY_STUDENT"
        assert vlm["overall_confidence"] == 0.93
        assert vlm["min_confidence"] == 0.81
        assert vlm["discrepancy_detected"] is True
        assert vlm["needs_manual_review"] is True
        assert "physique" in vlm["low_confidence_fields"]

        # Grade comparisons
        phys = next(g for g in body["grade_comparisons"] if g["subject_name"] == "Physique")
        assert phys["declared_grade"] == 15.5
        assert phys["extracted_grade"] == 14.0
        assert phys["discrepancy_flagged"] is True

        # Top recommended tracks from SA-79
        assert 2 <= len(body["top_recommended_tracks"]) <= 3
        assert all(t["school_code"] == "iit" for t in body["top_recommended_tracks"])

        # QCM summary & category breakdown (SA-87 / SA-88)
        qcm = body["qcm_summary"]
        assert qcm["completed"] is True
        assert qcm["score_pct"] == 70.0
        assert qcm["score_out_of_10"] == 7.0
        assert qcm["total_questions"] == 10
        assert qcm["correct_count"] == 7
        cats = {c["category"]: c for c in qcm["category_breakdown"]}
        assert cats["logical_reasoning"]["accuracy_pct"] == 100.0
        assert cats["domain_prerequisites"]["accuracy_pct"] == 25.0
        assert cats["academic_motivation"]["accuracy_pct"] == 100.0

        # Interview slot + decision support flags + talking points + Markdown
        assert body["interview_slot"]["responsableName"] == "Dr. Karim Trabelsi"
        assert "VLM_MISMATCH_RH" in body["decision_support_flags"]
        assert "LOW_VLM_CONFIDENCE" in body["decision_support_flags"]
        assert "QCM_REVIEW_TOPICS" in body["decision_support_flags"]
        assert len(body["interview_talking_points"]) >= 3
        assert "# Fiche Synthétique Candidat (1-Page Brief)" in body["executive_summary_markdown"]
        assert "70.0%" in body["executive_summary_markdown"]

        # Persisted in `<school>.briefs` (iit.briefs)
        assert len(db.briefs["iit"]) == 1
        assert isinstance(db.briefs["iit"][0], IitBrief)
        assert db.commit_count == 1
        first_brief_id = body["brief_id"]

        # Calling alias route updates the existing brief row in-place (no duplicate!)
        r_alias = client.get(
            f"/api/v1/responsable/candidates/{ids['iit_dossier_id']}/brief",
            headers=resp_iit,
        )
        assert r_alias.status_code == 200, r_alias.text
        assert r_alias.json()["brief_id"] == first_brief_id
        assert len(db.briefs["iit"]) == 1
    finally:
        app.dependency_overrides.clear()


def test_executive_brief_rbac_and_cross_school_isolation():
    db, ids = _build_fixture_world()
    client = _make_client(db)
    try:
        # Anonymous -> 401
        assert (
            client.get(f"/api/v1/responsable/dossiers/{ids['iit_cand_id']}/brief").status_code
            == 401
        )
        # Student -> 403
        student_hdr = _auth_header("student", candidate_id=ids["iit_cand_id"])
        assert (
            client.get(
                f"/api/v1/responsable/dossiers/{ids['iit_cand_id']}/brief",
                headers=student_hdr,
            ).status_code
            == 403
        )
        # IIT responsable accessing ISB candidate -> 403
        resp_iit = _auth_header("responsable", school_scope="iit")
        assert (
            client.get(
                f"/api/v1/responsable/dossiers/{ids['isb_cand_id']}/brief",
                headers=resp_iit,
            ).status_code
            == 403
        )
        # IIT responsable accessing ISB dossier_id -> 404 (no leak)
        assert (
            client.get(
                f"/api/v1/responsable/dossiers/{ids['isb_dossier_id']}/brief",
                headers=resp_iit,
            ).status_code
            == 404
        )
        # IIT responsable accessing unassigned candidate -> 403 (fail-closed)
        assert (
            client.get(
                f"/api/v1/responsable/dossiers/{ids['unassigned_cand_id']}/brief",
                headers=resp_iit,
            ).status_code
            == 403
        )
        # Unknown UUID -> 404
        assert (
            client.get(
                f"/api/v1/responsable/dossiers/{uuid.uuid4()}/brief",
                headers=resp_iit,
            ).status_code
            == 404
        )
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 4. Strict HITL Compliance Tests
# ---------------------------------------------------------------------------


def test_hitl_compliance_reports_and_briefs_never_emit_or_persist_decisions():
    db, ids = _build_fixture_world(with_human_decision=False)
    client = _make_client(db)
    try:
        student_hdr = _auth_header("student", candidate_id=ids["iit_cand_id"])
        resp_iit = _auth_header("responsable", school_scope="iit")

        r_report = client.get(
            f"/api/v1/orientation/report/{ids['iit_cand_id']}",
            headers=student_hdr,
        )
        r_list = client.get("/api/v1/responsable/dossiers", headers=resp_iit)
        r_brief = client.get(
            f"/api/v1/responsable/dossiers/{ids['iit_cand_id']}/brief",
            headers=resp_iit,
        )

        assert r_report.status_code == 200
        assert r_list.status_code == 200
        assert r_brief.status_code == 200

        # Candidate status remains strictly unchanged (never ADMITTED / WAITLIST / REJECTED)
        iit_cand = next(c for c in db.candidates if c.id == ids["iit_cand_id"])
        assert iit_cand.status == "QCM_DONE"
        assert iit_cand.status not in FORBIDDEN_HITL_DECISIONS

        # Zero rows ever added to `<school>.decisions`
        for sc in SCHOOL_CODES:
            assert len(db.decisions[sc]) == 0

        # Payloads never emit forbidden admission verdicts as automated results
        assert r_report.json()["overall_eligibility_status"] not in FORBIDDEN_HITL_DECISIONS
        assert r_brief.json()["eligibility_verdict"] not in FORBIDDEN_HITL_DECISIONS
        assert r_brief.json()["existing_human_decision"] is None
        assert "NAU Responsable" in r_brief.json()["hitl_notice"]
        assert "ADMITTED" in r_brief.json()["hitl_notice"]
        assert "WAITLIST" in r_brief.json()["hitl_notice"]
        assert "REJECTED" in r_brief.json()["hitl_notice"]
    finally:
        app.dependency_overrides.clear()


def test_existing_human_decision_is_surfaced_read_only_in_cockpit_and_brief():
    db, ids = _build_fixture_world(with_human_decision=True)
    client = _make_client(db)
    try:
        resp_iit = _auth_header("responsable", school_scope="iit")

        r_list = client.get("/api/v1/responsable/dossiers", headers=resp_iit)
        assert r_list.status_code == 200
        card = r_list.json()[0]
        assert card["humanDecision"]["decision"] == "ADMITTED"
        assert card["humanDecision"]["decidedBy"] == "Dr. Karim Trabelsi"
        assert "projet IA solide" in card["humanDecision"]["notes"]

        r_brief = client.get(
            f"/api/v1/responsable/dossiers/{ids['iit_cand_id']}/brief?persist=false",
            headers=resp_iit,
        )
        assert r_brief.status_code == 200
        assert r_brief.json()["existing_human_decision"]["decision"] == "ADMITTED"
        assert len(db.decisions["iit"]) == 1
        assert db.commit_count == 0
    finally:
        app.dependency_overrides.clear()


def test_responsable_report_prevalidates_missing_scope_and_scopes_appointments():
    """Missing-scope responsable gets 403 on unknown UUID; briefs ignore other-school RDVs."""
    db, ids = _build_fixture_world()
    # Add a newer ISB appointment for the IIT candidate to ensure IIT brief filters it out
    isb_slot_id = uuid.uuid4()
    isb_resp_id = uuid.uuid4()
    db.accounts.append(
        Account(
            id=isb_resp_id,
            email="isb.resp@nau.tn",
            full_name="Dr. ISB Only",
            auth_provider="EMAIL_OTP",
            is_active=True,
        )
    )
    db.slots.append(
        Slot(
            id=isb_slot_id,
            school_code="isb",
            responsable_id=isb_resp_id,
            start_time=datetime(2026, 8, 1, 14, 0, tzinfo=UTC),
            end_time=datetime(2026, 8, 1, 14, 30, tzinfo=UTC),
            status="BOOKED",
        )
    )
    db.appointments.append(
        Appointment(
            id=uuid.uuid4(),
            candidate_id=ids["iit_cand_id"],
            slot_id=isb_slot_id,
            school_code="isb",
            state="BOOKED",
            created_at=datetime(2026, 7, 20, 9, 0, tzinfo=UTC),
        )
    )

    client = _make_client(db)
    try:
        # 1. Missing-scope responsable gets 403 even on an unknown UUID (consistent with /brief)
        noscope_hdr = _auth_header("responsable", school_scope=None)
        r_noscope = client.get(f"/api/v1/orientation/report/{uuid.uuid4()}", headers=noscope_hdr)
        assert r_noscope.status_code == 403

        # 2. IIT brief/dossier still shows the IIT appointment, never the newer ISB one
        resp_iit = _auth_header("responsable", school_scope="iit")
        r_brief = client.get(
            f"/api/v1/responsable/dossiers/{ids['iit_cand_id']}/brief?persist=false",
            headers=resp_iit,
        )
        assert r_brief.status_code == 200
        slot_summary = r_brief.json()["interview_slot"]
        assert slot_summary is not None
        assert slot_summary["date"] == "2026-07-15"
        assert slot_summary["responsableName"] == "Dr. Karim Trabelsi"
    finally:
        app.dependency_overrides.clear()
