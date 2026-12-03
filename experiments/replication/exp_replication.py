#!/usr/bin/env python3
"""Replication experiment (CS4411, Member 3). Report section 4.3.

Parts
  rf           Cost of replication. The same kv workload (as in the scalability
               experiment) runs with replication factor (RF) 1 and 3. RF=1 is the
               "no replication" baseline. Writes must be accepted by a Raft majority,
               reads are answered by the leaseholder alone, so RF should affect writes
               much more than reads.
  consistency  Strong reads vs follower reads. A row is updated through one node and
               immediately read through another. Normal reads must always see the
               new value; follower reads (AS OF SYSTEM TIME) usually will not. Also
               measures read latency from a leaseholder vs a non-leaseholder gateway.
  uprep        Up-replication. A table of a given size is loaded at RF=1, then the
               RF is raised to 3 and the time until every range has 3 replicas is
               measured (data copied with Raft snapshots). Unlike the failure
               experiment, nothing fails: the change is a configuration change.

Setup (from setup/):  ./cluster.sh reset -y && ./cluster.sh up 3 && ./cluster.sh wait-replicated
Usage (repo root):    python experiments/replication/exp_replication.py [rf|consistency|uprep|all] --nodes 3
Output:               results/replication/<part>.csv in the team's long-format schema (CONTRIBUTING.md);
                      raw workload logs and up-replication timelines in results/replication/raw/.
"""
import argparse
import csv
import datetime as dt
import os
import pathlib
import re
import statistics
import subprocess
import sys
import time

import psycopg

REPO = pathlib.Path(__file__).resolve().parents[2]
SETUP = REPO / "setup"
OUT = REPO / "results" / "replication"
RAW = OUT / "raw"
NETWORK = "cs4411_roachnet"
SCHEMA = ["experiment", "run_id", "timestamp", "nodes", "workload", "metric", "value", "unit", "notes"]
NODES = 3      # set from --nodes in main()
VERSION = None  # CockroachDB image tag, read from setup/.env in main()


# ---------------------------------------------------------------- helpers

def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def read_env():
    path = SETUP / ".env"
    if not path.exists():
        sys.exit("setup/.env not found. Start the cluster first: cd setup && ./cluster.sh up 3")
    env = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def is_running(container):
    p = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", container],
                       capture_output=True, text=True)
    return p.stdout.strip() == "true"


def connect(node, db="defaultdb"):
    """Connection from the host to node N (localhost:26256+N, as in setup/docker-compose.yml)."""
    return psycopg.connect(f"postgresql://root@localhost:{26256 + node}/{db}?sslmode=disable",
                           autocommit=True)


def run_id(tag):
    return f"repl-{dt.datetime.now(dt.timezone.utc):%Y%m%d-%H%M%S}-{tag}"


def write_rows(name, rid, workload, metrics, notes=""):
    """Append metrics [(metric, value, unit), ...] to results/replication/<name>.csv (long format)."""
    path = OUT / f"{name}.csv"
    new = not path.exists()
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    with path.open("a", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        if new:
            w.writerow(SCHEMA)
        for metric, value, unit in metrics:
            w.writerow(["replication", rid, now, NODES, workload, metric, value, unit, notes])


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))] if xs else float("nan")


def set_rf(conn, db, rf):
    conn.execute(f"ALTER DATABASE {db} CONFIGURE ZONE USING num_replicas = {int(rf)}")


def ranges_at_rf(conn, db, rf):
    """(ranges with exactly rf voting replicas and no extra replicas, total ranges) for a database."""
    rows = conn.execute(
        f"SELECT replicas, voting_replicas FROM [SHOW RANGES FROM DATABASE {db}]").fetchall()
    done = sum(1 for replicas, voters in rows if len(replicas) == rf and len(voters) == rf)
    return done, len(rows)


def wait_rf(conn, db, rf, timeout=900, poll=1.0, timeline=None):
    """Block until every range of `db` has exactly rf replicas. Returns seconds waited.

    If `timeline` is a list, (elapsed_s, ranges_done, ranges_total) is appended at every poll.
    """
    t0 = time.monotonic()
    while True:
        done, total = ranges_at_rf(conn, db, rf)
        elapsed = time.monotonic() - t0
        if timeline is not None:
            timeline.append((round(elapsed, 2), done, total))
        if total > 0 and done == total:
            return elapsed
        if elapsed > timeout:
            raise TimeoutError(f"{total - done} of {total} ranges in {db} still not at RF={rf} after {timeout}s")
        time.sleep(poll)


def node_containers():
    """Map CockroachDB node ID -> container number (they don't always match).

    Uses `cockroach node status` in a throwaway client container, because crdb_internal
    tables are restricted in v26 and a second process inside a node can get it OOM-killed.
    """
    p = subprocess.run(["docker", "run", "--rm", "--network", NETWORK, f"cockroachdb/cockroach:{VERSION}",
                        "node", "status", "--format=csv", "--insecure", "--host=roach1:26257"],
                       capture_output=True, text=True, timeout=60)
    out = {}
    for row in csv.DictReader(p.stdout.splitlines()):
        m = re.match(r"roach(\d+):", row.get("address", ""))
        if m and row.get("id"):
            out[int(row["id"])] = int(m.group(1))
    return out


# ---------------------------------------------------------------- part 1: rf

SUMMARY_COLUMNS = ["elapsed", "errors", "ops_total", "ops_per_sec", "avg", "p50", "p95", "p99", "pmax"]
METRICS = [("ops_per_sec", "qps", "ops/s"), ("avg", "avg_latency", "ms"), ("p50", "p50_latency", "ms"),
           ("p95", "p95_latency", "ms"), ("p99", "p99_latency", "ms"), ("pmax", "max_latency", "ms"),
           ("errors", "errors", "count")]


def parse_summaries(lines):
    """End-of-run summary of `cockroach workload run` (same format as the scalability parser).

    Returns {"result": {...}, "read": {...}, "write": {...}}.
    """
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
            summaries[fields[len(SUMMARY_COLUMNS)]] = values
    return summaries


def workload(args, log_path=None, timeout=3600):
    """Run `cockroach workload` in a throwaway container on the cluster network (like cluster.sh)."""
    cmd = ["docker", "run", "--rm", "--network", NETWORK, f"cockroachdb/cockroach:{VERSION}", "workload"] + args
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if log_path:
        log_path.write_text(p.stdout + "\n--- stderr ---\n" + p.stderr)
    if p.returncode != 0:
        raise RuntimeError(f"workload {' '.join(args[:2])} failed:\n{p.stderr[-2000:]}")
    return p.stdout


def urls(nodes):
    return [f"postgresql://root@roach{n}:26257?sslmode=disable" for n in range(1, nodes + 1)]


def part_rf(a):
    rfs = [rf for rf in a.rfs if rf <= NODES]
    if rfs != a.rfs:
        log(f"skipping RF values larger than the cluster ({NODES} nodes): {sorted(set(a.rfs) - set(rfs))}")
    settings = f"--duration={a.duration} --ramp={a.ramp} --concurrency={a.concurrency}"
    with connect(1) as c:
        for rf in rfs:
            # Fresh kv table per RF so every RF starts from the same (empty) data.
            log(f"RF={rf}: recreating kv (--splits={a.splits})")
            c.execute("DROP DATABASE IF EXISTS kv CASCADE")
            workload(["init", "kv", f"--splits={a.splits}"] + urls(NODES)[:1])
            set_rf(c, "kv", rf)
            waited = wait_rf(c, "kv", rf)
            log(f"RF={rf}: all ranges at {rf} replicas after {waited:.1f}s")
            time.sleep(10)  # let leases settle after the replica changes
            for mix in a.mixes:
                for rep in range(1, a.reps + 1):
                    rid = run_id(f"rf{rf}-kv{mix}-r{rep}")
                    log(f"{rid}: running kv --read-percent={mix} {settings}")
                    out = workload(["run", "kv", f"--read-percent={mix}", f"--duration={a.duration}",
                                    f"--ramp={a.ramp}", f"--concurrency={a.concurrency}"] + urls(NODES),
                                   log_path=RAW / f"{rid}.log")
                    s = parse_summaries(out.splitlines())
                    if "result" not in s:
                        raise RuntimeError(f"{rid}: no __result summary in workload output")
                    metrics = []
                    for scope in ("result", "read", "write"):
                        if scope not in s:
                            continue  # e.g. no reads at --read-percent=0
                        prefix = "" if scope == "result" else scope + "_"
                        for col, metric, unit in METRICS:
                            if scope != "result" and col in ("errors", "pmax"):
                                continue
                            metrics.append((prefix + metric, float(s[scope][col]), unit))
                    write_rows("rf", rid, f"kv --read-percent={mix} {settings}", metrics,
                               notes=f"rf={rf}; rep={rep}")
                    r = s["result"]
                    log(f"  qps={r['ops_per_sec']} p50={r['p50']}ms p99={r['p99']}ms errors={r['errors']}")
        log("restoring kv to RF=3")
        set_rf(c, "kv", 3)


# ---------------------------------------------------------------- part 2: consistency

def timed(conn, query, params=()):
    t0 = time.perf_counter()
    row = conn.execute(query, params).fetchone()
    return row[0], (time.perf_counter() - t0) * 1000


STRONG = "SELECT v FROM t WHERE k = 1"
FOLLOWER = "SELECT v FROM t AS OF SYSTEM TIME follower_read_timestamp() WHERE k = 1"
BOUNDED = "SELECT v FROM t AS OF SYSTEM TIME with_max_staleness('10s') WHERE k = 1"


def part_consistency(a):
    if NODES < 2:
        sys.exit("consistency needs at least 2 nodes")
    rf = min(3, NODES)
    with connect(1) as c:
        c.execute("DROP DATABASE IF EXISTS repl CASCADE")
        c.execute("CREATE DATABASE repl")
        c.execute("CREATE TABLE repl.t (k INT PRIMARY KEY, v INT NOT NULL)")
        c.execute("INSERT INTO repl.t VALUES (1, 0)")
        set_rf(c, "repl", rf)
        wait_rf(c, "repl", rf)
        # Follower reads see the data as of ~4 s ago (bounded staleness up to 10 s ago). Wait until
        # those timestamps are after the table was created, or they fail with "does not exist".
        log("waiting 15 s so historical reads can see the new table")
        time.sleep(15)
        ids = node_containers()
        lh_id = c.execute("SELECT lease_holder FROM [SHOW RANGE FROM TABLE repl.t FOR ROW (1)]").fetchone()[0]
    lh = ids.get(int(lh_id), int(lh_id))
    other = next(n for n in range(1, NODES + 1) if n != lh)
    log(f"leaseholder of k=1 is roach{lh}; non-leaseholder gateway is roach{other}")

    rid = run_id("consistency")
    wl = f"1-row table, RF={rf}; writer roach{lh} (leaseholder), reader roach{other}"
    with connect(lh, "repl") as w, connect(other, "repl") as r:
        # A. Read immediately after a write, through a different node.
        stale = {"strong": 0, "follower": 0, "bounded": 0}
        for i in range(1, a.iterations + 1):
            w.execute("UPDATE t SET v = %s WHERE k = 1", (i,))
            for kind, q in (("strong", STRONG), ("follower", FOLLOWER), ("bounded", BOUNDED)):
                v, _ = timed(r, q)
                if v != i:
                    stale[kind] += 1
        log(f"read-after-write ({a.iterations} writes): stale reads {stale}")

        # B. Read latency once writes have stopped and the follower read timestamp has passed them.
        time.sleep(6)
        lat = {}
        for gw_name, conn in (("leaseholder", w), ("non_leaseholder", r)):
            for kind, q in (("strong", STRONG), ("follower", FOLLOWER)):
                for _ in range(20):  # warm-up
                    timed(conn, q)
                lat[(gw_name, kind)] = [timed(conn, q)[1] for _ in range(a.iterations)]
        staleness = r.execute(
            "SELECT extract(epoch FROM now() - follower_read_timestamp())::FLOAT").fetchone()[0]
        plan = "\n".join(row[0] for row in r.execute("EXPLAIN ANALYZE " + FOLLOWER).fetchall())
        used_follower = "used follower read" in plan
        with connect(1) as c:
            lh_after = c.execute(
                "SELECT lease_holder FROM [SHOW RANGE FROM TABLE repl.t FOR ROW (1)]").fetchone()[0]
        lease_moved = int(lh_after) != int(lh_id)

    metrics = [("iterations", a.iterations, "count"),
               ("stale_strong_reads", stale["strong"], "count"),
               ("stale_follower_reads", stale["follower"], "count"),
               ("stale_bounded_reads", stale["bounded"], "count"),
               ("follower_read_staleness", round(staleness, 2), "s"),
               ("follower_read_used", int(used_follower), "bool")]
    for (gw_name, kind), xs in lat.items():
        metrics += [(f"{kind}_read_p50_latency_{gw_name}", round(pct(xs, .5), 3), "ms"),
                    (f"{kind}_read_p99_latency_{gw_name}", round(pct(xs, .99), 3), "ms"),
                    (f"{kind}_read_avg_latency_{gw_name}", round(statistics.mean(xs), 3), "ms")]
    for m in metrics:
        print(f"  {m[0]:42s} {m[1]} {m[2]}")
    note = "lease moved during run, latency split may be mixed" if lease_moved else ""
    write_rows("consistency", rid, wl, metrics, notes=note)
    if lease_moved:
        log("warning: the lease moved during the run; consider re-running")


# ---------------------------------------------------------------- part 3: uprep

def part_uprep(a):
    if a.to_rf > NODES:
        sys.exit(f"--to-rf {a.to_rf} needs at least {a.to_rf} nodes (cluster has {NODES})")
    with connect(1) as c:
        for size in a.sizes:
            for rep in range(1, a.reps + 1):
                rid = run_id(f"uprep{a.from_rf}to{a.to_rf}-{size}mb-r{rep}")
                rows = size * 1024  # ~1 KiB per row
                log(f"{rid}: loading ~{size} MiB at RF={a.from_rf}")
                c.execute("DROP DATABASE IF EXISTS repl_load CASCADE")
                c.execute("CREATE DATABASE repl_load")
                set_rf(c, "repl_load", a.from_rf)
                c.execute("CREATE TABLE repl_load.blob (id INT PRIMARY KEY, payload STRING NOT NULL)")
                # Split into several ranges so the copy is spread over many snapshots, as with real tables.
                step = max(1, rows // a.ranges)
                c.execute("ALTER TABLE repl_load.blob SPLIT AT SELECT i FROM generate_series(%s, %s, %s) AS g(i)",
                          (step, rows - 1, step))
                batch = 5000
                for lo in range(1, rows + 1, batch):
                    hi = min(rows, lo + batch - 1)
                    # 32 x md5 = 1024 random hex characters, so the data does not compress away.
                    c.execute("INSERT INTO repl_load.blob SELECT i, repeat(md5(random()::STRING), 32) "
                              "FROM generate_series(%s, %s) AS g(i)", (lo, hi))
                wait_rf(c, "repl_load", a.from_rf)
                time.sleep(5)

                timeline = []
                t_start = time.monotonic()
                set_rf(c, "repl_load", a.to_rf)
                wait_rf(c, "repl_load", a.to_rf, poll=0.5, timeline=timeline)
                secs = time.monotonic() - t_start
                total_ranges = timeline[-1][2]
                first_done = next((t for t, done, _ in timeline if done > 0), secs)
                copied = size * (a.to_rf - a.from_rf)
                with (RAW / f"{rid}_timeline.csv").open("w", newline="") as f:
                    wr = csv.writer(f, lineterminator="\n")
                    wr.writerow(["elapsed_s", "ranges_at_target", "ranges_total"])
                    wr.writerows(timeline)
                metrics = [("data_size", size, "MiB"), ("ranges", total_ranges, "count"),
                           ("uprep_time", round(secs, 2), "s"),
                           ("first_range_done", round(first_done, 2), "s"),
                           ("copy_rate", round(copied / secs, 2), "MiB/s")]
                write_rows("uprep", rid, f"1 KiB rows, {size} MiB, RF {a.from_rf} -> {a.to_rf}",
                           metrics, notes=f"rep={rep}; copy_rate = data_size x new replicas / uprep_time")
                log(f"  {total_ranges} ranges reached RF={a.to_rf} in {secs:.1f}s "
                    f"(~{copied / secs:.1f} MiB/s of new replicas)")
        c.execute("DROP DATABASE IF EXISTS repl_load CASCADE")


# ---------------------------------------------------------------- main

def main():
    global NODES, VERSION, OUT, RAW
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("part", nargs="?", default="all", choices=["rf", "consistency", "uprep", "all"])
    ap.add_argument("--nodes", type=int, default=3)
    ap.add_argument("--out", default=str(OUT),
                    help="results folder (use a separate one per cluster size, e.g. results/replication/n5)")
    # rf
    ap.add_argument("--rfs", type=int, nargs="+", default=[1, 3])
    ap.add_argument("--mixes", type=int, nargs="+", default=[95, 50, 0], help="kv --read-percent values")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--duration", default="2m")
    ap.add_argument("--ramp", default="30s")
    ap.add_argument("--concurrency", type=int, default=16)
    ap.add_argument("--splits", type=int, default=32)
    # consistency
    ap.add_argument("--iterations", type=int, default=200)
    # uprep
    ap.add_argument("--sizes", type=int, nargs="+", default=[64, 256], help="table sizes in MiB")
    ap.add_argument("--from-rf", type=int, default=1)
    ap.add_argument("--to-rf", type=int, default=3)
    ap.add_argument("--ranges", type=int, default=16, help="ranges to split the uprep table into")
    a = ap.parse_args()

    NODES = a.nodes
    OUT = pathlib.Path(a.out).resolve()
    RAW = OUT / "raw"
    VERSION = read_env()["COCKROACH_VERSION"]
    for i in range(1, NODES + 1):
        if not is_running(f"roach{i}"):
            sys.exit(f"roach{i} is not running. Start the cluster: cd setup && ./cluster.sh up {NODES}")
    if is_running(f"roach{NODES + 1}"):
        sys.exit(f"roach{NODES + 1} is running but --nodes={NODES}. Use the matching --nodes value.")
    RAW.mkdir(parents=True, exist_ok=True)

    if a.part in ("consistency", "all"):
        part_consistency(a)
    if a.part in ("uprep", "all"):
        part_uprep(a)
    if a.part in ("rf", "all"):
        part_rf(a)


if __name__ == "__main__":
    main()
