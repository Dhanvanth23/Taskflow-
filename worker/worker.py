"""Persistent background reminder worker using APScheduler + Firestore.

Shares backend service modules (`app.config`, `app.firebase_admin_client`,
`app.services.reminder_service`) without duplicating business logic.
"""

import logging
import os
import signal
import sys
from pathlib import Path

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.interval import IntervalTrigger

# Ensure shared backend `app` package is importable whether run from repo root or worker/
_WORKER_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = Path(os.environ.get("BACKEND_MODULE_PATH", _WORKER_DIR.parent / "backend"))
if _BACKEND_DIR.exists() and str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.config import get_settings  # noqa: E402
from app.firebase_admin_client import get_db, init_firebase  # noqa: E402
from app.services.reminder_service import process_due_reminders  # noqa: E402
from app.timezone_utils import get_tz  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("taskflow.worker")


def run_reminder_poll() -> None:
    """Poll Firestore for due reminders and send FCM push notifications."""
    try:
        db = get_db()
        stats = process_due_reminders(db, limit=50)
        if stats["checked"] > 0:
            logger.info(
                "Reminder poll completed: checked=%d sent=%d skipped=%d failed=%d",
                stats["checked"],
                stats["sent"],
                stats["skipped"],
                stats["failed"],
            )
    except Exception as exc:
        logger.exception("Reminder poll cycle failed: %s", exc)


def main() -> None:
    settings = get_settings()
    tz = get_tz(settings.timezone)
    logger.info(
        "Starting TaskFlow reminder worker (timezone=%s, poll_interval=%ds)",
        settings.timezone,
        settings.scheduler_poll_interval_seconds,
    )

    init_firebase()

    # Run once immediately on startup to catch any missed reminders from downtime
    run_reminder_poll()

    scheduler = BlockingScheduler(
        timezone=tz,
        job_defaults={
            "coalesce": True,
            "max_instances": 1,
            "misfire_grace_time": 300,
        },
    )
    scheduler.add_job(
        run_reminder_poll,
        trigger=IntervalTrigger(seconds=settings.scheduler_poll_interval_seconds, timezone=tz),
        id="taskflow_due_reminder_poll",
        replace_existing=True,
    )

    def _shutdown(signum: int, _frame: object) -> None:
        logger.info("Received signal %s; shutting down reminder worker...", signum)
        scheduler.shutdown(wait=False)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("TaskFlow reminder worker stopped.")


if __name__ == "__main__":
    main()
