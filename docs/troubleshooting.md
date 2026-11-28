# Troubleshooting

Start with structured logs and the operations endpoints:

```bash
curl -sS http://127.0.0.1:8080/health | python -m json.tool
curl -sS http://127.0.0.1:8080/ready | python -m json.tool
curl -sS http://127.0.0.1:8080/metrics | grep '^pai_gateway_'
```

## `503 no_healthy_upstream`

Every configured upstream for the alias is unhealthy or unknown.

- Run `inference-gateway check-upstreams --config CONFIG`.
- Confirm `health_path` returns HTTP 2xx, not a body saying `ok` with status 500.
- Check DNS, firewall, TLS, and configured `headers` (an upstream health endpoint
  may require authorization).
- The initial health probe runs before the service reports ready. With
  `failure_threshold: 2`, one failed startup probe leaves the state `unknown`
  (still unselectable) until the next interval.
- After fixing the upstream, wait for `unhealthy_cooldown_seconds` and the health
  interval, or restart. `check-upstreams` does not mutate the running gateway.

## `401 invalid_api_key`

- The client must send `Authorization: Bearer <key>`.
- The key's plaintext is not in the key file and cannot be recovered from it.
  Regenerate with `hash-key` if lost.
- Check expiration and `revoked`. Expired/revoked reasons are logged server-side
  but deliberately not exposed to the client.
- In local mode, confirm `auth.keys_file` is the intended file. Relative paths
  resolve against the gateway YAML directory.
- `examples/keys.example.yaml` cannot authenticate anyone; its plaintext was
  discarded. Generate your own.
- In security-service mode, a 503 means fail-closed, not open access.

## `403 model_not_permitted`

The key record has a `models` list that excludes the requested alias. Update the
key file and restart (local keys are loaded at startup). Omitting `models` grants
all aliases; an empty list grants none.

## `404 model_not_found`

Only aliases present in `spec.models` are routable. Models can exist upstream
without being exposed. Add an upstream entry for the alias, then reload/restart.

## `413 request_too_large` or `input_too_large`

- `request_too_large` is bytes (`server.max_body_bytes`), checked from
  Content-Length and while reading chunked bodies.
- `input_too_large` is characters (`limits.default_max_input_chars`). It is not a
  token count.
- Token-ID completion prompts are not character-measured and are bounded only by
  the byte limit.

## `429 rate_limit_exceeded`

- Inspect `X-RateLimit-Limit`, `X-RateLimit-Remaining`, and `Retry-After`.
- Per-key override is `rate_limit_per_minute` in the key record; otherwise
  `limits.default_rate_limit_per_minute`.
- Tenant limiting is disabled when
  `default_tenant_rate_limit_per_minute` is 0.
- In-memory buckets are per worker and reset on restart.
- With Redis, verify `REDIS_URL`, the `[redis]` extra, and profile/network
  connectivity. Redis outages produce `503 rate_limit_unavailable`, not a bypass.

## `502 upstream_error`

- `x-pai-upstream` identifies the selected upstream.
- Gateway logs include `upstream_attempt_failed` with the HTTP status and a
  bounded reason; they never include the response body or prompt.
- 500/501 are not retried by design. 502/503/504 with `max_retries > 0` may
  fail over before any response bytes.
- Upstream 4xx is passed through with its original status/body; it will not look
  like a gateway 502.

## `503 upstream_unavailable` / `504 upstream_timeout`

- These occur before headers: connect failure or a timeout.
- Check the upstream URL, connect/read timeouts, and pool settings.
- A read timeout can still mean the upstream began generation. Retries are off by
  default for this reason.

## Streaming problems

- The upstream must return `text/event-stream`; a JSON 200 to a stream request is
  rejected as `502 upstream_invalid_response`.
- The gateway injects `stream_options.include_usage=true` when the client omitted
  options. If the upstream rejects unknown options, set
  `limits.collect_stream_usage: false` or configure the upstream to ignore it.
- No usage chunk means metering reports `usage_status: unavailable`; the gateway
  will not estimate tokens.
- A gateway error event with HTTP 200 means the upstream failed after SSE headers
  were sent. The gateway does not retry after that point.
- A synthesized `[DONE]` means the upstream closed cleanly without sending one.
- Reverse proxies must disable response buffering for SSE. The gateway sends
  `Cache-Control: no-cache` and `X-Accel-Buffering: no`, but your proxy config
  must cooperate.

## Readiness is 503

`/ready` reports the failing dependency. Common causes:

- no healthy upstream for at least one alias,
- the health-check loop stopped,
- Redis is configured but unreachable.
A security-service auth status of `unknown` does not by itself make readiness
fail; the per-request path still fails closed. `/health` stays 200 because it is
liveness only.

## Admin endpoints return 404

Admin endpoints are not registered unless `spec.auth.admin_enabled: true` and a
valid `admin_key_hash` are configured. Restart after changing auth settings.

## Admin returns 409 `reload_unavailable`

`serve` was not started with a config file path, or the app was created
programmatically without one. Reload only models/routing. Restart for auth,
limits, metering, observability, and server changes.

## Metrics are missing some series

Prometheus counters for errors and rate limits appear only after the first
sample. A counter with no labels set emits nothing. Querying a family before any
event is normal; scrape after a test request.

## OpenTelemetry startup fails

Install the optional extra (`pip install '.[otel]'`) and set
`observability.otlp_endpoint`. The endpoint is a base URL; `/v1/traces` is
appended when missing. Check collector connectivity and TLS.

## Docker Compose cannot authenticate

The default mount is `examples/keys.example.yaml`, which has no usable plaintext.
Generate a key file:

```bash
make keys
GATEWAY_KEYS_MOUNT=./keys.local.yaml docker compose up
```

The generated key file contains a hash and key ID but the plaintext was printed
only to the process that created it. For a real deployment, generate the key in
your secret manager, mount it read-only, and remove the local file. The Compose
Redis profile additionally needs `GATEWAY_RATE_LIMIT_BACKEND=redis` and
`--profile redis`.

The image runs as UID/GID 10001. On Linux, if the container logs a permission
error reading `/etc/pai/keys.yaml`, make the bind mount readable by that UID (for
example `sudo chown 10001:10001 keys.local.yaml`) or use a Docker secret. Docker
Desktop permission mapping may differ.

## Logs contain no prompts (expected)

The gateway never logs prompts, completions, API keys, tokens, or raw
authorization headers. Do not "fix" this by enabling httpx/httpcore DEBUG logging
or adding middleware that logs request bodies; those libraries and patterns can
expose credentials. Debug routing with request IDs, model aliases, upstream
labels, status codes, and health reasons.

## Port already in use in the demo

Override ports:

```bash
DEMO_UPSTREAM_PORT=18101 DEMO_GATEWAY_PORT=18180 ./examples/demo.sh
```