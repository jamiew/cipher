"""Process-wide defaults needed before importing audio and plotting libraries."""

import os

from fs_utils import DATA_ROOT


MATPLOTLIB_CACHE = DATA_ROOT / "analysis" / "_cache" / "matplotlib"
MATPLOTLIB_CACHE.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("MPLCONFIGDIR", str(MATPLOTLIB_CACHE))
