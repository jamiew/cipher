"""Check the same files Dettato loads, without allocating the networks."""

import io
import os
from contextlib import redirect_stderr
from pathlib import Path

from dettato import hub
from huggingface_hub import try_to_load_from_cache
from huggingface_hub.errors import HfHubHTTPError, LocalEntryNotFoundError


def dettato_cache(action: str) -> dict:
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
