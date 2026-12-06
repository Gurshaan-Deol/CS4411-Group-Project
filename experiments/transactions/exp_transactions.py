#!/usr/bin/env python3
"""Experiment 3: transaction behaviour under contention (member 4).

Needs: pip install -r requirements.txt and a running cluster (setup/cluster.sh up 3).
Connects from the host to localhost:26257.. (node N is on port 26256+N).

Parts
  contention : concurrent money transfers over a "hot set" of accounts. Smaller hot set =
               more conflicts. Records commits, 40001 retries, latency, and checks that the
               total balance never changes (atomicity + isolation evidence).
  writeskew  : classic on-call doctors anomaly. Under SERIALIZABLE one of two interleaved
               transactions must fail with 40001. Also run under READ COMMITTED for contrast,
               where both commit and the anomaly happens.
  mvcc       : AS OF SYSTEM TIME historical read, and reads while a writer holds an
               uncommitted intent (other key, same key, same key at an older timestamp).

Setup: start the team cluster first (from setup/): ./cluster.sh up 3 && ./cluster.sh wait-replicated
Usage: python experiments/transactions/exp_transactions.py [contention|writeskew|mvcc|all]
           [--nodes 3] [--seconds 30] [--runs 3] [--isolation both|serializable]
Output: results/transactions/<part>.csv in the team's long-format schema (see CONTRIBUTING.md).
        Results are APPENDED, so for a quick test use --out somewhere else (e.g. --out /tmp/txn_test).
"""
import argparse, csv, datetime, os, pathlib, random, threading, time
import psycopg
from psycopg import errors


def dsn(node, db="defaultdb"):
    # 127.0.0.1, not localhost: on Windows "localhost" tries IPv6 (::1) first, which Docker
    # Desktop may not answer, so every connection stalls before falling back.
    return f"postgresql://root@127.0.0.1:{26256 + node}/{db}?sslmode=disable"


def connect(node, db="defaultdb"):
    # autocommit=True so conn.transaction() issues a real BEGIN/COMMIT (no savepoints).
    # connect_timeout makes a connection problem fail with an error instead of hanging.
    return psycopg.connect(dsn(node, db), autocommit=True, connect_timeout=10)


def setup(nodes, accounts):
    # accounts and the split points are ints computed here, so they are written into the SQL
    # directly. Placeholders (%s) inside generate_series / SPLIT AT can fail in CockroachDB.
    accounts = int(accounts)
    step = max(1, accounts // 10)
    with connect(1) as c:
        c.execute("DROP DATABASE IF EXISTS txn CASCADE")
        c.execute("CREATE DATABASE txn")
        c.execute("CREATE TABLE txn.accounts (id INT PRIMARY KEY, balance INT NOT NULL)")
        c.execute(f"INSERT INTO txn.accounts SELECT i, 1000 FROM generate_series(1, {accounts}) AS g(i)")
        # Spread the table over several ranges so different nodes lead different accounts.
        c.execute(f"ALTER TABLE txn.accounts SPLIT AT "
                  f"SELECT i FROM generate_series({step}, {accounts - 1}, {step}) AS g(i)")


def transfer(conn, a, b, amount):
    """One transfer with client-side retry on SQLSTATE 40001. Returns retries used."""
    retries = 0
    while True:
        try:
            with conn.transaction():
                row = conn.execute("SELECT balance FROM accounts WHERE id = %s", (a,)).fetchone()
                if row[0] >= amount:
                    conn.execute("UPDATE accounts SET balance = balance - %s WHERE id = %s", (amount, a))
                    conn.execute("UPDATE accounts SET balance = balance + %s WHERE id = %s", (amount, b))
            return retries
        except errors.SerializationFailure:
            retries += 1
            time.sleep(min(0.002 * (2 ** min(retries, 6)), 0.2) * random.random())


def worker(node, hot, seconds, ready, stats, lock):
    lat, commits, retries, errs = [], 0, 0, 0
    try:
        conn = connect(node, "txn")
    except Exception:
        ready.abort()  # let the other threads and the main thread fail instead of waiting
        raise
    try:
        # Start the clock only once every thread is connected, so slow connects don't eat the run.
        ready.wait(timeout=60)
        stop = time.time() + seconds
        while time.time() < stop:
            a, b = random.sample(range(1, hot + 1), 2)
            t0 = time.perf_counter()
            try:
                retries += transfer(conn, a, b, random.randint(1, 10))
            except Exception as e:  # anything other than 40001: count it, keep going
                errs += 1
                print(f"  node {node}: {type(e).__name__}: {e}".splitlines()[0])
                if conn.broken or conn.closed:
                    conn = connect(node, "txn")
                continue
            lat.append((time.perf_counter() - t0) * 1000)
            commits += 1
    finally:
        # Always merge, so a thread that hits an error still contributes what it did.
        conn.close()
        with lock:
            stats["commits"] += commits; stats["retries"] += retries
            stats["errors"] += errs; stats["lat"].extend(lat)


def pct(xs, p):
    xs = sorted(xs); return xs[min(len(xs) - 1, int(len(xs) * p))] if xs else float("nan")


def contention(nodes, out, accounts=1000, threads=16, seconds=30, runs=3,
               hot_sizes=(1000, 100, 20, 5, 2)):
    for r in range(1, runs + 1):
        for hot in hot_sizes:
            setup(nodes, accounts)
            stats = {"commits": 0, "retries": 0, "errors": 0, "lat": []}; lock = threading.Lock()
            ready = threading.Barrier(threads + 1)
            ts = [threading.Thread(target=worker, args=((i % nodes) + 1, hot, seconds, ready, stats, lock))
                  for i in range(threads)]
            [t.start() for t in ts]
            ready.wait(timeout=60)  # all threads connected
            t0 = time.time(); [t.join() for t in ts]; el = time.time() - t0
            with connect(1, "txn") as c:
                total = c.execute("SELECT sum(balance) FROM accounts").fetchone()[0]
            ok = total == accounts * 1000
            row = dict(run=r, hot_accounts=hot, threads=threads, seconds=round(el, 1),
                       commits=stats["commits"], tps=round(stats["commits"] / el, 1),
                       retries=stats["retries"],
                       retries_per_commit=round(stats["retries"] / max(1, stats["commits"]), 3),
                       errors=stats["errors"],
                       p50_ms=round(pct(stats["lat"], .5), 1), p99_ms=round(pct(stats["lat"], .99), 1),
                       total_balance_ok=ok)
            print(row)
            write_schema(os.path.join(out, "contention.csv"), run_id(f"hot{hot}-r{r}"),
                         f"bank-transfer hot={hot} threads={threads} accounts={accounts} seconds={seconds}",
                         [("commits_per_s", row["tps"], "ops/s"),
                          ("retries_per_commit", row["retries_per_commit"], "ratio"),
                          ("retries_total", row["retries"], "count"),
                          ("errors_total", row["errors"], "count"),
                          ("p50_latency", row["p50_ms"], "ms"),
                          ("p99_latency", row["p99_ms"], "ms"),
                          ("balance_preserved", int(ok), "bool")])


def _update_and_commit(conn, sql):
    """Run one UPDATE then COMMIT inside an already-open transaction; report what happened."""
    try:
        conn.execute(sql)
        conn.execute("COMMIT")
        return "committed"
    except errors.SerializationFailure:
        result = "aborted 40001"
    except Exception as e:  # noqa
        result = f"error {type(e).__name__}"
    try:
        conn.execute("ROLLBACK")
    except Exception:  # transaction may already be finished
        pass
    return result


def writeskew_once(nodes, iso):
    with connect(1) as c:
        c.execute("DROP DATABASE IF EXISTS txn CASCADE"); c.execute("CREATE DATABASE txn")
        c.execute("CREATE TABLE txn.doctors (name STRING PRIMARY KEY, on_call BOOL NOT NULL)")
        c.execute("INSERT INTO txn.doctors VALUES ('alice', true), ('bob', true)")
    c1, c2 = connect(1, "txn"), connect(min(2, nodes), "txn")
    try:
        begin = f"BEGIN TRANSACTION ISOLATION LEVEL {iso.upper()}"
        c1.execute(begin); c2.execute(begin)
        # If READ COMMITTED is not enabled, CockroachDB silently runs SERIALIZABLE; record what ran.
        actual = c1.execute("SHOW transaction_isolation").fetchone()[0]
        n1 = c1.execute("SELECT count(*) FROM doctors WHERE on_call").fetchone()[0]
        n2 = c2.execute("SELECT count(*) FROM doctors WHERE on_call").fetchone()[0]
        # Each sees 2 on call and takes itself off: safe individually, unsafe together.
        t1 = _update_and_commit(c1, "UPDATE doctors SET on_call = false WHERE name = 'alice'")
        t2 = _update_and_commit(c2, "UPDATE doctors SET on_call = false WHERE name = 'bob'")
    finally:
        c1.close(); c2.close()
    with connect(1, "txn") as c:
        left = c.execute("SELECT count(*) FROM doctors WHERE on_call").fetchone()[0]
    return dict(isolation=actual, saw_t1=n1, saw_t2=n2, t1=t1, t2=t2,
                doctors_still_on_call=left, anomaly_occurred=(left == 0))


def writeskew(nodes, out, runs=3, isolation="both"):
    levels = ["serializable"] + (["read committed"] if isolation == "both" else [])
    if "read committed" in levels:
        with connect(1) as c:
            c.execute("SET CLUSTER SETTING sql.txn.read_committed_isolation.enabled = true")
    for iso in levels:
        for r in range(1, runs + 1):
            res = writeskew_once(nodes, iso)
            print(res)
            aborted = "aborted" in res["t1"] or "aborted" in res["t2"]
            write_schema(os.path.join(out, "writeskew.csv"),
                         run_id(f"skew-{iso.replace(' ', '')}-r{r}"),
                         f"on-call doctors write skew isolation={iso}",
                         [("doctors_on_call_after", res["doctors_still_on_call"], "count"),
                          ("anomaly_occurred", int(res["anomaly_occurred"]), "bool"),
                          ("aborted_40001", int(aborted), "bool")],
                         notes=f"ran as {res['isolation']}; t1={res['t1']}; t2={res['t2']}")


def now_ts(conn):
    return conn.execute("SELECT cluster_logical_timestamp()::STRING").fetchone()[0]


def timed(conn, sql):
    t0 = time.perf_counter()
    try:
        val = conn.execute(sql).fetchone()[0]
    except Exception as e:  # noqa (statement_timeout while the intent is unresolved)
        val = f"timeout ({type(e).__name__})"
    return val, round((time.perf_counter() - t0) * 1000, 1)


def mvcc_once(nodes):
    with connect(1) as c:
        c.execute("DROP DATABASE IF EXISTS txn CASCADE"); c.execute("CREATE DATABASE txn")
        c.execute("CREATE TABLE txn.t (k INT PRIMARY KEY, v INT)")
        c.execute("INSERT INTO txn.t VALUES (1, 100), (2, 5)")
    time.sleep(2)
    with connect(1, "txn") as w, connect(min(2, nodes), "txn") as r:
        # 1) Historical read: the old version is still there after a committed update.
        t_before = now_ts(r)
        w.execute("UPDATE t SET v = 200 WHERE k = 1")
        old = r.execute(f"SELECT v FROM t AS OF SYSTEM TIME '{t_before}' WHERE k = 1").fetchone()[0]
        new = r.execute("SELECT v FROM t WHERE k = 1").fetchone()[0]
        # 2) Reads while a writer holds an uncommitted intent on k=1.
        t_committed = now_ts(r)
        w.execute("BEGIN"); w.execute("UPDATE t SET v = 300 WHERE k = 1")
        r.execute("SET statement_timeout = '1500ms'")
        other_v, other_ms = timed(r, "SELECT v FROM t WHERE k = 2")
        hist_v, hist_ms = timed(r, f"SELECT v FROM t AS OF SYSTEM TIME '{t_committed}' WHERE k = 1")
        same_v, same_ms = timed(r, "SELECT v FROM t WHERE k = 1")
        r.execute("SET statement_timeout = 0"); w.execute("ROLLBACK")
    return dict(historical_read=old, current_read=new,
                read_other_key=other_v, read_other_key_ms=other_ms,
                read_locked_key_historical=hist_v, read_locked_key_historical_ms=hist_ms,
                read_locked_key=same_v, read_locked_key_ms=same_ms)


def mvcc(nodes, out, runs=3):
    for r in range(1, runs + 1):
        row = mvcc_once(nodes)
        print(row)
        blocked = "timeout" in str(row["read_locked_key"])
        write_schema(os.path.join(out, "mvcc.csv"), run_id(f"mvcc-r{r}"),
                     "mvcc historical read and reads vs open writer",
                     [("historical_read_value", row["historical_read"], "value"),
                      ("current_read_value", row["current_read"], "value"),
                      ("read_other_key_latency", row["read_other_key_ms"], "ms"),
                      ("read_locked_key_historical_latency", row["read_locked_key_historical_ms"], "ms"),
                      ("read_locked_key_latency", row["read_locked_key_ms"], "ms"),
                      ("read_locked_key_blocked", int(blocked), "bool")],
                     notes=f"historical read of locked key returned {row['read_locked_key_historical']}; "
                           f"current read of locked key returned {row['read_locked_key']}")


SCHEMA = ["experiment", "run_id", "timestamp", "nodes", "workload", "metric", "value", "unit", "notes"]
NODES = 3  # set from --nodes in main


def write_schema(path, run_id, workload, metrics, notes=""):
    """metrics: list of (metric, value, unit). One row per metric (long format)."""
    new = not os.path.exists(path)
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new: w.writerow(SCHEMA)
        for m, v, u in metrics:
            w.writerow(["transactions", run_id, now, NODES, workload, m, v, u, notes])


def run_id(tag):
    return f"txn-{datetime.datetime.now(datetime.timezone.utc):%Y%m%d-%H%M%S}-{tag}"


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("part", nargs="?", default="all", choices=["contention", "writeskew", "mvcc", "all"])
    ap.add_argument("--nodes", type=int, default=3)
    default_out = pathlib.Path(__file__).resolve().parents[2] / "results" / "transactions"
    ap.add_argument("--out", default=str(default_out))
    ap.add_argument("--seconds", type=int, default=30)
    ap.add_argument("--threads", type=int, default=16)
    ap.add_argument("--runs", type=int, default=3, help="repeats of each measurement")
    ap.add_argument("--isolation", default="both", choices=["both", "serializable"],
                    help="write skew: also run READ COMMITTED for contrast (default both)")
    a = ap.parse_args()
    NODES = a.nodes
    os.makedirs(a.out, exist_ok=True)
    if a.part in ("contention", "all"):
        contention(a.nodes, a.out, threads=a.threads, seconds=a.seconds, runs=a.runs)
    if a.part in ("writeskew", "all"): writeskew(a.nodes, a.out, runs=a.runs, isolation=a.isolation)
    if a.part in ("mvcc", "all"): mvcc(a.nodes, a.out, runs=a.runs)
