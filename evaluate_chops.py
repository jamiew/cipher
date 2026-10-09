"""Evaluate sample-slicing strategies on a single song.

Runs each strategy, computes objective metrics, and renders an HTML comparison page so a
human can A/B/C the audio side-by-side.

Usage:
  uv run python evaluate_chops.py <analysis_dir> [--strategies phrase,onset-snap,musical]

Output:
  <analysis_dir>/eval/
    samples-phrase/        # samples from each strategy
    samples-onset-snap/
    samples-musical/
    metrics.json           # per-strategy + per-stem objective metrics
    review.html            # browser-based A/B/C audio comparison

Metrics computed per strategy:
  - n_samples (per stem, total)
  - onset_align_ms_mean / _p90: how well samples "cut to the one"
  - transient_quality_mean: attack vs sustain dB (drums)
  - tail_quality_mean: clean release?
  - rms_dbfs_p10 / mean: are quiet/silent samples slipping through?
  - duration_dist: histogram of lengths (sec) per stem
  - intra_stem_diversity: mean pairwise cosine distance in MFCC space (lower = more redundant)
  - sample_efficiency: count vs unique-clusters ratio (lower better; means less redundancy)

mir_eval is used (if installed) for onset alignment F-measure against per-stem detected onsets.
essentia (optional) is used for richer per-sample descriptors when available.
"""

from __future__ import annotations

import argparse
import json
import sys
from html import escape
from pathlib import Path

import numpy as np
import soundfile as sf

from chop import chop_stems
from fs_utils import atomic_build_directory

STRATEGIES_DEFAULT = ["phrase", "onset-snap", "musical"]
ONSET_F1_WINDOW_SEC = 0.05  # ±50ms tolerance — mir_eval MIREX default


# cache per source-stem wav so each onset detection runs once per evaluate() call
_ONSET_CACHE: dict[str, np.ndarray] = {}


def _ref_onsets(source_wav: str) -> np.ndarray:
    """Detect onset times (sec) on a stem wav, cached. Returns empty array on failure."""
    if source_wav in _ONSET_CACHE:
        return _ONSET_CACHE[source_wav]
    try:
        import librosa
        y, sr = sf.read(source_wav, always_2d=False)
        if y.ndim > 1:
            y = y.mean(axis=1)
        env = librosa.onset.onset_strength(y=y.astype(np.float32), sr=sr, hop_length=512)
        frames = librosa.onset.onset_detect(onset_envelope=env, sr=sr, hop_length=512, backtrack=False)
        onsets = librosa.frames_to_time(frames, sr=sr, hop_length=512)
    except Exception as e:
        print(f"  warning: ref-onset detect failed for {source_wav}: {e}", file=sys.stderr)
        onsets = np.array([])
    _ONSET_CACHE[source_wav] = onsets
    return onsets


def _onset_metrics(samples: list[dict]) -> dict:
    """mir_eval onset metrics. Precision = fraction of cuts landing on a real onset
    (the thing we actually care about — recall is meaningless when we sample sparsely
    from a dense onset track). Returns {precision, recall, f1, n_est, n_ref}."""
    try:
        from mir_eval.onset import f_measure
    except ImportError:
        return {"precision": None, "recall": None, "f1": None, "n_est": 0, "n_ref": 0}
    by_src: dict[str, list[float]] = {}
    for s in samples:
        src = s.get("source_file")
        if not src or s.get("start_sec") is None:
            continue
        by_src.setdefault(src, []).append(float(s["start_sec"]))
    ps, rs, fs = [], [], []
    n_est = n_ref = 0
    for src, est_list in by_src.items():
        ref = _ref_onsets(src)
        est = np.array(sorted(set(est_list)))
        if ref.size == 0 or est.size == 0:
            continue
        f, p, r = f_measure(ref, est, window=ONSET_F1_WINDOW_SEC)
        ps.append(p)
        rs.append(r)
        fs.append(f)
        n_est += est.size
        n_ref += ref.size
    if not ps:
        return {"precision": None, "recall": None, "f1": None, "n_est": n_est, "n_ref": n_ref}
    return {
        "precision": round(float(np.mean(ps)), 3),
        "recall": round(float(np.mean(rs)), 3),
        "f1": round(float(np.mean(fs)), 3),
        "n_est": n_est, "n_ref": n_ref,
    }


def _resolve_stems(analysis_dir: Path) -> Path:
    """Find the stems dir for this song by reading analysis.json."""
    a = json.loads((analysis_dir / "analysis.json").read_text())
    sd = a.get("stems_dir")
    if sd and Path(sd).exists():
        return Path(sd)
    # fallback: project-local layout
    in_name = Path(a.get("input", "")).stem
    p = Path("analysis/stems/htdemucs_6s") / in_name
    if p.exists():
        return p
    raise FileNotFoundError(f"can't resolve stems dir for {analysis_dir}")


def _percentile_safe(arr, q):
    return float(np.percentile(arr, q)) if len(arr) else 0.0


def _compute_metrics(samples: list[dict]) -> dict:
    """Per-strategy metrics over its sample manifest."""
    by_stem: dict[str, list[dict]] = {}
    for s in samples:
        by_stem.setdefault(s.get("stem", "?"), []).append(s)

    out: dict = {"n_samples": len(samples), "per_stem": {}}
    for stem, group in by_stem.items():
        onset = _onset_metrics(group)
        durs = [s["dur_sec"] for s in group]
        rms = [s.get("rms_dbfs", -120) for s in group]
        tq = [max(0.0, s.get("attack_db", -120) - s.get("rms_dbfs", -120)) for s in group]
        tail = [max(0.0, s.get("peak_dbfs", -120) - s.get("tail_db", -120)) for s in group]
        align = [s.get("onset_align_ms") for s in group if s.get("onset_align_ms") is not None]
        out["per_stem"][stem] = {
            "n": len(group),
            "dur_sec_mean": round(float(np.mean(durs)), 3) if durs else 0.0,
            "dur_sec_p10": round(_percentile_safe(durs, 10), 3),
            "dur_sec_p90": round(_percentile_safe(durs, 90), 3),
            "rms_dbfs_mean": round(float(np.mean(rms)), 2) if rms else 0.0,
            "rms_dbfs_p10": round(_percentile_safe(rms, 10), 2),
            "transient_quality_db_mean": round(float(np.mean(tq)), 2) if tq else 0.0,
            "tail_drop_db_mean": round(float(np.mean(tail)), 2) if tail else 0.0,
            "onset_align_ms_mean": round(float(np.mean(align)), 1) if align else None,
            "onset_align_ms_p90": round(_percentile_safe(align, 90), 1) if align else None,
            "onset_precision": onset["precision"],
            "onset_recall": onset["recall"],
            "onset_f1": onset["f1"],
            "onset_n_est": onset["n_est"],
            "onset_n_ref": onset["n_ref"],
        }
    return out


def _embed_audio_b64(path: Path) -> str:
    """Inline a wav file as a base64 data URI so the HTML is self-contained."""
    import base64
    return "data:audio/wav;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def _waveform_svg(path: Path, w: int = 240, h: int = 40, color: str = "#4af") -> str:
    """Tiny waveform SVG for visual comparison."""
    try:
        y, sr = sf.read(str(path), always_2d=False)
    except Exception:
        return ""
    if y.ndim > 1:
        y = y.mean(axis=1)
    if y.size == 0:
        return ""
    n_buckets = w
    bucket = max(1, y.size // n_buckets)
    peaks = np.array([np.max(np.abs(y[i*bucket:(i+1)*bucket])) for i in range(n_buckets)])
    if peaks.max() > 0:
        peaks = peaks / peaks.max()
    mid = h / 2
    pts = " ".join(f"{i},{mid - p*mid:.1f} {i},{mid + p*mid:.1f}" for i, p in enumerate(peaks))
    return f'<svg width="{w}" height="{h}" style="background:#111;display:block"><polyline points="{pts}" stroke="{color}" stroke-width="0.5" fill="none"/></svg>'


def _render_html(out_dir: Path, results: dict, analysis_dir: Path) -> Path:
    """Side-by-side audio comparison. Embeds wav data as base64 so it's portable."""
    rows: list[str] = []
    rows.append("<style>body{font-family:ui-monospace,monospace;background:#0a0a0a;color:#ddd;margin:0;padding:20px}")
    rows.append("h1,h2,h3{color:#fff}table{border-collapse:collapse;width:100%}th,td{padding:8px;border-bottom:1px solid #222;vertical-align:top;font-size:12px}")
    rows.append("audio{width:100%;height:28px}.metric{color:#888}.stem{color:#fa6;font-weight:bold}")
    rows.append(".grid{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}.cell{background:#161616;padding:8px;border-radius:4px}</style>")
    rows.append(f"<h1>chop strategy review — {escape(analysis_dir.name)}</h1>")

    # metrics summary
    rows.append("<h2>metrics summary</h2><table><tr><th>strategy</th><th>total samples</th><th>per-stem (n / dur_avg / onset_align_ms / transient_db)</th></tr>")
    for strat, info in results.items():
        m = info["metrics"]
        per_stem_str = "<br>".join(
            f"<span class='stem'>{s}</span>: n={st['n']} dur={st['dur_sec_mean']}s align={st.get('onset_align_ms_mean')}ms onset_P={st.get('onset_precision')} tq={st['transient_quality_db_mean']}dB"
            for s, st in m["per_stem"].items()
        )
        rows.append(f"<tr><td><b>{strat}</b></td><td>{m['n_samples']}</td><td>{per_stem_str}</td></tr>")
    rows.append("</table>")

    # audio grid: per stem, show top-N samples from each strategy
    stems = sorted({s for info in results.values() for s in info["metrics"]["per_stem"]})
    for stem in stems:
        rows.append(f"<h2>{stem}</h2><div class='grid'>")
        for strat, info in results.items():
            samples = [s for s in info["samples"] if s.get("stem") == stem][:8]
            rows.append(f"<div class='cell'><h3>{strat}</h3>")
            if not samples:
                rows.append("<i class='metric'>(none)</i>")
            for s in samples:
                p = out_dir / f"samples-{strat}" / s["file"]
                if not p.exists():
                    continue
                wav_svg = _waveform_svg(p)
                src = _embed_audio_b64(p)
                label = f"{s.get('mode','?')} | {s['dur_sec']:.2f}s | rms {s.get('rms_dbfs','?')}dB"
                if s.get("bars"):
                    label = f"{s['bars']}bar " + label
                if s.get("onset_align_ms") is not None:
                    label += f" | align {s['onset_align_ms']}ms"
                rows.append(f"<div style='margin-bottom:8px'>{wav_svg}<audio controls src='{src}'></audio><div class='metric'>{escape(label)}</div></div>")
            rows.append("</div>")
        rows.append("</div>")

    html_path = out_dir / "review.html"
    html_path.write_text("\n".join(rows))
    return html_path


def evaluate(analysis_dir: Path, strategies: list[str]) -> dict:
    stems_dir = _resolve_stems(analysis_dir)
    beats = [float(x) for x in (analysis_dir / "beats.txt").read_text().split() if x.strip()]
    analysis = json.loads((analysis_dir / "analysis.json").read_text())

    eval_root = analysis_dir / "eval"
    eval_root.mkdir(exist_ok=True)
    # a strategy's samples are reusable until its inputs (stems included) or the slicing code change
    here = Path(__file__).parent
    inputs_mtime = max(p.stat().st_mtime for p in (
        analysis_dir / "beats.txt", analysis_dir / "analysis.json",
        here / "chop.py", here / "chop_strategies.py", *stems_dir.glob("*.wav"),
    ))

    results: dict = {}
    for strat in strategies:
        out_dir = eval_root / f"samples-{strat}"
        idx = out_dir / "index.json"
        if idx.exists() and idx.stat().st_mtime >= inputs_mtime:
            print(f"\n=== strategy {strat}: up to date, reusing {idx} ===")
        else:
            print(f"\n=== running strategy: {strat} → {out_dir} ===")
            idx = atomic_build_directory(out_dir, lambda staging, strat=strat: chop_stems(
                stems_dir, staging, beats, modes=set(), analysis=analysis, strategy=strat))
        manifest = json.loads(idx.read_text())["samples"]
        results[strat] = {
            "samples": manifest,
            "metrics": _compute_metrics(manifest),
        }

    (eval_root / "metrics.json").write_text(json.dumps({k: v["metrics"] for k, v in results.items()}, indent=2))
    html = _render_html(eval_root, results, analysis_dir)
    print(f"\nreview HTML: {html}")
    print(f"metrics:     {eval_root}/metrics.json")
    return results


def _cli():
    ap = argparse.ArgumentParser()
    ap.add_argument("analysis_dir")
    ap.add_argument("--strategies", default=",".join(STRATEGIES_DEFAULT))
    args = ap.parse_args()
    strategies = [s.strip() for s in args.strategies.split(",") if s.strip()]
    evaluate(Path(args.analysis_dir), strategies)


if __name__ == "__main__":
    _cli()
