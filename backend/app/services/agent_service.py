"""Level 2 AI Agent: bounded tool-calling loop with deterministic fallback."""

import logging
from datetime import timedelta
from typing import Any, Callable, Dict, List, Optional

from ..config import get_settings
from ..timezone_utils import get_tz, to_utc_datetime, utc_now
from . import agent_tools
from .llm_provider import GeminiProvider, LLMUnavailableError

logger = logging.getLogger(__name__)


_SCHEDULE_SYSTEM_PROMPT = """You are TaskFlow's Level 2 AI Scheduling Agent.
Your job is to schedule a user's task into an optimal, conflict-free time slot.
Rules:
- Always inspect available slots using `find_available_slots` before scheduling.
- Never overlap existing scheduled tasks.
- Never schedule in the past or beyond the task's deadline.
- Respect user working hours and quiet hours.
- Never mark a task as completed.
- When you have chosen a valid slot, call `schedule_task` with the exact `startAtUtc` from `find_available_slots` and a concise 1-sentence reason.
- If no valid slot exists before the deadline, do NOT invent a slot; explain concisely why and ask the user what to adjust.
"""

_RESCHEDULE_SYSTEM_PROMPT = """You are TaskFlow's Level 2 AI Accountability & Rescheduling Agent.
A user did not complete a scheduled task. Understand their postponement reason, check their schedule and available slots, and autonomously reschedule the task.
Rules:
- Call `find_available_slots` first to get conflict-free slots before the deadline.
- Respect working hours, quiet hours, and deadlines.
- Never mark a task as completed.
- Call `reschedule_task` with a valid `startAtUtc` and a clear, encouraging 1-2 sentence explanation referencing their schedule and deadline.
- If the task has been postponed repeatedly (escalated), acknowledge the pattern concisely and encourage breaking it down or committing to the new slot.
- If no slot exists before the deadline, do NOT invent one; explain why and ask the user.
"""


def _tool_declarations_schedule() -> List[Dict[str, Any]]:
    return [
        {
            "name": "get_pending_tasks",
            "description": "Get all pending tasks for the user.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "analyze_workload",
            "description": "Analyze pending task count, total minutes, and urgent deadlines.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "find_available_slots",
            "description": "Find conflict-free time slots within working hours and before deadline.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "duration_minutes": {"type": "INTEGER"},
                    "deadline_at": {"type": "STRING"},
                },
                "required": ["duration_minutes"],
            },
        },
        {
            "name": "get_user_productivity_patterns",
            "description": "Get user's actual completion and postponement history.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "schedule_task",
            "description": "Persist the validated schedule and reminder job for the task.",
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
    ]


def _tool_declarations_reschedule() -> List[Dict[str, Any]]:
    return [
        {
            "name": "analyze_workload",
            "description": "Analyze pending task count, total minutes, and urgent deadlines.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "find_available_slots",
            "description": "Find conflict-free time slots within working hours and before deadline.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "duration_minutes": {"type": "INTEGER"},
                    "deadline_at": {"type": "STRING"},
                },
                "required": ["duration_minutes"],
            },
        },
        {
            "name": "get_user_productivity_patterns",
            "description": "Get user's actual completion and postponement history.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "reschedule_task",
            "description": "Save the new conflict-free reminder schedule for the incomplete task.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "task_id": {"type": "STRING"},
                    "new_start_at_iso": {"type": "STRING"},
                    "reason": {"type": "STRING"},
                },
                "required": ["task_id", "new_start_at_iso", "reason"],
            },
        },
    ]


def _run_bounded_loop(
    *,
    provider: GeminiProvider,
    system_prompt: str,
    initial_user_message: str,
    declarations: List[Dict[str, Any]],
    tool_handlers: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]],
    max_steps: int,
) -> Dict[str, Any]:
    """Run a bounded tool-calling conversation with Gemini."""
    contents: List[Dict[str, Any]] = [
        {"role": "user", "parts": [{"text": initial_user_message}]}
    ]
    executed_actions: Dict[str, Any] = {}
    final_text = ""

    for _ in range(max_steps):
        model_msg = provider.generate_with_tools(
            system_prompt=system_prompt,
            contents=contents,
            function_declarations=declarations,
        )
        parts = model_msg.get("parts") or []
        contents.append({"role": "model", "parts": parts})

        fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
        text_parts = [p["text"] for p in parts if "text" in p]
        if text_parts:
            final_text = " ".join(text_parts).strip()

        if not fn_calls:
            break

        fn_responses: List[Dict[str, Any]] = []
        for call in fn_calls:
            name = call.get("name", "")
            args = call.get("args") or {}
            handler = tool_handlers.get(name)
            if not handler:
                result = {"error": f"Tool '{name}' is not allowed."}
            else:
                try:
                    result = handler(args)
                    executed_actions[name] = result
                except Exception as exc:
                    result = {"error": str(exc)}

            fn_responses.append(
                {
                    "functionResponse": {
                        "name": name,
                        "response": {"result": result},
                    }
                }
            )

        contents.append({"role": "user", "parts": fn_responses})

    return {"executed": executed_actions, "text": final_text}


def agent_schedule_new_task(
    db: Any,
    *,
    user_id: str,
    task_id: str,
    provider: Optional[GeminiProvider] = None,
) -> Dict[str, Any]:
    """Autonomously schedule a task using Gemini (with deterministic fallback)."""
    settings = get_settings()
    prefs = agent_tools.get_user_preferences(db, user_id)
    if not prefs.get("aiSchedulingEnabled", True):
        return {"status": "skipped", "reason": "AI scheduling is disabled in user settings."}

    snap = db.collection("users").document(user_id).collection("tasks").document(task_id).get()
    if not snap.exists:
        raise LookupError("Task not found")
    task = snap.to_dict() or {}
    duration = int(task.get("estimatedDurationMinutes", 30))
    deadline_iso = (
        task["deadlineAt"].isoformat()
        if hasattr(task.get("deadlineAt"), "isoformat")
        else task.get("deadlineAt")
    )

    llm = provider or GeminiProvider()
    if llm.is_configured():
        handlers = {
            "get_pending_tasks": lambda _a: {"tasks": agent_tools.get_pending_tasks(db, user_id)},
            "analyze_workload": lambda _a: agent_tools.analyze_workload(db, user_id),
            "find_available_slots": lambda a: agent_tools.find_available_slots(
                db,
                user_id,
                duration_minutes=int(a.get("duration_minutes", duration)),
                deadline_at=a.get("deadline_at") or deadline_iso,
                exclude_task_id=task_id,
            ),
            "get_user_productivity_patterns": lambda _a: agent_tools.get_user_productivity_patterns(
                db, user_id
            ),
            "schedule_task": lambda a: agent_tools.schedule_task(
                db,
                user_id=user_id,
                task_id=task_id,
                start_at_iso=str(a["start_at_iso"]),
                duration_minutes=int(a.get("duration_minutes", duration)),
                reason=str(a.get("reason", "Scheduled by Gemini AI Agent")),
                scheduled_by_ai=True,
                used_llm=True,
            ),
        }
        prompt = (
            f"Schedule task '{task.get('title')}' (taskId={task_id}).\n"
            f"Description: {task.get('description') or 'None'}\n"
            f"Priority: {task.get('priority', 'medium')}\n"
            f"Estimated duration: {duration} minutes\n"
            f"Deadline: {deadline_iso or 'None'}\n"
            f"Current UTC time: {utc_now().isoformat()}\n"
            f"User timezone: {prefs.get('timezone', 'Asia/Kolkata')}, "
            f"working hours: {prefs.get('workStartHour', 9)}:00-{prefs.get('workEndHour', 21)}:00."
        )
        try:
            loop_res = _run_bounded_loop(
                provider=llm,
                system_prompt=_SCHEDULE_SYSTEM_PROMPT,
                initial_user_message=prompt,
                declarations=_tool_declarations_schedule(),
                tool_handlers=handlers,
                max_steps=settings.agent_max_tool_steps,
            )
            scheduled = loop_res["executed"].get("schedule_task")
            if scheduled and scheduled.get("status") == "scheduled":
                return {**scheduled, "usedLlm": True}
            # If LLM explicitly found no slot and explained why
            slots_res = loop_res["executed"].get("find_available_slots")
            if slots_res and not slots_res.get("slots"):
                return {
                    "status": "needs_user_input",
                    "taskId": task_id,
                    "reason": loop_res["text"] or "No conflict-free slot found before your deadline.",
                }
        except LLMUnavailableError as exc:
            logger.warning("Gemini unavailable during scheduling, using fallback: %s", exc)

    # Deterministic fallback scheduler
    slots_info = agent_tools.find_available_slots(
        db,
        user_id,
        duration_minutes=duration,
        deadline_at=deadline_iso,
        exclude_task_id=task_id,
    )
    slots = slots_info.get("slots") or []
    if not slots:
        # If deadline is in the future (> 2 min away) but shorter than full duration,
        # still schedule an urgent reminder before the deadline so the user is notified.
        dl_utc = to_utc_datetime(deadline_iso) if deadline_iso else None
        now = utc_now()
        if dl_utc and dl_utc > now + timedelta(minutes=2):
            urgent_start = max(now + timedelta(minutes=1), dl_utc - timedelta(minutes=5))
            urgent_reason = (
                f"Deadline is soon ({dl_utc.astimezone(get_tz(prefs.get('timezone', 'Asia/Kolkata'))).strftime('%I:%M %p')}) — "
                "scheduled an urgent reminder before your deadline."
            )
            res = agent_tools.schedule_task(
                db,
                user_id=user_id,
                task_id=task_id,
                start_at_iso=urgent_start.isoformat(),
                duration_minutes=min(duration, max(5, int((dl_utc - urgent_start).total_seconds() // 60))),
                reason=urgent_reason,
                scheduled_by_ai=True,
                used_llm=False,
            )
            return {**res, "usedLlm": False}

        reason = slots_info.get("reason") or "No available conflict-free slot found before deadline."
        agent_tools.record_agent_decision(
            db,
            user_id=user_id,
            task_id=task_id,
            action="needs_user_input",
            reason=reason,
            used_llm=False,
        )
        return {"status": "needs_user_input", "taskId": task_id, "reason": reason}

    chosen = slots[0]
    fallback_reason = (
        f"Scheduled for {chosen['localDisplay']} — your earliest conflict-free slot "
        f"within working hours ({prefs.get('workStartHour', 9)}:00–{prefs.get('workEndHour', 21)}:00)."
    )
    res = agent_tools.schedule_task(
        db,
        user_id=user_id,
        task_id=task_id,
        start_at_iso=chosen["startAtUtc"],
        duration_minutes=duration,
        reason=fallback_reason,
        scheduled_by_ai=True,
        used_llm=False,
    )
    return {**res, "usedLlm": False}


def agent_handle_not_done(
    db: Any,
    *,
    user_id: str,
    reminder_id: str,
    postponement_reason: Optional[str] = None,
    device_id: Optional[str] = None,
    provider: Optional[GeminiProvider] = None,
) -> Dict[str, Any]:
    """Autonomously reschedule an incomplete task when user selects Not Done."""
    settings = get_settings()
    job_snap = db.collection("reminderJobs").document(reminder_id).get()
    if not job_snap.exists:
        raise LookupError("Reminder not found")
    job = job_snap.to_dict() or {}
    if job.get("userId") != user_id:
        raise PermissionError("You do not have permission to access this reminder")

    task_id = job["taskId"]
    task_snap = db.collection("users").document(user_id).collection("tasks").document(task_id).get()
    if not task_snap.exists:
        raise LookupError("Associated task was deleted")
    task = task_snap.to_dict() or {}
    if task.get("status") == "completed":
        raise ValueError("Task is already completed and cannot be rescheduled.")

    prefs = agent_tools.get_user_preferences(db, user_id)
    duration = int(task.get("estimatedDurationMinutes", 30))
    deadline_iso = (
        task["deadlineAt"].isoformat()
        if hasattr(task.get("deadlineAt"), "isoformat")
        else task.get("deadlineAt")
    )
    postponements_so_far = int(task.get("postponementCount", 0))
    max_postponements = int(prefs.get("maxPostponements", 3))
    after_utc = utc_now() + timedelta(minutes=int(prefs.get("reminderFrequencyMinutes", 30)))

    llm = provider or GeminiProvider()
    if llm.is_configured() and prefs.get("aiReschedulingEnabled", True):
        handlers = {
            "analyze_workload": lambda _a: agent_tools.analyze_workload(db, user_id),
            "find_available_slots": lambda a: agent_tools.find_available_slots(
                db,
                user_id,
                duration_minutes=int(a.get("duration_minutes", duration)),
                deadline_at=a.get("deadline_at") or deadline_iso,
                after_utc=after_utc,
                exclude_task_id=task_id,
            ),
            "get_user_productivity_patterns": lambda _a: agent_tools.get_user_productivity_patterns(
                db, user_id
            ),
            "reschedule_task": lambda a: agent_tools.reschedule_task(
                db,
                user_id=user_id,
                task_id=task_id,
                new_start_at_iso=str(a["new_start_at_iso"]),
                reason=str(a.get("reason", "Rescheduled by Gemini AI Agent")),
                postponement_reason=postponement_reason,
                reminder_id=reminder_id,
                device_id=device_id,
                used_llm=True,
            ),
        }
        prompt = (
            f"Task '{task.get('title')}' (taskId={task_id}) was NOT completed.\n"
            f"User's reason: {postponement_reason or 'Not specified'}\n"
            f"Estimated duration: {duration} minutes\n"
            f"Deadline: {deadline_iso or 'None'}\n"
            f"Previous postponements: {postponements_so_far} (limit: {max_postponements})\n"
            f"Current UTC time: {utc_now().isoformat()}\n"
            f"User timezone: {prefs.get('timezone', 'Asia/Kolkata')}."
        )
        try:
            loop_res = _run_bounded_loop(
                provider=llm,
                system_prompt=_RESCHEDULE_SYSTEM_PROMPT,
                initial_user_message=prompt,
                declarations=_tool_declarations_reschedule(),
                tool_handlers=handlers,
                max_steps=settings.agent_max_tool_steps,
            )
            resched = loop_res["executed"].get("reschedule_task")
            if resched and resched.get("status") == "rescheduled":
                return {**resched, "usedLlm": True}
            slots_res = loop_res["executed"].get("find_available_slots")
            if slots_res and not slots_res.get("slots"):
                return {
                    "status": "needs_user_input",
                    "taskId": task_id,
                    "escalated": postponements_so_far + 1 >= max_postponements,
                    "aiExplanation": loop_res["text"]
                    or "No available slot remains before your deadline. Please adjust the deadline or complete it manually.",
                }
        except LLMUnavailableError as exc:
            logger.warning("Gemini unavailable during rescheduling, using fallback: %s", exc)

    # Deterministic fallback rescheduler
    slots_info = agent_tools.find_available_slots(
        db,
        user_id,
        duration_minutes=duration,
        deadline_at=deadline_iso,
        after_utc=after_utc,
        exclude_task_id=task_id,
    )
    slots = slots_info.get("slots") or []
    if not slots:
        return {
            "status": "needs_user_input",
            "taskId": task_id,
            "escalated": postponements_so_far + 1 >= max_postponements,
            "aiExplanation": slots_info.get("reason")
            or "No conflict-free slot remains before the deadline. Please pick a custom time.",
        }

    chosen = slots[0]
    tz = get_tz(prefs.get("timezone", "Asia/Kolkata"))
    deadline_note = ""
    if deadline_iso:
        dl_dt = to_utc_datetime(deadline_iso)
        if dl_dt:
            deadline_note = f" Your deadline is {dl_dt.astimezone(tz).strftime('%a %d %b, %I:%M %p %Z')}."

    escalation_note = ""
    if postponements_so_far + 1 >= max_postponements:
        escalation_note = (
            f" Note: this task has been postponed {postponements_so_far + 1} times — "
            "consider breaking it into smaller steps."
        )

    reason_text = (
        f"I've moved '{task.get('title')}' to {chosen['localDisplay']} because you have an "
        f"available {duration}-minute slot then.{deadline_note}{escalation_note}"
    )

    res = agent_tools.reschedule_task(
        db,
        user_id=user_id,
        task_id=task_id,
        new_start_at_iso=chosen["startAtUtc"],
        reason=reason_text,
        postponement_reason=postponement_reason,
        reminder_id=reminder_id,
        device_id=device_id,
        used_llm=False,
    )
    return {**res, "usedLlm": False}
