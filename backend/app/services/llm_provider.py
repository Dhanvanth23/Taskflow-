"""Modular Gemini LLM provider using the official Gemini REST API via httpx."""

import logging
import time
from typing import Any, Dict, List, Optional

import httpx

from ..config import get_settings

logger = logging.getLogger(__name__)


class LLMUnavailableError(RuntimeError):
    """Raised when the LLM provider is unconfigured, rate-limited, or unreachable."""


class GeminiProvider:
    """Gemini generateContent client with native function-calling support."""

    BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
    ) -> None:
        settings = get_settings()
        self.api_key = (api_key if api_key is not None else settings.gemini_api_key).strip()
        self.model = (model if model is not None else settings.gemini_model).strip() or "gemini-3.8-flash"
        self.timeout = timeout_seconds or settings.gemini_timeout_seconds

    def is_configured(self) -> bool:
        return bool(self.api_key and self.api_key != "your-gemini-api-key")

    def generate_with_tools(
        self,
        *,
        system_prompt: str,
        contents: List[Dict[str, Any]],
        function_declarations: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Call Gemini generateContent and return the parsed first candidate message."""
        if not self.is_configured():
            raise LLMUnavailableError("GEMINI_API_KEY is not configured.")

        models_to_try: List[str] = [self.model]
        for fb in ("gemini-3.1-flash-lite-preview", "gemini-2.5-flash-lite", "gemini-2.0-flash"):
            if fb not in models_to_try:
                models_to_try.append(fb)

        payload: Dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 600,
            },
        }
        if function_declarations:
            payload["tools"] = [{"functionDeclarations": function_declarations}]

        last_err: Optional[Exception] = None
        resp: Optional[httpx.Response] = None

        for model_name in models_to_try:
            url = f"{self.BASE_URL}/{model_name}:generateContent"
            for attempt in range(2):
                try:
                    with httpx.Client(timeout=self.timeout) as client:
                        resp = client.post(url, params={"key": self.api_key}, json=payload)
                except httpx.TimeoutException as exc:
                    last_err = LLMUnavailableError("Gemini API request timed out.")
                    if attempt == 0:
                        time.sleep(0.8)
                        continue
                    break
                except httpx.HTTPError as exc:
                    raise LLMUnavailableError(f"Gemini API network error: {exc}") from exc

                if resp.status_code in (429, 503):
                    last_err = LLMUnavailableError(
                        f"Gemini API error ({resp.status_code}): {resp.text[:300]}"
                    )
                    if attempt == 0:
                        time.sleep(1.0)
                        continue
                    break  # try next fallback model
                if resp.status_code == 404:
                    last_err = LLMUnavailableError(
                        f"Gemini API error (404): {resp.text[:300]}"
                    )
                    break  # try next fallback model
                if resp.status_code >= 400:
                    raise LLMUnavailableError(
                        f"Gemini API error ({resp.status_code}): {resp.text[:300]}"
                    )
                # Success!
                last_err = None
                break
            if last_err is None and resp is not None and resp.status_code < 400:
                break

        if last_err is not None or resp is None:
            raise last_err or LLMUnavailableError("Gemini API unavailable.")

        try:
            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                raise LLMUnavailableError("Gemini returned no candidates.")
            content = candidates[0].get("content") or {}
            parts = content.get("parts") or []
            return {"role": content.get("role", "model"), "parts": parts}
        except LLMUnavailableError:
            raise
        except Exception as exc:
            raise LLMUnavailableError(f"Malformed Gemini response: {exc}") from exc
