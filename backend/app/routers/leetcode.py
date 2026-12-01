"""Manual LeetCode & coding activity tracker endpoints."""

from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, status

from ..firebase_admin_client import get_current_user, get_db
from ..models import LeetCodeLogRequest
from ..services import agent_tools
from ..services.leetcode_service import get_leetcode_summary, record_leetcode_activity

router = APIRouter(prefix="/api/leetcode", tags=["leetcode"])


@router.get("/summary")
def leetcode_summary(
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Return manually tracked LeetCode streak, heatmap, and recent logs."""
    prefs = agent_tools.get_user_preferences(db, user["uid"])
    return get_leetcode_summary(
        db, user["uid"], tz_name=prefs.get("timezone", "Asia/Kolkata")
    )


@router.post("/log", status_code=status.HTTP_201_CREATED)
def log_leetcode(
    body: LeetCodeLogRequest,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Manually log solved LeetCode problem(s) or a coding session."""
    prefs = agent_tools.get_user_preferences(db, user["uid"])
    try:
        return record_leetcode_activity(
            db,
            user_id=user["uid"],
            problem_number=body.problemNumber,
            problem_title=body.problemTitle,
            difficulty=body.difficulty,
            duration_minutes=body.durationMinutes,
            topic=body.topic,
            problems_count=body.problemsCount,
            activity_date=body.date,
            tz_name=prefs.get("timezone", "Asia/Kolkata"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
