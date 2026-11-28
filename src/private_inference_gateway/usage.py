"""Usage extraction that never estimates token counts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None
    output_tokens: int | None

    @property
    def available(self) -> bool:
        return self.input_tokens is not None or self.output_tokens is not None


def _token_count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def extract_usage(payload: Any) -> Usage | None:
    """Read provider-reported usage; return None when absent or unusable."""
    if not isinstance(payload, dict):
        return None
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None
    input_tokens = _token_count(usage.get("prompt_tokens"))
    if input_tokens is None:
        input_tokens = _token_count(usage.get("input_tokens"))
    output_tokens = _token_count(usage.get("completion_tokens"))
    if output_tokens is None:
        output_tokens = _token_count(usage.get("output_tokens"))
    if input_tokens is None and output_tokens is None:
        return None
    return Usage(input_tokens=input_tokens, output_tokens=output_tokens)