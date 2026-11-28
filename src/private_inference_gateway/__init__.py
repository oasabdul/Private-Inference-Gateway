"""Private inference gateway package."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("private-inference-gateway")
except PackageNotFoundError:  # pragma: no cover - only when running from an unbuilt tree
    __version__ = "0.1.0"

SERVICE_NAME = "private-inference-gateway"

__all__ = ["SERVICE_NAME", "__version__"]