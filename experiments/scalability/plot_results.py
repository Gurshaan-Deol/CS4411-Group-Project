"""Plot the scalability experiment results for the report.

Reads results/scalability/scalability_results.csv (team long-format schema) and writes
    results/scalability/plots/scalability_throughput.pdf / .png   throughput vs number of nodes
    results/scalability/plots/scalability_p99.pdf / .png          p99 latency vs number of nodes
Each point is the mean of the repeated runs; error bars are +/- one standard deviation.
Exact values belong in the report's results table; the figures carry no titles (use LaTeX captions).

Usage (from the repo root):
    python experiments/scalability/plot_results.py
Needs pandas and matplotlib (both in requirements.txt).
"""

from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
CSV = REPO_ROOT / "results" / "scalability" / "scalability_results.csv"
OUT = REPO_ROOT / "results" / "scalability" / "plots"

# Categorical slots 1 and 2 of the validated default palette, in fixed order.
SERIES = [
    # (read %, label, colour, marker)
    (95, "95% reads", "#257de0", "o"),
    (50, "50% reads", "#f47230", "s"),
]
TEXT, TEXT_2, GRID = "#191919", "#666666", "#e6e6e6"

plt.rcParams.update({
    "font.family": "serif",
    "font.serif": ["Times New Roman", "Times", "STIXGeneral", "DejaVu Serif"],
    "mathtext.fontset": "stix",
    "font.size": 10,
    "axes.edgecolor": TEXT_2,
    "axes.labelcolor": TEXT,
    "xtick.color": TEXT_2,
    "ytick.color": TEXT_2,
    "text.color": TEXT,
})


def load():
    df = pd.read_csv(CSV)
    df["read_pct"] = df["workload"].str.extract(r"--read-percent=(\d+)", expand=False).astype(int)
    return df


def summarise(df, metric):
    """Mean and standard deviation across runs, per (read %, nodes)."""
    sub = df[df["metric"] == metric]
    return sub.groupby(["read_pct", "nodes"])["value"].agg(["mean", "std", "count"]).reset_index()


def plot(summary, ylabel, filename):
    fig, ax = plt.subplots(figsize=(6.0, 3.6))
    nodes = sorted(summary["nodes"].unique())
    top = 0
    for i, (read_pct, label, colour, marker) in enumerate(SERIES):
        s = summary[summary["read_pct"] == read_pct].sort_values("nodes")
        x = s["nodes"] + (i - (len(SERIES) - 1) / 2) * 0.12  # small sideways offset so error bars don't overlap
        ax.errorbar(x, s["mean"], yerr=s["std"], label=label, color=colour,
                    marker=marker, markersize=7, linewidth=2, capsize=4, elinewidth=1,
                    ecolor=colour, markeredgecolor="white", markeredgewidth=1.5, zorder=3)
        top = max(top, (s["mean"] + s["std"].fillna(0)).max())
        # Direct label at the end of each line (identity never colour-only).
        last = s.iloc[-1]
        ax.annotate(label, (x.iloc[-1], last["mean"]), xytext=(18, 0),
                    textcoords="offset points", va="center", fontsize=9, color=TEXT)

    ax.set_xticks(nodes)
    ax.set_xlim(nodes[0] - 0.6, nodes[-1] + 1.6)  # room for the direct labels
    ax.set_ylim(0, top * 1.15)
    ax.set_xlabel("Number of nodes")
    ax.set_ylabel(ylabel)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    handles = [Line2D([], [], color=c, marker=m, markersize=7, linewidth=2,
                      markeredgecolor="white", markeredgewidth=1.5, label=l)
               for _, l, c, m in SERIES]
    ax.legend(handles=handles, frameon=False, loc="lower left", fontsize=9)
    fig.tight_layout()

    OUT.mkdir(parents=True, exist_ok=True)
    for ext in ("pdf", "png"):
        fig.savefig(OUT / f"{filename}.{ext}", dpi=300, bbox_inches="tight")
    plt.close(fig)
    print(f"wrote results/scalability/plots/{filename}.pdf and .png")


def main():
    df = load()
    qps, p99 = summarise(df, "qps"), summarise(df, "p99_latency")
    print("Throughput (ops/s):\n", qps.round(1).to_string(index=False))
    print("p99 latency (ms):\n", p99.round(1).to_string(index=False))
    plot(qps, "Throughput (operations/s)", "scalability_throughput")
    plot(p99, "p99 latency (ms)", "scalability_p99")


if __name__ == "__main__":
    main()
