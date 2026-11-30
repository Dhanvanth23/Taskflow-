"""Reminder action endpoints: complete, reschedule (Not Done), snooze, and history."""

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Query, status

from ..firebase_admin_client import get_current_user, get_db
from ..models import CompleteReminderRequest, RescheduleRequest, SnoozeRequest
from ..services.agent_service import agent_handle_not_done
from ..services.reminder_service import (
    complete_task_from_reminder,
    reschedule_reminder,
    snooze_reminder,
)

router = APIRouter(prefix="/api/reminders", tags=["reminders"])


def _serialize_doc(data: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in data.items():
        out[k] = v.isoformat() if hasattr(v, "isoformat") else v
    return out


@router.get("/history")
def get_reminder_history(
    limit: int = Query(default=50, ge=1, le=200),
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Return reminder history for the authenticated user, newest first."""
    user_id = user["uid"]
    docs = (
        db.collection("users")
        .document(user_id)
        .collection("reminderHistory")
        .order_by("createdAt", direction="DESCENDING")
        .limit(limit)
        .stream()
    )
    items: List[Dict[str, Any]] = [_serialize_doc(doc.to_dict() or {}) for doc in docs]
    return {"items": items, "count": len(items)}


@router.get("/{reminder_id}")
def get_reminder_detail(
    reminder_id: str,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Fetch reminder and associated task details for the response screen."""
    user_id = user["uid"]
    job_snap = db.collection("reminderJobs").document(reminder_id).get()
    if not job_snap.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reminder not found.")

    job = job_snap.to_dict() or {}
    if job.get("userId") != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this reminder.",
        )

    task_id = job.get("taskId", "")
    task_snap = (
        db.collection("users").document(user_id).collection("tasks").document(task_id).get()
    )
    if not task_snap.exists:
        return {
            "reminder": _serialize_doc(job),
            "task": None,
            "taskDeleted": True,
        }

    task = task_snap.to_dict() or {}
    task["taskId"] = task_id
    return {
        "reminder": _serialize_doc(job),
        "task": _serialize_doc(task),
        "taskDeleted": False,
    }


@router.post("/{reminder_id}/complete")
def complete_reminder(
    reminder_id: str,
    body: CompleteReminderRequest = CompleteReminderRequest(),
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Mark the associated task completed and stop all future reminders."""
    try:
        result = complete_task_from_reminder(
            db,
            user_id=user["uid"],
            reminder_id=reminder_id,
            device_id=body.deviceId,
        )
        return _serialize_doc(result)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{reminder_id}/reschedule")
def reschedule_not_done(
    reminder_id: str,
    body: RescheduleRequest,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Handle 'Not Done' via autonomous AI rescheduling or manual override."""
    try:
        if body.option == "auto":
            result = agent_handle_not_done(
                db,
                user_id=user["uid"],
                reminder_id=reminder_id,
                postponement_reason=body.reason,
                device_id=body.deviceId,
            )
            return _serialize_doc(result)

        result = reschedule_reminder(
            db,
            user_id=user["uid"],
            reminder_id=reminder_id,
            option=body.option,
            custom_iso=body.customReminderAt,
            device_id=body.deviceId,
        )
        return _serialize_doc(result)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/{reminder_id}/snooze")
def snooze_task_reminder(
    reminder_id: str,
    body: SnoozeRequest,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Snooze a reminder and cancel the previous pending reminder."""
    try:
        result = snooze_reminder(
            db,
            user_id=user["uid"],
            reminder_id=reminder_id,
            option=body.option,
            device_id=body.deviceId,
        )
        return _serialize_doc(result)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
