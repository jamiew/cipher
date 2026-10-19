#!/usr/bin/env bash
# open Cipher in its own window (the desktop app, run from this checkout).
# uses this repo's analysis/ and media/, like serve.sh. no songs yet? the homepage has a form.
set -euo pipefail
cd "$(dirname "$0")"
exec uv run python desktop.py "$@"
