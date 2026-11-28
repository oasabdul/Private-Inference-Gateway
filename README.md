# Private Inference Gateway

An independently deployable, OpenAI-compatible API gateway for privately hosted
inference. It validates API keys, routes model aliases to one or more upstreams,
streams SSE responses, fails over only before a response body starts, exposes
Prometheus metrics, and optionally emits usage events to a metering service.

This repository is part of the private AI infrastructure collection. It is a
gateway, not an inference server and not a reimplementation of LiteLLM. It can
front vLLM, SGLang, Triton behind an OpenAI-compatible proxy, or a LiteLLM proxy.

Version: `0.1.0` · Python `>=3.11` · Package `private_inference_gateway` ·
CLI `inference-gateway` · Licence Apache-2.0.

Full documentation is in [`docs/`](docs/).

## Overview

The gateway provides the API exposure layer between clients and private model
runtimes. It owns key verification, per-key and per-tenant rate limiting, model
alias routing, health-based selection, bounded proxying, SSE passthrough, and
request-level observability. It does not tokenize prompts, estimate token usage,
translate provider APIs, or run models.

## Features

- OpenAI-compatible `POST /v1/chat/completions`, `POST /v1/completions`,
  `POST /v1/embeddings`, `GET /v1/models`, `GET /health`, `GET /ready`, and
  `GET /metrics`.
- JSON and SSE streaming pass-through, including `[DONE]` preservation, usage
  capture, mid-stream error translation, and no retry after streaming starts.
- Non-streaming embeddings pass-through with the same auth, routing, limits,
  timeouts, usage capture, metrics, and optional metering as completions.
- Argon2id bearer API keys with expiry, revocation, model permissions, and
  per-key rate limits.
- Priority, weighted, and least-errors routing over healthy upstreams, with
  bounded pre-response retries and a circuit state driven by health probes.
- In-memory token-bucket rate limiting by default; optional Redis backend.
- Request body and input character limits, per-upstream connect/read/write/pool
  timeouts, cancellation propagation, and optional usage metering.
- Prometheus metrics with bounded labels, JSON structured logs that never
  contain prompts or credentials, and optional OTLP HTTP tracing.
- Optional protected admin endpoints for upstream state and routing reload.

## Architecture

```text
client ──HTTP──▶ FastAPI gateway ──▶ alias router ──▶ healthy upstream
                     │                    │                 │
                     ├─ Argon2id auth     ├─ health probes  ├─ vLLM
                     ├─ rate limiter      └─ circuit state  ├─ LiteLLM
                     ├─ body/input limits                   ├─ OpenAI-compatible
                     ├─ Prometheus metrics                  └─ mock (tests only)
                     └─ optional metering / OTLP
```

Configuration is YAML (`apiVersion: pai/v1`, `kind: GatewayConfig`). The full
reference is in [`docs/configuration.md`](docs/configuration.md).

## Quick start

```bash
uv venv
uv pip install -e '.[dev]'
uv run inference-gateway validate --config examples/gateway.yaml
./examples/demo.sh
```

The demo starts a local mock upstream and the gateway with uvicorn, prints
non-streaming and streaming completions, checks model discovery, health,
readiness, metrics, and an authentication failure, then shuts both processes
down. It needs no GPU and no Docker.

## Installation

```bash
python -m pip install .
# or from a checkout with uv
uv pip install -e '.[dev]'
```

Optional extras: `[redis]` for shared rate limiting, `[otel]` for tracing.
Container images are built from the included `Dockerfile` and run as a
non-root user. See [`docs/installation.md`](docs/installation.md).

## Configuration

```yaml
apiVersion: pai/v1
kind: GatewayConfig
metadata:
  name: private-inference
spec:
  server:
    host: 0.0.0.0
    port: 8080
    max_body_bytes: 1048576
    request_timeout_seconds: 120
  auth:
    enabled: true
    mode: local
    keys_file: keys.example.yaml
  routing:
    strategy: priority
    health_check_interval_seconds: 10
  limits:
    default_rate_limit_per_minute: 60
    default_max_input_chars: 100000
  models:
    - alias: chat
      backend: openai
      upstream: http://127.0.0.1:8001
      health_path: /health
      priority: 10
      max_retries: 0
```

Validate before serving: `inference-gateway validate --config examples/gateway.yaml`.

## Usage

Generate a key without putting it in shell history:

```bash
printf '%s\n' "$MY_KEY" | inference-gateway hash-key --tenant-id tenant_acme --output keys.yaml
```

Start the service:

```bash
inference-gateway serve --config examples/gateway.yaml
```

Call it:

```bash
curl -s http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $MY_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"chat","messages":[{"role":"user","content":"Hello"}],"stream":false}'
```

See [`docs/usage.md`](docs/usage.md), [`docs/api-reference.md`](docs/api-reference.md),
and [`examples/client.py`](examples/client.py).

## Integration

- **LiteLLM**: configure the `litellm` backend with the LiteLLM proxy base URL.
  The gateway is a pass-through; LiteLLM performs provider-specific translation.
  See [`docs/integration.md`](docs/integration.md).
- **Usage metering**: set `spec.metering.enabled: true` and a URL. Events are
  posted to `POST {url}/v1/events` with idempotent `event_id` values.
- **Security service**: set `auth.mode: security-service`; the gateway calls
  `POST {security_service_url}/v1/authenticate` with the bearer token and fails
  closed on outages.
- **Prometheus / OpenTelemetry**: scrape `/metrics`; enable OTLP tracing only
  with the `[otel]` extra installed.

## Testing

```bash
uv run pytest -m "not integration" -q
uv run ruff check .
uv run mypy src
```

Tests use in-process ASGI mock upstreams and `respx`; they require no GPU and no
Docker. Docker/real-service tests carry `@pytest.mark.integration` and are
excluded by default. See [`docs/testing.md`](docs/testing.md).

## Troubleshooting

Common issues: `503 no_healthy_upstream` (all health probes failed), `401
invalid_api_key` (missing/wrong/expired/revoked key), `429 rate_limit_exceeded`,
and `413 request_too_large`. See [`docs/troubleshooting.md`](docs/troubleshooting.md).

## Security

Secrets must come from environment variables or files with restrictive
permissions. Logs never contain prompts, completions, API keys, or raw
authorization headers. Local authentication iterates Argon2id hashes; use the
security service for large key sets. TLS termination is expected in front of the
gateway. Software isolation is not equivalent to physical isolation. See
[`SECURITY.md`](SECURITY.md) and [`docs/security.md`](docs/security.md).

## Contributing

See [`CONTRIBUTING.md`](CONTRIBUTING.md). Keep tests hardware-free, document
limitations honestly, and never commit credentials.

## Licence

Apache License 2.0. See [`LICENSE`](LICENSE).

## Limitations

- No full OpenAI API compatibility: images, audio, batch, files, and Responses
  API endpoints are not implemented. Embeddings are pass-through only; there is
  no local embedding model or vector store. Unknown JSON fields are forwarded to
  the upstream, which decides whether it supports them.
- Token counts are taken only from upstream `usage`; the gateway has no
  tokenizer and never estimates. Streaming usage requires upstream support for
  `stream_options.include_usage`; otherwise metering reports `unavailable`.
- `triton` backend translation is not implemented and returns
  `501 unsupported_backend`. Use an OpenAI-compatible front end such as LiteLLM.
- The `mock` backend is a pass-through test backend; it does not simulate a model.
  The demo mock upstream returns fixed text and synthetic token counts for
  demonstration; those counts are not measurements.
- In-memory rate limiting is per process. Redis is optional and required for
  multi-worker or multi-replica deployments.
- Local key verification cost grows with the number of keys; security-service
  mode avoids shipping the full key set to every gateway.
- Health checks use `GET health_path`; redirects are not followed.
- No request/response payload logging, prompt tracing, or tokenizer-based limits.