# experiments/failure/

Node-failure resilience experiment (report §4.5). Owner: Member 5. Results go to `results/failure/`.

## What it measures

A steady `cockroach workload run kv --read-percent=50 --concurrency=16` runs against the
cluster (same workload as the scalability experiment). At t=60 s a node fails. The script records
per-second throughput, latency and errors, polls under-replicated and unavailable ranges every
~5 s, and logs the exact time of each injected event.

The workload connects only to nodes that are **not** failed, the way an application behind
a load balancer would. That way the results measure the cluster's recovery, not client
reconnects.

| Scenario | Failure | Duration |
|---|---|---|
| `crash-restart` | `docker kill` (SIGKILL) the last node at 60 s, restart it at 120 s | 240 s |
| `stop-restart` | `docker stop` (SIGTERM: the node drains first) at 60 s, restart at 120 s | 240 s |
| `crash-dead` | kill the last node at 60 s and leave it down. `server.time_until_store_dead` is lowered to `1m15s` (its minimum) so the cluster re-replicates its ranges. The setting is reset after the run | 360 s |
| `quorum-loss` | kill the last **two** nodes at 60 s, restart both at 120 s | 240 s |

## Running

Prerequisites: the cluster from `setup/` running at the size you pass with `--nodes`, plus Python 3.8+.
`run_failure.py` uses only the standard library. Plotting needs matplotlib (`requirements.txt`).

```bash
cd setup && ./cluster.sh up 3 && cd ..
python experiments/failure/run_failure.py --scenario crash-restart --nodes 3 --rep 1
```

Each run waits for full replication first, creates the `kv` table once (pre-split into 32
ranges), and restarts any node that is still down at the end. It also waits for the cluster to
be fully replicated again before it exits, so you can start the next run right away.

Suggested matrix (3 reps each, ~5-8 min per run):

| Nodes | Scenarios |
|---|---|
| 3 | `crash-restart`, `stop-restart`, `crash-dead`, `quorum-loss` |
| 5 | `crash-restart`, `stop-restart`, `crash-dead`, `quorum-loss` |

`crash-dead` on 3 nodes is expected never to re-replicate: with replication factor 3 there's
no spare node to hold the third copy. On 5 nodes it should.

Reset (`./cluster.sh reset`) before switching from 5 nodes down to 3.

## Output

- `results/failure/failure_results.csv`: summary metrics, one row per metric (schema in `CONTRIBUTING.md`).
- `results/failure/raw/<run_id>/`: `timeseries.csv`, `ranges.csv`, `events.csv`, `meta.json`, `workload.log`.
- `python experiments/failure/analyze_failure.py --plot`: reprints the metrics and saves
  throughput-over-time plots (with failure events marked) to `results/failure/plots/`.

| Metric | Meaning |
|---|---|
| `baseline_qps`, `baseline_p99_latency` | Before the failure (15 s to 60 s) |
| `min_qps_after_failure`, `max_p99_latency_after_failure` | Worst 1-s values in the 60 s after the failure |
| `zero_throughput_seconds` | Seconds with no completed operations |
| `throughput_recovery_time` | Failure to 5-s mean throughput back at 90% of baseline |
| `throughput_recovery_after_restart` | Same, measured from the restart |
| `errors_after_failure`, `ambiguous_errors` | Workload errors. 40003 = in-flight commit outcome unknown |
| `peak_underreplicated_ranges`, `peak_unavailable_ranges` | Range health after the failure |
| `time_to_fully_replicated` | Restart to 0 under-replicated / unavailable ranges |
| `time_to_rereplicate` (`crash-dead`) | Kill until under-replicated ranges reach their floor with the node still dead |
| `rereplication_start` (`crash-dead`) | Kill until under-replicated ranges start falling for good (includes the `time_until_store_dead` wait) |
| `ranges_rereplicated`, `ranges_still_underreplicated` (`crash-dead`) | Peak minus floor, and the floor itself |

**Why the floor isn't 0 on 5 nodes:** the system ranges (meta, liveness, system) default to 5
replicas. With one of 5 nodes dead, only 4 nodes are left to hold them, so they stay
under-replicated (86 ranges in our runs) until the node returns. The user data (replication
factor 3) does re-replicate. On 3 nodes nothing can be re-replicated, so the count never falls.

If a metric definition changes, regenerate the summary from the raw runs with
`python experiments/failure/analyze_failure.py --rebuild-csv`.
