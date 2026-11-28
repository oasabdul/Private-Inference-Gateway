# Installation

## Requirements

- Python 3.11, 3.12, or 3.13.
- An OpenAI-compatible upstream HTTP service (vLLM, SGLang, LiteLLM, or the included mock).
- No GPU is required on the gateway host. GPU requirements belong to the
  inference runtime, not this repository.

## Install from a checkout with uv (recommended)

```bash
cd private-inference-gateway
uv venv
uv pip install -e '.[dev]'
uv run inference-gateway version
```

`uv.lock` pins the development environment. For a production environment:

```bash
uv venv
uv pip install .
# optional extras:
uv pip install '.[redis,otel]'
```

## Install with pip

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install .
```

The package exposes the `inference-gateway` console script. You can also run
`python -m private_inference_gateway`.

## Optional extras

| Extra | Purpose |
|---|---|
| `redis` | Shared token-bucket rate limiting via Redis. Required when `spec.limits.rate_limit_backend: redis` or when running multiple workers/replicas. |
| `otel` | OpenTelemetry SDK, OTLP HTTP exporter, and FastAPI instrumentation. Required when `spec.observability.otel_enabled: true`. |

The core service does not require either extra. Enabling an extra that is not
installed produces a clear startup error; `validate` does not need the extra.

## Create an API key

Generate a key in your shell and pipe it to the CLI so the plaintext does not
appear in shell history or process arguments:

```bash
MY_KEY="$(python -c 'import secrets; print("sk-" + secrets.token_urlsafe(32))')"
printf '%s\n' "$MY_KEY" | inference-gateway hash-key \
  --tenant-id tenant_acme \
  --models chat,completions \
  --rate-limit-per-minute 120 \
  --output keys.yaml
```

The output file contains an Argon2id hash, a generated `key_id`, and the
tenant/model permissions. It never contains the plaintext key. File mode is
`0600`; `--force` is required to overwrite an existing file. Keep `$MY_KEY`
somewhere safe, such as your secret manager.

## Configure

Copy an example and edit it:

```bash
cp examples/gateway.yaml gateway.yaml
cp examples/keys.example.yaml keys.example.yaml
# generate a real key file, then point the config at it:
printf '%s\n' "$MY_KEY" | inference-gateway hash-key \
  --tenant-id tenant_acme --models chat,completions --output keys.yaml
GATEWAY_KEYS_FILE=keys.yaml uv run inference-gateway validate --config gateway.yaml
```

The copied example config looks for `keys.example.yaml` (relative to the config
file). Set `GATEWAY_KEYS_FILE` to an absolute path, or edit `auth.keys_file`, to
use your generated file. Relative `keys_file` paths are resolved relative to the
directory containing the gateway configuration file.

## Run

```bash
uv run inference-gateway serve --config gateway.yaml
```

Use `--host` and `--port` to override the YAML values. Graceful shutdown is
triggered by `SIGTERM` or `SIGINT`; in-flight requests are given
`server.shutdown_grace_seconds` to finish.

## Run with Docker

The repository includes a multi-stage `Dockerfile` that runs as UID/GID 10001:

```bash
docker build -t private-inference-gateway:0.1.0 .
docker run --rm -p 8080:8080 \
  -e GATEWAY_KEYS_FILE=/etc/pai/keys.yaml \
  -v "$PWD/gateway.yaml:/etc/pai/gateway.yaml:ro" \
  -v "$PWD/keys.yaml:/etc/pai/keys.yaml:ro" \
  private-inference-gateway:0.1.0
```

The YAML `auth.keys_file` (or `GATEWAY_KEYS_FILE`) must point at
`/etc/pai/keys.yaml` inside the image. Also set the upstream URL for the
container network. Do not bake keys into images. See
[`deployment.md`](deployment.md) for Compose.

## TLS

The gateway serves plain HTTP. Terminate TLS at a reverse proxy or ingress, then
forward to the gateway over a trusted network. The security service and metering
connections should also use TLS when they cross untrusted networks.

## Verify

```bash
uv run inference-gateway validate --config examples/gateway.yaml
uv run pytest -m "not integration" -q
./examples/demo.sh
```

The demo starts a mock upstream and the gateway, exercises JSON and SSE traffic,
checks health/readiness/metrics and an auth failure, and requires no GPU or
Docker.