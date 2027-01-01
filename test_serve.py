"""Regression tests for serve.py: the real server on an ephemeral port over a temp repo root."""

from __future__ import annotations

import html
import http.client
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlencode

import pytest

import serve
from fs_utils import resolve_stored_input
from job_store import process_exists, save_job


@pytest.fixture
def server(tmp_path, monkeypatch):
    root = (tmp_path / "repo").resolve()
    for d in ("analysis/song", "media", ".jobs"):
        (root / d).mkdir(parents=True)
    monkeypatch.setattr(serve, "ROOT", root)
    monkeypatch.setattr(serve, "PUBLIC_ROOTS", (root / "analysis", root / "media"))
    monkeypatch.setattr(serve, "JOBS_DIR", root / ".jobs")
    monkeypatch.setattr(serve, "JOBS", {})

    launched: list[list[str]] = []

    class FakeProc:
        pid = None

        def wait(self):
            return 0

    real_popen = serve.subprocess.Popen

    def fake_popen(args, **kwargs):
        # only the job runner is faked; tools like rubberband still run for real
        if not any(str(a).endswith("job_runner.py") for a in args):
            return real_popen(args, **kwargs)
        launched.append(args)
        return FakeProc()

    monkeypatch.setattr(serve.subprocess, "Popen", fake_popen)

    httpd = serve.ThreadedServer(("127.0.0.1", 0), serve.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    srv = type("Srv", (), {"root": root, "port": httpd.server_port, "launched": launched})
    yield srv
    httpd.shutdown()
    httpd.server_close()


def request(srv, method, path, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def post_analyze(srv, fields, headers=None):
    body = urlencode(fields)
    hdrs = {"Content-Type": "application/x-www-form-urlencoded"} | (headers or {})
    return request(srv, "POST", "/analyze", hdrs, body)


def write_analysis(root: Path, slug: str, stored_input: str) -> None:
    d = root / "analysis" / slug
    d.mkdir(parents=True, exist_ok=True)
    (d / "analysis.json").write_text(
        json.dumps(
            {
                "input": stored_input,
                "key": {"key": "C major", "confidence": 0.9},
                "bpm": 120.0,
                "duration_sec": 30.0,
            }
        )
    )


# ---- static file safety ----


def test_static_file_under_analysis_is_served(server):
    (server.root / "analysis/song/notes.txt").write_text("hello")
    status, _, body = request(server, "GET", "/analysis/song/notes.txt")
    assert (status, body) == (200, b"hello")


@pytest.mark.parametrize(
    "path",
    [
        "/analysis/../secret.txt",
        "/analysis/%2e%2e/secret.txt",
        "/analysis/song/escape.txt",  # symlink pointing outside the tree
        "/.jobs/abc123.json",
        "/secret.txt",
    ],
)
def test_static_paths_outside_public_roots_404(server, path, tmp_path):
    (server.root / "secret.txt").write_text("secret")
    (server.root / ".jobs/abc123.json").write_text("{}")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (server.root / "analysis/song/escape.txt").symlink_to(outside)
    status, _, body = request(server, "GET", path)
    assert status == 404
    assert b"secret" not in body


# ---- range requests ----


def test_range_request_returns_exact_bytes(server):
    data = bytes(range(256)) * 4
    (server.root / "media/a.bin").write_bytes(data)
    status, headers, body = request(server, "GET", "/media/a.bin", {"Range": "bytes=10-19"})
    assert status == 206
    assert body == data[10:20]
    assert headers["Content-Range"] == f"bytes 10-19/{len(data)}"
    status, _, body = request(server, "GET", "/media/a.bin", {"Range": "bytes=-5"})
    assert (status, body) == (206, data[-5:])


def test_unsatisfiable_range_is_416(server):
    (server.root / "media/a.bin").write_bytes(b"x" * 100)
    status, headers, _ = request(server, "GET", "/media/a.bin", {"Range": "bytes=100-"})
    assert status == 416
    assert headers["Content-Range"] == "bytes */100"


# ---- host header (DNS rebinding) ----


def test_foreign_host_header_is_rejected(server):
    (server.root / "analysis/song/notes.txt").write_text("hello")
    status, _, _ = request(server, "GET", "/analysis/song/notes.txt", {"Host": f"evil.example:{server.port}"})
    assert status == 403
    status, _, _ = request(server, "GET", "/api/status", {"Host": "127.0.0.1:1"})
    assert status == 403
    status, _, _ = post_analyze(server, {"url": "https://youtu.be/abc"}, {"Host": f"evil.example:{server.port}"})
    assert status == 403
    assert server.launched == []
    status, _, body = request(server, "GET", "/analysis/song/notes.txt", {"Host": f"localhost:{server.port}"})
    assert (status, body) == (200, b"hello")


# ---- POST /analyze ----


def upload(srv, name, data, headers=None):
    return request(
        srv,
        "POST",
        f"/upload?name={quote(name)}&profile=quick",
        {"Content-Type": "application/octet-stream"} | (headers or {}),
        data,
    )


def test_upload_lands_in_media_and_starts_a_job(server):
    status, _, body = upload(server, "my song.mp3", b"ID3 fake audio")
    assert status == 200
    assert json.loads(body)["job"].startswith("/jobs/")
    assert (server.root / "media" / "my song.mp3").read_bytes() == b"ID3 fake audio"
    assert len(server.launched) == 1


def test_upload_keeps_an_older_file_with_the_same_name(server):
    (server.root / "media" / "a.wav").write_bytes(b"old")
    status, _, _ = upload(server, "a.wav", b"newer audio")
    assert status == 200
    assert (server.root / "media" / "a.wav").read_bytes() == b"old"
    assert (server.root / "media" / "a (2).wav").read_bytes() == b"newer audio"


def test_upload_name_cannot_escape_media(server):
    status, _, _ = upload(server, "../../evil.mp3", b"x")
    assert status == 200
    assert (server.root / "media" / "evil.mp3").exists()
    assert not (server.root.parent / "evil.mp3").exists()


@pytest.mark.parametrize(
    "name, headers",
    [
        ("notes.txt", {}),
        (".hidden.mp3", {}),
        ("song.mp3", {"Origin": "https://evil.example"}),
    ],
)
def test_bad_uploads_are_refused(server, name, headers):
    status, _, _ = upload(server, name, b"x", headers)
    assert status in (400, 403)
    assert server.launched == []
    assert not any((server.root / "media").iterdir())


def test_import_audio_file_copies_into_media_once_and_queues(server, tmp_path):
    song = tmp_path / "Picked Song.flac"
    song.write_bytes(b"fLaC fake audio")
    first = serve.import_audio_file(song)
    assert (server.root / "media" / "Picked Song.flac").read_bytes() == b"fLaC fake audio"
    # picking the same file again while it runs reuses the copy and the job
    assert serve.import_audio_file(song) == first
    assert sorted(p.name for p in (server.root / "media").iterdir()) == ["Picked Song.flac"]
    assert len(server.launched) == 1
    with pytest.raises(ValueError):
        serve.import_audio_file(tmp_path / "notes.txt")


# ---- desktop app hooks ----


def test_desktop_chrome_only_inside_the_app(server, monkeypatch):
    _, _, body = request(server, "GET", "/")
    assert b'class="cx-nav"' in body and b"<html data-shell" not in body
    monkeypatch.setattr(serve, "SHELL_ACTIONS", {"open-folder": dict})
    _, _, body = request(server, "GET", "/")
    assert b'<html data-shell="desktop" data-os="' in body and b'class="cx-bar' in body


def test_shell_actions_run_only_in_the_app_and_same_origin(server, monkeypatch):
    assert request(server, "POST", "/api/shell/open-file")[0] == 404
    monkeypatch.setattr(serve, "SHELL_ACTIONS", {"open-file": lambda: {"go": "/jobs/abc"}})
    status, _, body = request(server, "POST", "/api/shell/open-file")
    assert (status, json.loads(body)) == (200, {"go": "/jobs/abc"})
    assert request(server, "POST", "/api/shell/open-file", {"Origin": "https://evil.example"})[0] == 403
    assert request(server, "POST", "/api/shell/nope")[0] == 404


def test_cross_origin_post_is_403(server):
    status, _, _ = post_analyze(server, {"url": "https://youtu.be/abc"}, {"Origin": "https://evil.example"})
    assert status == 403
    assert server.launched == []


def test_oversized_post_is_413(server):
    status, _, _ = request(server, "POST", "/analyze", {"Content-Length": str(10**6)}, b"")
    assert status == 413


@pytest.mark.parametrize(
    "fields",
    [
        {"url": "https://vimeo.com/123"},
        {"url": "https://pd2027.evan-roth.com/browse/"},
        {"url": "https://pd2027.evan-roth.com.example.org/recording/dc-123/"},
        {"url": "https://pd2027.evan-roth.com/recording/../"},
        {"url": ""},
        {"src": "/etc/passwd"},
        {"url": "https://youtu.be/abc", "profile": "turbo"},
    ],
)
def test_bad_analyze_input_is_400(server, fields):
    status, _, _ = post_analyze(server, fields)
    assert status == 400
    assert server.launched == []


@pytest.mark.parametrize("body", ["not json", "[]", json.dumps({"song": "../etc", "action": "more", "stem": "bass"})])
def test_bad_more_samples_input_is_400_with_a_reason(server, body):
    status, _, data = request(server, "POST", "/api/samples/more", {"Content-Type": "application/json"}, body)
    assert status == 400
    assert json.loads(data)["error"]


def test_a_star_shows_up_in_the_sample_list_and_bad_marks_are_400(server):
    samples = server.root / "analysis/song/samples"
    samples.mkdir()
    (samples / "index.json").write_text(
        json.dumps(
            {
                "strategy": "musical",
                "samples": [
                    {"file": "drums/a.wav", "stem": "drums", "mode": "oneshot", "start_sec": 1.0, "dur_sec": 0.2},
                    {
                        "file": "drums/b.wav",
                        "stem": "drums",
                        "mode": "oneshot",
                        "added_by": "like",
                        "like_of": "drums/a.wav",
                    },
                ],
            }
        )
    )
    hdrs = {"Content-Type": "application/json"}
    star = json.dumps({"song": "song", "file": "drums/a.wav", "star": True})
    assert request(server, "POST", "/api/marks", hdrs, star)[0] == 200
    rows = json.loads(request(server, "GET", "/api/samples")[2])["samples"]
    assert [(r["star"], r["origin"]) for r in rows] == [(True, "curated"), (False, "like")]
    for bad in (
        {"song": "song", "file": "drums/a.wav", "trim": {"start": 1, "end": 0}},
        {"song": "song", "file": "../x.wav", "star": True},
    ):
        assert request(server, "POST", "/api/marks", hdrs, json.dumps(bad))[0] == 400


def test_local_file_outside_media_and_library_is_400(server):
    (server.root / "stray.mp3").write_bytes(b"x")
    status, _, _ = post_analyze(server, {"src": str(server.root / "stray.mp3")})
    assert status == 400


def test_pd2027_recording_variants_share_a_job(server):
    page = "https://pd2027.evan-roth.com/recording/dc-12345"
    status, headers, _ = post_analyze(server, {"url": page + "?share=1"})
    assert status == 303
    assert post_analyze(server, {"url": page + "/"})[1]["Location"] == headers["Location"]
    assert len(server.launched) == 1
    assert serve._source_key(page) in serve._song_source_keys("Example [pd27-dc-12345].m4a")


def test_youtube_url_starts_one_job_and_dedupes_variants(server):
    status, headers, _ = post_analyze(server, {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"})
    assert status == 303
    first = headers["Location"]
    assert re.fullmatch(r"/jobs/[0-9a-f]{8}", first)
    assert len(server.launched) == 1
    # same video via a different URL form while the first job is still active
    status, headers, _ = post_analyze(server, {"url": "https://youtube.com/shorts/dQw4w9WgXcQ?si=zz"})
    assert (status, headers["Location"]) == (303, first)
    assert len(server.launched) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX only")
def test_cancel_stops_the_runner_and_its_children(server):
    # a stand-in runner leading its own session, like the server starts it, with a
    # long-running child in place of analyze.py
    runner = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import subprocess, sys; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
            " print(c.pid, flush=True); c.wait()",
        ],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    threading.Thread(target=runner.wait, daemon=True).start()  # reap it, as the server does
    assert runner.stdout is not None
    child = int(runner.stdout.readline())
    jobs = server.root / ".jobs"
    save_job(
        jobs,
        {
            "id": "c0ffee01",
            "status": "running",
            "url": "Song.mp3",
            "src": "/x/Song.mp3",
            "started": time.time(),
            "pid": runner.pid,
            "log": str(jobs / "c0ffee01.log"),
            "events": str(jobs / "c0ffee01.events.jsonl"),
        },
    )

    status, _, body = request(server, "POST", "/api/jobs/c0ffee01/cancel")
    assert (status, json.loads(body)) == (200, {"status": "canceled"})
    _, _, body = request(server, "GET", "/api/status")
    assert [j["status"] for j in json.loads(body) if j["id"] == "c0ffee01"] == ["canceled"]
    assert not process_exists(runner.pid)
    # the orphaned child is reaped by init a moment after it dies
    deadline = time.time() + 5
    while process_exists(child) and time.time() < deadline:
        time.sleep(0.05)
    assert not process_exists(child)
    assert request(server, "POST", "/api/jobs/deadbeef/cancel")[0] == 404


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=VID123",
        "https://youtube.com/watch?v=VID123&si=track",
        "https://m.youtube.com/watch?v=VID123",
        "https://music.youtube.com/watch?v=VID123&si=abc",
        "https://www.youtube.com/shorts/VID123",
        "https://youtube.com/shorts/VID123?si=abc",
        "https://www.youtube.com/embed/VID123?start=5",
        "https://youtu.be/VID123",
        "https://youtu.be/VID123?si=abc",
    ],
)
def test_youtube_url_forms_share_source_key(url):
    assert serve._source_key(url) == "youtube:VID123"


# ---- stale input path resolution + re-analyze ----


def test_resolve_stored_input(tmp_path):
    root = tmp_path / "repo"
    (root / "media").mkdir(parents=True)
    ext = tmp_path / "ext"
    ext.mkdir()

    def make(p: Path) -> Path:
        p.write_bytes(b"x")
        return p

    inside = make(root / "media" / "in.mp3")
    only_ext = make(ext / "only_ext.mp3")
    both_ext = make(ext / "both.mp3")
    both_media = make(root / "media" / "both.mp3")
    gone_media = make(root / "media" / "gone.mp3")
    gone_root = make(root / "rootonly.mp3")
    make(root / "pref.mp3")
    pref_media = make(root / "media" / "pref.mp3")

    cases = [
        (str(inside), inside),
        (str(only_ext), only_ext),
        (str(both_ext), both_media),  # repo copy wins so report audio URLs are serveable
        (str(tmp_path / "old/gone.mp3"), gone_media),
        (str(tmp_path / "old/rootonly.mp3"), gone_root),
        (str(tmp_path / "old/pref.mp3"), pref_media),
        (str(tmp_path / "old/missing.mp3"), None),
        ("", None),
    ]
    for stored, expected in cases:
        assert resolve_stored_input(stored, root) == expected, stored


@pytest.mark.parametrize("where", ["outside_repo", "repo_root"])
def test_homepage_reanalyze_button_is_accepted(server, tmp_path, where):
    if where == "outside_repo":
        audio = tmp_path / "elsewhere" / "Song.mp3"
        audio.parent.mkdir()
        stored = str(audio)
    else:
        audio = server.root / "Song.mp3"
        stored = str(tmp_path / "moved-away" / "Song.mp3")  # stale: file now sits in the repo root
    audio.write_bytes(b"x")
    write_analysis(server.root, "song", stored)

    status, _, body = request(server, "GET", "/")
    assert status == 200
    m = re.search(r'name="src" value="([^"]*)"', body.decode())
    assert m, "re-analyze form missing"
    src = html.unescape(m.group(1))
    assert Path(src).resolve() == audio.resolve()

    status, headers, _ = post_analyze(server, {"src": src})
    assert status == 303
    assert headers["Location"].startswith("/jobs/")
    assert len(server.launched) == 1


def test_a_failure_drops_off_the_homepage_once_its_song_is_analysed(server):
    vid = "-sEV2vZCvz4"
    save_job(
        server.root / ".jobs",
        {
            "id": "deadbeef",
            "url": f"https://www.youtube.com/watch?v={vid}",
            "is_url": True,
            "source_key": f"youtube:{vid}",
            "status": "error",
            "log": str(server.root / ".jobs/deadbeef.log"),
            "started": 1.0,
            "ended": 2.0,
        },
    )
    assert "/jobs/deadbeef" in request(server, "GET", "/")[2].decode()

    # analysed later, from the command line: the old failure is no longer news
    audio = server.root / "media" / f"Witness Dub [{vid}].mp4"
    audio.write_bytes(b"x")
    write_analysis(server.root, "witness-dub", str(audio))
    assert "/jobs/deadbeef" not in request(server, "GET", "/")[2].decode()


# ---- /api/samples ----


def test_samples_api_skips_malformed_rows(server):
    good = server.root / "analysis/good/samples"
    good.mkdir(parents=True)
    (good / "index.json").write_text(
        json.dumps(
            {
                "samples": [{"file": "a.wav", "stem": "drums"}, {"stem": "bass"}, "junk"],
            }
        )
    )

    status, _, body = request(server, "GET", "/api/samples")
    assert status == 200
    data = json.loads(body)
    assert [r["audio_url"] for r in data["samples"]] == ["/analysis/good/samples/a.wav"]


def test_digitakt_pack_route_builds_a_downloadable_zip_and_rejects_bad_input(server, monkeypatch):
    import numpy as np
    import soundfile as sf

    monkeypatch.setattr(serve, "PUBLIC_ROOTS", (server.root / "analysis", server.root / "exports"))
    samples = server.root / "analysis/song/samples"
    samples.mkdir(parents=True)
    sf.write(samples / "hit.wav", (0.5 * np.hanning(4410)).astype(np.float32), 44_100)
    (samples / "index.json").write_text(
        json.dumps({"samples": [{"file": "hit.wav", "mode": "oneshot", "stem": "drums", "dur_sec": 0.1}]})
    )
    headers = {"Content-Type": "application/json"}

    def post(body):
        status, _, data = request(server, "POST", "/api/digitakt/pack", headers, json.dumps(body))
        return status, json.loads(data)

    status, pack = post({"name": "Test", "model": "digitakt", "items": [{"song": "song", "file": "hit.wav"}]})
    assert status == 200, pack
    status, _, blob = request(server, "GET", pack["zip_url"])
    assert status == 200 and blob[:2] == b"PK"

    for bad in (
        {"name": "x", "model": "digitakt", "items": [{"song": "../..", "file": "hit.wav"}]},
        {"name": "x", "model": "mpc", "items": [{"song": "song", "file": "hit.wav"}]},
        {"name": "x", "model": "digitakt", "items": "nope"},
    ):
        status, data = post(bad)
        assert status == 400 and data["error"]


@pytest.mark.parametrize(
    "stem,title",
    [
        (
            "A Tribe Called Quest - Can I Kick It？ (Official Audio) [D-uV8TGjaGU]",
            "A Tribe Called Quest - Can I Kick It?",
        ),
        ("Seal - Kiss From A Rose (Official Video) [HD] [hDd2G_V1rzc]", "Seal - Kiss From A Rose"),
        ("Miles Davis - So What (Audio) (official music video) [ylXk1LBvIqU]", "Miles Davis - So What"),
        (
            "Daft Punk - Around The World (Official Music Video Remastered) [K0HSD_i2DvA]",
            "Daft Punk - Around The World (Remastered)",
        ),
        ("METERS  Cissy Strut (Lyrics)", "METERS Cissy Strut"),
        ("Song (Remastered) (Visualizer) [4K]", "Song (Remastered)"),
        ("(Official Audio)", "(Official Audio)"),
    ],
)
def test_display_title_drops_upload_labels(stem, title):
    assert serve.display_title(stem) == title


def test_desktop_toolbar_has_subtitle_and_search_slot(server, monkeypatch):
    page = '<html><body><input type="search" data-toolbar-search></body></html>'
    assert "cx-subtitle" not in serve._with_chrome(page, "Samples", "154 samples")
    monkeypatch.setattr(serve, "SHELL_ACTIONS", {"open-folder": dict})
    out = serve._with_chrome(page, "Samples", "154 samples")
    assert '<span class="cx-name">Samples</span><span class="cx-subtitle">154 samples</span>' in out
    assert '<div class="cx-search"></div>' in out


def test_old_record_choice_reaches_the_job_and_sticks_when_analyzing_again(server):
    def job(location):
        return json.loads((server.root / ".jobs" / f"{location.rsplit('/', 1)[1]}.json").read_text())

    url = "https://www.youtube.com/watch?v="
    assert job(post_analyze(server, {"url": url + "aaaaaaaaaaa"})[1]["Location"])["old_record"] is False
    on = post_analyze(server, {"url": url + "bbbbbbbbbbb", "old_record": "1"})[1]["Location"]
    assert job(on)["old_record"] is True
    assert 'name="old_record" value="1"' in request(server, "GET", on)[2].decode()
    body = request(server, "POST", "/upload?name=a.mp3&profile=quick&old_record=1", {}, b"x")[2]
    assert job(json.loads(body)["job"])["old_record"] is True

    audio = server.root / "media" / "Song.mp3"
    audio.write_bytes(b"x")
    write_analysis(server.root, "song", str(audio))
    hidden = '<input type="hidden" name="old_record" value="1">'
    assert hidden not in request(server, "GET", "/")[2].decode()
    path = server.root / "analysis" / "song" / "analysis.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"old_record": True}))
    assert hidden in request(server, "GET", "/")[2].decode()
