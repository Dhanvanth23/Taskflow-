"""Device registration, push status, and rate-limited test notification endpoints."""

import hashlib
import time
from collections import defaultdict, deque
from typing import Any, Deque, Dict

from fastapi import APIRouter, Depends, HTTPException, status

from ..config import get_settings
from ..firebase_admin_client import get_current_user, get_db
from ..models import (
    DeviceRegisterRequest,
    DeviceUnregisterRequest,
    TestNotificationRequest,
)
from ..services.fcm_service import (
    build_task_reminder_payload,
    get_active_tokens,
    send_push_to_user,
)
from ..timezone_utils import utc_now

router = APIRouter(prefix="/api/notifications", tags=["notifications"])

# Sliding-window per-user rate limiter for /test
_test_rate_buckets: Dict[str, Deque[float]] = defaultdict(deque)


def _token_doc_id(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]


def _check_rate_limit(user_id: str, max_per_minute: int) -> None:
    now = time.monotonic()
    bucket = _test_rate_buckets[user_id]
    while bucket and now - bucket[0] > 60.0:
        bucket.popleft()
    if len(bucket) >= max_per_minute:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many test notifications requested. Please wait a minute and try again.",
        )
    bucket.append(now)


@router.post("/register-device")
def register_device(
    body: DeviceRegisterRequest,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Register or refresh an FCM device token for the authenticated user."""
    user_id = user["uid"]
    now = utc_now()
    doc_id = body.deviceId or _token_doc_id(body.token)

    ref = (
        db.collection("users")
        .document(user_id)
        .collection("notificationTokens")
        .document(doc_id)
    )
    existing = ref.get()
    created_at = (existing.to_dict() or {}).get("createdAt", now) if existing.exists else now

    ref.set(
        {
            "token": body.token,
            "platform": body.platform,
            "browser": body.browser,
            "deviceId": doc_id,
            "active": True,
            "createdAt": created_at,
            "lastUsedAt": now,
            "updatedAt": now,
        },
        merge=True,
    )

    return {
        "status": "registered",
        "deviceId": doc_id,
        "active": True,
        "message": "Device registered for push notifications.",
    }


@router.post("/unregister-device")
def unregister_device(
    body: DeviceUnregisterRequest,
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Deactivate a device token for the authenticated user."""
    user_id = user["uid"]
    now = utc_now()
    tokens_ref = db.collection("users").document(user_id).collection("notificationTokens")

    deactivated = 0
    if body.deviceId:
        doc_ref = tokens_ref.document(body.deviceId)
        if doc_ref.get().exists:
            doc_ref.set({"active": False, "updatedAt": now}, merge=True)
            deactivated += 1
    elif body.token:
        doc_id = _token_doc_id(body.token)
        doc_ref = tokens_ref.document(doc_id)
        if doc_ref.get().exists:
            doc_ref.set({"active": False, "updatedAt": now}, merge=True)
            deactivated += 1
        else:
            matches = tokens_ref.where("token", "==", body.token).stream()
            for doc in matches:
                doc.reference.set({"active": False, "updatedAt": now}, merge=True)
                deactivated += 1
    else:
        for doc in tokens_ref.where("active", "==", True).stream():
            doc.reference.set({"active": False, "updatedAt": now}, merge=True)
            deactivated += 1

    return {
        "status": "unregistered",
        "deactivatedCount": deactivated,
        "message": "Push notifications disabled for this device.",
    }


@router.post("/test")
def send_test_notification(
    body: TestNotificationRequest = TestNotificationRequest(),
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Send a test push notification to the authenticated user's registered devices."""
    settings = get_settings()
    user_id = user["uid"]
    _check_rate_limit(user_id, settings.test_notification_rate_limit_per_minute)

    payload = build_task_reminder_payload(
        task_id="test",
        user_id=user_id,
        task_title="Test Notification",
        reminder_id="test",
        notification_type="test",
        action_type="test",
    )

    result = send_push_to_user(
        db,
        user_id=user_id,
        title="TaskFlow – Test Notification",
        body="Push notifications are working on this device!",
        data=payload,
        include_actions=False,
        target_token=body.token,
    )

    if result.get("sent", 0) == 0:
        reason = result.get("reason", "")
        if reason == "no_active_tokens":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No active device registered. Click Enable Notifications first.",
            )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to deliver test notification. Please re-enable notifications.",
        )

    now = utc_now()
    db.collection("users").document(user_id).set(
        {"lastSuccessfulNotificationTestAt": now},
        merge=True,
    )

    return {
        "status": "sent",
        "sent": result["sent"],
        "removedTokens": result.get("removedTokens", 0),
        "testedAt": now.isoformat(),
        "message": "Test notification sent successfully.",
    }


@router.get("/status")
def get_notification_status(
    user: Dict[str, Any] = Depends(get_current_user),
    db: Any = Depends(get_db),
) -> Dict[str, Any]:
    """Return device registration status and last successful test timestamp."""
    user_id = user["uid"]
    active_tokens = get_active_tokens(db, user_id)
    user_doc = db.collection("users").document(user_id).get()
    user_data = user_doc.to_dict() if user_doc.exists else {}
    last_test = user_data.get("lastSuccessfulNotificationTestAt")

    devices = [
        {
            "deviceId": doc_id,
            "platform": data.get("platform", "web"),
            "browser": data.get("browser", "unknown"),
            "lastUsedAt": data.get("lastUsedAt").isoformat()
            if hasattr(data.get("lastUsedAt"), "isoformat")
            else data.get("lastUsedAt"),
        }
        for doc_id, data in active_tokens
    ]

    return {
        "registered": len(devices) > 0,
        "activeDeviceCount": len(devices),
        "devices": devices,
        "lastSuccessfulTestAt": last_test.isoformat()
        if hasattr(last_test, "isoformat")
        else last_test,
    }
