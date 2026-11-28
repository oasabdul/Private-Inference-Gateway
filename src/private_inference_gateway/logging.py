"""Structured logging with mandatory context fields and secret-safe output."""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import UTC, datetime
from typing import Any

from . import SERVICE_NAME, __version__

_RESERVED = {
    "name",
    "msg",
    "args",
    "levelname",
    "levelno",
    "pathname",
    "filename",
    "module",
    "exc_info",
    "exc_text",
    "stack_info",
    "lineno",
    "funcName",
    "created",
    "msecs",
    "relativeCreated",
    "thread",
    "threadName",
    "processName",
    "process",
    "taskName",
    "message",
    "asctime",
    "service",
    "version",
    "timestamp",
}

_FIELD_ORDER = (
    "timestamp",
    "level",
    "service",
    "version",
    "message",
    "request_id",
    "tenant_id",
    "model",
    "event_id",
    "node_id",
    "error_type",
    "upstream",
    "key_id",
    "status_code",
    "code",
    "latency_ms",
    "duration_ms",
    "method",
    "path",
    "streaming",
    "reason",
    "scope",
    "healthy",
    "host",
    "port",
    "auth_mode",
    "rate_limit_backend",
    "model_aliases",
    "upstreams",
)


class JsonFormatter(logging.Formatter):
    """Emit one JSON object per line, omitting values that are not JSON-safe."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname.lower(),
            "service": getattr(record, "service", SERVICE_NAME),
            "version": getattr(record, "version", __version__),
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["error_type"] = getattr(record, "error_type", "unhandled_exception")
            payload["stack_trace"] = self.formatException(record.exc_info)
        for key, value in record.__dict__.items():
            if key in _RESERVED or key.startswith("_") or value is None:
                continue
            if key == "stack_trace":
                continue
            if isinstance(value, (str, int, float, bool)) or value is None:
                payload[key] = value
            elif isinstance(value, (list, tuple)) and all(
                isinstance(item, (str, int, float, bool)) for item in value
            ):
                payload[key] = list(value)
        ordered: dict[str, Any] = {}
        for key in _FIELD_ORDER:
            if key in payload:
                ordered[key] = payload.pop(key)
        ordered.update(payload)
        return json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))


class TextFormatter(logging.Formatter):
    """Human-readable development format; never receives request bodies."""

    def format(self, record: logging.LogRecord) -> str:
        timestamp = (
            datetime.fromtimestamp(record.created, tz=UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        base = (
            f"{timestamp} {record.levelname.lower():7s} "
            f"{getattr(record, 'service', SERVICE_NAME)} "
            f"{record.getMessage()}"
        )
        extras = []
        for key, value in record.__dict__.items():
            if key in _RESERVED or key.startswith("_") or value is None:
                continue
            if isinstance(value, (str, int, float, bool)):
                extras.append(f"{key}={value}")
        if record.exc_info:
            base += "\n" + self.formatException(record.exc_info)
        return base + (" " + " ".join(extras) if extras else "")


def configure_logging(
    *,
    level: str | None = None,
    log_format: str | None = None,
    service: str | None = None,
    version: str | None = None,
    stream: Any | None = None,
) -> None:
    """Configure process logging, preferring CLI values over environment values."""
    configured_level = (level or os.environ.get("PAI_LOG_LEVEL") or "info").lower()
    configured_format = (log_format or os.environ.get("PAI_LOG_FORMAT") or "json").lower()
    if configured_level not in {"debug", "info", "warning", "error", "critical"}:
        configured_level = "info"
    if configured_format not in {"json", "text"}:
        configured_format = "json"

    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter() if configured_format == "json" else TextFormatter())

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(configured_level.upper())

    logging.captureWarnings(True)
    # Upstream libraries can log request headers at DEBUG, including Authorization.
    # Keep them at WARNING regardless of the gateway log level.
    for noisy in ("httpx", "httpcore", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    service = service or os.environ.get("PAI_SERVICE_NAME") or SERVICE_NAME
    version = version or __version__
    old_factory = logging.getLogRecordFactory()

    def record_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = old_factory(*args, **kwargs)
        record.service = service
        record.version = version
        return record

    logging.setLogRecordFactory(record_factory)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)