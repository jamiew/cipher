"""Import the audio behind a Public Domain Class of 2027 recording page."""

import hashlib
import json
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

HOST = "pd2027.evan-roth.com"
_AUDIO = re.compile(r"/audio/yt/[\w-]{11}\.m4a", re.ASCII)


def canonical_url(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.netloc.lower() != HOST or parts.scheme not in {"http", "https"}:
        return None
    path = parts.path
    if re.fullmatch(r"/recording/[A-Za-z0-9_-][A-Za-z0-9_.-]{0,119}/?", path):
        path = path.rstrip("/") + "/"
    elif not _AUDIO.fullmatch(path):
        raise ValueError("Paste a PD2027 recording page, not a browse or search link.")
    return f"https://{HOST}{path}"


def source_key(url: str) -> str:
    path = urlsplit(url).path
    recording = Path(path).name if path.startswith("/recording/") else Path(path).stem
    # Long archive slugs leave too little room for sample names on disk.
    if len(recording) > 27:
        recording = hashlib.sha256(recording.encode()).hexdigest()[:20]
    return f"pd27-{recording}"


class _ArchiveRedirects(HTTPRedirectHandler):
    # Archive.org sends downloads to individual storage servers.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urlsplit(newurl)
        if parts.scheme != "https" or not re.fullmatch(r"(?:[a-z0-9-]+\.)*archive\.org", parts.netloc):
            raise ValueError("Unexpected redirect from the PD2027 audio source.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _audio_url(page: str, track: str) -> tuple[str, str]:
    url = urljoin(page, track)
    parts = urlsplit(url)
    if parts.scheme == "https":
        if parts.netloc == HOST and _AUDIO.fullmatch(parts.path):
            return url, ".m4a"
        if parts.netloc == "archive.org" and parts.path.startswith("/download/") and parts.path.endswith(".mp3"):
            return url, ".mp3"
        if parts.netloc == "www.dlib.si" and parts.path.startswith("/stream/"):
            return url, ".mp3"
    raise ValueError("Unsupported audio source on this PD2027 recording page.")


def download(url: str, target_dir: Path) -> tuple[Path, str]:
    from names import clean_title

    opener = build_opener(_ArchiveRedirects())
    opener.addheaders = [("User-Agent", "Cipher (+https://github.com/jamiew/cipher)")]
    path = urlsplit(url).path
    title, performer, track = "PD2027", "", url
    if path.startswith("/recording/"):
        with opener.open(url, timeout=30) as response:
            page = response.read(2_000_000).decode()
        studio = re.search(r'<script\b[^>]*\bid="studio-data"[^>]*>(.*?)</script>', page, re.S)
        data = json.loads(studio[1]) if studio else {}
        tracks = data.get("tracks") or []
        if not tracks or not tracks[0].get("url"):
            raise ValueError("This PD2027 page has no playable audio. Choose a recording with a player.")
        track = tracks[0]["url"]
        performer = (data.get("performers") or "").split(";")[0].strip()
        title = clean_title(data.get("folder") or data.get("title") or Path(path).name)
    audio, extension = _audio_url(url, track)
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / f"{title} [{source_key(url)}]{extension}"
    if not dest.exists():
        with (
            opener.open(audio, timeout=60) as response,
            NamedTemporaryFile(dir=target_dir, delete_on_close=False) as tmp,
        ):
            if response.headers.get_content_type().startswith("text/"):
                raise ValueError("The PD2027 source returned a page instead of audio.")
            while chunk := response.read(256 * 1024):
                if tmp.tell() + len(chunk) > 500_000_000:
                    raise ValueError("PD2027 recording exceeds 500 MB.")
                tmp.write(chunk)
            if not tmp.tell() or response.length:
                raise ValueError("Incomplete PD2027 audio download.")
            tmp.close()
            Path(tmp.name).replace(dest)
    return dest, performer
