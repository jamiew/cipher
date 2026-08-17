"""Replace legacy sample corpora with one small curated set per song."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time
from pathlib import Path

from chop import chop_stems
from fs_utils import atomic_build_directory


ROOT = Path(__file__).parent.resolve()
ANALYSIS_ROOT = ROOT / "analysis"
AUDIT_PATH = ANALYSIS_ROOT / "_rate" / "sample-refresh.json"


def _tree_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def _atomic_audit(data: dict) -> None:
    AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = AUDIT_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, AUDIT_PATH)


def _stem_dir(song_dir: Path, analysis: dict) -> Path:
    stored = Path(analysis.get("stems_dir", ""))
    if stored.is_dir():
        return stored
    source_name = Path(analysis.get("input", "")).stem
    local = ANALYSIS_ROOT / "stems" / "htdemucs_6s" / source_name
    if local.is_dir():
        return local
    raise FileNotFoundError(f"No stems found for {song_dir.name}")


def refresh(song_dir: Path) -> dict:
    if song_dir.parent.resolve() != ANALYSIS_ROOT or song_dir.is_symlink():
        raise ValueError(f"Unsafe analysis path: {song_dir}")
    analysis = json.loads((song_dir / "analysis.json").read_text())
    stems = _stem_dir(song_dir, analysis)
    beats = [float(value) for value in (song_dir / "beats.txt").read_text().split()]
    samples = song_dir / "samples"
    evaluation = song_dir / "eval"
    before = _tree_bytes(samples) + _tree_bytes(evaluation)

    index = atomic_build_directory(
        samples,
        lambda staging: chop_stems(
            stems, staging, beats, set(), analysis=analysis, strategy="musical"
        ),
    )
    shutil.rmtree(evaluation, ignore_errors=True)
    manifest = json.loads(index.read_text())
    # Reports embed their sample manifest. Rebuild them after replacing files so
    # links and counts cannot point at deleted raw slices.
    from analyze import render_report_from_cache
    report_html = render_report_from_cache(song_dir)
    if report_html:
        (song_dir / "report.html").write_text(report_html)
    return {
        "song": song_dir.name,
        "status": "done",
        "before_bytes": before,
        "after_bytes": _tree_bytes(samples),
        "n_samples": manifest["n_samples"],
        "elapsed_sec": manifest.get("timings", {}).get("totals", {}).get("all"),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--all", action="store_true", help="refresh every analysed song")
    parser.add_argument("--dry-run", action="store_true", help="list targets and sizes only")
    args = parser.parse_args()
    if not args.all:
        parser.error("--all is required")

    targets = sorted(
        path for path in ANALYSIS_ROOT.iterdir()
        if path.is_dir() and (path / "analysis.json").exists()
    )
    if args.dry_run:
        for song in targets:
            size = _tree_bytes(song / "samples") + _tree_bytes(song / "eval")
            print(f"{song.name}: {size / 1024**2:.1f} MiB")
        print(f"{len(targets)} songs")
        return 0

    audit = {"started": time.time(), "status": "running", "songs": []}
    _atomic_audit(audit)
    failures = 0
    for position, song in enumerate(targets, 1):
        print(f"\n[{position}/{len(targets)}] {song.name}")
        try:
            result = refresh(song)
            saved = (result["before_bytes"] - result["after_bytes"]) / 1024**2
            print(f"  {result['n_samples']} samples · saved {saved:.1f} MiB")
        except Exception as exc:
            failures += 1
            result = {"song": song.name, "status": "error", "error": str(exc)}
            print(f"  error: {exc}")
        audit["songs"].append(result)
        _atomic_audit(audit)

    (ANALYSIS_ROOT / "_rate" / "samples.json").unlink(missing_ok=True)
    audit.update({
        "ended": time.time(),
        "status": "done" if failures == 0 else "error",
        "failures": failures,
    })
    _atomic_audit(audit)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
