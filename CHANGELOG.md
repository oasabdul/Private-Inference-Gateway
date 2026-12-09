# Changelog

All notable changes are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- OpenAI-compatible `POST /v1/embeddings` pass-through with the same
  authentication, model-alias routing, health-based upstream selection,
  body/input limits, timeouts, error mapping, request IDs, Prometheus metrics,
  and optional metering as the completion endpoints. Embeddings are
  non-streaming; `stream: true` is rejected with an OpenAI-style 400. Usage is
  read from the upstream response and never estimated, so metering reports
  `usage_status: partial` when only `prompt_tokens` is present.

### Changed

- `hash-key --help` now documents the tenant identifier format, the expiry
  timestamp shape, and the per-key rate-limit option; invalid `--expires-at`
  values report the expected ISO 8601 form.

### Security

- Added regression coverage for the security-service authentication cache: a
  cached entry is rejected once its credential expiry passes, without another
  request to the security service.

## [0.1.0] - 2026-11-28

### Added

- OpenAI-compatible `POST /v1/chat/completions` and `POST /v1/completions`
  proxying, both JSON and SSE, with model alias rewriting, `[DONE]` preservation,
  usage capture, mid-stream error translation, and cancellation propagation.
- `GET /v1/models`, `GET /health`, `GET /ready`, and `GET /metrics`.
- Argon2id local API keys with expiry, revocation, model permissions, per-key
  rate limits, and generic client failures with server-side key-ID reasons.
- Security-service authentication mode with short SHA-256-digest cache and
  fail-closed behavior.
- Priority, weighted, and least-errors routing over healthy upstreams, background
  health probes, circuit state with cooldown, and bounded pre-response failover.
- In-memory token-bucket rate limiting per key and tenant; optional Redis backend
  with an atomic Lua token bucket. Rate-limit headers and 429 responses.
- Request body limits from Content-Length and chunked reads, character-based
  input limits, max-token and choice bounds, strict JSON/stream validation.
- Per-upstream connect/read/write/pool timeouts and safe retry policy (never after
  streaming starts; default retries 0).
- Prometheus metrics with bounded labels for requests, durations, active and
  streaming requests, upstream errors, upstream health, known tokens, rate
  limits, and metering delivery.
- Structured JSON logs with required fields and no prompt/completion/key/header
  logging; human-readable text mode.
- Optional fire-and-forget metering events with bounded queue, retries,
  idempotent event IDs, and explicit `usage_status` of
  `available | partial | unavailable` instead of fabricated counts. The payload
  includes `total_tokens` only when it can be computed, carries
  `error_code`/`upstream`/`streaming` in `metadata`, uses
  `success | failed | cancelled` status, and supports a bearer ingest token via
  `metering.api_key`.
- Tenant IDs enforce the collection form `tenant_<slug>` (hyphenated slug,
  underscore prefix) across API keys, auth, logging, and metering examples.
- Optional OTLP HTTP tracing with request ID/model/tenant attributes and no
  prompt content.
- Protected admin upstream listing and models/routing reload.
- CLI: `serve`, `validate`, `hash-key`, `check-upstreams`, `version`.
- Example gateway, HA, and LiteLLM configurations; deterministic mock upstream;
  `examples/demo.sh`; Python client.
- Dockerfile, Docker Compose with mock upstream and optional Redis/Prometheus
  profiles, Prometheus scrape config, CI matrix, Makefile, docs, and tests.

### Known limitations

- `triton` backend translation is not implemented; requests return 501.
- No tokenizer; input limits are character-based.
- In-memory rate limits and health state are per process.
- Redis and Docker integration tests are optional and excluded by default.
- Not all OpenAI endpoints or fields are implemented; unknown JSON fields are
  passed through to the upstream.
- Retrying timeouts before headers can duplicate inference (disabled by default).
- No mTLS, OIDC, OPA, or prompt/completion logging.

[Unreleased]: https://github.com/oasabdul/Private-Inference-Gateway/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/oasabdul/Private-Inference-Gateway/releases/tag/v0.1.0