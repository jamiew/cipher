"""Stable sample identities and legacy rating aliases."""

from __future__ import annotations

import re
from collections import defaultdict


ID_VERSION = "v2"
_TIME_PATTERNS = (
    re.compile(r"_t(?P<time>\d+(?:\.\d+)?)"),
    re.compile(r"_bar\d+_(?P<time>\d+(?:\.\d+)?)"),
)


def sample_kind(sample: dict) -> str:
    mode = str(sample.get("mode") or "sample")
    bars = sample.get("bars")
    return f"{mode}-{bars}" if bars else mode


def stable_sample_id(song: str, sample: dict) -> str:
    """Return an ID that survives file renames and small trim changes."""
    start_bucket = round(float(sample.get("start_sec") or 0.0) * 10)
    return "|".join((song, ID_VERSION, str(sample.get("stem") or "other"), sample_kind(sample), str(start_bucket)))


def legacy_sample_id(song: str, strategy: str, rel_path: str) -> str:
    return f"{song}|{strategy}|{rel_path}"


def _legacy_parts(sample_id: str) -> dict | None:
    parts = sample_id.split("|", 2)
    if len(parts) != 3 or parts[1] == ID_VERSION:
        return None
    song, _, rel_path = parts
    path_parts = rel_path.split("/")
    if len(path_parts) < 2:
        return None
    stem = path_parts[0]
    if "oneshots" in path_parts:
        mode, bars = "oneshot", None
    elif "vocal" in path_parts:
        mode, bars = "vocal_phrase", None
    elif "loops" in path_parts:
        mode, bars = "loop", None
    else:
        match = re.search(r"/(1|2|4|8)bar/", f"/{rel_path}")
        mode, bars = "phrase", int(match.group(1)) if match else None
    start = None
    for pattern in _TIME_PATTERNS:
        match = pattern.search(rel_path)
        if match:
            start = float(match.group("time"))
            break
    if start is None:
        return None
    return {"song": song, "stem": stem, "mode": mode, "bars": bars, "start_sec": start}


def build_alias_map(ratings: list[dict], samples: list[dict]) -> tuple[dict[str, str], dict]:
    """Map legacy path IDs to nearby current samples without changing history."""
    aliases: dict[str, str] = {}
    current_ids = {sample["id"] for sample in samples}
    by_key: dict[tuple, list[dict]] = defaultdict(list)
    for sample in samples:
        aliases[sample.get("legacy_id", sample["id"])] = sample["id"]
        by_key[(sample["song"], sample["stem"], sample["mode"], sample.get("bars"))].append(sample)

    referenced = {
        value
        for rating in ratings
        for key in ("sample_id", "a_id", "b_id")
        if (value := rating.get(key))
    }
    exact = nearby = unresolved = 0
    for old_id in referenced:
        if old_id in current_ids:
            exact += 1
            continue
        if old_id in aliases:
            exact += 1
            continue
        parts = _legacy_parts(old_id)
        if not parts:
            unresolved += 1
            continue
        key = (parts["song"], parts["stem"], parts["mode"], parts["bars"])
        candidates = by_key.get(key, [])
        if not candidates and parts["mode"] == "phrase":
            candidates = [
                sample for candidate_key, values in by_key.items()
                if candidate_key[:3] == key[:3]
                for sample in values
            ]
        if not candidates:
            unresolved += 1
            continue
        best = min(candidates, key=lambda sample: abs(float(sample["start_sec"]) - parts["start_sec"]))
        distance = abs(float(best["start_sec"]) - parts["start_sec"])
        tolerance = 1.0 if parts["mode"] == "vocal_phrase" else 0.75
        if distance <= tolerance:
            aliases[old_id] = best["id"]
            nearby += 1
        else:
            unresolved += 1
    return aliases, {
        "referenced": len(referenced),
        "exact": exact,
        "nearby": nearby,
        "resolved": exact + nearby,
        "unresolved": unresolved,
    }


def apply_aliases(ratings: list[dict], aliases: dict[str, str]) -> list[dict]:
    """Return canonical in-memory ratings while retaining each legacy ID."""
    canonical: list[dict] = []
    for source in ratings:
        rating = dict(source)
        for key in ("sample_id", "a_id", "b_id"):
            old_id = rating.get(key)
            new_id = aliases.get(old_id)
            if old_id and new_id and old_id != new_id:
                rating[f"legacy_{key}"] = old_id
                rating[key] = new_id
        canonical.append(rating)
    return canonical
