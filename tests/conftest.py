"""Pytest fixtures shared across unit and in-process integration tests."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from private_inference_gateway.logging import JsonFormatter
from tests.mock_upstream import STATE


class ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []
        self.setFormatter(JsonFormatter())

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


@pytest.fixture(autouse=True)
def reset_mock_state() -> Iterator[None]:
    STATE.reset()
    yield
    STATE.reset()


@pytest.fixture
def log_capture() -> Iterator[list[str]]:
    handler = ListHandler()
    logger = logging.getLogger("private_inference_gateway")
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield handler.messages
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)