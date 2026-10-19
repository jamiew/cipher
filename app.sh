#!/usr/bin/env bash
# open Cipher in its own window (the desktop app, run from this checkout).
# uses this repo's analysis/ and media/, like serve.sh. no songs yet? the homepage has a form.
set -euo pipefail
cd "$(dirname "$0")"

if [[ "$(uname)" == Darwin && " $* " != *" --smoke "* ]]; then
  # macOS takes the Dock name and icon from an app bundle; a bare python process shows
  # up as "python3.11" with no icon. So open this checkout through a small Cipher.app.
  uv sync -q
  app=$(uv run python packaging/build.py --dev)
  out=/dev/null
  [[ -t 1 ]] && out=$(tty)
  exec open -W -n --stdout "$out" --stderr "$out" "$app" --args "$@"
fi
exec uv run python desktop.py "$@"
