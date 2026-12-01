"""Layer 0 Cross-Cutting Observability: Thread-Safe Event Bus & Model Usage Telemetry.

Security invariant:
- NEVER stores or emits raw API keys, app secrets, bearer tokens, or private credentials.
- All payloads pass through recursive key/pattern redaction before entering the ring buffer
  or being dispatched to desktop UI subscribers.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

_SENSITIVE_KEY_TOKENS = (
    "api_key",
    "app_secret",
    "secret",
    "password",
    "authorization",
    "access_token",
    "bearer",
    "private_key",
)

_SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.IGNORECASE),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bcli_[A-Za-z0-9]{10,}\b"),
)


def redact_text(text: str) -> str:
    """Mask accidental secret tokens inside free-form strings."""
    if not text:
        return ""
    out = text
    for pat in _SECRET_VALUE_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def sanitize_payload(value: Any) -> Any:
    """Recursively strip/mask secrets from event payloads."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            k_str = str(k)
            k_low = k_str.lower()
            if any(tok in k_low for tok in _SENSITIVE_KEY_TOKENS):
                cleaned[k_str] = "[REDACTED]"
            else:
                cleaned[k_str] = sanitize_payload(v)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [sanitize_payload(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


@dataclass(slots=True)
class RuntimeEvent:
    seq: int
    kind: str  # "feishu_in" | "feishu_out" | "service_state" | "model_call" | "approval_pending" | "log_line"
    timestamp: float
    time_str: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ModelUsageStats:
    total_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    last_tier: str = ""
    last_model: str = ""
    last_elapsed_ms: float = 0.0
    last_timestamp: str = ""
    per_model_calls: dict[str, int] = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class RuntimeEventBus:
    """Thread-safe ring-buffered event bus connecting Layers 0-4 to the desktop control center."""

    def __init__(self, max_events: int = 500) -> None:
        self.max_events = max(16, int(max_events))
        self._lock = threading.RLock()
        self._events: deque[RuntimeEvent] = deque(maxlen=self.max_events)
        self._subscribers: list[Callable[[RuntimeEvent], None]] = []
        self._seq: int = 0
        self._stats = ModelUsageStats()

    def emit(self, kind: str, **payload: Any) -> RuntimeEvent:
        now = time.time()
        time_str = time.strftime("%H:%M:%S", time.localtime(now))
        safe_payload = sanitize_payload(dict(payload))

        with self._lock:
            self._seq += 1
            ev = RuntimeEvent(
                seq=self._seq,
                kind=str(kind or "unknown"),
                timestamp=now,
                time_str=time_str,
                payload=safe_payload,
            )
            self._events.append(ev)

            if ev.kind == "model_call":
                model = str(safe_payload.get("model") or "")
                tier = str(safe_payload.get("tier") or "")
                ptok = max(0, int(safe_payload.get("prompt_tokens") or 0))
                ctok = max(0, int(safe_payload.get("completion_tokens") or 0))
                elapsed_ms = float(safe_payload.get("elapsed_ms") or 0.0)
                self._stats.total_calls += 1
                self._stats.prompt_tokens += ptok
                self._stats.completion_tokens += ctok
                self._stats.last_tier = tier
                self._stats.last_model = model
                self._stats.last_elapsed_ms = elapsed_ms
                self._stats.last_timestamp = time_str
                if model:
                    self._stats.per_model_calls[model] = self._stats.per_model_calls.get(model, 0) + 1

            subs = list(self._subscribers)

        for cb in subs:
            try:
                cb(ev)
            except Exception:
                pass
        return ev

    def subscribe(self, callback: Callable[[RuntimeEvent], None]) -> Callable[[], None]:
        with self._lock:
            if callback not in self._subscribers:
                self._subscribers.append(callback)

        def _unsubscribe() -> None:
            with self._lock:
                try:
                    self._subscribers.remove(callback)
                except ValueError:
                    pass

        return _unsubscribe

    def recent(self, limit: int = 200, *, kind: str | None = None) -> list[RuntimeEvent]:
        with self._lock:
            items = list(self._events)
        if kind is not None:
            items = [e for e in items if e.kind == kind]
        if limit > 0 and len(items) > limit:
            return items[-limit:]
        return items

    def get_model_stats(self) -> ModelUsageStats:
        with self._lock:
            return ModelUsageStats(
                total_calls=self._stats.total_calls,
                prompt_tokens=self._stats.prompt_tokens,
                completion_tokens=self._stats.completion_tokens,
                last_tier=self._stats.last_tier,
                last_model=self._stats.last_model,
                last_elapsed_ms=self._stats.last_elapsed_ms,
                last_timestamp=self._stats.last_timestamp,
                per_model_calls=dict(self._stats.per_model_calls),
            )

    def reset_model_stats(self) -> None:
        with self._lock:
            self._stats = ModelUsageStats()

    def clear(self) -> None:
        with self._lock:
            self._events.clear()


class EventBusLogHandler(logging.Handler):
    """Bridges Python logging records into RuntimeEventBus (`log_line`) with redaction."""

    def __init__(self, event_bus: RuntimeEventBus, level: int = logging.INFO) -> None:
        super().__init__(level=level)
        self._bus = event_bus

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record) if self.formatter else record.getMessage()
            self._bus.emit(
                "log_line",
                level=record.levelname,
                logger_name=record.name,
                message=msg,
            )
        except Exception:
            pass
