"""Process-wide defaults needed before importing audio and plotting libraries."""

import os
from pathlib import Path


MATPLOTLIB_CACHE = Path(__file__).parent / "analysis" / "_cache" / "matplotlib"
MATPLOTLIB_CACHE.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("MPLCONFIGDIR", str(MATPLOTLIB_CACHE))
