# Configuration

Human-authored configuration is YAML. The top-level document is:

```yaml
apiVersion: pai/v1
kind: GatewayConfig
metadata:
  name: private-inference
spec: {}
```

Unknown keys are rejected at every level. Configuration is validated by
`inference-gateway validate --config FILE`. The same Pydantic model validates
the YAML at startup.

## Precedence and environment interpolation

- CLI flags (`--host`, `--port`, `--workers`) override environment and YAML.
- `GATEWAY_HOST`, `GATEWAY_PORT`, `GATEWAY_WORKERS`, `PAI_CONFIG_FILE`, and
  `REDIS_URL` are read from the environment. `REDIS_URL` takes precedence over
  `spec.limits.redis_url`.
- YAML string values support `${VAR}` and `${VAR:-default}` interpolation. A
  missing variable without a default is a validation error that names the
  variable and never prints a value.
- Interpolation applies to YAML values, not to mapping keys. Values are not
  evaluated as YAML after substitution, so an environment value cannot inject
  structure.
- Built-in defaults apply last.

Secrets should come from environment variables, restrictive files, or a
secrets manager. Never commit them to YAML. Upstream request headers (including
`Authorization`) are excluded from model representations and logs.

## `spec.server`

| Field | Default | Meaning |
|---|---|---|
| `host` | `0.0.0.0` | Bind host (a hostname/IP, not a URL). |
| `port` | `8080` | Bind port. |
| `max_body_bytes` | `1048576` | Maximum request body bytes. `Content-Length` is checked before reading; chunked bodies are capped while streaming. |
| `request_timeout_seconds` | `120` | Default per-upstream timeout when a model entry has no explicit timeout. |
| `shutdown_grace_seconds` | `30` | Uvicorn graceful-shutdown timeout. |

## `spec.auth`

| Field | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Require bearer authentication. Disabling is for trusted local development only. |
| `mode` | `local` | `local` hash file or `security-service`. |
| `keys_file` | none | Required for local mode. Relative paths resolve against the config file directory. |
| `security_service_url` | none | Required for `security-service` mode; base URL. |
| `security_service_timeout_seconds` | `3` | Connect/read timeout for the security service. |
| `cache_ttl_seconds` | `30` | Positive security-service result cache TTL, keyed by SHA-256 of the raw token. `0` disables caching. |
| `admin_enabled` | `false` | Register protected admin endpoints. Disabled means the routes are not registered (404). |
| `admin_key_hash` | none | Required when admin is enabled. Argon2id hash of the admin bearer token, checked as a separate scope from normal API keys. |

When authentication is disabled, requests are attributed to pseudo-key
`anonymous` and pseudo-tenant `tenant_public` for metrics and rate limiting.
Metering events are not emitted for unauthenticated anonymous traffic.

### Local key file

```yaml
apiVersion: pai/v1
kind: APIKeyFile
keys:
  - key_id: key_0123456789abcdef0123456789abcdef
    tenant_id: tenant_acme
    key_hash: "$argon2id$v=19$m=65536,t=3,p=4$..."
    expires_at: "2027-01-01T00:00:00Z"   # optional, timezone-aware
    revoked: false                         # optional
    models: ["chat", "embeddings"]        # optional; omitting means all models
    rate_limit_per_minute: 120            # optional per-key override
```

Validation requirements:

- `key_id` matches `^key_[0-9a-f]{32}$` and is unique in the file.
- `tenant_id` matches `^tenant_[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$` (for example `tenant_acme` or `tenant_acme-eu`).
- `key_hash` is a valid Argon2id PHC string. Plaintext key fields are rejected
  as unknown keys.
- `models` entries are valid aliases and contain no duplicates. An empty list
  grants no model access; an omitted list grants all configured aliases.
- `rate_limit_per_minute`, when set, is a positive integer.
- Expiry timestamps without a timezone are interpreted as UTC.
- The file may be empty, but then every request fails authentication.

Verification is performed by `argon2-cffi` with the parameters embedded in each
hash and the library's constant-time comparison. Local mode checks each active
record in turn; use security-service mode for very large key sets.

### Security-service contract

The gateway sends:

```http
POST {security_service_url}/v1/authenticate
Authorization: Bearer <raw-key>
Content-Type: application/json

{}
```

A `200` response must be:

```json
{
  "key_id": "key_0123456789abcdef0123456789abcdef",
  "tenant_id": "tenant_acme",
  "expires_at": "2027-01-01T00:00:00Z",
  "revoked": false,
  "models": ["chat"],
  "rate_limit_per_minute": 120
}
```

- `401` or `403` becomes gateway `401 invalid_api_key`.
- Transport errors, timeouts, other non-2xx statuses, malformed JSON, and
  invalid metadata fail closed with `503 authentication_unavailable`.
- Revocation is rechecked when the cache entry expires; keep
  `cache_ttl_seconds` short. Expiry is checked on every cache hit.
- Send the raw token only over a private network with TLS. The gateway never
  logs or stores the raw token; the cache uses SHA-256 digests.

### Admin key generation

The admin hash uses the same Argon2id format. One way to produce it without
recording the plaintext in configuration:

```bash
ADMIN_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
printf '%s\n' "$ADMIN_TOKEN" | inference-gateway hash-key --tenant-id tenant_admin \
  | python -c 'import sys,yaml; print(yaml.safe_load(sys.stdin)["keys"][0]["key_hash"])'
```

Store `ADMIN_TOKEN` in a secret manager and put the hash into the YAML via an
environment variable. Admin routes require `Authorization: Bearer $ADMIN_TOKEN`.

## `spec.routing`

| Field | Default | Meaning |
|---|---|---|
| `strategy` | `priority` | `priority`, `weighted`, or `least-errors`. |
| `health_check_interval_seconds` | `10` | Interval for `GET health_path`. Minimum `0.25`. |
| `unhealthy_cooldown_seconds` | `30` | Minimum wait before retesting an unhealthy upstream. |
| `health_check_timeout_seconds` | `3` | Per-probe timeout. |
| `failure_threshold` | `2` | Consecutive failed probes/requests before an upstream is unhealthy. |
| `least_errors_window` | `50` | Rolling results window for least-errors scoring. |

Selection rules:

- Only probes with HTTP `2xx` are healthy.
- Unknown and unhealthy upstreams are never selected if a healthy one exists.
- Priority selects the lowest numeric priority first. Within equal priority the
  upstreams are shuffled by weight.
- Weighted selects among all healthy upstreams by relative weight.
- Least-errors sorts by the failure rate in the rolling window, then priority,
  then descending weight.
- If no healthy upstream exists, the gateway returns `503 no_healthy_upstream`.

## `spec.limits`

| Field | Default | Meaning |
|---|---|---|
| `default_rate_limit_per_minute` | `60` | Per-key limit when the key record has no override. |
| `default_tenant_rate_limit_per_minute` | `0` | Shared tenant limit. `0` disables tenant limiting. |
| `default_max_input_chars` | `100000` | Character-based input limit (no tokenizer). |
| `default_max_output_tokens` | `8192` | Upper bound for `max_tokens` / `max_completion_tokens` fields. |
| `max_messages` | `256` | Maximum chat messages. |
| `max_choices` | `16` | Maximum value of `n`. |
| `rate_limit_backend` | `memory` | `memory` or `redis`. |
| `redis_url` | none | `redis://` or `rediss://` URL. `REDIS_URL` takes precedence. |
| `collect_stream_usage` | `true` | Inject `stream_options.include_usage` when the client omitted it. |

Rate limiting uses token buckets. Capacity equals the per-minute limit and
tokens refill continuously. Both the per-key and (if configured) per-tenant
bucket must allow a request. Headers on authenticated inference responses report
the effective limit, remaining tokens, and `Retry-After` on 429.

In-memory buckets are per process, clean up idle entries, and are bounded. They
reset on restart and are not shared across workers. Use Redis for multiple
workers or replicas. Redis failures fail closed with
`503 rate_limit_unavailable`.

Input limits count characters, not model tokens. For chat, message content and
tool-call JSON are counted. For completions, string prompts and `suffix` are
counted. Token-ID prompts are bounded by the body limit but cannot be measured
in characters without a tokenizer.

## `spec.metering`

| Field | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Emit usage events. |
| `url` | none | Required when enabled; base URL. |
| `api_key` | none | Bearer token sent to the metering ingest endpoint as `Authorization: Bearer ...`. Use `${METERING_API_KEY}` interpolation or a secret-injected environment variable; the value is excluded from repr and logs. |
| `timeout_seconds` | `2` | Per-delivery-attempt timeout. |
| `retry_attempts` | `2` | Bounded retries for 429/5xx/transport errors. |
| `queue_size` | `1000` | Bounded fire-and-forget queue. |
| `emit_usage_unavailable` | `true` | Emit an event with `usage_status: unavailable` when upstream usage is absent. |

Deliveries go to `POST {url}/v1/events` (or the URL unchanged if it already
ends in `/v1/events`) with the configured ingest bearer token. Events are
idempotent by `event_id`; retries reuse it. Event `status` uses
`success | failed | cancelled`, matching the usage-metering contract.
Failures are logged and counted but never change the client response. The
gateway drains the queue for up to the shutdown grace period, capped at 10s.

## `spec.observability`

| Field | Default | Meaning |
|---|---|---|
| `otel_enabled` | `false` | Enable OTLP HTTP tracing. Requires the `otel` extra. |
| `otlp_endpoint` | none | Base OTLP HTTP endpoint, e.g. `http://otel-collector:4318`. `/v1/traces` is appended when absent. |

Spans include request ID, model alias, tenant, upstream, HTTP status, and stream
outcome. Prompt and completion content are never added as attributes.

## `spec.model_metadata`

Optional static metadata used by `GET /v1/models`:

```yaml
spec:
  model_metadata:
    - alias: chat
      display_name: Private Chat
      owned_by: private-inference
      created: 0
      max_context_tokens: 32768
      capabilities: ["chat", "tools"]
    - alias: embeddings
      display_name: Private Embeddings
      owned_by: private-inference
      created: 0
      capabilities: ["embeddings"]
```

`created: 0` means unknown; it is not a measurement. Metadata aliases must have
at least one configured upstream. `display_name` maps to the non-standard
`display_name` field in the model object; OpenAI clients should ignore it.
`capabilities` is a free-form list surfaced by `GET /v1/models`; use
`embeddings` for aliases that serve `POST /v1/embeddings`. The gateway routes by
alias and does not enforce capability names.

## `spec.models`

Each entry is one upstream for one alias. Multiple entries may share an alias.

| Field | Default | Meaning |
|---|---|---|
| `alias` | required | Client-facing model name. Pattern `^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$`. |
| `backend` | `openai` | `openai`, `litellm`, `mock`, or `triton`. See below. |
| `upstream` | required | Base `http(s)://` URL without credentials, query, or fragment. Paths are allowed. |
| `health_path` | `/health` | Path appended to the base URL for health probes. No query. |
| `priority` | `100` | Lower is preferred by priority and tie-breaks. |
| `weight` | `1` | Relative weight for weighted selection. |
| `timeout_seconds` | server default | Read/write timeout budget. |
| `connect_timeout_seconds` | min(10, timeout) | TCP connect timeout. |
| `read_timeout_seconds` | timeout | Per-read timeout, including between stream chunks. |
| `write_timeout_seconds` | timeout | Request write timeout. |
| `pool_timeout_seconds` | min(10, timeout) | Connection-pool wait. |
| `max_retries` | `0` | Bounded 0–5 additional attempts, controlled by the first selected upstream. |
| `headers` | `{}` | Headers sent to this upstream, including optional `Authorization`. Hop-by-hop headers are rejected. Values are excluded from repr and logs. |
| `upstream_model` | alias | Model name written into the upstream request body. |
| `runtime` | none | Free-form runtime label used in metering (for example `vllm`); defaults to the backend name. |

The upstream base URL should normally omit `/v1`; the gateway appends the
OpenAI path (`/v1/chat/completions`, `/v1/completions`, or `/v1/embeddings`). A
base URL path prefix is preserved, so `http://litellm:4000/proxy` becomes
`http://litellm:4000/proxy/v1/chat/completions`.

Configured `headers` are sent to both inference requests and health probes for
that upstream. They may include an upstream `Authorization` header; the header
map is excluded from repr and logs. The client's own `Authorization` is never
forwarded.

Duplicate `(alias, normalized upstream URL)` pairs are rejected. The
`(alias, upstream)` metric label is bounded by configuration, but adding many
upstreams increases metric cardinality.

### Backends

- `openai`: pass-through to an OpenAI-compatible service.
- `litellm`: pass-through to a LiteLLM proxy. LiteLLM performs provider
  translation. See [`integration.md`](integration.md).
- `mock`: pass-through to a test OpenAI-compatible upstream. It does not
  simulate a model by itself and should not be used in production.
- `triton`: not implemented. Requests return
  `501 unsupported_backend`; use an OpenAI-compatible front end such as LiteLLM.
  Health checks still run, but no translation is attempted.

### Retry and failover safety

The default `max_retries` is `0`. The gateway retries only:

- connect errors and timeouts before response headers,
- upstream HTTP `502`, `503`, or `504`,
- while an untried healthy upstream exists and the retry budget remains.

It does not retry arbitrary `500`, other 4xx responses, protocol errors, or any
failure after streaming has started. A read timeout before headers can still
mean the upstream began generating; configuring retries therefore permits
duplicate computation. This is documented rather than hidden. Streaming
responses are never retried after the gateway returns the `200` SSE response.

## Complete example

[`examples/gateway.yaml`](../examples/gateway.yaml),
[`examples/gateway-ha.yaml`](../examples/gateway-ha.yaml), and
[`examples/gateway-litellm.yaml`](../examples/gateway-litellm.yaml) validate
without external services. Environment placeholders use safe defaults.

## Reload

`POST /admin/upstreams/reload` reloads the same config file's `spec.models` and
`spec.routing` only: upstreams, health state where `(alias, upstream)` matches,
selection strategy, and health settings. Authentication, limits, metering,
observability, server, and key files are not reloaded; restart for those
changes. The action requires an enabled admin token and a config file path. The
response includes a note and a reload timestamp.