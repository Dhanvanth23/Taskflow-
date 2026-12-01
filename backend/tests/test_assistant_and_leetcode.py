"""Tests for Personal AI Assistant chat, college constraints, dashboard overview, and LeetCode streak."""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.services import assistant_service, leetcode_service
from app.services.llm_provider import GeminiProvider
from app.services.reminder_service import process_due_reminders
from app.timezone_utils import get_tz, utc_now
from tests.test_reminders_and_api import FakeFirestore, make_client, make_fake_db


class MockAssistantGeminiProvider(GeminiProvider):
    """Simulates Gemini adding a college constraint, finding a slot, creating and scheduling a task."""

    def __init__(self, target_date: str) -> None:
        super().__init__(api_key="test-key", model="gemini-2.5-flash")
        self.target_date = target_date
        self.step = 0

    def is_configured(self) -> bool:
        return True

    def generate_with_tools(self, *, system_prompt, contents, function_declarations):
        self.step += 1
        if self.step == 1:
            return {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "name": "add_schedule_constraint",
                            "args": {
                                "title": "College Classes",
                                "start_time": "09:00",
                                "end_time": "16:00",
                                "date_iso": self.target_date,
                                "constraint_type": "college",
                            },
                        }
                    },
                    {
                        "functionCall": {
                            "name": "create_task",
                            "args": {
                                "title": "Complete ML Assignment",
                                "priority": "high",
                                "estimated_duration_minutes": 60,
                            },
                        }
                    },
                    {
                        "functionCall": {
                            "name": "find_available_slots",
                            "args": {"duration_minutes": 60},
                        }
                    },
                ],
            }
        if self.step == 2:
            # Extract taskId and slot from previous functionResponses
            parts = contents[-1]["parts"]
            task_id = parts[1]["functionResponse"]["response"]["result"]["taskId"]
            slots = parts[2]["functionResponse"]["response"]["result"]["slots"]
            return {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "name": "schedule_task",
                            "args": {
                                "task_id": task_id,
                                "start_at_iso": slots[0]["startAtUtc"],
                                "duration_minutes": 60,
                                "reason": "Scheduled around your college hours.",
                            },
                        }
                    }
                ],
            }
        return {
            "role": "model",
            "parts": [
                {
                    "text": "Added College Classes (9 AM–4 PM) and scheduled 'Complete ML Assignment' in a free slot."
                }
            ],
        }


def test_assistant_college_constraint_and_idempotency(client: TestClient, fake_db: FakeFirestore):
    today_ist = utc_now().astimezone(get_tz("Asia/Kolkata")).date().isoformat()
    mock_llm = MockAssistantGeminiProvider(today_ist)

    res1 = assistant_service.handle_assistant_chat(
        fake_db,
        user_id="user-a",
        message="I have college 9 AM to 4 PM today. Schedule my ML assignment.",
        client_message_id="msg-uuid-1",
        provider=mock_llm,
    )
    assert res1["usedLlm"] is True
    assert "ML Assignment" in res1["reply"]

    # Retry with same clientMessageId must NOT duplicate tasks or constraints
    res2 = assistant_service.handle_assistant_chat(
        fake_db,
        user_id="user-a",
        message="I have college 9 AM to 4 PM today. Schedule my ML assignment.",
        client_message_id="msg-uuid-1",
        provider=mock_llm,
    )
    assert res2.get("deduplicated") is True

    tasks = client.get("/api/tasks").json()["items"]
    assert len(tasks) == 1
    constraints = client.get("/api/schedule/constraints").json()["items"]
    assert len(constraints) == 1

    # Verify Dashboard Overview includes timeline, nextTask, and real stats
    ov = client.get("/api/dashboard/overview").json()
    assert ov["today"]["totalTasks"] == 1
    assert ov["nextTask"] is not None
    assert len(ov["timeline"]) >= 1

    # Verify chat history persists
    hist = client.get("/api/assistant/history").json()
    assert hist["count"] == 2


def test_leetcode_streak_and_longest_preservation(client: TestClient, fake_db: FakeFirestore):
    today = utc_now().astimezone(get_tz("Asia/Kolkata")).date()
    d_minus_2 = (today - timedelta(days=2)).isoformat()
    d_minus_1 = (today - timedelta(days=1)).isoformat()
    d_today = today.isoformat()

    # Log 3 consecutive days ending today
    leetcode_service.record_leetcode_activity(
        fake_db, user_id="user-a", problem_number="1", difficulty="easy", activity_date=d_minus_2
    )
    leetcode_service.record_leetcode_activity(
        fake_db, user_id="user-a", problem_number="121", difficulty="easy", activity_date=d_minus_1
    )
    res = client.post(
        "/api/leetcode/log",
        json={"problemNumber": "53", "difficulty": "medium", "durationMinutes": 35, "problemsCount": 1},
    )
    assert res.status_code == 201
    summary = client.get("/api/leetcode/summary").json()
    assert summary["manuallyTracked"] is True
    assert summary["currentStreak"] == 3
    assert summary["longestStreak"] == 3
    assert summary["solvedToday"] == 1
    assert summary["totalSolved"] == 3
    assert len(summary["heatmap"]) == 35
    assert d_today in [c["date"] for c in summary["heatmap"]]


def test_notification_retry_and_delivery_state(client: TestClient, fake_db: FakeFirestore):
    client.post(
        "/api/notifications/register-device",
        json={"token": "fcm_token_valid_retry_12345", "platform": "android", "browser": "Chrome"},
    )
    past_iso = (utc_now() - timedelta(minutes=2)).isoformat()
    t = client.post(
        "/api/tasks",
        json={"title": "Revise SQL", "recurrenceType": "none", "reminderEnabled": True, "reminderAt": past_iso},
    ).json()
    r_id = t["activeReminderId"]

    # Attempt 1 fails transiently -> status stays 'scheduled' for retry, deliveryState == 'attempted'
    with (
        patch("app.services.reminder_service.firestore.transactional", lambda fn: lambda tx: fn(tx)),
        patch("app.services.fcm_service.init_firebase"),
        patch("app.services.fcm_service.messaging.send", side_effect=RuntimeError("Temporary 503")),
    ):
        stats1 = process_due_reminders(fake_db)
        assert stats1["failed"] == 1
        job1 = fake_db.collection("reminderJobs").document(r_id).get().to_dict()
        assert job1["status"] == "scheduled"
        assert job1["deliveryState"] == "attempted"

    # Attempt 2 succeeds -> status == 'sent', deliveryState == 'accepted_by_fcm'
    with (
        patch("app.services.reminder_service.firestore.transactional", lambda fn: lambda tx: fn(tx)),
        patch("app.services.fcm_service.init_firebase"),
        patch("app.services.fcm_service.messaging.send", return_value="projects/taskflow-1fd6c/messages/abc"),
    ):
        stats2 = process_due_reminders(fake_db)
        assert stats2["sent"] == 1
        job2 = fake_db.collection("reminderJobs").document(r_id).get().to_dict()
        assert job2["status"] == "sent"
        assert job2["deliveryState"] == "accepted_by_fcm"
        assert job2["fcmMessageIds"] == ["projects/taskflow-1fd6c/messages/abc"]


if __name__ == "__main__":
    import inspect

    tests = [
        test_assistant_college_constraint_and_idempotency,
        test_leetcode_streak_and_longest_preservation,
        test_notification_retry_and_delivery_state,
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
    print(f"All {len(tests)} assistant/leetcode/delivery tests passed.")
