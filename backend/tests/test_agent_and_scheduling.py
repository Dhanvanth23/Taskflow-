"""Tests for Level 2 AI Agent (Gemini tool loop, conflict detection, deadlines, escalation, fallback)."""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from fastapi.testclient import TestClient

from app.main import app
from app.services import agent_tools
from app.services.agent_service import agent_schedule_new_task
from app.services.llm_provider import GeminiProvider, LLMUnavailableError
from app.timezone_utils import utc_now
from tests.test_reminders_and_api import FakeFirestore, make_client, make_fake_db


class MockGeminiScheduleProvider(GeminiProvider):
    """Simulates Gemini calling find_available_slots then schedule_task."""

    def __init__(self, task_id: str) -> None:
        super().__init__(api_key="test-key", model="gemini-2.5-flash")
        self.task_id = task_id
        self.step = 0
        self.last_slot = None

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
                            "name": "find_available_slots",
                            "args": {"duration_minutes": 60},
                        }
                    }
                ],
            }
        if self.step == 2:
            # Extract slot from previous functionResponse
            last_parts = contents[-1]["parts"]
            slots = last_parts[0]["functionResponse"]["response"]["result"]["slots"]
            self.last_slot = slots[0]["startAtUtc"]
            return {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "name": "schedule_task",
                            "args": {
                                "task_id": self.task_id,
                                "start_at_iso": self.last_slot,
                                "duration_minutes": 60,
                                "reason": "Scheduled in your next free 1-hour working-hours slot.",
                            },
                        }
                    }
                ],
            }
        return {"role": "model", "parts": [{"text": "Task scheduled."}]}


class FailingGeminiProvider(GeminiProvider):
    """Simulates Gemini API downtime / rate limit."""

    def __init__(self) -> None:
        super().__init__(api_key="test-key", model="gemini-2.5-flash")

    def is_configured(self) -> bool:
        return True

    def generate_with_tools(self, **_kwargs):
        raise LLMUnavailableError("Simulated 429 rate limit")


def test_ai_schedule_new_task_and_no_conflicts(client: TestClient, fake_db: FakeFirestore):
    # Ensure working hours allow scheduling at any time of day for deterministic testing
    client.put(
        "/api/agent/settings",
        json={"workStartHour": 0, "workEndHour": 23, "quietStartHour": 23, "quietEndHour": 0},
    )

    deadline = (utc_now() + timedelta(days=2)).isoformat()
    res1 = client.post(
        "/api/tasks",
        json={
            "title": "DSA Practice",
            "description": "Solve 3 tree problems",
            "priority": "high",
            "recurrenceType": "none",
            "estimatedDurationMinutes": 60,
            "deadlineAt": deadline,
            "aiSchedule": True,
        },
    )
    assert res1.status_code == 201
    t1 = res1.json()
    assert t1["scheduledByAI"] is True
    assert t1["activeReminderId"]
    t1_start = datetime.fromisoformat(t1["scheduledStartAt"])
    t1_end = datetime.fromisoformat(t1["scheduledEndAt"])

    # Create a second AI-scheduled task: MUST NOT overlap task 1
    res2 = client.post(
        "/api/tasks",
        json={
            "title": "System Design",
            "priority": "medium",
            "recurrenceType": "none",
            "estimatedDurationMinutes": 60,
            "deadlineAt": deadline,
            "aiSchedule": True,
        },
    )
    assert res2.status_code == 201
    t2 = res2.json()
    t2_start = datetime.fromisoformat(t2["scheduledStartAt"])
    t2_end = datetime.fromisoformat(t2["scheduledEndAt"])
    assert not (t2_start < t1_end and t2_end > t1_start)

    # Explicit conflict validation in schedule_task tool
    try:
        agent_tools.schedule_task(
            fake_db,
            user_id="user-a",
            task_id=t2["taskId"],
            start_at_iso=t1["scheduledStartAt"],
            duration_minutes=60,
            reason="Should conflict",
        )
        assert False, "Expected ValueError for conflicting slot"
    except ValueError as exc:
        assert "conflicts" in str(exc).lower()


def test_gemini_tool_loop_and_fallback(client: TestClient, fake_db: FakeFirestore):
    client.put(
        "/api/agent/settings",
        json={"workStartHour": 0, "workEndHour": 23, "quietStartHour": 23, "quietEndHour": 0},
    )
    # Create unscheduled custom task
    res = client.post(
        "/api/tasks",
        json={
            "title": "Mock Gemini Task",
            "recurrenceType": "none",
            "reminderEnabled": False,
            "aiSchedule": False,
            "estimatedDurationMinutes": 60,
        },
    )
    task_id = res.json()["taskId"]

    mock_llm = MockGeminiScheduleProvider(task_id)
    out = agent_schedule_new_task(fake_db, user_id="user-a", task_id=task_id, provider=mock_llm)
    assert out["status"] == "scheduled"
    assert out["usedLlm"] is True

    # Test fallback when Gemini fails
    out_fb = agent_schedule_new_task(
        fake_db, user_id="user-a", task_id=task_id, provider=FailingGeminiProvider()
    )
    assert out_fb["status"] == "scheduled"
    assert out_fb["usedLlm"] is False


def test_deadline_enforcement_asks_user_instead_of_inventing(client: TestClient):
    client.put(
        "/api/agent/settings",
        json={"workStartHour": 0, "workEndHour": 23, "quietStartHour": 23, "quietEndHour": 0},
    )
    # Deadline only 1 minute from now, but task needs 60 minutes -> cannot fit, ask user
    impossible_deadline = (utc_now() + timedelta(minutes=1)).isoformat()
    res = client.post(
        "/api/tasks",
        json={
            "title": "Impossible Deadline Task",
            "recurrenceType": "none",
            "estimatedDurationMinutes": 60,
            "deadlineAt": impossible_deadline,
            "aiSchedule": True,
        },
    )
    assert res.status_code == 201
    data = res.json()
    assert data["agentResult"]["status"] == "needs_user_input"
    assert data.get("activeReminderId") is None

    # Deadline 10 minutes from now (> 2 min) -> schedules urgent reminder before deadline
    tight_deadline = (utc_now() + timedelta(minutes=10)).isoformat()
    res2 = client.post(
        "/api/tasks",
        json={
            "title": "Urgent 10m Deadline Task",
            "recurrenceType": "none",
            "estimatedDurationMinutes": 60,
            "deadlineAt": tight_deadline,
            "aiSchedule": True,
        },
    )
    assert res2.status_code == 201
    assert res2.json()["activeReminderId"] is not None


def test_autonomous_reschedule_and_postponement_escalation(client: TestClient):
    client.put(
        "/api/agent/settings",
        json={
            "workStartHour": 0,
            "workEndHour": 23,
            "quietStartHour": 23,
            "quietEndHour": 0,
            "maxPostponements": 2,
            "reminderFrequencyMinutes": 15,
        },
    )
    deadline = (utc_now() + timedelta(days=3)).isoformat()
    res = client.post(
        "/api/tasks",
        json={
            "title": "Write Report",
            "recurrenceType": "none",
            "estimatedDurationMinutes": 30,
            "deadlineAt": deadline,
            "aiSchedule": True,
        },
    )
    task = res.json()
    r1 = task["activeReminderId"]

    # First Not Done -> postponementCount=1, escalated=False
    rs1 = client.post(
        f"/api/reminders/{r1}/reschedule",
        json={"option": "auto", "reason": "I'm busy in a meeting"},
    )
    assert rs1.status_code == 200
    d1 = rs1.json()
    assert d1["status"] == "rescheduled"
    assert d1["postponementCount"] == 1
    assert d1["escalated"] is False
    assert d1["aiExplanation"]

    # Second Not Done -> postponementCount=2 == maxPostponements -> escalated=True
    r2 = d1["newReminderId"]
    rs2 = client.post(
        f"/api/reminders/{r2}/reschedule",
        json={"option": "auto", "reason": "Still stuck"},
    )
    assert rs2.status_code == 200
    d2 = rs2.json()
    assert d2["postponementCount"] == 2
    assert d2["escalated"] is True
    assert "postponed 2 times" in d2["aiExplanation"]

    # Verify decisions and patterns endpoints
    decisions = client.get("/api/agent/decisions").json()
    assert decisions["count"] >= 3
    patterns = client.get("/api/agent/patterns").json()
    assert patterns["patterns"]["sufficientHistory"] is False  # < 5 responses


if __name__ == "__main__":
    import inspect

    tests = [
        test_ai_schedule_new_task_and_no_conflicts,
        test_gemini_tool_loop_and_fallback,
        test_deadline_enforcement_asks_user_instead_of_inventing,
        test_autonomous_reschedule_and_postponement_escalation,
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
    print(f"All {len(tests)} agent tests passed.")
