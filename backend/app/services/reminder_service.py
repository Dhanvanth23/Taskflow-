"""Persistent reminder scheduling, atomic claiming, and accountability actions."""

import logging
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from firebase_admin import firestore

from ..config import get_settings
from ..timezone_utils import (
    compute_next_recurrence_utc,
    compute_reschedule_time,
    to_utc_datetime,
    utc_now,
)
from .fcm_service import build_task_reminder_payload, send_push_to_user

logger = logging.getLogger(__name__)


def _task_ref(db: Any, user_id: str, task_id: str) -> Any:
    return db.collection("users").document(user_id).collection("tasks").document(task_id)


def _history_collection(db: Any, user_id: str) -> Any:
    return db.collection("users").document(user_id).collection("reminderHistory")


def _jobs_collection(db: Any) -> Any:
    return db.collection("reminderJobs")


def cancel_pending_reminders_for_task(db: Any, user_id: str, task_id: str, reason: str = "superseded") -> int:
    """Cancel all scheduled or processing reminder jobs for a given task."""
    now = utc_now()
    cancelled = 0
    jobs_ref = _jobs_collection(db)
    docs = (
        jobs_ref.where("userId", "==", user_id)
        .where("taskId", "==", task_id)
        .stream()
    )
    for doc in docs:
        data = doc.to_dict() or {}
        if data.get("status") in ("scheduled", "processing"):
            doc.reference.set(
                {
                    "status": "cancelled",
                    "cancelReason": reason,
                    "updatedAt": now,
                },
                merge=True,
            )
            cancelled += 1
    return cancelled


def schedule_reminder_job(
    db: Any,
    *,
    user_id: str,
    task_id: str,
    scheduled_at_utc: datetime,
    reminder_type: str = "scheduled",
    cancel_existing: bool = True,
) -> Dict[str, Any]:
    """Create a persistent reminder job in Firestore `reminderJobs`."""
    if cancel_existing:
        cancel_pending_reminders_for_task(db, user_id, task_id, reason="rescheduled")

    now = utc_now()
    reminder_id = uuid.uuid4().hex
    job_data = {
        "reminderId": reminder_id,
        "userId": user_id,
        "taskId": task_id,
        "scheduledAt": scheduled_at_utc,
        "status": "scheduled",
        "deliveryState": "queued",
        "reminderType": reminder_type,
        "attemptCount": 0,
        "lastAttemptAt": None,
        "createdAt": now,
        "updatedAt": now,
    }
    _jobs_collection(db).document(reminder_id).set(job_data)
    return job_data


def claim_reminder_job(db: Any, reminder_id: str) -> Optional[Dict[str, Any]]:
    """Atomically transition a due reminder job from 'scheduled' to 'processing'.

    Returns the claimed job dict or None if already claimed/cancelled/sent.
    """
    job_ref = _jobs_collection(db).document(reminder_id)
    now = utc_now()

    @firestore.transactional
    def _claim_in_tx(transaction: Any) -> Optional[Dict[str, Any]]:
        snapshot = job_ref.get(transaction=transaction)
        if not snapshot.exists:
            return None
        data = snapshot.to_dict() or {}
        if data.get("status") != "scheduled":
            return None
        scheduled_at = to_utc_datetime(data.get("scheduledAt"))
        if scheduled_at and scheduled_at > now:
            return None

        new_attempt = int(data.get("attemptCount", 0)) + 1
        transaction.update(
            job_ref,
            {
                "status": "processing",
                "attemptCount": new_attempt,
                "lastAttemptAt": now,
                "updatedAt": now,
            },
        )
        data["status"] = "processing"
        data["attemptCount"] = new_attempt
        data["lastAttemptAt"] = now
        data["updatedAt"] = now
        return data

    tx = db.transaction()
    return _claim_in_tx(tx)


def recover_stale_processing_jobs(db: Any, timeout_seconds: Optional[int] = None) -> int:
    """Reset jobs stuck in 'processing' beyond timeout back to 'scheduled'."""
    settings = get_settings()
    timeout = timeout_seconds or settings.stale_processing_timeout_seconds
    cutoff = utc_now() - timedelta(seconds=timeout)
    recovered = 0

    docs = _jobs_collection(db).where("status", "==", "processing").stream()
    for doc in docs:
        data = doc.to_dict() or {}
        last_attempt = to_utc_datetime(data.get("lastAttemptAt")) or to_utc_datetime(data.get("updatedAt"))
        if last_attempt and last_attempt < cutoff:
            doc.reference.set(
                {"status": "scheduled", "updatedAt": utc_now()},
                merge=True,
            )
            recovered += 1
    return recovered


def record_reminder_history(
    db: Any,
    *,
    user_id: str,
    task_id: str,
    task_title: str = "",
    reminder_id: Optional[str] = None,
    reminder_sent_at: Optional[datetime] = None,
    response: Optional[str] = None,
    response_at: Optional[datetime] = None,
    next_reminder_at: Optional[datetime] = None,
    reminder_type: str = "scheduled",
    device_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Append an entry to `users/{userId}/reminderHistory`."""
    history_id = uuid.uuid4().hex
    now = utc_now()
    entry = {
        "historyId": history_id,
        "taskId": task_id,
        "taskTitle": task_title,
        "reminderId": reminder_id,
        "reminderSentAt": reminder_sent_at or now,
        "response": response,
        "responseAt": response_at,
        "nextReminderAt": next_reminder_at,
        "reminderType": reminder_type,
        "deviceId": device_id,
        "createdAt": now,
    }
    _history_collection(db, user_id).document(history_id).set(entry)
    return entry


def process_due_reminders(db: Any, limit: int = 50) -> Dict[str, int]:
    """Poll Firestore for due scheduled reminders and dispatch FCM notifications.

    Queries single-field `status == 'scheduled'` and filters/sorts due jobs in Python
    so it never fails if composite Firestore indexes have not been deployed.
    """
    recover_stale_processing_jobs(db)
    now = utc_now()
    scheduled_docs = _jobs_collection(db).where("status", "==", "scheduled").stream()
    due_pairs = []
    for doc in scheduled_docs:
        data = doc.to_dict() or {}
        sched_at = to_utc_datetime(data.get("scheduledAt"))
        if sched_at and sched_at <= now:
            due_pairs.append((sched_at, doc))
    due_pairs.sort(key=lambda pair: pair[0])
    due_docs = [doc for _, doc in due_pairs[:limit]]

    stats = {"checked": 0, "sent": 0, "skipped": 0, "failed": 0}

    for doc in due_docs:
        stats["checked"] += 1
        claimed = claim_reminder_job(db, doc.id)
        if not claimed:
            stats["skipped"] += 1
            continue

        user_id = claimed["userId"]
        task_id = claimed["taskId"]
        reminder_id = claimed["reminderId"]
        job_ref = _jobs_collection(db).document(reminder_id)

        try:
            task_snap = _task_ref(db, user_id, task_id).get()
            if not task_snap.exists:
                job_ref.set(
                    {"status": "cancelled", "cancelReason": "task_deleted", "updatedAt": utc_now()},
                    merge=True,
                )
                stats["skipped"] += 1
                continue

            task = task_snap.to_dict() or {}
            if task.get("status") == "completed" or not task.get("reminderEnabled", True):
                job_ref.set(
                    {
                        "status": "cancelled",
                        "cancelReason": "task_completed_or_disabled",
                        "updatedAt": utc_now(),
                    },
                    merge=True,
                )
                stats["skipped"] += 1
                continue

            reminder_count = int(task.get("reminderCount", 0))
            max_reminders = int(task.get("maxReminders", 5))
            recurrence_type = task.get("recurrenceType", "none")
            if recurrence_type != "daily" and reminder_count >= max_reminders:
                job_ref.set(
                    {
                        "status": "cancelled",
                        "cancelReason": "max_reminders_reached",
                        "updatedAt": utc_now(),
                    },
                    merge=True,
                )
                stats["skipped"] += 1
                continue

            task_title = task.get("title", "Scheduled Task")
            payload = build_task_reminder_payload(
                task_id=task_id,
                user_id=user_id,
                task_title=task_title,
                reminder_id=reminder_id,
                notification_type=claimed.get("reminderType", "task_reminder"),
                action_type="accountability_check",
            )
            send_result = send_push_to_user(
                db,
                user_id=user_id,
                title="TaskFlow – Task Reminder",
                body=f"Time to {task_title}. Did you complete this task?",
                data=payload,
                include_actions=True,
            )

            sent_at = utc_now()
            if send_result.get("sent", 0) > 0:
                job_ref.set(
                    {
                        "status": "sent",
                        "deliveryState": "accepted_by_fcm",
                        "fcmMessageIds": send_result.get("messageIds", []),
                        "sentAt": sent_at,
                        "updatedAt": sent_at,
                    },
                    merge=True,
                )
                task_updates: Dict[str, Any] = {
                    "reminderCount": reminder_count + 1,
                    "lastReminderSentAt": sent_at,
                    "updatedAt": sent_at,
                }
                if recurrence_type == "daily":
                    settings = get_settings()
                    prefs_snap = (
                        db.collection("users")
                        .document(user_id)
                        .collection("settings")
                        .document("agent")
                        .get()
                    )
                    user_tz = (
                        (prefs_snap.to_dict() or {}).get("timezone")
                        if prefs_snap.exists
                        else None
                    ) or settings.timezone
                    next_slot_utc = compute_next_recurrence_utc(
                        recurrence_type="daily",
                        tz_name=user_tz,
                        after_utc=sent_at,
                        skip_today=False,
                    )
                    next_job = schedule_reminder_job(
                        db,
                        user_id=user_id,
                        task_id=task_id,
                        scheduled_at_utc=next_slot_utc,
                        reminder_type="daily",
                        cancel_existing=False,
                    )
                    task_updates["reminderAt"] = next_slot_utc
                    task_updates["activeReminderId"] = next_job["reminderId"]

                _task_ref(db, user_id, task_id).set(task_updates, merge=True)
                record_reminder_history(
                    db,
                    user_id=user_id,
                    task_id=task_id,
                    task_title=task_title,
                    reminder_id=reminder_id,
                    reminder_sent_at=sent_at,
                    response="sent",
                    reminder_type=claimed.get("reminderType", "scheduled"),
                )
                stats["sent"] += 1
            else:
                reason = send_result.get("reason", "fcm_delivery_failed")
                attempt = int(claimed.get("attemptCount", 1))
                # Retry transient FCM failures up to 3 attempts; fail immediately if no active tokens
                next_status = "failed" if (reason == "no_active_tokens" or attempt >= 3) else "scheduled"
                job_ref.set(
                    {
                        "status": next_status,
                        "deliveryState": "failed" if next_status == "failed" else "attempted",
                        "error": reason,
                        "deliveryErrors": send_result.get("errors", []),
                        "updatedAt": sent_at,
                    },
                    merge=True,
                )
                stats["failed"] += 1
        except Exception as exc:
            logger.exception("Error processing reminder job %s: %s", reminder_id, exc)
            attempt = int(claimed.get("attemptCount", 1))
            next_status = "failed" if attempt >= 3 else "scheduled"
            job_ref.set(
                {"status": next_status, "error": str(exc), "updatedAt": utc_now()},
                merge=True,
            )
            stats["failed"] += 1

    return stats


def _resolve_reminder_context(db: Any, user_id: str, reminder_id: str) -> Dict[str, Any]:
    """Verify reminder ownership and fetch associated task.

    Raises PermissionError or LookupError on invalid access or missing entities.
    """
    job_snap = _jobs_collection(db).document(reminder_id).get()
    if not job_snap.exists:
        raise LookupError("Reminder not found")
    job = job_snap.to_dict() or {}
    if job.get("userId") != user_id:
        raise PermissionError("You do not have permission to access this reminder")

    task_id = job.get("taskId", "")
    task_snap = _task_ref(db, user_id, task_id).get()
    if not task_snap.exists:
        raise LookupError("Associated task was deleted")

    task = task_snap.to_dict() or {}
    return {"job": job, "task": task, "taskId": task_id}


def complete_task_cycle(
    db: Any,
    *,
    user_id: str,
    task_id: str,
    task: Dict[str, Any],
    reminder_id: Optional[str] = None,
    device_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Complete a one-time task permanently, or complete the current cycle of a daily/weekly task."""
    now = utc_now()
    recurrence_type = task.get("recurrenceType", "none")

    if recurrence_type in ("daily", "weekly"):
        settings = get_settings()
        next_utc = compute_next_recurrence_utc(
            recurrence_type=recurrence_type,
            recurrence_time=task.get("recurrenceTime"),
            recurrence_days=task.get("recurrenceDays") or [],
            tz_name=settings.timezone,
            after_utc=now,
            skip_today=True,
        )
        new_streak = int(task.get("streakCount", 0)) + 1
        new_job = schedule_reminder_job(
            db,
            user_id=user_id,
            task_id=task_id,
            scheduled_at_utc=next_utc,
            reminder_type=recurrence_type,
            cancel_existing=True,
        )
        _task_ref(db, user_id, task_id).set(
            {
                "status": "pending",
                "reminderEnabled": True,
                "reminderAt": next_utc,
                "activeReminderId": new_job["reminderId"],
                "lastCompletedAt": now,
                "streakCount": new_streak,
                "reminderCount": 0,
                "snoozeCount": 0,
                "followUpCount": 0,
                "updatedAt": now,
            },
            merge=True,
        )
        if reminder_id:
            _jobs_collection(db).document(reminder_id).set(
                {"status": "sent", "response": "completed", "updatedAt": now},
                merge=True,
            )
        record_reminder_history(
            db,
            user_id=user_id,
            task_id=task_id,
            task_title=task.get("title", ""),
            reminder_id=reminder_id,
            response="completed",
            response_at=now,
            next_reminder_at=next_utc,
            reminder_type=recurrence_type,
            device_id=device_id,
        )
        return {
            "status": "completed_cycle",
            "recurrenceType": recurrence_type,
            "taskId": task_id,
            "completedAt": now,
            "nextReminderAt": next_utc.isoformat(),
            "newReminderId": new_job["reminderId"],
            "streakCount": new_streak,
            "message": f"Completed! Next {recurrence_type} reminder scheduled.",
        }

    if task.get("status") == "completed":
        cancel_pending_reminders_for_task(db, user_id, task_id, reason="already_completed")
        return {
            "status": "already_completed",
            "taskId": task_id,
            "completedAt": task.get("completedAt") or now,
            "message": "Task was already marked completed.",
        }

    _task_ref(db, user_id, task_id).set(
        {
            "status": "completed",
            "completedAt": now,
            "reminderEnabled": False,
            "updatedAt": now,
        },
        merge=True,
    )
    cancelled_count = cancel_pending_reminders_for_task(
        db, user_id, task_id, reason="task_completed"
    )
    if reminder_id:
        _jobs_collection(db).document(reminder_id).set(
            {"status": "sent", "response": "completed", "updatedAt": now},
            merge=True,
        )
    record_reminder_history(
        db,
        user_id=user_id,
        task_id=task_id,
        task_title=task.get("title", ""),
        reminder_id=reminder_id,
        response="completed",
        response_at=now,
        reminder_type="completion",
        device_id=device_id,
    )

    return {
        "status": "completed",
        "taskId": task_id,
        "completedAt": now,
        "cancelledReminders": cancelled_count,
        "message": "Task marked as completed. Future reminders stopped.",
    }


def complete_task_from_reminder(
    db: Any,
    *,
    user_id: str,
    reminder_id: str,
    device_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Mark task completed (or advance daily/weekly cycle) and record history."""
    ctx = _resolve_reminder_context(db, user_id, reminder_id)
    return complete_task_cycle(
        db,
        user_id=user_id,
        task_id=ctx["taskId"],
        task=ctx["task"],
        reminder_id=reminder_id,
        device_id=device_id,
    )


def reschedule_reminder(
    db: Any,
    *,
    user_id: str,
    reminder_id: str,
    option: str,
    custom_iso: Optional[str] = None,
    device_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Handle 'Not Done' action by scheduling a new reminder and logging history."""
    ctx = _resolve_reminder_context(db, user_id, reminder_id)
    task_id = ctx["taskId"]
    task = ctx["task"]

    if task.get("status") == "completed":
        raise ValueError("Task is already completed and cannot be rescheduled.")

    settings = get_settings()
    next_utc = compute_reschedule_time(
        option=option,
        custom_iso=custom_iso,
        tz_name=settings.timezone,
    )
    now = utc_now()
    follow_up_count = int(task.get("followUpCount", 0)) + 1

    new_job = schedule_reminder_job(
        db,
        user_id=user_id,
        task_id=task_id,
        scheduled_at_utc=next_utc,
        reminder_type="follow_up",
        cancel_existing=True,
    )

    _task_ref(db, user_id, task_id).set(
        {
            "reminderAt": next_utc,
            "reminderEnabled": True,
            "followUpCount": follow_up_count,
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
        response="not_done",
        response_at=now,
        next_reminder_at=next_utc,
        reminder_type="follow_up",
        device_id=device_id,
    )

    return {
        "status": "rescheduled",
        "taskId": task_id,
        "newReminderId": new_job["reminderId"],
        "nextReminderAt": next_utc.isoformat(),
        "followUpCount": follow_up_count,
    }


def snooze_reminder(
    db: Any,
    *,
    user_id: str,
    reminder_id: str,
    option: str,
    device_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Snooze a reminder, cancel old pending reminders, and schedule the new one."""
    ctx = _resolve_reminder_context(db, user_id, reminder_id)
    task_id = ctx["taskId"]
    task = ctx["task"]

    if task.get("status") == "completed":
        raise ValueError("Task is already completed and cannot be snoozed.")

    settings = get_settings()
    next_utc = compute_reschedule_time(
        option=option,
        tz_name=settings.timezone,
    )
    now = utc_now()
    snooze_count = int(task.get("snoozeCount", 0)) + 1

    new_job = schedule_reminder_job(
        db,
        user_id=user_id,
        task_id=task_id,
        scheduled_at_utc=next_utc,
        reminder_type="snooze",
        cancel_existing=True,
    )

    _task_ref(db, user_id, task_id).set(
        {
            "reminderAt": next_utc,
            "reminderEnabled": True,
            "snoozeCount": snooze_count,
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
        response=f"snooze_{option}",
        response_at=now,
        next_reminder_at=next_utc,
        reminder_type="snooze",
        device_id=device_id,
    )

    return {
        "status": "snoozed",
        "taskId": task_id,
        "newReminderId": new_job["reminderId"],
        "nextReminderAt": next_utc.isoformat(),
        "snoozeCount": snooze_count,
    }
