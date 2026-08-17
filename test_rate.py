"""Regression tests for ratings, reward training and stable sample identities."""

import numpy as np

import rate
from sample_ids import apply_aliases, build_alias_map, stable_sample_id


def test_bt_solver_recovers_synthetic_ordering():
    """With clear A > B > C > D win patterns, BT must order skills correctly."""
    ratings = []
    # A beats everyone, D loses to everyone, B/C in between
    for _ in range(5):
        ratings += [
            {"a_id": "A", "b_id": "B", "winner": "a", "ts": 0},
            {"a_id": "A", "b_id": "C", "winner": "a", "ts": 0},
            {"a_id": "A", "b_id": "D", "winner": "a", "ts": 0},
            {"a_id": "B", "b_id": "C", "winner": "a", "ts": 0},
            {"a_id": "B", "b_id": "D", "winner": "a", "ts": 0},
            {"a_id": "C", "b_id": "D", "winner": "a", "ts": 0},
        ]
    scores = rate.solve_bt(ratings)
    assert scores["A"] > scores["B"] > scores["C"] > scores["D"], scores


def test_bt_handles_both_and_neither():
    """'both' splits the win, 'neither' contributes only to denominator."""
    ratings = [
        {"a_id": "X", "b_id": "Y", "winner": "both", "ts": 0},
        {"a_id": "X", "b_id": "Y", "winner": "neither", "ts": 0},
        {"a_id": "X", "b_id": "Z", "winner": "a", "ts": 0},
    ]
    scores = rate.solve_bt(ratings)
    # X has a clear win over Z; Y has none. X should rank highest.
    assert scores["X"] > scores["Z"]


def test_feature_vector_shape():
    """_feat_vec produces consistent-length vectors regardless of missing fields."""
    s1 = {"stem": "drums", "features": {}}
    s2 = {"stem": "bass", "features": {k: 1.0 for k in rate.FEATURE_KEYS}}
    v1 = rate._feat_vec(s1)
    v2 = rate._feat_vec(s2)
    assert v1.shape == v2.shape
    assert v1.shape[0] == len(rate.FEATURE_KEYS) + 6 + rate.N_MFCC  # one-hot stems + mfcc


def test_ridge_recovers_known_weights():
    """Synthetic features → BT scores; ridge should recover non-trivial weights."""
    np.random.seed(0)
    n = 100
    X = np.random.randn(n, 3).astype(np.float32)
    true_w = np.array([2.0, -1.0, 0.5], dtype=np.float32)
    y = X @ true_w + 0.01 * np.random.randn(n).astype(np.float32)
    # mimic the in-rate.py solver
    mu, sigma = X.mean(0), X.std(0) + 1e-6
    Xn = (X - mu) / sigma
    Xb = np.hstack([Xn, np.ones((Xn.shape[0], 1))])
    lam = 1.0
    A = Xb.T @ Xb + lam * np.eye(Xb.shape[1])
    A[-1, -1] -= lam
    w = np.linalg.solve(A, Xb.T @ y)
    # de-normalize and compare
    recovered = w[:-1] / sigma
    for a, b in zip(recovered, true_w):
        assert abs(a - b) < 0.1, (recovered, true_w)


def test_softmax_normalizes():
    out = rate._softmax(np.array([1.0, 2.0, 3.0]))
    assert abs(out.sum() - 1.0) < 1e-6
    assert out[2] > out[1] > out[0]


def _isolate_persistence(tmp_path, monkeypatch):
    """Redirect all three persistence paths (primary, bak, journal) into tmp_path so
    tests don't read or write real rating data."""
    monkeypatch.setattr(rate, "RATINGS_PATH", tmp_path / "r.json")
    monkeypatch.setattr(rate, "RATINGS_BAK_PATH", tmp_path / "r.json.bak")
    monkeypatch.setattr(rate, "RATINGS_JOURNAL_PATH", tmp_path / "r.journal.jsonl")


def test_save_rating_roundtrip(tmp_path, monkeypatch):
    """save_rating writes to disk and load_ratings reads it back."""
    _isolate_persistence(tmp_path, monkeypatch)
    rate.save_rating("a1", "b1", "a", stem="drums", song="x")
    rate.save_rating("a2", "b2", "b", stem="vocals", song="y")
    rs = rate.load_ratings()
    assert len(rs) == 2
    assert rs[0]["winner"] == "a"
    assert rs[1]["stem"] == "vocals"


def test_bad_winner_rejected(tmp_path, monkeypatch):
    _isolate_persistence(tmp_path, monkeypatch)
    try:
        rate.save_rating("a", "b", "wat")
    except ValueError:
        return
    assert False, "should have raised"


def test_save_tweak_roundtrip(tmp_path, monkeypatch):
    _isolate_persistence(tmp_path, monkeypatch)
    rate.save_tweak("song|strat|file.wav", 42.5, -10.0, loop=True, stem="drums", song="x")
    rate.save_tweak("song|strat|file.wav", 100.0, 5.0, loop=False, stem="drums", song="x")  # last wins
    tweaks = rate.load_tweaks()
    assert "song|strat|file.wav" in tweaks
    t = tweaks["song|strat|file.wav"]
    assert t["start_offset_ms"] == 100.0
    assert t["end_offset_ms"] == 5.0
    assert t["loop"] is False


def test_save_vote_drops_unknown_tags(tmp_path, monkeypatch):
    _isolate_persistence(tmp_path, monkeypatch)
    rate.save_vote("sid", "down", stem="drums", song="x",
                   reason_tags=["cuts-attack", "bogus", "noisy"], note="hi")
    rs = rate.load_ratings()
    assert rs[0]["reason_tags"] == ["cuts-attack", "noisy"]
    assert rs[0]["note"] == "hi"


def test_bt_skips_tweak_entries(tmp_path, monkeypatch):
    """Tweak rows have no a_id/b_id — solver must ignore them silently."""
    ratings = [
        {"a_id": "A", "b_id": "B", "winner": "a", "ts": 0},
        {"kind": "tweak", "sample_id": "A", "start_offset_ms": 10, "end_offset_ms": 0, "ts": 0},
        {"kind": "single", "sample_id": "A", "vote": "up", "ts": 0},
    ]
    scores = rate.solve_bt(ratings)
    assert "A" in scores and "B" in scores  # only the pair counted


def test_stable_sample_id_ignores_file_rename_and_small_trim():
    first = {"stem": "bass", "mode": "phrase", "bars": 2, "start_sec": 12.31, "file": "old.wav"}
    second = {"stem": "bass", "mode": "phrase", "bars": 2, "start_sec": 12.34, "file": "new.wav"}
    assert stable_sample_id("song", first) == stable_sample_id("song", second)


def test_legacy_rating_maps_to_nearby_current_sample():
    sample = {
        "id": "song|v2|drums|oneshot|127",
        "legacy_id": "song|musical|drums/oneshots/new_t12.710_200ms.wav",
        "song": "song", "stem": "drums", "mode": "oneshot", "bars": None,
        "start_sec": 12.71,
    }
    old_id = "song|phrase|drums/oneshots/old_t12.680_220ms.wav"
    aliases, health = build_alias_map([{"kind": "single", "sample_id": old_id}], [sample])
    mapped = apply_aliases([{"kind": "single", "sample_id": old_id}], aliases)
    assert mapped[0]["sample_id"] == sample["id"]
    assert mapped[0]["legacy_sample_id"] == old_id
    assert health["resolved"] == 1


def test_list_samples_returns_one_unique_bounded_batch(monkeypatch):
    samples = [
        {"id": str(i), "stem": "drums", "strategy": "musical", "song": "song", "category": "hit"}
        for i in range(12)
    ]
    monkeypatch.setattr(rate, "discover_samples", lambda: samples)
    monkeypatch.setattr(rate, "voted_ids", set)
    batch = rate.list_samples(limit=5, stem_filter="drums")
    assert len(batch) == 5
    assert len({sample["id"] for sample in batch}) == 5


if __name__ == "__main__":
    # plain-python runner since we don't have pytest as a dep
    import traceback
    fns = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            # supply pytest-style fixtures manually
            if "tmp_path" in fn.__code__.co_varnames:
                import tempfile
                with tempfile.TemporaryDirectory() as td:
                    class MP:
                        def setattr(self, obj, name, val):
                            setattr(obj, name, val)
                    from pathlib import Path as P
                    fn(P(td), MP())
            else:
                fn()
            print(f"  ✓ {fn.__name__}")
        except Exception:
            failed += 1
            print(f"  ✗ {fn.__name__}")
            traceback.print_exc()
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    raise SystemExit(failed)
