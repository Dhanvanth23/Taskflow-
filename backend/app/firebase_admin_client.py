"""Firebase Admin SDK initialization, Firestore client, and Auth verification."""

import json
import os
from typing import Any, Dict, Optional

import firebase_admin
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from firebase_admin import auth, credentials, firestore

from .config import get_settings

_security = HTTPBearer(auto_error=False)


def init_firebase() -> firebase_admin.App:
    """Initialize Firebase Admin SDK once from env JSON string, file path, or ADC."""
    if firebase_admin._apps:
        return firebase_admin.get_app()

    settings = get_settings()
    cred: Optional[credentials.Base] = None

    if settings.firebase_service_account_json.strip():
        info = json.loads(settings.firebase_service_account_json)
        cred = credentials.Certificate(info)
    elif settings.firebase_service_account_path.strip():
        path = settings.firebase_service_account_path.strip()
        if not os.path.exists(path):
            raise RuntimeError(f"Firebase service account file not found: {path}")
        cred = credentials.Certificate(path)

    options: Dict[str, Any] = {}
    if settings.firebase_project_id.strip():
        options["projectId"] = settings.firebase_project_id.strip()

    if cred is not None:
        return firebase_admin.initialize_app(cred, options or None)
    return firebase_admin.initialize_app(options=options or None)


def get_db() -> Any:
    """Return Firestore client, ensuring Firebase Admin is initialized."""
    init_firebase()
    return firestore.client()


def verify_id_token(token: str) -> Dict[str, Any]:
    """Verify a Firebase ID token and return decoded claims."""
    init_firebase()
    return auth.verify_id_token(token)


async def get_current_user(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(_security),
) -> Dict[str, Any]:
    """FastAPI dependency that authenticates requests using Firebase ID tokens."""
    if creds is None or not creds.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Missing Bearer token.",
        )
    try:
        decoded = verify_id_token(creds.credentials)
        uid = decoded.get("uid")
        if not uid:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authentication token.",
            )
        return decoded
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authentication token.",
        ) from exc
