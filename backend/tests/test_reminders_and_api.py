"""Comprehensive unit & integration tests for TaskFlow API and reminder worker."""

import copy
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from fastapi.testclient import TestClient
from firebase_admin import messaging

from app.firebase_admin_client import get_current_user, get_db
from app.main import app
from app.services.reminder_service import (
    claim_reminder_job,
    process_due_reminders,
    schedule_reminder_job,
)
from app.timezone_utils import (
    compute_next_recurrence_utc,
    compute_reschedule_time,
    parse_iso_to_utc,
    utc_now,
)


# ---------------------------------------------------------------------------
# In-memory Firestore Mock
# ---------------------------------------------------------------------------

class FakeSnapshot:
    def __init__(self, doc_id: str, data: Optional[Dict[str, Any]], ref: "FakeDocRef"):
        self.id = doc_id
        self._data = copy.deepcopy(data) if data is not None else None
        self.reference = ref

    @property
    def exists(self) -> bool:
        return self._data is not None

    def to_dict(self) -> Optional[Dict[str, Any]]:
        return copy.deepcopy(self._data)


class FakeTransaction:
    def update(self, doc_ref: "FakeDocRef", updates: Dict[str, Any]) -> None:
        doc_ref.set(updates, merge=True)


class FakeDocRef:
    def __init__(self, store: Dict[str, Dict[str, Any]], path: str, doc_id: str):
        self._store = store
        self._path = path
        self.id = doc_id

    def collection(self, name: str) -> "FakeCollectionRef":
        return FakeCollectionRef(self._store, f"{self._path}/{name}")

    def get(self, transaction: Any = None) -> FakeSnapshot:
        col_path, doc_id = self._path.rsplit("/", 1)
        data = self._store.get(col_path, {}).get(doc_id)
        return FakeSnapshot(doc_id, data, self)

    def set(self, data: Dict[str, Any], merge: bool = False) -> None:
        col_path, doc_id = self._path.rsplit("/", 1)
        col = self._store.setdefault(col_path, {})
        if merge and doc_id in col:
            col[doc_id] = {**col[doc_id], **copy.deepcopy(data)}
        else:
            col[doc_id] = copy.deepcopy(data)

    def delete(self) -> None:
        col_path, doc_id = self._path.rsplit("/", 1)
        if col_path in self._store:
            self._store[col_path].pop(doc_id, None)


class FakeQuery:
    def __init__(
        self,
        store: Dict[str, Dict[str, Any]],
        col_path: str,
        filters: Optional[List[tuple]] = None,
        order_field: Optional[str] = None,
        order_desc: bool = False,
        limit_n: Optional[int] = None,
    ):
        self._store = store
        self._col_path = col_path
        self._filters = filters or []
        self._order_field = order_field
        self._order_desc = order_desc
        self._limit_n = limit_n

    def where(self, field: str, op: str, value: Any) -> "FakeQuery":
        return FakeQuery(
            self._store,
            self._col_path,
            [*self._filters, (field, op, value)],
            self._order_field,
            self._order_desc,
            self._limit_n,
        )

    def order_by(self, field: str, direction: str = "ASCENDING") -> "FakeQuery":
        return FakeQuery(
            self._store,
            self._col_path,
            self._filters,
            field,
            direction == "DESCENDING",
            self._limit_n,
        )

    def limit(self, n: int) -> "FakeQuery":
        return FakeQuery(
            self._store,
            self._col_path,
            self._filters,
            self._order_field,
            self._order_desc,
            n,
        )

    def stream(self) -> List[FakeSnapshot]:
        col = self._store.get(self._col_path, {})
        items = []
        for doc_id, data in col.items():
            matched = True
            for field, op, value in self._filters:
                val = data.get(field)
                if op == "==" and val != value:
                    matched = False
                elif op == "<=" and (val is None or val > value):
                    matched = False
            if matched:
                ref = FakeDocRef(self._store, f"{self._col_path}/{doc_id}", doc_id)
                items.append(FakeSnapshot(doc_id, data, ref))

        if self._order_field:
            items.sort(
                key=lambda s: (s.to_dict() or {}).get(self._order_field) or datetime.min.replace(tzinfo=timezone.utc),
                reverse=self._order_desc,
            )
        if self._limit_n is not None:
            items = items[: self._limit_n]
        return items


class FakeCollectionRef(FakeQuery):
    def document(self, doc_id: str) -> FakeDocRef:
        return FakeDocRef(self._store, f"{self._col_path}/{doc_id}", doc_id)


class FakeFirestore:
    def __init__(self) -> None:
        self._store: Dict[str, Dict[str, Any]] = {}

    def collection(self, name: str) -> FakeCollectionRef:
        return FakeCollectionRef(self._store, name)

    def transaction(self) -> FakeTransaction:
        return FakeTransaction()


# ---------------------------------------------------------------------------
# Helpers (compatible with both pytest and direct python execution)
# ---------------------------------------------------------------------------

def make_fake_db() -> FakeFirestore:
    return FakeFirestore()


def make_client(fake_db: FakeFirestore):
    current_uid = {"uid": "user-a"}

    def override_user():
        return {"uid": current_uid["uid"], "email": f"{current_uid['uid']}@example.com"}

    def override_db():
        return fake_db

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_db] = override_db
    tc = TestClient(app)
    tc.set_user = lambda uid: current_uid.__setitem__("uid", uid)  # type: ignore[attr-defined]
    return tc


try:
    import pytest

    @pytest.fixture
    def fake_db() -> FakeFirestore:
        return make_fake_db()

    @pytest.fixture
    def client(fake_db: FakeFirestore):
        with make_client(fake_db) as tc:
            yield tc
        app.dependency_overrides.clear()
except ImportError:
    pass


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_auth_required_when_no_token():
    app.dependency_overrides.clear()
    with TestClient(app) as tc:
        res = tc.get("/api/tasks")
        assert res.status_code == 401


def test_timezone_ist_and_reschedule_options():
    utc_dt = parse_iso_to_utc("2026-11-30T19:00:00", tz_name="Asia/Kolkata")
    assert utc_dt.hour == 13 and utc_dt.minute == 30  # 19:00 IST == 13:30 UTC

    base = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)  # 15:30 IST
    tonight = compute_reschedule_time("tonight", tz_name="Asia/Kolkata", now_utc=base)
    assert tonight.hour == 15 and tonight.minute == 30  # 21:00 IST == 15:30 UTC

    tomorrow = compute_reschedule_time("tomorrow", tz_name="Asia/Kolkata", now_utc=base)
    assert tomorrow.day == 1 and tomorrow.hour == 3 and tomorrow.minute == 30  # 09:00 IST


def test_device_registration_status_and_unregister(client: TestClient):
    res = client.post(
        "/api/notifications/register-device",
        json={"token": "fcm_token_valid_1234567890", "platform": "android", "browser": "Chrome"},
    )
    assert res.status_code == 200
    assert res.json()["status"] == "registered"

    status_res = client.get("/api/notifications/status")
    assert status_res.status_code == 200
    assert status_res.json()["registered"] is True
    assert status_res.json()["activeDeviceCount"] == 1

    unreg = client.post(
        "/api/notifications/unregister-device",
        json={"token": "fcm_token_valid_1234567890"},
    )
    assert unreg.status_code == 200
    assert unreg.json()["deactivatedCount"] == 1

    status_after = client.get("/api/notifications/status")
    assert status_after.json()["registered"] is False


def test_task_creation_worker_delivery_and_duplicate_prevention(client: TestClient, fake_db: FakeFirestore):
    client.post(
        "/api/notifications/register-device",
        json={"token": "fcm_token_valid_1234567890", "platform": "android", "browser": "Chrome"},
    )

    past_iso = (utc_now() - timedelta(minutes=2)).isoformat()
    create_res = client.post(
        "/api/tasks",
        json={
            "title": "Practice DSA",
            "description": "Solve 2 medium graph problems",
            "priority": "high",
            "recurrenceType": "none",
            "reminderEnabled": True,
            "reminderAt": past_iso,
            "maxReminders": 3,
        },
    )
    assert create_res.status_code == 201
    task = create_res.json()
    reminder_id = task["activeReminderId"]
    assert reminder_id

    # Patch firestore.transactional to be a pass-through for FakeTransaction
    with (
        patch("app.services.reminder_service.firestore.transactional", lambda fn: lambda tx: fn(tx)),
        patch("app.services.fcm_service.init_firebase"),
        patch("app.services.fcm_service.messaging.send", return_value="msg-1") as mock_send,
    ):
        stats1 = process_due_reminders(fake_db)
        assert stats1["sent"] == 1
        assert mock_send.call_count == 1

        # Second poll must NOT send a duplicate notification
        stats2 = process_due_reminders(fake_db)
        assert stats2["sent"] == 0
        assert mock_send.call_count == 1


def test_invalid_fcm_token_is_deactivated(client: TestClient, fake_db: FakeFirestore):
    client.post(
        "/api/notifications/register-device",
        json={"token": "fcm_token_expired_999999", "platform": "android", "browser": "Chrome"},
    )
    past_iso = (utc_now() - timedelta(minutes=1)).isoformat()
    client.post(
        "/api/tasks",
        json={"title": "Read system design", "recurrenceType": "none", "reminderEnabled": True, "reminderAt": past_iso},
    )

    with (
        patch("app.services.reminder_service.firestore.transactional", lambda fn: lambda tx: fn(tx)),
        patch("app.services.fcm_service.init_firebase"),
        patch(
            "app.services.fcm_service.messaging.send",
            side_effect=messaging.UnregisteredError("Requested entity was not found."),
        ),
    ):
        stats = process_due_reminders(fake_db)
        assert stats["failed"] == 1

    status_res = client.get("/api/notifications/status")
    assert status_res.json()["registered"] is False


def test_complete_not_done_snooze_and_ownership(client: TestClient, fake_db: FakeFirestore):
    future_iso = (utc_now() + timedelta(minutes=10)).isoformat()
    t_res = client.post(
        "/api/tasks",
        json={"title": "Workout", "recurrenceType": "none", "reminderEnabled": True, "reminderAt": future_iso},
    )
    task = t_res.json()
    reminder_id = task["activeReminderId"]

    # Ownership check: user-b cannot access or complete user-a's reminder
    client.set_user("user-b")
    forbidden = client.post(f"/api/reminders/{reminder_id}/complete", json={})
    assert forbidden.status_code == 403

    # Switch back to owner user-a: test Snooze
    client.set_user("user-a")
    snooze_res = client.post(f"/api/reminders/{reminder_id}/snooze", json={"option": "15m"})
    assert snooze_res.status_code == 200
    snoozed_id = snooze_res.json()["newReminderId"]
    assert snooze_res.json()["snoozeCount"] == 1
    assert fake_db.collection("reminderJobs").document(reminder_id).get().to_dict()["status"] == "cancelled"

    # Test Not Done reschedule
    resched_res = client.post(f"/api/reminders/{snoozed_id}/reschedule", json={"option": "30m"})
    assert resched_res.status_code == 200
    resched_id = resched_res.json()["newReminderId"]
    assert resched_res.json()["followUpCount"] == 1

    # Test Complete
    comp_res = client.post(f"/api/reminders/{resched_id}/complete", json={})
    assert comp_res.status_code == 200
    assert comp_res.json()["status"] == "completed"

    # Confirm task is completed and reminder history was recorded
    task_after = client.get(f"/api/tasks/{task['taskId']}").json()
    assert task_after["status"] == "completed"
    assert task_after["reminderEnabled"] is False

    history = client.get("/api/reminders/history").json()
    assert history["count"] >= 3


def test_completed_task_skips_worker_delivery(client: TestClient, fake_db: FakeFirestore):
    past_iso = (utc_now() - timedelta(minutes=1)).isoformat()
    t = client.post(
        "/api/tasks",
        json={"title": "Already done", "recurrenceType": "none", "reminderEnabled": True, "reminderAt": past_iso},
    ).json()
    # Mark task completed via API
    client.put(f"/api/tasks/{t['taskId']}", json={"status": "completed"})

    # Even if a stale job existed, worker skips completed tasks
    schedule_reminder_job(
        fake_db,
        user_id="user-a",
        task_id=t["taskId"],
        scheduled_at_utc=utc_now() - timedelta(seconds=10),
        cancel_existing=False,
    )
    with (
        patch("app.services.reminder_service.firestore.transactional", lambda fn: lambda tx: fn(tx)),
        patch("app.services.fcm_service.init_firebase"),
        patch("app.services.fcm_service.messaging.send") as mock_send,
    ):
        stats = process_due_reminders(fake_db)
        assert stats["sent"] == 0
        assert stats["skipped"] >= 1
        assert mock_send.call_count == 0


def test_daily_and_weekly_recurring_tasks(client: TestClient, fake_db: FakeFirestore):
    # 2026-11-30 is Monday (weekday=0)
    # 10:00 UTC == 15:30 IST -> next daily slot is 16:00 IST (10:30 UTC)
    base = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
    next_slot_4pm = compute_next_recurrence_utc("daily", tz_name="Asia/Kolkata", after_utc=base)
    assert next_slot_4pm.day == 30 and next_slot_4pm.hour == 10 and next_slot_4pm.minute == 30

    # After 22:00 IST (e.g. 17:00 UTC == 22:30 IST) -> next daily slot is tomorrow 11:00 IST (05:30 UTC)
    late_utc = datetime(2026, 11, 30, 17, 0, tzinfo=timezone.utc)
    next_slot_tomorrow = compute_next_recurrence_utc("daily", tz_name="Asia/Kolkata", after_utc=late_utc)
    assert next_slot_tomorrow.day == 1 and next_slot_tomorrow.hour == 5 and next_slot_tomorrow.minute == 30

    # Completing today skips remaining slots today -> tomorrow 11:00 IST (05:30 UTC)
    skip_today_slot = compute_next_recurrence_utc(
        "daily", tz_name="Asia/Kolkata", after_utc=base, skip_today=True
    )
    assert skip_today_slot.day == 1 and skip_today_slot.hour == 5 and skip_today_slot.minute == 30

    # Weekly on Wednesday (weekday=2), defaults to 11:00 IST (05:30 UTC)
    weekly_wed = compute_next_recurrence_utc(
        "weekly", recurrence_days=[2], tz_name="Asia/Kolkata", after_utc=base
    )
    assert weekly_wed.day == 2 and weekly_wed.hour == 5 and weekly_wed.minute == 30

    # Create Daily task via API without selecting day or time
    d_res = client.post(
        "/api/tasks",
        json={
            "title": "Morning Walk",
            "reminderEnabled": True,
            "recurrenceType": "daily",
        },
    )
    assert d_res.status_code == 201
    daily_task = d_res.json()
    assert daily_task["recurrenceType"] == "daily"
    r_id = daily_task["activeReminderId"]

    # Completing current cycle of daily task keeps it active and schedules tomorrow 11:00 AM IST
    comp = client.post(f"/api/reminders/{r_id}/complete", json={})
    assert comp.status_code == 200
    assert comp.json()["status"] == "completed_cycle"
    assert comp.json()["streakCount"] == 1
    assert comp.json()["newReminderId"] != r_id

    task_after = client.get(f"/api/tasks/{daily_task['taskId']}").json()
    assert task_after["status"] == "pending"
    assert task_after["reminderEnabled"] is True
    assert task_after["streakCount"] == 1

    # Create Weekly task via API without selecting time (defaults to 11:00 AM IST once a day)
    w_res = client.post(
        "/api/tasks",
        json={
            "title": "Weekly Review",
            "reminderEnabled": True,
            "recurrenceType": "weekly",
            "recurrenceDays": [4],
        },
    )
    assert w_res.status_code == 201
    assert w_res.json()["recurrenceType"] == "weekly"
    assert w_res.json()["recurrenceDays"] == [4]


if __name__ == "__main__":
    import inspect

    tests = [
        test_auth_required_when_no_token,
        test_timezone_ist_and_reschedule_options,
        test_device_registration_status_and_unregister,
        test_task_creation_worker_delivery_and_duplicate_prevention,
        test_invalid_fcm_token_is_deactivated,
        test_complete_not_done_snooze_and_ownership,
        test_completed_task_skips_worker_delivery,
        test_daily_and_weekly_recurring_tasks,
    ]
    for fn in tests:
        sig = inspect.signature(fn)
        db = make_fake_db()
        kwargs: Dict[str, Any] = {}
        if "fake_db" in sig.parameters:
            kwargs["fake_db"] = db
        if "client" in sig.parameters:
            with make_client(db) as tc:
                kwargs["client"] = tc
                fn(**kwargs)
            app.dependency_overrides.clear()
        else:
            fn(**kwargs)
        print(f"PASS: {fn.__name__}")
    print(f"All {len(tests)} tests passed.")
