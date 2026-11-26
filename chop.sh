#!/usr/bin/env bash
# chop stems from a previously-analyzed song into a sample library.
#
# usage:
#   ./chop.sh <slug-or-analysis-dir> [--mode curated|all|grid|oneshots|loops|highlights]
#   ./chop.sh --all [--mode ...]            chop every song under analysis/
#
# curated (default) replaces samples/ with one small set per song; the other
# modes write raw slices (often thousands) on top of what is already there.
#
# examples:
#   ./chop.sh analisi-scientifiche-q4brgava61i
#   ./chop.sh analysis/bob-dylan-lay-lady-lay-official-audio-lhzesb2tnbi
#   ./chop.sh --all
set -euo pipefail
cd "$(dirname "$0")"

MODE="curated"
ALL=false
TARGETS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --all) ALL=true; shift ;;
    --mode=*) MODE="${1#--mode=}"; shift ;;
    --mode) MODE="$2"; shift 2 ;;
    -h|--help)
      sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) TARGETS+=("$1"); shift ;;
  esac
done

if [[ "$ALL" == "true" ]]; then
  TARGETS=()
  for d in analysis/*/; do
    [[ -f "$d/beats.txt" ]] && TARGETS+=("$d")
  done
fi

if [[ ${#TARGETS[@]} -eq 0 ]]; then
  echo "usage: ./chop.sh <slug-or-analysis-dir> [--mode curated|all|grid|oneshots|loops|highlights]"
  echo "       ./chop.sh --all [--mode ...]"
  exit 1
fi

# prefer analysis.json's stems_dir, else the project-local demucs folder for its input
stem_dir_for() {
  uv run --quiet python - "$1/analysis.json" <<'PY'
import json, sys
from pathlib import Path
from fs_utils import stem_folder
a = json.load(open(sys.argv[1]))
sd = a.get("stems_dir")
print(sd if sd and Path(sd).is_dir() else stem_folder(Path(a['input']).stem))
PY
}

for t in "${TARGETS[@]}"; do
  # accept either a slug or a full path
  if [[ -d "$t" ]]; then
    DIR="${t%/}"
  elif [[ -d "analysis/$t" ]]; then
    DIR="analysis/$t"
  else
    echo "  [skip] not found: $t"
    continue
  fi

  if [[ ! -f "$DIR/beats.txt" ]]; then
    echo "  [skip] no beats.txt in $DIR — run analyze first"
    continue
  fi

  STEMS=$(stem_dir_for "$DIR")
  if [[ ! -d "$STEMS" ]]; then
    echo "  [skip] no stem dir at $STEMS"
    continue
  fi

  echo "→ chopping $DIR (mode=$MODE)"
  echo "  stems: $STEMS"
  uv run python chop.py "$STEMS" "$DIR/beats.txt" "$DIR/samples" --mode "$MODE" --analysis-json "$DIR/analysis.json"
done
