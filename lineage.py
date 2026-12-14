"""Sample generations: keep your marked samples when a song is cut again.

Each cut of a song's samples is a generation (v1, v2, ...), stored as `generation` on every
index row (rows without one are v1). When a song is analysed or re-cut again:

- the new set is the next generation;
- every sample you starred, trimmed or chained is kept, moved to samples/v<N>/ so its name
  can't clash with the new cut, and its marks follow it;
- each kept starred sample gets a new version on the new grid, tagged `recut_of` with the
  kept sample's file. When the new set already has a cut of the same spot, that cut is
  tagged instead of cutting a duplicate.

Unmarked samples from the old generation (including ones you dug or cut more of) go.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path

import marks
from fs_utils import atomic_build_directory

SAME_SPOT_SEC = 0.06  # a new cut whose edges are this close to a kept one covers the same spot
MATCH_BEAT_SEC = 0.06  # a kept loop's edge this close to a new beat moves onto it


def generation(row: dict) -> int:
    return int(row.get("generation") or 1)


def _kept(mark: dict) -> bool:
    return bool(mark.get("star") or mark.get("trim") or mark.get("chain"))


def rebuild(song_dir: Path, cut: Callable[[Path], Path], stem_dir: Path, beats: list[float], analysis: dict) -> Path:
    """Cut a new generation of samples into song_dir/samples with `cut(staging)` (which
    writes staging/index.json and returns its path), carry the marked samples over, and
    swap it in. Returns the new index path."""
    renames: list[tuple[str, str]] = []

    def build(staging: Path) -> Path:
        index_path = cut(staging)
        renames.extend(carry_over(song_dir, staging, stem_dir, beats, analysis))
        return index_path

    index_path = atomic_build_directory(song_dir / "samples", build)
    for old, new in renames:
        marks.rename(song_dir.parent, song_dir.name, old, new)
    return index_path


def carry_over(
    song_dir: Path, staging: Path, stem_dir: Path, beats: list[float], analysis: dict
) -> list[tuple[str, str]]:
    """Tag the fresh cut in `staging` as the next generation, copy in the marked samples
    from the current one and cut new versions of the starred ones. Returns (old file, new
    file) pairs for the marks to follow once staging is swapped in."""
    old_path = song_dir / "samples" / "index.json"
    index_path = staging / "index.json"
    index = json.loads(index_path.read_text())
    fresh: list[dict] = index.get("samples", [])
    try:
        old_rows: list[dict] = json.loads(old_path.read_text()).get("samples", [])
    except OSError, json.JSONDecodeError:
        old_rows = []
    gen = max((generation(r) for r in old_rows), default=0) + 1
    for r in fresh:
        r["generation"] = gen
    saved = marks.load(song_dir.parent)
    renames: list[tuple[str, str]] = []
    kept: list[dict] = []
    for r in old_rows:
        mark = saved.get(marks.key(song_dir.name, r["file"]), {})
        src = song_dir / "samples" / r["file"]
        if not _kept(mark) or not src.is_file():
            continue
        g = generation(r)
        file = r["file"] if r["file"].startswith(f"v{g}/") else f"v{g}/{r['file']}"
        dst = staging / file
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        kept.append(r | {"file": file, "generation": g, "_starred": bool(mark.get("star"))})
        if file != r["file"]:
            renames.append((r["file"], file))
    recuts = _recut(song_dir, staging, [k for k in kept if k["_starred"]], fresh, stem_dir, beats, analysis, gen)
    index["samples"] = fresh + recuts + [{k: v for k, v in r.items() if k != "_starred"} for r in kept]
    index["n_samples"] = len(index["samples"])
    index_path.write_text(json.dumps(index, indent=2))
    return renames


def _recut(
    song_dir: Path,
    staging: Path,
    starred: list[dict],
    fresh: list[dict],
    stem_dir: Path,
    beats: list[float],
    analysis: dict,
    gen: int,
) -> list[dict]:
    """A new-generation version of each starred sample: an existing fresh cut of the same
    spot when there is one, else a new cut on the new grid (hits start at their attack)."""
    if not starred:
        return []
    import numpy as np

    import notes
    from attacks import attack_start, clean_end
    from chop import _finalize_wavs, _write_slice, load_song_stems, write_on_grid

    stems: dict = {}
    sr, ctx = 0, None
    grid = np.asarray(beats, dtype=float)

    def on_beat(t: float) -> float | None:
        if not grid.size:
            return None
        i = int(np.argmin(np.abs(grid - t)))
        return float(grid[i]) if abs(grid[i] - t) <= MATCH_BEAT_SEC else None

    out: list[dict] = []
    for old in starred:
        s, e = float(old["start_sec"]), float(old["start_sec"]) + float(old["dur_sec"])
        twin = next(
            (
                f
                for f in fresh
                if f.get("stem") == old.get("stem")
                and abs(float(f["start_sec"]) - s) <= SAME_SPOT_SEC
                and abs(float(f["start_sec"]) + float(f["dur_sec"]) - e) <= SAME_SPOT_SEC
            ),
            None,
        )
        if twin is not None:
            twin["recut_of"] = old["file"]
            continue
        if not stems:
            stems, sr, ctx = load_song_stems(stem_dir, song_dir, beats, analysis)
        y = stems.get(old.get("stem"))
        if y is None:
            continue
        rel = f"{old['stem']}/recut/t{s:.3f}_{int((e - s) * 1000)}ms.wav"
        if old.get("mode") == "oneshot":
            ns = attack_start(y, sr, s)
            entry = _write_slice(
                y,
                sr,
                ns,
                clean_end(y, sr, ns, e + (ns - s)),
                staging / rel,
                ctx=ctx,
                stem=old["stem"],
                trim=False,
                want_fingerprint=False,
            )
        elif old.get("mode") in ("loop", "phrase"):
            # onto the new grid, then onto the hit there, like a fresh cut
            ns = on_beat(s) or s
            ne = on_beat(e) or e + (ns - s)
            entry = write_on_grid(y, sr, ns, ne, staging / rel, ctx=ctx, stem=old["stem"], want_fingerprint=False)
        else:
            entry = _write_slice(
                y, sr, s, e, staging / rel, ctx=ctx, stem=old["stem"], trim=False, want_fingerprint=False
            )
        if entry is None:
            continue
        entry["file"] = rel
        entry.update({k: old[k] for k in ("mode", "bars", "beats", "strength", "spectral_centroid_hz") if k in old})
        entry.update({"generation": gen, "recut_of": old["file"], "added_by": "recut"})
        out.append(entry)
    notes.label_entries(staging, out)
    _finalize_wavs(staging, out)
    return out
