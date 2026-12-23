"""SA-102 (Issue #146): Progressive Give-or-Keep Auth, Google OAuth & Guest Session Merge tests.

Covers:
1. OTP verify auto-merges guest Redis turns, shortlist, preferred_tracks, and rolling_summary
   into PostgreSQL CandidateProfile while clearing guest Redis keys & signed cookie.
2. Google OAuth 2.0 auto-merges guest session & shortlist into the Candidate profile.
3. RBAC & Anti-IDOR checks: unauthenticated 401, mismatched cookie/header 403, double-merge 409,
   and staff role/school_scope preservation on login.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import create_access_token
from app.main import app
from app.models.users import (
    Account,
    AccountRole,
    AuditLog,
    Candidate,
    CandidateProfile,
    GuestSession,
    Role,
)
from app.services.guest_session_service import (
    _persist_guest_state,
    clear_guest_session_store_for_tests,
    create_signed_guest_cookie_token,
)
from app.services.redis_service import HotConversationService


class _FakeScalars:
    def __init__(self, items: list[Any]):
        self._items = items

    def first(self) -> Any:
        return self._items[0] if self._items else None

    def all(self) -> list[Any]:
        return self._items


class _FakeResult:
    def __init__(self, items: list[Any]):
        self._items = items

    def scalar_one_or_none(self) -> Any:
        return self._items[0] if self._items else None

    def scalars(self) -> _FakeScalars:
        return _FakeScalars(self._items)


class _FakeSA102DB:
    """In-memory async DB double supporting accounts, roles, candidates, profiles & guest merge."""

    def __init__(self) -> None:
        self.accounts: dict[UUID, Account] = {}
        self.roles: dict[int, Role] = {
            1: Role(id=1, code="student", label="Student"),
            2: Role(id=2, code="responsable", label="Responsable NAU"),
        }
        self.account_roles: list[AccountRole] = []
        self.candidates: dict[UUID, Candidate] = {}
        self.profiles: dict[UUID, CandidateProfile] = {}
        self.guest_sessions: dict[UUID, GuestSession] = {}
        self.audit_logs: list[AuditLog] = []

    async def get(self, model: type[Any], pk: Any) -> Any:
        if model is Account:
            return self.accounts.get(pk)
        if model is Candidate:
            return self.candidates.get(pk)
        if model is CandidateProfile:
            return self.profiles.get(pk)
        if model is GuestSession:
            return self.guest_sessions.get(pk)
        if model is Role:
            return self.roles.get(pk)
        return None

    def add(self, obj: Any) -> None:
        if isinstance(obj, Account):
            if obj.id is None:
                obj.id = uuid4()
            self.accounts[obj.id] = obj
        elif isinstance(obj, AccountRole):
            self.account_roles.append(obj)
        elif isinstance(obj, Candidate):
            if obj.id is None:
                obj.id = uuid4()
            self.candidates[obj.id] = obj
        elif isinstance(obj, CandidateProfile):
            self.profiles[obj.candidate_id] = obj
        elif isinstance(obj, GuestSession):
            self.guest_sessions[obj.id] = obj
        elif isinstance(obj, AuditLog):
            self.audit_logs.append(obj)

    async def execute(self, stmt: Any) -> _FakeResult:
        compiled = str(stmt).lower()
        params = stmt.compile().params
        if "from core.accounts" in compiled:
            email_val = params.get("email_1")
            matches = [
                a for a in self.accounts.values() if email_val and a.email == str(email_val)
            ]
            return _FakeResult(matches)
        if "from core.roles" in compiled:
            code_val = params.get("code_1")
            matches = [r for r in self.roles.values() if code_val and r.code == str(code_val)]
            return _FakeResult(matches)
        if "from core.account_roles" in compiled:
            acc_id = params.get("account_id_1")
            matches = [
                ar for ar in self.account_roles if acc_id and str(ar.account_id) == str(acc_id)
            ]
            return _FakeResult(matches)
        if "from core.candidate" in compiled:
            acc_id = params.get("account_id_1")
            matches = [
                c for c in self.candidates.values() if acc_id and str(c.account_id) == str(acc_id)
            ]
            return _FakeResult(matches)
        return _FakeResult([])

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None


class _FakeHotStore:
    """In-memory HotConversationService stand-in verifying guest -> candidate Redis transfer."""

    def __init__(self, initial: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.store: dict[str, list[dict[str, Any]]] = dict(initial or {})

    async def get_history(self, session_id: str) -> list[dict[str, Any]]:
        return list(self.store.get(session_id, []))

    async def add_turns(self, session_id: str, turns: list[dict[str, Any]]) -> None:
        self.store.setdefault(session_id, []).extend(turns)

    async def clear_history(self, session_id: str) -> None:
        self.store.pop(session_id, None)


@pytest.fixture
def sa102_db() -> _FakeSA102DB:
    clear_guest_session_store_for_tests()
    return _FakeSA102DB()


@pytest.fixture
def sa102_client(sa102_db: _FakeSA102DB):
    async def _override_get_db():
        yield sa102_db

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as tc:
        yield tc
    app.dependency_overrides.clear()
    clear_guest_session_store_for_tests()


@pytest.mark.asyncio
async def test_otp_verify_merges_guest_turns_shortlist_and_summary(
    sa102_client: TestClient,
    sa102_db: _FakeSA102DB,
):
    """OTP verify merges Redis turns, shortlist, preferred_tracks & rolling_summary."""
    guest_sid = uuid4()
    sid_str = str(guest_sid)
    signed_cookie, expires_at, _ = create_signed_guest_cookie_token(guest_sid)

    sa102_db.add(
        GuestSession(
            id=guest_sid,
            status="ACTIVE",
            preferred_language="fr",
            last_activity_at=datetime.now(UTC),
            expires_at=expires_at,
            created_at=datetime.now(UTC),
        )
    )
    await _persist_guest_state(
        guest_sid,
        {
            "session_id": sid_str,
            "status": "ACTIVE",
            "preferred_language": "fr",
            "school_target": "IIT",
            "declared_facts": {
                "current_education_level": "bac",
                "current_specialty": "Sciences",
                "declared_overall_avg": 14.5,
                "orientation_journey": {
                    "shortlist": [{"program_code": "IIT-ING-GLID", "compatibility_score": 88}]
                },
            },
            "shortlist": [{"program_code": "IIT-ING-GLID", "compatibility_score": 88}],
            "preferred_tracks": ["IIT-ING-GLID", "IIT-ING-DSIA"],
            "rolling_summary": "Bac Sciences 14.5/20, intéressé par GLID à l'IIT.",
        },
        ttl_seconds=3600,
    )

    fake_hot = _FakeHotStore(
        {
            f"guest:{sid_str}": [
                {"role": "user", "content": "Bac sciences 14.5, nheb info"},
                {"role": "assistant", "content": "Shortlist : GLID & DSIA à l'IIT."},
            ]
        }
    )

    send_res = sa102_client.post(
        "/api/v1/auth/otp/send",
        json={"channel": "email", "email": "visitor.sa102@nau.tn"},
    )
    assert send_res.status_code == 200
    otp_code = send_res.json()["dev_otp_code"]

    with patch(
        "app.services.guest_session_service.HotConversationService",
        side_effect=lambda redis_client=None: fake_hot,
    ):
        verify_res = sa102_client.post(
            "/api/v1/auth/otp/verify",
            json={
                "channel": "email",
                "email": "visitor.sa102@nau.tn",
                "code": otp_code,
                "anonymous_session_id": sid_str,
                "consent_merge": True,
            },
            cookies={settings.GUEST_SESSION_COOKIE_NAME: signed_cookie},
        )

    assert verify_res.status_code == 200
    body = verify_res.json()
    assert body["session_merged"] is True
    assert body["turns_merged"] == 2
    assert body["actor_stage"] == "CANDIDATE"

    cand_id = UUID(body["user"]["candidate_id"])
    profile = sa102_db.profiles[cand_id]
    assert profile.facts["shortlist"] == [
        {"program_code": "IIT-ING-GLID", "compatibility_score": 88}
    ]
    assert profile.facts["preferred_tracks"] == ["IIT-ING-GLID", "IIT-ING-DSIA"]
    assert profile.facts["orientation_journey"]["shortlist"][0]["program_code"] == "IIT-ING-GLID"
    assert profile.summary == "Bac Sciences 14.5/20, intéressé par GLID à l'IIT."
    assert f"candidate:{cand_id}" in fake_hot.store
    assert len(fake_hot.store[f"candidate:{cand_id}"]) == 2
    assert f"guest:{sid_str}" not in fake_hot.store
    assert sa102_db.guest_sessions[guest_sid].status == "MERGED"
    assert "max-age=0" in verify_res.headers.get("set-cookie", "").lower()


@pytest.mark.asyncio
async def test_google_oauth_auto_merges_guest_session_and_shortlist(
    sa102_client: TestClient,
    sa102_db: _FakeSA102DB,
):
    """Google OAuth 2.0 merges guest conversation turns and shortlist automatically."""
    guest_sid = uuid4()
    sid_str = str(guest_sid)
    signed_cookie, expires_at, _ = create_signed_guest_cookie_token(guest_sid)

    sa102_db.add(
        GuestSession(
            id=guest_sid,
            status="ACTIVE",
            preferred_language="fr",
            last_activity_at=datetime.now(UTC),
            expires_at=expires_at,
            created_at=datetime.now(UTC),
        )
    )
    await _persist_guest_state(
        guest_sid,
        {
            "session_id": sid_str,
            "status": "ACTIVE",
            "preferred_language": "fr",
            "school_target": "ISB",
            "shortlist": [{"program_code": "ISB-LIC-BI", "compatibility_score": 85}],
            "preferred_tracks": ["ISB-LIC-BI"],
            "rolling_summary": "Intéressé par Business Intelligence à l'ISB.",
        },
        ttl_seconds=3600,
    )
    fake_hot = _FakeHotStore(
        {
            f"guest:{sid_str}": [
                {"role": "user", "content": "Parle-moi de la Licence BI à l'ISB"},
                {"role": "assistant", "content": "La Licence BI dure 3 ans."},
            ]
        }
    )
    fake_claims = {
        "sub": "google-sub-sa102",
        "email": "oauth.candidate@nau.tn",
        "email_verified": "true",
        "name": "Amira OAuth",
    }

    with (
        patch("app.services.auth_service.verify_google_id_token", return_value=fake_claims),
        patch(
            "app.services.guest_session_service.HotConversationService",
            side_effect=lambda redis_client=None: fake_hot,
        ),
    ):
        resp = sa102_client.post(
            "/api/v1/auth/oauth/google",
            json={
                "id_token": "mock-valid-google-token",
                "anonymous_session_id": sid_str,
                "consent_merge": True,
            },
            cookies={settings.GUEST_SESSION_COOKIE_NAME: signed_cookie},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["session_merged"] is True
    assert body["turns_merged"] == 2
    cand_id = UUID(body["user"]["candidate_id"])
    acc_id = UUID(body["user"]["id"])
    assert sa102_db.accounts[acc_id].auth_provider == "GOOGLE_OAUTH"
    assert sa102_db.profiles[cand_id].facts["preferred_tracks"] == ["ISB-LIC-BI"]
    assert sa102_db.profiles[cand_id].summary == "Intéressé par Business Intelligence à l'ISB."


def test_merge_session_rbac_and_anti_idor_guards(
    sa102_client: TestClient,
    sa102_db: _FakeSA102DB,
):
    """Unauthenticated 401, mismatched cookie/header 403, double-merge 409, staff scope kept."""
    # 1. Unauthenticated endpoints -> 401
    assert sa102_client.get("/api/v1/auth/me").status_code == 401
    assert (
        sa102_client.post(
            "/api/v1/auth/merge-session",
            json={"anonymous_session_id": str(uuid4()), "consent_explicit": True},
        ).status_code
        == 401
    )

    # 2. Anti-IDOR: authenticated student cannot merge another visitor's session
    now = datetime.now(UTC)
    acc = Account(
        id=uuid4(),
        email="student.sa102@nau.tn",
        full_name="Student Guard",
        auth_provider="EMAIL_OTP",
        is_active=True,
        email_verified_at=now,
    )
    cand = Candidate(
        id=uuid4(),
        account_id=acc.id,
        candidate_number="NAU-2026-SA102",
        email=acc.email,
        status="AUTHENTICATED",
        owner="JARVIS",
    )
    prof = CandidateProfile(candidate_id=cand.id, facts={}, summary="")
    sa102_db.add(acc)
    sa102_db.add(cand)
    sa102_db.add(prof)
    token = create_access_token(
        account_id=str(acc.id),
        role="student",
        email=acc.email,
        candidate_id=str(cand.id),
    )

    own_sid = uuid4()
    other_sid = uuid4()
    own_cookie, _, _ = create_signed_guest_cookie_token(own_sid)
    sa102_db.add(
        GuestSession(
            id=other_sid,
            status="ACTIVE",
            last_activity_at=now,
            expires_at=now + timedelta(days=7),
            created_at=now,
        )
    )

    idor_cookie_res = sa102_client.post(
        "/api/v1/auth/merge-session",
        headers={"Authorization": f"Bearer {token}"},
        cookies={settings.GUEST_SESSION_COOKIE_NAME: own_cookie},
        json={"anonymous_session_id": str(other_sid), "consent_explicit": True},
    )
    assert idor_cookie_res.status_code == 403

    idor_hdr_res = sa102_client.post(
        "/api/v1/auth/merge-session",
        headers={
            "Authorization": f"Bearer {token}",
            "X-Session-ID": str(own_sid),
        },
        json={"anonymous_session_id": str(other_sid), "consent_explicit": True},
    )
    assert idor_hdr_res.status_code == 403

    # 3. Double-merge on already-merged session -> 409 Conflict
    merged_sid = uuid4()
    sa102_db.add(
        GuestSession(
            id=merged_sid,
            status="MERGED",
            merged_candidate_id=cand.id,
            merged_at=now,
            last_activity_at=now,
            expires_at=now + timedelta(days=7),
            created_at=now,
        )
    )
    conflict_res = sa102_client.post(
        "/api/v1/auth/merge-session",
        headers={"Authorization": f"Bearer {token}"},
        json={"anonymous_session_id": str(merged_sid), "consent_explicit": True},
    )
    assert conflict_res.status_code == 409

    # 4. Staff login preserves role='responsable' and school_scope='iit'
    staff_acc = Account(
        id=uuid4(),
        email="responsable.iit@smartcampus.tn",
        full_name="Dr. Responsable IIT",
        auth_provider="EMAIL_OTP",
        is_active=True,
        email_verified_at=now,
    )
    sa102_db.add(staff_acc)
    sa102_db.add(
        AccountRole(account_id=staff_acc.id, role_id=2, school_scope="iit")
    )
    send_staff = sa102_client.post(
        "/api/v1/auth/otp/send",
        json={"channel": "email", "email": "responsable.iit@smartcampus.tn"},
    )
    staff_code = send_staff.json()["dev_otp_code"]
    verify_staff = sa102_client.post(
        "/api/v1/auth/otp/verify",
        json={
            "channel": "email",
            "email": "responsable.iit@smartcampus.tn",
            "code": staff_code,
        },
    )
    assert verify_staff.status_code == 200
    assert verify_staff.json()["user"]["role"] == "responsable"
    assert verify_staff.json()["user"]["school_scope"] == "iit"
    # Ensure HotConversationService imported symbol stays lint-clean
    assert HotConversationService is not None
