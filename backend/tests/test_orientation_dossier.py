from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api.v1.endpoints import orientation as orientation_endpoint
from app.core.database import get_db
from app.core.deps import create_access_token
from app.main import app
from app.models.users import Candidate, CandidateProfile
from app.schemas.eligibility import EligibilityEvaluationResponse
from app.schemas.orientation import OrientationDossierUpsert
from app.schemas.session import GuestSessionIssuedResponse
from app.services import orientation_dossier_service as service


class FakeDossierDb:
    def __init__(self) -> None:
        self.profiles: dict[UUID, CandidateProfile] = {}
        self.candidates: dict[UUID, Candidate] = {}
        self.commit_count = 0

    async def get(self, model: type[Any], key: UUID) -> Any:
        if model is CandidateProfile:
            return self.profiles.get(key)
        if model is Candidate:
            return self.candidates.get(key)
        return None

    def add(self, obj: Any) -> None:
        if isinstance(obj, CandidateProfile):
            self.profiles[obj.candidate_id] = obj

    async def commit(self) -> None:
        self.commit_count += 1


@pytest.mark.asyncio
async def test_guest_dossier_creation_and_status_transitions(monkeypatch: pytest.MonkeyPatch):
    session_id = uuid4()
    redis_state: dict[str, Any] = {}

    async def persist(_session_id, fields, **_kwargs):
        assert _session_id == session_id
        redis_state.update(deepcopy(fields))
        return dict(redis_state)

    async def load(_session_id, **_kwargs):
        assert _session_id == session_id
        return dict(redis_state)

    monkeypatch.setattr(service, "_persist_guest_state", persist)
    monkeypatch.setattr(service, "_load_guest_state", load)

    response = await service.upsert_guest_orientation_dossier(
        session_id,
        session_data={"step": "ANONYMOUS", "declared_facts": {}},
        payload=OrientationDossierUpsert(
            diploma_level="BAC",
            general_average=15.5,
            subject_grades=[
                {"subject_name": "Mathématiques", "grade": 16, "grade_scale": 20}
            ],
            target_schools=["IIT", "ISB", "ISA"],
        ),
    )

    assert response.actor_stage == "VISITOR"
    assert response.session_id == session_id
    assert response.status == "PROFILING"
    assert response.target_schools == ["iit", "isb", "isa"]
    assert redis_state["step"] == "PROFILING"
    assert redis_state["declared_facts"]["current_education_level"] == "BAC"

    assert await service.update_guest_orientation_status(session_id, "ELIGIBLE") is True
    selected = await service.upsert_guest_orientation_dossier(
        session_id,
        session_data=redis_state,
        payload=OrientationDossierUpsert(preferred_tracks=["PROGRAM-CODE"]),
    )

    assert selected.status == "ORIENTED"
    assert redis_state["step"] == "ORIENTED"
    assert redis_state["orientation_dossier"]["preferred_tracks"] == ["PROGRAM-CODE"]


@pytest.mark.asyncio
async def test_candidate_dossier_persists_profile_and_transitions_status():
    db = FakeDossierDb()
    candidate_id = uuid4()
    candidate = Candidate(
        id=candidate_id,
        account_id=uuid4(),
        candidate_number="NAU-2026-TEST01",
        email="candidate@example.test",
        status="AUTHENTICATED",
        owner="JARVIS",
    )
    db.candidates[candidate_id] = candidate

    response = await service.upsert_candidate_orientation_dossier(
        db,
        candidate,
        OrientationDossierUpsert(
            diploma_level="L3",
            bac_section="Sciences",
            general_average=14.25,
            target_schools=["isb"],
        ),
    )

    profile = db.profiles[candidate_id]
    assert response.actor_stage == "CANDIDATE"
    assert response.candidate_id == candidate_id
    assert response.status == "PROFILING"
    assert candidate.status == "PROFILING"
    assert profile.current_education_level == "L3"
    assert profile.declared_overall_avg == Decimal("14.25")
    assert profile.facts["target_schools"] == ["isb"]
    assert candidate.school_target == "isb"
    assert db.commit_count == 1

    assert await service.update_candidate_orientation_status(db, candidate, "ELIGIBLE") is True
    selected = await service.upsert_candidate_orientation_dossier(
        db,
        candidate,
        OrientationDossierUpsert(preferred_tracks=["PROGRAM-CODE"]),
    )
    assert selected.status == "ORIENTED"
    assert candidate.status == "ORIENTED"


@pytest.mark.asyncio
async def test_candidate_status_update_rejects_non_eligibility_target():
    db = FakeDossierDb()
    candidate = Candidate(
        id=uuid4(),
        account_id=uuid4(),
        candidate_number="NAU-2026-TEST02",
        email="candidate@example.test",
        status="PROFILING",
        owner="JARVIS",
    )

    with pytest.raises(ValueError, match="Only deterministic eligibility results"):
        await service.update_candidate_orientation_status(db, candidate, "REJECTED")

    assert candidate.status == "PROFILING"
    assert db.commit_count == 0


def test_dossier_endpoints_support_guest_and_candidate_sessions(
    monkeypatch: pytest.MonkeyPatch,
):
    db = FakeDossierDb()
    session_id = uuid4()
    candidate_id = uuid4()
    account_id = uuid4()
    candidate = Candidate(
        id=candidate_id,
        account_id=account_id,
        candidate_number="NAU-2026-TEST03",
        email="candidate@example.test",
        status="AUTHENTICATED",
        owner="JARVIS",
    )
    db.candidates[candidate_id] = candidate
    guest_state: dict[str, Any] = {"step": "ANONYMOUS", "declared_facts": {}}

    async def override_get_db():
        yield db

    async def fake_validate_guest(_request, _response, **_kwargs):
        return GuestSessionIssuedResponse(
            session_id=session_id,
            expires_at=datetime.now(UTC) + timedelta(days=7),
            session_data=deepcopy(guest_state),
        )

    async def fake_persist_guest(_session_id, fields, **_kwargs):
        guest_state.update(deepcopy(fields))
        return dict(guest_state)

    monkeypatch.setattr(
        orientation_endpoint,
        "validate_and_touch_guest_session",
        fake_validate_guest,
    )
    monkeypatch.setattr(service, "_persist_guest_state", fake_persist_guest)
    monkeypatch.setattr(service, "_load_guest_state", lambda *_args, **_kwargs: None)
    app.dependency_overrides[get_db] = override_get_db

    try:
        with TestClient(app) as client:
            guest_create = client.post(
                "/api/v1/orientation/dossier",
                json={"diploma_level": "BAC", "target_schools": ["iit", "isa"]},
            )
            assert guest_create.status_code == 200
            assert guest_create.json()["status"] == "PROFILING"
            assert guest_create.json()["actor_stage"] == "VISITOR"

            guest_read = client.get("/api/v1/orientation/dossier")
            assert guest_read.status_code == 200
            assert guest_read.json()["target_schools"] == ["iit", "isa"]

            token = create_access_token(
                account_id=str(account_id),
                candidate_id=str(candidate_id),
                role="student",
            )
            candidate_create = client.post(
                "/api/v1/orientation/dossier",
                headers={"Authorization": f"Bearer {token}"},
                json={"general_average": 14.5},
            )
            assert candidate_create.status_code == 200
            assert candidate_create.json()["status"] == "PROFILING"
            assert candidate_create.json()["actor_stage"] == "CANDIDATE"

            candidate_patch = client.patch(
                "/api/v1/orientation/dossier",
                headers={"Authorization": f"Bearer {token}"},
                json={"bac_section": "Section déclarée"},
            )
            assert candidate_patch.status_code == 200
            assert candidate_patch.json()["general_average"] == 14.5
            assert candidate_patch.json()["bac_section"] == "Section déclarée"

            cross_account_token = create_access_token(
                account_id=str(uuid4()),
                candidate_id=str(candidate_id),
                role="student",
            )
            cross_account = client.get(
                "/api/v1/orientation/dossier",
                headers={"Authorization": f"Bearer {cross_account_token}"},
            )
            assert cross_account.status_code == 403

            staff_token = create_access_token(
                account_id=str(uuid4()),
                candidate_id=str(candidate_id),
                role="responsable",
                school_scope="iit",
            )
            staff_access = client.get(
                "/api/v1/orientation/dossier",
                headers={"Authorization": f"Bearer {staff_token}"},
            )
            assert staff_access.status_code == 403
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_guest_status_update_rejects_non_eligibility_target():
    with pytest.raises(ValueError, match="Only deterministic eligibility results"):
        await service.update_guest_orientation_status(uuid4(), "ORIENTED")


def test_evaluate_eligibility_ignores_stale_guest_cookie(
    monkeypatch: pytest.MonkeyPatch,
):
    db = FakeDossierDb()

    async def override_get_db():
        yield db

    async def fake_eval(_db, _payload):
        return EligibilityEvaluationResponse(
            overall_status="ELIGIBLE",
            normalized_entry_track="bac",
            declared_profile_summary={},
            gatekeeper_results=[],
            recommendations=[],
            missing_information=[],
            hitl_notice="HITL notice",
        )

    async def expired_guest(*_args, **_kwargs):
        raise HTTPException(status_code=401, detail="Guest session expired.")

    monkeypatch.setattr(
        orientation_endpoint.svc,
        "evaluate_eligibility_and_compatibility",
        fake_eval,
    )
    monkeypatch.setattr(
        orientation_endpoint,
        "validate_and_touch_guest_session",
        expired_guest,
    )
    app.dependency_overrides[get_db] = override_get_db

    try:
        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/orientation/evaluate-eligibility",
                headers={"X-Session-ID": str(uuid4())},
                json={"current_diploma_level": "BAC", "general_average": 15.0},
            )
            assert resp.status_code == 200
            assert resp.json()["overall_status"] == "ELIGIBLE"
    finally:
        app.dependency_overrides.pop(get_db, None)
