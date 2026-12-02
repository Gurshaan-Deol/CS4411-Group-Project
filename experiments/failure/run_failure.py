#!/usr/bin/env python3
"""Node-failure resilience experiment (CS4411, Member 5).

Runs a steady `cockroach workload run kv` against the cluster, injects a node
failure at a fixed time, and records:
  * per-second throughput / latency / errors (from the workload's own output),
  * under-replicated and unavailable range counts (polled every few seconds),
  * the exact times of each injected event.
It then computes summary metrics and appends them to
results/failure/failure_results.csv (long format, schema in CONTRIBUTING.md).

Start the cluster first with setup/cluster.sh, e.g. `./cluster.sh up 3`.

Usage (from the repo root):
  python experiments/failure/run_failure.py --scenario crash-restart --nodes 3 --rep 1

Scenarios:
  crash-restart  SIGKILL one node at t=KILL_AT, restart it at t=RESTART_AT.
  stop-restart   Same timing, but a graceful SIGTERM stop (node drains first).
  crash-dead     SIGKILL one node and leave it down. server.time_until_store_dead
                 is lowered to 1m15s so the cluster declares it dead and
                 re-replicates its ranges (only possible with 5+ nodes).
  quorum-loss    SIGKILL two nodes at once, restart both at t=RESTART_AT.
                 With replication factor 3, ranges that had replicas on both
                 nodes lose their Raft majority and become unavailable.

Stdlib only, so it runs anywhere Python 3.8+ and Docker are available.
"""
import argparse
import csv
import datetime as dt
import json
import os
import re
import statistics
import subprocess
import sys
import threading
import time

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SETUP = os.path.join(REPO, "setup")
RESULTS_DIR = os.path.join(REPO, "results", "failure")
RAW_DIR = os.path.join(RESULTS_DIR, "raw")
RESULTS_CSV = os.path.join(RESULTS_DIR, "failure_results.csv")
NETWORK = "cs4411_roachnet"
CSV_COLUMNS = ["experiment", "run_id", "timestamp", "nodes", "workload",
               "metric", "value", "unit", "notes"]

# Timeline (seconds from workload start). Baseline window is [BASE_FROM, KILL_AT).
BASE_FROM = 15
KILL_AT = 60
RESTART_AT = 120
POLL_EVERY = 5
DURATION = {"crash-restart": 240, "stop-restart": 240, "quorum-loss": 240,
            "crash-dead": 360}
STORE_DEAD = "1m15s"  # minimum allowed value of server.time_until_store_dead

WORKLOAD = ["kv", "--read-percent=50", "--concurrency=16"]
INIT_SPLITS = 32  # pre-split kv into many ranges so there is something to re-replicate

# One line of `workload run --display-every=1s` output, e.g.
#     12.0s        0          812.0          790.3      9.4     25.2     35.7     60.8 write
LINE_RE = re.compile(
    r"^\s*(?P<elapsed>\d+(?:\.\d+)?)s\s+(?P<errors>\d+)\s+(?P<inst>[\d.]+)\s+"
    r"(?P<cum>[\d.]+)\s+(?P<p50>[\d.]+)\s+(?P<p95>[\d.]+)\s+(?P<p99>[\d.]+)\s+"
    r"(?P<pmax>[\d.]+)\s+(?P<op>\S+)\s*$")
AMBIGUOUS_RE = re.compile(r"40003|result is ambiguous", re.IGNORECASE)


# ---------------------------------------------------------------- helpers

def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def read_env():
    env = {}
    path = os.path.join(SETUP, ".env")
    if not os.path.exists(path):
        sys.exit("setup/.env not found. Start the cluster with setup/cluster.sh first.")
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def run(cmd, timeout=60, check=False):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        if check:
            raise
        return None
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed:\n{p.stderr}")
    return p


def is_running(container):
    p = run(["docker", "inspect", "-f", "{{.State.Running}}", container], timeout=15)
    return p is not None and p.stdout.strip() == "true"


CLIENT_IMAGE = None  # set in main() from setup/.env


def client(node, args, timeout):
    """Run a `cockroach` CLI command in a throwaway container on the cluster network.

    Never `docker exec` into a node for this: a second cockroach process inside the
    node's container counts against its 1 GiB limit, and polling every few seconds
    was enough to get a node OOM-killed.
    """
    return run(["docker", "run", "--rm", "--network", NETWORK, CLIENT_IMAGE] + args
               + ["--insecure", f"--host=roach{node}:26257"], timeout=timeout)


def sql(node, stmt, timeout=60, check=True):
    p = client(node, ["sql", "--format=csv", "-e", stmt], timeout)
    if check and (p is None or p.returncode != 0):
        raise RuntimeError(f"SQL on roach{node} failed: {stmt}\n{p.stderr if p else 'timeout'}")
    return p


def range_counts(nodes, timeout=15):
    """Sum of under-replicated and unavailable ranges across live nodes, or None.

    `nodes` is a list of containers to ask, in order; the first that answers wins.
    """
    for node in nodes:
        if not is_running(f"roach{node}"):
            continue
        p = client(node, ["node", "status", "--ranges", "--format=csv"], timeout)
        if p is not None and p.returncode == 0:
            break
    else:
        return None
    rows = list(csv.DictReader(p.stdout.splitlines()))
    if not rows or "ranges_underreplicated" not in rows[0]:
        return None
    under = unavail = 0
    for r in rows:
        if r.get("is_live", "true").lower() != "true":
            continue  # a dead node's row holds stale counts
        under += int(r["ranges_underreplicated"] or 0)
        unavail += int(r["ranges_unavailable"] or 0)
    return under, unavail


def wait_replicated(node, limit):
    """Block until 0 under-replicated and 0 unavailable ranges. Returns seconds waited or None."""
    t0 = time.time()
    while time.time() - t0 < limit:
        c = range_counts(node)
        if c == (0, 0):
            return time.time() - t0
        time.sleep(2)
    return None


def urls(nodes):
    return [f"postgresql://root@roach{n}:26257?sslmode=disable" for n in nodes]


def workload_cmd(version, args):
    return ["docker", "run", "--rm", "--network", NETWORK,
            f"cockroachdb/cockroach:{version}", "workload"] + args


def node_id_map(node):
    """Map container name -> CockroachDB node ID (they don't always match)."""
    p = client(node, ["node", "status", "--format=csv"], 30)
    out = {}
    if p and p.returncode == 0:
        for r in csv.DictReader(p.stdout.splitlines()):
            out[r.get("address", "").split(":")[0]] = r.get("id")
    return out


# ---------------------------------------------------------------- the run

def plan(scenario, n):
    """Return (victims, gateways, events). Events: list of (t, action, [containers])."""
    if scenario == "quorum-loss":
        victims = [n - 1, n]
    else:
        victims = [n]
    gateways = [i for i in range(1, n + 1) if i not in victims]
    if scenario == "crash-restart":
        ev = [(KILL_AT, "kill", victims), (RESTART_AT, "start", victims)]
    elif scenario == "stop-restart":
        ev = [(KILL_AT, "stop", victims), (RESTART_AT, "start", victims)]
    elif scenario == "crash-dead":
        ev = [(KILL_AT, "kill", victims)]
    elif scenario == "quorum-loss":
        ev = [(KILL_AT, "kill", victims), (RESTART_AT, "start", victims)]
    else:
        raise ValueError(scenario)
    return victims, gateways, ev


def do_action(action, node):
    c = f"roach{node}"
    if action == "kill":
        run(["docker", "kill", c], check=True)
    elif action == "stop":
        # SIGTERM: CockroachDB drains (moves leases away, finishes in-flight work) then exits.
        run(["docker", "stop", "-t", "60", c], timeout=90, check=True)
    elif action == "start":
        run(["docker", "start", c], check=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scenario", required=True, choices=sorted(DURATION))
    ap.add_argument("--nodes", type=int, required=True, choices=[3, 5, 7])
    ap.add_argument("--rep", type=int, default=1)
    ap.add_argument("--duration", type=int, help="override workload duration (s)")
    a = ap.parse_args()

    env = read_env()
    version = env["COCKROACH_VERSION"]
    global CLIENT_IMAGE
    CLIENT_IMAGE = f"cockroachdb/cockroach:{version}"
    n = a.nodes
    for i in range(1, n + 1):
        if not is_running(f"roach{i}"):
            sys.exit(f"roach{i} is not running. Start the cluster: cd setup && ./cluster.sh up {n}")
    if is_running(f"roach{n + 1}"):
        sys.exit(f"roach{n + 1} is running but --nodes={n}. Use the matching --nodes value.")

    victims, gateways, events = plan(a.scenario, n)
    probe = gateways[0]   # never a victim
    probes = gateways     # range polling falls back to the next gateway if one is down
    duration = a.duration or DURATION[a.scenario]
    workload_args = WORKLOAD + [f"--duration={duration}s", "--display-every=1s",
                                "--tolerate-errors"]
    workload_str = " ".join(WORKLOAD) + f" --duration={duration}s"
    stamp = dt.datetime.now(dt.timezone.utc)
    run_id = f"fail-{stamp:%Y%m%d-%H%M%S}-{a.scenario}-n{n}-r{a.rep}"
    raw = os.path.join(RAW_DIR, run_id)
    os.makedirs(raw, exist_ok=True)
    log(f"run {run_id}: victims={['roach%d' % v for v in victims]} "
        f"gateways={['roach%d' % g for g in gateways]}")

    # 1. Data: create the kv table once, pre-split into many ranges.
    dbs = sql(probe, "SHOW DATABASES").stdout
    if not re.search(r"^kv,", dbs, re.MULTILINE):
        log(f"initialising kv workload (--splits={INIT_SPLITS})")
        run(workload_cmd(version, ["init", "kv", f"--splits={INIT_SPLITS}"] + urls([probe])),
            timeout=600, check=True)

    # 2. Cluster settings for this scenario.
    if a.scenario == "crash-dead":
        sql(probe, f"SET CLUSTER SETTING server.time_until_store_dead = '{STORE_DEAD}'")
    else:
        sql(probe, "RESET CLUSTER SETTING server.time_until_store_dead")
    store_dead = sql(probe, "SHOW CLUSTER SETTING server.time_until_store_dead"
                     ).stdout.splitlines()[-1]

    # 3. Never inject a failure into a cluster that is still catching up.
    log("waiting for full replication before starting")
    if wait_replicated(probes, 600) is None:
        sys.exit("cluster did not reach full replication within 10 min; aborting")
    ids = node_id_map(probe)

    # 4. Start workload + range poller, then inject events on schedule.
    wl_log = open(os.path.join(raw, "workload.log"), "w")
    samples = []          # (wall_time, parsed dict)
    ambiguous = [0]
    proc = subprocess.Popen(workload_cmd(version, ["run"] + workload_args + urls(gateways)),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            bufsize=1)

    def reader():
        in_summary = False
        for line in proc.stdout:
            now = time.time()
            wl_log.write(f"{now:.3f} {line}")
            # The end-of-run summary uses the same layout, but its third column is
            # ops(total), not ops/sec. Stop collecting samples once it starts.
            if "ops(total)" in line:
                in_summary = True
            m = None if in_summary else LINE_RE.match(line)
            if m:
                samples.append((now, m.groupdict()))
            elif AMBIGUOUS_RE.search(line):
                ambiguous[0] += 1
    rt = threading.Thread(target=reader, daemon=True)
    rt.start()

    t0 = time.time()
    ranges = []           # (wall_time, under, unavail)
    stop_poll = threading.Event()

    def poller():
        while not stop_poll.is_set():
            c = range_counts(probes)
            ranges.append((time.time(), None, None) if c is None else (time.time(), *c))
            stop_poll.wait(POLL_EVERY)
    pt = threading.Thread(target=poller, daemon=True)
    pt.start()

    event_log = []        # (wall_time, action, container)
    for t, action, nodes in events:
        delay = t0 + t - time.time()
        if delay > 0:
            time.sleep(delay)
        for v in nodes:
            log(f"t={time.time() - t0:5.1f}s  {action} roach{v}")
            do_action(action, v)
            event_log.append((time.time(), action, f"roach{v}"))

    proc.wait()
    rt.join(timeout=10)
    wl_log.close()
    log(f"workload exited with code {proc.returncode}")

    # 5. Recovery tail: bring any victim back and time full re-replication.
    for v in victims:
        if not is_running(f"roach{v}"):
            log(f"restarting roach{v} after the run")
            do_action("start", v)
            event_log.append((time.time(), "start-after-run", f"roach{v}"))
    tail_t0 = time.time()
    while time.time() - tail_t0 < 900:
        c = range_counts(probes)
        ranges.append((time.time(), None, None) if c is None else (time.time(), *c))
        if c == (0, 0):
            break
        time.sleep(POLL_EVERY)
    stop_poll.set()
    pt.join(timeout=15)
    if a.scenario == "crash-dead":
        sql(probe, "RESET CLUSTER SETTING server.time_until_store_dead", check=False)

    # Flag runs where a node other than the planned victim(s) died (e.g. OOM-killed):
    # its numbers would mix two failures.
    problems = []
    for i in range(1, n + 1):
        p = run(["docker", "inspect", "-f",
                 "{{.State.Running}} {{.State.OOMKilled}} {{.State.StartedAt}}", f"roach{i}"],
                timeout=15)
        if p is None:
            continue
        running, oom, started = p.stdout.split()
        if oom == "true":
            problems.append(f"roach{i} OOM-killed")
        elif running != "true":
            problems.append(f"roach{i} not running at end of run")
        elif i not in victims and started > dt.datetime.fromtimestamp(t0, dt.timezone.utc).isoformat():
            problems.append(f"roach{i} restarted during the run")
    if problems:
        log("WARNING: " + "; ".join(problems) + ". Treat this run as invalid.")

    # 6. Save raw data. Times are converted to the workload's own elapsed clock.
    if not samples:
        sys.exit(f"no workload samples parsed; see {raw}/workload.log")
    first_wall, first = samples[0]
    offset = first_wall - float(first["elapsed"])   # wall time at workload elapsed=0

    def rel(w):
        return round(w - offset, 2)

    with open(os.path.join(raw, "timeseries.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["elapsed_s", "op", "errors_cum", "ops_per_s", "p50_ms", "p95_ms",
                    "p99_ms", "pmax_ms"])
        for _, s in samples:
            w.writerow([s["elapsed"], s["op"], s["errors"], s["inst"], s["p50"], s["p95"],
                        s["p99"], s["pmax"]])
    with open(os.path.join(raw, "ranges.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["elapsed_s", "under_replicated", "unavailable"])
        for wall, u, un in ranges:
            w.writerow([rel(wall), "" if u is None else u, "" if un is None else un])
    with open(os.path.join(raw, "events.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["elapsed_s", "action", "container", "node_id"])
        for wall, act, c in event_log:
            w.writerow([rel(wall), act, c, ids.get(c, "")])
    meta = {"run_id": run_id, "scenario": a.scenario, "nodes": n, "rep": a.rep,
            "victims": [f"roach{v}" for v in victims],
            "victim_node_ids": [ids.get(f"roach{v}") for v in victims],
            "gateways": [f"roach{g}" for g in gateways], "duration_s": duration,
            "workload": workload_str, "cockroach_version": version,
            "time_until_store_dead": store_dead, "node_cpus": env.get("NODE_CPUS"),
            "node_mem": env.get("NODE_MEM"), "workload_exit_code": proc.returncode,
            "ambiguous_error_lines": ambiguous[0], "problems": problems}
    with open(os.path.join(raw, "meta.json"), "w") as f:
        json.dump(meta, f, indent=2)

    # 7. Summary metrics -> results CSV.
    from analyze_failure import compute_metrics  # same folder
    metrics = compute_metrics(raw)
    new = not os.path.exists(RESULTS_CSV)
    with open(RESULTS_CSV, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(CSV_COLUMNS)
        for metric, value, unit, note in metrics:
            w.writerow(["failure", run_id, stamp.strftime("%Y-%m-%dT%H:%M:%SZ"), n,
                        f"{workload_str}; scenario={a.scenario}", metric,
                        "" if value is None else value, unit, note])
    log(f"wrote {len(metrics)} metrics to {os.path.relpath(RESULTS_CSV, REPO)}")
    for metric, value, unit, _ in metrics:
        print(f"  {metric:32s} {value} {unit}")


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    main()
