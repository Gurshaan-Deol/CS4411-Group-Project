# experiments/scalability/

## What it measures

How CockroachDB's throughput and latency change as the cluster grows from 3 to 5 to 7 nodes.
Only the cluster size changes between runs. The workload, settings, machine and CockroachDB
version stay the same.

| Setting | Value |
|---|---|
| Workload | built-in `cockroach workload run kv` |
| Read/write mixes | `--read-percent=95` (read-mostly, YCSB workload B) and `--read-percent=50` (update-heavy, YCSB workload A) |
| Run length | `--ramp=30s` warm-up (not measured), then `--duration=3m` measured |
| Concurrency | `--concurrency=16`, with connections spread across **all** nodes |
| Cluster sizes | 3, 5, 7 nodes, each started **fresh** (reset, then up, init, and wait until fully replicated) |
| Repeats | 3 per (cluster size, mix), so 18 runs in total |
| Node limits | the group defaults: `NODE_CPUS=2`, `NODE_MEM=1g` (unchanged `setup/.env`) |
| Metrics | throughput (ops/s) and p50 / p95 / p99 / avg / max latency, overall and for reads and writes separately |

### Machine used for the reported results

All nodes ran as containers on **one laptop**: Intel Core i7-8565U (4 cores / 8 threads),
16 GB RAM, Windows 11, Docker Desktop (WSL 2) with `memory=11GB` in `.wslconfig`
(`docker info` reports about 10.7 GiB), CockroachDB `v26.4.1`.

Because every node shares one CPU, disk and network, adding nodes does **not** add hardware.
Expect throughput to stay flat or fall as nodes are added. This is a limitation of the
single-host setup. To measure true horizontal scaling, run each
node on its own machine.

## Running

Prerequisites: the cluster environment from `setup/` (see the main README), Git Bash on
Windows, Python 3 (for the CSV and plots: `pip install -r requirements.txt`).


### One cluster size (repeat for N=3, 5, 7)

```bash
N=3
URLS=$(for i in $(seq 1 $N); do printf 'postgresql://root@roach%s:26257?sslmode=disable ' $i; done)

./cluster.sh reset -y           # fresh cluster for every size
./cluster.sh up $N
./cluster.sh workload init kv $URLS
./cluster.sh wait-replicated    # don't measure until rebalancing has finished
```

Then the six runs for that size, about 21 minutes in total:

```bash
./cluster.sh workload run kv --read-percent=95 --duration=3m --ramp=30s --concurrency=16 $URLS | tee ../results/scalability/kv95_n${N}_run1.log && \
./cluster.sh workload run kv --read-percent=95 --duration=3m --ramp=30s --concurrency=16 $URLS | tee ../results/scalability/kv95_n${N}_run2.log && \
./cluster.sh workload run kv --read-percent=95 --duration=3m --ramp=30s --concurrency=16 $URLS | tee ../results/scalability/kv95_n${N}_run3.log && \
./cluster.sh workload run kv --read-percent=50 --duration=3m --ramp=30s --concurrency=16 $URLS | tee ../results/scalability/kv50_n${N}_run1.log && \
./cluster.sh workload run kv --read-percent=50 --duration=3m --ramp=30s --concurrency=16 $URLS | tee ../results/scalability/kv50_n${N}_run2.log && \
./cluster.sh workload run kv --read-percent=50 --duration=3m --ramp=30s --concurrency=16 $URLS | tee ../results/scalability/kv50_n${N}_run3.log
```

Check that every run finished (180 s, 0 errors):

```bash
grep -A1 "__result" ../results/scalability/*_n${N}_*.log
```

When all three sizes are done: `./cluster.sh down`.

### Building the results CSV and plots

From the repo root:

```bash
python experiments/scalability/parse_results.py   # logs -> results/scalability/scalability_results.csv
python experiments/scalability/plot_results.py    # CSV  -> results/scalability/plots/scalability_throughput.pdf/.png, scalability_p99.pdf/.png
```

`parse_results.py` reads the end-of-run summary (`__total` read/write and `__result` lines)
from each `kv<read%>_n<nodes>_run<k>.log`. It ignores other `.log` files and warns about any
run that didn't finish.

## Output

- `results/scalability/scalability_results.csv`: 18 runs × 18 metrics = 324 rows, in the format of the
  schema from `CONTRIBUTING.md`. Metrics: `qps`, `avg_latency`, `p50_latency`, `p95_latency`,
  `p99_latency`, `max_latency`, `errors`, `ops_total`, plus `read_*` and `write_*` versions of
  `qps` and the latency percentiles.
- The raw `*.log` files are git-ignored and stay local.

## Results summary (mean of 3 runs)

| Nodes | Workload | Throughput (ops/s) | p50 (ms) | p95 (ms) | p99 (ms) |
|---|---|---|---|---|---|
| 3 | 95% reads | 3,294.7 | 3.1 | 14.7 | 28.0 |
| 5 | 95% reads | 3,002.4 | 3.5 | 15.2 | 28.3 |
| 7 | 95% reads | 1,627.1 | 6.1 | 29.0 | 60.8 |
| 3 | 50% reads | 1,916.4 | 6.9 | 21.3 | 32.9 |
| 5 | 50% reads | 1,673.3 | 8.0 | 24.1 | 40.9 |
| 7 | 50% reads | 1,041.4 | 11.9 | 37.0 | 72.7 |

All 18 runs completed with 0 errors. Throughput fell by 9–13% at 5 nodes and by 46–51% at 7
nodes, because of the single-host limitation.
