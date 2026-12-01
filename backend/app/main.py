"""FastAPI application entry point for TaskFlow API."""

import logging
import os
import threading

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import get_settings
from .firebase_admin_client import get_db, init_firebase
from .routers import agent, assistant, dashboard, leetcode, notifications, reminders, tasks
from .services.reminder_service import process_due_reminders

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

settings = get_settings()

app = FastAPI(
    title="TaskFlow API",
    version="1.0.0",
    description="TaskFlow REST API for tasks, FCM device registration, and accountability reminders.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_origin_regex=r"https://taskflow-.*\.vercel\.app",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


_stop_poller = threading.Event()


def _reminder_poller_loop() -> None:
    """Lightweight in-process reminder poller while the API server is awake.

    Safe alongside GitHub Actions `worker/run_once.py` because Firestore transactions
    atomically claim each due reminder job.
    """
    interval = max(10, settings.scheduler_poll_interval_seconds)
    while not _stop_poller.wait(interval):
        try:
            db = get_db()
            stats = process_due_reminders(db, limit=50)
            if stats.get("sent", 0) > 0:
                logging.getLogger(__name__).info(
                    "In-process poller sent %d reminder(s).", stats["sent"]
                )
        except Exception as exc:
            logging.getLogger(__name__).debug("In-process reminder poll skipped: %s", exc)


@app.on_event("startup")
def on_startup() -> None:
    try:
        init_firebase()
        if os.getenv("ENABLE_IN_PROCESS_REMINDER_POLLER", "true").lower() == "true":
            t = threading.Thread(target=_reminder_poller_loop, daemon=True, name="reminder-poller")
            t.start()
    except Exception as exc:
        # Allow API to boot cleanly in environments before credentials are mounted;
        # endpoints requiring Firebase will surface clear errors until configured.
        logging.getLogger(__name__).warning("Firebase Admin deferred init: %s", exc)


@app.on_event("shutdown")
def on_shutdown() -> None:
    _stop_poller.set()


@app.get("/health")
def health_check() -> dict:
    return {
        "status": "ok",
        "service": "taskflow-api",
        "timezone": settings.timezone,
    }


app.include_router(notifications.router)
app.include_router(reminders.router)
app.include_router(tasks.router)
app.include_router(agent.router)
app.include_router(assistant.router)
app.include_router(dashboard.router)
app.include_router(leetcode.router)
