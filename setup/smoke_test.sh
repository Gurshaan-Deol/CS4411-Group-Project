#!/bin/sh
# smoke_test.sh: end-to-end check that the experiment environment works.
# Prints PASS/FAIL for each step and exits non-zero if any step failed.
# Takes about 5-8 minutes. Uses the existing cluster data (it does not reset).
# It drops the databases it creates, and runs `cluster.sh down` at the end
# (volumes are kept). Set KEEP_UP=1 to leave everything running.
set -u

MSYS_NO_PATHCONV=1
export MSYS_NO_PATHCONV

SETUP_DIR=$(cd "$(dirname "$0")" && pwd)
C="$SETUP_DIR/cluster.sh"

# Two concurrent runs corrupt each other (one's cleanup drops the other's data), so take a lock.
LOCK="$SETUP_DIR/.smoke.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  echo "Another smoke test seems to be running (remove $LOCK if it is stale)."; exit 2
fi
trap 'rmdir "$LOCK" 2>/dev/null' EXIT INT TERM
PASSES=0
FAILS=0
URLS="postgresql://root@roach1:26257?sslmode=disable postgresql://root@roach2:26257?sslmode=disable postgresql://root@roach3:26257?sslmode=disable"
URLS_12="postgresql://root@roach1:26257?sslmode=disable postgresql://root@roach2:26257?sslmode=disable"

say()  { printf '\n=== %s\n' "$*"; }
pass() { PASSES=$((PASSES + 1)); printf '[PASS] %s\n' "$*"; }
fail() { FAILS=$((FAILS + 1)); printf '[FAIL] %s\n' "$*"; }

sql() { # sql <node> <statement>: non-interactive SQL, bounded so it can't hang the test
  timeout 60 docker exec "roach$1" ./cockroach sql --insecure --host="roach$1:26257" \
    --format=csv -e "$2" </dev/null
}

node_live() { # node_live <n>: node status reports roach<n> as available and live
  out=$(timeout 30 docker exec roach1 ./cockroach node status --insecure \
          --host=roach1:26257 --format=csv </dev/null 2>/dev/null) || return 1
  printf '%s\n' "$out" | grep "roach$1:26257" | grep -q 'true,true$'
}

wait_until() { # wait_until <timeout_s> <command...>
  limit=$1; shift; waited=0
  until "$@" >/dev/null 2>&1; do
    waited=$((waited + 3)); [ "$waited" -ge "$limit" ] && return 1; sleep 3
  done
}

workload() { "$C" workload "$@" </dev/null; }

OUT="$SETUP_DIR/.smoke_out.log"   # *.log is git-ignored
run_step() { # run_step "<description>" <lines-to-show> <command...>: PASS/FAIL on the command's own exit code
  desc=$1; lines=$2; shift 2
  "$@" >"$OUT" 2>&1; rc=$?
  tail -n "$lines" "$OUT"
  if [ "$rc" -eq 0 ]; then pass "$desc"; else fail "$desc (exit $rc)"; fi
  return "$rc"
}

# ---------------------------------------------------------------------------
say "1. Bring up 3 nodes and run init"
if "$C" up 3; then
  FAILS_BEFORE=$FAILS
  for i in 1 2 3; do node_live "$i" || fail "roach$i is not live"; done
  [ "$FAILS" -eq "$FAILS_BEFORE" ] && pass "node status shows roach1-3 live"
else
  fail "cluster.sh up 3"
  echo "Cannot continue without a cluster."; exit 1
fi

# ---------------------------------------------------------------------------
say "2. Write on roach1, read back on roach3"
sql 1 "DROP DATABASE IF EXISTS smoke CASCADE; CREATE DATABASE smoke;
       CREATE TABLE smoke.t (id INT PRIMARY KEY, v STRING);
       INSERT INTO smoke.t SELECT g, 'row-' || g::STRING FROM generate_series(1, 100) g;" \
  && pass "create + insert 100 rows via roach1" || fail "create + insert via roach1"
got=$(sql 3 "SELECT count(*), sum(id) FROM smoke.t" | tail -1)
echo "roach3 read: count,sum = $got"
[ "$got" = "100,5050" ] && pass "roach3 reads all 100 rows" || fail "roach3 read (expected 100,5050)"

# ---------------------------------------------------------------------------
say "3. cockroach workload kv (init + 30s run)"
# shellcheck disable=SC2086
run_step "workload init kv" 1 workload init kv --drop $URLS
# shellcheck disable=SC2086
run_step "workload run kv 30s" 4 workload run kv --duration=30s --concurrency=8 --display-every=10s $URLS

# ---------------------------------------------------------------------------
say "4. TPC-C, 1 warehouse (init + 30s run)"
# shellcheck disable=SC2086
# INSERT loader: IMPORT (the default) exceeds the bulk-ingest memory budget at NODE_MEM=768m.
run_step "workload init tpcc --warehouses=1 (INSERT loader)" 2   workload init tpcc --warehouses=1 --drop --data-loader=INSERT $URLS
# shellcheck disable=SC2086
run_step "workload run tpcc 30s" 12 workload run tpcc --warehouses=1 --duration=30s --display-every=10s $URLS

# ---------------------------------------------------------------------------
say "5. Kill roach3 mid-workload"
# Right after init or a bulk load some ranges still have <3 replicas, and killing a node
# then can make them lose quorum. Failure tests must start from a fully replicated cluster.
run_step "cluster fully replicated before failure test" 1 "$C" wait-replicated 300
LOG="$SETUP_DIR/.smoke_kv.log"
# Workload talks to roach1/roach2 only, so killing roach3 tests the cluster, not the client.
# --tolerate-errors: transactions in flight on the killed node can return
# "result is ambiguous" (SQLSTATE 40003). That is correct CockroachDB behaviour, so we count
# those errors and require that throughput continues after the kill, not zero errors.
# shellcheck disable=SC2086
( workload run kv --duration=45s --concurrency=8 --display-every=5s --tolerate-errors $URLS_12 >"$LOG" 2>&1
  echo "exit=$?" >>"$LOG" ) &
WL_PID=$!
sleep 12
"$C" kill 3
sleep 5
sql 1 "INSERT INTO smoke.t VALUES (1001, 'during-outage')" >/dev/null \
  && pass "write via roach1 while roach3 is down" || fail "write while roach3 is down"
got=$(sql 2 "SELECT v FROM smoke.t WHERE id = 1001" | tail -1)
[ "$got" = "during-outage" ] && pass "read via roach2 while roach3 is down" || fail "read while roach3 is down"
wait "$WL_PID"
# Interval lines: "  <elapsed>s  <errors>  <ops/s inst>  <ops/s cum> ...". The kill happens at ~12s.
ivals=$(grep -E '^ +[0-9.]+s +[0-9]+ ' "$LOG")
printf '%s\n' "$ivals" | awk '$1+0 >= 10'
late_ops=$(printf '%s\n' "$ivals" | awk '$1+0 >= 20 && $3+0 > 0 { n++ } END { print n+0 }')
err_lines=$(grep -c 'ERROR' "$LOG" || true)
echo "workload ERROR log lines: $err_lines; 5s intervals with ops>0 after the kill: $late_ops"
if grep -q '^exit=0$' "$LOG" && [ "$late_ops" -gt 0 ]; then
  pass "kv workload kept running after roach3 was killed"
else
  fail "kv workload stalled or crashed after node kill (see setup/.smoke_kv.failed.log)"
  cp "$LOG" "$SETUP_DIR/.smoke_kv.failed.log"
fi
rm -f "$LOG"
"$C" start 3
if wait_until 120 node_live 3; then
  pass "roach3 rejoined (live in node status)"
else
  fail "roach3 did not rejoin within 120s"
fi
got=$(sql 3 "SELECT v FROM smoke.t WHERE id = 1001" | tail -1)
[ "$got" = "during-outage" ] && pass "roach3 serves the row written while it was down" \
  || fail "roach3 read after rejoin"

# ---------------------------------------------------------------------------
say "6. Stop 2 of 3 nodes: writes must not succeed (quorum lost)"
run_step "cluster fully replicated before quorum test" 1 "$C" wait-replicated 300
"$C" stop 2
"$C" stop 3
start=$(date +%s)
# statement_timeout ends the statement inside Cockroach. The outer timeout covers a hung connection.
if timeout 45 docker exec roach1 ./cockroach sql --insecure --host=roach1:26257 \
     -e "SET statement_timeout = '15s'; INSERT INTO smoke.t VALUES (2001, 'no-quorum')" \
     </dev/null >/dev/null 2>&1; then
  fail "write succeeded without quorum (unexpected)"
else
  pass "write without quorum hung/timed out after $(( $(date +%s) - start ))s, as expected"
fi
"$C" start 2
"$C" start 3
# Writes resume once quorum is back. Use an upsert so a write that lands late from the attempt above doesn't conflict.
if wait_until 180 sql 1 "SET statement_timeout = '10s'; UPSERT INTO smoke.t VALUES (2002, 'recovered')"; then
  pass "writes succeed again after restarting roach2 + roach3 ($(( $(date +%s) - start ))s since stop)"
else
  fail "cluster did not recover writes within 180s"
fi
for i in 2 3; do
  wait_until 120 node_live "$i" && pass "roach$i live again" || fail "roach$i not live after restart"
done

# Clean up test data so the next experiment starts from a known state.
sql 1 "DROP DATABASE IF EXISTS smoke CASCADE; DROP DATABASE IF EXISTS kv CASCADE; DROP DATABASE IF EXISTS tpcc CASCADE;" >/dev/null \
  || echo "(warning: could not drop smoke/kv/tpcc databases)"

# ---------------------------------------------------------------------------
say "7. Postgres baseline"
if "$C" baseline; then
  got=$(timeout 30 docker exec pg-baseline psql -U postgres -tAc "SELECT 1 + 1" </dev/null)
  [ "$got" = "2" ] && pass "Postgres baseline: SELECT 1 + 1 = 2" || fail "Postgres query returned '$got'"
  docker exec pg-baseline psql -U postgres -tAc "SHOW server_version" </dev/null
else
  fail "Postgres baseline did not start"
fi

# ---------------------------------------------------------------------------

rm -f "$OUT"
say "Container states"
for i in 1 2 3; do
  docker inspect -f "roach$i: {{.State.Status}} exit={{.State.ExitCode}} oom_killed={{.State.OOMKilled}} restarts={{.RestartCount}}" "roach$i" 2>&1
done
docker stats --no-stream --format '{{.Name}}: {{.MemUsage}}' roach1 roach2 roach3 2>/dev/null

if [ "${KEEP_UP:-0}" != 1 ]; then
  say "Tearing down (volumes kept)"
  "$C" down >/dev/null 2>&1
fi

say "SUMMARY: $PASSES passed, $FAILS failed"
[ "$FAILS" -eq 0 ]
