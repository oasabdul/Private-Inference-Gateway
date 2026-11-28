# Usage

## CLI overview

```text
inference-gateway serve --config CONFIG [--host HOST] [--port PORT] [--workers N]
inference-gateway validate --config CONFIG [--json]
inference-gateway hash-key [--key KEY] [--output FILE]
inference-gateway check-upstreams --config CONFIG [--json]
inference-gateway version
```

Options for `hash-key` also include `--tenant-id`, `--key-id`, `--models`,
`--expires-at`, `--rate-limit-per-minute`, and `--force`.

## Generate an API key

Preferred (no shell history exposure):

```bash
printf '%s\n' "$MY_KEY" | inference-gateway hash-key \
  --tenant-id tenant_acme \
  --models chat,completions,embeddings \
  --expires-at 2027-01-01T00:00:00Z \
  --output keys.yaml
```

`hash-key` reads stdin when `--key` is omitted. On a TTY it uses `getpass` so the
value is not echoed. The command never echoes the plaintext key. It writes a
complete `APIKeyFile` with a generated `key_id` and an Argon2id hash. Existing
output files require `--force`. The file is created with mode `0600` and
`O_NOFOLLOW` where supported.

The `--output` form prints only the destination path; the YAML is written to the
file. Without `--output`, the YAML document is printed to stdout and contains the
key ID, tenant, and hash (but never the plaintext).

## Validate

```bash
inference-gateway validate --config examples/gateway.yaml
inference-gateway validate --config gateway.yaml --json
```

Validation rejects unknown keys, malformed URLs, duplicate alias/upstream pairs,
invalid timeouts/retries, inconsistent auth settings, invalid Argon2id hashes, and
key-file schema errors. It prints no secrets. Exit code is 0 on success, 1 on
failure. `--json` emits `{"valid": true, ...}` or `{"valid": false, "error": ...}`.

## Check upstreams once

```bash
inference-gateway check-upstreams --config gateway.yaml
inference-gateway check-upstreams --config gateway.yaml --json
```

The command performs `GET health_path` once per configured upstream, using
configured headers (including upstream authorization), and reports HTTP status or
error type plus latency. Exit code is 0 only if every alias has at least one
healthy upstream. It does not require docker, GPU, or the gateway to be running.

## Serve

```bash
inference-gateway serve --config gateway.yaml
inference-gateway serve --config gateway.yaml --host 127.0.0.1 --port 18080
inference-gateway serve --config gateway.yaml --workers 4
```

Environment equivalents are `GATEWAY_HOST`, `GATEWAY_PORT`, `GATEWAY_WORKERS`,
`PAI_CONFIG_FILE`, `PAI_LOG_LEVEL`, and `PAI_LOG_FORMAT`. Precedence: CLI flags,
then environment, then YAML, then built-in defaults (except values supplied via
`${VAR}` interpolation inside YAML).

`serve` runs uvicorn with access logging disabled (the gateway emits its own
structured access logs), graceful SIGTERM/SIGINT shutdown, and the configured
shutdown grace. With more than one worker, uvicorn loads the app factory and
reads `PAI_CONFIG_FILE`; the CLI sets it. Use Redis for rate limiting when using
multiple workers. Admin reload is per process.

## Make requests

### Non-streaming chat

```bash
curl -sS http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $MY_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "chat",
    "messages": [{"role": "user", "content": "Hello"}],
    "max_tokens": 128
  }'
```

The gateway rewrites `model` to the configured `upstream_model` before sending.
Unknown JSON fields such as `tools`, `tool_choice`, `response_format`, or
provider-specific extensions are forwarded; the upstream decides whether to
accept them.

### Streaming chat

```bash
curl -N -sS http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $MY_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "chat",
    "messages": [{"role": "user", "content": "Stream a haiku"}],
    "stream": true
  }'
```

The gateway injects `stream_options.include_usage=true` when omitted, unless
`limits.collect_stream_usage` is false. The upstream may ignore it. Raw SSE
events, including `[DONE]`, are forwarded. Do not buffer the client.

### Completions

```bash
curl -sS http://127.0.0.1:8080/v1/completions \
  -H "Authorization: Bearer $MY_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"completions","prompt":"Once upon a time","max_tokens":64}'
```

### Embeddings

```bash
curl -sS http://127.0.0.1:8080/v1/embeddings \
  -H "Authorization: Bearer $MY_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"embeddings","input":["first document","second document"]}'
```

Embeddings are proxied to the upstream `/v1/embeddings` path with the same
authentication, alias routing, health selection, limits, timeout, metrics, and
optional metering as completion requests. The endpoint is non-streaming;
`stream: true` returns `400 invalid_request`. Usage is captured only when the
upstream returns `usage`.

### Models

```bash
curl -sS http://127.0.0.1:8080/v1/models \
  -H "Authorization: Bearer $MY_KEY"
```

`data[].id` contains aliases, filtered by the key's model permissions. If
authentication is disabled, all configured aliases are listed.

### Operations

```bash
curl -sS http://127.0.0.1:8080/health
curl -sS http://127.0.0.1:8080/ready
curl -sS http://127.0.0.1:8080/metrics
```

`/health` is liveness only. `/ready` checks that the process started, the health
loop is running, every alias has a healthy upstream, and the rate-limit backend
responds. An auth mode of `security-service` is reported as `unknown` with
`probe: not_measured`, because readiness does not call the service; each request
still fails closed if it is unavailable. `/metrics` and `/docs` are
unauthenticated and should be exposed only on a trusted network.

## Python client

[`examples/client.py`](../examples/client.py) uses only `httpx`:

```bash
GATEWAY_URL=http://127.0.0.1:8080 \
GATEWAY_KEY="$MY_KEY" \
uv run python examples/client.py
```

It prints one non-streaming response, the raw SSE data lines from a streaming
request, and an embeddings response. The official OpenAI SDK can also be pointed
at the gateway with `base_url`/`api_key`, provided the requested alias and
supported fields are configured. Exact SDK compatibility is not claimed beyond
the documented endpoints.

## Prometheus

```yaml
scrape_configs:
  - job_name: private-inference-gateway
    metrics_path: /metrics
    static_configs:
      - targets: ["gateway:8080"]
```

The metric families are listed in [`integration.md`](integration.md#prometheus).

## Admin endpoints

Disabled by default. When `spec.auth.admin_enabled: true` and
`admin_key_hash` is set:

```bash
curl -sS http://127.0.0.1:8080/admin/upstreams \
  -H "Authorization: Bearer $ADMIN_TOKEN"

curl -sS -X POST http://127.0.0.1:8080/admin/upstreams/reload \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

Admin auth uses a separate Argon2id hash and never accepts a regular API key.
Reload only applies models/routing from the same config file; other changes need
a restart. The admin endpoints should also be restricted at the network layer.

## Graceful shutdown

Send `SIGTERM` or `SIGINT` (Ctrl-C) to uvicorn. In-flight requests get the
configured grace period. Streaming clients can be interrupted when the grace
period expires; that is normal shutdown behavior, not a retry trigger.

## Demo

```bash
./examples/demo.sh
```

The script creates a temporary random key, starts the mock upstream and gateway
on ports 18001 and 18080, exercises chat, streaming completions, embeddings,
model discovery, health, readiness, metrics, and an invalid-key 401, verifies the
prompt/key do not appear in gateway logs, and cleans up. Override ports with
`DEMO_UPSTREAM_PORT` and `DEMO_GATEWAY_PORT`.