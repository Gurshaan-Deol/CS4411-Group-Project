#!/usr/bin/env python3
"""Figures for report section 4.5, built from every raw run in results/failure/raw/.

  python experiments/failure/report_figures.py

Writes to results/failure/plots/:
  report_throughput.pdf/.png      2x2, one panel per scenario: throughput as % of
                                  each run's baseline, aligned on the failure time.
  report_rereplication.pdf/.png   crash-dead: under-replicated ranges over time.
"""
import os
import statistics

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from analyze_failure import BASE_FROM, PLOT_DIR, RAW_DIR, load

SCENARIOS = [("crash-restart", "Crash (SIGKILL), restart after 60 s"),
             ("stop-restart", "Graceful stop (drain), restart after 60 s"),
             ("crash-dead", "Crash, node stays down"),
             ("quorum-loss", "Two nodes crash, restart after 60 s")]
COLORS = {3: "#2563eb", 5: "#d97706"}
SMOOTH = 5  # seconds, centred rolling mean to make the lines readable


def runs():
    for run_id in sorted(os.listdir(RAW_DIR)):
        raw = os.path.join(RAW_DIR, run_id)
        if os.path.exists(os.path.join(raw, "meta.json")):
            yield load(raw)


def rolling(xs, w):
    h = w // 2
    return [sum(xs[max(0, i - h):i + h + 1]) / len(xs[max(0, i - h):i + h + 1])
            for i in range(len(xs))]


def throughput_figure(all_runs):
    fig, axes = plt.subplots(2, 2, figsize=(10, 6.2), sharey=True)
    for ax, (sc, title) in zip(axes.flat, SCENARIOS):
        curves = {3: [], 5: []}
        for ts, ranges, events, meta in all_runs:
            if meta["scenario"] != sc or (meta.get("problems") or []):
                continue
            fail_t = min(t for t, a, _ in events if a in ("kill", "stop"))
            qps = {t: s["qps"] for t, s in ts}
            base = [q for t, q in qps.items() if BASE_FROM <= t < fail_t]
            if not base:
                continue
            b = sum(base) / len(base)
            secs = range(int(ts[0][0]), int(ts[-1][0]) + 1)
            pct = rolling([100 * qps.get(t, 0.0) / b for t in secs], SMOOTH)
            curve = {round(t - fail_t): v for t, v in zip(secs, pct)}
            curves[meta["nodes"]].append(curve)
            ax.plot(sorted(curve), [curve[k] for k in sorted(curve)],
                    color=COLORS[meta["nodes"]], lw=0.6, alpha=0.25)
        # Bold line: median of the reps (one bursty rep shouldn't drag it) at each second (only where every rep has data).
        for n, cs in curves.items():
            if not cs:
                continue
            xs = sorted(set.intersection(*(set(c) for c in cs)))
            ax.plot(xs, [statistics.median(c[x] for c in cs) for x in xs],
                    color=COLORS[n], lw=1.8)
        ax.axvline(0, color="#444", ls="--", lw=0.8)
        if sc != "crash-dead":
            ax.axvline(60, color="#444", ls=":", lw=0.8)
        ax.axhline(100, color="#999", lw=0.6)
        ax.set_title(title, fontsize=10)
        ax.set_xlim(-30, 240 if sc == "crash-dead" else 150)
        ax.set_ylim(0, 220)
        ax.grid(alpha=0.25)
    for ax in axes[1]:
        ax.set_xlabel("seconds since failure (dashed); dotted = restart")
    for ax in axes[:, 0]:
        ax.set_ylabel("throughput, % of baseline")
    handles = [plt.Line2D([], [], color=COLORS[n], lw=2, label=f"{n} nodes") for n in (3, 5)]
    fig.legend(handles=handles, loc="upper center", ncol=2, frameon=False)
    fig.tight_layout(rect=(0, 0, 1, 0.95))
    return fig


def rereplication_figure(all_runs):
    fig, ax = plt.subplots(figsize=(7, 3.2))
    for ts, ranges, events, meta in all_runs:
        if meta["scenario"] != "crash-dead":
            continue
        fail_t = min(t for t, a, _ in events if a == "kill")
        back = [t for t, a, _ in events if a == "start-after-run"]
        limit = back[0] if back else float("inf")
        pts = [(t - fail_t, u) for t, u, _ in ranges if u is not None and t < limit]
        ax.step([p[0] for p in pts], [p[1] for p in pts], where="post",
                color=COLORS[meta["nodes"]], lw=1.1, alpha=0.8)
    store_dead = 75  # server.time_until_store_dead = 1m15s in every crash-dead run
    ax.axvline(0, color="#444", ls="--", lw=0.8)
    ax.axvline(store_dead, color="#444", ls=":", lw=0.8)
    ax.text(store_dead + 3, 5, "node declared dead\n(1m15s)", fontsize=8, va="bottom")
    ax.set_xlim(-20, 310)
    ax.set_ylim(bottom=0)
    ax.set_xlabel("seconds since the node was killed")
    ax.set_ylabel("under-replicated ranges")
    ax.grid(alpha=0.25)
    handles = [plt.Line2D([], [], color=COLORS[n], lw=2, label=f"{n} nodes") for n in (3, 5)]
    ax.legend(handles=handles, loc="lower right", fontsize=8)
    fig.tight_layout()
    return fig


def main():
    all_runs = list(runs())
    os.makedirs(PLOT_DIR, exist_ok=True)
    for name, fig in (("report_throughput", throughput_figure(all_runs)),
                      ("report_rereplication", rereplication_figure(all_runs))):
        for ext in ("pdf", "png"):
            fig.savefig(os.path.join(PLOT_DIR, f"{name}.{ext}"), dpi=200)
        plt.close(fig)
        print("wrote", os.path.join("results/failure/plots", name + ".pdf"))


if __name__ == "__main__":
    main()
