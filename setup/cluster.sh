#!/bin/sh
# cluster.sh: manage the local CockroachDB case-study cluster (CS4411).
# POSIX sh. On Windows run it from Git Bash or WSL, not PowerShell/cmd.
#
#   ./cluster.sh up <3|5|7>     start N nodes (and run `cockroach init` once)
#   ./cluster.sh down           stop and remove containers (data volumes are kept)
#   ./cluster.sh reset [-y]     down + DELETE all data volumes (asks to confirm)
#   ./cluster.sh status         containers + `cockroach node status`
#   ./cluster.sh wait-replicated [s]  block until no range is under-replicated (do this before failure tests)
#   ./cluster.sh sql <n> [args] SQL shell on node n (extra args go to `cockroach sql`, e.g. -e "SELECT 1")
#   ./cluster.sh kill <n>       docker kill (SIGKILL, simulated crash)
#   ./cluster.sh stop <n>       docker stop (SIGTERM, graceful shutdown)
#   ./cluster.sh start <n>      start a stopped/killed node again
#   ./cluster.sh workload <args>  run `cockroach workload <args>` in a throwaway client container
#   ./cluster.sh baseline       start the Postgres baseline
#   ./cluster.sh psql [args]    psql shell on the Postgres baseline
set -eu

# Git Bash would otherwise rewrite /unix/paths in arguments to docker.
MSYS_NO_PATHCONV=1
export MSYS_NO_PATHCONV

SETUP_DIR=$(cd "$(dirname "$0")" && pwd)
ENV_FILE="$SETUP_DIR/.env"
NETWORK=cs4411_roachnet

if [ ! -f "$ENV_FILE" ]; then
  cp "$SETUP_DIR/.env.example" "$ENV_FILE"
  echo "Created setup/.env from .env.example. Change POSTGRES_PASSWORD in it." >&2
fi
# shellcheck disable=SC1090
. "$ENV_FILE"

ALL_PROFILES="--profile n5 --profile n7 --profile baseline"

# Run compose from setup/ with relative paths. Absolute POSIX paths break on Windows
# (docker.exe can't read them while MSYS_NO_PATHCONV is set).
dc() { (cd "$SETUP_DIR" && docker compose -f docker-compose.yml --env-file .env "$@"); }
die() { echo "error: $*" >&2; exit 1; }

check_node() {
  case "${1:-}" in
    1|2|3|4|5|6|7) ;;
    *) die "node must be 1-7 (got '${1:-}')" ;;
  esac
}

is_running() { [ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null || echo false)" = true ]; }

# Use a TTY only when we actually have one (so scripts can pipe/capture output).
tty_flags() { if [ -t 0 ] && [ -t 1 ]; then echo "-it"; else echo "-i"; fi; }

first_running_node() {
  for i in 1 2 3 4 5 6 7; do
    if is_running "roach$i"; then echo "$i"; return 0; fi
  done
  return 1
}

wait_sql() { # wait_sql <n> [timeout_s]: wait until node n answers SQL
  # POSIX sh has no local variables: use names that won't clobber the caller's.
  _ws_n=$1; _ws_t=${2:-120}; _ws_w=0
  until docker exec "roach$_ws_n" ./cockroach sql --insecure --host="roach$_ws_n:26257" \
        -e "SELECT 1" >/dev/null 2>&1; do
    _ws_w=$((_ws_w + 2))
    [ "$_ws_w" -ge "$_ws_t" ] && return 1
    sleep 2
  done
}

mem_bytes() { # "768m" / "1g" / "1536M" -> bytes
  case "$1" in
    *[gG]) echo $(( ${1%?} * 1024 * 1024 * 1024 )) ;;
    *[mM]) echo $(( ${1%?} * 1024 * 1024 )) ;;
    *) echo "$1" ;;
  esac
}

check_memory_fit() { # warn if N x NODE_MEM is more than 80% of Docker's memory
  total=$(docker info --format '{{.MemTotal}}' 2>/dev/null || echo 0)
  [ "$total" -gt 0 ] 2>/dev/null || return 0
  need=$(( $1 * $(mem_bytes "$NODE_MEM") ))
  if [ $(( need * 100 )) -gt $(( total * 80 )) ]; then
    echo "warning: $1 nodes x NODE_MEM=$NODE_MEM = $(( need / 1048576 )) MiB, but Docker only has" >&2
    echo "         $(( total / 1048576 )) MiB. Nodes may be OOM-killed. Raise Docker's memory or lower NODE_MEM." >&2
  fi
}

cmd_up() {
  n=${1:-}
  case "$n" in
    3) profiles="" ;;
    5) profiles="--profile n5" ;;
    7) profiles="--profile n5 --profile n7" ;;
    *) die "usage: $0 up <3|5|7>" ;;
  esac
  check_memory_fit "$n"
  # Shrinking a cluster by just not starting nodes leaves ranges whose replicas sit on
  # "dead" nodes, and some can lose quorum. Warn if larger-cluster data exists.
  for i in 4 5 6 7; do
    if [ "$i" -gt "$n" ] && docker volume inspect "cs4411_roach$i-data" >/dev/null 2>&1; then
      echo "warning: data for roach$i exists but you asked for $n nodes." >&2
      echo "         That node will show as dead. To shrink the cluster cleanly, run: $0 reset" >&2
      break
    fi
  done
  # shellcheck disable=SC2086
  dc $profiles up -d
  cmd_init
  echo "Waiting for SQL on all $n nodes..."
  i=1
  while [ "$i" -le "$n" ]; do
    wait_sql "$i" 120 || die "roach$i did not become ready (see: docker logs roach$i)"
    i=$((i + 1))
  done
  echo "Cluster up: $n nodes. DB Console: http://localhost:8080"
}

cmd_init() {
  # The first start after a reset needs a one-time `cockroach init`. On later starts
  # it reports "already been initialized", which is fine.
  tries=0
  while :; do
    if out=$(docker exec roach1 ./cockroach init --insecure --host=roach1:26257 2>&1); then
      echo "cockroach init: cluster initialized"; return 0
    fi
    case "$out" in
      *"already been initialized"*) echo "cockroach init: already initialized"; return 0 ;;
    esac
    tries=$((tries + 1))
    [ "$tries" -ge 30 ] && die "cockroach init failed: $out"
    sleep 2
  done
}

cmd_wait_replicated() {
  # Wait until no range is under-replicated or unavailable. Run this before any failure
  # experiment: right after init or a bulk load, some ranges still have fewer than
  # 3 replicas, and killing a node then can cost them quorum.
  limit=${1:-300}; waited=0
  n=$(first_running_node) || die "no running nodes"
  while :; do
    counts=$(docker exec "roach$n" ./cockroach node status --ranges --insecure \
               --host="roach$n:26257" --format=csv 2>/dev/null | awk -F, '
      NR == 1 { for (i = 1; i <= NF; i++) { if ($i == "ranges_underreplicated") u = i; if ($i == "ranges_unavailable") a = i }; next }
      NF > 1 && u && a { us += $u; as += $a; ok = 1 }
      END { if (ok) print us + 0, as + 0 }') || counts=""
    if [ -n "$counts" ]; then
      set -- $counts
      if [ "$1" -eq 0 ] && [ "$2" -eq 0 ]; then
        echo "fully replicated (0 under-replicated, 0 unavailable ranges)"; return 0
      fi
      echo "waiting: $1 under-replicated, $2 unavailable ranges (${waited}s)"
    fi
    [ "$waited" -ge "$limit" ] && die "still not fully replicated after ${limit}s"
    sleep 5; waited=$((waited + 5))
  done
}

cmd_down() {
  # shellcheck disable=SC2086
  dc $ALL_PROFILES down --remove-orphans
}

cmd_reset() {
  if [ "${1:-}" != "-y" ]; then
    printf 'This DELETES all CockroachDB and Postgres data volumes. Type "yes" to continue: '
    read -r answer || answer=""
    [ "$answer" = yes ] || { echo "Aborted."; exit 1; }
  fi
  # shellcheck disable=SC2086
  dc $ALL_PROFILES down -v --remove-orphans
  echo "Volumes removed. Next 'up' starts a fresh cluster."
}

cmd_status() {
  # shellcheck disable=SC2086
  dc $ALL_PROFILES ps -a
  echo
  if n=$(first_running_node); then
    docker exec "roach$n" ./cockroach node status --insecure --host="roach$n:26257" || true
  else
    echo "No CockroachDB nodes running."
  fi
}

cmd_sql() {
  check_node "${1:-}"; n=$1; shift
  # shellcheck disable=SC2046
  exec docker exec $(tty_flags) "roach$n" ./cockroach sql --insecure --host="roach$n:26257" "$@"
}

cmd_kill()  { check_node "${1:-}"; docker kill "roach$1" >/dev/null && echo "killed roach$1"; }
cmd_stop()  { check_node "${1:-}"; docker stop -t 60 "roach$1" >/dev/null && echo "stopped roach$1"; }
cmd_start() {
  check_node "${1:-}"
  docker start "roach$1" >/dev/null || die "could not start roach$1 (was it ever created with 'up'?)"
  echo "started roach$1"
}

cmd_workload() {
  # The client runs in its own container on the cluster network, so it does not use
  # a node's CPU/memory quota. It has no resource limits.
  # shellcheck disable=SC2046
  exec docker run --rm $(tty_flags) --network "$NETWORK" \
    "cockroachdb/cockroach:$COCKROACH_VERSION" workload "$@"
}

cmd_baseline() {
  dc --profile baseline up -d postgres
  waited=0
  until docker exec pg-baseline pg_isready -U postgres >/dev/null 2>&1; do
    waited=$((waited + 2)); [ "$waited" -ge 60 ] && die "Postgres did not become ready"
    sleep 2
  done
  echo "Postgres baseline up on localhost:${PG_HOST_PORT:-5432} (user postgres, password in setup/.env)"
}

cmd_psql() {
  # shellcheck disable=SC2046
  exec docker exec $(tty_flags) pg-baseline psql -U postgres "$@"
}

usage() { sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

sub=${1:-}
[ $# -gt 0 ] && shift
case "$sub" in
  up)       cmd_up "$@" ;;
  init)     cmd_init ;;
  down)     cmd_down ;;
  reset)    cmd_reset "$@" ;;
  status)   cmd_status ;;
  wait-replicated) cmd_wait_replicated "$@" ;;
  sql)      cmd_sql "$@" ;;
  kill)     cmd_kill "$@" ;;
  stop)     cmd_stop "$@" ;;
  start)    cmd_start "$@" ;;
  workload) cmd_workload "$@" ;;
  baseline) cmd_baseline ;;
  psql)     cmd_psql "$@" ;;
  -h|--help|help|"") usage 0 ;;
  *) echo "unknown command: $sub" >&2; usage 1 ;;
esac
