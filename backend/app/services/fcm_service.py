"""Firebase Cloud Messaging (FCM) push delivery and invalid token cleanup."""

import logging
from typing import Any, Dict, List, Optional, Tuple

from firebase_admin import messaging

from ..config import get_settings
from ..firebase_admin_client import init_firebase
from ..timezone_utils import utc_now

logger = logging.getLogger(__name__)


def _is_unregistered_error(exc: Exception) -> bool:
    """Return True if the FCM exception indicates the token is permanently invalid."""
    if isinstance(exc, messaging.UnregisteredError):
        return True
    msg = str(exc).lower()
    return (
        "registration-token-not-registered" in msg
        or "unregistered" in msg
        or "invalid registration token" in msg
        or "mismatched-credential" in msg
    )


def get_active_tokens(db: Any, user_id: str) -> List[Tuple[str, Dict[str, Any]]]:
    """Fetch all active FCM device tokens for a user."""
    tokens_ref = db.collection("users").document(user_id).collection("notificationTokens")
    docs = tokens_ref.where("active", "==", True).stream()
    result: List[Tuple[str, Dict[str, Any]]] = []
    for doc in docs:
        data = doc.to_dict() or {}
        if data.get("token"):
            result.append((doc.id, data))
    return result


def deactivate_token(db: Any, user_id: str, token_doc_id: str, reason: str) -> None:
    """Deactivate or remove an invalid FCM token in Firestore."""
    ref = (
        db.collection("users")
        .document(user_id)
        .collection("notificationTokens")
        .document(token_doc_id)
    )
    ref.set(
        {
            "active": False,
            "invalidatedReason": reason,
            "updatedAt": utc_now(),
        },
        merge=True,
    )


def build_task_reminder_payload(
    *,
    task_id: str,
    user_id: str,
    task_title: str,
    reminder_id: str,
    notification_type: str = "task_reminder",
    action_type: str = "prompt",
) -> Dict[str, str]:
    """Build structured string-valued data payload required by FCM."""
    return {
        "taskId": str(task_id),
        "userId": str(user_id),
        "notificationType": str(notification_type),
        "actionType": str(action_type),
        "scheduledReminderId": str(reminder_id),
        "taskTitle": str(task_title),
    }


def send_push_to_user(
    db: Any,
    *,
    user_id: str,
    title: str,
    body: str,
    data: Dict[str, str],
    include_actions: bool = True,
    target_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Send an FCM webpush notification to a user's active devices.

    Returns summary counts and cleans up invalid/unregistered tokens.
    """
    init_firebase()
    settings = get_settings()
    frontend_url = settings.frontend_url.rstrip("/")

    task_id = data.get("taskId", "")
    reminder_id = data.get("scheduledReminderId", "")
    if task_id and reminder_id:
        link_url = f"{frontend_url}/?view=respond&taskId={task_id}&reminderId={reminder_id}"
    else:
        link_url = f"{frontend_url}/"

    if target_token:
        token_entries = [("direct", {"token": target_token})]
    else:
        token_entries = get_active_tokens(db, user_id)

    if not token_entries:
        return {"sent": 0, "failed": 0, "removedTokens": 0, "reason": "no_active_tokens"}

    actions = []
    if include_actions:
        actions = [
            messaging.WebpushNotificationAction(action="done", title="Done"),
            messaging.WebpushNotificationAction(action="not_done", title="Not Done"),
            messaging.WebpushNotificationAction(action="snooze", title="Snooze"),
        ]

    sent_count = 0
    failed_count = 0
    removed_count = 0

    fcm_options = (
        messaging.WebpushFCMOptions(link=link_url)
        if link_url.startswith("https://")
        else None
    )

    for doc_id, token_data in token_entries:
        token = token_data["token"]
        message = messaging.Message(
            token=token,
            data={**data, "title": title, "body": body, "clickUrl": link_url},
            webpush=messaging.WebpushConfig(
                headers={
                    "Urgency": "high",
                    "TTL": "3600",
                },
                notification=messaging.WebpushNotification(
                    title=title,
                    body=body,
                    icon=f"{frontend_url}/icons/icon-192.png",
                    badge=f"{frontend_url}/icons/badge-72.png",
                    tag=f"taskflow-{reminder_id or task_id or 'general'}",
                    renotify=True,
                    require_interaction=True,
                    actions=actions if actions else None,
                    data={**data, "clickUrl": link_url},
                ),
                fcm_options=fcm_options,
            ),
        )

        try:
            messaging.send(message)
            sent_count += 1
            if doc_id != "direct":
                db.collection("users").document(user_id).collection(
                    "notificationTokens"
                ).document(doc_id).set({"lastUsedAt": utc_now()}, merge=True)
        except Exception as exc:
            failed_count += 1
            logger.warning("FCM send failed for user=%s token_doc=%s: %s", user_id, doc_id, exc)
            if doc_id != "direct" and _is_unregistered_error(exc):
                deactivate_token(db, user_id, doc_id, str(exc))
                removed_count += 1

    return {
        "sent": sent_count,
        "failed": failed_count,
        "removedTokens": removed_count,
    }
