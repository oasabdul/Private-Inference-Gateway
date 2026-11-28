# Integration

## LiteLLM (recommended for provider translation)

The gateway does not recreate LiteLLM. Use a `litellm` backend when LiteLLM
performs provider-specific translation, model mapping, fallbacks, or budget
logic.

Example gateway entry:

```yaml
models:
  - alias: chat
    backend: litellm
    upstream: http://litellm:4000
    health_path: /health
    timeout_seconds: 120
    headers:
      Authorization: "Bearer ${LITELLM_MASTER_KEY}"
    upstream_model: qwen25-7b-instruct
    runtime: litellm
```

- The gateway sends the OpenAI path (`/v1/chat/completions`, `/v1/completions`,
  or `/v1/embeddings`) to the LiteLLM base URL.
- `upstream_model` rewrites the model name in the body, so it must match the
  model name configured in LiteLLM.
- LiteLLM's `/health` semantics vary by version and provider configuration. If a
  probe is expensive or requires auth, configure `health_path` and headers, or
  run a lightweight OpenAI-compatible sidecar. A non-2xx probe marks the
  upstream unhealthy.
- LiteLLM's master key is a secret. Supply it through
  `LITELLM_MASTER_KEY`; the example file contains only an obvious placeholder.
- The gateway's auth happens first. Do not reuse gateway client keys as LiteLLM
  keys.
- Works with LiteLLM's OpenAI-compatible `/v1` surface; provider-specific
  translation is LiteLLM's responsibility.

See [`examples/gateway-litellm.yaml`](../examples/gateway-litellm.yaml).

## vLLM, SGLang, and other OpenAI-compatible runtimes

Use `backend: openai` and the runtime's base URL. The gateway assumes:

- `POST /v1/chat/completions` and/or `POST /v1/completions`;
- `POST /v1/embeddings` when an embeddings alias is configured;
- a health endpoint reachable at the configured `health_path`;
- OpenAI-shaped JSON and SSE, with optional `usage`;
- optional support for `stream_options.include_usage` (otherwise usage is
  unavailable and never estimated).

Example:

```yaml
models:
  - alias: chat
    backend: openai
    upstream: http://vllm:8000
    health_path: /health
    upstream_model: Qwen/Qwen2.5-7B-Instruct
    priority: 10
    timeout_seconds: 120
    max_retries: 0
```

vLLM commonly exposes `/health` and OpenAI endpoints. SGLang exposes an
OpenAI-compatible server; confirm its health path for your version. Do not claim
token usage the upstream did not return. Health checks are plain `GET`; they do
not run inference.

### Runtime manager registry

The separate `inference-runtime-manager` repository records a JSON endpoint:

```json
{
  "model_alias": "chat",
  "engine": "vllm",
  "base_url": "http://127.0.0.1:8000",
  "health_url": "http://127.0.0.1:8000/health",
  "metrics_url": "http://127.0.0.1:8000/metrics",
  "model_id": "Qwen/Qwen2.5-7B-Instruct@main"
}
```

The gateway consumes a static YAML equivalent, not that JSON file directly:

```yaml
models:
  - alias: chat
    backend: openai
    upstream: http://127.0.0.1:8000
    health_path: /health
    upstream_model: Qwen/Qwen2.5-7B-Instruct
    runtime: vllm
```

## Triton

The Triton backend is **not implemented**. A request routed to a `triton`
upstream returns:

```json
{"error":{"type":"invalid_request_error","code":"unsupported_backend","message":"The triton backend is not implemented. ...","request_id":"req_..."}}
```

with HTTP 501. This is intentional: silently forwarding an OpenAI body to
Triton's `/v2/models/{model}/infer` would be incorrect. Put an OpenAI-compatible
front end (for example LiteLLM or a tested translation service) in front of
Triton if needed. Health checks still run, but no inference translation is
attempted.

## Usage metering

Set:

```yaml
metering:
  enabled: true
  url: http://inference-usage-metering:8081
  timeout_seconds: 2
  retry_attempts: 2
  queue_size: 1000
  emit_usage_unavailable: true
```

The gateway posts one event per authenticated inference request to
`POST {url}/v1/events`. The numbers below illustrate the event shape; they are
not measurements of any real model:

```json
{
  "event_id": "evt_4f8c...",
  "request_id": "req_2b1d...",
  "tenant_id": "tenant_acme",
  "api_key_id": "key_9a3c...",
  "model": "chat",
  "input_tokens": 128,
  "output_tokens": 256,
  "total_tokens": 384,
  "usage_status": "available",
  "status": "success",
  "started_at": "2026-11-28T10:00:00.000Z",
  "completed_at": "2026-11-28T10:00:02.120Z",
  "duration_ms": 2120,
  "runtime": "vllm",
  "metadata": {
    "upstream": "http://vllm:8000",
    "streaming": false
  }
}
```

The gateway sends this shape to `POST {url}/v1/events` with the configured
`Authorization: Bearer <metering.api_key>` header. `metadata` carries
`error_code`, `upstream`, and `streaming`; prompts and completions are never
included. Event `status` is `success | failed | cancelled`, matching the
usage-metering schema.

- `event_id` is stable across delivery retries; metering should deduplicate by it.
- Token counts are present only if the upstream returned `usage`. If absent,
  `usage_status` is `unavailable` and both counts are `null`. The gateway never
  estimates.
- Streaming usage requires the upstream to honor
  `stream_options.include_usage`. The gateway captures the final usage chunk.
- Embeddings usage normally contains only `prompt_tokens`; such events are sent
  with `usage_status: partial` and a null `total_tokens` rather than an
  estimated value.
- Errors that occur after authentication are metered with `status: failed` and
  an `error_code` in `metadata`, including rate limits and validation errors
  where known. Auth failures are not metered because no tenant/key is established.
- Anonymous traffic with authentication disabled is not metered.
- The queue is bounded. Full queues drop and count events; delivery failures are
  logged and counted but never alter client responses.
- No prompt or completion content is sent. Metering should be treated as
  sensitive metadata, not as a public endpoint.

## Security service

Contract in [`configuration.md`](configuration.md#security-service-contract).
Operational notes:

- The gateway sends `POST {url}/v1/authenticate` with the raw bearer token.
- 401/403 from the service becomes `401 invalid_api_key`.
- Everything else (transport, timeout, 500, malformed) becomes
  `503 authentication_unavailable`; the gateway never falls back to local keys
  or open access in this mode.
- Successful metadata is cached by SHA-256 digest for
  `auth.cache_ttl_seconds`. Keep it short if revocation must take effect quickly.
- The readiness endpoint reports auth as `unknown/not_measured` in this mode; it
  does not call the security service.

## Prometheus

Scrape `gateway:8080/metrics`. Metric families:

| Metric | Type | Labels |
|---|---|---|
| `pai_gateway_requests_total` | counter | `model`, `status`, `tenant` |
| `pai_gateway_request_duration_seconds` | histogram | `model`, `status` |
| `pai_gateway_active_requests` | gauge | `model` |
| `pai_gateway_streaming_requests` | gauge | `model` |
| `pai_gateway_upstream_errors_total` | counter | `model`, `upstream`, `reason` |
| `pai_gateway_upstream_up` | gauge | `model`, `upstream` |
| `pai_gateway_tokens_total` | counter | `model`, `direction` |
| `pai_gateway_rate_limited_total` | counter | `tenant` |
| `pai_gateway_metering_events_total` | counter | `status` (`sent`, `failed`, `dropped`) |

`status` is the HTTP status as a string, or `stream_error`/`cancelled` for
streaming outcomes. Error/rate-limit counters appear after their first sample.
`pai_gateway_tokens_total` is only incremented from upstream-reported usage.
No metric is labelled with a request ID, prompt, key, arbitrary input, or token.

## OpenTelemetry

Enable with `[otel]` installed:

```yaml
observability:
  otel_enabled: true
  otlp_endpoint: http://otel-collector:4318
```

The gateway creates a `gateway.request` span with HTTP method/route, request ID,
model alias, tenant, upstream, status, and stream outcome. `/v1/traces` is
appended when the endpoint lacks it. Prompts and completions are never span
attributes. Export is batched and shut down with the app.

## Docker Compose integration

`docker-compose.yml` includes:

- `gateway` and `mock-upstream` by default;
- `redis` under the `redis` profile;
- `prometheus` under the `observability` profile.

The mock upstream is not a model. It returns deterministic text and explicitly
synthetic usage for demonstration. Never use the mock for benchmarks or capacity
claims.

For a local Compose run, generate a key file and mount it:

```bash
make keys
GATEWAY_KEYS_MOUNT=./keys.local.yaml docker compose up
```

The example key file has no usable plaintext, so the default stack starts but
cannot authenticate. See [`deployment.md`](deployment.md).

## Cross-repository composition

- Runtime manager → gateway: OpenAI URL + `/health` + Prometheus metrics.
- Gateway → metering: `POST /v1/events` events above.
- Gateway → security: `/v1/authenticate` contract.
- Observability stack → gateway: `/metrics` scrape.
- Deployment kit → gateway: config mount and container port.

No shared library is required; these are HTTP and file contracts.