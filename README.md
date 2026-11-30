# CockroachDB: Architectural Analysis and Case Study

CS4411 Databases II, Western University. An architectural analysis of CockroachDB (SQL, distribution, replication, transaction and storage layers) with a hands-on case study: multi-node Docker clusters (3/5/7 nodes) and one experiment per layer.

The written report is in Overleaf and is **not** stored in this repo.

## Team

| Member | Name | GitHub | Architecture topic / feature | Experiment |
|---|---|---|---|---|
| 1 | `<name>` | `<github-username>` | SQL layer, query processing; case study setup (Docker cluster); later: data pipeline and report integration | Setup + pipeline |
| 2 | `<name>` | `<github-username>` | Distribution layer; data storage and sharding | Scalability |
| 3 | `<name>` | `<github-username>` | Replication layer; replication | Replication |
| 4 | `<name>` | `<github-username>` | Transaction layer; transaction processing | Transaction behaviour |
| 5 | `<name>` | `<github-username>` | Storage layer (Pebble); failure recovery | Node-failure resilience |

## CockroachDB version

**CockroachDB `v26.4.1`** (`cockroachdb/cockroach:v26.4.1`), pinned in [setup/.env.example](setup/.env.example). It is the latest patch of v26.4, a Regular (not Innovation) release that went GA on 2026-10-26. Postgres baseline: **`postgres:18.7`**. Don't change these mid-project: every result must come from the same version. See [Version pin](#version-pin).

## Folder overview

| Folder | Purpose | Owner |
|---|---|---|
| `setup/` | Docker Compose and init scripts | Member 1 |
| `experiments/scalability/` | Scalability experiment | Member 2 |
| `experiments/replication/` | Replication experiment | Member 3 |
| `experiments/transactions/` | Transaction behaviour experiment | Member 4 |
| `experiments/failure/` | Node-failure resilience experiment | Member 5 |
| `analysis/` | Shared plotting/data code | Member 1 |
| `results/` | Small CSV outputs, one subfolder per experiment | All |
| `docs/` | Notes, diagrams, architecture write-ups, [TASKS.md](docs/TASKS.md) | All |

## Getting started

Prerequisites: Docker + Docker Compose, Python 3, git.

```bash
python -m venv .venv
# activate: .venv\Scripts\activate (Windows) | source .venv/bin/activate (macOS/Linux)
pip install -r requirements.txt
```

Then set up the cluster as described in [Setup](#setup).

See [CONTRIBUTING.md](CONTRIBUTING.md) for workflow and the results CSV schema.

## Setup

Everything lives in [setup/](setup/): one compose file, one management script, and one smoke test.

### Prerequisites

- **Docker Desktop** (or Docker Engine) with **Docker Compose v2**. Tested with Docker 29.9.2 and Compose v5.6.1.
- **A POSIX shell.** On macOS and Linux, use the normal terminal. On **Windows**, use **Git Bash** (comes with Git for Windows) or WSL. The scripts don't run in PowerShell or cmd. For the interactive `sql` shell, use a ConPTY terminal (the VS Code terminal or Windows Terminal). If mintty says "the input device is not a TTY", prefix the command with `winpty`.
- **Enough RAM for Docker:** N × `NODE_MEM` (1 GiB) plus ~2 GiB headroom. That is ~5 GiB for 3 nodes, ~7 GiB for 5, and **~9+ GiB for 7**. Check with `docker info --format "{{.MemTotal}}"`. On Windows, Docker Desktop gets only ~50% of host RAM by default. To raise it, put `[wsl2]` / `memory=11GB` in `%UserProfile%\.wslconfig`, quit Docker Desktop, run `wsl --shutdown`, and restart Docker Desktop. `cluster.sh up` warns if the nodes won't fit.

### Quickstart

```bash
cd setup
./cluster.sh up 3            # first run copies .env.example -> .env, starts roach1-3, runs `cockroach init`
./cluster.sh status          # containers + `cockroach node status`
./cluster.sh sql 1           # SQL shell on roach1 (or: ./cluster.sh sql 2 -e "SHOW DATABASES")
./cluster.sh workload init kv postgresql://root@roach1:26257?sslmode=disable
./cluster.sh workload run kv --duration=60s postgresql://root@roach1:26257?sslmode=disable
./cluster.sh down            # stop + remove containers; data is kept
./smoke_test.sh              # full end-to-end check, ~8-10 min, prints PASS/FAIL per step
```

| Command | What it does |
|---|---|
| `up <3\|5\|7>` | Start N nodes. Nodes 4-5 are compose profile `n5`, 6-7 are `n7`. Runs the one-time `cockroach init` and waits for SQL on every node. Going 3→5→7 is safe. |
| `down` | Stop and remove all containers. Volumes are kept. |
| `reset [-y]` | `down` and **delete all data volumes** (asks for confirmation). |
| `status` | Container list + `cockroach node status`. |
| `wait-replicated [s]` | Block until no range is under-replicated or unavailable. |
| `sql <n> [args]` | `cockroach sql` on node n. |
| `kill <n>` / `stop <n>` / `start <n>` | `docker kill` (SIGKILL crash) / graceful `docker stop` / restart. |
| `workload <args>` | `cockroach workload …` in a throwaway client container on the cluster network. It has no resource limits and doesn't share a node's quota. |
| `baseline` / `psql` | Start the Postgres baseline / open `psql` in it. |

Workload connection URLs use the Docker network names: `postgresql://root@roachN:26257?sslmode=disable`. Pass several URLs to spread the load across nodes.

**Things the smoke test taught us (read these before writing experiments):**

- **Run `./cluster.sh wait-replicated` before killing or stopping nodes.** Right after `init` or a bulk load, some ranges still have fewer than 3 replicas. Killing a node then makes those ranges lose quorum, so reads hang until they time out.
- **Load TPC-C with `--data-loader=INSERT`.** At 1 GiB per node, the default IMPORT loader exceeds the bulk-ingest memory budget and fails.
- **Expect a few `result is ambiguous` (SQLSTATE 40003) errors when a node is killed mid-workload.** That is correct behavior for transactions in flight on the crashed node, and `cockroach workload` exits non-zero unless you pass `--tolerate-errors`. Count these errors as a result. They are not a setup bug.
- **Node IDs don't match container numbers.** For example, n2 can be `roach3`. Map them with `./cluster.sh status`.
- In v26, `crdb_internal` and `system` are restricted by default. Use `SHOW …` statements and `cockroach node status --ranges` instead.

### Ports

All host ports bind to **127.0.0.1 only**. Inter-node traffic stays on the Docker network `cs4411_roachnet`.

| Container | SQL (host) | DB Console (host) |
|---|---|---|
| roach1 | 26257 | http://localhost:8080 |
| roach2 | 26258 | http://localhost:8081 |
| roach3 | 26259 | http://localhost:8082 |
| roach4 (`n5`) | 26260 | http://localhost:8083 |
| roach5 (`n5`) | 26261 | http://localhost:8084 |
| roach6 (`n7`) | 26262 | http://localhost:8085 |
| roach7 (`n7`) | 26263 | http://localhost:8086 |
| pg-baseline (`baseline`) | `PG_HOST_PORT`, default 5432 | n/a |

If something on your machine already uses 5432 (e.g. a locally installed PostgreSQL), set `PG_HOST_PORT=5433` in `setup/.env`.

### Resource limits (part of the experimental setup)

Set in `setup/.env`, and the same for every Cockroach node and for the Postgres baseline:

| Setting | Default | Notes |
|---|---|---|
| `NODE_CPUS` | `2` | 7 × 2 = 14 of 16 CPUs, leaving room for the workload client. |
| `NODE_MEM` | `1g` | Hard limit with no swap. 768m got nodes OOM-killed during the smoke test (peak ~704 MiB), so 1g is the minimum. |
| Cockroach flags | `--cache=.25 --max-sql-memory=.25` | ~256 MiB each per node (Cockroach defaults). Set in `docker-compose.yml`. |

**Use the same values for all 3/5/7-node runs and record them with your results.** If you change them, everyone must rerun.

**Tested configuration (2026-11-29).** Host: Windows 11, 16 CPUs, 14.7 GiB RAM. Docker VM: 16 CPUs, 10.7 GiB (`memory=11GB` in `.wslconfig`).

| Check | Result |
|---|---|
| `smoke_test.sh` (3 nodes, fresh cluster) | 19/19 PASS |
| `up 5` → `wait-replicated` | 5 nodes live, 0 under-replicated ranges |
| `up 7` → `wait-replicated` | 7 nodes live, 0 under-replicated ranges |
| `workload run kv`, 60s, concurrency 14, all 7 nodes | 0 errors, ~254 ops/s, p99 201 ms |
| Memory per node after the 7-node run | 443–647 MiB of 1 GiB, no OOM kills |

With Docker's default 7.1 GiB on this host, 7 × 1 GiB doesn't fit, and 768 MiB nodes were OOM-killed.

These numbers only show that the environment works. They are **not** benchmark results.

### Reset

```bash
./cluster.sh reset       # asks you to type "yes"; deletes all Cockroach + Postgres volumes
./cluster.sh up 3        # fresh cluster, init runs again
```

Reset before every experiment that changes cluster size *downward*. Bringing up 3 nodes on 5- or 7-node data leaves dead nodes that still hold replicas, and `up` warns about this.

### Version pin

- `COCKROACH_VERSION=v26.4.1`: the latest Regular GA patch as of 2026-11-29. v26.3 is an optional Innovation release with a shorter support window. v26.2.12 (LTS) was the more conservative alternative.
- `POSTGRES_VERSION=18.7`: the latest patch of the mature 18.x line. 19.0 was a few days old at the time.
- Never use `latest` or alpha/beta/rc tags.

### Caveats

- **Single-machine simulation.** All nodes share one host's CPU, disk, memory and network stack. "Scalability" results here show how CockroachDB behaves as nodes are added *on a fixed machine*, not real horizontal scaling. Adding nodes adds coordination overhead without adding hardware. State this in the report.
- **Insecure mode.** The cluster runs with `--insecure`: no TLS, no authentication, and `root` with no password. That is fine for local experiments only, which is why ports bind to 127.0.0.1. Never expose it.
- **Licensing and telemetry.** We run with **no license key**. Per Cockroach Labs' licensing FAQ (checked 2026-11-29), a multi-node cluster without a key starts normally and has a **7-day grace period after `cockroach init`**. After that it is **throttled to 5 concurrent SQL transactions**, which would wreck benchmark numbers. `./cluster.sh reset` + `up` starts a new cluster and a new grace period, so reset before a measurement campaign if the cluster is older than a few days. The free tiers (Enterprise Free and Trial) **require telemetry to be sent to Cockroach Labs**, and diagnostics reporting may be on by default. We haven't applied or requested any license key.
