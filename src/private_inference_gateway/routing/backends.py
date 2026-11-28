"""Backend adapter policy.

The gateway deliberately implements pass-through, not provider translation.
"""

from __future__ import annotations

from ..config import UpstreamSettings
from ..errors import GatewayError


def join_upstream_url(base_url: str, path: str) -> str:
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def ensure_backend_supported(settings: UpstreamSettings) -> None:
    if settings.backend == "triton":
        raise GatewayError(
            status_code=501,
            code="unsupported_backend",
            message=(
                "The triton backend is not implemented. Use an OpenAI-compatible "
                "front end such as LiteLLM, or the openai/litellm/mock backends."
            ),
            error_type="invalid_request_error",
            error_type_for_logs="unsupported_backend",
        )


PASSTHROUGH_BACKENDS = frozenset({"openai", "litellm", "mock"})
CHAT_PATH = "/v1/chat/completions"
COMPLETIONS_PATH = "/v1/completions"
EMBEDDINGS_PATH = "/v1/embeddings"