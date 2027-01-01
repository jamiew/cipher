#!/usr/bin/env bash
# analyze one song from the terminal. the web app (./serve.sh) runs this for you.
set -euo pipefail
cd "$(dirname "$0")"

if [[ $# -eq 0 ]]; then
  echo "usage: ./analyze.sh <audio file | YouTube URL | PD2027 recording URL> [--profile quick|standard|full]"
  exit 1
fi
exec uv run python analyze.py "$@"
