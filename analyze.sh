#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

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

# serve mode lives in serve.sh; --serve kept so "analyze then view" stays one command
if [[ "$SERVE" == "true" ]]; then
  exec ./serve.sh
fi

# nothing to do: just show usage
if [[ ${#ARGS[@]} -eq 0 ]]; then
  echo "usage:"
  echo "  ./analyze.sh <audio file | youtube URL>       analyze a track"
  echo "  ./analyze.sh <input> --serve                  analyze then serve"
  echo "  ./serve.sh                                    start http server + open latest report"
  exit 1
fi
