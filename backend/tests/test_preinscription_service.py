"""HTTP and service tests for authenticated candidate pre-inscriptions (SA-82)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.deps import create_access_token
from app.main import app
from app.models.catalog import Program, School
from app.models.preinscription import Preinscription
from app.models.schools import SCHOOL_MODELS
from app.models.users import (
    AuditLog,
    Candidate,
    CandidateDocument,
    CandidateProfile,
    Consent,
    OutboxEvent,
)


class _Scalars:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _Result:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self._rows = rows or []

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalars(self) -> _Scalars:
        return _Scalars(self._rows)

    def all(self) -> list[Any]:
        return list(self._rows)


class FakePreinscriptionDb:
    def __init__(self) -> None:
        self.candidates: dict[UUID, Candidate] = {}
        self.profiles: dict[UUID, CandidateProfile] = {}
        self.schools: dict[str, School] = {}
        self.programs: dict[UUID, Program] = {}
        self.consents: list[Consent] = []
        self.documents: list[CandidateDocument] = []
        self.preinscriptions: list[Preinscription] = []
        self.dossiers: dict[UUID, Any] = {}
        self.audits: list[AuditLog] = []
        self.outbox: list[OutboxEvent] = []
        self.commits = 0
        self.rollbacks = 0

    def seed_candidate(self, *, status: str = "AUTHENTICATED") -> tuple[UUID, UUID]:
        account_id = uuid4()
        candidate_id = uuid4()
        self.candidates[candidate_id] = Candidate(
            id=candidate_id,
            account_id=account_id,
            candidate_number=f"NAU-2026-{candidate_id.hex[:8].upper()}",
            email="candidate@example.test",
            status=status,
            owner="JARVIS",
            updated_at=datetime.now(UTC),
        )
        return account_id, candidate_id

    def seed_requirements(
        self,
        *,
        candidate_id: UUID,
        school_code: str,
        education_level: str | None = "BAC",
        consent_granted: bool = True,
        document_status: str | None = "CONFIRMED_BY_STUDENT",
    ) -> UUID:
        program_id = uuid4()
        self.schools[school_code] = School(
            code=school_code,
            name=school_code.upper(),
            is_active=True,
        )
        self.programs[program_id] = Program(
            id=program_id,
            code=f"PROGRAM-{school_code.upper()}",
            school_code=school_code,
            title="Test program",
            degree_level="licence",
            degree_title="Licence",
            duration_years=3,
            study_modes=[],
            description="",
            source_document="test",
            is_active=True,
        )
        self.profiles[candidate_id] = CandidateProfile(
            candidate_id=candidate_id,
            facts={},
            current_education_level=education_level,
            current_specialty=None,
            declared_overall_avg=None,
            summary="",
            updated_at=datetime.now(UTC),
        )
        self.consents.append(
            Consent(
                id=uuid4(),
                candidate_id=candidate_id,
                purpose="ADMISSION_FOLLOWUP",
                version="2026.1",
                granted=consent_granted,
                given_at=datetime.now(UTC),
                revoked_at=None,
            )
        )
        if document_status is not None:
            self.documents.append(
                CandidateDocument(
                    id=uuid4(),
                    candidate_id=candidate_id,
                    type="RELEVE_BAC",
                    uri=f"private/{candidate_id}/transcript.pdf",
                    ocr_json={},
                    verification_status=document_status,
                    uploaded_at=datetime.now(UTC),
                )
            )
        return program_id

    async def get(self, model: type[Any], key: Any) -> Any:
        stores = {
            Candidate: self.candidates,
            CandidateProfile: self.profiles,
            School: self.schools,
            Program: self.programs,
        }
        return stores[model].get(key)

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()
        if isinstance(obj, Preinscription):
            self.preinscriptions.append(obj)
        elif isinstance(obj, AuditLog):
            self.audits.append(obj)
        elif isinstance(obj, OutboxEvent):
            self.outbox.append(obj)
        elif obj.__class__ in {models.dossier for models in SCHOOL_MODELS.values()}:
            self.dossiers[obj.id] = obj

    async def flush(self) -> None:
        for dossier in self.dossiers.values():
            if getattr(dossier, "id", None) is None:
                dossier.id = uuid4()
        for row in self.preinscriptions:
            if getattr(row, "id", None) is None:
                row.id = uuid4()
        for row in self.outbox:
            if getattr(row, "id", None) is None:
                row.id = uuid4()
        for row in self.audits:
            if getattr(row, "id", None) is None:
                row.id = uuid4()

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def execute(self, statement: Any) -> _Result:
        entity = statement.column_descriptions[0]["entity"]
        params = statement.compile().params
        if entity is Candidate:
            candidate_id = next(value for value in params.values() if isinstance(value, UUID))
            return _Result(
                [self.candidates[candidate_id]] if candidate_id in self.candidates else []
            )
        if entity is Preinscription:
            candidate_id = next(value for value in params.values() if isinstance(value, UUID))
            school_code = next(
                (value for value in params.values() if value in {"iit", "isb", "isa"}),
                None,
            )
            rows = [
                row
                for row in self.preinscriptions
                if row.candidate_id == candidate_id
                and (school_code is None or row.school_code == school_code)
            ]
            return _Result(rows)
        if entity is Consent:
            candidate_id = next(value for value in params.values() if isinstance(value, UUID))
            rows = sorted(
                (
                    row
                    for row in self.consents
                    if row.candidate_id == candidate_id and row.purpose == "ADMISSION_FOLLOWUP"
                ),
                key=lambda row: row.given_at,
                reverse=True,
            )
            return _Result(rows[:1])
        if entity is CandidateDocument:
            candidate_id = next(value for value in params.values() if isinstance(value, UUID))
            rows = sorted(
                (
                    row
                    for row in self.documents
                    if row.candidate_id == candidate_id
                    and row.type in {"RELEVE_BAC", "RELEVE_UNIVERSITAIRE"}
                    and row.verification_status in {"CONFIRMED_BY_STUDENT", "VERIFIED"}
                ),
                key=lambda row: row.uploaded_at,
                reverse=True,
            )
            return _Result(rows[:1])
        if entity in {models.dossier for models in SCHOOL_MODELS.values()}:
            schema = entity.__table__.schema
            return _Result(
                [
                    (row.id, row.status)
                    for row in self.dossiers.values()
                    if row.__table__.schema == schema
                ]
            )
        raise AssertionError(f"Unexpected query entity: {entity}")


@pytest.fixture
def preinscription_client():
    db = FakePreinscriptionDb()

    async def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        yield client, db
    app.dependency_overrides.pop(get_db, None)


def _headers(account_id: UUID, candidate_id: UUID, *, role: str = "student") -> dict[str, str]:
    token = create_access_token(
        account_id=str(account_id),
        role=role,
        candidate_id=str(candidate_id),
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("school_code", ["iit", "isb", "isa"])
def test_submission_routes_and_persists_all_school_records(
    preinscription_client: tuple[TestClient, FakePreinscriptionDb],
    school_code: str,
):
    client, db = preinscription_client
    account_id, candidate_id = db.seed_candidate()
    program_id = db.seed_requirements(
        candidate_id=candidate_id,
        school_code=school_code,
    )

    response = client.post(
        "/api/v1/preinscriptions",
        headers=_headers(account_id, candidate_id),
        json={"program_id": str(program_id), "school_code": school_code},
    )

    assert response.status_code == 201
    payload = response.json()
    assert payload["candidate_id"] == str(candidate_id)
    assert payload["program_id"] == str(program_id)
    assert payload["school_code"] == school_code
    assert payload["status"] == "PREINSCRIBED"
    assert db.candidates[candidate_id].status == "PREINSCRIBED"
    assert len(db.preinscriptions) == 1
    assert len(db.dossiers) == len(db.outbox) == len(db.audits) == 1
    assert db.outbox[0].event_type == "pre-inscription submitted"
    assert db.outbox[0].payload["school_code"] == school_code
    assert "candidate@example.test" not in str(db.outbox[0].payload)
    assert db.audits[0].actor_type == "CANDIDATE"
    assert db.commits == 1


def test_duplicate_candidate_school_submission_is_rejected(
    preinscription_client: tuple[TestClient, FakePreinscriptionDb],
):
    client, db = preinscription_client
    account_id, candidate_id = db.seed_candidate()
    program_id = db.seed_requirements(candidate_id=candidate_id, school_code="iit")
    headers = _headers(account_id, candidate_id)
    payload = {"program_id": str(program_id), "school_code": "iit"}

    first = client.post("/api/v1/preinscriptions", headers=headers, json=payload)
    second = client.post("/api/v1/preinscriptions", headers=headers, json=payload)

    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json()["detail"]["error_code"] == "PREINSCRIPTION_ALREADY_EXISTS"
    assert len(db.outbox) == len(db.audits) == 1
    assert db.commits == 1


def test_submission_requires_authenticated_candidate_and_consent(
    preinscription_client: tuple[TestClient, FakePreinscriptionDb],
):
    client, db = preinscription_client
    account_id, candidate_id = db.seed_candidate()
    program_id = db.seed_requirements(
        candidate_id=candidate_id,
        school_code="isb",
        consent_granted=False,
    )
    payload = {"program_id": str(program_id), "school_code": "isb"}

    anonymous = client.post("/api/v1/preinscriptions", json=payload)
    no_consent = client.post(
        "/api/v1/preinscriptions",
        headers=_headers(account_id, candidate_id),
        json=payload,
    )

    assert anonymous.status_code == 401
    assert no_consent.status_code == 403
    assert no_consent.json()["detail"]["error_code"] == "ADMISSION_CONSENT_REQUIRED"
    assert not db.preinscriptions
    assert not db.outbox
    assert db.commits == 0


def test_submission_requires_education_level_and_confirmed_transcript(
    preinscription_client: tuple[TestClient, FakePreinscriptionDb],
):
    client, db = preinscription_client
    account_id, candidate_id = db.seed_candidate()
    program_id = db.seed_requirements(
        candidate_id=candidate_id,
        school_code="isa",
        education_level=None,
        document_status="PENDING",
    )
    response = client.post(
        "/api/v1/preinscriptions",
        headers=_headers(account_id, candidate_id),
        json={"program_id": str(program_id), "school_code": "isa"},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["error_code"] == "PROFILE_INCOMPLETE"
    assert not db.preinscriptions
    assert db.commits == 0


def test_candidate_list_reads_live_school_dossier_status(
    preinscription_client: tuple[TestClient, FakePreinscriptionDb],
):
    client, db = preinscription_client
    account_id, candidate_id = db.seed_candidate()
    program_id = db.seed_requirements(candidate_id=candidate_id, school_code="iit")
    headers = _headers(account_id, candidate_id)
    submitted = client.post(
        "/api/v1/preinscriptions",
        headers=headers,
        json={"program_id": str(program_id), "school_code": "iit"},
    )
    assert submitted.status_code == 201
    db.dossiers[UUID(submitted.json()["dossier_id"])].status = "QCM_DONE"

    response = client.get("/api/v1/preinscriptions/me", headers=headers)

    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["status"] == "QCM_DONE"


@pytest.mark.parametrize("initial_status", ["PROFILING", "ELIGIBLE", "ORIENTED"])
def test_oriented_authenticated_candidate_can_submit_preinscription(
    preinscription_client: tuple[TestClient, FakePreinscriptionDb],
    initial_status: str,
):
    client, db = preinscription_client
    account_id, candidate_id = db.seed_candidate(status=initial_status)
    program_id = db.seed_requirements(candidate_id=candidate_id, school_code="iit")

    response = client.post(
        "/api/v1/preinscriptions",
        headers=_headers(account_id, candidate_id),
        json={"program_id": str(program_id), "school_code": "iit"},
    )

    assert response.status_code == 201
    assert response.json()["status"] == "PREINSCRIBED"
    assert db.candidates[candidate_id].status == "PREINSCRIBED"


@pytest.mark.parametrize("blocked_status", ["ANONYMOUS", "INELIGIBLE", "WITHDRAWN", "ESCALATED"])
def test_blocked_candidate_status_cannot_submit_preinscription(
    preinscription_client: tuple[TestClient, FakePreinscriptionDb],
    blocked_status: str,
):
    client, db = preinscription_client
    account_id, candidate_id = db.seed_candidate(status=blocked_status)
    program_id = db.seed_requirements(candidate_id=candidate_id, school_code="iit")

    response = client.post(
        "/api/v1/preinscriptions",
        headers=_headers(account_id, candidate_id),
        json={"program_id": str(program_id), "school_code": "iit"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["error_code"] == "CANDIDATE_STATUS_NOT_READY"
    assert db.commits == 0
