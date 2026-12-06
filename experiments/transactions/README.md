# experiments/transactions/


## What it measures

The script has three parts. Run one with `contention`, `writeskew` or `mvcc`, or all of them with `all`.

| Part | What it does | What it shows |
|---|---|---|
| `contention` | 16 threads move money between accounts for 30 s. The accounts are picked from a "hot set" of 1000, 100, 20, 5 or 2 accounts. Fewer accounts means more conflicts. | Commits/s, retries per commit (SQLSTATE 40001), p50/p99 latency, and whether the total balance is unchanged (atomicity and isolation) |
| `writeskew` | The classic on-call doctors anomaly: two interleaved transactions each take one of two doctors off call. Run under SERIALIZABLE and under READ COMMITTED. | SERIALIZABLE aborts one transaction with 40001. READ COMMITTED lets both commit, so the anomaly happens. |
| `mvcc` | A historical read with `AS OF SYSTEM TIME`, then three reads while a writer holds an uncommitted change on key 1: a different key, key 1 at an earlier timestamp, and key 1 now. | Old versions stay readable. Readers of other keys or older versions are not blocked; a current read of the locked key waits (timeout after 1.5 s). |

Each part is repeated 3 times (`--runs 3`). The table is rebuilt before every measurement.

| Setting | Value |
|---|---|
| Nodes | 3 |
| CockroachDB | v26.4.1 |
| Per node | 2 CPUs, 1 GB memory (`NODE_CPUS`, `NODE_MEM` in `setup/.env`) |
| Accounts | 1000, split into ranges every 100 IDs |
| Client threads | 16, spread evenly over the nodes |
| Duration | 30 s per contention measurement |

All nodes and the Python client share one machine, so absolute numbers are lower than on a real multi-machine cluster. The trends between hot-set sizes are what matter.

## Running it

Run everything from Git Bash in the repo root.


1. Install the Python packages (once):
   ```bash
   pip install -r requirements.txt
   ```
2. Start a clean 3-node cluster. Docker Desktop must be running.
   ```bash
   cd setup && ./cluster.sh reset -y && ./cluster.sh up 3 && ./cluster.sh wait-replicated && cd ..
   ```
3. Quick test (about 1–2 minutes). It writes to a temporary folder so it doesn't touch the real results:
   ```bash
   python -u experiments/transactions/exp_transactions.py all --seconds 5 --runs 1 --out /tmp/txn_test
   ```
   Check that every contention line has `total_balance_ok: True` and `errors: 0`, serializable
   write skew shows `t2: 'aborted 40001'`, and read committed shows both committed.
4. Real run (about 10–12 minutes). Results are **appended**, so delete old CSVs first:
   ```bash
   python -u experiments/transactions/exp_transactions.py all 2>&1 | tee results/transactions/run.log
   ```
5. Make the plots:
   ```bash
   python experiments/transactions/plot_transactions.py
   ```
6. Shut the cluster down:
   ```bash
   cd setup && ./cluster.sh down && cd ..
   ```

Options: `--nodes N` (default 3), `--seconds S` (default 30), `--threads T` (default 16),
`--runs R` (default 3), `--isolation serializable` (skip the READ COMMITTED write-skew runs),
`--out DIR` (default `results/transactions/`).

## Output

| File | Contents |
|---|---|
| `results/transactions/contention.csv` | Per run and hot-set size: `commits_per_s`, `retries_per_commit`, `retries_total`, `errors_total`, `p50_latency`, `p99_latency`, `balance_preserved` |
| `results/transactions/writeskew.csv` | Per run and isolation level: `doctors_on_call_after`, `anomaly_occurred`, `aborted_40001`. `notes` says which isolation level actually ran. |
| `results/transactions/mvcc.csv` | Per run: historical and current values, latency of each read, and whether the current read of the locked key was blocked |
| `results/transactions/plots/` | `txn_throughput`, `txn_retries`, `txn_p99` (.pdf and .png): mean over runs, error bars are one standard deviation. p99 uses a log scale. |

## Results summary

Contention, mean of 3 runs (± one standard deviation where it matters):

| Hot accounts | Commits/s | Retries per commit | p50 (ms) | p99 (ms) |
|---|---|---|---|---|
| 1000 | 216.1 ± 2.6 | 0.006 | 68.1 | 187.9 |
| 100 | 260.4 ± 8.6 | 0.065 | 52.2 | 202.8 |
| 20 | 144.7 ± 15.9 | 0.463 | 66.4 | 622.2 |
| 5 | 37.8 ± 2.6 | 2.169 | 190.6 | 3,113.0 |
| 2 | 3.8 ± 0.4 | 8.236 | 2,023.4 | 23,110.6 |

- The total balance was preserved and no errors occurred in all 15 contention runs.
- Write skew: all 3 SERIALIZABLE runs aborted the second transaction with 40001 (1 doctor left
  on call). All 3 READ COMMITTED runs committed both (0 left on call).
- MVCC: all 3 runs read the old value (100) at the earlier timestamp and the new value (200)
  now. While the writer was open, the other-key read and the historical read of the locked key
  took about 2–7 ms. The current read of the locked key was blocked until the 1.5 s timeout.
