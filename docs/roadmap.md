# Roadmap

This is a direction document, not a release commitment or a support contract.
Priorities may change when deployment experience or security findings demand it.
Items are listed roughly in the order we would like to tackle them.

## Near term

### Documentation and operator ergonomics

- Keep the FAQ, troubleshooting guide, and example configurations in sync with
  every behavior change.
- Add a short production checklist that links the existing security, deployment,
  and observability documents in one path.
- Document the security-service cache window and revocation trade-off with a
  worked example.

### Test depth on failure paths

- Exercise more upstream failure modes: slow headers, truncated SSE frames,
  connection resets after partial bodies, and malformed usage payloads.
- Add coverage for the security-service cache cleanup and capacity eviction
  behavior.
- Keep the Docker and Redis integration suite runnable on a laptop with modest
  resources.

### Configuration and reload safety

- Make reload validation failures easier to diagnose without exposing secrets in
  logs.
- Consider surfacing the active configuration revision in logs and admin
  responses so operators can confirm what a process loaded.
- Continue to reject unknown configuration fields rather than silently ignoring
  typos.

## Under consideration

- Hot reload for key files. Today local keys are loaded at startup, so key
  rotation requires a restart. Any reload design must preserve fail-closed
  behavior and avoid widening the window for a revoked key.
- A documented Redis key-prefix option for sharing a Redis instance between
  environments without collisions.
- Optional, explicit request-level tracing attributes beyond the current
  request ID, model, and tenant fields. Prompt and completion content must remain
  excluded.
- More precise readiness detail for partially healthy aliases, while keeping the
  endpoint cheap and safe for frequent probes.
- An OpenTelemetry metrics exporter alternative for deployments that cannot
  scrape Prometheus. The Prometheus endpoint remains the default.

## Deliberately out of scope

- Running models or bundling an inference engine.
- Tokenizing prompts or estimating token counts when the upstream omits usage.
- Becoming a provider-translation layer. Use LiteLLM or another proxy upstream
  when a provider-specific API must be adapted.
- Storing prompts, completions, API keys, or raw headers for debugging.
- Retrying after a streaming response has started.
- Guaranteeing exactly-once metering delivery. Delivery is best-effort with
  bounded retries; retries reuse the event ID so receivers can deduplicate.

## How to influence this list

Open a feature request issue with the operational problem, the affected scale,
and the upstream runtime in use. Security issues should follow
[`SECURITY.md`](../SECURITY.md) instead of a public issue.
