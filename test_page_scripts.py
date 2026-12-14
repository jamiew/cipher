"""Every page's inline JavaScript parses. The pages are Python f-strings, so one bad brace escape
would ship a page whose buttons silently do nothing; `node --check` catches that."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

import analyze
import ui_common
from job_store import save_job
from test_report import _song
from test_serve import request, server  # noqa: F401  (pytest fixture)

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="needs node")

# inline scripts only: not <script src=…>, and not JSON data blocks
SCRIPT = re.compile(r'<script(?![^>]*\b(?:src=|type="application/json"))[^>]*>(.*?)</script>', re.S | re.I)


def assert_scripts_parse(page: str, name: str, tmp: Path) -> None:
    scripts = SCRIPT.findall(page)
    assert scripts, f"{name}: no inline scripts found"
    for i, js in enumerate(scripts):
        path = tmp / f"{re.sub(r'[^a-z0-9]+', '-', name)}-{i}.js"
        path.write_text(js)
        result = subprocess.run([str(NODE), "--check", str(path)], capture_output=True, text=True)
        assert result.returncode == 0, f"{name}, script {i}:\n{result.stderr[-1500:]}"


@pytest.mark.parametrize("path", ["/", "/samples", "/digitakt"])
def test_page_scripts_parse(server, path, tmp_path):  # noqa: F811
    status, _, body = request(server, "GET", path)
    assert status == 200
    assert_scripts_parse(body.decode(), path, tmp_path)


def test_job_page_scripts_parse(server, tmp_path):  # noqa: F811
    save_job(
        server.root / ".jobs",
        {
            "id": "abcd1234",
            "src": str(server.root / "media/a.mp3"),
            "is_url": False,
            "status": "running",
            "log": str(server.root / ".jobs/abcd1234.log"),
            "started": 1.0,
        },
    )
    status, _, body = request(server, "GET", "/jobs/abcd1234")
    assert status == 200
    assert_scripts_parse(body.decode(), "job", tmp_path)


def test_report_scripts_parse(tmp_path):
    page = analyze.render_report_from_cache(_song(tmp_path, "hello"))
    assert page is not None
    assert_scripts_parse(page, "report", tmp_path)


@pytest.mark.parametrize("shell", [None, "mac", "windows"])
def test_toolbar_scripts_parse(shell, tmp_path):
    assert_scripts_parse(ui_common.nav_bar("Library", shell=shell), f"toolbar {shell}", tmp_path)


def test_shared_assets_parse():
    for js in (Path(__file__).parent / "assets").glob("*.js"):
        result = subprocess.run([str(NODE), "--check", str(js)], capture_output=True, text=True)
        assert result.returncode == 0, f"{js.name}:\n{result.stderr[-1500:]}"
