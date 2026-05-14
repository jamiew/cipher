#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PORT=8765
SERVE=false
ARGS=()
for arg in "$@"; do
  if [[ "$arg" == "--serve" ]]; then
    SERVE=true
  else
    ARGS+=("$arg")
  fi
done

# run analysis if any non-flag args were given
if [[ ${#ARGS[@]} -gt 0 ]]; then
  uv run python analyze.py "${ARGS[@]}"
fi

# serve mode
if [[ "$SERVE" == "true" ]]; then
  # find newest report.html under analysis/
  REPORT=$(find analysis -name report.html -type f -print0 2>/dev/null | xargs -0 ls -t 2>/dev/null | head -1 || true)
  if [[ -z "$REPORT" ]]; then
    echo "no report.html found under analysis/ — run an analysis first"
    exit 1
  fi
  URL="http://localhost:$PORT/$REPORT"
  echo
  echo "→ serving from $(pwd) on port $PORT"
  echo "→ opening: $URL"
  python3 -m http.server "$PORT" >/dev/null 2>&1 &
  SERVER_PID=$!
  trap "kill $SERVER_PID 2>/dev/null || true" EXIT
  sleep 0.4
  open "$URL" 2>/dev/null || true
  echo "→ ctrl+c to stop"
  wait $SERVER_PID
  exit 0
fi

# nothing to do: just show usage
if [[ ${#ARGS[@]} -eq 0 ]]; then
  echo "usage:"
  echo "  ./analyze.sh <audio file | youtube URL>       analyze a track"
  echo "  ./analyze.sh --serve                          start http server + open latest report"
  echo "  ./analyze.sh <input> --serve                  analyze then serve"
  exit 1
fi
