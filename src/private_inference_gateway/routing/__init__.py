"""Routing and upstream health management."""

from __future__ import annotations

from .backends import (
    CHAT_PATH,
    COMPLETIONS_PATH,
    PASSTHROUGH_BACKENDS,
    ensure_backend_supported,
    join_upstream_url,
)
from .health import HealthChecker
from .registry import UpstreamRegistry, UpstreamRuntime
from .selector import UpstreamSelector

__all__ = [
    "CHAT_PATH",
    "COMPLETIONS_PATH",
    "PASSTHROUGH_BACKENDS",
    "HealthChecker",
    "UpstreamRegistry",
    "UpstreamRuntime",
    "UpstreamSelector",
    "ensure_backend_supported",
    "join_upstream_url",
]