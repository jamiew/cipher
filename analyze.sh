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
    cat <<'EOF'
⚠  no report.html found under analysis/ — nothing to serve yet.

run an analysis first. try one of these (any genre):

  # hip-hop · A Tribe Called Quest, "Can I Kick It?"
  ./analyze.sh "https://www.youtube.com/watch?v=D-uV8TGjaGU"

  # rock · Led Zeppelin, "Whole Lotta Love"
  ./analyze.sh "https://www.youtube.com/watch?v=HibBnC6SVk8"

  # funk · James Brown, "Funky Drummer" (the most-sampled break ever)
  ./analyze.sh "https://www.youtube.com/watch?v=AoQ4AtsFWVM"

  # electronic · Daft Punk, "Around the World"
  ./analyze.sh "https://www.youtube.com/watch?v=K0HSD_i2DvA"

  # jazz · Miles Davis, "So What" (Kind of Blue, 1959)
  ./analyze.sh "https://www.youtube.com/watch?v=ylXk1LBvIqU"

  # country · Dolly Parton, "Jolene"
  ./analyze.sh "https://www.youtube.com/watch?v=Ixrje2rXLMA"

then ./analyze.sh --serve (or: make serve) to view the report.
EOF
    exit 1
  fi
  # warn if the matched report exists but its stems/samples are missing
  REPORT_DIR=$(dirname "$REPORT")
  if [[ ! -f "$REPORT_DIR/analysis.json" ]]; then
    echo "⚠  $REPORT exists but $REPORT_DIR/analysis.json is missing — report may be broken."
  fi
  if [[ ! -d "$REPORT_DIR/samples" ]]; then
    echo "ℹ  no samples in $REPORT_DIR — sample browser will be empty. run: ./chop.sh $(basename "$REPORT_DIR")"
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
