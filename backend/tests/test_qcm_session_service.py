"""Unit and HTTP integration tests for interactive adaptive QCM sessions (SA-87)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.deps import create_access_token
from app.main import app
from app.models.preinscription import Preinscription
from app.models.schools import SCHOOL_MODELS
from app.models.users import AuditLog, Candidate, CandidateProfile, OutboxEvent
from app.services import qcm_session_service as svc
from app.services.qcm_bank_service import query_question_bank


class _ScalarResult:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def scalar_one_or_none(self) -> Any:
        return self._items[0] if self._items else None


class FakeQcmDb:
    def __init__(self) -> None:
        self.candidates: dict[UUID, Candidate] = {}
        self.profiles: dict[UUID, CandidateProfile] = {}
        self.preinscriptions: dict[UUID, Preinscription] = {}
        self.dossiers: dict[UUID, Any] = {}
        self.qcm_results: list[Any] = []
        self.audits: list[AuditLog] = []
        self.outbox: list[OutboxEvent] = []
        self.commits = 0

    def seed_preinscribed_candidate(
        self,
        *,
        school_code: str = "iit",
        candidate_status: str = "PREINSCRIBED",
        preinscription_status: str = "PREINSCRIBED",
    ) -> tuple[UUID, UUID, UUID, UUID]:
        account_id = uuid4()
        candidate_id = uuid4()
        program_id = uuid4()
        dossier_id = uuid4()
        preinscription_id = uuid4()

        self.candidates[candidate_id] = Candidate(
            id=candidate_id,
            account_id=account_id,
            candidate_number=f"NAU-2026-{uuid4().hex[:6].upper()}",
            email="candidate@example.test",
            status=candidate_status,
            owner="JARVIS",
        )
        dossier_cls = SCHOOL_MODELS[school_code].dossier
        self.dossiers[dossier_id] = dossier_cls(
            id=dossier_id,
            dossier_number=f"{school_code.upper()}-{uuid4().hex[:10].upper()}",
            candidate_id=candidate_id,
            program_id=program_id,
            confirmed_profile={"current_education_level": "BAC"},
            status=preinscription_status,
        )
        self.preinscriptions[preinscription_id] = Preinscription(
            id=preinscription_id,
            candidate_id=candidate_id,
            program_id=program_id,
            school_code=school_code,
            dossier_id=dossier_id,
            status=preinscription_status,
            submitted_at=datetime.now(UTC),
        )
        return account_id, candidate_id, dossier_id, preinscription_id

    async def get(self, model: type[Any], key: UUID) -> Any:
        if model is Candidate:
            return self.candidates.get(key)
        if model is CandidateProfile:
            return self.profiles.get(key)
        for bundle in SCHOOL_MODELS.values():
            if model is bundle.dossier:
                return self.dossiers.get(key)
        return None

    async def execute(self, statement: Any) -> _ScalarResult:
        entity = statement.column_descriptions[0]["entity"]
        params = statement.compile().params
        if entity is Candidate:
            target_id = next(iter(params.values()), None)
            row = self.candidates.get(target_id)
            return _ScalarResult([row] if row is not None else [])
        if entity is Preinscription:
            values = list(params.values())
            matches: list[Preinscription] = []
            for pre in self.preinscriptions.values():
                if len(values) == 1 and pre.id == values[0]:
                    matches.append(pre)
                elif (
                    len(values) == 2
                    and pre.candidate_id == values[0]
                    and pre.school_code == values[1]
                ):
                    matches.append(pre)
            return _ScalarResult(matches)
        raise AssertionError(f"Unexpected query entity: {entity}")

    def add(self, obj: Any) -> None:
        if isinstance(obj, AuditLog):
            self.audits.append(obj)
        elif isinstance(obj, OutboxEvent):
            self.outbox.append(obj)
        elif isinstance(obj, CandidateProfile):
            self.profiles[obj.candidate_id] = obj
        else:
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()
            self.qcm_results.append(obj)

    async def flush(self) -> None:
        for obj in self.qcm_results:
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()

    async def commit(self) -> None:
        self.commits += 1


def _auth_headers(account_id: UUID, candidate_id: UUID, *, role: str = "student") -> dict[str, str]:
    token = create_access_token(
        account_id=str(account_id),
        candidate_id=str(candidate_id),
        role=role,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def qcm_client(monkeypatch: pytest.MonkeyPatch):
    db = FakeQcmDb()
    svc.clear_local_qcm_sessions_for_tests()
    # Keep unit tests fully offline by bypassing live Redis
    monkeypatch.setattr(svc, "is_redis_temporarily_unavailable", lambda: True)

    async def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as client:
            yield client, db
    finally:
        app.dependency_overrides.pop(get_db, None)
        svc.clear_local_qcm_sessions_for_tests()


def _assert_no_answer_key_leaked(payload: dict[str, Any]) -> None:
    raw = str(payload)
    assert "correct_option" not in raw
    assert "explanation" not in raw
    assert "is_correct" not in raw


@pytest.mark.parametrize("school_code", ["iit", "isb", "isa"])
def test_progressive_adaptive_qcm_lifecycle_and_outbox_handoff(
    qcm_client: tuple[TestClient, FakeQcmDb],
    school_code: str,
):
    client, db = qcm_client
    account_id, candidate_id, dossier_id, preinscription_id = db.seed_preinscribed_candidate(
        school_code=school_code
    )
    headers = _auth_headers(account_id, candidate_id)
    bank = {q.id: q for q in query_question_bank(school_code=school_code)}

    start_resp = client.post(
        "/api/v1/qcm/sessions/start",
        headers=headers,
        json={"school_code": school_code, "question_count": 5, "seed": 42},
    )
    assert start_resp.status_code == 201
    session = start_resp.json()
    _assert_no_answer_key_leaked(session)
    assert session["status"] == "IN_PROGRESS"
    assert session["total_questions"] == 5
    assert session["answered_count"] == 0
    assert session["current_difficulty"] == "medium"
    assert session["current_question"] is not None
    session_id = session["session_id"]

    # Answer 1st question CORRECTLY -> difficulty adapts medium -> hard
    q1_id = session["current_question"]["id"]
    ans1 = client.post(
        f"/api/v1/qcm/sessions/{session_id}/answer",
        headers=headers,
        json={"question_id": q1_id, "selected_option": bank[q1_id].correct_option},
    )
    assert ans1.status_code == 200
    s1 = ans1.json()
    _assert_no_answer_key_leaked(s1)
    assert s1["answered_count"] == 1
    assert s1["current_difficulty"] == "hard"
    assert s1["current_question"]["difficulty"] == "hard"

    # Answer 2nd question INCORRECTLY -> difficulty adapts hard -> medium
    q2_id = s1["current_question"]["id"]
    wrong_opt = next(opt for opt in ("A", "B", "C", "D") if opt != bank[q2_id].correct_option)
    ans2 = client.post(
        f"/api/v1/qcm/sessions/{session_id}/answer",
        headers=headers,
        json={"question_id": q2_id, "selected_option": wrong_opt},
    )
    assert ans2.status_code == 200
    s2 = ans2.json()
    _assert_no_answer_key_leaked(s2)
    assert s2["answered_count"] == 2
    assert s2["current_difficulty"] == "medium"

    # Answer remaining 3 questions progressively (all correct)
    state_now = s2
    for expected_answered in (3, 4, 5):
        qid = state_now["current_question"]["id"]
        resp = client.post(
            f"/api/v1/qcm/sessions/{session_id}/answer",
            headers=headers,
            json={"question_id": qid, "selected_option": bank[qid].correct_option},
        )
        assert resp.status_code == 200
        state_now = resp.json()
        _assert_no_answer_key_leaked(state_now)
        assert state_now["answered_count"] == expected_answered

    # GET session progress before submit (still no answer keys leaked)
    get_resp = client.get(f"/api/v1/qcm/sessions/{session_id}", headers=headers)
    assert get_resp.status_code == 200
    _assert_no_answer_key_leaked(get_resp.json())
    assert get_resp.json()["answered_count"] == 5
    assert get_resp.json()["score_pct"] is None

    # Submit final QCM session -> persists <school>.qcm_results, QCM_DONE, audit & outbox
    submit_resp = client.post(f"/api/v1/qcm/sessions/{session_id}/submit", headers=headers)
    assert submit_resp.status_code == 200
    final = submit_resp.json()
    assert final["status"] == "SUBMITTED"
    assert final["score_pct"] == 80.0  # 4/5 correct
    assert final["qcm_result_id"] is not None
    assert final["candidate_status"] == "QCM_DONE"
    assert "Responsable NAU" in final["hitl_notice"]

    assert db.candidates[candidate_id].status == "QCM_DONE"
    assert db.preinscriptions[preinscription_id].status == "QCM_DONE"
    assert db.dossiers[dossier_id].status == "QCM_DONE"
    assert len(db.qcm_results) == 1
    assert len(db.audits) == 1
    assert db.audits[0].action == "qcm.submitted"
    assert len(db.outbox) == 1
    assert db.outbox[0].event_type == "qcm_completed"
    assert db.outbox[0].payload["school_code"] == school_code
    assert db.commits == 1


def test_qcm_security_anti_idor_and_validation_guards(
    qcm_client: tuple[TestClient, FakeQcmDb],
):
    client, db = qcm_client
    acc1, cand1, _, _ = db.seed_preinscribed_candidate(school_code="iit")
    acc2, cand2, _, _ = db.seed_preinscribed_candidate(school_code="isb")
    headers1 = _auth_headers(acc1, cand1)
    headers2 = _auth_headers(acc2, cand2)

    # 1. Unauthenticated -> 401
    assert client.post("/api/v1/qcm/sessions/start", json={"school_code": "iit"}).status_code == 401

    # 2. Staff role -> 403
    staff_headers = _auth_headers(uuid4(), cand1, role="responsable")
    assert (
        client.post(
            "/api/v1/qcm/sessions/start",
            headers=staff_headers,
            json={"school_code": "iit"},
        ).status_code
        == 403
    )

    # 3. Invalid question_count (4 or 11) -> 422
    assert (
        client.post(
            "/api/v1/qcm/sessions/start",
            headers=headers1,
            json={"school_code": "iit", "question_count": 4},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/qcm/sessions/start",
            headers=headers1,
            json={"school_code": "iit", "question_count": 11},
        ).status_code
        == 422
    )

    # 4. Filiere mismatch -> 422
    assert (
        client.post(
            "/api/v1/qcm/sessions/start",
            headers=headers1,
            json={"school_code": "iit", "filiere": "finance"},
        ).status_code
        == 422
    )

    # 5. Missing pre-inscription for requested school -> 409
    missing_pre = client.post(
        "/api/v1/qcm/sessions/start",
        headers=headers1,
        json={"school_code": "isb"},
    )
    assert missing_pre.status_code == 409
    assert missing_pre.json()["detail"]["error_code"] == "PREINSCRIPTION_REQUIRED"

    # 6. Start valid session for cand1
    started = client.post(
        "/api/v1/qcm/sessions/start",
        headers=headers1,
        json={"school_code": "iit", "question_count": 5, "seed": 7},
    )
    assert started.status_code == 201
    sid = started.json()["session_id"]
    first_qid = started.json()["current_question"]["id"]

    # 7. Cross-candidate anti-IDOR -> 403 on GET, answer, and submit
    assert client.get(f"/api/v1/qcm/sessions/{sid}", headers=headers2).status_code == 403
    assert (
        client.post(
            f"/api/v1/qcm/sessions/{sid}/answer",
            headers=headers2,
            json={"question_id": first_qid, "selected_option": "A"},
        ).status_code
        == 403
    )
    assert client.post(f"/api/v1/qcm/sessions/{sid}/submit", headers=headers2).status_code == 403

    # 8. Unasked question_id -> 422
    assert (
        client.post(
            f"/api/v1/qcm/sessions/{sid}/answer",
            headers=headers1,
            json={"question_id": "nonexistent-q", "selected_option": "A"},
        ).status_code
        == 422
    )

    # 9. Duplicate answer -> 409
    ok_ans = client.post(
        f"/api/v1/qcm/sessions/{sid}/answer",
        headers=headers1,
        json={"question_id": first_qid, "selected_option": "A"},
    )
    assert ok_ans.status_code == 200
    dup_ans = client.post(
        f"/api/v1/qcm/sessions/{sid}/answer",
        headers=headers1,
        json={"question_id": first_qid, "selected_option": "B"},
    )
    assert dup_ans.status_code == 409
    assert dup_ans.json()["detail"]["error_code"] == "QUESTION_ALREADY_ANSWERED"

    # 10. Incomplete submit -> 422
    inc = client.post(f"/api/v1/qcm/sessions/{sid}/submit", headers=headers1)
    assert inc.status_code == 422
    assert inc.json()["detail"]["error_code"] == "QCM_SESSION_INCOMPLETE"
