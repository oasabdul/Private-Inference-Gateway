# API reference

The interactive OpenAPI document is served at `/docs` and `/openapi.json` when
the service runs. These routes are unauthenticated; restrict them with network
policy if they should not be public.

This is an OpenAI-compatible subset, not a claim of complete OpenAI API
compatibility. Supported fields are validated; unknown JSON fields are forwarded
to the upstream unchanged. The upstream decides whether those fields are
supported.

## Request IDs and headers

- Every response carries `x-pai-request-id: req_<32 lowercase hex>`.
- If an incoming `x-request-id` or `x-pai-request-id` matches `req_<32 hex>`, it
  is reused; otherwise a new ID is generated.
- Proxied responses preserve upstream `x-request-id` when present. Otherwise the
  gateway's request ID is returned as `x-request-id`.
- Proxied responses carry `x-pai-upstream: <configured base URL>`. Gateway
  upstream errors (502/503/504) also include it when an upstream attempt was
  made; errors before selection do not.
- Upstream `openai-processing-ms` and `retry-after` are forwarded when present
  and well-formed. Other upstream headers, especially cookies, authorization,
  content-length, and hop-by-hop headers, are not forwarded.
- The upstream receives `X-PAI-Request-ID` and `X-Request-ID` with the gateway
  request ID, plus only configured upstream headers. The client's
  `Authorization` header is never forwarded.
- Authenticated inference responses include `X-RateLimit-Limit` and
  `X-RateLimit-Remaining`; a 429 also includes `Retry-After` and the limit
  headers. Auth failures do not include rate-limit headers.

## Authentication

```http
Authorization: Bearer <api-key>
```

Missing, malformed, unknown, expired, or revoked keys produce the same client
response: `401` with code `invalid_api_key` and message `Invalid API key`.
Server-side logs may include the matched key ID and reason. A security-service
outage produces `503 authentication_unavailable`.

When `auth.enabled: false`, anonymous requests are accepted. This is intended
only for trusted development networks.

## Endpoints

### `POST /v1/chat/completions`

Validated fields:

- `model` (string): configured alias. Unknown aliases: 404 `model_not_found`.
- `messages` (array): at least one message. Roles: `system`, `user`, `assistant`,
  `tool`, `function`, `developer`. Content may be a string, an array of content
  parts, or null for an assistant message with tool calls.
- `stream` (strict boolean): JSON `true`/`false`, not `1`/`0`/strings.
- `stream_options` (object): passed through; `include_usage` is injected when
  absent and `limits.collect_stream_usage` is true.
- `max_tokens` / `max_completion_tokens` (positive integers): cannot exceed
  `limits.default_max_output_tokens`.
- `n` (positive integer): cannot exceed `limits.max_choices`.
- All other fields (`tools`, `tool_choice`, `response_format`, `temperature`,
  provider extensions, ...) are forwarded without interpretation.

`messages` count is bounded by `limits.max_messages`; input characters are
bounded by `limits.default_max_input_chars`.

Response body is the upstream OpenAI-compatible body. On 2xx the gateway
requires valid JSON. Usage is read from `usage.prompt_tokens` /
`usage.completion_tokens` (with `input_tokens`/`output_tokens` fallbacks) but
never estimated.

Streaming response:

- Content type must be `text/event-stream`; a 2xx JSON response to a streaming
  request is rejected with `502 upstream_invalid_response`.
- Events are forwarded as received. Normal events preserve their exact bytes.
- Upstream `error` events are replaced by one gateway error event:

  ```text
  data: {"error":{"type":"upstream_error","code":"upstream_error","message":"Upstream streaming error","request_id":"req_..."}}

  ```

- HTTP status remains 200 after SSE headers are sent. The request is metered as
  an error and metrics use status `stream_error`.
- A clean upstream EOF without `[DONE]` gets one synthesized `data: [DONE]`.
- No retry or failover occurs after the streaming response is established.
- Client cancellation closes the upstream response; no error event is sent.

### `POST /v1/completions`

Validated fields:

- `model` (string): configured alias.
- `prompt` (string, array of strings, token-ID array, or array of token-ID
  arrays): required.
- `stream` (strict boolean).
- `stream_options` (object).
- `max_tokens` / `max_completion_tokens` (positive integers).
- `n` (positive integer).
- `suffix` (string).

Input characters are counted for string prompts and `suffix`; token-ID prompts
cannot be measured without a tokenizer and are bounded only by
`server.max_body_bytes`. Unknown fields pass through. Streaming behavior is the
same as chat.

### `POST /v1/embeddings`

Validated fields:

- `model` (string): configured alias. Unknown aliases: 404 `model_not_found`.
- `input` (string, array of strings, token-ID array, or array of token-ID
  arrays): required. String inputs are counted toward
  `limits.default_max_input_chars`; token-ID inputs are bounded only by
  `server.max_body_bytes`.
- `encoding_format` (`float` or `base64`) and `dimensions` (positive integer):
  validated when present and forwarded.
- `stream`: must be absent or `false`. Embeddings are non-streaming; `true`
  returns `400 invalid_request` with `param: "stream"`.
- `user` (string) and all other fields are forwarded without interpretation.

The upstream response body is returned unchanged on 2xx and must be valid JSON.
Usage is read from `usage.prompt_tokens` / `usage.input_tokens` when present and
is never estimated; embeddings usage usually has no `completion_tokens`.
Metering therefore reports `usage_status: partial` unless the upstream also
returns an output count.

### `GET /v1/models`

Requires authentication unless disabled. Returns:

```json
{
  "object": "list",
  "data": [
    {
      "id": "chat",
      "object": "model",
      "created": 0,
      "owned_by": "private-inference",
      "display_name": "Private Chat",
      "max_context_tokens": 32768,
      "capabilities": ["chat"]
    },
    {
      "id": "embeddings",
      "object": "model",
      "created": 0,
      "owned_by": "private-inference",
      "capabilities": ["embeddings"]
    }
  ]
}
```

`display_name`, `max_context_tokens`, and `capabilities` appear only when
configured in `spec.model_metadata`; they are gateway extensions. `created: 0`
means unknown, not a measured timestamp. Results are filtered by the key's
`models` list.

### `GET /health`

Liveness. Always 200 while the process is running:

```json
{"status":"ok","service":"private-inference-gateway","version":"0.1.0"}
```

### `GET /ready`

200 when all of these hold: the runtime started, the health-check loop is
running, every configured alias has at least one healthy upstream, and the rate
limiter responds. Otherwise 503 with dependency detail:

```json
{
  "status": "error",
  "service": "private-inference-gateway",
  "version": "0.1.0",
  "started": true,
  "checks": {
    "upstreams": {
      "status": "error",
      "models": {
        "chat": {
          "status": "error",
          "healthy_upstreams": 0,
          "total_upstreams": 1,
          "upstreams": [{"upstream": "http://vllm:8000", "state": "error", "latency_ms": 2.1}]
        }
      }
    },
    "health_checker": {"status": "ok", "running": true},
    "rate_limit": {"status": "ok", "backend": "memory"},
    "auth": {"status": "unknown", "enabled": true, "mode": "security-service", "local_keys": null, "probe": "not_measured"}
  }
}
```

Health vocabulary is exactly `ok`, `warning`, `error`, or `unknown`. A
security-service auth check is `unknown` because readiness does not call it;
requests fail closed if it is unavailable.

### `GET /metrics`

Prometheus text exposition. See [`integration.md`](integration.md#prometheus).

## Error envelope

```json
{
  "error": {
    "type": "invalid_request_error",
    "code": "model_not_found",
    "message": "The requested model is not available",
    "param": "model",
    "request_id": "req_..."
  }
}
```

`param` is present when a field is implicated. `request_id` is always the
gateway request ID and is also returned in `x-pai-request-id`.

| Status | Code(s) | Meaning |
|---|---|---|
| 400 | `invalid_json`, `invalid_request`, `max_tokens_exceeded`, `too_many_messages`, `config_invalid` | Malformed/unsupported request fields or an invalid admin reload config. |
| 401 | `invalid_api_key`, `invalid_admin_key` | Missing/bad/expired/revoked key, or wrong admin scope. |
| 403 | `model_not_permitted` | The key cannot access the requested alias. |
| 404 | `model_not_found`, `not_found` | Unknown alias or unknown route. |
| 405 | `method_not_allowed` | Wrong HTTP method. |
| 409 | `reload_unavailable` | Admin reload needs a config file path. |
| 413 | `request_too_large`, `input_too_large` | Body bytes or input characters exceed limits. |
| 429 | `rate_limit_exceeded` | Key or tenant token bucket exhausted. |
| 500 | `internal_error` | Unhandled gateway error; details stay in server logs. |
| 501 | `unsupported_backend` | A `triton` backend request was attempted; translation is not implemented. |
| 502 | `upstream_error`, `upstream_invalid_response` | Upstream 5xx (after bounded retries), non-JSON 2xx, or non-SSE stream. |
| 503 | `no_healthy_upstream`, `upstream_unavailable`, `authentication_unavailable`, `rate_limit_unavailable` | No selectable upstream, connect failure, fail-closed auth, or fail-closed rate limiter. |
| 504 | `upstream_timeout` | Connect/read/write/pool timeout before headers. |

Upstream 4xx responses are passed through with the upstream status and body
(where safe); their error body/code is not rewritten by the gateway. A
misconfigured upstream 401 may therefore appear to the client as a 401 even
though the client's key was valid at the gateway. Inspect `x-pai-upstream` and
gateway logs.

## Admin endpoints (optional)

Registered only when `spec.auth.admin_enabled` is true.

- `GET /admin/upstreams` lists alias, backend, upstream, priority, weight,
  state (`ok`/`error`/`unknown`), healthy flag, latency, last-check age, and
  rolling error rate. Requires the admin bearer token.
- `POST /admin/upstreams/reload` re-reads `spec.models` and `spec.routing` from
  the original config path. Returns 200 with aliases/upstreams and a note, 400
  `config_invalid` for a bad file, or 409 `reload_unavailable` when the app has
  no config path. Other settings are not reloaded.

## Intentional limitations

- No `/v1/images/*`, `/v1/audio/*`, `/v1/files`, `/v1/batches`,
  `/v1/responses`, vector stores, or fine-tuning endpoints.
- Embeddings are pass-through only: no local embedding model, vector store,
  tokenizer, or streaming support.
- No exact token counting, tokenization, or token-based input limits.
- No provider-specific translation. `openai` and `litellm` are pass-through;
  `triton` returns 501.
- Tools/function calling work only if the upstream implements them.
- `n > 1` is passed through; downstream usage semantics are the upstream's.
- No CORS middleware, WebSocket, server-sent cancellation endpoint, or
  client-side retry protocol beyond standard HTTP.
- Unknown fields are not rejected by the gateway; an upstream may reject them
  with a 4xx that is passed through.
- SSE is forwarded event-by-event but not semantically validated beyond JSON
  error/usage detection and `[DONE]`.
- Streaming HTTP status cannot be changed after headers; mid-stream errors are
  represented by an error event, not a new status code.