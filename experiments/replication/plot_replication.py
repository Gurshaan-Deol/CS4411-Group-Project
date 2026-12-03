#!/usr/bin/env python3
"""Plots and summary tables for the replication experiment.

Reads results/replication/{rf,consistency,uprep}.csv (team schema) and writes
results/replication/plots/replication_rf_qps.pdf/.png, replication_rf_latency.pdf/.png
and replication_uprep.pdf/.png. Prints the mean of the repeats for each table.

Usage (repo root): python experiments/replication/plot_replication.py [--results results/replication/n5]
"""
import argparse
import pathlib

import matplotlib
import pandas as pd

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[2]
RES = ROOT / "results" / "replication"
PLOTS = RES / "plots"


def load(name):
    path = RES / f"{name}.csv"
    return pd.read_csv(path) if path.exists() else None


def save(fig, name):
    fig.tight_layout()
    for ext in ("pdf", "png"):
        fig.savefig(PLOTS / f"{name}.{ext}", dpi=150)
    plt.close(fig)


def plot_rf(df):
    df = df.copy()
    df["rf"] = df["notes"].str.extract(r"rf=(\d+)").astype(int)
    df["mix"] = df["workload"].str.extract(r"read-percent=(\d+)").astype(int)
    wide = df.pivot_table(index=["mix", "rf"], columns="metric", values="value", aggfunc="mean")
    cols = [c for c in ["qps", "p50_latency", "p99_latency", "read_p99_latency", "write_p99_latency"]
            if c in wide.columns]
    print("\nRF experiment (mean of repeats)\n" + wide[cols].round(1).to_string())

    stats = df.groupby(["mix", "rf", "metric"])["value"].agg(["mean", "std"])

    # Throughput per workload and RF, mean of repeats with std as error bars.
    q = stats.xs("qps", level="metric")
    mean, std = q["mean"].unstack("rf"), q["std"].unstack("rf")
    labels = [f"{m}% reads" for m in mean.index]
    mean.index = std.index = labels
    fig, ax = plt.subplots(figsize=(6, 3.5))
    mean.plot.bar(ax=ax, yerr=std, capsize=3, rot=0)
    ax.set_xlabel("Workload")
    ax.set_ylabel("Throughput (ops/s)")
    ax.legend(title="Replication factor")
    ax.grid(axis="y", alpha=.3)
    save(fig, "replication_rf_qps")

    # Median read and write latency per workload and RF (reads absent at 0% reads).
    rows = []
    for (mix, rf), _ in stats.groupby(level=["mix", "rf"]):
        for op in ("read", "write"):
            key = (mix, rf, f"{op}_p50_latency")
            if key in stats.index:
                rows.append({"label": f"{op}s, {mix}% reads", "rf": rf,
                             "mean": stats.loc[key, "mean"], "std": stats.loc[key, "std"]})
    lat = pd.DataFrame(rows)
    order = sorted(lat["label"].unique(), key=lambda s: (s.split(",")[0], -int(s.split()[1].rstrip("%"))))
    mean = lat.pivot(index="label", columns="rf", values="mean").loc[order]
    std = lat.pivot(index="label", columns="rf", values="std").loc[order]
    fig, ax = plt.subplots(figsize=(7, 3.5))
    mean.plot.bar(ax=ax, yerr=std, capsize=3, rot=15)
    ax.set_xlabel("")
    ax.set_ylabel("Median (p50) latency (ms)")
    ax.legend(title="Replication factor")
    ax.grid(axis="y", alpha=.3)
    save(fig, "replication_rf_latency")


def plot_uprep(df):
    wide = df.pivot_table(index="run_id", columns="metric", values="value", aggfunc="first")
    wide["transition"] = df.groupby("run_id")["workload"].first().str.extract(r"RF (\d+ -> \d+)")[0]
    summary = wide.groupby(["transition", "data_size"])[["uprep_time", "copy_rate"]].agg(["mean", "std"])
    print("\nUp-replication (mean and std of repeats)\n" + summary.round(2).to_string())

    fig, ax = plt.subplots(figsize=(6, 3.5))
    for transition, g in wide.groupby("transition"):
        ax.scatter(g["data_size"], g["uprep_time"], label=f"RF {transition}")
        means = g.groupby("data_size")["uprep_time"].mean()
        ax.plot(means.index, means.values)
    ax.set_xlim(left=0)
    ax.set_ylim(bottom=0)
    ax.set_xlabel("Table size (MiB)")
    ax.set_ylabel("Time until fully replicated (s)")
    ax.legend()
    ax.grid(alpha=.3)
    save(fig, "replication_uprep")


def show_consistency(df):
    table = df.groupby("metric")["value"].mean()
    print("\nConsistency (mean over runs)\n" + table.round(3).to_string())


def main():
    global RES, PLOTS
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default=str(RES), help="results folder, e.g. results/replication/n5")
    a = ap.parse_args()
    RES = pathlib.Path(a.results).resolve()
    PLOTS = RES / "plots"
    PLOTS.mkdir(parents=True, exist_ok=True)
    found = False
    for name, fn in (("rf", plot_rf), ("uprep", plot_uprep), ("consistency", show_consistency)):
        df = load(name)
        if df is not None and not df.empty:
            fn(df)
            found = True
    if not found:
        print(f"No results found in {RES}. Run exp_replication.py first.")
    else:
        print(f"\nPlots written to {PLOTS}")


if __name__ == "__main__":
    main()
