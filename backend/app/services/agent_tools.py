"""Validated, user-scoped backend tools for the TaskFlow Level 2 AI Agent.

The LLM never accesses Firestore directly. Every tool enforces user ownership,
conflict detection, working-hours bounds, and deadline constraints.
"""

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from ..config import get_settings
from ..timezone_utils import get_tz, parse_iso_to_utc, to_utc_datetime, utc_now
from .reminder_service import (
    complete_task_cycle,
    record_reminder_history,
    schedule_reminder_job,
    snooze_reminder as _snooze_reminder_impl,
)


DEFAULT_AGENT_PREFERENCES: Dict[str, Any] = {
    "aiSchedulingEnabled": True,
    "aiReschedulingEnabled": True,
    "workStartHour": 7,
    "workEndHour": 22,
    "quietStartHour": 23,
    "quietEndHour": 7,
    "sleepStartHour": 23,
    "sleepEndHour": 7,
    "breakMinutes": 10,
    "preferredTaskDuration": 45,
    "dailyCodingGoal": 2,
    "maxPostponements": 3,
    "reminderFrequencyMinutes": 30,
    "maxRemindersPerTask": 5,
    "preferredSnoozeMinutes": [5, 15, 30, 60],
    "timezone": "Asia/Kolkata",
}


def _constraints_col(db: Any, user_id: str) -> Any:
    return db.collection("users").document(user_id).collection("scheduleConstraints")


def _tasks_col(db: Any, user_id: str) -> Any:
    return db.collection("users").document(user_id).collection("tasks")


def _prefs_ref(db: Any, user_id: str) -> Any:
    return db.collection("users").document(user_id).collection("settings").document("agent")


def _decisions_col(db: Any, user_id: str) -> Any:
    return db.collection("users").document(user_id).collection("agentDecisions")


def _iso(dt: Any) -> Optional[str]:
    if dt is None:
        return None
    return dt.isoformat() if hasattr(dt, "isoformat") else str(dt)


def record_agent_decision(
    db: Any,
    *,
    user_id: str,
    task_id: str,
    action: str,
    reason: str,
    scheduled_at_utc: Optional[datetime] = None,
    postponement_reason: Optional[str] = None,
    escalated: bool = False,
    used_llm: bool = False,
) -> Dict[str, Any]:
    """Persist an AI agent scheduling/rescheduling decision in `agentDecisions`."""
    decision_id = uuid.uuid4().hex
    now = utc_now()
    doc = {
        "decisionId": decision_id,
        "taskId": task_id,
        "action": action,
        "reason": reason,
        "scheduledAt": scheduled_at_utc,
        "postponementReason": postponement_reason,
        "escalated": escalated,
        "usedLlm": used_llm,
        "createdAt": now,
    }
    _decisions_col(db, user_id).document(decision_id).set(doc)
    return {**doc, "scheduledAt": _iso(scheduled_at_utc), "createdAt": _iso(now)}


def get_user_preferences(db: Any, user_id: str) -> Dict[str, Any]:
    """Return user's agent scheduling preferences merged with sensible defaults."""
    snap = _prefs_ref(db, user_id).get()
    stored = snap.to_dict() if snap.exists else {}
    return {**DEFAULT_AGENT_PREFERENCES, **(stored or {})}


def update_user_preferences(db: Any, user_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
    """Update user's agent scheduling preferences in Firestore."""
    clean = {k: v for k, v in updates.items() if v is not None and k in DEFAULT_AGENT_PREFERENCES}
    clean["updatedAt"] = utc_now()
    _prefs_ref(db, user_id).set(clean, merge=True)
    return get_user_preferences(db, user_id)


def get_pending_tasks(db: Any, user_id: str) -> List[Dict[str, Any]]:
    """Return all pending tasks for the authenticated user."""
    docs = _tasks_col(db, user_id).stream()
    items: List[Dict[str, Any]] = []
    for doc in docs:
        data = doc.to_dict() or {}
        if data.get("status") != "completed":
            items.append(
                {
                    "taskId": doc.id,
                    "title": data.get("title", ""),
                    "priority": data.get("priority", "medium"),
                    "estimatedDurationMinutes": int(data.get("estimatedDurationMinutes", 30)),
                    "deadlineAt": _iso(data.get("deadlineAt")),
                    "scheduledStartAt": _iso(data.get("scheduledStartAt") or data.get("reminderAt")),
                    "scheduledEndAt": _iso(data.get("scheduledEndAt")),
                    "recurrenceType": data.get("recurrenceType", "none"),
                    "postponementCount": int(data.get("postponementCount", 0)),
                    "scheduledByAI": bool(data.get("scheduledByAI", False)),
                }
            )
    return items


def get_completed_tasks(db: Any, user_id: str, limit: int = 20) -> List[Dict[str, Any]]:
    """Return recently completed tasks for the authenticated user."""
    docs = _tasks_col(db, user_id).stream()
    items: List[Dict[str, Any]] = []
    for doc in docs:
        data = doc.to_dict() or {}
        if data.get("status") == "completed":
            items.append(
                {
                    "taskId": doc.id,
                    "title": data.get("title", ""),
                    "priority": data.get("priority", "medium"),
                    "completedAt": _iso(data.get("completedAt")),
                    "postponementCount": int(data.get("postponementCount", 0)),
                }
            )
    return items[:limit]


def get_schedule_constraints(db: Any, user_id: str) -> List[Dict[str, Any]]:
    """Return all schedule constraints (college hours, classes, blocked events)."""
    items: List[Dict[str, Any]] = []
    for doc in _constraints_col(db, user_id).stream():
        d = doc.to_dict() or {}
        d["constraintId"] = doc.id
        items.append({k: _iso(v) for k, v in d.items()})
    return items


def add_schedule_constraint(
    db: Any,
    *,
    user_id: str,
    title: str,
    start_time: str,
    end_time: str,
    date_iso: Optional[str] = None,
    weekdays: Optional[List[int]] = None,
    constraint_type: str = "college",
) -> Dict[str, Any]:
    """Store a blocked time constraint (e.g. college from 9 AM to 4 PM)."""
    from ..timezone_utils import parse_hhmm

    sh, sm = parse_hhmm(start_time)
    eh, em = parse_hhmm(end_time)
    if (eh, em) <= (sh, sm):
        raise ValueError("end_time must be after start_time")

    constraint_id = uuid.uuid4().hex
    now = utc_now()
    clean_days = sorted({int(d) for d in (weekdays or []) if 0 <= int(d) <= 6})
    doc = {
        "constraintId": constraint_id,
        "title": title.strip(),
        "startTime": f"{sh:02d}:{sm:02d}",
        "endTime": f"{eh:02d}:{em:02d}",
        "date": date_iso,
        "weekdays": clean_days,
        "constraintType": constraint_type,
        "createdAt": now,
    }
    _constraints_col(db, user_id).document(constraint_id).set(doc)
    return {**doc, "createdAt": now.isoformat()}


def delete_schedule_constraint(db: Any, user_id: str, constraint_id: str) -> Dict[str, Any]:
    ref = _constraints_col(db, user_id).document(constraint_id)
    if not ref.get().exists:
        raise LookupError("Schedule constraint not found")
    ref.delete()
    return {"status": "deleted", "constraintId": constraint_id}


def _constraint_intervals_for_horizon(
    db: Any, user_id: str, tz_name: str, days: int = 7
) -> List[Tuple[datetime, datetime, str]]:
    """Expand date-specific and recurring weekday constraints into UTC intervals."""
    from datetime import date as _date
    from ..timezone_utils import parse_hhmm

    tz = get_tz(tz_name)
    now_local = utc_now().astimezone(tz)
    constraints = get_schedule_constraints(db, user_id)
    out: List[Tuple[datetime, datetime, str]] = []

    for c in constraints:
        sh, sm = parse_hhmm(c["startTime"])
        eh, em = parse_hhmm(c["endTime"])
        cid = f"constraint:{c['constraintId']}"
        if c.get("date"):
            try:
                d = _date.fromisoformat(str(c["date"]))
                start_loc = datetime(d.year, d.month, d.day, sh, sm, tzinfo=tz)
                end_loc = datetime(d.year, d.month, d.day, eh, em, tzinfo=tz)
                out.append((start_loc.astimezone(timezone.utc), end_loc.astimezone(timezone.utc), cid))
            except Exception:
                continue
        elif c.get("weekdays"):
            wset = set(c["weekdays"])
            for offset in range(days + 1):
                day_dt = (now_local + timedelta(days=offset)).date()
                if day_dt.weekday() in wset:
                    start_loc = datetime(day_dt.year, day_dt.month, day_dt.day, sh, sm, tzinfo=tz)
                    end_loc = datetime(day_dt.year, day_dt.month, day_dt.day, eh, em, tzinfo=tz)
                    out.append((start_loc.astimezone(timezone.utc), end_loc.astimezone(timezone.utc), cid))
    return out


def _occupied_intervals(
    db: Any, user_id: str, exclude_task_id: Optional[str] = None, include_constraints: bool = True
) -> List[Tuple[datetime, datetime, str]]:
    """Return (start_utc, end_utc, source_id) for pending scheduled tasks & constraints."""
    intervals: List[Tuple[datetime, datetime, str]] = []
    for doc in _tasks_col(db, user_id).stream():
        if exclude_task_id and doc.id == exclude_task_id:
            continue
        data = doc.to_dict() or {}
        if data.get("status") == "completed":
            continue
        start = to_utc_datetime(data.get("scheduledStartAt") or data.get("reminderAt"))
        if not start:
            continue
        dur = int(data.get("estimatedDurationMinutes", 30))
        end = to_utc_datetime(data.get("scheduledEndAt")) or (start + timedelta(minutes=dur))
        intervals.append((start, end, doc.id))

    if include_constraints:
        prefs = get_user_preferences(db, user_id)
        intervals.extend(
            _constraint_intervals_for_horizon(db, user_id, prefs.get("timezone", "Asia/Kolkata"))
        )
    return intervals


def get_user_schedule(db: Any, user_id: str, days: int = 3) -> Dict[str, Any]:
    """Return scheduled time blocks over the next `days` days."""
    now = utc_now()
    horizon = now + timedelta(days=days)
    blocks = []
    for start, end, task_id in _occupied_intervals(db, user_id):
        if end >= now and start <= horizon:
            blocks.append(
                {
                    "taskId": task_id,
                    "startAt": start.isoformat(),
                    "endAt": end.isoformat(),
                }
            )
    blocks.sort(key=lambda b: b["startAt"])
    return {"blocks": blocks, "count": len(blocks)}


def analyze_workload(db: Any, user_id: str) -> Dict[str, Any]:
    """Summarize pending tasks, total planned minutes, and urgent deadlines."""
    pending = get_pending_tasks(db, user_id)
    now = utc_now()
    total_minutes = sum(t["estimatedDurationMinutes"] for t in pending)
    urgent = []
    for t in pending:
        dl = to_utc_datetime(t.get("deadlineAt"))
        if dl and dl <= now + timedelta(hours=24):
            urgent.append({"taskId": t["taskId"], "title": t["title"], "deadlineAt": t["deadlineAt"]})
    return {
        "pendingCount": len(pending),
        "totalEstimatedMinutes": total_minutes,
        "urgentWithin24h": urgent,
    }


def _in_working_hours(local_dt: datetime, duration_minutes: int, prefs: Dict[str, Any]) -> bool:
    start_h = int(prefs.get("workStartHour", 9))
    end_h = int(prefs.get("workEndHour", 21))
    quiet_start = int(prefs.get("quietStartHour", 22))
    quiet_end = int(prefs.get("quietEndHour", 7))

    end_local = local_dt + timedelta(minutes=duration_minutes)
    if local_dt.date() != end_local.date() and end_local.hour > 0:
        return False
    if local_dt.hour < start_h:
        return False
    if end_local.hour > end_h or (end_local.hour == end_h and end_local.minute > 0):
        return False
    # Check quiet hours if quiet_start > quiet_end (overnight, e.g. 22..7)
    if quiet_start > quiet_end:
        if local_dt.hour >= quiet_start or local_dt.hour < quiet_end:
            return False
    return True


def _has_conflict(
    start_utc: datetime,
    duration_minutes: int,
    intervals: List[Tuple[datetime, datetime, str]],
) -> Optional[str]:
    end_utc = start_utc + timedelta(minutes=duration_minutes)
    for ex_start, ex_end, task_id in intervals:
        if start_utc < ex_end and end_utc > ex_start:
            return task_id
    return None


def find_available_slots(
    db: Any,
    user_id: str,
    *,
    duration_minutes: int = 30,
    deadline_at: Optional[str] = None,
    after_utc: Optional[datetime] = None,
    exclude_task_id: Optional[str] = None,
    max_slots: int = 6,
) -> Dict[str, Any]:
    """Find non-overlapping time slots within working hours and before deadline."""
    prefs = get_user_preferences(db, user_id)
    tz = get_tz(prefs.get("timezone", "Asia/Kolkata"))
    now = utc_now()
    base = max(now + timedelta(minutes=5), after_utc or now)
    deadline_utc = to_utc_datetime(deadline_at) if deadline_at else None

    if deadline_utc and deadline_utc <= base + timedelta(minutes=duration_minutes):
        return {
            "slots": [],
            "reason": "Deadline is too close or already passed to fit the requested duration.",
        }

    intervals = _occupied_intervals(db, user_id, exclude_task_id=exclude_task_id)

    # Round cursor up to next 15-minute boundary in local timezone
    cursor_local = base.astimezone(tz).replace(second=0, microsecond=0)
    rem = cursor_local.minute % 15
    if rem != 0:
        cursor_local = cursor_local + timedelta(minutes=(15 - rem))

    slots: List[Dict[str, str]] = []
    max_horizon = min(deadline_utc, now + timedelta(days=7)) if deadline_utc else (now + timedelta(days=7))

    while cursor_local.astimezone(timezone.utc) + timedelta(minutes=duration_minutes) <= max_horizon:
        if _in_working_hours(cursor_local, duration_minutes, prefs):
            cand_utc = cursor_local.astimezone(timezone.utc)
            break_pad = int(prefs.get("breakMinutes", 10)) if duration_minutes >= 45 else 0
            conflict = _has_conflict(cand_utc, duration_minutes + break_pad, intervals)
            if not conflict:
                end_utc = cand_utc + timedelta(minutes=duration_minutes)
                slots.append(
                    {
                        "startAtUtc": cand_utc.isoformat(),
                        "endAtUtc": end_utc.isoformat(),
                        "localDisplay": cursor_local.strftime("%a %d %b, %I:%M %p %Z"),
                    }
                )
                if len(slots) >= max_slots:
                    break
        cursor_local = cursor_local + timedelta(minutes=15)

    return {
        "slots": slots,
        "durationMinutes": duration_minutes,
        "deadlineAt": deadline_utc.isoformat() if deadline_utc else None,
    }


def schedule_task(
    db: Any,
    *,
    user_id: str,
    task_id: str,
    start_at_iso: str,
    duration_minutes: int = 30,
    reason: str = "Scheduled by AI",
    scheduled_by_ai: bool = True,
    used_llm: bool = False,
) -> Dict[str, Any]:
    """Validate and save a schedule + persistent reminder job for a task."""
    ref = _tasks_col(db, user_id).document(task_id)
    snap = ref.get()
    if not snap.exists:
        raise LookupError("Task not found")
    task = snap.to_dict() or {}
    if task.get("status") == "completed":
        raise ValueError("Cannot schedule a completed task")

    prefs = get_user_preferences(db, user_id)
    tz_name = prefs.get("timezone", "Asia/Kolkata")
    start_utc = parse_iso_to_utc(start_at_iso, tz_name=tz_name)
    now = utc_now()

    if start_utc <= now:
        raise ValueError("Cannot schedule a task in the past")

    end_utc = start_utc + timedelta(minutes=duration_minutes)
    deadline_utc = to_utc_datetime(task.get("deadlineAt"))
    if deadline_utc and end_utc > deadline_utc:
        raise ValueError("Scheduled time exceeds task deadline")

    intervals = _occupied_intervals(db, user_id, exclude_task_id=task_id)
    conflict_id = _has_conflict(start_utc, duration_minutes, intervals)
    if conflict_id:
        raise ValueError(f"Time slot conflicts with existing task {conflict_id}")

    job = schedule_reminder_job(
        db,
        user_id=user_id,
        task_id=task_id,
        scheduled_at_utc=start_utc,
        reminder_type="ai_scheduled" if scheduled_by_ai else "scheduled",
        cancel_existing=True,
    )

    ref.set(
        {
            "scheduledStartAt": start_utc,
            "scheduledEndAt": end_utc,
            "reminderAt": start_utc,
            "reminderEnabled": True,
            "activeReminderId": job["reminderId"],
            "estimatedDurationMinutes": duration_minutes,
            "scheduledByAI": scheduled_by_ai,
            "aiReason": reason,
            "updatedAt": now,
        },
        merge=True,
    )

    record_agent_decision(
        db,
        user_id=user_id,
        task_id=task_id,
        action="schedule_task",
        reason=reason,
        scheduled_at_utc=start_utc,
        used_llm=used_llm,
    )

    return {
        "status": "scheduled",
        "taskId": task_id,
        "reminderId": job["reminderId"],
        "scheduledStartAt": start_utc.isoformat(),
        "scheduledEndAt": end_utc.isoformat(),
        "reason": reason,
    }


def reschedule_task(
    db: Any,
    *,
    user_id: str,
    task_id: str,
    new_start_at_iso: str,
    reason: str,
    postponement_reason: Optional[str] = None,
    reminder_id: Optional[str] = None,
    device_id: Optional[str] = None,
    used_llm: bool = False,
) -> Dict[str, Any]:
    """Autonomously reschedule an incomplete task with conflict, deadline, and postponement checks."""
    ref = _tasks_col(db, user_id).document(task_id)
    snap = ref.get()
    if not snap.exists:
        raise LookupError("Task not found")
    task = snap.to_dict() or {}
    if task.get("status") == "completed":
        raise ValueError("Cannot reschedule a completed task")

    prefs = get_user_preferences(db, user_id)
    tz_name = prefs.get("timezone", "Asia/Kolkata")
    duration = int(task.get("estimatedDurationMinutes", 30))
    new_start_utc = parse_iso_to_utc(new_start_at_iso, tz_name=tz_name)
    now = utc_now()

    if new_start_utc <= now:
        raise ValueError("Cannot reschedule into the past")

    new_end_utc = new_start_utc + timedelta(minutes=duration)
    deadline_utc = to_utc_datetime(task.get("deadlineAt"))
    if deadline_utc and new_end_utc > deadline_utc:
        raise ValueError("Rescheduled time exceeds task deadline")

    intervals = _occupied_intervals(db, user_id, exclude_task_id=task_id)
    conflict_id = _has_conflict(new_start_utc, duration, intervals)
    if conflict_id:
        raise ValueError(f"Rescheduled slot conflicts with task {conflict_id}")

    postponements = int(task.get("postponementCount", 0)) + 1
    max_postponements = int(prefs.get("maxPostponements", 3))
    escalated = postponements >= max_postponements

    job = schedule_reminder_job(
        db,
        user_id=user_id,
        task_id=task_id,
        scheduled_at_utc=new_start_utc,
        reminder_type="ai_rescheduled",
        cancel_existing=True,
    )

    ref.set(
        {
            "scheduledStartAt": new_start_utc,
            "scheduledEndAt": new_end_utc,
            "reminderAt": new_start_utc,
            "reminderEnabled": True,
            "activeReminderId": job["reminderId"],
            "postponementCount": postponements,
            "followUpCount": int(task.get("followUpCount", 0)) + 1,
            "escalated": escalated,
            "scheduledByAI": True,
            "aiReason": reason,
            "updatedAt": now,
        },
        merge=True,
    )

    record_reminder_history(
        db,
        user_id=user_id,
        task_id=task_id,
        task_title=task.get("title", ""),
        reminder_id=reminder_id,
        response="not_done_ai_rescheduled",
        response_at=now,
        next_reminder_at=new_start_utc,
        reminder_type="ai_rescheduled",
        device_id=device_id,
    )

    record_agent_decision(
        db,
        user_id=user_id,
        task_id=task_id,
        action="reschedule_task",
        reason=reason,
        scheduled_at_utc=new_start_utc,
        postponement_reason=postponement_reason,
        escalated=escalated,
        used_llm=used_llm,
    )

    return {
        "status": "rescheduled",
        "taskId": task_id,
        "newReminderId": job["reminderId"],
        "nextReminderAt": new_start_utc.isoformat(),
        "postponementCount": postponements,
        "escalated": escalated,
        "aiExplanation": reason,
    }


def complete_task(db: Any, *, user_id: str, task_id: str, reminder_id: Optional[str] = None) -> Dict[str, Any]:
    """Explicit tool wrapper to complete a task."""
    snap = _tasks_col(db, user_id).document(task_id).get()
    if not snap.exists:
        raise LookupError("Task not found")
    return complete_task_cycle(
        db,
        user_id=user_id,
        task_id=task_id,
        task=snap.to_dict() or {},
        reminder_id=reminder_id,
    )


def snooze_reminder(db: Any, *, user_id: str, reminder_id: str, option: str) -> Dict[str, Any]:
    """Explicit tool wrapper to snooze a reminder."""
    return _snooze_reminder_impl(db, user_id=user_id, reminder_id=reminder_id, option=option)


def get_task_history(
    db: Any, user_id: str, task_id: Optional[str] = None, limit: int = 30
) -> List[Dict[str, Any]]:
    """Return reminder & response history for the user (optionally filtered by task)."""
    docs = (
        db.collection("users")
        .document(user_id)
        .collection("reminderHistory")
        .order_by("createdAt", direction="DESCENDING")
        .limit(limit)
        .stream()
    )
    items: List[Dict[str, Any]] = []
    for doc in docs:
        d = doc.to_dict() or {}
        if task_id and d.get("taskId") != task_id:
            continue
        items.append({k: _iso(v) for k, v in d.items()})
    return items


def get_user_productivity_patterns(db: Any, user_id: str) -> Dict[str, Any]:
    """Analyze actual historical completion and postponement patterns."""
    history = get_task_history(db, user_id, limit=100)
    tasks = [_doc.to_dict() or {} for _doc in _tasks_col(db, user_id).stream()]

    completed_responses = sum(1 for h in history if h.get("response") == "completed")
    not_done_responses = sum(
        1 for h in history if str(h.get("response", "")).startswith("not_done")
    )
    snooze_responses = sum(
        1 for h in history if str(h.get("response", "")).startswith("snooze")
    )
    frequently_postponed = [
        {"title": t.get("title", ""), "postponementCount": int(t.get("postponementCount", 0))}
        for t in tasks
        if int(t.get("postponementCount", 0)) >= 2
    ]

    total_responses = completed_responses + not_done_responses + snooze_responses
    sufficient_history = total_responses >= 5

    return {
        "sufficientHistory": sufficient_history,
        "totalTrackedResponses": total_responses,
        "completedResponses": completed_responses,
        "notDoneResponses": not_done_responses,
        "snoozeResponses": snooze_responses,
        "frequentlyPostponedTasks": frequently_postponed,
    }


def get_next_task(db: Any, user_id: str) -> Optional[Dict[str, Any]]:
    """Select the single best next task based on schedule, deadline, and priority."""
    pending = get_pending_tasks(db, user_id)
    if not pending:
        return None

    now = utc_now()
    prio_rank = {"high": 0, "medium": 1, "low": 2}

    def _score(t: Dict[str, Any]) -> tuple:
        sched = to_utc_datetime(t.get("scheduledStartAt"))
        dl = to_utc_datetime(t.get("deadlineAt"))
        is_overdue = 0 if (dl and dl < now) or (sched and sched < now) else 1
        sched_key = sched or (now + timedelta(days=30))
        dl_key = dl or (now + timedelta(days=30))
        return (is_overdue, sched_key, prio_rank.get(t.get("priority", "medium"), 1), dl_key)

    pending.sort(key=_score)
    top = pending[0]
    reasons = []
    dl = to_utc_datetime(top.get("deadlineAt"))
    sched = to_utc_datetime(top.get("scheduledStartAt"))
    if dl and dl < now:
        reasons.append("overdue deadline")
    elif dl and dl <= now + timedelta(hours=24):
        reasons.append("due within 24 hours")
    if top.get("priority") == "high":
        reasons.append("high priority")
    if sched:
        reasons.append("earliest scheduled slot")
    if not reasons:
        reasons.append("next pending item in your queue")

    return {
        **top,
        "selectionReason": "Selected due to " + ", ".join(reasons) + ".",
    }
