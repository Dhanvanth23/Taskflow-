"""Dashboard overview, chronological timeline, and schedule constraints endpoints."""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, status

from ..firebase_admin_client import get_current_user, get_db
from ..models import ScheduleConstraintRequest
from ..services import agent_tools
from ..timezone_utils import get_tz, parse_hhmm, to_utc_datetime, utc_now

router = APIRouter(tags=["dashboard"])


def _ser(val: Any) -> Any:
    return val.isoformat() if hasattr(val, "isoformat") else val


@router.get("/api/dashboard/overview")
def get_dashboard_overview(
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Return Today's overview, timeline, next task, task buckets, and real productivity stats."""
    uid = user["uid"]
    prefs = agent_tools.get_user_preferences(db, uid)
    tz_name = prefs.get("timezone", "Asia/Kolkata")
    tz = get_tz(tz_name)
    now_utc = utc_now()
    now_local = now_utc.astimezone(tz)
    today_date = now_local.date()
    week_ago_utc = now_utc - timedelta(days=7)

    hour = now_local.hour
    greeting = "Good morning" if hour < 12 else ("Good afternoon" if hour < 17 else "Good evening")

    raw_tasks = list(db.collection("users").document(uid).collection("tasks").stream())
    today_bucket: List[Dict[str, Any]] = []
    upcoming_bucket: List[Dict[str, Any]] = []
    overdue_bucket: List[Dict[str, Any]] = []
    unscheduled_bucket: List[Dict[str, Any]] = []
    completed_bucket: List[Dict[str, Any]] = []
    timeline_items: List[Dict[str, Any]] = []

    completed_today = 0
    weekly_completed = 0
    postponed_count = 0
    upcoming_deadlines = 0
    today_planned_minutes = 0

    for doc in raw_tasks:
        d = doc.to_dict() or {}
        tid = doc.id
        task_obj = {"taskId": tid, **{k: _ser(v) for k, v in d.items()}}
        status_val = d.get("status", "pending")
        sched_utc = to_utc_datetime(d.get("scheduledStartAt") or d.get("reminderAt"))
        dl_utc = to_utc_datetime(d.get("deadlineAt"))
        comp_utc = to_utc_datetime(d.get("completedAt"))
        dur = int(d.get("estimatedDurationMinutes", 30))

        if int(d.get("postponementCount", 0)) > 0:
            postponed_count += 1

        if status_val == "completed":
            completed_bucket.append(task_obj)
            if comp_utc:
                if comp_utc.astimezone(tz).date() == today_date:
                    completed_today += 1
                if comp_utc >= week_ago_utc:
                    weekly_completed += 1
            continue

        if dl_utc and dl_utc > now_utc and dl_utc <= now_utc + timedelta(days=3):
            upcoming_deadlines += 1

        is_overdue = bool((dl_utc and dl_utc < now_utc) or (sched_utc and sched_utc < now_utc))
        if is_overdue:
            overdue_bucket.append(task_obj)

        if not sched_utc:
            unscheduled_bucket.append(task_obj)
        else:
            sched_local = sched_utc.astimezone(tz)
            if sched_local.date() == today_date:
                today_bucket.append(task_obj)
                today_planned_minutes += dur
                end_utc = to_utc_datetime(d.get("scheduledEndAt")) or (
                    sched_utc + timedelta(minutes=dur)
                )
                timeline_items.append(
                    {
                        "type": "task",
                        "taskId": tid,
                        "title": d.get("title", ""),
                        "startAt": sched_utc.isoformat(),
                        "endAt": end_utc.isoformat(),
                        "startLocal": sched_local.strftime("%I:%M %p"),
                        "endLocal": end_utc.astimezone(tz).strftime("%I:%M %p"),
                        "durationMinutes": dur,
                        "priority": d.get("priority", "medium"),
                        "status": status_val,
                        "deadlineAt": _ser(d.get("deadlineAt")),
                        "reminderEnabled": bool(d.get("reminderEnabled", False)),
                        "activeReminderId": d.get("activeReminderId"),
                    }
                )
            elif sched_local.date() > today_date:
                upcoming_bucket.append(task_obj)

    constraints = agent_tools.get_schedule_constraints(db, uid)
    blocked_minutes_today = 0
    today_iso = today_date.isoformat()
    today_wd = today_date.weekday()
    for c in constraints:
        applies_today = (c.get("date") == today_iso) or (today_wd in (c.get("weekdays") or []))
        if applies_today:
            sh, sm = parse_hhmm(c["startTime"])
            eh, em = parse_hhmm(c["endTime"])
            s_loc = datetime(today_date.year, today_date.month, today_date.day, sh, sm, tzinfo=tz)
            e_loc = datetime(today_date.year, today_date.month, today_date.day, eh, em, tzinfo=tz)
            dur_c = int((e_loc - s_loc).total_seconds() // 60)
            blocked_minutes_today += max(0, dur_c)
            timeline_items.append(
                {
                    "type": "constraint",
                    "constraintId": c["constraintId"],
                    "title": c["title"],
                    "constraintType": c.get("constraintType", "college"),
                    "startAt": s_loc.astimezone(timezone.utc).isoformat(),
                    "endAt": e_loc.astimezone(timezone.utc).isoformat(),
                    "startLocal": s_loc.strftime("%I:%M %p"),
                    "endLocal": e_loc.strftime("%I:%M %p"),
                    "durationMinutes": dur_c,
                }
            )

    timeline_items.sort(key=lambda x: x["startAt"])

    work_minutes = max(
        60,
        (int(prefs.get("workEndHour", 22)) - int(prefs.get("workStartHour", 7))) * 60
        - blocked_minutes_today,
    )
    workload_pct = min(100, round((today_planned_minutes / work_minutes) * 100))

    total_tasks = len(raw_tasks)
    completed_total = len(completed_bucket)
    pending_total = total_tasks - completed_total
    completion_rate = round((completed_total / total_tasks) * 100) if total_tasks > 0 else 0

    return {
        "today": {
            "date": today_iso,
            "dateDisplay": now_local.strftime("%A, %d %b %Y"),
            "greeting": greeting,
            "totalTasks": total_tasks,
            "completedTasks": completed_total,
            "pendingTasks": pending_total,
            "overdueTasks": len(overdue_bucket),
            "upcomingDeadlines": upcoming_deadlines,
            "workloadMinutes": today_planned_minutes,
            "workloadPercent": workload_pct,
            "progressPercent": completion_rate,
        },
        "nextTask": agent_tools.get_next_task(db, uid),
        "timeline": timeline_items,
        "buckets": {
            "today": today_bucket,
            "upcoming": upcoming_bucket,
            "overdue": overdue_bucket,
            "unscheduled": unscheduled_bucket,
            "completed": completed_bucket,
        },
        "productivity": {
            "completedToday": completed_today,
            "weeklyCompleted": weekly_completed,
            "completionRate": completion_rate,
            "postponedTasks": postponed_count,
            "upcomingDeadlines": upcoming_deadlines,
        },
        "constraints": constraints,
    }


@router.get("/api/schedule/constraints")
def list_constraints(
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    items = agent_tools.get_schedule_constraints(db, user["uid"])
    return {"items": items, "count": len(items)}


@router.post("/api/schedule/constraints", status_code=status.HTTP_201_CREATED)
def create_constraint(
    body: ScheduleConstraintRequest,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    try:
        return agent_tools.add_schedule_constraint(
            db,
            user_id=user["uid"],
            title=body.title,
            start_time=body.startTime,
            end_time=body.endTime,
            date_iso=body.date,
            weekdays=body.weekdays,
            constraint_type=body.constraintType,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/api/schedule/constraints/{constraint_id}")
def remove_constraint(
    constraint_id: str,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    try:
        return agent_tools.delete_schedule_constraint(db, user["uid"], constraint_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
