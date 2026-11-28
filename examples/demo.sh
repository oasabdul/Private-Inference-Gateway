#!/usr/bin/env bash
# Deterministic local demo: mock upstream + gateway + curl checks.
# Needs curl and uv. No GPU, Docker, external service, or real credential.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

UPSTREAM_PORT="${DEMO_UPSTREAM_PORT:-18001}"
GATEWAY_PORT="${DEMO_GATEWAY_PORT:-18080}"
TMPDIR_DEMO="$(mktemp -d "${TMPDIR:-/tmp}/pai-gateway-demo.XXXXXX")"
KEYS_FILE="$TMPDIR_DEMO/keys.yaml"
MOCK_PID=""
GATEWAY_PID=""

cleanup() {
  if [[ -n "$GATEWAY_PID" ]]; then
    kill "$GATEWAY_PID" 2>/dev/null || true
    wait "$GATEWAY_PID" 2>/dev/null || true
  fi
  if [[ -n "$MOCK_PID" ]]; then
    kill "$MOCK_PID" 2>/dev/null || true
    wait "$MOCK_PID" 2>/dev/null || true
  fi
  rm -rf "$TMPDIR_DEMO"
}
trap cleanup EXIT INT TERM

fail() {
  echo "DEMO FAILED: $*" >&2
  echo "--- gateway log ---" >&2
  tail -n 40 "$TMPDIR_DEMO/gateway.log" >&2 2>/dev/null || true
  echo "--- mock log ---" >&2
  tail -n 20 "$TMPDIR_DEMO/mock.log" >&2 2>/dev/null || true
  exit 1
}

wait_for() {
  local url="$1"
  local name="$2"
  local attempt
  for attempt in $(seq 1 100); do
    if [[ "$(curl -s -o /dev/null -w '%{http_code}' "$url" 2>/dev/null || true)" == "200" ]]; then
      return 0
    fi
    sleep 0.2
  done
  fail "$name did not become ready at $url"
}

DEMO_KEY="$(uv run python -c 'import secrets; print(secrets.token_urlsafe(32))')" || fail "could not generate a demo key"
if ! printf '%s\n' "$DEMO_KEY" | uv run inference-gateway hash-key \
  --tenant-id tenant_demo \
  --models chat,completions,embeddings \
  --rate-limit-per-minute 120 \
  --output "$KEYS_FILE" >/dev/null; then
  fail "hash-key failed"
fi

export GATEWAY_UPSTREAM_URL="http://127.0.0.1:${UPSTREAM_PORT}"
export GATEWAY_KEYS_FILE="$KEYS_FILE"

echo "Starting mock upstream on 127.0.0.1:${UPSTREAM_PORT}"
uv run python -m uvicorn examples.mock_upstream:app \
  --host 127.0.0.1 --port "$UPSTREAM_PORT" --log-level warning --no-access-log \
  >"$TMPDIR_DEMO/mock.log" 2>&1 &
MOCK_PID=$!

wait_for "http://127.0.0.1:${UPSTREAM_PORT}/health" "mock upstream"

echo "Starting gateway on 127.0.0.1:${GATEWAY_PORT}"
uv run inference-gateway serve \
  --config examples/gateway.yaml --host 127.0.0.1 --port "$GATEWAY_PORT" \
  --log-level warning >"$TMPDIR_DEMO/gateway.log" 2>&1 &
GATEWAY_PID=$!

wait_for "http://127.0.0.1:${GATEWAY_PORT}/ready" "gateway readiness"
BASE="http://127.0.0.1:${GATEWAY_PORT}"
AUTH=(-H "Authorization: Bearer ${DEMO_KEY}" -H "Content-Type: application/json")

echo
echo "Note: the mock upstream returns fixed text and synthetic token counts."
echo
echo "== Non-streaming chat completion =="
CHAT_RESPONSE="$(curl -fsS "$BASE/v1/chat/completions" "${AUTH[@]}" \
  -d '{"model":"chat","messages":[{"role":"user","content":"Hello from the demo"}],"max_tokens":64}')" \
  || fail "chat completion failed"
printf '%s' "$CHAT_RESPONSE" | python3 -m json.tool || fail "chat response was not JSON"
printf '%s' "$CHAT_RESPONSE" | grep -q '"usage"' || fail "chat response had no usage"

echo
echo "== Streaming completion (SSE) =="
curl -fsS -N "$BASE/v1/completions" "${AUTH[@]}" \
  -d '{"model":"completions","prompt":"Stream a short greeting from the demo","stream":true}' \
  | tee "$TMPDIR_DEMO/stream.sse" \
  || fail "streaming completion failed"
grep -q '^data: \[DONE\]' "$TMPDIR_DEMO/stream.sse" \
  || fail "stream did not include [DONE]"
grep -q 'data:.*"usage"' "$TMPDIR_DEMO/stream.sse" \
  || fail "stream did not include the final usage chunk"

echo
echo "== Embeddings =="
EMBEDDINGS_RESPONSE="$(curl -fsS "$BASE/v1/embeddings" "${AUTH[@]}" \
  -d '{"model":"embeddings","input":["first document","second document"]}')" \
  || fail "embeddings request failed"
printf '%s' "$EMBEDDINGS_RESPONSE" | python3 -m json.tool || fail "embeddings response was not JSON"
printf '%s' "$EMBEDDINGS_RESPONSE" | grep -q '"usage"' || fail "embeddings response had no usage"

echo
echo "== Model discovery =="
curl -fsS "$BASE/v1/models" -H "Authorization: Bearer ${DEMO_KEY}" \
  | python3 -m json.tool || fail "model discovery failed"

echo
echo "== Health and readiness =="
curl -fsS "$BASE/health" | python3 -m json.tool || fail "health failed"
curl -fsS "$BASE/ready" | python3 -m json.tool || fail "readiness failed"

echo
echo "== Prometheus metrics (selected series) =="
curl -fsS "$BASE/metrics" >"$TMPDIR_DEMO/metrics.txt" || fail "metrics failed"
for metric in \
  pai_gateway_requests_total \
  pai_gateway_request_duration_seconds \
  pai_gateway_active_requests \
  pai_gateway_streaming_requests \
  pai_gateway_upstream_up \
  pai_gateway_tokens_total; do
  grep -q "^${metric}" "$TMPDIR_DEMO/metrics.txt" || fail "missing metric ${metric}"
done
# Error and rate-limit counters appear once at least one sample exists, which is
# standard Prometheus behavior. They are exercised by the test suite.
grep -E '^pai_gateway_(requests_total|tokens_total|upstream_up)' "$TMPDIR_DEMO/metrics.txt" || true

echo
echo "== Authentication failure =="
AUTH_CODE="$(curl -sS -o "$TMPDIR_DEMO/auth.json" -w '%{http_code}' \
  "$BASE/v1/chat/completions" \
  -H "Authorization: Bearer invalid-demo-key" \
  -H "Content-Type: application/json" \
  -d '{"model":"chat","messages":[{"role":"user","content":"denied"}]}')" \
  || fail "auth failure request did not complete"
echo "HTTP ${AUTH_CODE}"
python3 -m json.tool <"$TMPDIR_DEMO/auth.json" || fail "auth error was not JSON"
[[ "$AUTH_CODE" == "401" ]] || fail "expected 401, got ${AUTH_CODE}"
grep -q 'invalid_api_key' "$TMPDIR_DEMO/auth.json" || fail "expected invalid_api_key"

if grep -q 'Hello from the demo' "$TMPDIR_DEMO/gateway.log"; then
  fail "prompt text leaked into gateway logs"
fi
if grep -qF "$DEMO_KEY" "$TMPDIR_DEMO/gateway.log"; then
  fail "API key leaked into gateway logs"
fi

echo
echo "Demo complete: all checks passed."
echo "The temporary key file and logs are removed on exit."