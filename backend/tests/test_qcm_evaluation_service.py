"""Unit and HTTP integration tests for automated QCM evaluation & Responsable report (SA-88)."""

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
from app.services import qcm_session_service as session_svc
from app.services.qcm_bank_service import QcmSchoolCode, query_question_bank
from app.services.qcm_evaluation_service import (
    FORBIDDEN_ADMISSION_DECISIONS,
    build_qcm_diagnostic_summary,
    grade_qcm_answers,
)

_FORBIDDEN_VERDICT_SUBSTRINGS = (
    "admitted",
    "waitlist",
    "rejected",
    "est admis",
    "est rejeté",
    "est refusé",
    "liste d'attente",
    "admission accordée",
    "admission refusée",
)


class _ScalarResult:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def scalar_one_or_none(self) -> Any:
        return self._items[0] if self._items else None


class FakeEvalDb:
    def __init__(self) -> None:
        self.candidates: dict[UUID, Candidate] = {}
        self.profiles: dict[UUID, CandidateProfile] = {}
        self.preinscriptions: dict[UUID, Preinscription] = {}
        self.dossiers: dict[UUID, Any] = {}
        self.qcm_results: dict[UUID, Any] = {}
        self.audits: list[AuditLog] = []
        self.outbox: list[OutboxEvent] = []
        self.commits = 0
        self.rollbacks = 0

    def seed_preinscribed_candidate(
        self,
        *,
        school_code: str = "iit",
        candidate_status: str = "PREINSCRIBED",
        with_profile: bool = True,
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
            email="candidate.sa88@example.test",
            status=candidate_status,
            owner="JARVIS",
        )
        if with_profile:
            self.profiles[candidate_id] = CandidateProfile(
                candidate_id=candidate_id,
                facts={"bac_section": "Mathématiques", "declared_avg": 15.2},
                summary="Profil bac maths",
                updated_at=datetime.now(UTC),
            )
        dossier_cls = SCHOOL_MODELS[school_code].dossier
        self.dossiers[dossier_id] = dossier_cls(
            id=dossier_id,
            dossier_number=f"{school_code.upper()}-{uuid4().hex[:10].upper()}",
            candidate_id=candidate_id,
            program_id=program_id,
            confirmed_profile={"current_education_level": "BAC"},
            status=candidate_status,
        )
        self.preinscriptions[preinscription_id] = Preinscription(
            id=preinscription_id,
            candidate_id=candidate_id,
            program_id=program_id,
            school_code=school_code,
            dossier_id=dossier_id,
            status=candidate_status,
            submitted_at=datetime.now(UTC),
        )
        return account_id, candidate_id, dossier_id, preinscription_id

    def add_school_preinscription(
        self,
        candidate_id: UUID,
        *,
        school_code: str,
        preinscription_status: str = "PREINSCRIBED",
    ) -> tuple[UUID, UUID]:
        program_id = uuid4()
        dossier_id = uuid4()
        preinscription_id = uuid4()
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
        return dossier_id, preinscription_id

    async def get(self, model: type[Any], key: UUID) -> Any:
        if model is Candidate:
            return self.candidates.get(key)
        if model is CandidateProfile:
            return self.profiles.get(key)
        for bundle in SCHOOL_MODELS.values():
            if model is bundle.dossier:
                return self.dossiers.get(key)
            if model is bundle.qcm_result:
                res = self.qcm_results.get(key)
                if res is not None and type(res) is model:
                    return res
                return None
        return None

    async def execute(self, statement: Any) -> _ScalarResult:
        entity = statement.column_descriptions[0]["entity"]
        params = statement.compile().params
        values = list(params.values())
        if entity is Candidate:
            target_id = values[0] if values else None
            row = self.candidates.get(target_id)
            return _ScalarResult([row] if row is not None else [])
        if entity is Preinscription:
            matches = []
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
        for bundle in SCHOOL_MODELS.values():
            if entity is bundle.qcm_result:
                target_cid = values[0] if values else None
                matches = [
                    r
                    for r in self.qcm_results.values()
                    if type(r) is entity and r.candidate_id == target_cid
                ]
                matches.sort(key=lambda r: r.completed_at, reverse=True)
                return _ScalarResult(matches[:1])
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
            self.qcm_results[obj.id] = obj

    async def flush(self) -> None:
        for obj in list(self.qcm_results.values()):
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


def _auth_headers(
    account_id: UUID,
    *,
    role: str = "student",
    candidate_id: UUID | None = None,
    school_scope: str | None = None,
) -> dict[str, str]:
    token = create_access_token(
        account_id=str(account_id),
        role=role,
        candidate_id=str(candidate_id) if candidate_id else None,
        school_scope=school_scope,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def eval_client(monkeypatch: pytest.MonkeyPatch):
    db = FakeEvalDb()
    session_svc.clear_local_qcm_sessions_for_tests()
    monkeypatch.setattr(session_svc, "is_redis_temporarily_unavailable", lambda: True)

    async def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as client:
            yield client, db
    finally:
        app.dependency_overrides.pop(get_db, None)
        session_svc.clear_local_qcm_sessions_for_tests()


def _wrong_opt(correct: str) -> str:
    return next(opt for opt in ("A", "B", "C", "D") if opt != correct)


def _assert_no_answer_key_leaked(payload: dict[str, Any]) -> None:
    raw = str(payload)
    assert "correct_option" not in raw
    assert "explanation" not in raw
    assert "is_correct" not in raw


def _assert_hitl_compliant(diagnostic: dict[str, Any], candidate_status: str) -> None:
    assert candidate_status not in FORBIDDEN_ADMISSION_DECISIONS
    assert diagnostic["is_admission_decision"] is False
    assert diagnostic["admission_decision"] is None
    assert "Responsable NAU" in diagnostic["hitl_notice"]
    combined = " ".join(
        [
            diagnostic["summary_text"],
            *diagnostic["strengths"],
            *diagnostic["areas_to_probe_in_interview"],
        ]
    ).casefold()
    for forbidden in _FORBIDDEN_VERDICT_SUBSTRINGS:
        assert forbidden not in combined, f"Found forbidden admission verdict word: {forbidden}"


@pytest.mark.parametrize("school_code", ["iit", "isb", "isa"])
def test_grade_qcm_answers_exact_math_and_subscores(school_code: QcmSchoolCode):
    """Exact grading math (100%, 0%, partial) + category/difficulty breakdown across schools."""
    pool = query_question_bank(school_code=school_code)
    sample = pool[:8]

    # 1. 100% score
    all_correct = [
        {"question_id": q.id, "selected_option": q.correct_option} for q in sample
    ]
    res_100 = grade_qcm_answers(school_code, all_correct)
    assert res_100.score_pct == 100.0
    assert res_100.correct_count == 8
    assert res_100.total_questions == 8

    # 2. 0% score even when tampered is_correct=True is injected in dict input
    all_wrong = [
        {
            "question_id": q.id,
            "selected_option": _wrong_opt(q.correct_option),
            "is_correct": True,
        }
        for q in sample
    ]
    res_0 = grade_qcm_answers(school_code, all_wrong)
    assert res_0.score_pct == 0.0
    assert res_0.correct_count == 0
    assert all(entry["is_correct"] is False for entry in res_0.graded_answers)

    # 3. Partial score (5/8 = 62.5%) with exact category & difficulty checks
    partial = [
        {
            "question_id": q.id,
            "selected_option": q.correct_option if idx < 5 else _wrong_opt(q.correct_option),
        }
        for idx, q in enumerate(sample)
    ]
    res_partial = grade_qcm_answers(school_code, partial)
    assert res_partial.score_pct == 62.5
    assert res_partial.correct_count == 5
    assert sum(c.total_questions for c in res_partial.category_scores.values()) == 8
    assert sum(c.correct_count for c in res_partial.category_scores.values()) == 5
    assert sum(d.total_questions for d in res_partial.difficulty_breakdown.values()) == 8
    assert sum(d.correct_count for d in res_partial.difficulty_breakdown.values()) == 5

    diag = build_qcm_diagnostic_summary(res_partial)
    assert len(diag.strengths) >= 1
    assert len(diag.areas_to_probe_in_interview) >= 1
    _assert_hitl_compliant(diag.model_dump(), "QCM_DONE")


def test_grade_qcm_answers_validation_guards():
    """Empty answers, duplicate question IDs, cross-school IDs, and bad options raise 422."""
    from fastapi import HTTPException

    iit_pool = query_question_bank(school_code="iit")
    isb_pool = query_question_bank(school_code="isb")

    with pytest.raises(HTTPException) as empty_exc:
        grade_qcm_answers("iit", [])
    assert empty_exc.value.status_code == 422
    assert empty_exc.value.detail["error_code"] == "QCM_EMPTY_ANSWERS"

    with pytest.raises(HTTPException) as dup_exc:
        grade_qcm_answers(
            "iit",
            [
                {"question_id": iit_pool[0].id, "selected_option": "A"},
                {"question_id": iit_pool[0].id, "selected_option": "B"},
            ],
        )
    assert dup_exc.value.status_code == 422
    assert dup_exc.value.detail["error_code"] == "DUPLICATE_QUESTION_ID"

    with pytest.raises(HTTPException) as cross_exc:
        grade_qcm_answers("iit", [{"question_id": isb_pool[0].id, "selected_option": "A"}])
    assert cross_exc.value.status_code == 422
    assert cross_exc.value.detail["error_code"] == "UNKNOWN_OR_CROSS_SCHOOL_QUESTION"

    with pytest.raises(HTTPException) as opt_exc:
        grade_qcm_answers("iit", [{"question_id": iit_pool[0].id, "selected_option": "Z"}])
    assert opt_exc.value.status_code == 422
    assert opt_exc.value.detail["error_code"] == "INVALID_OPTION_KEY"


@pytest.mark.parametrize("with_profile", [True, False])
def test_post_evaluate_persists_qcm_profile_transitions_qcm_done_and_outbox(
    eval_client: tuple[TestClient, FakeEvalDb],
    with_profile: bool,
):
    """POST /api/v1/qcm/evaluate persists results + profile facts, QCM_DONE & HITL notice."""
    client, db = eval_client
    acc_id, cand_id, dossier_id, pre_id = db.seed_preinscribed_candidate(
        school_code="iit",
        with_profile=with_profile,
    )
    headers = _auth_headers(acc_id, role="student", candidate_id=cand_id)

    iit_pool = query_question_bank(school_code="iit")
    # Pick 6 answers: logical_reasoning 2/2 (100%), domain_prerequisites 0/2 (0%), motivation 2/2
    by_cat = {
        cat: [q for q in iit_pool if q.track_category == cat][:2]
        for cat in ("logical_reasoning", "domain_prerequisites", "academic_motivation")
    }
    answers = []
    for cat, questions in by_cat.items():
        for q in questions:
            opt = (
                q.correct_option
                if cat != "domain_prerequisites"
                else _wrong_opt(q.correct_option)
            )
            answers.append({"question_id": q.id, "selected_option": opt})

    resp = client.post(
        "/api/v1/qcm/evaluate",
        headers=headers,
        json={"school_code": "iit", "answers": answers, "filiere": "engineering"},
    )
    assert resp.status_code == 200
    body = resp.json()
    _assert_no_answer_key_leaked(body)

    assert body["candidate_id"] == str(cand_id)
    assert body["dossier_id"] == str(dossier_id)
    assert body["preinscription_id"] == str(pre_id)
    assert body["school_code"] == "iit"
    assert body["correct_count"] == 4
    assert body["total_questions"] == 6
    assert body["score_pct"] == 66.67
    assert body["candidate_status"] == "QCM_DONE"
    assert body["profile_updated"] is True

    cats = body["category_scores"]
    assert cats["logical_reasoning"]["score_pct"] == 100.0
    assert cats["domain_prerequisites"]["score_pct"] == 0.0
    assert cats["academic_motivation"]["score_pct"] == 100.0

    diag = body["diagnostic"]
    assert any("Raisonnement logique" in s for s in diag["strengths"])
    assert any("prérequis" in p.casefold() for p in diag["areas_to_probe_in_interview"])
    _assert_hitl_compliant(diag, body["candidate_status"])

    # Verify PostgreSQL ORM persistence state
    assert db.candidates[cand_id].status == "QCM_DONE"
    assert db.preinscriptions[pre_id].status == "QCM_DONE"
    assert db.dossiers[dossier_id].status == "QCM_DONE"
    assert len(db.qcm_results) == 1

    # Verify CandidateProfile facts updated while preserving pre-existing keys
    profile = db.profiles[cand_id]
    assert "qcm_evaluation" in profile.facts
    assert profile.facts["qcm_evaluation"]["score_pct"] == 66.67
    if with_profile:
        assert profile.facts["bac_section"] == "Mathématiques"

    # Verify PII-free audit & outbox
    assert len(db.audits) == 1
    assert db.audits[0].action == "qcm.evaluated"
    assert "email" not in str(db.audits[0].event_metadata)
    assert len(db.outbox) == 1
    assert db.outbox[0].event_type == "qcm_completed"
    assert db.outbox[0].payload["evaluated_via"] == "1.6_Registrar_SA88"
    assert db.commits == 1


def test_evaluate_and_responsable_report_rbac_and_school_scope_isolation(
    eval_client: tuple[TestClient, FakeEvalDb],
):
    """Enforce candidate/staff RBAC, fail-closed school_scope isolation, and 404/409 guards."""
    client, db = eval_client
    acc_iit, cand_iit, _, _ = db.seed_preinscribed_candidate(school_code="iit")
    acc_anon, cand_anon, _, _ = db.seed_preinscribed_candidate(
        school_code="isb", candidate_status="ANONYMOUS"
    )
    cand_headers = _auth_headers(acc_iit, role="student", candidate_id=cand_iit)
    anon_stage_headers = _auth_headers(acc_anon, role="student", candidate_id=cand_anon)
    iit_resp_headers = _auth_headers(uuid4(), role="responsable", school_scope="iit")
    isb_resp_headers = _auth_headers(uuid4(), role="responsable", school_scope="isb")
    unset_resp_headers = _auth_headers(uuid4(), role="responsable", school_scope=None)
    admin_headers = _auth_headers(uuid4(), role="admin")

    iit_q = query_question_bank(school_code="iit")[0]
    sample_payload = {
        "school_code": "iit",
        "answers": [{"question_id": iit_q.id, "selected_option": iit_q.correct_option}],
    }

    # Unauthenticated -> 401
    assert client.post("/api/v1/qcm/evaluate", json=sample_payload).status_code == 401
    assert (
        client.get(f"/api/v1/qcm/candidates/{cand_iit}/report?school_code=iit").status_code == 401
    )

    # Staff cannot invoke candidate evaluate -> 403
    staff_eval = client.post(
        "/api/v1/qcm/evaluate",
        headers=iit_resp_headers,
        json=sample_payload,
    )
    assert staff_eval.status_code == 403

    # Missing school pre-inscription -> 409
    assert (
        client.post(
            "/api/v1/qcm/evaluate",
            headers=cand_headers,
            json={
                "school_code": "isb",
                "answers": [
                    {
                        "question_id": query_question_bank(school_code="isb")[0].id,
                        "selected_option": "A",
                    }
                ],
            },
        ).status_code
        == 409
    )

    # Status ANONYMOUS not ready for QCM -> 409
    assert (
        client.post(
            "/api/v1/qcm/evaluate",
            headers=anon_stage_headers,
            json={
                "school_code": "isb",
                "answers": [
                    {
                        "question_id": query_question_bank(school_code="isb")[0].id,
                        "selected_option": "A",
                    }
                ],
            },
        ).status_code
        == 409
    )

    # Evaluate valid IIT attempt
    eval_resp = client.post("/api/v1/qcm/evaluate", headers=cand_headers, json=sample_payload)
    assert eval_resp.status_code == 200
    result_id = eval_resp.json()["qcm_result_id"]

    # Responsable (iit) -> 200 OK on both result & candidate report endpoints
    rep_res = client.get(
        f"/api/v1/qcm/results/{result_id}/report?school_code=iit",
        headers=iit_resp_headers,
    )
    assert rep_res.status_code == 200
    assert rep_res.json()["qcm_result_id"] == result_id
    assert rep_res.json()["candidate_status"] == "QCM_DONE"
    _assert_hitl_compliant(rep_res.json()["diagnostic"], rep_res.json()["candidate_status"])

    rep_cand = client.get(
        f"/api/v1/qcm/candidates/{cand_iit}/report?school_code=iit",
        headers=iit_resp_headers,
    )
    assert rep_cand.status_code == 200
    assert rep_cand.json()["candidate_id"] == str(cand_iit)

    # Cross-school Responsable (isb accessing iit) -> 403 SCHOOL_SCOPE_FORBIDDEN
    cross = client.get(
        f"/api/v1/qcm/results/{result_id}/report?school_code=iit",
        headers=isb_resp_headers,
    )
    assert cross.status_code == 403
    assert cross.json()["detail"]["error_code"] == "SCHOOL_SCOPE_FORBIDDEN"
    assert (
        client.get(
            f"/api/v1/qcm/candidates/{cand_iit}/report?school_code=iit",
            headers=isb_resp_headers,
        ).status_code
        == 403
    )

    # Unset school_scope -> fail-closed 403
    assert (
        client.get(
            f"/api/v1/qcm/results/{result_id}/report?school_code=iit",
            headers=unset_resp_headers,
        ).status_code
        == 403
    )

    # Candidate trying Responsable report -> 403
    assert (
        client.get(
            f"/api/v1/qcm/results/{result_id}/report?school_code=iit",
            headers=cand_headers,
        ).status_code
        == 403
    )

    # Admin -> 200 OK
    assert (
        client.get(
            f"/api/v1/qcm/results/{result_id}/report?school_code=iit",
            headers=admin_headers,
        ).status_code
        == 200
    )

    # Non-existent result/candidate -> 404
    assert (
        client.get(
            f"/api/v1/qcm/results/{uuid4()}/report?school_code=iit",
            headers=iit_resp_headers,
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/qcm/candidates/{uuid4()}/report?school_code=iit",
            headers=iit_resp_headers,
        ).status_code
        == 404
    )


def test_sa87_submit_populates_sa88_evaluation_summary_and_responsable_report(
    eval_client: tuple[TestClient, FakeEvalDb],
):
    """End-to-end SA-87 + SA-88: session submit populates evaluation_summary & Responsable brief."""
    client, db = eval_client
    acc_id, cand_id, _, _ = db.seed_preinscribed_candidate(school_code="iit")
    cand_headers = _auth_headers(acc_id, role="student", candidate_id=cand_id)
    resp_headers = _auth_headers(uuid4(), role="responsable", school_scope="iit")
    bank = {q.id: q for q in query_question_bank(school_code="iit")}

    start = client.post(
        "/api/v1/qcm/sessions/start",
        headers=cand_headers,
        json={"school_code": "iit", "question_count": 5, "seed": 19},
    )
    assert start.status_code == 201
    state = start.json()
    assert state["evaluation_summary"] is None
    sid = state["session_id"]

    for _ in range(5):
        qid = state["current_question"]["id"]
        ans = client.post(
            f"/api/v1/qcm/sessions/{sid}/answer",
            headers=cand_headers,
            json={"question_id": qid, "selected_option": bank[qid].correct_option},
        )
        assert ans.status_code == 200
        state = ans.json()

    submitted = client.post(f"/api/v1/qcm/sessions/{sid}/submit", headers=cand_headers)
    assert submitted.status_code == 200
    body = submitted.json()
    _assert_no_answer_key_leaked(body)

    assert body["score_pct"] == 100.0
    assert body["candidate_status"] == "QCM_DONE"
    ev = body["evaluation_summary"]
    assert ev is not None
    assert ev["score_pct"] == 100.0
    assert ev["correct_count"] == 5
    assert ev["total_questions"] == 5
    assert ev["is_admission_decision"] is False
    assert len(ev["strengths"]) >= 1

    # Enriched outbox payload contains SA-88 diagnostic fields for JARVIS
    assert len(db.outbox) == 1
    outbox_payload = db.outbox[0].payload
    assert "category_scores" in outbox_payload
    assert "areas_to_probe_in_interview" in outbox_payload

    # Responsable fetches full diagnostic report for the persisted session result
    report = client.get(
        f"/api/v1/qcm/results/{body['qcm_result_id']}/report?school_code=iit",
        headers=resp_headers,
    )
    assert report.status_code == 200
    rep_body = report.json()
    assert rep_body["score_pct"] == 100.0
    _assert_hitl_compliant(rep_body["diagnostic"], rep_body["candidate_status"])

    # Session submit also syncs CandidateProfile.facts['qcm_evaluation'] & per-school snapshot
    assert cand_id in db.profiles
    synced_facts = db.profiles[cand_id].facts
    assert synced_facts["qcm_evaluation"]["qcm_result_id"] == body["qcm_result_id"]
    assert synced_facts["qcm_evaluations_by_school"]["iit"]["score_pct"] == 100.0


def test_evaluate_guards_replay_cross_school_filiere_and_multi_school_profile(
    eval_client: tuple[TestClient, FakeEvalDb],
):
    """Reject cross-school filiere (422) & replay (409), while allowing distinct school QCM."""
    client, db = eval_client
    acc_id, cand_id, _, _ = db.seed_preinscribed_candidate(school_code="iit", with_profile=True)
    db.add_school_preinscription(cand_id, school_code="isb")
    cand_headers = _auth_headers(acc_id, role="student", candidate_id=cand_id)

    iit_q = query_question_bank(school_code="iit")[0]
    isb_q = query_question_bank(school_code="isb")[0]

    # 1. Cross-school filiere ('business' on 'iit') -> 422 INVALID_QCM_FILIERE
    bad_filiere = client.post(
        "/api/v1/qcm/evaluate",
        headers=cand_headers,
        json={
            "school_code": "iit",
            "filiere": "business",
            "answers": [{"question_id": iit_q.id, "selected_option": iit_q.correct_option}],
        },
    )
    assert bad_filiere.status_code == 422
    assert bad_filiere.json()["detail"]["error_code"] == "INVALID_QCM_FILIERE"

    # 2. Valid IIT evaluation -> 200 OK
    first_iit = client.post(
        "/api/v1/qcm/evaluate",
        headers=cand_headers,
        json={
            "school_code": "iit",
            "filiere": "engineering",
            "answers": [{"question_id": iit_q.id, "selected_option": iit_q.correct_option}],
        },
    )
    assert first_iit.status_code == 200

    # 3. Replay on same school ('iit' now QCM_DONE) -> 409 QCM_ALREADY_COMPLETED_OR_NOT_READY
    replay_iit = client.post(
        "/api/v1/qcm/evaluate",
        headers=cand_headers,
        json={
            "school_code": "iit",
            "answers": [
                {
                    "question_id": iit_q.id,
                    "selected_option": _wrong_opt(iit_q.correct_option),
                }
            ],
        },
    )
    assert replay_iit.status_code == 409
    assert replay_iit.json()["detail"]["error_code"] == "QCM_ALREADY_COMPLETED_OR_NOT_READY"

    # 4. Second school ('isb' still PREINSCRIBED) succeeds and preserves per-school history
    eval_isb = client.post(
        "/api/v1/qcm/evaluate",
        headers=cand_headers,
        json={
            "school_code": "isb",
            "filiere": "business",
            "answers": [{"question_id": isb_q.id, "selected_option": isb_q.correct_option}],
        },
    )
    assert eval_isb.status_code == 200
    profile = db.profiles[cand_id]
    assert profile.facts["bac_section"] == "Mathématiques"
    assert set(profile.facts["qcm_evaluations_by_school"]) == {"iit", "isb"}
    assert profile.facts["qcm_evaluation"]["school_code"] == "isb"
