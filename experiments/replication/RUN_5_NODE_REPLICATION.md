# Running the 5-node replication experiment

This is the 5-node part of the replication experiment (report §4.3): replication factor 1 vs 3 vs 5, and
adding replicas (3 -> 5). It takes about **1.5 hours**, and after you start it you don't need
to do anything.

You need about **7 GiB of memory for Docker** (5 nodes x 1 GiB plus headroom). Close other
heavy apps while it runs.

## 1. Get the code

```bash
git fetch
git checkout replication-study
```

## 2. Start a fresh 5-node cluster

From the repo (Git Bash on Windows):

```bash
cd setup
./cluster.sh reset -y
./cluster.sh up 5
./cluster.sh status            # all 5 nodes should show as live
./cluster.sh wait-replicated   # wait for "fully replicated"
cd ..
```

The reset matters: it starts a clean cluster (and a new 7-day license grace period), so
the results aren't affected by data from earlier experiments.

## 3. Python environment (skip if you already have one for this repo)

```bash
python -m venv .venv
source .venv/Scripts/activate     # Windows (Git Bash)
# source .venv/bin/activate       # macOS / Linux
pip install -r requirements.txt
```

## 4. Run it

Two commands, one after the other (about 75 + 15 minutes). The `--out` folder keeps these
results separate from the 3-node ones.

```bash
python experiments/replication/exp_replication.py rf --nodes 5 --rfs 1 3 5 --out results/replication/n5
python experiments/replication/exp_replication.py uprep --nodes 5 --from-rf 3 --to-rf 5 --out results/replication/n5
```

Each workload run prints a line like `qps=... p50=...ms p99=...ms errors=0`. All runs
should show `errors=0`.

Then make the plots:

```bash
python experiments/replication/plot_replication.py --results results/replication/n5
```

## 5. Send me the results

Send me these files (Discord is fine):

- `results/replication/n5/rf.csv`
- `results/replication/n5/uprep.csv`
- the output that `plot_replication.py` printed (a screenshot is fine)
- your machine: CPU, RAM, OS, and Docker's memory limit

Please **don't commit them** to the branch; I'll add them myself so we don't get conflicts.

## 6. Clean up

```bash
cd setup
./cluster.sh down
```

## If something goes wrong

- A node isn't live, or you see "OOM" in `docker logs roach4`: Docker doesn't have enough
  memory. Raise it (Windows: `[wsl2]` / `memory=11GB` in `%UserProfile%\.wslconfig`, then
  `wsl --shutdown` and restart Docker Desktop), then start again from step 2.
- Any Python error: send me a screenshot of it.
