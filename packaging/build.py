"""Build the desktop app for the current OS into dist/.

The app is a launcher script, Cipher's source, and the uv binary. On first
launch uv installs Python and the locked dependencies into the user data folder,
so the download stays small and nothing browser-sized ships with it.

usage: uv run python packaging/build.py
       uv run python packaging/build.py --dev   (macOS: the small Cipher.app ./app.sh opens)
"""

from __future__ import annotations

import argparse
import platform
import shlex
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from importlib.metadata import distribution
from pathlib import Path

from uv import find_uv_bin

HERE = Path(__file__).parent.resolve()
ROOT = HERE.parent
DIST = ROOT / "dist"


# A local script or recording next to the source must never ship in a desktop build.
APP_FILES = """
    LICENSE pyproject.toml uv.lock digitakt.html report_template.html
    assets/icon.png assets/trim-bar.js assets/wavesurfer/LICENSE
    assets/hato.png assets/hato-listening.png assets/hato-resting.png
    assets/wavesurfer/regions.esm.js assets/wavesurfer/wavesurfer.esm.js
    analyze.py attacks.py beats.py chop.py chop_meta.py chop_strategies.py
    demucs_compat.py desktop.py digitakt.py fs_utils.py job_runner.py job_store.py
    lineage.py listening.py marks.py midi_export.py model_cache.py more_samples.py
    names.py notes.py old_record.py pack_export.py refresh_samples.py runtime_env.py
    sample_checks.py sample_cli.py scnet.py separate.py serve.py telemetry.py ui_common.py
""".split()


def _stage_runtime(runtime: Path) -> None:
    app = runtime / "app"
    app.mkdir(parents=True)
    for name in APP_FILES:
        target = app / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    notices = distribution("uv").files or ()
    license_file = next(file for file in notices if file.name == "LICENSE-MIT")
    shutil.copy2(license_file.locate(), runtime / "uv-LICENSE-MIT")
    # the uv from the dev group, so its version comes from uv.lock and not
    # whatever (possibly a version-manager shim) is first on PATH
    uv = Path(find_uv_bin())
    shutil.copy2(uv, runtime / uv.name)


def _build_macos(version: str, stage: Path, name: str) -> Path:
    app = stage / "Cipher.app"
    contents = app / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    shutil.copy2(HERE / "cipher.sh", contents / "MacOS" / "Cipher")
    (contents / "Info.plist").write_text((HERE / "Info.plist").read_text().replace("@VERSION@", version))
    _stage_runtime(contents / "Resources" / "runtime")
    _write_icns(contents / "Resources" / "Cipher.icns")
    shutil.copy2(HERE / "PrivacyInfo.xcprivacy", contents / "Resources")
    # ad-hoc signature: Apple Silicon refuses to run unsigned code. Notarizing
    # needs a paid Apple Developer ID and is not done here.
    subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(app)], check=True)
    out = DIST / f"{name}.zip"
    # ditto keeps the bundle's permissions and signature intact
    subprocess.run(["ditto", "-c", "-k", "--keepParent", str(app), str(out)], check=True)
    return out


def _write_icns(out: Path) -> None:
    """Finder and Dock icon from assets/icon.png, at every size macOS asks for.

    macOS 26 puts any icon with see-through edges inside a gray tile. So the .icns
    gets a full-bleed, fully opaque square (the icon's tile, stretched to the edges),
    and macOS rounds the corners itself. Older macOS shows that square as is."""
    from PIL import Image

    icon = Image.open(ROOT / "assets" / "icon.png").convert("RGBA")
    tile = icon.crop(icon.getbbox())
    corner_fill = tile.getpixel((tile.width // 2, tile.height // 12))  # the tile's background color
    flat = Image.new("RGBA", tile.size, corner_fill)
    flat.alpha_composite(tile)
    iconset = out.with_suffix(".iconset")
    iconset.mkdir()
    for size in (16, 32, 128, 256, 512):
        for scale in (1, 2):
            px = size * scale
            name = f"icon_{size}x{size}{'@2x' if scale == 2 else ''}.png"
            flat.resize((px, px), Image.Resampling.LANCZOS).save(iconset / name)
    subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(out)], check=True)
    shutil.rmtree(iconset)


def _build_linux(stage: Path, name: str) -> Path:
    folder = stage / "Cipher"
    folder.mkdir(parents=True)
    shutil.copy2(HERE / "cipher.sh", folder / "cipher")
    _stage_runtime(folder / "runtime")
    out = DIST / f"{name}.tar.gz"
    with tarfile.open(out, "w:gz") as tar:
        tar.add(folder, arcname="Cipher")
    return out


def _build_windows(stage: Path, name: str) -> Path:
    folder = stage / "Cipher"
    folder.mkdir(parents=True)
    # cmd.exe misreads some LF-only batch files, so write CRLF
    launcher = (HERE / "Cipher.cmd").read_text().replace("\r\n", "\n").replace("\n", "\r\n")
    (folder / "Cipher.cmd").write_bytes(launcher.encode())
    _stage_runtime(folder / "runtime")
    out = DIST / f"{name}.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(folder.rglob("*")):
            z.write(f, Path("Cipher") / f.relative_to(folder))
    return out


def build_dev_app(version: str) -> Path:
    """A small Cipher.app in .build/ that runs this checkout with its venv's Python.

    macOS takes an app's Dock name and icon from the bundle it was launched from. Started
    as a bare python process, the window shows up as "python3.14" with no icon. Rebuilt only
    when the icon, this file or the venv's Python change."""
    app = ROOT / ".build" / "Cipher.app"
    contents = app / "Contents"
    launcher = contents / "MacOS" / "Cipher"
    script = (
        f"#!/bin/sh\n# runs the checkout this bundle was built from\n"
        f'cd {shlex.quote(str(ROOT))} && exec {shlex.quote(sys.executable)} desktop.py "$@"\n'
    )
    inputs = (ROOT / "assets" / "icon.png", Path(__file__))
    fresh = (
        launcher.exists()
        and launcher.read_text() == script
        and launcher.stat().st_mtime >= max(p.stat().st_mtime for p in inputs)
    )
    if not fresh:
        shutil.rmtree(app, ignore_errors=True)
        (contents / "MacOS").mkdir(parents=True)
        (contents / "Resources").mkdir()
        launcher.write_text(script)
        launcher.chmod(0o755)
        plist = (HERE / "Info.plist").read_text().replace("@VERSION@", version)
        # its own id, so macOS doesn't mix it up with an installed release
        (contents / "Info.plist").write_text(plist.replace("com.jamiew.cipher", "com.jamiew.cipher.dev"))
        _write_icns(contents / "Resources" / "Cipher.icns")
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the desktop app for this OS into dist/.")
    parser.add_argument(
        "--dev", action="store_true", help="macOS: build .build/Cipher.app for this checkout and print its path"
    )
    args = parser.parse_args()
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    if args.dev:
        print(build_dev_app(version))
        return
    arch = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x64", "amd64": "x64"}[platform.machine().lower()]
    os_name = {"darwin": "macos", "linux": "linux", "win32": "windows"}[sys.platform]
    stage = DIST / os_name
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    name = f"Cipher-{version}-{os_name}-{arch}"
    for old in DIST.glob(f"Cipher-*-{os_name}-*"):
        old.unlink()
    if os_name == "macos":
        out = _build_macos(version, stage, name)
    elif os_name == "linux":
        out = _build_linux(stage, name)
    else:
        out = _build_windows(stage, name)
    print(f"built {out.relative_to(ROOT)} ({out.stat().st_size / 1e6:.0f} MB)")


if __name__ == "__main__":
    main()
