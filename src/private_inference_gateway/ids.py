"""Identifier helpers shared by the gateway components."""

from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime

REQUEST_ID_RE = re.compile(r"^req_[0-9a-f]{32}$")
EVENT_ID_RE = re.compile(r"^evt_[0-9a-f]{32}$")
KEY_ID_RE = re.compile(r"^key_[0-9a-f]{32}$")
TENANT_ID_RE = re.compile(r"^tenant_[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
MODEL_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


def new_request_id() -> str:
    return f"req_{secrets.token_hex(16)}"


def new_event_id() -> str:
    return f"evt_{secrets.token_hex(16)}"


def new_key_id() -> str:
    return f"key_{secrets.token_hex(16)}"


def utc_now() -> datetime:
    return datetime.now(UTC)


def isoformat_z(value: datetime) -> str:
    """Render a timezone-aware datetime as RFC 3339 UTC with milliseconds."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")