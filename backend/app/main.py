"""FastAPI application entry point for TaskFlow API."""

import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import get_settings
from .firebase_admin_client import init_firebase
from .routers import agent, assistant, dashboard, leetcode, notifications, reminders, tasks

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


@app.on_event("startup")
def on_startup() -> None:
    try:
        init_firebase()
    except Exception as exc:
        # Allow API to boot cleanly in environments before credentials are mounted;
        # endpoints requiring Firebase will surface clear errors until configured.
        logging.getLogger(__name__).warning("Firebase Admin deferred init: %s", exc)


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
