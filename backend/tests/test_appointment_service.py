"""Unit & FastAPI HTTP tests for interview slot & appointment scheduling (2.1_Scheduler — SA-83)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.core.database import get_db
from app.core.deps import create_access_token
from app.main import app
from app.models.scheduling_rh import Appointment, AppointmentEvent, RhTicket, Slot
from app.models.users import AuditLog, Candidate, OutboxEvent


class _FakeScalarResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class _FakeExecuteResult:
    def __init__(self, rows: list[Any] | None = None, *, rowcount: int = 0) -> None:
        self._rows = rows or []
        self.rowcount = rowcount

    def scalars(self) -> _FakeScalarResult:
        return _FakeScalarResult(self._rows)

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class InMemorySchedulingDB:
    """Deterministic in-memory AsyncSession stub modeling core scheduling & audit tables."""

    def __init__(self) -> None:
        self.slots: dict[uuid.UUID, Slot] = {}
        self.candidates: dict[uuid.UUID, Candidate] = {}
        self.appointments: dict[uuid.UUID, Appointment] = {}
        self.events: list[AppointmentEvent] = []
        self.tickets: list[RhTicket] = []
        self.audits: list[AuditLog] = []
        self.outbox: list[OutboxEvent] = []
        self.commits: int = 0
        self.rollbacks: int = 0
        self.raise_integrity_on_flush: bool = False

    def seed_candidate(
        self,
        *,
        candidate_id: uuid.UUID | None = None,
        status: str = "PREINSCRIBED",
        school_target: str | None = "iit",
        owner: str = "JARVIS",
    ) -> Candidate:
        now = datetime.now(UTC)
        cid = candidate_id or uuid.uuid4()
        cand = Candidate(
            id=cid,
            account_id=uuid.uuid4(),
            candidate_number=f"CAND-TEST-{str(cid)[:6]}",
            email=f"{str(cid)[:6]}@example.test",
            status=status,
            school_target=school_target,
            owner=owner,
            created_at=now,
            updated_at=now,
        )
        self.candidates[cid] = cand
        return cand

    def seed_slot(
        self,
        *,
        school_code: str = "iit",
        responsable_id: uuid.UUID | None = None,
        start_offset_hours: int = 48,
        status: str = "FREE",
        held_until: datetime | None = None,
        held_by_candidate_id: uuid.UUID | None = None,
    ) -> Slot:
        now = datetime.now(UTC)
        sid = uuid.uuid4()
        start = now + timedelta(hours=start_offset_hours)
        slot = Slot(
            id=sid,
            responsable_id=responsable_id or uuid.uuid4(),
            school_code=school_code,
            start_time=start,
            end_time=start + timedelta(minutes=30),
            room_or_link=f"Salle {school_code.upper()} 101",
            status=status,
            held_until=held_until,
            held_by_candidate_id=held_by_candidate_id,
            created_at=now,
            updated_at=now,
        )
        self.slots[sid] = slot
        return slot

    def add(self, obj: Any) -> None:
        now = datetime.now(UTC)
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if hasattr(obj, "created_at") and getattr(obj, "created_at", None) is None:
            obj.created_at = now
        if hasattr(obj, "updated_at") and getattr(obj, "updated_at", None) is None:
            obj.updated_at = now

        if isinstance(obj, Appointment):
            self.appointments[obj.id] = obj
        elif isinstance(obj, AppointmentEvent):
            self.events.append(obj)
        elif isinstance(obj, RhTicket):
            self.tickets.append(obj)
        elif isinstance(obj, AuditLog):
            self.audits.append(obj)
        elif isinstance(obj, OutboxEvent):
            self.outbox.append(obj)

    async def flush(self) -> None:
        if self.raise_integrity_on_flush:
            self.raise_integrity_on_flush = False
            raise IntegrityError("INSERT INTO core.appointment", {}, Exception("duplicate slot"))

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def execute(self, stmt: Any) -> _FakeExecuteResult:
        sql = str(stmt)
        compiled = stmt.compile()
        params = compiled.params

        # UPDATE core.slot for expired holds
        if sql.startswith("UPDATE core.slot"):
            now = params.get("held_until_1") or datetime.now(UTC)
            released = 0
            for slot in self.slots.values():
                if (
                    slot.status == "HELD"
                    and slot.held_until is not None
                    and slot.held_until <= now
                ):
                    slot.status = "FREE"
                    slot.held_until = None
                    slot.held_by_candidate_id = None
                    slot.updated_at = now
                    released += 1
            return _FakeExecuteResult(rowcount=released)

        # SELECT core.appointment_event (idempotency check)
        if "FROM core.appointment_event" in sql:
            idem = params.get("idempotency_key_1")
            ev_type = params.get("event_type_1")
            matches = [
                e
                for e in self.events
                if (idem is None or e.idempotency_key == idem)
                and (ev_type is None or e.event_type == ev_type)
            ]
            return _FakeExecuteResult(matches)

        # SELECT core.candidate
        if "FROM core.candidate" in sql:
            rows = list(self.candidates.values())
            if "id_1" in params:
                val = params["id_1"]
                if isinstance(val, (list, tuple, set)):
                    id_set = set(val)
                    rows = [c for c in rows if c.id in id_set]
                else:
                    rows = [c for c in rows if c.id == val]
            return _FakeExecuteResult(rows)

        # SELECT core.slot
        if "FROM core.slot" in sql:
            rows = list(self.slots.values())
            for key, val in params.items():
                if key.startswith("id_"):
                    if isinstance(val, (list, tuple, set)):
                        id_set = set(val)
                        rows = [s for s in rows if s.id in id_set]
                    else:
                        rows = [s for s in rows if s.id == val]
                elif key.startswith("school_code_"):
                    rows = [s for s in rows if s.school_code == val]
                elif key.startswith("responsable_id_"):
                    rows = [s for s in rows if s.responsable_id == val]
                elif key.startswith("start_time_"):
                    if "start_time >=" in sql and key == "start_time_1":
                        rows = [s for s in rows if s.start_time >= val]
                    elif "start_time <=" in sql:
                        rows = [s for s in rows if s.start_time <= val]
            if "core.slot.status = :status_1" in sql:
                now = params.get("held_until_1") or datetime.now(UTC)
                rows = [
                    s
                    for s in rows
                    if s.status == "FREE"
                    or (s.status == "HELD" and s.held_until is not None and s.held_until <= now)
                ]
            rows.sort(key=lambda s: (s.start_time, s.id))
            return _FakeExecuteResult(rows)

        # SELECT core.appointment
        if "FROM core.appointment" in sql:
            rows = list(self.appointments.values())
            for key, val in params.items():
                if key.startswith("id_"):
                    rows = [a for a in rows if a.id == val]
                elif key.startswith("candidate_id_"):
                    rows = [a for a in rows if a.candidate_id == val]
                elif key.startswith("school_code_"):
                    rows = [a for a in rows if a.school_code == val]
                elif key.startswith("state_"):
                    if isinstance(val, (list, tuple, set)):
                        rows = [a for a in rows if a.state in set(val)]
                    else:
                        rows = [a for a in rows if a.state == val]
            rows.sort(key=lambda a: (a.created_at, a.id), reverse=True)
            return _FakeExecuteResult(rows)

        return _FakeExecuteResult([])


def _make_client(fake_db: InMemorySchedulingDB) -> TestClient:
    async def _override_get_db():
        yield fake_db

    app.dependency_overrides[get_db] = _override_get_db
    return TestClient(app)


def _student_headers(candidate_id: uuid.UUID) -> dict[str, str]:
    token = create_access_token(
        account_id=str(uuid.uuid4()),
        role="student",
        candidate_id=str(candidate_id),
        email="student@example.test",
    )
    return {"Authorization": f"Bearer {token}"}


def _staff_headers(role: str, *, school_scope: str | None = None) -> dict[str, str]:
    token = create_access_token(
        account_id=str(uuid.uuid4()),
        role=role,
        school_scope=school_scope,
        email=f"{role}@smartcampus.tn",
    )
    return {"Authorization": f"Bearer {token}"}


def test_list_slots_filters_school_and_releases_expired_holds():
    db = InMemorySchedulingDB()
    cand = db.seed_candidate(school_target="iit")
    iit_free = db.seed_slot(school_code="iit", start_offset_hours=24, status="FREE")
    iit_expired_hold = db.seed_slot(
        school_code="iit",
        start_offset_hours=30,
        status="HELD",
        held_until=datetime.now(UTC) - timedelta(minutes=5),
        held_by_candidate_id=cand.id,
    )
    db.seed_slot(school_code="iit", start_offset_hours=36, status="BOOKED")
    isb_free = db.seed_slot(school_code="isb", start_offset_hours=28, status="FREE")

    client = _make_client(db)
    try:
        resp = client.get("/api/v1/appointments/slots?school_code=iit")
        assert resp.status_code == 200
        body = resp.json()
        assert body["school_code"] == "iit"
        assert body["released_expired_holds"] == 1
        assert body["total"] == 2
        returned_ids = {item["id"] for item in body["items"]}
        assert returned_ids == {str(iit_free.id), str(iit_expired_hold.id)}
        assert db.slots[iit_expired_hold.id].status == "FREE"
        assert db.slots[iit_expired_hold.id].held_until is None

        # Anonymous cannot pass include_booked=true
        forbidden = client.get("/api/v1/appointments/slots?include_booked=true")
        assert forbidden.status_code == 403

        # Responsable IIT cannot query ISB slots
        resp_isb = client.get(
            "/api/v1/appointments/slots?school_code=isb",
            headers=_staff_headers("responsable", school_scope="iit"),
        )
        assert resp_isb.status_code == 403

        # Responsable ISB sees only ISB slots automatically
        resp_isb_ok = client.get(
            "/api/v1/appointments/slots",
            headers=_staff_headers("responsable", school_scope="isb"),
        )
        assert resp_isb_ok.status_code == 200
        assert [item["id"] for item in resp_isb_ok.json()["items"]] == [str(isb_free.id)]
    finally:
        app.dependency_overrides.clear()


def test_hold_then_book_slot_atomic_lifecycle_and_audit_trail():
    db = InMemorySchedulingDB()
    cand = db.seed_candidate(status="QCM_DONE", school_target="iit")
    slot = db.seed_slot(school_code="iit", start_offset_hours=48)
    headers = _student_headers(cand.id)

    client = _make_client(db)
    try:
        # 1. Hold slot (FREE -> HELD)
        hold_resp = client.post(
            f"/api/v1/appointments/slots/{slot.id}/hold",
            json={"hold_minutes": 15},
            headers=headers,
        )
        assert hold_resp.status_code == 200
        assert hold_resp.json()["slot"]["status"] == "HELD"
        assert db.slots[slot.id].held_by_candidate_id == cand.id

        # 2. Another candidate cannot steal the held slot
        other_cand = db.seed_candidate(status="PREINSCRIBED", school_target="iit")
        steal_resp = client.post(
            "/api/v1/appointments/book",
            json={"slot_id": str(slot.id)},
            headers=_student_headers(other_cand.id),
        )
        assert steal_resp.status_code == 409
        assert steal_resp.json()["detail"]["error_code"] == "SLOT_HELD_BY_ANOTHER_CANDIDATE"

        # 3. Holder confirms booking (HELD -> BOOKED)
        book_resp = client.post(
            "/api/v1/appointments/book",
            json={
                "slot_id": str(slot.id),
                "notes": "Entretien génie informatique",
                "idempotency_key": "book-key-001",
            },
            headers=headers,
        )
        assert book_resp.status_code == 201
        data = book_resp.json()
        assert data["state"] == "BOOKED"
        assert data["reschedules"] == 0
        assert data["remaining_reschedules"] == 2
        assert data["candidate_status"] == "SCHEDULED"
        assert data["slot"]["status"] == "BOOKED"
        assert data["idempotent_replay"] is False
        assert db.candidates[cand.id].status == "SCHEDULED"

        # Verify event, audit_log (dual-CHECK-valid actor_type='STUDENT'), and outbox
        assert any(
            e.event_type == "BOOKED" and e.event_metadata["slot_transition"] == "HELD->BOOKED"
            for e in db.events
        )
        assert any(
            a.action == "APPOINTMENT_BOOKED" and a.actor_type == "STUDENT" for a in db.audits
        )
        assert any(o.event_type == "appointment_booked" for o in db.outbox)

        # 4. Idempotent replay returns exact same appointment without error or duplicate row
        replay_resp = client.post(
            "/api/v1/appointments/book",
            json={"slot_id": str(slot.id), "idempotency_key": "book-key-001"},
            headers=headers,
        )
        assert replay_resp.status_code == 201
        assert replay_resp.json()["id"] == data["id"]
        assert replay_resp.json()["idempotent_replay"] is True
        assert len(db.appointments) == 1
    finally:
        app.dependency_overrides.clear()


def test_direct_book_prevents_double_booking_and_handles_integrity_race():
    db = InMemorySchedulingDB()
    cand_a = db.seed_candidate(status="PREINSCRIBED", school_target="iit")
    cand_b = db.seed_candidate(status="PREINSCRIBED", school_target="iit")
    slot = db.seed_slot(school_code="iit", start_offset_hours=24)

    client = _make_client(db)
    try:
        # Candidate A books directly (FREE -> HELD -> BOOKED)
        resp_a = client.post(
            "/api/v1/appointments/book",
            json={"slot_id": str(slot.id)},
            headers=_student_headers(cand_a.id),
        )
        assert resp_a.status_code == 201
        assert db.slots[slot.id].status == "BOOKED"
        assert any(
            e.event_metadata.get("slot_transition") == "FREE->HELD->BOOKED" for e in db.events
        )

        # Candidate B attempting the exact same slot gets 409 SLOT_UNAVAILABLE
        resp_b = client.post(
            "/api/v1/appointments/book",
            json={"slot_id": str(slot.id)},
            headers=_student_headers(cand_b.id),
        )
        assert resp_b.status_code == 409
        assert resp_b.json()["detail"]["error_code"] == "SLOT_UNAVAILABLE"

        # Simulated DB IntegrityError on concurrent race rolls back and returns 409
        slot_2 = db.seed_slot(school_code="iit", start_offset_hours=36)
        db.raise_integrity_on_flush = True
        race_resp = client.post(
            "/api/v1/appointments/book",
            json={"slot_id": str(slot_2.id)},
            headers=_student_headers(cand_b.id),
        )
        assert race_resp.status_code == 409
        assert race_resp.json()["detail"]["error_code"] == "SLOT_UNAVAILABLE"
        assert db.rollbacks >= 1
    finally:
        app.dependency_overrides.clear()


def test_reschedule_allowed_twice_then_third_attempt_escalates_to_human_rh():
    db = InMemorySchedulingDB()
    cand = db.seed_candidate(status="QCM_DONE", school_target="iit")
    s1 = db.seed_slot(school_code="iit", start_offset_hours=24)
    s2 = db.seed_slot(school_code="iit", start_offset_hours=48)
    s3 = db.seed_slot(school_code="iit", start_offset_hours=72)
    s4 = db.seed_slot(school_code="iit", start_offset_hours=96)
    headers = _student_headers(cand.id)

    client = _make_client(db)
    try:
        book_resp = client.post(
            "/api/v1/appointments/book",
            json={"slot_id": str(s1.id)},
            headers=headers,
        )
        assert book_resp.status_code == 201
        appt_id = book_resp.json()["id"]

        # Reschedule #1 (0 -> 1): allowed, s1 freed, s2 booked
        r1 = client.post(
            f"/api/v1/appointments/{appt_id}/reschedule",
            json={"new_slot_id": str(s2.id), "reason": "Conflit d'examen"},
            headers=headers,
        )
        assert r1.status_code == 200
        assert r1.json()["reschedules"] == 1
        assert r1.json()["remaining_reschedules"] == 1
        assert r1.json()["released_slot_id"] == str(s1.id)
        assert db.slots[s1.id].status == "FREE"
        assert db.slots[s2.id].status == "BOOKED"

        # Reschedule #2 (1 -> 2): allowed, s2 freed, s3 booked
        r2 = client.post(
            f"/api/v1/appointments/{appt_id}/reschedule",
            json={"new_slot_id": str(s3.id), "reason": "Imprévu transport"},
            headers=headers,
        )
        assert r2.status_code == 200
        assert r2.json()["reschedules"] == 2
        assert r2.json()["remaining_reschedules"] == 0
        assert r2.json()["released_slot_id"] == str(s2.id)
        assert db.slots[s2.id].status == "FREE"
        assert db.slots[s3.id].status == "BOOKED"

        # Reschedule #3 (limit exceeded -> 422 RESCHEDULE_LIMIT_EXCEEDED + Human RH escalation)
        r3 = client.post(
            f"/api/v1/appointments/{appt_id}/reschedule",
            json={"new_slot_id": str(s4.id), "reason": "3e changement demandé"},
            headers=headers,
        )
        assert r3.status_code == 422
        detail = r3.json()["detail"]
        assert detail["error_code"] == "RESCHEDULE_LIMIT_EXCEEDED"
        assert detail["appointment_state"] == "ESCALATED"
        assert detail["candidate_status"] == "ESCALATED"
        assert detail["candidate_owner"] == "RH:unassigned"
        assert detail["reschedules"] == 2
        assert detail["rh_ticket_id"]

        # Verify persisted escalation state, RH ticket, audit log, and outbox
        appt_obj = db.appointments[uuid.UUID(appt_id)]
        assert appt_obj.state == "ESCALATED"
        assert appt_obj.reschedules == 2
        assert db.candidates[cand.id].status == "ESCALATED"
        assert db.candidates[cand.id].owner == "RH:unassigned"
        assert len(db.tickets) == 1
        assert db.tickets[0].reason_code == "RESCHEDULE_LIMIT_EXCEEDED"
        assert db.tickets[0].status == "OPEN"
        assert db.tickets[0].owner == "RH:unassigned"
        assert any(a.action == "APPOINTMENT_ESCALATED_RESCHEDULE_LIMIT" for a in db.audits)
        assert any(o.event_type == "appointment_escalated" for o in db.outbox)
        # s4 was never consumed
        assert db.slots[s4.id].status == "FREE"
    finally:
        app.dependency_overrides.clear()


def test_cancel_appointment_releases_slot_and_logs_audit():
    db = InMemorySchedulingDB()
    cand_a = db.seed_candidate(status="PREINSCRIBED", school_target="isb")
    cand_b = db.seed_candidate(status="PREINSCRIBED", school_target="isb")
    slot = db.seed_slot(school_code="isb", start_offset_hours=36)

    client = _make_client(db)
    try:
        book_resp = client.post(
            "/api/v1/appointments/book",
            json={"slot_id": str(slot.id)},
            headers=_student_headers(cand_a.id),
        )
        assert book_resp.status_code == 201
        appt_id = book_resp.json()["id"]

        cancel_resp = client.post(
            f"/api/v1/appointments/{appt_id}/cancel",
            json={"reason": "Indisponible cette semaine"},
            headers=_student_headers(cand_a.id),
        )
        assert cancel_resp.status_code == 200
        body = cancel_resp.json()
        assert body["state"] == "CANCELLED"
        assert body["slot_id"] is None
        assert body["released_slot_id"] == str(slot.id)
        assert db.slots[slot.id].status == "FREE"
        assert db.slots[slot.id].held_by_candidate_id is None
        assert any(a.action == "APPOINTMENT_CANCELLED" for a in db.audits)
        assert any(o.event_type == "appointment_cancelled" for o in db.outbox)

        # Duplicate cancel fails cleanly with 409 ALREADY_CANCELLED
        dup_cancel = client.post(
            f"/api/v1/appointments/{appt_id}/cancel",
            headers=_student_headers(cand_a.id),
        )
        assert dup_cancel.status_code == 409
        assert dup_cancel.json()["detail"]["error_code"] == "ALREADY_CANCELLED"

        # Candidate B can now immediately book the freed slot
        rebook_resp = client.post(
            "/api/v1/appointments/book",
            json={"slot_id": str(slot.id)},
            headers=_student_headers(cand_b.id),
        )
        assert rebook_resp.status_code == 201
        assert db.slots[slot.id].status == "BOOKED"
    finally:
        app.dependency_overrides.clear()


def test_rbac_give_or_keep_anti_idor_responsable_scope_and_rh_owner_lock():
    db = InMemorySchedulingDB()
    cand_a = db.seed_candidate(status="PREINSCRIBED", school_target="iit")
    cand_b = db.seed_candidate(status="PREINSCRIBED", school_target="iit")
    cand_unassigned = db.seed_candidate(status="AUTHENTICATED", school_target=None)
    cand_rh_owned = db.seed_candidate(status="ESCALATED", school_target="iit", owner="RH:agent-1")
    cand_hitl = db.seed_candidate(status="WAITLIST", school_target="iit")

    slot_1 = db.seed_slot(school_code="iit", start_offset_hours=24)
    slot_2 = db.seed_slot(school_code="iit", start_offset_hours=36)
    slot_3 = db.seed_slot(school_code="iit", start_offset_hours=48)

    client = _make_client(db)
    try:
        # 1. Give-or-Keep: anonymous booking is rejected with 401
        anon_book = client.post("/api/v1/appointments/book", json={"slot_id": str(slot_1.id)})
        assert anon_book.status_code == 401

        # 2. Student A books slot_1; Student B gets 403 on read/reschedule/cancel (anti-IDOR)
        booked = client.post(
            "/api/v1/appointments/book",
            json={"slot_id": str(slot_1.id)},
            headers=_student_headers(cand_a.id),
        )
        assert booked.status_code == 201
        appt_id = booked.json()["id"]

        assert (
            client.get(
                f"/api/v1/appointments/{appt_id}", headers=_student_headers(cand_b.id)
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/v1/appointments/{appt_id}/cancel",
                headers=_student_headers(cand_b.id),
            ).status_code
            == 403
        )

        # 3. Fail-closed responsable school_scope (ISB cannot access IIT appointment;
        #    IIT responsable cannot act on candidate with school_target=None)
        assert (
            client.get(
                f"/api/v1/appointments/{appt_id}",
                headers=_staff_headers("responsable", school_scope="isb"),
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/appointments/book",
                json={"slot_id": str(slot_2.id), "candidate_id": str(cand_unassigned.id)},
                headers=_staff_headers("responsable", school_scope="iit"),
            ).status_code
            == 403
        )

        # 4. One-owner rule: student blocked when owner='RH:*', while Human RH succeeds
        rh_blocked = client.post(
            "/api/v1/appointments/book",
            json={"slot_id": str(slot_2.id)},
            headers=_student_headers(cand_rh_owned.id),
        )
        assert rh_blocked.status_code == 409
        assert rh_blocked.json()["detail"]["error_code"] == "RH_OWNERSHIP_ACTIVE"

        rh_ok = client.post(
            "/api/v1/appointments/book",
            json={"slot_id": str(slot_2.id), "candidate_id": str(cand_rh_owned.id)},
            headers=_staff_headers("rh"),
        )
        assert rh_ok.status_code == 201

        # 5. HITL protection: booking never overwrites ADMITTED / WAITLIST / REJECTED
        hitl_book = client.post(
            "/api/v1/appointments/book",
            json={"slot_id": str(slot_3.id)},
            headers=_student_headers(cand_hitl.id),
        )
        assert hitl_book.status_code == 201
        assert db.candidates[cand_hitl.id].status == "WAITLIST"

        # 6. GET /appointments/my returns only own appointments for student
        my_resp = client.get("/api/v1/appointments/my", headers=_student_headers(cand_a.id))
        assert my_resp.status_code == 200
        assert my_resp.json()["total"] == 1
        assert my_resp.json()["items"][0]["id"] == appt_id
    finally:
        app.dependency_overrides.clear()


def test_cannot_cancel_attended_appointment():
    db = InMemorySchedulingDB()
    cand = db.seed_candidate(status="INTERVIEWED", school_target="isa")
    slot = db.seed_slot(school_code="isa", start_offset_hours=24, status="BOOKED")
    now = datetime.now(UTC)
    appt = Appointment(
        id=uuid.uuid4(),
        candidate_id=cand.id,
        slot_id=slot.id,
        school_code="isa",
        state="ATTENDED",
        reschedules=0,
        booked_at=now - timedelta(days=1),
        attended_at=now,
        created_at=now - timedelta(days=2),
        updated_at=now,
    )
    db.appointments[appt.id] = appt

    client = _make_client(db)
    try:
        resp = client.post(
            f"/api/v1/appointments/{appt.id}/cancel",
            headers=_student_headers(cand.id),
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["error_code"] == "CANNOT_CANCEL_ATTENDED"
    finally:
        app.dependency_overrides.clear()
