"""Manual LeetCode & coding activity tracker with timezone-aware streak calculation."""

import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from ..timezone_utils import get_tz, utc_now


def _activity_col(db: Any, user_id: str) -> Any:
    return db.collection("users").document(user_id).collection("leetcodeActivity")


def _stats_ref(db: Any, user_id: str) -> Any:
    return db.collection("users").document(user_id).collection("settings").document("codingStats")


def _local_today(tz_name: str = "Asia/Kolkata") -> date:
    return utc_now().astimezone(get_tz(tz_name)).date()


def record_leetcode_activity(
    db: Any,
    *,
    user_id: str,
    problem_number: Optional[str] = None,
    problem_title: Optional[str] = None,
    difficulty: Optional[str] = None,
    duration_minutes: Optional[int] = None,
    topic: Optional[str] = None,
    problems_count: int = 1,
    activity_date: Optional[str] = None,
    tz_name: str = "Asia/Kolkata",
) -> Dict[str, Any]:
    """Save one or more manually tracked coding/LeetCode entries."""
    now = utc_now()
    local_day = activity_date or _local_today(tz_name).isoformat()
    # Validate date format YYYY-MM-DD
    date.fromisoformat(local_day)

    clean_diff = difficulty.lower().strip() if difficulty else None
    if clean_diff not in (None, "easy", "medium", "hard"):
        clean_diff = None

    activity_id = uuid.uuid4().hex
    entry = {
        "activityId": activity_id,
        "date": local_day,
        "problemNumber": str(problem_number).strip() if problem_number else None,
        "problemTitle": problem_title.strip() if problem_title else None,
        "difficulty": clean_diff,
        "durationMinutes": int(duration_minutes) if duration_minutes is not None else None,
        "topic": topic.strip() if topic else None,
        "problemsCount": max(1, int(problems_count)),
        "manuallyTracked": True,
        "createdAt": now,
    }
    _activity_col(db, user_id).document(activity_id).set(entry)
    summary = get_leetcode_summary(db, user_id, tz_name=tz_name)
    return {
        "status": "logged",
        "activity": {**entry, "createdAt": now.isoformat()},
        "summary": summary,
    }


def get_leetcode_summary(
    db: Any, user_id: str, tz_name: str = "Asia/Kolkata", heatmap_days: int = 35
) -> Dict[str, Any]:
    """Compute current streak, longest streak, today/weekly counts, and heatmap."""
    docs = list(_activity_col(db, user_id).stream())
    by_day: Dict[str, int] = defaultdict(int)
    by_day_minutes: Dict[str, int] = defaultdict(int)
    logs: List[Dict[str, Any]] = []

    for doc in docs:
        d = doc.to_dict() or {}
        day_str = d.get("date")
        if not day_str:
            continue
        cnt = int(d.get("problemsCount", 1))
        by_day[day_str] += cnt
        if d.get("durationMinutes"):
            by_day_minutes[day_str] += int(d["durationMinutes"])
        logs.append(
            {
                k: (v.isoformat() if hasattr(v, "isoformat") else v)
                for k, v in d.items()
            }
        )

    logs.sort(key=lambda x: (x.get("date", ""), x.get("createdAt", "")), reverse=True)
    today = _local_today(tz_name)
    today_str = today.isoformat()

    # Compute current streak (active if logged today or yesterday)
    active_days = {date.fromisoformat(s) for s, c in by_day.items() if c > 0}
    current_streak = 0
    cursor = today if today in active_days else (today - timedelta(days=1))
    while cursor in active_days:
        current_streak += 1
        cursor = cursor - timedelta(days=1)

    # Compute longest streak across all recorded days
    longest_computed = 0
    if active_days:
        sorted_days = sorted(active_days)
        run = 1
        longest_computed = 1
        for i in range(1, len(sorted_days)):
            if sorted_days[i] == sorted_days[i - 1] + timedelta(days=1):
                run += 1
            else:
                run = 1
            if run > longest_computed:
                longest_computed = run

    stats_snap = _stats_ref(db, user_id).get()
    stored_longest = int((stats_snap.to_dict() or {}).get("longestStreak", 0)) if stats_snap.exists else 0
    longest_streak = max(stored_longest, longest_computed, current_streak)
    if longest_streak > stored_longest:
        _stats_ref(db, user_id).set({"longestStreak": longest_streak}, merge=True)

    # Weekly count (last 7 days including today)
    week_start = today - timedelta(days=6)
    weekly_problems = sum(
        cnt for s, cnt in by_day.items() if date.fromisoformat(s) >= week_start
    )
    total_solved = sum(by_day.values())
    total_minutes = sum(by_day_minutes.values())

    heatmap = []
    for offset in range(heatmap_days - 1, -1, -1):
        d = today - timedelta(days=offset)
        ds = d.isoformat()
        heatmap.append({"date": ds, "count": by_day.get(ds, 0)})

    return {
        "manuallyTracked": True,
        "currentStreak": current_streak,
        "longestStreak": longest_streak,
        "solvedToday": by_day.get(today_str, 0),
        "weeklyProblems": weekly_problems,
        "totalSolved": total_solved,
        "totalCodingMinutes": total_minutes,
        "heatmap": heatmap,
        "recentLogs": logs[:15],
    }
