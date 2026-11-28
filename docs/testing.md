# Testing

## Default command

```bash
uv run pytest -m "not integration" -q
```

This runs unit tests and in-process ASGI gateway tests. It requires no GPU, no
Docker, no Redis, and no external network service.

## Full local verification

```bash
uv venv
uv pip install -e '.[dev]'
uv run ruff check .
uv run mypy src
uv run pytest -m "not integration" -q
uv run inference-gateway validate --config examples/gateway.yaml
./examples/demo.sh
```

At the initial `0.1.0` implementation, the default run has 140 passing tests and
3 deselected integration tests. Exact counts can change as tests are added.

## Markers

- `integration`: tests that need Docker, Redis, a real uvicorn process, or a
  network service. Excluded by default. Example:
  `uv run pytest -m integration -q`.
- `gpu`: reserved for hardware tests. This repository has none; the gateway does
  not run models. `tests/gpu/README.md` documents that.

## What is covered

- Configuration: YAML loading, unknown keys, duplicate YAML keys and
  alias/upstream pairs, URL validation, environment interpolation and missing
  variables, timeouts/retry bounds, key-file schema, relative paths, secret
  repr exclusions.
- Authentication: Argon2id hash/verify, wrong/expired/revoked keys, model
  permissions, bearer parsing, admin scope, security-service success/rejection/
  cache/fail-closed behavior.
- Rate limiting: token capacity, refill, key isolation, tenant bucket, headers,
  bounded cleanup, memory backend, missing Redis extra behavior.
- Routing: priority, weighted, least-errors, unhealthy filtering, circuit
  transitions, recovery, cooldown, reload preservation, health metric updates.
- Schemas: roles, strict boolean stream, message/choice/token/character limits,
  token-array prompt limitation, validation messages without prompt text.
- Streaming: partial SSE chunks, CRLF, UTF-8 split across chunks, comments,
  `[DONE]`, usage capture, upstream error detection, event-size bounds,
  cancellation closing the upstream response and meter status.
- Gateway flows: JSON and SSE proxying, header preservation, model rewrite,
  passthrough backends, Triton rejection, model discovery/filtering, readiness,
  JSON/body/input limits, request IDs, upstream 4xx, 5xx mapping, invalid upstream
  responses, connect/timeout errors via `respx`, failover before/after stream
  start, no-healthy, mid-stream errors, no retry after streaming starts, no
  fabricated token counts.
- Auth flows: missing/invalid/expired/revoked keys, security-service fail-closed,
  key and tenant rate limits, headers, errors.
- Observability: Prometheus parsing and bounded labels, token counts only when
  provided, upstream error and rate-limit counters, metering delivery/retries/
  drops/unavailable usage, log redaction of prompts/tokens/authorization.
- Admin: disabled default, separate admin scope, upstream listing, reload from
  config path, reload-unavailable and invalid-config behavior.
- CLI: version, validate success/failure/JSON, hash-key stdin/output/file mode/
  no plaintext echo/overwrite refusal, check-upstreams via respx.

## Test architecture

- `tests/mock_upstream.py` is an in-process FastAPI OpenAI-compatible upstream.
  It selects behavior by host (`primary.test`, `backup.test`) and records request
  bodies for assertions. It does not store authorization headers.
- `tests/helpers.py` builds configs, writes key files, runs the gateway inside its
  ASGI lifespan, and parses Prometheus output.
- Most end-to-end tests use `httpx.ASGITransport`, so no sockets or ports are
  opened. `respx` is used for connect errors, timeouts, metering delivery, and
  CLI upstream checks.
- The demo uses real uvicorn and real HTTP, so it additionally exercises actual
  incremental SSE delivery, but it is not part of pytest.

## Integration tests

Currently marked integration:

- `tests/integration/test_docker_compose.py`: runs `docker compose config`
  when Docker is installed.
- `tests/integration/test_live_service.py`: starts real uvicorn mock-upstream and
  gateway processes on loopback, verifies real SSE delivery, cancels a client
  stream, and checks that the gateway records a `cancelled` request and remains
  usable.
- `tests/integration/test_redis_rate_limit.py`: requires `REDIS_URL` and the
  `redis` extra; skips otherwise.

Docker image builds and Compose stack starts are intentionally not part of the
default suite. The CI Docker job builds the image without pushing and validates
Compose. A real-service test must never mutate other repositories or use
production credentials.

## Adding tests

- Prefer focused unit tests for pure logic and one or two in-process gateway tests
  for wiring.
- Never use a real prompt/API key; generate throwaway values.
- Keep Argon2 test hashes at low test-only parameters
  (`memory_cost=1024`, `time_cost=1`, `parallelism=1`) for speed. Production
  `hash-key` uses memory 65536, time 3, parallelism 4.
- Assert response envelopes, status codes, headers, metric samples, and absence
  of secrets in logs.
- Mark external dependencies `integration` and document the prerequisite in the
  test.
- Do not sleep unless testing refill/retry timing deliberately; use fake clocks.

## Demo

```bash
./examples/demo.sh
```

Checks: non-streaming chat, streaming completions with usage and `[DONE]`,
`/v1/models`, `/health`, `/ready`, selected metrics, an invalid-key 401, and that
the prompt/API key do not appear in gateway logs. It needs `curl`, `python3`, and
`uv`, and cleans up its temporary key file and processes.