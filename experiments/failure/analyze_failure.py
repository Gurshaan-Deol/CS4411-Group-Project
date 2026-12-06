#!/usr/bin/env python3
"""Metrics and plots for the node-failure experiment.

run_failure.py calls compute_metrics() after each run. You can also run this
file directly:

  python experiments/failure/analyze_failure.py            # print metrics for every raw run
  python experiments/failure/analyze_failure.py --plot     # also save one PNG per run

Raw runs live in results/failure/raw/<run_id>/ (timeseries.csv, ranges.csv,
events.csv, meta.json). Plots go to results/failure/plots/.
"""
import argparse
import csv
import json
import os
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
RAW_DIR = os.path.join(REPO, "results", "failure", "raw")
PLOT_DIR = os.path.join(REPO, "results", "failure", "plots")

BASE_FROM = 15          # start of the baseline window (s), after warm-up
RECOVERY_FRACTION = 0.9  # "recovered" = 5-s mean throughput back to 90% of baseline
WINDOW = 60             # seconds after the failure used for min / peak metrics


def load(raw):
    per_sec = defaultdict(lambda: {"qps": 0.0, "p99": 0.0, "errors": 0})
    seen = set()
    with open(os.path.join(raw, "timeseries.csv")) as f:
        for r in csv.DictReader(f):
            t = int(round(float(r["elapsed_s"])))
            # A repeated (second, op) pair is the end-of-run summary (ops(total)), not a sample.
            # Its columns are shifted, so its "op" field is a number rather than read/write.
            if (t, r["op"]) in seen or not r["op"][:1].isalpha():
                continue
            seen.add((t, r["op"]))
            s = per_sec[t]
            s["qps"] += float(r["ops_per_s"])          # read + write lines
            s["p99"] = max(s["p99"], float(r["p99_ms"]))
            s["errors"] = max(s["errors"], int(r["errors_cum"]))  # cumulative, shared by ops
    secs = sorted(per_sec)
    ts = [(t, per_sec[t]) for t in secs]
    with open(os.path.join(raw, "ranges.csv")) as f:
        ranges = [(float(r["elapsed_s"]),
                   None if r["under_replicated"] == "" else int(r["under_replicated"]),
                   None if r["unavailable"] == "" else int(r["unavailable"]))
                  for r in csv.DictReader(f)]
    with open(os.path.join(raw, "events.csv")) as f:
        events = [(float(r["elapsed_s"]), r["action"], r["container"])
                  for r in csv.DictReader(f)]
    with open(os.path.join(raw, "meta.json")) as f:
        meta = json.load(f)
    return ts, ranges, events, meta


def mean(xs):
    return round(sum(xs) / len(xs), 1) if xs else None


def compute_metrics(raw):
    """Return a list of (metric, value, unit, note) for one run."""
    ts, ranges, events, meta = load(raw)
    fail_t = min(t for t, a, _ in events if a in ("kill", "stop"))
    starts = [t for t, a, _ in events if a == "start"]
    restart_t = min(starts) if starts else None
    end_t = ts[-1][0]
    qps = {t: s["qps"] for t, s in ts}
    p99 = {t: s["p99"] for t, s in ts}

    base = [qps[t] for t in qps if BASE_FROM <= t < fail_t]
    base_qps = mean(base)
    base_p99 = mean([p99[t] for t in p99 if BASE_FROM <= t < fail_t and qps[t] > 0])
    after = [t for t in qps if fail_t < t <= fail_t + WINDOW]
    down_to = restart_t if restart_t is not None else end_t
    during = [qps[t] for t in qps if fail_t < t <= down_to]

    # The workload prints one line per second, but a second with no completed
    # operations may be missing entirely; count those as zero.
    def q(t):
        return qps.get(t, 0.0)

    zero_s = sum(1 for t in range(int(fail_t) + 1, int(end_t) + 1) if q(t) == 0)
    zero_down = sum(1 for t in range(int(fail_t) + 1, int(down_to) + 1) if q(t) == 0)
    zero_after = (sum(1 for t in range(int(restart_t) + 1, int(end_t) + 1) if q(t) == 0)
                  if restart_t is not None else None)

    def recovered_from(t_from):
        if not base_qps:
            return None
        for t in range(int(t_from) + 1, int(end_t) - 3):
            if sum(q(t + i) for i in range(5)) / 5 >= RECOVERY_FRACTION * base_qps:
                return round(t - t_from, 1)
        return None

    errors_total = ts[-1][1]["errors"]
    err_before = max((s["errors"] for t, s in ts if t < fail_t), default=0)

    # Range health.
    unders = [u for t, u, _ in ranges if t >= fail_t and u is not None]
    unavs = [a for t, _, a in ranges if t >= fail_t and a is not None]
    # While the node(s) are down, range-status polls can time out (e.g. with no quorum
    # the status query itself cannot be answered). If no poll succeeded in that window,
    # the peaks are unknown, not 0. The first ~15 s are skipped because the cluster has
    # not noticed the failure yet.
    down_end = restart_t if restart_t is not None else end_t
    down_polls = [(t, u) for t, u, _ in ranges if fail_t + 15 < t < down_end]
    failed_polls = sum(1 for _, u in down_polls if u is None)
    if down_polls and failed_polls == len(down_polls):
        unders = unavs = []
    range_note = (f"; {failed_polls}/{len(down_polls)} range polls timed out while down"
                  if failed_polls else "")

    def first_healthy_after(t_from):
        for t, u, a in ranges:
            if t >= t_from and u == 0 and a == 0:
                return round(t - t_from, 1)
        return None

    extra = []
    if meta["scenario"] == "crash-dead":
        # Up-replication while the node is still dead (before it is restarted after the run).
        # Under-replicated ranges rise to a peak once the cluster notices the node is gone,
        # then fall as replicas are re-created elsewhere, down to a floor. The floor is not
        # always 0: system ranges (meta, liveness, system) default to 5 replicas, so on a
        # 5-node cluster with one node dead they can never be fully replicated. On 3 nodes
        # nothing can be re-replicated at all, so the count never falls.
        back = [t for t, a, _ in events if a == "start-after-run"]
        limit = back[0] if back else float("inf")
        window = [(t, u) for t, u, _ in ranges if fail_t < t < limit and u is not None]
        peak = max((u for _, u in window), default=None)
        t_peak = next((t for t, u in window if u == peak), None)
        after_peak = [(t, u) for t, u in window if t >= t_peak] if peak else []
        floor = min((u for _, u in after_peak), default=None)
        start_t = done_t = None
        if peak and floor is not None and floor < peak:
            # The count wobbles by a range or two before re-replication really starts.
            # Plateau = most common value in the minute after the peak; the start is the
            # first sample from which the count stays below the plateau for good.
            first_min = [u for t, u in after_peak if t <= t_peak + 60]
            plateau = max(set(first_min), key=first_min.count)
            start_t = None
            for i, (t, u) in enumerate(after_peak):
                if u < plateau and all(v < plateau for _, v in after_peak[i:]):
                    start_t = t
                    break
            done_t = next(t for t, u in after_peak if u == floor)
        note_none = "never fell: no spare node to hold another replica"
        heal_metric = ("time_to_rereplicate",
                       None if done_t is None else round(done_t - fail_t, 1), "s",
                       "from kill until under-replicated ranges reach their floor with the node "
                       "still dead" + ("" if done_t is not None else "; " + note_none))
        extra = [
            ("rereplication_start", None if start_t is None else round(start_t - fail_t, 1),
             "s", "from kill until under-replicated ranges first fall "
             f"(time_until_store_dead={meta.get('time_until_store_dead', '?')})"),
            ("ranges_rereplicated", None if peak is None or floor is None else peak - floor,
             "count", "peak minus floor of under-replicated ranges"),
            ("ranges_still_underreplicated", floor, "count",
             "floor while the node was dead (5-replica system ranges on a 5-node cluster)"),
        ]
    else:
        heal = first_healthy_after(restart_t) if restart_t is not None else None
        heal_metric = ("time_to_fully_replicated", heal, "s",
                       "from restart until 0 under-replicated and 0 unavailable ranges "
                       f"(polled every ~5 s)")

    m = [
        ("baseline_qps", base_qps, "ops/s", f"mean over [{BASE_FROM}s, failure)"),
        ("baseline_p99_latency", base_p99, "ms", "mean of per-second p99"),
        ("min_qps_after_failure", min((q(t) for t in after), default=None), "ops/s",
         f"lowest 1-s throughput in the {WINDOW}s after the failure"),
        ("mean_qps_while_down", mean(during), "ops/s",
         "mean throughput while the node(s) were down"),
        ("zero_throughput_seconds", zero_s, "s",
         "seconds after the failure with no completed operations"),
        ("zero_throughput_seconds_while_down", zero_down, "s",
         "seconds with no completed operations between the failure and the restart"),
        ("zero_throughput_seconds_after_restart", zero_after, "s",
         "seconds with no completed operations after the restart (catch-up stalls)"),
        ("throughput_recovery_time", recovered_from(fail_t), "s",
         f"from failure until 5-s mean throughput >= {int(RECOVERY_FRACTION*100)}% of baseline"),
        ("max_p99_latency_after_failure",
         max((p99.get(t, 0) for t in after), default=None), "ms",
         f"highest 1-s p99 in the {WINDOW}s after the failure"),
        ("errors_total", errors_total, "count", "workload error counter at end of run"),
        ("errors_after_failure", errors_total - err_before, "count",
         "errors from the failure onwards"),
        ("ambiguous_errors", meta.get("ambiguous_error_lines", 0), "count",
         "workload output lines mentioning 40003 / result is ambiguous"),
        ("peak_underreplicated_ranges", max(unders, default=None), "count", range_note.lstrip("; ")),
        ("peak_unavailable_ranges", max(unavs, default=None), "count",
         "ranges with no Raft majority" + range_note),
        heal_metric,
    ] + extra
    problems = meta.get("problems") or []
    m.append(("run_valid", 0 if problems else 1, "bool",
              "; ".join(problems) if problems else "no unplanned node failures"))
    if restart_t is not None:
        m.append(("throughput_recovery_after_restart", recovered_from(restart_t), "s",
                  "from restart until 5-s mean throughput >= 90% of baseline"))
    return [(name, val, unit, note) for name, val, unit, note in m]


def plot(raw, out_dir):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    ts, ranges, events, meta = load(raw)
    fig, ax = plt.subplots(figsize=(9, 4))
    ax.plot([t for t, _ in ts], [s["qps"] for _, s in ts], color="#2563eb", lw=1.4,
            label="throughput (ops/s)")
    ax.set_xlabel("time since workload start (s)")
    ax.set_ylabel("ops/s")
    ax2 = ax.twinx()
    rt = [(t, u) for t, u, _ in ranges if u is not None]
    ax2.step([t for t, _ in rt], [u for _, u in rt], where="post", color="#d97706", lw=1.2,
             label="under-replicated ranges")
    ra = [(t, a) for t, _, a in ranges if a is not None]
    if any(a for _, a in ra):
        ax2.step([t for t, _ in ra], [a for _, a in ra], where="post", color="#dc2626", lw=1.2,
                 label="unavailable ranges")
    ax2.set_ylabel("ranges")
    ax2.set_ylim(bottom=0)
    end = ts[-1][0]
    for t, a, c in events:
        if t <= end + 5:
            ax.axvline(t, color="#555", ls="--", lw=0.8)
            ax.text(t, ax.get_ylim()[1], f" {a} {c}", rotation=90, va="top", fontsize=8)
    ax.set_xlim(0, end)
    lines = ax.get_legend_handles_labels()[0] + ax2.get_legend_handles_labels()[0]
    labels = ax.get_legend_handles_labels()[1] + ax2.get_legend_handles_labels()[1]
    ax.legend(lines, labels, loc="lower left", fontsize=8)
    ax.set_title(f"{meta['scenario']}, {meta['nodes']} nodes (rep {meta['rep']})")
    fig.tight_layout()
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{meta['run_id']}.png")
    fig.savefig(path, dpi=150)
    plt.close(fig)
    return path


def rebuild_csv(raw_dir):
    """Regenerate the summary CSV from every raw run (e.g. after a metric definition changes)."""
    out = os.path.join(REPO, "results", "failure", "failure_results.csv")
    cols = ["experiment", "run_id", "timestamp", "nodes", "workload", "metric", "value",
            "unit", "notes"]
    rows = []
    for run_id in sorted(os.listdir(raw_dir)):
        raw = os.path.join(raw_dir, run_id)
        if not os.path.exists(os.path.join(raw, "meta.json")):
            continue
        with open(os.path.join(raw, "meta.json")) as f:
            meta = json.load(f)
        d = run_id.split("-")  # fail-YYYYMMDD-HHMMSS-...
        ts = f"{d[1][:4]}-{d[1][4:6]}-{d[1][6:]}T{d[2][:2]}:{d[2][2:4]}:{d[2][4:]}Z"
        for name, val, unit, note in compute_metrics(raw):
            rows.append(["failure", run_id, ts, meta["nodes"],
                         f"{meta['workload']}; scenario={meta['scenario']}", name,
                         "" if val is None else val, unit, note])
    with open(out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        w.writerows(rows)
    print(f"rebuilt {os.path.relpath(out, REPO)}: {len(rows)} rows")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plot", action="store_true", help="save one PNG per run")
    ap.add_argument("--raw-dir", default=RAW_DIR)
    ap.add_argument("--rebuild-csv", action="store_true",
                    help="rewrite results/failure/failure_results.csv from the raw runs")
    a = ap.parse_args()
    if a.rebuild_csv:
        rebuild_csv(a.raw_dir)
    if not os.path.isdir(a.raw_dir):
        raise SystemExit(f"no runs yet in {a.raw_dir}")
    for run_id in sorted(os.listdir(a.raw_dir)):
        raw = os.path.join(a.raw_dir, run_id)
        if not os.path.exists(os.path.join(raw, "meta.json")):
            continue
        print(run_id)
        for name, val, unit, _ in compute_metrics(raw):
            print(f"  {name:34s} {val} {unit}")
        if a.plot:
            print("  plot:", os.path.relpath(plot(raw, PLOT_DIR), REPO))


if __name__ == "__main__":
    main()
