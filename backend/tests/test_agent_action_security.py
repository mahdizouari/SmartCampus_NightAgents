"""Unit and integration tests for SA-71 Agent Action Security, RBAC, HITL & Audit (GitHub #67).

All tests are 100% offline / CI-safe and verify every acceptance criterion of Issue #67:
1. Give-or-Keep auth gate: anonymous callers may only invoke `PUBLIC_READ` tools; protected
   reads and all state-changing actions (document save, pre-inscription, QCM, slot booking)
   are rejected with `action_prompt="AUTH_REQUIRED"` and `code="login_required"`.
2. Hard HITL admission decision lock: no tool name or top-level/nested argument may set or emit
   `ADMITTED`, `WAITLIST`, or `REJECTED` (exclusive to human NAU Responsable).
3. Strict RBAC & anti-IDOR ownership: candidates may only access their own `candidate_id`
   (including nested dicts/lists); `responsable` is strictly isolated by `school_scope`;
   staff roles cannot execute student-only enrolment submission tools.
4. Recursive PII masking: emails, Tunisian/international phone numbers, CINs, JWT/Bearer
   tokens, names, and passwords are scrubbed while preserving UUIDs and program codes.
5. Immutable `core.audit_log` persistence: every state-changing tool execution and every
   blocked HITL/IDOR/RBAC violation writes a PII-free `AuditLog` row using only PG16
   check-constraint-valid `actor_type` values, with rollback safety on DB errors.
6. End-to-end `VisionSupervisor` + `POST /api/v1/chat/message` integration.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.deps import create_access_token
from app.models.users import AuditLog
from app.schemas.agent import AgentToolSpec, ToolExecutionContext, VisionTurnInput
from app.schemas.chat import ChatMessageRequest
from app.services.agent_tools_service import (
    _AUDIT_VALID_ACTOR_TYPES,
    ANONYMOUS_ALLOWED_TOOL_NAMES,
    AgentActionSecurityGuard,
    AgentToolDispatcher,
    get_default_action_guard,
    mask_pii_for_audit,
    mask_pii_in_text,
    reset_default_action_guard,
    reset_default_tool_dispatcher,
)
from app.services.vision_supervisor import (
    VisionSupervisor,
    get_default_vision_supervisor,
    reset_default_vision_supervisor,
)


@pytest.fixture(autouse=True)
def _force_offline_mock(monkeypatch: pytest.MonkeyPatch):
    """Keep tests strictly offline and deterministic."""
    monkeypatch.setattr(settings, "LLM_API_KEY", "")
    monkeypatch.setattr(settings, "LLM_FALLBACK_TO_MOCK", True)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "mock")
    monkeypatch.setattr(settings, "AGENT_LLM_TOOL_CALLING_ENABLED", False)
    reset_default_tool_dispatcher()
    reset_default_action_guard()
    reset_default_vision_supervisor()
    yield
    reset_default_tool_dispatcher()
    reset_default_action_guard()
    reset_default_vision_supervisor()


class _RecordingAsyncSession(AsyncSession):
    """Offline AsyncSession double capturing added AuditLog rows."""

    def __init__(self, *, fail_on_commit: bool = False) -> None:
        self.added: list[Any] = []
        self.execute = AsyncMock()
        self.scalar = AsyncMock()
        self.get = AsyncMock(return_value=None)
        self.flush = AsyncMock()
        self.commit = AsyncMock(
            side_effect=RuntimeError("simulated DB commit failure") if fail_on_commit else None
        )
        self.rollback = AsyncMock()

    def add(self, instance: Any, _warn: bool = True) -> None:
        self.added.append(instance)


# ---------------------------------------------------------------------------
# 1. Give-or-Keep Anonymous Allowlist vs. Protected / State-Changing Tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_give_or_keep_allows_public_orientation_tools_for_anonymous_guests():
    """Anonymous visitors can freely invoke all 7 PUBLIC_READ orientation tools."""
    guard = AgentActionSecurityGuard()
    dispatcher = AgentToolDispatcher()
    guest_ctx = ToolExecutionContext(
        session_id="guest-sess-1",
        is_authenticated=False,
        actor_role="guest",
        campus_scope="IIT",
    )

    for tool_name in ANONYMOUS_ALLOWED_TOOL_NAMES:
        entry = dispatcher.get_tool(tool_name)
        assert entry is not None
        decision = await guard.authorize(entry.spec, {"school_code": "iit"}, guest_ctx)
        assert decision.allowed is True, f"Expected {tool_name} allowed for anonymous guest"
        assert decision.code == "allowed"
        assert decision.action_prompt is None
        assert decision.audit_required is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "perm_level"),
    [
        ("get_transcript_extraction_status_tool", "AUTH_READ"),
        ("prefill_preinscription_tool", "AUTH_READ"),
        ("list_available_slots_tool", "AUTH_READ"),
        ("submit_preinscription_tool", "AUTH_STATE_CHANGE"),
        ("start_qcm_session_tool", "AUTH_STATE_CHANGE"),
        ("save_document_tool", "AUTH_STATE_CHANGE"),
        ("book_slot_tool", "AUTH_STATE_CHANGE"),
    ],
)
async def test_give_or_keep_blocks_unauthenticated_protected_and_mutating_tools(
    tool_name: str,
    perm_level: str,
):
    """Protected/mutating tools reject guests with AUTH_REQUIRED + code='login_required'."""
    guard = AgentActionSecurityGuard()
    spec = AgentToolSpec(
        name=tool_name,
        description=f"Protected test tool {tool_name}",
        allowed_sub_agents=("1.6_Registrar",),
        permission_level=perm_level,  # type: ignore[arg-type]
    )
    guest_ctx = ToolExecutionContext(
        session_id="guest-sess-blocked",
        is_authenticated=False,
        actor_role="guest",
    )

    decision = await guard.authorize(spec, {"school_code": "iit"}, guest_ctx)
    assert decision.allowed is False
    assert decision.code == "login_required"
    assert decision.action_prompt == "AUTH_REQUIRED"
    assert "login_required" in (decision.reason or "")
    if perm_level == "AUTH_STATE_CHANGE":
        assert decision.audit_required is True


@pytest.mark.asyncio
async def test_give_or_keep_blocks_spoofed_visitor_role_even_if_flag_set():
    """Defense-in-depth: visitor role cannot bypass auth gate even if is_authenticated=True."""
    guard = AgentActionSecurityGuard()
    spec = AgentToolDispatcher().get_tool("submit_preinscription_tool").spec  # type: ignore[union-attr]
    spoofed_ctx = ToolExecutionContext(
        session_id="spoof-1",
        is_authenticated=True,
        actor_role="visitor",
    )
    decision = await guard.authorize(spec, {"school_code": "iit"}, spoofed_ctx)
    assert decision.allowed is False
    assert decision.code == "login_required"
    assert decision.action_prompt == "AUTH_REQUIRED"


# ---------------------------------------------------------------------------
# 2. Hard HITL Admission Decision Lock (Tool Name + Nested Arguments)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "forbidden_tool_name",
    [
        "admit_candidate_tool",
        "waitlist_student_tool",
        "reject_application_tool",
        "sign_decision_tool",
        "emit_decision_tool",
        "approve_admission_tool",
    ],
)
async def test_hitl_hard_blocks_any_admission_decision_tool_name(forbidden_tool_name: str):
    """No role (including admin or responsable) may run an AI admission-decision tool."""
    guard = AgentActionSecurityGuard()
    spec = AgentToolSpec(
        name=forbidden_tool_name,
        description="Forbidden automated admission tool.",
        allowed_sub_agents=("1.6_Registrar",),
        permission_level="AUTH_STATE_CHANGE",
    )
    for role in ("student", "responsable", "admin"):
        ctx = ToolExecutionContext(
            session_id="hitl-test",
            candidate_id=str(uuid4()),
            account_id=str(uuid4()),
            is_authenticated=True,
            actor_role=role,  # type: ignore[arg-type]
        )
        decision = await guard.authorize(spec, {}, ctx)
        assert decision.allowed is False
        assert decision.code == "hitl_admission_forbidden"
        assert decision.audit_required is True
        assert "HITL" in (decision.reason or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload_args",
    [
        {"target_status": "ADMITTED"},
        {"status": "waitlist"},
        {"decision": "Rejected"},
        {"dossier": {"nested": {"candidate_status": "ADMITTED"}}},
        {"batch_updates": [{"step": 1}, {"final_verdict": "WAITLIST"}]},
    ],
)
async def test_hitl_hard_blocks_forbidden_statuses_at_top_level_and_nested(
    payload_args: dict[str, Any],
):
    """Recursive argument scanner blocks ADMITTED / WAITLIST / REJECTED at any nesting depth."""
    guard = AgentActionSecurityGuard()
    spec = AgentToolDispatcher().get_tool("submit_preinscription_tool").spec  # type: ignore[union-attr]
    cand_id = str(uuid4())
    ctx = ToolExecutionContext(
        session_id=cand_id,
        candidate_id=cand_id,
        account_id=str(uuid4()),
        is_authenticated=True,
        actor_role="student",
    )
    decision = await guard.authorize(spec, payload_args, ctx)
    assert decision.allowed is False
    assert decision.code == "hitl_admission_forbidden"
    assert decision.audit_required is True


# ---------------------------------------------------------------------------
# 3. Strict RBAC, Candidate Ownership (Anti-IDOR) & School Scope Isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_anti_idor_enforces_strict_candidate_ownership_top_and_nested():
    """Candidates can access only their own candidate_id and never another candidate's dossier."""
    guard = AgentActionSecurityGuard()
    spec = AgentToolDispatcher().get_tool("prefill_preinscription_tool").spec  # type: ignore[union-attr]
    own_id = str(uuid4())
    other_id = str(uuid4())

    ctx = ToolExecutionContext(
        session_id=own_id,
        candidate_id=own_id,
        account_id=str(uuid4()),
        is_authenticated=True,
        actor_role="student",
    )

    # Own candidate_id -> allowed
    ok = await guard.authorize(spec, {"candidate_id": own_id, "school_code": "iit"}, ctx)
    assert ok.allowed is True

    # Foreign candidate_id -> blocked + audited
    bad_direct = await guard.authorize(spec, {"candidate_id": other_id}, ctx)
    assert bad_direct.allowed is False
    assert bad_direct.code == "anti_idor_violation"
    assert bad_direct.audit_required is True

    # Foreign target_candidate_id nested in dict -> blocked + audited
    bad_nested = await guard.authorize(
        spec,
        {"payload": {"target_candidate_id": other_id}},
        ctx,
    )
    assert bad_nested.allowed is False
    assert bad_nested.code == "anti_idor_violation"
    assert bad_nested.audit_required is True

    # Authenticated candidate missing bound candidate_id -> blocked
    unbound_ctx = ToolExecutionContext(
        session_id="unbound",
        candidate_id=None,
        account_id=str(uuid4()),
        is_authenticated=True,
        actor_role="candidate",
    )
    bad_unbound = await guard.authorize(spec, {"school_code": "iit"}, unbound_ctx)
    assert bad_unbound.allowed is False
    assert bad_unbound.code == "anti_idor_violation"


@pytest.mark.asyncio
async def test_rbac_school_scope_and_student_only_state_change_guards():
    """Responsables are isolated to school_scope; staff cannot run student submit tools."""
    guard = AgentActionSecurityGuard()
    dispatcher = AgentToolDispatcher()
    slots_spec = dispatcher.get_tool("list_available_slots_tool").spec  # type: ignore[union-attr]
    submit_spec = dispatcher.get_tool("submit_preinscription_tool").spec  # type: ignore[union-attr]

    resp_iit_ctx = ToolExecutionContext(
        session_id="resp-iit",
        account_id=str(uuid4()),
        is_authenticated=True,
        actor_role="responsable",
        school_scope="iit",
    )

    # Same school -> allowed
    ok_same = await guard.authorize(slots_spec, {"school_code": "iit"}, resp_iit_ctx)
    assert ok_same.allowed is True

    # Cross-school ISB -> blocked
    bad_cross = await guard.authorize(slots_spec, {"school_code": "isb"}, resp_iit_ctx)
    assert bad_cross.allowed is False
    assert bad_cross.code == "rbac_school_scope_violation"
    assert bad_cross.audit_required is True

    # Responsable / RH / Direction cannot invoke student-only submit_preinscription_tool
    for staff_role in ("responsable", "rh", "direction"):
        staff_ctx = ToolExecutionContext(
            session_id=f"staff-{staff_role}",
            account_id=str(uuid4()),
            is_authenticated=True,
            actor_role=staff_role,  # type: ignore[arg-type]
            school_scope="iit",
        )
        blocked = await guard.authorize(
            submit_spec,
            {"school_code": "iit", "program_code": "IIT-ING-DSIA"},
            staff_ctx,
        )
        assert blocked.allowed is False
        assert blocked.code == "rbac_role_forbidden"
        assert blocked.audit_required is True


# ---------------------------------------------------------------------------
# 4. Recursive PII Masking
# ---------------------------------------------------------------------------


def test_mask_pii_scrubs_emails_phones_cins_tokens_and_sensitive_keys_preserving_uuids():
    """PII masker eliminates all raw identifiers while keeping technical UUIDs & program codes."""
    cand_uuid = str(uuid4())
    raw_jwt = "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.signaturepart12345"
    dirty_payload = {
        "candidate_id": cand_uuid,
        "program_code": "IIT-ING-DSIA",
        "email": "sami.benali@example.tn",
        "phone": "+216 22 345 678",
        "cin": "08765432",
        "full_name": "Sami Ben Ali",
        "password": "SuperSecretPassword!",
        "nested": {
            "notes": (
                f"Contact sami.benali@example.tn ou 98765432 ou CIN: 08765432 "
                f"avec token {raw_jwt} pour {cand_uuid}"
            ),
            "parent_phone": "55 123 456",
        },
    }

    cleaned = mask_pii_for_audit(dirty_payload)
    serialized = json.dumps(cleaned)

    assert cleaned["candidate_id"] == cand_uuid
    assert cleaned["program_code"] == "IIT-ING-DSIA"
    assert cleaned["email"] == "[REDACTED]"
    assert cleaned["phone"] == "[REDACTED]"
    assert cleaned["cin"] == "[REDACTED]"
    assert cleaned["full_name"] == "[REDACTED]"
    assert cleaned["password"] == "[REDACTED]"
    assert cleaned["nested"]["parent_phone"] == "[REDACTED]"

    # Zero raw PII leaked anywhere in serialized JSON
    for forbidden in (
        "sami.benali@example.tn",
        "22 345 678",
        "98765432",
        "08765432",
        "55 123 456",
        "Sami Ben Ali",
        "SuperSecretPassword",
        "eyJhbGciOiJIUzI1NiJ9",
    ):
        assert forbidden not in serialized

    # Standalone UUID survives mask_pii_in_text intact
    assert cand_uuid in mask_pii_in_text(f"Candidate {cand_uuid} ok")


# ---------------------------------------------------------------------------
# 5. Durable PII-Masked `core.audit_log` Persistence & `execute_secured()`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_secured_persists_pii_free_audit_log_on_state_change_and_blocks():
    """`execute_secured` writes PG16-valid, PII-masked `AuditLog` entries on mutations & blocks."""
    dispatcher = AgentToolDispatcher()
    guard = AgentActionSecurityGuard(auto_commit=True)
    db = _RecordingAsyncSession()

    cand_id = str(uuid4())
    acct_id = str(uuid4())
    student_ctx = ToolExecutionContext(
        session_id=cand_id,
        candidate_id=cand_id,
        account_id=acct_id,
        is_authenticated=True,
        actor_role="student",
        campus_scope="IIT",
        candidate_status="AUTHENTICATED",
        db=db,
    )

    # 1. State-changing execution (start_qcm_session_tool) -> EXECUTED + AuditLog persisted
    res, rec = await dispatcher.execute_secured(
        "1.6_Registrar",
        "start_qcm_session_tool",
        {
            "candidate_id": cand_id,
            "school_code": "iit",
            "program_code": "IIT-ING-DSIA",
            "email": "student@iit.tn",
            "phone": "+216 22 999 888",
        },
        student_ctx,
        action_guard=guard,
    )
    assert res.ok is True
    assert rec.status == "EXECUTED"
    assert rec.arguments["email"] == "[REDACTED]"
    assert rec.arguments["phone"] == "[REDACTED]"

    audit_entries = [row for row in db.added if isinstance(row, AuditLog)]
    assert len(audit_entries) == 1
    entry = audit_entries[0]
    assert entry.actor_type == "STUDENT"
    assert entry.actor_type in _AUDIT_VALID_ACTOR_TYPES
    assert entry.actor_id == acct_id
    assert entry.action == "agent_tool:executed:start_qcm_session_tool"
    assert entry.entity_type == "candidate"
    assert entry.entity_id == UUID(cand_id)
    assert entry.event_metadata["pii_masked"] is True
    meta_json = json.dumps(entry.event_metadata)
    assert "student@iit.tn" not in meta_json
    assert "22 999 888" not in meta_json
    db.flush.assert_awaited()
    db.commit.assert_awaited()

    # 2. Unauthenticated attempt on submit_preinscription_tool -> BLOCKED_AUTH + AuditLog
    guest_db = _RecordingAsyncSession()
    guest_ctx = ToolExecutionContext(
        session_id="guest-email-leak-test@example.com",
        is_authenticated=False,
        actor_role="guest",
        db=guest_db,
    )
    guest_res, guest_rec = await dispatcher.execute_secured(
        "1.6_Registrar",
        "submit_preinscription_tool",
        {"school_code": "iit", "program_code": "IIT-ING-DSIA"},
        guest_ctx,
        action_guard=guard,
    )
    assert guest_res.ok is False
    assert guest_res.action_prompt == "AUTH_REQUIRED"
    assert guest_rec.status == "BLOCKED_AUTH"

    guest_audits = [row for row in guest_db.added if isinstance(row, AuditLog)]
    assert len(guest_audits) == 1
    assert guest_audits[0].actor_type == "VISION"
    assert guest_audits[0].actor_type in _AUDIT_VALID_ACTOR_TYPES
    assert "guest-email-leak-test@example.com" not in guest_audits[0].actor_id
    assert "[REDACTED_EMAIL]" in guest_audits[0].actor_id

    # 3. Unregistered HITL admission tool attempt -> BLOCKED_HITL + AuditLog
    hitl_db = _RecordingAsyncSession()
    hitl_ctx = ToolExecutionContext(
        session_id=cand_id,
        candidate_id=cand_id,
        account_id=acct_id,
        is_authenticated=True,
        actor_role="student",
        db=hitl_db,
    )
    hitl_res, hitl_rec = await dispatcher.execute_secured(
        "1.6_Registrar",
        "admit_candidate_tool",
        {"candidate_id": cand_id, "target_status": "ADMITTED"},
        hitl_ctx,
        action_guard=guard,
    )
    assert hitl_res.ok is False
    assert hitl_rec.status == "BLOCKED_HITL"
    hitl_audits = [row for row in hitl_db.added if isinstance(row, AuditLog)]
    assert len(hitl_audits) == 1
    assert hitl_audits[0].action == "agent_tool:blocked_hitl:admit_candidate_tool"


@pytest.mark.asyncio
async def test_record_audit_rolls_back_cleanly_on_db_error():
    """A DB error during `core.audit_log` commit triggers rollback and never crashes the turn."""
    dispatcher = AgentToolDispatcher()
    guard = AgentActionSecurityGuard(auto_commit=True)
    failing_db = _RecordingAsyncSession(fail_on_commit=True)
    cand_id = str(uuid4())
    ctx = ToolExecutionContext(
        session_id=cand_id,
        candidate_id=cand_id,
        account_id=str(uuid4()),
        is_authenticated=True,
        actor_role="student",
        db=failing_db,
    )

    res, rec = await dispatcher.execute_secured(
        "1.6_Registrar",
        "start_qcm_session_tool",
        {"candidate_id": cand_id, "school_code": "iit", "program_code": "IIT-ING-DSIA"},
        ctx,
        action_guard=guard,
    )
    assert res.ok is True
    assert rec.status == "EXECUTED"
    failing_db.rollback.assert_awaited_once()


# ---------------------------------------------------------------------------
# 6. End-to-End VisionSupervisor & POST /api/v1/chat/message Integration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_default_vision_supervisor_wires_sa71_guard_and_audits_hitl_block():
    """`get_default_vision_supervisor()` uses `AgentActionSecurityGuard` and audits HITL blocks."""
    default_sup = get_default_vision_supervisor()
    assert isinstance(default_sup.action_guard, AgentActionSecurityGuard)

    db = _RecordingAsyncSession()
    cand_id = str(uuid4())
    acct_id = str(uuid4())
    sup = VisionSupervisor(
        tool_dispatcher=AgentToolDispatcher(),
        action_guard=get_default_action_guard(),
    )

    # Explicit tool call injecting forbidden ADMITTED status -> BLOCKED_HITL + AuditLog row
    turn = await sup.run_turn(
        VisionTurnInput(
            payload=ChatMessageRequest(
                message="Je veux démarrer le QCM d'orientation pour DSIA à l'IIT.",
                campus_scope="IIT",
            ),
            session_id=cand_id,
            candidate_id=cand_id,
            account_id=acct_id,
            is_authenticated=True,
            actor_role="student",
            candidate_status="AUTHENTICATED",
        ),
        db=db,
        requested_tool_calls=[
            {
                "tool_name": "submit_preinscription_tool",
                "arguments": {
                    "candidate_id": cand_id,
                    "school_code": "iit",
                    "program_code": "IIT-ING-DSIA",
                    "target_status": "ADMITTED",
                    "email": "leak@example.com",
                },
            }
        ],
    )

    assert len(turn.tool_calls) == 1
    assert turn.tool_calls[0].status == "BLOCKED_HITL"
    audits = [row for row in db.added if isinstance(row, AuditLog)]
    assert len(audits) == 1
    assert audits[0].action == "agent_tool:blocked_hitl:submit_preinscription_tool"
    assert "leak@example.com" not in json.dumps(audits[0].event_metadata)


def test_chat_message_http_endpoint_audits_state_changing_qcm_tool_call():
    """`POST /api/v1/chat/message` persists a PII-masked `core.audit_log` row for QCM start."""
    from app.core.database import get_db
    from app.main import app

    db = _RecordingAsyncSession()

    async def _override_get_db():
        yield db

    app.dependency_overrides[get_db] = _override_get_db
    try:
        client = TestClient(app)
        cand_id = str(uuid4())
        acct_id = str(uuid4())
        token = create_access_token(
            account_id=acct_id,
            role="student",
            candidate_id=cand_id,
        )

        resp = client.post(
            "/api/v1/chat/message",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "message": "Je veux démarrer le QCM d'orientation pour DSIA à l'IIT.",
                "campus_scope": "IIT",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["sub_agent"] == "1.6_Registrar"
        assert len(body["tool_calls"]) == 1
        assert body["tool_calls"][0]["tool_name"] == "start_qcm_session_tool"
        assert body["tool_calls"][0]["status"] == "EXECUTED"

        audits = [row for row in db.added if isinstance(row, AuditLog)]
        assert len(audits) == 1
        assert audits[0].actor_type == "STUDENT"
        assert audits[0].actor_id == acct_id
        assert audits[0].action == "agent_tool:executed:start_qcm_session_tool"
        assert audits[0].entity_id == UUID(cand_id)
        assert audits[0].event_metadata["pii_masked"] is True
    finally:
        app.dependency_overrides.pop(get_db, None)
        reset_default_vision_supervisor()
