"""Live loopback streaming and client-cancellation tests.

Marked integration because real uvicorn servers and sockets are used. Run with
`pytest -m integration`; excluded from the default hardware-free suite.
"""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path

import httpx
import pytest
import uvicorn

from private_inference_gateway.api.app import create_app
from tests.helpers import make_config, sample_value
from tests.mock_upstream import STATE
from tests.mock_upstream import app as mock_upstream_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _wait_http(url: str, *, expected: int = 200, timeout_seconds: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    async with httpx.AsyncClient(trust_env=False) as client:
        while asyncio.get_running_loop().time() < deadline:
            try:
                response = await client.get(url)
                if response.status_code == expected:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
    raise AssertionError(f"{url} did not return {expected}")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_live_streaming_cancellation(tmp_path: Path) -> None:
    upstream_port = _free_port()
    gateway_port = _free_port()
    upstream_url = f"http://127.0.0.1:{upstream_port}"
    config = make_config(
        tmp_path,
        auth_enabled=False,
        upstreams=[
            {
                "alias": "chat",
                "backend": "openai",
                "upstream": upstream_url,
                "health_path": "/health",
                "timeout_seconds": 10,
                "upstream_model": "live-model",
            }
        ],
    )
    app = create_app(config)
    upstream_server = uvicorn.Server(
        uvicorn.Config(
            mock_upstream_app,
            host="127.0.0.1",
            port=upstream_port,
            log_level="warning",
            access_log=False,
        )
    )
    upstream_task = asyncio.create_task(upstream_server.serve())
    gateway_server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=gateway_port,
            log_level="warning",
            access_log=False,
            lifespan="on",
        )
    )
    gateway_task: asyncio.Task[None] | None = None
    try:
        await _wait_http(f"{upstream_url}/health")
        gateway_task = asyncio.create_task(gateway_server.serve())
        await _wait_http(f"http://127.0.0.1:{gateway_port}/ready")
        STATE.behavior["127.0.0.1"] = "slow_stream"

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}", timeout=10.0, trust_env=False
        ) as client:
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "chat",
                    "messages": [{"role": "user", "content": "cancel this stream"}],
                    "stream": True,
                },
            ) as response:
                assert response.status_code == 200
                first_line = None
                async for line in response.aiter_lines():
                    if line.startswith("data: "):
                        first_line = line
                        break
                assert first_line is not None
                # Leaving the context closes the client connection while the
                # upstream is still producing chunks.

            deadline = asyncio.get_running_loop().time() + 5.0
            cancelled = 0.0
            while asyncio.get_running_loop().time() < deadline:
                metrics = (await client.get("/metrics")).text
                cancelled = (
                    sample_value(
                        metrics,
                        "pai_gateway_requests_total",
                        model="chat",
                        status="cancelled",
                        tenant="tenant_public",
                    )
                    or 0.0
                )
                if cancelled >= 1.0:
                    break
                await asyncio.sleep(0.1)
            assert cancelled >= 1.0

            # The service remains usable after a cancelled stream.
            STATE.behavior.pop("127.0.0.1", None)
            completed = await client.post(
                "/v1/chat/completions",
                json={"model": "chat", "messages": [{"role": "user", "content": "after cancel"}]},
            )
            assert completed.status_code == 200
    finally:
        gateway_server.should_exit = True
        upstream_server.should_exit = True
        tasks = [upstream_task]
        if gateway_task is not None:
            tasks.insert(0, gateway_task)
        for task in tasks:
            try:
                await asyncio.wait_for(task, timeout=10)
            except TimeoutError:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task