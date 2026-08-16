#!/usr/bin/env bash
# chop stems from a previously-analyzed song into a sample library.
#
# usage:
#   ./chop.sh <slug-or-analysis-dir> [--mode curated|all|grid|oneshots|loops|highlights]
#   ./chop.sh --all [--mode ...]            chop every song under analysis/
#
# examples:
#   ./chop.sh analisi-scientifiche-q4brgava61i
#   ./chop.sh analysis/bob-dylan-lay-lady-lay-official-audio-lhzesb2tnbi
#   ./chop.sh --all --mode loops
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
      sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'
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

# resolve song name from analysis.json so we can find the matching stem dir
stem_dir_for() {
  local analysis_dir="$1"
  local input
  input=$(uv run --quiet python -c "import json,sys; print(json.load(open('$analysis_dir/analysis.json'))['input'])")
  local base
  base=$(basename "$input")
  echo "analysis/stems/htdemucs_6s/${base%.*}"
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
