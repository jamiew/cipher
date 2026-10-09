#!/usr/bin/env bash
# start the http server + open the homepage in your browser.
# convenience for: PORT=8765 uv run python serve.py
# no songs yet? the homepage has a form to analyze one.
set -euo pipefail
cd "$(dirname "$0")"

PORT="${PORT:-8765}"
# 127.0.0.1, not localhost: the server binds IPv4 only and localhost may resolve to ::1
URL="http://127.0.0.1:$PORT/"
PORT="$PORT" uv run python serve.py &
SERVER_PID=$!
trap "kill $SERVER_PID 2>/dev/null || true" EXIT
# open once the port is listening (or give up if the server died)
until nc -z 127.0.0.1 "$PORT" 2>/dev/null; do
  kill -0 $SERVER_PID 2>/dev/null || exit 1
  sleep 0.1
done
open "$URL" 2>/dev/null || true
wait $SERVER_PID
