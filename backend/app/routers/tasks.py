"""Task CRUD and reminder settings endpoints."""

import uuid
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, status

from ..config import get_settings
from ..firebase_admin_client import get_current_user, get_db
from ..models import TaskCreateRequest, TaskReminderUpdateRequest, TaskUpdateRequest
from ..services.agent_service import agent_schedule_new_task
from ..services.reminder_service import (
    cancel_pending_reminders_for_task,
    complete_task_cycle,
    schedule_reminder_job,
)
from ..timezone_utils import compute_next_recurrence_utc, parse_iso_to_utc, utc_now

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


def _serialize_task(task_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"taskId": task_id}
    for k, v in data.items():
        out[k] = v.isoformat() if hasattr(v, "isoformat") else v
    return out


def _tasks_col(db: Any, user_id: str) -> Any:
    return db.collection("users").document(user_id).collection("tasks")


@router.get("")
def list_tasks(
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """List all tasks for the authenticated user."""
    docs = (
        _tasks_col(db, user["uid"])
        .order_by("createdAt", direction="DESCENDING")
        .stream()
    )
    items: List[Dict[str, Any]] = [
        _serialize_task(doc.id, doc.to_dict() or {}) for doc in docs
    ]
    return {"items": items, "count": len(items)}


@router.get("/stats")
def get_task_stats(
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Return task completion and reminder statistics for the authenticated user."""
    docs = _tasks_col(db, user["uid"]).stream()
    total = 0
    completed = 0
    pending = 0
    with_reminders = 0
    for doc in docs:
        data = doc.to_dict() or {}
        total += 1
        if data.get("status") == "completed":
            completed += 1
        else:
            pending += 1
        if data.get("reminderEnabled") and data.get("status") != "completed":
            with_reminders += 1
    return {
        "total": total,
        "completed": completed,
        "pending": pending,
        "activeReminders": with_reminders,
    }


def _resolve_task_reminder_utc(
    *,
    reminder_enabled: bool,
    recurrence_type: str,
    recurrence_time: str | None,
    recurrence_days: list[int],
    reminder_at: str | None,
    tz_name: str,
):
    if not reminder_enabled:
        return None
    if recurrence_type in ("daily", "weekly"):
        try:
            return compute_next_recurrence_utc(
                recurrence_type=recurrence_type,
                recurrence_time=recurrence_time,
                recurrence_days=recurrence_days,
                tz_name=tz_name,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid recurrence schedule: {exc}",
            ) from exc

    if not reminder_at:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="reminderAt is required when reminderEnabled is true.",
        )
    try:
        return parse_iso_to_utc(reminder_at, tz_name=tz_name)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid reminderAt date/time format.",
        ) from exc


@router.post("", status_code=status.HTTP_201_CREATED)
def create_task(
    body: TaskCreateRequest,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Create a task and optionally schedule its persistent reminder job."""
    settings = get_settings()
    user_id = user["uid"]
    task_id = uuid.uuid4().hex
    now = utc_now()

    reminder_at_utc = None
    use_ai_schedule = body.recurrenceType == "none" and body.aiSchedule and not body.reminderAt
    if not use_ai_schedule:
        reminder_at_utc = _resolve_task_reminder_utc(
            reminder_enabled=body.reminderEnabled,
            recurrence_type=body.recurrenceType,
            recurrence_time=body.recurrenceTime,
            recurrence_days=body.recurrenceDays,
            reminder_at=body.reminderAt,
            tz_name=settings.timezone,
        )

    deadline_utc = None
    if body.deadlineAt:
        try:
            deadline_utc = parse_iso_to_utc(body.deadlineAt, tz_name=settings.timezone)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid deadlineAt date/time format.",
            ) from exc

    task_data: Dict[str, Any] = {
        "title": body.title.strip(),
        "description": body.description.strip(),
        "status": "pending",
        "priority": body.priority,
        "createdAt": now,
        "dueDate": body.dueDate,
        "dueTime": body.dueTime,
        "reminderAt": reminder_at_utc,
        "scheduledStartAt": reminder_at_utc,
        "reminderEnabled": body.reminderEnabled,
        "recurrenceType": body.recurrenceType,
        "recurrenceTime": body.recurrenceTime,
        "recurrenceDays": body.recurrenceDays,
        "estimatedDurationMinutes": body.estimatedDurationMinutes,
        "deadlineAt": deadline_utc,
        "scheduledByAI": False,
        "aiReason": None,
        "postponementCount": 0,
        "escalated": False,
        "streakCount": 0,
        "lastCompletedAt": None,
        "reminderCount": 0,
        "maxReminders": body.maxReminders,
        "snoozeCount": 0,
        "followUpCount": 0,
        "followUpInterval": body.followUpInterval,
        "completedAt": None,
        "updatedAt": now,
    }

    _tasks_col(db, user_id).document(task_id).set(task_data)

    if use_ai_schedule:
        agent_res = agent_schedule_new_task(db, user_id=user_id, task_id=task_id)
        refreshed = _tasks_col(db, user_id).document(task_id).get().to_dict() or task_data
        serialized = _serialize_task(task_id, refreshed)
        serialized["agentResult"] = agent_res
        return serialized

    reminder_id = None
    if body.reminderEnabled and reminder_at_utc is not None:
        r_type = body.recurrenceType if body.recurrenceType in ("daily", "weekly") else "scheduled"
        job = schedule_reminder_job(
            db,
            user_id=user_id,
            task_id=task_id,
            scheduled_at_utc=reminder_at_utc,
            reminder_type=r_type,
            cancel_existing=False,
        )
        reminder_id = job["reminderId"]
        _tasks_col(db, user_id).document(task_id).set(
            {"activeReminderId": reminder_id}, merge=True
        )
        task_data["activeReminderId"] = reminder_id

    return _serialize_task(task_id, task_data)


@router.get("/{task_id}")
def get_task(
    task_id: str,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Fetch a single task owned by the authenticated user."""
    snap = _tasks_col(db, user["uid"]).document(task_id).get()
    if not snap.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")
    return _serialize_task(task_id, snap.to_dict() or {})


@router.put("/{task_id}")
def update_task(
    task_id: str,
    body: TaskUpdateRequest,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Update task fields and synchronize reminder jobs."""
    settings = get_settings()
    user_id = user["uid"]
    ref = _tasks_col(db, user_id).document(task_id)
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")

    existing = snap.to_dict() or {}
    now = utc_now()
    updates: Dict[str, Any] = {"updatedAt": now}

    if body.status == "completed":
        complete_task_cycle(
            db,
            user_id=user_id,
            task_id=task_id,
            task=existing,
            reminder_id=existing.get("activeReminderId"),
        )
        updated_snap = ref.get()
        return _serialize_task(task_id, updated_snap.to_dict() or existing)

    for field in (
        "title",
        "description",
        "priority",
        "dueDate",
        "dueTime",
        "recurrenceType",
        "recurrenceTime",
        "recurrenceDays",
        "maxReminders",
        "followUpInterval",
    ):
        val = getattr(body, field)
        if val is not None:
            updates[field] = val.strip() if isinstance(val, str) else val

    if body.status == "pending":
        updates["status"] = "pending"
        updates["completedAt"] = None

    effective_enabled = (
        body.reminderEnabled
        if body.reminderEnabled is not None
        else existing.get("reminderEnabled", False)
    )
    effective_recurrence = updates.get("recurrenceType", existing.get("recurrenceType", "none"))
    effective_time = updates.get("recurrenceTime", existing.get("recurrenceTime"))
    effective_days = updates.get("recurrenceDays", existing.get("recurrenceDays", []))
    effective_status = updates.get("status", existing.get("status", "pending"))

    if body.reminderEnabled is not None:
        updates["reminderEnabled"] = body.reminderEnabled
        if not body.reminderEnabled:
            cancel_pending_reminders_for_task(db, user_id, task_id, reason="reminder_disabled")

    if (
        effective_enabled
        and effective_status != "completed"
        and effective_recurrence == "none"
        and body.aiSchedule is True
        and body.reminderAt is None
    ):
        ref.set(updates, merge=True)
        agent_res = agent_schedule_new_task(db, user_id=user_id, task_id=task_id)
        refreshed = ref.get().to_dict() or {**existing, **updates}
        serialized = _serialize_task(task_id, refreshed)
        serialized["agentResult"] = agent_res
        return serialized

    should_reschedule = (
        effective_enabled
        and effective_status != "completed"
        and (
            body.reminderAt is not None
            or body.recurrenceType is not None
            or body.recurrenceTime is not None
            or body.recurrenceDays is not None
            or body.reminderEnabled is True
        )
    )
    if should_reschedule:
        reminder_utc = _resolve_task_reminder_utc(
            reminder_enabled=True,
            recurrence_type=effective_recurrence,
            recurrence_time=effective_time,
            recurrence_days=effective_days,
            reminder_at=body.reminderAt,
            tz_name=settings.timezone,
        )
        updates["reminderAt"] = reminder_utc
        r_type = effective_recurrence if effective_recurrence in ("daily", "weekly") else "scheduled"
        job = schedule_reminder_job(
            db,
            user_id=user_id,
            task_id=task_id,
            scheduled_at_utc=reminder_utc,
            reminder_type=r_type,
            cancel_existing=True,
        )
        updates["activeReminderId"] = job["reminderId"]

    ref.set(updates, merge=True)
    merged = {**existing, **updates}
    return _serialize_task(task_id, merged)


@router.put("/{task_id}/reminder")
def update_task_reminder(
    task_id: str,
    body: TaskReminderUpdateRequest,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Update reminder settings for a specific task."""
    settings = get_settings()
    user_id = user["uid"]
    ref = _tasks_col(db, user_id).document(task_id)
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")

    existing = snap.to_dict() or {}
    if existing.get("status") == "completed" and body.reminderEnabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Completed tasks cannot have active reminders.",
        )

    now = utc_now()
    updates: Dict[str, Any] = {
        "reminderEnabled": body.reminderEnabled,
        "updatedAt": now,
    }
    if body.maxReminders is not None:
        updates["maxReminders"] = body.maxReminders
    if body.followUpInterval is not None:
        updates["followUpInterval"] = body.followUpInterval

    if not body.reminderEnabled:
        cancel_pending_reminders_for_task(db, user_id, task_id, reason="reminder_disabled")
        updates["activeReminderId"] = None
    else:
        if not body.reminderAt:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="reminderAt is required when enabling a reminder.",
            )
        try:
            reminder_utc = parse_iso_to_utc(body.reminderAt, tz_name=settings.timezone)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid reminderAt date/time format.",
            ) from exc
        updates["reminderAt"] = reminder_utc
        job = schedule_reminder_job(
            db,
            user_id=user_id,
            task_id=task_id,
            scheduled_at_utc=reminder_utc,
            reminder_type="scheduled",
            cancel_existing=True,
        )
        updates["activeReminderId"] = job["reminderId"]

    ref.set(updates, merge=True)
    return _serialize_task(task_id, {**existing, **updates})


@router.delete("/{task_id}")
def delete_task(
    task_id: str,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Delete a task and cancel all its pending reminder jobs."""
    user_id = user["uid"]
    ref = _tasks_col(db, user_id).document(task_id)
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")

    cancelled = cancel_pending_reminders_for_task(db, user_id, task_id, reason="task_deleted")
    ref.delete()
    return {
        "status": "deleted",
        "taskId": task_id,
        "cancelledReminders": cancelled,
    }
