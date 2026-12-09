# Contributing

Thank you for improving private AI infrastructure. This repository is one of a
set of independent projects; do not modify another repository from a change
here.

## Development setup

```bash
uv venv
uv pip install -e '.[dev]'
uv run ruff check .
uv run mypy src
uv run pytest -m "not integration" -q
uv run inference-gateway validate --config examples/gateway.yaml
```

Python 3.11+ is required. If you change dependencies, run `uv lock` and commit
`uv.lock` together with `pyproject.toml`.

## What to test

- Unit tests for pure logic (config, keys, rate limiting, routing, SSE parsing,
  metering, CLI).
- In-process ASGI tests for proxy wiring, headers, streaming, auth, limits,
  failover, metrics, and log redaction.
- Mark tests that require Docker, Redis, a real network service, or a real
  uvicorn process `@pytest.mark.integration`. Document prerequisites in the test
  and in `docs/testing.md`.
- Never require a GPU for basic contribution.
- Assert that prompts, API keys, authorization headers, and token hashes do not
  appear in logs or metric labels.
- Use throwaway keys with cheap test-only Argon2 parameters; never commit real
  credentials.

## Code style

- `ruff check .` and `mypy src` must pass.
- Optional pre-commit hooks run the same Ruff lint and format checks before
  each commit:
  ```bash
  uv pip install pre-commit
  uv run pre-commit install
  uv run pre-commit run --all-files
  ```
  The hooks do not replace CI; run the full verification commands before
  opening a pull request.
- Keep the gateway a pass-through. Do not add provider-specific translation that
  duplicates LiteLLM without an explicit design and tests.
- Fail closed for authentication and rate-limit backend outages.
- Do not retry after a streaming response starts. Do not fabricate token counts.
- Keep Prometheus label cardinality bounded. Do not add request IDs, raw prompts,
  keys, or arbitrary user input as labels.
- Never log request bodies or headers. Do not enable httpx/httpcore DEBUG logging
  in the service configuration.
- Document limitations honestly and next to the feature.

## Pull requests

1. Open an issue or describe the problem and expected behavior.
2. Keep the change focused; include tests and documentation updates.
3. Update `CHANGELOG.md` under `Unreleased` or the next version.
4. Confirm the default test command and both examples validate:
   ```bash
   uv run ruff check .
   uv run mypy src
   uv run pytest -m "not integration" -q
   uv run inference-gateway validate --config examples/gateway.yaml
   ./examples/demo.sh
   ```
5. Do not commit `.env`, keys, tokens, model artifacts, or generated build
   output. The `.gitignore` covers common local files; verify staged content.

## Security reports

Do not open a public issue for a vulnerability. Follow `SECURITY.md`.

## Licence

Contributions are licensed under Apache-2.0. By submitting a pull request you
confirm you have the right to contribute the code under that licence.