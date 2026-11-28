# Architecture

## Positioning

This gateway is the API exposure layer between clients and privately hosted
inference. It is deliberately not a model server, tokenizer, provider
translation layer, or a reimplementation of LiteLLM. It forwards
OpenAI-compatible requests to OpenAI-compatible upstreams, which may be vLLM,
SGLang, a LiteLLM proxy, or another compatible service.

```text
client ──HTTP──▶ FastAPI / Starlette
                     │
                     ├─ request-ID + structured access log middleware
                     ├─ bearer auth (local Argon2id file or security service)
                     ├─ per-key / per-tenant token bucket
                     ├─ body and input limits
                     ├─ model alias + permission checks
                     ├─ upstream selector over healthy candidates
                     │      ├─ priority / weighted / least-errors
                     │      └─ circuit state from background health probes
                     ├─ httpx pass-through POST
                     │      ├─ JSON response
                     │      └─ SSE response, parsed only for usage/errors
                     ├─ Prometheus metrics
                     ├─ optional fire-and-forget metering
                     └─ optional OTLP spans
```

The gateway keeps no prompts, completions, API keys, or authorization headers in
memory beyond what is required to forward or verify the current request. It does
store successful security-service authentication metadata for a short TTL, keyed
by a SHA-256 digest of the token.

## Components

- `config.py`: strict Pydantic schema, YAML loading, duplicate-key rejection,
  safe `${VAR}` interpolation, key-file schema.
- `security/keys.py`: Argon2id hashing/verification, expiry/revocation checks.
- `security/auth.py`: local and security-service authenticators, short cache,
  admin scope.
- `security/rate_limit.py`: in-memory and Redis token buckets.
- `routing/registry.py`: upstream runtime objects and health/circuit state.
- `routing/selector.py`: strategy ordering over healthy candidates.
- `routing/health.py`: background probes, cooldown, metrics, state transitions.
- `routing/backends.py`: passthrough policy and upstream URL joining.
- `api/proxy.py`: safe retries, response headers, SSE translation, metering.
- `api/streaming.py`: incremental SSE decoder that preserves original bytes.
- `usage.py`: provider-reported usage extraction; no estimation.
- `metering.py`: bounded queue, worker, retries, idempotent event IDs.
- `metrics.py`: per-app Prometheus registry with bounded labels.
- `runtime.py`: startup/shutdown, readiness, admin reload.
- `cli.py`: `serve`, `validate`, `hash-key`, `check-upstreams`, `version`.

## Request lifecycle

1. **Request ID.** An incoming `x-request-id`/`x-pai-request-id` is accepted only
   if it matches `req_<32 hex>`; otherwise a new ID is generated. The ID is
   returned as `x-pai-request-id` and, when the upstream did not supply one, as
   `x-request-id`.
2. **Authentication.** The bearer token is verified locally against Argon2id
   hashes or sent to the security service. Expiry and revocation are checked.
   Failures are intentionally indistinguishable to the client; the key ID and
   reason are logged server-side only when known. Security-service outages fail
   closed with 503.
3. **Rate limit.** A token bucket is checked per key and optionally per tenant.
   The decision headers are attached to every authenticated response, including
   errors. Redis failures fail closed.
4. **Body limit.** `Content-Length` is checked before reading. The body is then
   read in chunks and capped, so chunked uploads cannot bypass the limit.
5. **JSON and field validation.** Invalid JSON, unsupported types, invalid roles,
   oversized inputs, too many messages, or excessive `max_tokens` are rejected
   with an OpenAI-shaped envelope. Unknown fields are preserved and forwarded.
6. **Alias and permission.** The requested `model` is resolved against configured
   upstreams. Unknown aliases return 404; keys with an explicit model list get
   403 outside their permissions. `/v1/models` filters the same way.
7. **Upstream selection.** Only healthy upstreams are candidates. The selected
   runtime order depends on strategy, priority, weight, and the least-errors
   window. The request body's `model` is rewritten to `upstream_model`.
8. **Proxy.** A per-upstream `httpx.Timeout` applies to connect/read/write/pool.
   The client's authorization header is never forwarded; only configured
   upstream headers are sent, plus `X-PAI-Request-ID` and `X-Request-ID`.
9. **Response handling.** For JSON, upstream 2xx is validated as JSON, usage is
   extracted if present, and the body/status is returned with a small safe header
   allowlist. Upstream 4xx is passed through with its status and body. 5xx maps to
   502; connect failure to 503; timeout to 504. 502/503/504 can trigger bounded
   failover before a body is sent. Other 5xx never retries.
10. **Streaming.** A 2xx `text/event-stream` response is forwarded event by event
    without re-encoding normal events. The gateway intercepts upstream error
    events and emits one OpenAI-shaped SSE error. It synthesizes `[DONE]` only
    when the upstream ended cleanly without one. Usage chunks are captured, not
    fabricated. No retry happens after the streaming response is established.
    Client cancellation closes the upstream response.
11. **Observability.** The ASGI context middleware records request count and
    duration with `model`, `status`, and `tenant`; the proxy records upstream
    errors, token counts when upstream provided them, and gauges. The access log
    excludes bodies, headers, tokens, and prompts. Metering is enqueued after the
    response is complete (or after the SSE generator finishes).

## Health and circuit state

- One background task probes every upstream's `health_path` with
  `GET` and a health-specific timeout.
- `2xx` is healthy; anything else, a timeout, or a transport error is a failure.
- `failure_threshold` consecutive failures transition an upstream to unhealthy.
  A success resets the failure count and restores it.
- Request-level connect errors, timeouts, 5xx, and mid-stream errors count toward
  the same consecutive-failure counter.
- Unhealthy upstreams are retested after `unhealthy_cooldown_seconds`.
- Metrics expose `pai_gateway_upstream_up{model,upstream}` as 1 or 0.
- If every upstream for an alias is unhealthy or unknown, requests for that alias
  return 503 and readiness is 503. The service stays alive and keeps probing.

State is per process. Multiple workers/replicas do not coordinate health state;
each probes independently and makes local routing decisions.

## Streaming behavior

- The gateway uses `httpx` streaming and decodes the upstream body before
  applying `SSEDecoder`. This means HTTP content-encoding is handled by httpx and
  is never forwarded as an SSE body header.
- Complete SSE events are forwarded with their original line endings and fields.
- The parser looks only for `data:` lines to detect `[DONE]`, usage objects, and
  upstream error objects. It does not modify normal chunks.
- A single 200 SSE response can still contain an error: the gateway emits a
  gateway-shaped error event and closes. HTTP status remains 200 because headers
  were already sent. Metrics use the `stream_error` status label; metering uses
  `status: error`.
- `stream_options.include_usage=true` is injected when the client omitted
  `stream_options` (configurable). If the upstream ignores it, usage is absent
  and metering reports `usage_status: unavailable` with null counts. The gateway
  never estimates tokens.
- A clean upstream EOF without `[DONE]` gets one synthesized `data: [DONE]`.
- No retry or failover happens after the SSE response is returned to the client.
- `GeneratorExit`/cancellation path decrements gauges, closes the upstream
  response, and emits a cancelled metering event.

## Metering and metrics

Metering is opt-in and fire-and-forget. The queue is bounded; when full, the
event is dropped and counted. Delivery retries 429, 5xx, and transport errors
with short backoff, reusing the same idempotent `event_id`. A metering outage
never changes a client response.

Prometheus labels intentionally exclude request IDs, prompts, API keys, and
arbitrary input. Model aliases are configuration-validated; unknown model names
are labelled `unknown`. Tenants come from validated key metadata. Upstream URLs
are configuration-provided labels and may increase cardinality if many upstreams
are configured. Error and rate-limit counters are emitted only after their first
sample, which is standard Prometheus client behavior.

## Startup and shutdown

Startup loads keys and constructs clients, pings the rate-limit backend, runs an
initial health check, and starts the probe loop. A readiness request before
startup has finished is not served by uvicorn. On `SIGTERM`/`SIGINT`, uvicorn
stops accepting, waits up to the configured grace, and the runtime stops probes,
drains metering, and closes clients.

`serve --workers N` delegates process management to uvicorn. In-memory rate
limiting and health state are then per worker; use Redis, or run one worker, for
shared limiting. Admin reload affects only the process that receives it unless
each worker/replica is reloaded or restarted.

## Explicit non-goals

- Model inference, tokenization, local embedding models or vector stores,
  images, audio, files, batches, and the OpenAI Responses API. Embedding requests
  are proxied to the configured upstream, not computed locally.
- Provider-specific translation. LiteLLM does that; the gateway passes through.
- Prompt/completion storage or tracing.
- Global coordination of rate limits without Redis.
- Full OpenAI compatibility claims. Unknown JSON fields are forwarded; supported
  fields are listed in [`api-reference.md`](api-reference.md).