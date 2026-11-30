"""AI Agent settings, decisions history, patterns, and on-demand scheduling endpoints."""

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Query, status

from ..firebase_admin_client import get_current_user, get_db
from ..models import AgentSettingsUpdateRequest
from ..services import agent_tools
from ..services.agent_service import agent_schedule_new_task

router = APIRouter(prefix="/api/agent", tags=["agent"])


@router.get("/settings")
def get_agent_settings(
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Return the authenticated user's AI agent settings."""
    prefs = agent_tools.get_user_preferences(db, user["uid"])
    out = {}
    for k, v in prefs.items():
        out[k] = v.isoformat() if hasattr(v, "isoformat") else v
    return out


@router.put("/settings")
def update_agent_settings(
    body: AgentSettingsUpdateRequest,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Update the authenticated user's AI agent settings."""
    updates = body.model_dump(exclude_none=True)
    if (
        "workStartHour" in updates
        and "workEndHour" in updates
        and updates["workStartHour"] >= updates["workEndHour"]
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="workStartHour must be earlier than workEndHour.",
        )
    prefs = agent_tools.update_user_preferences(db, user["uid"], updates)
    out = {}
    for k, v in prefs.items():
        out[k] = v.isoformat() if hasattr(v, "isoformat") else v
    return out


@router.get("/decisions")
def list_agent_decisions(
    limit: int = Query(default=25, ge=1, le=100),
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Return recent AI agent scheduling/rescheduling decisions for the user."""
    docs = (
        db.collection("users")
        .document(user["uid"])
        .collection("agentDecisions")
        .order_by("createdAt", direction="DESCENDING")
        .limit(limit)
        .stream()
    )
    items: List[Dict[str, Any]] = []
    for doc in docs:
        d = doc.to_dict() or {}
        items.append(
            {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in d.items()}
        )
    return {"items": items, "count": len(items)}


@router.get("/patterns")
def get_patterns_and_workload(
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Return real productivity patterns and current workload analysis."""
    uid = user["uid"]
    return {
        "workload": agent_tools.analyze_workload(db, uid),
        "patterns": agent_tools.get_user_productivity_patterns(db, uid),
    }


@router.post("/schedule/{task_id}")
def trigger_ai_schedule(
    task_id: str,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Ask the AI agent to schedule or re-schedule an existing task."""
    try:
        return agent_schedule_new_task(db, user_id=user["uid"], task_id=task_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
