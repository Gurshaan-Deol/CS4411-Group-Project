#!/usr/bin/env python3
"""Plot transaction-behaviour results from results/transactions/contention.csv.

Usage: python experiments/transactions/plot_transactions.py
Writes results/transactions/plots/txn_throughput, txn_retries and txn_p99 (.pdf and .png).
Points are the mean over runs; error bars are one standard deviation.
Only rows from the longest run length (seconds=...) are used, so quick tests don't mix in.
"""
import pathlib
import pandas as pd
import matplotlib
import matplotlib.ticker
matplotlib.use("Agg")
import matplotlib.pyplot as plt

root = pathlib.Path(__file__).resolve().parents[2]
src = root / "results" / "transactions" / "contention.csv"
out = root / "results" / "transactions" / "plots"
out.mkdir(parents=True, exist_ok=True)

df = pd.read_csv(src)
df["hot"] = df["workload"].str.extract(r"hot=(\d+)", expand=False).astype(int)
df["secs"] = df["workload"].str.extract(r"seconds=(\d+)", expand=False).astype(int)
if df["secs"].nunique() > 1:
    print("note: several run lengths in the CSV; using seconds =", df["secs"].max())
df = df[df["secs"] == df["secs"].max()]
df["value"] = pd.to_numeric(df["value"])

summary = df.groupby(["metric", "hot"])["value"].agg(["mean", "std", "count"]).reset_index()


def line(metric, ylabel, name, logy=False):
    s = summary[summary["metric"] == metric].sort_values("hot", ascending=False)
    fig, ax = plt.subplots(figsize=(6, 3.5))
    ax.errorbar(s["hot"], s["mean"], yerr=s["std"].fillna(0), marker="o", color="#257de0",
                linewidth=2, markersize=7, capsize=4)
    ax.set_xscale("log"); ax.invert_xaxis()
    ax.set_xticks(s["hot"]); ax.set_xticklabels(s["hot"])
    ax.set_xlabel("Hot accounts (fewer = more contention)")
    ax.set_ylabel(ylabel)
    if logy:
        # p99 spans about 190 ms to 23 s, so a linear axis flattens the low-contention points.
        ax.set_yscale("log"); ax.set_ylim(bottom=100)  # start at 100 so the low end gets a label
        ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:,.0f}"))
    else:
        ax.set_ylim(bottom=0)
    ax.grid(axis="y", alpha=.3)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    fig.tight_layout()
    for ext in ("pdf", "png"):
        fig.savefig(out / f"{name}.{ext}", dpi=300)
    plt.close(fig)
    print(f"wrote results/transactions/plots/{name}.pdf and .png")


line("commits_per_s", "Commits per second", "txn_throughput")
line("retries_per_commit", "Retries per commit", "txn_retries")
line("p99_latency", "p99 latency (ms, log scale)", "txn_p99", logy=True)

wide = summary.pivot(index="hot", columns="metric", values="mean").sort_index(ascending=False)
print(wide.round(2).to_string())
print("runs per point:", summary["count"].min(), "-", summary["count"].max())
