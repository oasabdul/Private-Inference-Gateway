# Security

See [`SECURITY.md`](../SECURITY.md) for vulnerability reporting and supported
versions. This page describes the gateway's security properties and limitations.

## Threat model

The gateway is intended to sit between authenticated clients and private
inference upstreams on a trusted network. Relevant adversaries include:

- an unauthenticated client attempting to discover valid keys or exhaust
  resources;
- a client with a valid key attempting to access a model outside its permissions
  or exceed rate/input limits;
- a compromised or misconfigured upstream returning errors or unbounded streams;
- an operator accidentally committing or logging credentials;
- a compromised metering/security service endpoint on the network.

Physical isolation, hypervisor security, model jailbreaks, and inference-server
vulnerabilities are outside this gateway's scope. Software isolation is not
equivalent to physical isolation.

## Authentication and key storage

- API keys are stored only as Argon2id PHC hashes. Plaintext keys are never
  written by `hash-key`, never stored in the service, and never returned.
- Local verification uses `argon2-cffi`'s constant-time comparison. Argon2id
  parameters are embedded in each hash. Production `hash-key` defaults to
  memory 65536 KiB, time 3, parallelism 4; tests use deliberately cheap
  test-only parameters.
- The gateway checks expiration and revocation after matching a hash, logs the
  key ID and reason server-side, and returns one generic `401 invalid_api_key`
  to clients.
- Local mode iterates records until a match, so verification cost grows with the
  number of keys and reveals key-count-dependent timing. Use the security
  service for large key sets.
- Security-service mode sends the raw bearer token to the configured URL. Use
  TLS and a private network. Failures (transport, timeout, non-2xx except 401/403,
  malformed JSON, invalid metadata) fail closed with 503, never open.
- Successful security-service results are cached by SHA-256 digest for
  `cache_ttl_seconds`. Raw tokens are not cached. Revocation is only rechecked
  when the cache entry expires; keep the TTL short. Expiry is checked on every
  cache hit.
- Admin authentication uses a separate Argon2id hash and separate scope. Admin
  endpoints are not registered unless enabled. They should additionally be
  restricted at the network layer.

## Secrets

- Configuration supports `${VAR}` / `${VAR:-default}` values. Do not put real
  secrets in committed YAML.
- Upstream headers may contain credentials; the field is excluded from repr and
  never logged. `hash-key` creates files with mode `0600` and uses
  `O_NOFOLLOW` where supported.
- `.env.example` contains placeholders only. `.env`, local key files, and
  `keys.local.yaml` are gitignored.
- Redis URLs can contain passwords; `redis_url` is `repr=False`. Environment
  `REDIS_URL` takes precedence.
- Container images must not contain keys. Mount key files read-only. The image
  runs as UID/GID 10001.
- Do not enable httpx/httpcore DEBUG logging; they may emit raw headers.

## Logging and metrics

- JSON Lines logs include timestamp, level, service, version, message, request
  ID, model, tenant, upstream, status, latency, and error type.
- The gateway never logs request bodies, prompts, completions, tokens,
  authorization headers, API keys, or key hashes. The test suite asserts prompt
  and key absence in captured logs.
- Access logs record path only, not query strings or headers.
- Prometheus labels are bounded: model alias (or `unknown`), HTTP status/stream
  outcome, tenant, configured upstream URL, and fixed error reasons. No request
  IDs, prompts, keys, or arbitrary user input.
- Request IDs are client-visible and safe; accepting only `req_<32 hex>` prevents
  arbitrary log injection.
- `/metrics`, `/health`, `/ready`, and `/docs` are unauthenticated. Expose them
  only on trusted networks or protect them with a reverse proxy.

## Request and response controls

- Body size is checked from Content-Length before reading and enforced on
  chunked bodies while streaming.
- JSON is parsed strictly; non-object roots and NaN/Infinity constants are
  rejected. Unknown request fields are forwarded to the upstream, not rejected.
- Input character limits are character-based, not token-based. They do not
  prevent a malicious user from sending a very large body within the byte limit;
  the byte limit is the hard bound.
- Rate limiting is token-bucket per key and optional per tenant. In-memory
  buckets are per process, reset on restart, and clean up idle entries. Redis
  failures fail closed.
- Upstream connect/read/write/pool timeouts are bounded. Streams have a per-read
  timeout and an event buffer cap.
- Retries are off by default. When enabled, only connect/timeouts before headers
  and 502/503/504 are retried, never after streaming begins. A timeout before
  headers may still mean inference started; retries can duplicate computation.
- Upstream 4xx body/status is passed through. That body may expose upstream
  details or a provider error; treat it as untrusted input. `x-pai-upstream`
  reveals the configured internal URL to clients by design.
- Redirects are not followed. Config upstream URLs cannot contain credentials,
  query strings, or fragments. The gateway does not fetch user-supplied URLs.
- CORS is not enabled. Add a deliberate CORS policy at a proxy if browser clients
  need it.

## Metering

Metering events contain event ID, request ID, tenant, key ID, model alias, token
counts when reported, status, timestamps, duration, runtime, upstream, and
streaming flag. They never contain prompts or completions. The metering endpoint
should be on a trusted network; requests are sent without an authorization
header by default. Protect it with network policy or a proxy.

## Deployment hardening checklist

- Terminate TLS at a trusted proxy/ingress; do not expose plain HTTP publicly.
- Restrict `/metrics`, `/docs`, and admin routes to an operations network.
- Generate keys with `hash-key`, store the plaintext in a secret manager, and
  mount key files read-only with restrictive permissions.
- Run containers as non-root (the included image does).
- Use Redis when running multiple workers/replicas, with a password and TLS if
  the network is not trusted.
- Keep `auth.cache_ttl_seconds` short.
- Set conservative `max_body_bytes`, input, token, and rate limits.
- Keep `max_retries` at 0 unless duplicate computation is acceptable.
- Monitor `pai_gateway_upstream_errors_total`, `pai_gateway_rate_limited_total`,
  and readiness.
- Review dependencies; CI includes an advisory `pip-audit` job.

## Known limitations

- No mTLS, token scopes beyond admin/local, OAuth, OIDC, or fine-grained policy
  engine integration. OPA is a future integration point, not implemented here.
- No protection against a compromised gateway host or a privileged local user.
- Failed authentication attempts are not separately rate-limited. Argon2id is
  intentionally expensive, so a reverse proxy should apply connection and login
  rate limits to protect gateway CPU.
- Non-streaming upstream responses and upstream error bodies are buffered without
  an explicit response-size cap. Set upstream response limits at the runtime or
  proxy if this matters; the gateway's body limit applies to client requests only.
- No tokenizer, so character limits cannot enforce a model context window exactly.
- No prompt/completion logging or tracing, by design. Debugging is limited to
  metadata and upstream error types.
- No request signing, replay protection beyond idempotent metering event IDs, or
  client concurrency quotas.
- No global rate-limit coordination without Redis; Redis script correctness is
  covered by an optional integration test, not by the default hardware-free
  suite.
- Security-service mode transports the raw token to that service; this is a trust
  boundary.
- The gateway does not validate model behavior, content, jailbreaks, or
  inference-server vulnerabilities.
- No guarantee that retries or failover preserve at-most-once semantics.
- Local key reload requires a restart; there is no protected keys-only reload
  endpoint.