"""Application settings loaded from environment variables."""

import os
from functools import lru_cache
from typing import List

from dotenv import load_dotenv
from pydantic import BaseModel

load_dotenv()


class Settings(BaseModel):
    firebase_service_account_json: str = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "")
    firebase_service_account_path: str = os.getenv("FIREBASE_SERVICE_ACCOUNT_PATH", "")
    firebase_project_id: str = os.getenv("FIREBASE_PROJECT_ID", "")
    vapid_public_key: str = os.getenv("VAPID_PUBLIC_KEY", "")

    backend_base_url: str = os.getenv("BACKEND_BASE_URL", "http://localhost:8000")
    frontend_url: str = os.getenv("FRONTEND_URL", "http://localhost:3000")
    cors_origins: str = os.getenv("CORS_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000")

    timezone: str = os.getenv("TIMEZONE", "Asia/Kolkata")
    scheduler_poll_interval_seconds: int = int(os.getenv("SCHEDULER_POLL_INTERVAL_SECONDS", "15"))
    test_notification_rate_limit_per_minute: int = int(
        os.getenv("TEST_NOTIFICATION_RATE_LIMIT_PER_MINUTE", "5")
    )
    stale_processing_timeout_seconds: int = int(
        os.getenv("STALE_PROCESSING_TIMEOUT_SECONDS", "300")
    )

    # Level 2 AI Agent / LLM Configuration
    llm_provider: str = os.getenv("LLM_PROVIDER", "gemini")
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
    gemini_timeout_seconds: int = int(os.getenv("GEMINI_TIMEOUT_SECONDS", "20"))
    agent_max_tool_steps: int = int(os.getenv("AGENT_MAX_TOOL_STEPS", "6"))

    @property
    def cors_origin_list(self) -> List[str]:
        origins = [o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()]
        if self.frontend_url:
            clean_fe = self.frontend_url.strip().rstrip("/")
            if clean_fe and clean_fe not in origins:
                origins.append(clean_fe)
        return origins


@lru_cache
def get_settings() -> Settings:
    return Settings()
