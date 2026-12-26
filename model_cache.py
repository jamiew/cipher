"""Local model weights, shared across libraries."""

import hashlib
import io
import os
import shutil
import sys
from contextlib import redirect_stderr
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen


def optional_weights(url: str, sha256: str) -> Path | None:
    """Use only verified weights. A missing optional model must not block offline analysis."""
    folder = Path(os.getenv("XDG_CACHE_HOME") or Path.home() / ".cache") / "cipher"
    target = folder / url.rsplit("/", 1)[1]
    try:
        if target.is_file():
            with target.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() == sha256:
                    return target
        if os.getenv("HF_HUB_OFFLINE", "").upper() in {"1", "TRUE", "YES", "ON"}:
            return None
        folder.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=folder) as staging:
            download = Path(staging) / target.name
            with urlopen(url, timeout=15) as response, download.open("w+b") as f:
                shutil.copyfileobj(response, f)
                f.seek(0)
                if hashlib.file_digest(f, "sha256").hexdigest() != sha256:
                    raise OSError("Unexpected model checksum")
            download.replace(target)
        return target
    except (OSError, HTTPException) as exc:
        print(f"Skipping {target.name}: {exc}", file=sys.stderr)
        return None


def dettato_cache(action: str) -> dict:
    from dettato import hub
    from huggingface_hub import try_to_load_from_cache
    from huggingface_hub.errors import HfHubHTTPError, LocalEntryNotFoundError

    local = os.environ.get("DETTATO_WEIGHTS")
    stages = []
    for stage, repo in hub.REPOS.items():
        missing = []
        size = 0
        for name in ("config.json", "model.safetensors"):
            if local:
                path = Path(local).expanduser() / repo.split("/")[1] / name
            elif action == "install":
                try:
                    with redirect_stderr(io.StringIO()):
                        path = Path(hub.fetch(stage, name))
                except (HfHubHTTPError, LocalEntryNotFoundError) as error:
                    raise RuntimeError(f"Could not fetch {repo}/{name}. Check the network and offline mode.") from error
            else:
                cached = try_to_load_from_cache(repo, name)
                path = Path(cached) if isinstance(cached, str) else None
            if path and path.is_file() and (length := path.stat().st_size):
                size += length
            else:
                missing.append(name)
        stages.append({"stage": stage, "repo": repo, "bytes": size, "missing": missing})
    ready = not any(s["missing"] for s in stages)
    if action == "install" and not ready:
        raise OSError("Missing model files. Check DETTATO_WEIGHTS or unset it to use Hugging Face.")
    return {"ready": ready, "bytes": sum(s["bytes"] for s in stages), "stages": stages}
