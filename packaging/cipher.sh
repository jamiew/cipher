#!/bin/sh
# Desktop launcher for macOS (Cipher.app/Contents/MacOS/Cipher) and Linux (Cipher/cipher).
# The first launch uses the bundled uv to install Python and the analysis
# libraries (about 2 GB) into the user data folder; later launches start in seconds.
set -eu

HERE="$(cd "$(dirname "$0")" && pwd)"
case "$(uname)" in
  Darwin)
    RT="$HERE/../Resources/runtime"
    DEFAULT_HOME="$HOME/Library/Application Support/Cipher"
    # Finder starts apps with a bare PATH; lyrics need Homebrew's whisperkit-cli
    PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.cargo/bin"
    ;;
  *)
    RT="$HERE/runtime"
    DEFAULT_HOME="${XDG_DATA_HOME:-$HOME/.local/share}/Cipher"
    ;;
esac

export CIPHER_HOME="${CIPHER_HOME:-$DEFAULT_HOME}"
export UV_PROJECT_ENVIRONMENT="$CIPHER_HOME/env"
export UV_PYTHON_INSTALL_DIR="$CIPHER_HOME/python"
# the app folder is read-only (and signed on macOS), so keep bytecode out of it
export PYTHONPYCACHEPREFIX="$CIPHER_HOME/pycache"
export PATH
mkdir -p "$CIPHER_HOME"

if [ "${1:-}" = --cli ]; then
  shift
  exec "$RT/uv" run --project "$RT/app" --frozen --no-dev --python-preference only-managed \
    python "$RT/app/sample_cli.py" "$@"
fi

if [ ! -x "$UV_PROJECT_ENVIRONMENT/bin/python" ] && [ "$(uname)" = Darwin ]; then
  osascript -e 'display notification "First launch: installing Python and the audio models. This takes a few minutes." with title "Cipher"' || true
fi

exec "$RT/uv" run --project "$RT/app" --frozen --no-dev --python-preference only-managed \
  python "$RT/app/desktop.py" "$@" >>"$CIPHER_HOME/cipher.log" 2>&1
