# experiments/replication/

Replication experiment (report §4.3). Owner: Member 3. Results go to `results/replication/`
in the team CSV schema (`CONTRIBUTING.md`).

Everything runs on the **3-node** cluster, so it fits on a laptop with ~5 GiB for Docker.

## What it measures

| Part | Question | How |
|---|---|---|
| `rf` | What does replication cost? | Same `kv` workload as the scalability experiment (16 connections over all nodes), run with replication factor **1** (no replication, baseline) and **3** (default). Mixes: 95%, 50% and 0% reads. Each RF starts from a fresh `kv` table (32 ranges). Writes need a Raft majority, reads only the leaseholder, so RF should hurt writes more than reads. |
| `consistency` | Are reads always up to date? What do follower reads give up? | A 1-row table. 200 times: update the row through the leaseholder's node, then immediately read it through another node with (a) a normal read, (b) a follower read `AS OF SYSTEM TIME follower_read_timestamp()`, (c) a bounded-staleness read `with_max_staleness('10s')`. Counts stale reads. Then measures read latency from the leaseholder's node vs another node, and checks with `EXPLAIN ANALYZE` that a follower read was used. |
| `uprep` | How fast does CockroachDB add replicas? | Loads a table of 64 MiB and 256 MiB (1 KiB rows, 16 ranges) at RF=1, raises it to RF=3 and times how long until every range has 3 replicas (copied with Raft snapshots). A configuration change, not a failure, so it doesn't overlap with the failure experiment's re-replication. |

## Running

```bash
cd setup
./cluster.sh reset -y        # fresh cluster (also restarts the 7-day license grace period)
./cluster.sh up 3
./cluster.sh wait-replicated
cd ..
pip install -r requirements.txt

python experiments/replication/exp_replication.py all --nodes 3     # about 1 hour
python experiments/replication/plot_replication.py
```

Run one part at a time with `consistency`, `uprep` or `rf` instead of `all`.
For a quick test: `python experiments/replication/exp_replication.py rf --reps 1 --duration 20s --ramp 5s`
(delete `results/replication/*.csv` afterwards so test runs don't mix with real ones).

Approximate times: `consistency` ~1 min, `uprep` ~15 min, `rf` ~45 min (2 RFs x 3 mixes x 3 repeats x 2.5 min).

On a 5-node cluster you can also try RF 5 and up-replication 3 -> 5, with a separate results
folder: `rf --nodes 5 --rfs 1 3 5 --out results/replication/n5` and
`uprep --nodes 5 --from-rf 3 --to-rf 5 --out results/replication/n5`, then
`plot_replication.py --results results/replication/n5`. Step-by-step instructions:
[RUN_5_NODE_REPLICATION.md](RUN_5_NODE_REPLICATION.md).

Record `NODE_CPUS`, `NODE_MEM`, `COCKROACH_VERSION` (from `setup/.env`) and your machine with the results.

## Output

- `results/replication/rf.csv`: `qps`, `avg/p50/p95/p99/max_latency`, `errors`, plus `read_*` and
  `write_*` versions; `notes` holds `rf=` and `rep=`.
- `results/replication/consistency.csv`: `stale_strong_reads`, `stale_follower_reads`,
  `stale_bounded_reads` (out of `iterations`), `follower_read_staleness` (s), `follower_read_used`,
  and `{strong,follower}_read_{p50,p99,avg}_latency_{leaseholder,non_leaseholder}`.
- `results/replication/uprep.csv`: `data_size`, `ranges`, `uprep_time`, `first_range_done`, `copy_rate`.
- `results/replication/raw/`: workload logs and per-run up-replication timelines (git-ignored logs).
- `results/replication/plots/`: `replication_rf_qps`, `replication_rf_latency`, `replication_uprep` (.pdf/.png).

## Expected results

- `rf`: write throughput lower and write latency higher at RF=3 than RF=1; reads much less affected.
  All nodes share one machine, so RF=3 also costs extra CPU and disk for the copies.
- `consistency`: 0 stale normal reads. Follower reads stale after almost every write (they read
  data ~4 s old). On one machine the latency gain of follower reads is small, because there is no
  real network distance between nodes.
- `uprep`: time grows with table size.
