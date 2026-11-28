# Development

## Setup

```bash
uv venv
uv pip install -e '.[dev]'
uv run ruff check .
uv run mypy src
uv run pytest -m "not integration" -q
```

Python 3.11+ is required. The project uses hatchling, a `src/` layout, Click for
the CLI, Pydantic v2, FastAPI, HTTPX, PyYAML, argon2-cffi, and
prometheus-client.

`uv.lock` is committed. After changing dependencies, run `uv lock` and include
the lock file in the change. CI uses `uv sync --extra dev --frozen`.

## Layout

```text
src/private_inference_gateway/
  api/           FastAPI factory, routes, proxy, SSE, middleware
  routing/       registry, selector, health checker, backend policy
  security/      keys, auth backends, rate limiting
  config.py      strict YAML schema and loader
  runtime.py     lifecycle, readiness, admin reload
  metering.py    event model and delivery queue
  metrics.py     Prometheus registry
  observability.py optional OTLP tracing
  cli.py         Click commands
tests/
  unit/          schema, keys, rate limits, routing, SSE, CLI, metering
  integration/   in-process ASGI gateway flows; marked external tests
  gpu/           placeholder; this repo has no GPU code
examples/        demo upstream, gateway YAML, client, HA/LiteLLM examples
docs/            operator and developer documentation
deploy/          Prometheus scrape configuration
```

## Make targets

```text
make install          create/refresh .venv and dev install
make lint             ruff
make typecheck        mypy src
make test             pytest -m "not integration"
make test-integration pytest -m integration
make validate         validate examples/gateway.yaml
make demo             run examples/demo.sh
make build            uv build
make docker-build     docker build (does not push/pull in this repo's demo)
make compose-config   docker compose config --quiet
make keys             generate a local gitignored key file
```

## Style

- `ruff check .` must pass.
- `mypy src` must pass.
- Keep comments meaningful; document safety behavior rather than restating code.
- Never log request bodies, headers, API keys, prompts, completions, or token
  hashes. Do not enable httpx/httpcore DEBUG logging.
- Keep Prometheus labels bounded by configuration; never add request IDs, raw
  model strings, prompts, or keys as labels.
- Add tests for behavior changes. No test may require a GPU, Docker, or an
  external service unless marked `integration` (and documented).
- Use `@pytest.mark.integration` for tests requiring Docker, Redis, network
  services, or real uvicorn processes.
- Do not add dependencies casually. Pin ranges and refresh `uv.lock`.
- Security-sensitive changes need tests for fail-closed behavior and log
  redaction.

## Adding a backend

The gateway intentionally implements pass-through only. To add a new
OpenAI-compatible backend:

1. Add the literal to `UpstreamSettings.backend` and `PASSTHROUGH_BACKENDS`.
2. If it needs a different path or headers, implement it in a dedicated adapter
   rather than branching inside the proxy.
3. Document supported behavior and limitations. Do not claim compatibility that
   is not implemented and tested.
4. Add tests using the in-process mock upstream.

Non-OpenAI protocols (for example raw Triton `/v2/models/.../infer`) require an
explicit translation layer, validation, usage mapping, streaming semantics, and
tests. Until then they must reject with `501 unsupported_backend`; do not
silently forward an OpenAI body.

## Adding a configuration field

1. Add a typed field with defaults and validation.
2. Update `docs/configuration.md` and, if client-visible, `docs/api-reference.md`.
3. Add a validation test, including unknown-key rejection expectations.
4. If the field affects reload behavior, update the admin reload note.
5. Keep secrets `repr=False` and never include them in validation errors.

## Versioning and releases

- `VERSION` and `pyproject.toml` must match (`0.1.0` currently).
- Update `CHANGELOG.md` under the new version using Keep a Changelog.
- Tag `v0.1.0` only when the changelog and tests are ready. This repository's
  initial task does not create a remote, push, or tag.
- Breaking interface changes require a major version bump.
- Container image naming convention: `ghcr.io/oasabdul/<repository>:<version>`
  and `:latest` for stable releases. This repository does not push images in the
  build task.

## Manual smoke test

```bash
uv run inference-gateway validate --config examples/gateway.yaml
./examples/demo.sh
```

For a real LiteLLM/vLLM setup, use `check-upstreams` first, then start the
gateway and send one JSON and one streaming request with a generated key.

## Documentation

All required docs live in `docs/`. Keep examples executable or clearly labelled
as illustrative. Never put a real credential in documentation, tests, or YAML.
If a limitation exists, state it next to the feature rather than burying it.