"""Structured JSONL audit logger with secret redaction and immediate flush."""

from __future__ import annotations

import os
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

_SECRET_KEY_TOKENS = (
    "password",
    "passwd",
    "token",
    "secret",
    "auth_key",
    "priv_key",
    "api_key",
    "community",
)


def _is_secret_key(key: str) -> bool:
    lowered = key.lower()
    return any(tok in lowered for tok in _SECRET_KEY_TOKENS)


def _redact_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        redacted: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_secret_key(key_str):
                redacted[key_str] = "***REDACTED***"
            else:
                redacted[key_str] = _redact_value(v)
        return redacted
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_value(item) for item in value]
    return value


class AuditRecord(BaseModel):
    """Single immutable audit event serialized as one JSON line."""

    audit_id: str = Field(default_factory=lambda: uuid4().hex)
    timestamp_utc: datetime = Field(default_factory=lambda: datetime.now(UTC))
    mode: Literal["mock", "live"]
    tool: str = Field(min_length=1)
    device_id: str = Field(min_length=1)
    target_id: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    outcome: Literal["success", "denied", "error"]
    message: str


def resolve_audit_log_path(log_path: Path | str | None = None) -> Path:
    """Resolve JSONL audit log path from explicit arg, env var, or XDG state default."""
    if log_path is not None:
        return Path(log_path).expanduser()
    env_path = os.environ.get("POWERBENCH_AUDIT_LOG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / ".local" / "state" / "powerbench-mcp" / "audit.jsonl"


class AuditLogger:
    """Thread-safe, immediately-flushed JSONL audit writer and recent-event reader."""

    def __init__(self, log_path: Path | str | None = None) -> None:
        self.path: Path = resolve_audit_log_path(log_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def log(
        self,
        *,
        mode: Literal["mock", "live"],
        tool: str,
        device_id: str,
        target_id: str | None = None,
        parameters: Mapping[str, Any] | None = None,
        outcome: Literal["success", "denied", "error"],
        message: str,
    ) -> AuditRecord:
        """Append one redacted JSONL audit record and flush immediately."""
        redacted_params = _redact_value(dict(parameters or {}))
        record = AuditRecord(
            mode=mode,
            tool=tool,
            device_id=device_id,
            target_id=target_id,
            parameters=redacted_params,
            outcome=outcome,
            message=message,
        )
        line = record.model_dump_json()
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()
        return record

    def read_recent(self, limit: int = 50) -> list[AuditRecord]:
        """Return up to `limit` most recent audit records in chronological order."""
        if limit <= 0:
            return []
        with self._lock:
            if not self.path.is_file():
                return []
            lines = [
                ln.strip()
                for ln in self.path.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
        tail = lines[-limit:]
        return [AuditRecord.model_validate_json(ln) for ln in tail]


__all__ = ["AuditLogger", "AuditRecord", "resolve_audit_log_path"]
