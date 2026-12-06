"""Converts scalability experiment logs into the repo's results CSV.

Reads every results/scalability/kv<read%>_n<nodes>_run<k>.log file written by
`cluster.sh workload run kv ... | tee ...` and writes
results/scalability/scalability_results.csv in the long format defined in
CONTRIBUTING.md (one metric per row).

Usage (from the repo root):
    python experiments/scalability/parse_results.py
"""

import csv
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RESULTS_DIR = REPO_ROOT / "results" / "scalability"
OUTPUT_CSV = RESULTS_DIR / "scalability_results.csv"

# Settings used for every run (see experiments/scalability/README.md).
RUN_SETTINGS = "--duration=3m --ramp=30s --concurrency=16"

LOG_NAME = re.compile(r"^kv(?P<read>\d+)_n(?P<nodes>\d+)_run(?P<run>\d+)\.log$")
# First log line, e.g. "I261202 00:42:44.384108 1 workload/cli/run.go:702 ..."
LOG_TIME = re.compile(r"^[IWEF](?P<date>\d{6}) (?P<time>\d{2}:\d{2}:\d{2})")

# Columns of the workload summary rows, in order.
SUMMARY_COLUMNS = ["elapsed", "errors", "ops_total", "ops_per_sec",
                   "avg", "p50", "p95", "p99", "pmax"]

# (summary column, metric name, unit). Names follow CONTRIBUTING.md examples.
METRICS = [
    ("ops_per_sec", "qps", "ops/s"),
    ("avg", "avg_latency", "ms"),
    ("p50", "p50_latency", "ms"),
    ("p95", "p95_latency", "ms"),
    ("p99", "p99_latency", "ms"),
    ("pmax", "max_latency", "ms"),
    ("errors", "errors", "count"),
    ("ops_total", "ops_total", "ops"),
]

CSV_COLUMNS = ["experiment", "run_id", "timestamp", "nodes", "workload",
               "metric", "value", "unit", "notes"]


def iso_utc(stamp):
    return stamp.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def run_timestamp(path, lines):
    """Return the run's time as ISO 8601 UTC.

    `cockroach workload` writes its timestamped log lines to stderr, which `| tee`
    does not capture, so the log files usually contain no timestamps. In that case,
    use the log file's last-modified time, i.e. when the run finished.
    """
    for line in lines:
        m = LOG_TIME.match(line)
        if m:
            stamp = datetime.strptime(m["date"] + " " + m["time"], "%y%m%d %H:%M:%S")
            return iso_utc(stamp.replace(tzinfo=timezone.utc)), "run start"
    finished = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    return iso_utc(finished), "run end (log file modified time)"


def parse_summaries(lines):
    """Return {"result": {...}, "read": {...}, "write": {...}} from the end-of-run summary."""
    summaries = {}
    for i, line in enumerate(lines[:-1]):
        header = line.strip()
        if not header.startswith("_elapsed") or not header.endswith(("__total", "__result")):
            continue
        fields = lines[i + 1].split()
        if len(fields) < len(SUMMARY_COLUMNS):
            continue
        values = dict(zip(SUMMARY_COLUMNS, fields))
        values["elapsed"] = values["elapsed"].rstrip("s")
        if header.endswith("__result"):
            summaries["result"] = values
        elif len(fields) > len(SUMMARY_COLUMNS):
            summaries[fields[len(SUMMARY_COLUMNS)]] = values  # "read" or "write"
    return summaries


def rows_for_log(path):
    name = LOG_NAME.match(path.name)
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    summaries = parse_summaries(lines)
    if "result" not in summaries:
        raise ValueError(f"{path.name}: no __result summary found (did the run finish?)")

    read_pct, nodes, run = name["read"], int(name["nodes"]), name["run"]
    timestamp, time_source = run_timestamp(path, lines)
    date = timestamp[:10].replace("-", "")
    run_id = f"scal-{date}-kv{read_pct}-n{nodes}-r{run}"
    workload = f"kv --read-percent={read_pct} {RUN_SETTINGS}"
    elapsed = summaries["result"]["elapsed"]

    rows = []
    for scope in ("result", "read", "write"):
        if scope not in summaries:
            continue
        prefix = "" if scope == "result" else scope + "_"
        for column, metric, unit in METRICS:
            if scope != "result" and column in ("errors", "ops_total", "pmax"):
                continue  # keep per-operation rows to the main metrics
            what = f"all operations; {elapsed}s measured after 30s ramp" if scope == "result" \
                else f"{scope} operations only"
            notes = f"{what}; timestamp = {time_source}"
            rows.append({
                "experiment": "scalability",
                "run_id": run_id,
                "timestamp": timestamp,
                "nodes": nodes,
                "workload": workload,
                "metric": prefix + metric,
                "value": summaries[scope][column],
                "unit": unit,
                "notes": notes,
            })
    return rows


def main():
    logs = sorted(p for p in RESULTS_DIR.glob("*.log") if LOG_NAME.match(p.name))
    if not logs:
        sys.exit(f"No kv*_n*_run*.log files found in {RESULTS_DIR}")

    rows, problems = [], []
    for path in logs:
        try:
            rows.extend(rows_for_log(path))
        except ValueError as err:
            problems.append(str(err))

    rows.sort(key=lambda r: (r["nodes"], r["workload"], r["run_id"]))
    with OUTPUT_CSV.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)

    runs = len({r["run_id"] for r in rows})
    print(f"Wrote {len(rows)} rows from {runs} runs to {OUTPUT_CSV.relative_to(REPO_ROOT)}")
    for problem in problems:
        print("warning:", problem)


if __name__ == "__main__":
    main()
