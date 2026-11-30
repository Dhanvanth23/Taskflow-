"""One-shot reminder worker for GitHub Actions (no APScheduler or daemon required).

Reuses TaskFlow's shared backend services (`app.firebase_admin_client`,
`app.services.reminder_service`) to process due reminders atomically via Firestore.
"""

import logging
import os
import sys
from pathlib import Path

_WORKER_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = Path(os.environ.get("BACKEND_MODULE_PATH", _WORKER_DIR.parent / "backend"))
if _BACKEND_DIR.exists() and str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.firebase_admin_client import get_db, init_firebase  # noqa: E402
from app.services.reminder_service import process_due_reminders  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("taskflow.actions_worker")


def main() -> int:
    has_json = bool(os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip())
    has_path = bool(os.getenv("FIREBASE_SERVICE_ACCOUNT_PATH", "").strip())
    if not has_json and not has_path:
        logger.error(
            "Missing Firebase credentials: set FIREBASE_SERVICE_ACCOUNT_JSON (or FIREBASE_SERVICE_ACCOUNT_PATH)."
        )
        return 1

    try:
        init_firebase()
        db = get_db()
        stats = process_due_reminders(db, limit=100)
        logger.info(
            "Reminder run finished: checked=%d sent=%d skipped=%d failed=%d",
            stats["checked"],
            stats["sent"],
            stats["skipped"],
            stats["failed"],
        )
        return 0
    except Exception as exc:
        logger.exception("Reminder worker failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
