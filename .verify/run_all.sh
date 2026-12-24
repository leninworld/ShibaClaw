#!/usr/bin/env bash
set -euo pipefail

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
VENV="$ROOT/../.venv"
WORK="$ROOT/work"
MOCK_PORT=${MOCK_PORT:-18000}
HTTP_PORT=${HTTP_PORT:-}
HTTPS_PORT=${HTTPS_PORT:-}
MOCK_PID=""
SHIBA_PID=""

stop_pid() {
  local pid=${1:-}
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    kill -TERM -- "-$pid" 2>/dev/null || true
    local count=0
    while kill -0 "$pid" 2>/dev/null && [ "$count" -lt 50 ]; do
      sleep 0.1
      count=$((count + 1))
    done
    if kill -0 "$pid" 2>/dev/null; then
      kill -KILL -- "-$pid" 2>/dev/null || true
    fi
  fi
}

cleanup() {
  stop_pid "$SHIBA_PID"
  stop_pid "$MOCK_PID"
  # kill anything left over that runs from this lane (gateway child, proxies)
  LANE_DIR=$(CDPATH= cd -- "$ROOT/.." && pwd)
  pkill -TERM -f "$LANE_DIR/(\.venv|verify)" 2>/dev/null || true
  sleep 1
}
trap cleanup EXIT INT TERM

port_free() {
  "$VENV/bin/python" - "$1" <<'PY'
import socket, sys
s = socket.socket()
try:
    s.bind(("127.0.0.1", int(sys.argv[1])))
except OSError:
    raise SystemExit(1)
finally:
    s.close()
PY
}

if [ -z "$HTTP_PORT" ]; then
  HTTP_PORT=80
  port_free "$HTTP_PORT" || HTTP_PORT=18080
fi
if [ -z "$HTTPS_PORT" ]; then
  HTTPS_PORT=443
  port_free "$HTTPS_PORT" || HTTPS_PORT=18443
fi
port_free "$HTTP_PORT" || { echo "HTTP port $HTTP_PORT is unavailable" >&2; exit 1; }
port_free "$HTTPS_PORT" || { echo "HTTPS port $HTTPS_PORT is unavailable" >&2; exit 1; }
port_free "$MOCK_PORT" || { echo "mock port $MOCK_PORT is unavailable" >&2; exit 1; }

mkdir -p "$WORK/results" "$WORK/logs"
rm -f "$WORK/results/nginx.json" "$WORK/results/caddy.json" "$WORK/results/traefik.json"
rm -f "$WORK/logs/mock-llm.jsonl"

bash "$ROOT/certs.sh" >"$WORK/logs/certs.log" 2>&1
"$VENV/bin/python" "$ROOT/extract_configs.py" \
  --http-port "$HTTP_PORT" --https-port "$HTTPS_PORT"

"$VENV/bin/python" "$ROOT/process_group.py" "$VENV/bin/python" \
  "$ROOT/mock_llm.py" --port "$MOCK_PORT" \
  --log "$WORK/logs/mock-llm.jsonl" >"$WORK/logs/mock-llm.log" 2>&1 &
MOCK_PID=$!

"$VENV/bin/python" - "$MOCK_PORT" <<'PY'
import sys, time, urllib.request
port = int(sys.argv[1])
deadline = time.monotonic() + 15
last = None
while time.monotonic() < deadline:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=2) as response:
            if response.status == 200:
                break
    except Exception as exc:
        last = exc
    time.sleep(.2)
else:
    raise SystemExit(f"mock provider did not become healthy: {last}")
PY

for proxy in ${PROXIES:-nginx caddy traefik}; do
  HOME_DIR="$WORK/home-$proxy"
  rm -rf "$HOME_DIR"
  "$VENV/bin/python" "$ROOT/setup_home.py" --home "$HOME_DIR" --mock-port "$MOCK_PORT"

  HOME="$HOME_DIR" \
  PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring \
  HOSTED_VLLM_API_KEY=local-verification-key \
  "$VENV/bin/python" "$ROOT/process_group.py" "$VENV/bin/shibaclaw" \
    web --host 127.0.0.1 --port 3000 --with-gateway \
    >"$WORK/logs/shibaclaw-$proxy.log" 2>&1 &
  SHIBA_PID=$!

  "$VENV/bin/python" - <<'PY'
import time, urllib.request
deadline = time.monotonic() + 90
last = None
while time.monotonic() < deadline:
    try:
        with urllib.request.urlopen("http://127.0.0.1:3000/api/auth/status", timeout=2) as response:
            if response.status == 200:
                break
    except Exception as exc:
        last = exc
    time.sleep(.5)
else:
    raise SystemExit(f"ShibaClaw did not become healthy: {last}")
PY

  "$VENV/bin/python" "$ROOT/e2e.py" --proxy "$proxy" \
    --http-port "$HTTP_PORT" --https-port "$HTTPS_PORT" \
    --mock-log "$WORK/logs/mock-llm.jsonl"

  stop_pid "$SHIBA_PID"
  SHIBA_PID=""
  pkill -TERM -f "$(CDPATH= cd -- "$ROOT/.." && pwd)/.venv/bin/python -m shibaclaw" 2>/dev/null || true; sleep 2
done

echo "All proxy checks passed. Results: $WORK/results"
