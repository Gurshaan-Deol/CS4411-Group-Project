# setup/

Docker Compose files and init scripts for the CockroachDB cluster (3/5/7 nodes). Owner: Member 1.

| File | Purpose |
|---|---|
| `docker-compose.yml` | 7 Cockroach nodes (`roach1-3` always, `roach4-5` profile `n5`, `roach6-7` profile `n7`) and a Postgres baseline (profile `baseline`) |
| `.env.example` | Pinned versions, per-node CPU/memory limits, and the Postgres password. Copied to `.env` (git-ignored) on first run |
| `cluster.sh` | `up`, `down`, `reset`, `status`, `wait-replicated`, `sql`, `kill`, `stop`, `start`, `workload`, `baseline`, `psql` |
| `smoke_test.sh` | End-to-end check with PASS/FAIL per step |

Full instructions: [Setup in the main README](../README.md#setup).
