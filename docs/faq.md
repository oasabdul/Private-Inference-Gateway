# FAQ

Short answers for common questions. Detailed contracts live in
[`configuration.md`](configuration.md), [`security.md`](security.md), and
[`troubleshooting.md`](troubleshooting.md).

## What is this project?

An OpenAI-compatible HTTP gateway for privately hosted inference. It verifies
API keys, applies limits, routes model aliases, streams SSE responses, and emits
metrics and optional usage events. It is not an inference server, does not run
models, does not tokenize prompts, and does not translate provider APIs. Use
LiteLLM as an upstream when provider translation is needed.

## Do I need a GPU or Docker to try it?

No. The default test path and `./examples/demo.sh` use a local mock upstream.
Docker is only needed for the Compose and integration checks, and a GPU is never
required for contribution.

## Authentication

### How are API keys stored?

Local mode stores Argon2id hashes in an `APIKeyFile` YAML document. The
plaintext key is shown only when it is created and is never written to the key
file or logs. Generate a record with:

```bash
printf '%s\n' "$MY_KEY" | inference-gateway hash-key \
  --tenant-id tenant_acme --models chat,completions --output keys.yaml
```

The file is written with mode `0600`. Treat it as a secret and mount it
read-only in production.

### What does `models` on a key do?

It restricts that key to the listed model aliases. Omitting `models` allows all
aliases; an empty list allows none. A request for another alias returns
`403 model_not_permitted`.

### Can I turn authentication off?

Yes, with `spec.auth.enabled: false`, but only for local development. The
gateway then treats every request as an anonymous public tenant. Do not expose
that configuration to an untrusted network.

### What happens when the security service is down?

Authentication fails closed with HTTP 503. Successful security-service responses
are cached by SHA-256 digest for a short TTL; expiry is re-checked on every cache
hit, and revocation is observed when the cache entry expires. Keep the TTL short
if prompt revocation matters. See
[`configuration.md`](configuration.md#security-service-contract).

### Why is my key rejected after it worked before?

Check the local key file for `expires_at` and `revoked`. Expired and revoked
reasons are logged server-side but are deliberately not disclosed to clients.
Local keys are loaded at startup, so replacing the key file requires a restart.

## Routing

### How does a model alias reach an upstream?

Each `spec.models` entry maps an `alias` to one `upstream` URL. Multiple entries
may share an alias to form a pool. The alias sent by the client is rewritten to
`upstream_model` when configured, then the request is proxied to the upstream's
OpenAI-compatible path.

### How is an upstream selected?

Only healthy upstreams are candidates. The strategy is `priority`, `weighted`,
or `least_errors`:

- `priority` serves lower numbers first and uses weight to order peers.
- `weighted` randomizes by weight.
- `least_errors` prefers the lowest observed error rate, then priority, weight,
  and label.

See [`configuration.md`](configuration.md#specrouting).

### When does the gateway fail over?

Only before response bytes are sent. `max_retries` defaults to 0. When enabled,
retryable connection failures and 502/503/504 responses may move to the next
candidate; 500/501 and upstream 4xx responses are returned as-is. The gateway
never retries after an SSE stream has started.

### Why do I get `503 no_healthy_upstream`?

Every upstream for the alias is unhealthy or still `unknown`. Run
`inference-gateway check-upstreams --config CONFIG`, confirm `health_path`
returns a 2xx status, and account for `failure_threshold` and
`unhealthy_cooldown_seconds`. A successful manual check does not update the
running process; wait for the probe interval or restart.

### Does `/ready` mean the gateway can serve traffic?

`/ready` checks dependencies such as healthy upstreams and Redis. `/health` is
liveness only and stays 200 while the process is running. Use `/ready` for load
balancer readiness and `/health` for restart decisions.

## Limits and rate limiting

### Is there a token limit?

No. `server.max_body_bytes` bounds request bytes and
`limits.default_max_input_chars` bounds prompt characters for JSON string
inputs. Neither is a token count. Max-token and choice fields are validated
against configured bounds and then forwarded to the upstream.

### Why did I get 413 instead of 400?

`413 request_too_large` means the request body exceeded `max_body_bytes`.
`400 input_too_large` means a measured prompt exceeded the character limit.
Token-ID prompts are bounded only by the byte limit.

### How do key and tenant rate limits interact?

Both buckets must allow the request. The effective `X-RateLimit-Limit` is the
smaller active limit. A denial reports whether the key or tenant scope was
exhausted and includes `Retry-After` when possible. Set
`default_tenant_rate_limit_per_minute` to 0 to disable the tenant bucket.

### Do limits work across multiple workers?

In-memory buckets are per process and reset on restart. Use the Redis backend
when running multiple workers or replicas. If Redis is unavailable, the gateway
returns `503 rate_limit_unavailable` rather than allowing the request.

## Streaming

### How do I stream a completion?

Send `"stream": true` with `Accept: text/event-stream` and consume the response
without buffering. The gateway forwards raw SSE events, including comments and
`[DONE]`. Reverse proxies must disable response buffering; the gateway sends
`Cache-Control: no-cache` and `X-Accel-Buffering: no`, but it cannot fix a proxy
that buffers.

### Why did the gateway add `stream_options`?

When usage collection is enabled, the gateway asks the upstream for a final
usage chunk by injecting `stream_options.include_usage=true`. If the upstream
rejects unknown options, set `limits.collect_stream_usage: false` or configure
the upstream to ignore the field.

### Why is there a `[DONE]` I did not receive from the upstream?

If the upstream closes cleanly without sending `[DONE]`, the gateway synthesizes
one so OpenAI-compatible clients terminate normally. It does not invent token
usage.

### What happens if the upstream fails mid-stream?

HTTP headers have already been sent, so the gateway cannot change the status.
It emits an SSE `error` event, records the upstream failure, and stops. It does
not retry after streaming begins.

### Can embeddings stream?

No. `POST /v1/embeddings` is non-streaming; `stream: true` is rejected with an
OpenAI-style 400. See [`usage.md`](usage.md#embeddings).

## Metering and observability

### Are token counts estimated?

No. Usage is taken only from an upstream response. If counts are missing,
metering reports `usage_status: unavailable` or `partial`; the gateway never
fabricates totals.

### Are prompts or keys logged?

No. Structured logs omit request bodies, completions, API keys, tokens, and raw
authorization headers. Prometheus labels are bounded and exclude request IDs,
prompts, and keys. Do not enable httpx/httpcore DEBUG logging in production.

### Where do I start when something fails?

Check `/health`, `/ready`, and `/metrics`, then search the structured logs by
`request_id`. [`troubleshooting.md`](troubleshooting.md) maps common error codes
to causes. Admin endpoints are absent unless explicitly enabled, and admin reload
only updates models and routing.
