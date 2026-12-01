"""Conversational AI Personal Assistant endpoints."""

from typing import Any, Dict

from fastapi import APIRouter, Depends, Query

from ..firebase_admin_client import get_current_user, get_db
from ..models import AssistantChatRequest
from ..services.assistant_service import (
    clear_chat_history,
    get_chat_history,
    handle_assistant_chat,
)

router = APIRouter(prefix="/api/assistant", tags=["assistant"])


@router.post("/chat")
def chat_with_assistant(
    body: AssistantChatRequest,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Process a natural-language request via the Gemini tool-calling assistant."""
    return handle_assistant_chat(
        db,
        user_id=user["uid"],
        message=body.message.strip(),
        client_message_id=body.clientMessageId,
    )


@router.get("/history")
def get_assistant_history(
    limit: int = Query(default=40, ge=1, le=100),
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Return persistent assistant conversation history."""
    items = get_chat_history(db, user["uid"], limit=limit)
    return {"items": items, "count": len(items)}


@router.delete("/history")
def delete_assistant_history(
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Clear assistant conversation history for the authenticated user."""
    deleted = clear_chat_history(db, user["uid"])
    return {"status": "cleared", "deleted": deleted}
