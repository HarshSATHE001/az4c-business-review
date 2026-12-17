"""Provider-backed JSON model calls with redacted run metadata."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ModelConfigurationError(RuntimeError):
    """Raised when a configured provider cannot be used."""


class ModelCallError(RuntimeError):
    """Raised when a provider call fails or returns invalid JSON."""


_AUDIT_LOCK = threading.Lock()


@dataclass(frozen=True)
class ModelSettings:
    provider: str
    model: str
    api_key: str
    endpoint: str

    @classmethod
    def from_env(cls, role: str, *, provider_override: str | None = None,
                 model_override: str | None = None) -> "ModelSettings":
        if provider_override:
            provider = provider_override.strip().lower()
        else:
            configured = os.environ.get(f"{role.upper()}_PROVIDER", "").strip().lower()
            if configured:
                provider = configured
            elif role == "orchestrator":
                provider = "groq" if os.environ.get("GROQ_API_KEY") else "gemini"
            else:
                provider = "gemini" if os.environ.get("GEMINI_API_KEY") else "groq"

        if provider == "groq":
            api_key = os.environ.get("GROQ_API_KEY", "").strip()
            base_url = os.environ.get("GROQ_BASE_URL", "").strip()
            model = model_override or os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
            endpoint_path = "/openai/v1/chat/completions"
        elif provider == "gemini":
            api_key = os.environ.get("GEMINI_API_KEY", "").strip()
            base_url = os.environ.get("GEMINI_BASE_URL", "").strip()
            model = model_override or os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
            endpoint_path = "/v1beta/openai/chat/completions"
        else:
            raise ModelConfigurationError(
                f"Unsupported {role} provider {provider!r}; choose groq or gemini."
            )

        if not api_key:
            raise ModelConfigurationError(
                f"No API key configured for {provider}. Add it to code/.env "
                "using the matching variable in code/.env.example."
            )
        if not base_url:
            raise ModelConfigurationError(
                f"No base URL configured for {provider}. Set it in code/.env."
            )
        return cls(provider, model, api_key, base_url.rstrip("/") + endpoint_path)


class ModelClient:
    def __init__(self, settings: ModelSettings, audit_path: Path, timeout: float = 60.0):
        self.settings = settings
        self.audit_path = audit_path
        self.timeout = timeout

    @classmethod
    def from_env(cls, role: str, audit_path: Path, *,
                 provider_override: str | None = None,
                 model_override: str | None = None) -> "ModelClient":
        return cls(
            ModelSettings.from_env(
                role, provider_override=provider_override, model_override=model_override
            ),
            audit_path,
        )

    def complete_json(self, *, agent: str, system_prompt: str, payload: dict[str, Any],
                      trace_id: str) -> dict[str, Any]:
        body = json.dumps({
            "model": self.settings.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ],
        }).encode("utf-8")
        request = urllib.request.Request(
            self.settings.endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {self.settings.api_key}",
                "Content-Type": "application/json",
                "User-Agent": "az4c-business-review/1.0",
            },
            method="POST",
        )

        last_error: Exception | None = None
        for attempt in range(1, 3):
            started = time.monotonic()
            status_code: int | None = None
            usage: dict[str, int] = {}
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    status_code = response.status
                    response_body = response.read().decode("utf-8")
                data = json.loads(response_body)
                message = data["choices"][0]["message"]["content"]
                if isinstance(message, list):
                    message = "".join(
                        part.get("text", "") for part in message if isinstance(part, dict)
                    )
                if not isinstance(message, str):
                    raise ValueError("provider returned no text content")
                parsed = self._parse_json(message)
                raw_usage = data.get("usage", {})
                usage = {
                    key: int(raw_usage.get(key, 0) or 0)
                    for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                }
                self._write_audit({
                    "trace_id": trace_id,
                    "agent": agent,
                    "provider": self.settings.provider,
                    "model": self.settings.model,
                    "attempt": attempt,
                    "status": "ok",
                    "http_status": status_code,
                    "duration_ms": round((time.monotonic() - started) * 1000, 2),
                    **usage,
                })
                return parsed
            except urllib.error.HTTPError as error:
                status_code = error.code
                retryable = status_code == 429 or status_code >= 500
                provider_error_code, provider_error_message = self._provider_error_details(error)
                last_error = ModelCallError(
                    f"{self.settings.provider} returned HTTP {status_code} for agent {agent}."
                    + (f" {provider_error_code}:" if provider_error_code else "")
                    + (f" {provider_error_message}" if provider_error_message else "")
                )
                self._write_audit({
                    "trace_id": trace_id,
                    "agent": agent,
                    "provider": self.settings.provider,
                    "model": self.settings.model,
                    "attempt": attempt,
                    "status": "error",
                    "http_status": status_code,
                    "provider_error_code": provider_error_code,
                    "provider_error_message": provider_error_message,
                    "error_type": type(error).__name__,
                    "duration_ms": round((time.monotonic() - started) * 1000, 2),
                })
                if not retryable or attempt == 2:
                    raise last_error from error
            except (urllib.error.URLError, TimeoutError) as error:
                last_error = ModelCallError(
                    f"Could not reach {self.settings.provider} for agent {agent}."
                )
                self._write_audit({
                    "trace_id": trace_id,
                    "agent": agent,
                    "provider": self.settings.provider,
                    "model": self.settings.model,
                    "attempt": attempt,
                    "status": "error",
                    "error_type": type(error).__name__,
                    "duration_ms": round((time.monotonic() - started) * 1000, 2),
                })
                if attempt == 2:
                    raise last_error from error
            except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as error:
                self._write_audit({
                    "trace_id": trace_id,
                    "agent": agent,
                    "provider": self.settings.provider,
                    "model": self.settings.model,
                    "attempt": attempt,
                    "status": "invalid_response",
                    "http_status": status_code,
                    "error_type": type(error).__name__,
                    "duration_ms": round((time.monotonic() - started) * 1000, 2),
                })
                raise ModelCallError(
                    f"{self.settings.provider} returned an invalid response for agent {agent}."
                ) from error
            time.sleep(min(2.0, 0.5 * (2 ** (attempt - 1))))

        raise last_error or ModelCallError(f"Model call failed for agent {agent}.")

    @staticmethod
    def _parse_json(content: str) -> dict[str, Any]:
        text = content.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines).strip()
            if text.lower().startswith("json"):
                text = text[4:].lstrip()
        value = json.loads(text)
        if not isinstance(value, dict):
            raise ValueError("JSON response must be an object")
        return value

    def _provider_error_details(self, error: urllib.error.HTTPError
                                ) -> tuple[str | None, str | None]:
        raw_body = error.read().decode("utf-8", errors="replace")
        try:
            response = json.loads(raw_body)
        except json.JSONDecodeError:
            response = {}
        detail = response.get("error", response) if isinstance(response, dict) else {}
        if isinstance(detail, str):
            code = None
            message = detail
        elif isinstance(detail, dict):
            code_value = detail.get("code") or detail.get("type") or detail.get("status")
            code = self._sanitize_error_text(str(code_value), 100) if code_value is not None else None
            message_value = detail.get("message") or detail.get("detail")
            message = str(message_value) if message_value is not None else raw_body.strip()
        else:
            code = None
            message = raw_body.strip()
        if not message:
            return code, None
        return code, self._sanitize_error_text(message, 300)

    def _sanitize_error_text(self, text: str, limit: int) -> str:
        if self.settings.api_key:
            text = text.replace(self.settings.api_key, "[REDACTED]")
        text = re.sub(r"(?i)bearer\s+\S+", "Bearer [REDACTED]", text)
        text = re.sub(
            r"\b(?:gsk_[A-Za-z0-9_-]{12,}|AIza[A-Za-z0-9_-]{20,})\b",
            "[REDACTED]",
            text,
        )
        return text[:limit]

    def _write_audit(self, record: dict[str, Any]) -> None:
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False)
        with _AUDIT_LOCK:
            with self.audit_path.open("a", encoding="utf-8") as audit_file:
                audit_file.write(line + "\n")
