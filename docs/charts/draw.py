"""Redraw the charts in the deep-dive docs. The numbers live here, so update them with the tables.

uv run python docs/charts/draw.py
"""

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

HERE = Path(__file__).parent
COLORS = ["#6a4fd8", "#9aa0ad", "#e0883a", "#3a9a8f"]


def bars(
    name: str, title: str, unit: str, groups: list[str], series: dict[str, list[float]], fmt: str = "%.0f"
) -> None:
    """Grouped bars: one color per series, one cluster per group."""
    fig, ax = plt.subplots(figsize=(8, 3.8))
    width = 0.8 / len(series)
    for i, (label, values) in enumerate(series.items()):
        x = [g + (i - (len(series) - 1) / 2) * width for g in range(len(groups))]
        ax.bar_label(ax.bar(x, values, width * 0.94, label=label, color=COLORS[i]), fmt=fmt, padding=2, fontsize=9)
    ax.axhline(0, color="#444", linewidth=0.8)
    ax.margins(y=0.16)
    ax.set_xticks(range(len(groups)), groups)
    ax.set_ylabel(unit)
    ax.set_title(title, loc="left", weight="bold")
    ax.spines[["top", "right"]].set_visible(False)
    if len(series) > 1:
        ax.legend(frameon=False, fontsize=9)
    fig.tight_layout()
    fig.savefig(HERE / name, dpi=130, facecolor="white")
    plt.close(fig)


bars(
    "fission.png",
    "Stem quality on 10 MUSDB18 excerpts",
    "Median SDR in dB (higher is cleaner)",
    ["Vocals", "Drums", "Bass", "Other"],
    {"Cipher": [12.74, 7.95, 4.87, 4.86], "Small": [12.75, 11.20, 7.88, 8.47], "Large": [15.11, 13, 8.54, 9.84]},
    "%.1f",
)
bars(
    "fission-time.png",
    "Time to separate 98 seconds of audio on an M3 Max",
    "Seconds (lower is faster)",
    ["Cipher", "Small", "Large"],
    {"Seconds": [39.33, 28.62, 2843.16]},
    "%.1f",
)
bars(
    "stem-trials.png",
    "Stem quality against Cipher before SCNet, 19 clips",
    "Median change in dB (higher is cleaner)",
    ["Drums", "Bass", "Vocals", "Other"],
    {"SCNet bass blend (shipped)": [0, 0.76, 0, 0.12], "BS-RoFormer-SW (not shipped)": [2.72, 1.69, -0.08, 1.63]},
    "%+.2f",
)
bars(
    "beat-trials.png",
    "Beats within 15 ms of djay Pro's, 36 clips",
    "Median F1, %",
    ["Cipher (both trackers)", "Beat This! alone", "Explore This!"],
    {"F1": [93.7, 68.2, 55.2]},
    "%.1f",
)
bars(
    "key.png",
    "Songs whose key matches djay Pro's, out of 50",
    "Songs",
    ["Same key", "Same or closely related key"],
    {"S-KEY (now)": [37, 45], "Pitch profiles (before)": [18, 30]},
)
bars(
    "midi.png",
    "Notes found in three generated tests",
    "F1, %",
    ["Sustained notes", "Plucked notes", "Drums"],
    {"Dettato (now)": [100, 100, 80], "MuScriptor (before)": [17.4, 17.4, 0]},
)
bars(
    "old-records.png",
    "Clicks left in the drum stem",
    "Clicks per second",
    ["Darby Hicks", "Sage Leaf", "The Rosary", "In the Pines\n(already clean)"],
    {"Old record mode": [3.8, 3.5, 13.9, 0.5], "Normal": [8.3, 10.3, 22.9, 0.5]},
    "%.1f",
)
