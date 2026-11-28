# Deployment

## Container

```bash
docker build -t private-inference-gateway:0.1.0 .
docker run --rm -p 8080:8080 \
  -e GATEWAY_KEYS_FILE=/etc/pai/keys.yaml \
  -e PAI_LOG_LEVEL=info \
  -v "$PWD/gateway.yaml:/etc/pai/gateway.yaml:ro" \
  -v "$PWD/keys.yaml:/etc/pai/keys.yaml:ro" \
  private-inference-gateway:0.1.0
```

The image runs as UID/GID 10001, installs the package with pip, and does not
contain keys. `auth.keys_file` must resolve inside the container
(`/etc/pai/keys.yaml` above). Health checks call `/health`.

## Docker Compose

Default services: gateway and mock upstream. Profiles add Redis and Prometheus.

```bash
# the example key file cannot authenticate anyone; generate a usable one
make keys
GATEWAY_KEYS_MOUNT=./keys.local.yaml docker compose up --build

# Redis-backed rate limiting (the image includes the redis client extra)
GATEWAY_RATE_LIMIT_BACKEND=redis GATEWAY_KEYS_MOUNT=./keys.local.yaml \
  docker compose --profile redis up --build
```

The image includes the `redis` extra but not `otel`. OpenTelemetry requires a
derived image with `pip install '.[otel]'`. The Compose profile starts Redis; the
gateway only uses it when `GATEWAY_RATE_LIMIT_BACKEND=redis` is set.

Prometheus:

```bash
GATEWAY_KEYS_MOUNT=./keys.local.yaml \
  docker compose --profile observability up --build
# scrape UI at http://127.0.0.1:9090
```

The Prometheus config scrapes `gateway:8080/metrics`. The Redis service exposes
6379 only on the internal Compose network in this file.

## Generate keys on the host

```bash
make keys
# prints the path; the plaintext was not stored
GATEWAY_KEYS_MOUNT=./keys.local.yaml docker compose up
```

For production, generate keys in your secret manager, write the key file with
mode 0600, mount it read-only, and do not leave plaintext in shell history. The
`hash-key` command reads stdin and never echoes the key. The container runs as
UID/GID 10001; on Linux a bind-mounted 0600 file owned by your host user may not
be readable inside the container. Use a Docker secret or adjust ownership
(`sudo chown 10001:10001 keys.local.yaml`) before mounting. Docker Desktop often
maps permissions more permissively; do not rely on that for production.

## Multiple workers and replicas

- In-memory rate limits and health state are per process.
- Use Redis for shared rate limiting with `--workers > 1` or multiple replicas.
- Health checks and routing decisions remain local to each process; that is
  acceptable for independent upstream health, but admin reload does not
  propagate across processes.
- Prometheus scrapes each replica separately; aggregate in PromQL.

## Reverse proxy requirements

- Terminate TLS at the proxy.
- Disable response buffering for `/v1/*` SSE responses.
- Pass through HTTP/1.1 chunked responses; do not set a short idle timeout below
  the upstream's stream inter-chunk interval.
- Restrict `/metrics`, `/docs`, `/openapi.json`, and `/admin/*` to operations
  networks.
- Do not add request-body logging at the proxy.
- Preserve `x-pai-request-id` only if it comes from this gateway; the gateway
  validates incoming IDs itself.

## Kubernetes notes

No manifests are included. A minimal deployment needs:

- the image, a read-only config ConfigMap, and a read-only key Secret mount;
- a readiness probe on `/ready` and liveness on `/health`;
- a Service port 8080;
- a PodDisruptionBudget and multiple replicas if required;
- Redis with TLS/password for shared rate limits, or one replica with memory
  limits;
- network policies limiting `/metrics` and admin access;
- a ServiceMonitor scraping `/metrics`.

Use `PAI_CONFIG_FILE` if the default `/etc/pai/gateway.yaml` is not used. Do not
put key files or plaintext in ConfigMaps; use Secrets and restrictive file modes.

## Graceful shutdown

Set `server.shutdown_grace_seconds` and ensure the orchestrator's termination
grace exceeds it plus metering drain time (capped at 10s). Uvicorn stops
accepting, waits for in-flight requests, the runtime stops health probes, and
metering drains with a bound. Streaming responses longer than the grace period
are interrupted.

## Known deployment limitations

- The sample Compose file uses the example key with no known plaintext; it is a
  secure placeholder, not a working credential.
- Bind-mounted key files must be readable by container UID/GID 10001 on Linux;
  adjust ownership or use Docker secrets.
- The sample Docker image does not install the OpenTelemetry extra. Build a
  derived production image with `pip install '.[otel]'` if tracing is enabled.
- No TLS listener, autoscaling configuration, service mesh, or OIDC integration
  is included.