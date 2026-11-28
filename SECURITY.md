# Security policy

## Supported versions

| Version | Supported |
|---|---|
| 0.1.x | Yes |

This is an initial `0.1.0` implementation. Security fixes will be released as
patch versions of the current minor line.

## Reporting a vulnerability

Please use GitHub's private security advisory flow for this repository:

<https://github.com/oasabdul/private-inference-gateway/security/advisories/new>

If that is unavailable, contact the repository owner through their GitHub
profile. Do not open a public issue containing exploit details, credentials, or
private infrastructure addresses.

Include:

- affected version/commit,
- a concise description and impact,
- reproduction steps with secrets redacted,
- whether the issue affects auth, secret handling, prompt leakage, rate limiting,
  proxy safety, or deployment defaults,
- any suggested mitigation.

We aim to acknowledge reports within a reasonable period, coordinate a fix and
tests, and credit reporters who want credit. Do not test against systems you do
not own or have permission to test.

## Scope

In scope:

- authentication bypass, key verification flaws, expiry/revocation errors;
- model permission bypass, rate-limit bypass, fail-open behavior;
- secret or prompt leakage through logs, metrics, errors, or metering;
- request smuggling/size-limit bypass, unsafe retries, streaming data corruption;
- SSRF-like URL handling from configuration or user input;
- container running as root or shipping credentials;
- denial of service caused by unbounded queues, event buffers, or rate-limit
  memory growth.

Out of scope:

- vulnerabilities in an upstream inference server or model behavior;
- physical isolation claims;
- issues requiring a compromised gateway host or admin token;
- missing features explicitly documented as limitations (for example tokenizer
  accuracy, Triton translation, OIDC, mTLS);
- reports that require production credentials or unauthorized access.

## Security limitations

See [`docs/security.md`](docs/security.md). Key points:

- This gateway is not a substitute for physical isolation or model safety.
- Local key verification cost grows with key count; use the security service for
  large sets.
- Security-service mode sends raw bearer tokens to that service; use TLS.
- In-memory rate limits are per process; use Redis for shared enforcement.
- Retries can duplicate inference when enabled; default is zero retries.
- Upstream 4xx bodies and `x-pai-upstream` can expose internal upstream details by
  design. Treat responses as sensitive to your deployment.
- `/metrics`, `/health`, `/ready`, and `/docs` are unauthenticated by default and
  must be network-restricted.

## Dependency and container hygiene

- `uv.lock` pins the development environment.
- CI has an advisory `pip-audit` job. Treat audit results as input, not a
  guarantee.
- The container runs as UID/GID 10001 and must not contain keys.
- Never commit `.env`, key files, tokens, or local state. `.gitignore` covers
  the documented names; verify `git status` before committing.