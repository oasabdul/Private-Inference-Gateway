"""Optional fire-and-forget usage metering with a bounded queue."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict

from .ids import isoformat_z, new_event_id, utc_now
from .metrics import GatewayMetrics

logger = logging.getLogger("private_inference_gateway.metering")


class UsageEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str
    request_id: str
    tenant_id: str | None
    api_key_id: str | None
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    usage_status: Literal["available", "unavailable", "partial"]
    status: Literal["success", "failed", "cancelled"]
    error_code: str | None
    started_at: str
    completed_at: str
    duration_ms: int
    runtime: str | None
    upstream: str | None
    streaming: bool

    def to_metering_payload(self) -> dict:
        """Return the repository 07 ingest shape, with extras in metadata."""

        payload = self.model_dump(mode="json")
        metadata = {
            "error_code": payload.pop("error_code", None),
            "upstream": payload.pop("upstream", None),
            "streaming": payload.pop("streaming", None),
        }
        payload["metadata"] = {
            key: value for key, value in metadata.items() if value is not None
        }
        return payload


def build_usage_event(
    *,
    request_id: str,
    tenant_id: str | None,
    api_key_id: str | None,
    model: str | None,
    input_tokens: int | None,
    output_tokens: int | None,
    status: Literal["success", "error", "failed", "cancelled"],
    error_code: str | None,
    started_at,
    duration_ms: float,
    runtime: str | None,
    upstream: str | None,
    streaming: bool,
) -> UsageEvent:
    total_tokens: int | None
    usage_status: Literal["available", "unavailable", "partial"]
    if input_tokens is not None and output_tokens is not None:
        total_tokens = int(input_tokens) + int(output_tokens)
        usage_status = "available"
    elif input_tokens is not None or output_tokens is not None:
        total_tokens = None
        usage_status = "partial"
    else:
        total_tokens = None
        usage_status = "unavailable"
    event_status = "failed" if status == "error" else status
    return UsageEvent(
        event_id=new_event_id(),
        request_id=request_id,
        tenant_id=tenant_id,
        api_key_id=api_key_id,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        usage_status=usage_status,
        status=event_status,
        error_code=error_code,
        started_at=isoformat_z(started_at),
        completed_at=isoformat_z(utc_now()),
        duration_ms=round(max(0.0, duration_ms)),
        runtime=runtime,
        upstream=upstream,
        streaming=streaming,
    )


class MeteringClient:
    """Deliver events asynchronously; failures never affect client responses."""

    def __init__(
        self,
        *,
        url: str,
        timeout_seconds: float,
        retry_attempts: int,
        queue_size: int,
        emit_usage_unavailable: bool,
        metrics: GatewayMetrics,
        api_key: str | None = None,
    ) -> None:
        self._endpoint = (
            url
            if url.rstrip("/").endswith("/v1/events")
            else f"{url.rstrip('/')}/v1/events"
        )
        self._api_key = api_key
        self._timeout = timeout_seconds
        self._retry_attempts = retry_attempts
        self._emit_usage_unavailable = emit_usage_unavailable
        self._metrics = metrics
        self._queue: asyncio.Queue[UsageEvent | None] = asyncio.Queue(maxsize=queue_size)
        self._worker: asyncio.Task[None] | None = None
        self._accepting = True
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=min(timeout_seconds, 1.0),
                read=timeout_seconds,
                write=timeout_seconds,
                pool=min(timeout_seconds, 1.0),
            ),
            follow_redirects=False,
            trust_env=False,
        )

    async def start(self) -> None:
        if self._worker is None:
            self._worker = asyncio.create_task(self._run(), name="pai-metering-worker")

    def enqueue(self, event: UsageEvent) -> None:
        if not self._accepting:
            return
        if event.usage_status == "unavailable" and not self._emit_usage_unavailable:
            return
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self._metrics.record_metering_event(status="dropped")
            logger.warning(
                "metering_event_dropped",
                extra={
                    "event_id": event.event_id,
                    "request_id": event.request_id,
                    "reason": "queue_full",
                },
            )

    async def flush(self, timeout_seconds: float = 5.0) -> None:
        if self._worker is None:
            return
        try:
            await asyncio.wait_for(self._queue.join(), timeout=timeout_seconds)
        except TimeoutError:
            logger.warning("metering_flush_timeout", extra={"reason": "queue_not_drained"})

    async def stop(self, timeout_seconds: float = 5.0) -> None:
        if self._worker is None:
            await self._client.aclose()
            return
        self._accepting = False
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(None)
        try:
            await asyncio.wait_for(self._worker, timeout=timeout_seconds)
        except TimeoutError:
            self._worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker
        finally:
            self._worker = None
            await self._client.aclose()

    async def _run(self) -> None:
        while True:
            event = await self._queue.get()
            try:
                if event is None:
                    return
                await self._deliver(event)
            finally:
                self._queue.task_done()

    async def _deliver(self, event: UsageEvent) -> None:
        payload = event.to_metering_payload()
        headers = (
            {"Authorization": f"Bearer {self._api_key}"}
            if self._api_key
            else {}
        )
        for attempt in range(self._retry_attempts + 1):
            try:
                response = await self._client.post(
                    self._endpoint, json=payload, headers=headers
                )
            except httpx.HTTPError as exc:
                if attempt < self._retry_attempts:
                    await asyncio.sleep(0.1 * (2**attempt))
                    continue
                self._metrics.record_metering_event(status="failed")
                logger.warning(
                    "metering_event_failed",
                    extra={
                        "event_id": event.event_id,
                        "request_id": event.request_id,
                        "error_type": type(exc).__name__,
                    },
                )
                return
            if 200 <= response.status_code < 300:
                self._metrics.record_metering_event(status="sent")
                return
            retryable = response.status_code == 429 or 500 <= response.status_code < 600
            if retryable and attempt < self._retry_attempts:
                await asyncio.sleep(0.1 * (2**attempt))
                continue
            self._metrics.record_metering_event(status="failed")
            logger.warning(
                "metering_event_failed",
                extra={
                    "event_id": event.event_id,
                    "request_id": event.request_id,
                    "status_code": response.status_code,
                },
            )
            return