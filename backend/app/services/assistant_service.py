"""Conversational Personal AI Task & Schedule Assistant powered by Gemini tool-calling."""

import logging
import re
import uuid
from datetime import timedelta
from typing import Any, Callable, Dict, List, Optional

from ..config import get_settings
from ..timezone_utils import get_tz, parse_iso_to_utc, utc_now
from . import agent_tools, leetcode_service
from .agent_service import _run_bounded_loop
from .llm_provider import GeminiProvider, LLMUnavailableError
from .reminder_service import cancel_pending_reminders_for_task, schedule_reminder_job

logger = logging.getLogger(__name__)


_ASSISTANT_SYSTEM_PROMPT = """You are TaskFlow, a proactive personal AI task and schedule assistant.
You manage the user's tasks, college/blocked schedule constraints, reminders, and manually tracked LeetCode coding streak.

Rules:
- Never fabricate tasks, deadlines, completed work, or statistics.
- Always inspect existing tasks/schedule/constraints via tools before planning or rescheduling.
- When the user mentions college hours, classes, or blocked events, call `add_schedule_constraint` first so tasks are scheduled around them.
- When creating tasks from natural language, estimate reasonable durations only when not supplied, find conflict-free slots with `find_available_slots`, and call `schedule_task` (which also sets reminders).
- Never mark a task completed unless the user explicitly states they completed it.
- Never delete a task unless the user explicitly asks to delete it.
- If the day is overloaded or no slot fits before a deadline, explain the conflict clearly and suggest what to move instead of inventing a slot.
- When the user reports solving LeetCode/coding problems or a coding session, call `record_leetcode_activity`.
- Reply concisely with a clear summary of the actions you actually performed.
"""


def _messages_col(db: Any, user_id: str) -> Any:
    return db.collection("users").document(user_id).collection("assistantMessages")


def get_chat_history(db: Any, user_id: str, limit: int = 40) -> List[Dict[str, Any]]:
    """Fetch persistent conversation history, oldest first."""
    docs = (
        _messages_col(db, user_id)
        .order_by("createdAt", direction="DESCENDING")
        .limit(limit)
        .stream()
    )
    items = []
    for doc in docs:
        d = doc.to_dict() or {}
        items.append(
            {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in d.items()}
        )
    items.reverse()
    return items


def clear_chat_history(db: Any, user_id: str) -> int:
    deleted = 0
    for doc in _messages_col(db, user_id).stream():
        doc.reference.delete()
        deleted += 1
    return deleted


def _save_message(
    db: Any,
    *,
    user_id: str,
    role: str,
    text: str,
    actions: Optional[List[Dict[str, Any]]] = None,
    client_message_id: Optional[str] = None,
) -> Dict[str, Any]:
    msg_id = uuid.uuid4().hex
    now = utc_now()
    doc = {
        "messageId": msg_id,
        "role": role,
        "text": text,
        "actions": actions or [],
        "clientMessageId": client_message_id,
        "createdAt": now,
    }
    _messages_col(db, user_id).document(msg_id).set(doc)
    return {**doc, "createdAt": now.isoformat()}


def _assistant_tool_declarations() -> List[Dict[str, Any]]:
    return [
        {
            "name": "get_tasks",
            "description": "Get pending and recently completed tasks.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "get_today_schedule",
            "description": "Get today's scheduled tasks and blocked schedule constraints.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "get_week_schedule",
            "description": "Get scheduled tasks and constraints for the next 7 days.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "get_user_preferences",
            "description": "Get user's working hours, sleep hours, break duration, coding goal, and timezone.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "add_schedule_constraint",
            "description": "Add a blocked schedule constraint such as college hours or a meeting.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "title": {"type": "STRING"},
                    "start_time": {"type": "STRING", "description": "HH:MM in 24h format"},
                    "end_time": {"type": "STRING", "description": "HH:MM in 24h format"},
                    "date_iso": {"type": "STRING", "description": "YYYY-MM-DD"},
                    "weekdays": {"type": "ARRAY", "items": {"type": "INTEGER"}},
                    "constraint_type": {"type": "STRING"},
                },
                "required": ["title", "start_time", "end_time"],
            },
        },
        {
            "name": "find_available_slots",
            "description": "Find conflict-free time slots respecting college hours, breaks, working hours, and deadlines.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "duration_minutes": {"type": "INTEGER"},
                    "deadline_at": {"type": "STRING"},
                    "after_iso": {"type": "STRING"},
                },
                "required": ["duration_minutes"],
            },
        },
        {
            "name": "create_task",
            "description": "Create a new task (without marking it completed).",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "title": {"type": "STRING"},
                    "description": {"type": "STRING"},
                    "priority": {"type": "STRING"},
                    "estimated_duration_minutes": {"type": "INTEGER"},
                    "deadline_at": {"type": "STRING"},
                },
                "required": ["title"],
            },
        },
        {
            "name": "update_task",
            "description": "Update an existing task's title, priority, duration, or deadline.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "task_id": {"type": "STRING"},
                    "title": {"type": "STRING"},
                    "priority": {"type": "STRING"},
                    "estimated_duration_minutes": {"type": "INTEGER"},
                    "deadline_at": {"type": "STRING"},
                },
                "required": ["task_id"],
            },
        },
        {
            "name": "delete_task",
            "description": "Delete a task ONLY when explicitly requested by the user.",
            "parameters": {
                "type": "OBJECT",
                "properties": {"task_id": {"type": "STRING"}},
                "required": ["task_id"],
            },
        },
        {
            "name": "schedule_task",
            "description": "Schedule a task into a valid conflict-free slot and create its reminder.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "task_id": {"type": "STRING"},
                    "start_at_iso": {"type": "STRING"},
                    "duration_minutes": {"type": "INTEGER"},
                    "reason": {"type": "STRING"},
                },
                "required": ["task_id", "start_at_iso", "duration_minutes", "reason"],
            },
        },
        {
            "name": "reschedule_task",
            "description": "Move an incomplete task to a new conflict-free slot and update its reminder.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "task_id": {"type": "STRING"},
                    "new_start_at_iso": {"type": "STRING"},
                    "reason": {"type": "STRING"},
                    "postponement_reason": {"type": "STRING"},
                },
                "required": ["task_id", "new_start_at_iso", "reason"],
            },
        },
        {
            "name": "complete_task",
            "description": "Mark a task completed ONLY when the user explicitly says they completed it.",
            "parameters": {
                "type": "OBJECT",
                "properties": {"task_id": {"type": "STRING"}},
                "required": ["task_id"],
            },
        },
        {
            "name": "set_reminder",
            "description": "Set or update a reminder time for a task.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "task_id": {"type": "STRING"},
                    "reminder_at_iso": {"type": "STRING"},
                },
                "required": ["task_id", "reminder_at_iso"],
            },
        },
        {
            "name": "cancel_reminder",
            "description": "Cancel pending reminders for a task.",
            "parameters": {
                "type": "OBJECT",
                "properties": {"task_id": {"type": "STRING"}},
                "required": ["task_id"],
            },
        },
        {
            "name": "get_workload_summary",
            "description": "Get workload count, total estimated minutes, and urgent deadlines.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "get_next_task",
            "description": "Determine what single task the user should work on right now and why.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "get_task_history",
            "description": "Get recent reminder and task completion history.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "record_leetcode_activity",
            "description": "Log manually tracked LeetCode problem(s) or coding session duration.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "problem_number": {"type": "STRING"},
                    "problem_title": {"type": "STRING"},
                    "difficulty": {"type": "STRING"},
                    "duration_minutes": {"type": "INTEGER"},
                    "topic": {"type": "STRING"},
                    "problems_count": {"type": "INTEGER"},
                    "activity_date": {"type": "STRING"},
                },
            },
        },
        {
            "name": "get_leetcode_streak",
            "description": "Get current coding streak, longest streak, and solved counts.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "get_productivity_summary",
            "description": "Get actual completion rates and postponement patterns.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
    ]


def _build_tool_handlers(
    db: Any, user_id: str, action_log: List[Dict[str, Any]]
) -> Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]:
    prefs = agent_tools.get_user_preferences(db, user_id)
    tz_name = prefs.get("timezone", "Asia/Kolkata")

    def _wrap(name: str, fn: Callable[[Dict[str, Any]], Dict[str, Any]]):
        def _inner(args: Dict[str, Any]) -> Dict[str, Any]:
            res = fn(args)
            action_log.append({"tool": name, "status": "ok"})
            return res

        return _inner

    def _create_task(a: Dict[str, Any]) -> Dict[str, Any]:
        task_id = uuid.uuid4().hex
        now = utc_now()
        dur = int(a.get("estimated_duration_minutes") or prefs.get("preferredTaskDuration", 45))
        prio = str(a.get("priority", "medium")).lower()
        if prio not in ("low", "medium", "high"):
            prio = "medium"
        dl = parse_iso_to_utc(str(a["deadline_at"]), tz_name=tz_name) if a.get("deadline_at") else None
        data = {
            "title": str(a["title"]).strip()[:200],
            "description": str(a.get("description", "")).strip()[:2000],
            "status": "pending",
            "priority": prio,
            "createdAt": now,
            "reminderAt": None,
            "scheduledStartAt": None,
            "scheduledEndAt": None,
            "reminderEnabled": False,
            "recurrenceType": "none",
            "estimatedDurationMinutes": dur,
            "deadlineAt": dl,
            "scheduledByAI": True,
            "postponementCount": 0,
            "escalated": False,
            "streakCount": 0,
            "reminderCount": 0,
            "maxReminders": int(prefs.get("maxRemindersPerTask", 5)),
            "snoozeCount": 0,
            "followUpCount": 0,
            "followUpInterval": 15,
            "completedAt": None,
            "updatedAt": now,
        }
        db.collection("users").document(user_id).collection("tasks").document(task_id).set(data)
        return {"taskId": task_id, "title": data["title"], "estimatedDurationMinutes": dur}

    def _update_task(a: Dict[str, Any]) -> Dict[str, Any]:
        tid = str(a["task_id"])
        ref = db.collection("users").document(user_id).collection("tasks").document(tid)
        if not ref.get().exists:
            raise LookupError("Task not found")
        upd: Dict[str, Any] = {"updatedAt": utc_now()}
        if a.get("title"):
            upd["title"] = str(a["title"]).strip()[:200]
        if a.get("priority") in ("low", "medium", "high"):
            upd["priority"] = a["priority"]
        if a.get("estimated_duration_minutes"):
            upd["estimatedDurationMinutes"] = int(a["estimated_duration_minutes"])
        if a.get("deadline_at"):
            upd["deadlineAt"] = parse_iso_to_utc(str(a["deadline_at"]), tz_name=tz_name)
        ref.set(upd, merge=True)
        return {"status": "updated", "taskId": tid}

    def _delete_task(a: Dict[str, Any]) -> Dict[str, Any]:
        tid = str(a["task_id"])
        ref = db.collection("users").document(user_id).collection("tasks").document(tid)
        if not ref.get().exists:
            raise LookupError("Task not found")
        cancel_pending_reminders_for_task(db, user_id, tid, reason="deleted_by_assistant")
        ref.delete()
        return {"status": "deleted", "taskId": tid}

    def _set_reminder(a: Dict[str, Any]) -> Dict[str, Any]:
        tid = str(a["task_id"])
        ref = db.collection("users").document(user_id).collection("tasks").document(tid)
        if not ref.get().exists:
            raise LookupError("Task not found")
        rem_utc = parse_iso_to_utc(str(a["reminder_at_iso"]), tz_name=tz_name)
        job = schedule_reminder_job(
            db, user_id=user_id, task_id=tid, scheduled_at_utc=rem_utc, cancel_existing=True
        )
        ref.set(
            {"reminderAt": rem_utc, "reminderEnabled": True, "activeReminderId": job["reminderId"]},
            merge=True,
        )
        return {"status": "reminder_set", "reminderId": job["reminderId"], "reminderAt": rem_utc.isoformat()}

    def _cancel_reminder(a: Dict[str, Any]) -> Dict[str, Any]:
        tid = str(a["task_id"])
        cancelled = cancel_pending_reminders_for_task(db, user_id, tid, reason="cancelled_by_assistant")
        db.collection("users").document(user_id).collection("tasks").document(tid).set(
            {"reminderEnabled": False, "activeReminderId": None}, merge=True
        )
        return {"status": "cancelled", "cancelledCount": cancelled}

    return {
        "get_tasks": _wrap(
            "get_tasks",
            lambda _a: {
                "pending": agent_tools.get_pending_tasks(db, user_id),
                "completed": agent_tools.get_completed_tasks(db, user_id, limit=10),
            },
        ),
        "get_today_schedule": _wrap(
            "get_today_schedule",
            lambda _a: {
                "schedule": agent_tools.get_user_schedule(db, user_id, days=1),
                "constraints": agent_tools.get_schedule_constraints(db, user_id),
            },
        ),
        "get_week_schedule": _wrap(
            "get_week_schedule",
            lambda _a: {
                "schedule": agent_tools.get_user_schedule(db, user_id, days=7),
                "constraints": agent_tools.get_schedule_constraints(db, user_id),
            },
        ),
        "get_user_preferences": _wrap(
            "get_user_preferences", lambda _a: agent_tools.get_user_preferences(db, user_id)
        ),
        "add_schedule_constraint": _wrap(
            "add_schedule_constraint",
            lambda a: agent_tools.add_schedule_constraint(
                db,
                user_id=user_id,
                title=str(a["title"]),
                start_time=str(a["start_time"]),
                end_time=str(a["end_time"]),
                date_iso=a.get("date_iso"),
                weekdays=a.get("weekdays"),
                constraint_type=str(a.get("constraint_type", "college")),
            ),
        ),
        "find_available_slots": _wrap(
            "find_available_slots",
            lambda a: agent_tools.find_available_slots(
                db,
                user_id,
                duration_minutes=int(a.get("duration_minutes", 30)),
                deadline_at=a.get("deadline_at"),
                after_utc=parse_iso_to_utc(str(a["after_iso"]), tz_name=tz_name)
                if a.get("after_iso")
                else None,
            ),
        ),
        "create_task": _wrap("create_task", _create_task),
        "update_task": _wrap("update_task", _update_task),
        "delete_task": _wrap("delete_task", _delete_task),
        "schedule_task": _wrap(
            "schedule_task",
            lambda a: agent_tools.schedule_task(
                db,
                user_id=user_id,
                task_id=str(a["task_id"]),
                start_at_iso=str(a["start_at_iso"]),
                duration_minutes=int(a.get("duration_minutes", 30)),
                reason=str(a.get("reason", "Scheduled by TaskFlow Assistant")),
                scheduled_by_ai=True,
                used_llm=True,
            ),
        ),
        "reschedule_task": _wrap(
            "reschedule_task",
            lambda a: agent_tools.reschedule_task(
                db,
                user_id=user_id,
                task_id=str(a["task_id"]),
                new_start_at_iso=str(a["new_start_at_iso"]),
                reason=str(a.get("reason", "Rescheduled by TaskFlow Assistant")),
                postponement_reason=a.get("postponement_reason"),
                used_llm=True,
            ),
        ),
        "complete_task": _wrap(
            "complete_task",
            lambda a: agent_tools.complete_task(db, user_id=user_id, task_id=str(a["task_id"])),
        ),
        "set_reminder": _wrap("set_reminder", _set_reminder),
        "cancel_reminder": _wrap("cancel_reminder", _cancel_reminder),
        "get_workload_summary": _wrap(
            "get_workload_summary", lambda _a: agent_tools.analyze_workload(db, user_id)
        ),
        "get_next_task": _wrap(
            "get_next_task",
            lambda _a: agent_tools.get_next_task(db, user_id) or {"message": "No pending tasks."},
        ),
        "get_task_history": _wrap(
            "get_task_history", lambda _a: {"history": agent_tools.get_task_history(db, user_id)}
        ),
        "record_leetcode_activity": _wrap(
            "record_leetcode_activity",
            lambda a: leetcode_service.record_leetcode_activity(
                db,
                user_id=user_id,
                problem_number=a.get("problem_number"),
                problem_title=a.get("problem_title"),
                difficulty=a.get("difficulty"),
                duration_minutes=a.get("duration_minutes"),
                topic=a.get("topic"),
                problems_count=int(a.get("problems_count", 1)),
                activity_date=a.get("activity_date"),
                tz_name=tz_name,
            ),
        ),
        "get_leetcode_streak": _wrap(
            "get_leetcode_streak",
            lambda _a: leetcode_service.get_leetcode_summary(db, user_id, tz_name=tz_name),
        ),
        "get_productivity_summary": _wrap(
            "get_productivity_summary",
            lambda _a: agent_tools.get_user_productivity_patterns(db, user_id),
        ),
    }


def _fallback_assistant_reply(
    db: Any, user_id: str, message: str, tz_name: str, error_reason: Optional[str] = None
) -> tuple[str, List[Dict[str, Any]]]:
    """Graceful deterministic fallback when Gemini API is unavailable."""
    lower = message.lower()
    actions: List[Dict[str, Any]] = []

    if "next" in lower or "work on" in lower:
        nxt = agent_tools.get_next_task(db, user_id)
        actions.append({"tool": "get_next_task", "status": "ok"})
        if not nxt:
            return "You have no pending tasks right now.", actions
        return (
            f"Your next recommended task is **{nxt['title']}** ({nxt['estimatedDurationMinutes']} min, "
            f"priority: {nxt['priority']}). {nxt['selectionReason']}",
            actions,
        )

    if "leetcode" in lower or "problem" in lower:
        m = re.search(r"(\d+)\s*(?:leetcode|problem|question)", lower)
        count = int(m.group(1)) if m else 1
        res = leetcode_service.record_leetcode_activity(
            db, user_id=user_id, problems_count=count, tz_name=tz_name
        )
        actions.append({"tool": "record_leetcode_activity", "status": "ok"})
        s = res["summary"]
        return (
            f"Logged {count} problem(s). Current streak: {s['currentStreak']} day(s), "
            f"solved today: {s['solvedToday']}.",
            actions,
        )

    detail = f" ({error_reason})" if error_reason else ""
    return (
        f"AI assistant is temporarily unavailable{detail}. "
        "You can still use the task form, timeline controls, and manual LeetCode logger directly.",
        actions,
    )


def handle_assistant_chat(
    db: Any,
    *,
    user_id: str,
    message: str,
    client_message_id: Optional[str] = None,
    provider: Optional[GeminiProvider] = None,
) -> Dict[str, Any]:
    """Process a natural-language user message through the Gemini tool-calling assistant."""
    # Idempotency check to prevent duplicate task creation on network retry
    if client_message_id:
        for existing in _messages_col(db, user_id).where("clientMessageId", "==", client_message_id).stream():
            d = existing.to_dict() or {}
            if d.get("role") == "assistant":
                return {
                    "reply": d.get("text", ""),
                    "actions": d.get("actions", []),
                    "deduplicated": True,
                }

    prefs = agent_tools.get_user_preferences(db, user_id)
    tz_name = prefs.get("timezone", "Asia/Kolkata")
    now_local = utc_now().astimezone(get_tz(tz_name))

    _save_message(db, user_id=user_id, role="user", text=message, client_message_id=client_message_id)

    recent_history = get_chat_history(db, user_id, limit=8)
    history_text = "\n".join(
        f"{m['role']}: {m['text']}" for m in recent_history[:-1]
    )

    action_log: List[Dict[str, Any]] = []
    llm = provider or GeminiProvider()
    reply_text = ""
    used_llm = False
    llm_error: Optional[str] = None

    if llm.is_configured():
        handlers = _build_tool_handlers(db, user_id, action_log)
        prompt = (
            f"Current local date/time ({tz_name}): {now_local.strftime('%Y-%m-%d %H:%M %A')}\n"
            f"Recent conversation:\n{history_text or 'None'}\n\n"
            f"User message: {message}"
        )
        try:
            loop_res = _run_bounded_loop(
                provider=llm,
                system_prompt=_ASSISTANT_SYSTEM_PROMPT,
                initial_user_message=prompt,
                declarations=_assistant_tool_declarations(),
                tool_handlers=handlers,
                max_steps=8,
            )
            reply_text = loop_res.get("text") or "Done. I've updated your tasks and schedule."
            used_llm = True
        except LLMUnavailableError as exc:
            llm_error = str(exc).split("?key=")[0][:180]
            logger.warning("Gemini assistant unavailable, using fallback: %s", llm_error)
    else:
        llm_error = "GEMINI_API_KEY is not set on the backend"

    if not used_llm:
        reply_text, fb_actions = _fallback_assistant_reply(
            db, user_id, message, tz_name, error_reason=llm_error
        )
        action_log.extend(fb_actions)

    saved = _save_message(
        db,
        user_id=user_id,
        role="assistant",
        text=reply_text,
        actions=action_log,
        client_message_id=client_message_id,
    )

    return {
        "messageId": saved["messageId"],
        "reply": reply_text,
        "actions": action_log,
        "usedLlm": used_llm,
    }
