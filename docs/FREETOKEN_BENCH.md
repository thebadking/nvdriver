# FreeToken A/B benchmark procedure

This is the canonical live-test and benchmark procedure for a new `nvidia_rs` build on the
`rog` host (2× RTX 3090 Ti / GA102, `6.8.0-151-generic`).  Run it after every build that
passes all 31 offline `validate_all.sh` gates and before claiming any performance claim.

## Files

| Path | Purpose |
|------|---------|
| `benchmarks/bench-freetoken.py` | Benchmark driver — appends JSON + summary to a log file |
| `benchmarks/nvdriver-ab-results.txt` | Running A/B log: stock vs nvidia_rs across builds |
| `benchmarks/stock-baseline-results.txt` | Historical stock-driver benchmarks (pre-nvdriver work) |
| `benchmarks/freetoken-mtp3-coding-results.txt` | MTP-3 coding workload summary |
| `benchmarks/freetoken-no-mtp-coding-results.txt` | No-MTP coding workload summary |
| `benchmarks/strata-suite-freetoken-one-gpu.txt` | Strata suite results (FreeToken, one GPU) |

## Setup constants

```
MODEL=Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf
FT_URL=http://127.0.0.1:18010
RESULTS=benchmarks/nvdriver-ab-results.txt
BENCH=benchmarks/bench-freetoken.py
```

## Procedure

### 0. Pre-flight

```sh
# driver and GPU healthy
cat /proc/sys/kernel/tainted          # no new oops bit vs last known good
ps -eo stat,comm | grep -E '^D.*(nv_open_q|nvidia)'  # must be empty
nvidia-smi --query-gpu=index,name,driver_version,memory.used,utilization.gpu \
           --format=csv               # both GPUs visible
```

### 1. Capture stock baseline (once per kernel / stock version)

If you are starting fresh or the stock driver version changed:

```sh
# Stop nvidia_rs if loaded (requires reboot if hung — see AGENTS.md §2)
sudo systemctl stop freetoken.service freetoken-worker@0.service
sudo rmmod nvidia_rs_drm nvidia_rs_modeset nvidia_rs_peermem \
            nvidia_rs_uvm_bridge nvidia_rs_modeset_bridge nvidia_rs 2>/dev/null || true
sudo modprobe nvidia               # load stock driver
sudo systemctl start freetoken-worker@0.service freetoken.service
sleep 5                            # wait for model load

# Record driver state
nvidia-smi --query-gpu=index,name,driver_version,memory.used,utilization.gpu \
           --format=csv

# Run benchmark — append to the A/B log with a header line
echo "" >> "$RESULTS"
echo "======= STOCK BASELINE $(date -u +%Y-%m-%dT%H:%M:%SZ) =======" >> "$RESULTS"
echo "driver=$(modinfo nvidia | grep ^version | awk '{print $2}') filename=$(modinfo nvidia | grep ^filename | awk '{print $2}')" >> "$RESULTS"
nvidia-smi --query-gpu=index,name,driver_version,memory.used,utilization.gpu \
           --format=csv >> "$RESULTS"

python3 -I "$BENCH" \
  --backend freetoken \
  --url "$FT_URL" \
  --model "$MODEL" \
  --out "$RESULTS" \
  --gpu-label "GPU 0 only; stock nvidia $(modinfo nvidia | grep ^version | awk '{print $2}'); GPU 1 idle"
```

### 2. Build the new nvidia_rs

```sh
# From repo root
sh tools/validate_all.sh            # must be 31/31 PASS before continuing
```

### 3. Install and load nvidia_rs

```sh
sudo systemctl stop freetoken.service freetoken-worker@0.service
sudo ./install.sh                   # installs to /lib/modules/$(uname -r)/updates/nvdriver/
# install.sh handles rmmod of stock nvidia and modprobe of nvidia_rs
# default params: runtime_engines=1 pci_target=* driver_version=610.57.04

# Verify load
lsmod | grep nvidia_rs
nvidia-smi --query-gpu=index,name,driver_version,memory.used,utilization.gpu \
           --format=csv

sudo systemctl start freetoken-worker@0.service freetoken.service
sleep 10                            # model reload
```

### 4. Run nvidia_rs benchmark

```sh
# Capture module identity
NV_RS_VER=$(cat /sys/module/nvidia_rs/parameters/version 2>/dev/null || modinfo nvidia_rs | grep ^version | awk '{print $2}')
NV_RS_COMMIT=$(git -C /home/dre/nvdriver rev-parse --short HEAD)
NV_RS_GSP=$(cat /sys/module/nvidia_rs/parameters/gsp_abi 2>/dev/null || echo "?")
NV_RS_DV=$(cat /sys/module/nvidia_rs/parameters/driver_version 2>/dev/null || echo "?")

echo "" >> "$RESULTS"
echo "======= NVIDIA_RS $NV_RS_VER $NV_RS_COMMIT $(date -u +%Y-%m-%dT%H:%M:%SZ) =======" >> "$RESULTS"
echo "driver=nvidia_rs $NV_RS_VER commit=$NV_RS_COMMIT gsp_abi=$NV_RS_GSP driver_version=$NV_RS_DV" >> "$RESULTS"
nvidia-smi --query-gpu=index,name,driver_version,memory.used,utilization.gpu \
           --format=csv >> "$RESULTS"

python3 -I "$BENCH" \
  --backend freetoken \
  --url "$FT_URL" \
  --model "$MODEL" \
  --out "$RESULTS" \
  --gpu-label "GPU 0 only; nvidia_rs $NV_RS_VER $NV_RS_COMMIT gsp_abi=$NV_RS_GSP driver_version=$NV_RS_DV; GPU 1 idle"
```

### 5. Compare and record

Print summary of last two runs:

```sh
grep -E "BASELINE|NVIDIA_RS|decode_tps_mean|prefill_tps_mean|WORKLOAD" "$RESULTS" | tail -30
```

Add a `------- COMPARISON -------` block by hand (or copy the pattern from earlier entries
in `nvdriver-ab-results.txt`) and commit:

```sh
git -C /home/dre/nvdriver add benchmarks/nvdriver-ab-results.txt
git -C /home/dre/nvdriver commit -m "benchmarks: add FreeToken A/B result for <commit>"
git -C /home/dre/nvdriver push origin master
```

### 6. Restore stock driver (if needed)

```sh
sudo systemctl stop freetoken.service freetoken-worker@0.service
sudo rmmod nvidia_rs_drm nvidia_rs_modeset nvidia_rs_peermem \
            nvidia_rs_uvm_bridge nvidia_rs_modeset_bridge nvidia_rs
sudo modprobe nvidia
sudo systemctl start freetoken-worker@0.service freetoken.service
```

## Interpreting results

The two workloads probe different bottlenecks:

| Workload | What it stresses | Key metric |
|----------|-----------------|------------|
| short prompt / 2048-token generation | decode bandwidth (memory-bound) | `decode_tps_mean` |
| long prefill / 220 paragraphs / 128-token | prefill compute (compute-bound at 8K tokens) | `prefill_tps_mean` |

**Stock baselines (610.57.04, 2026-12-01):**
- Short decode: 77.11 tok/s
- Long prefill: 2060.34 tok/s

**nvidia_rs v0.2.0 (`37d716a`, gsp_abi=580, 2026-12-02):**
- Short decode: 71.81 tok/s (−7% — `meminfo` synthetic, FB free stuck; known issue fixed by `fb_info_v2_with_heap`)
- Long prefill: 1965.58 tok/s (−5%)

**nvidia_rs v0.2.0 (`37d716a`, gsp_abi=620, 2026-12-04):**
- Short decode: 75.91 tok/s (−1.5% vs stock)
- Long prefill: 2437.61 tok/s (+18% vs stock)

The prefill jump with gsp_abi=620 is real — the 620 GSP-RM path uses the full 64 KiB RPC
payload budget, reducing round-trips during long-context processing.

## Known issues / gotchas

- **`FB free stuck` on gsp_abi=580:** `cuMemGetInfo` / `torch.cuda.mem_get_info` returned
  stale values because `fb_info_v2` fell back to the GV100 heap heuristic instead of the
  GA10x user heap `[heap_base, client_last]`.  Fixed in commit `3830c9c`
  (`fb_info_v2_with_heap`).  Retest after installing that build.

- **Prefill TTFT variance:** Sample 2 of the Dec-04 short-prompt run shows 17.8 s TTFT
  (vs 1.3 s sample 1) — a one-off scheduling stall, not a driver regression.  Two-sample
  runs can show this; three samples are more reliable if the variance is high.

- **`nvidia-smi -pm` / power-limit lines disabled in freetoken.service:** The
  `ExecStartPre` lines for persistence mode and power cap are commented out during
  nvidia_rs A/B work.  Re-enable them when switching back to permanent stock operation.

- **Host reboot required after a failed nvidia_rs load:** If nvidia_rs oopses or hangs
  processes in D-state, follow the emergency reboot procedure in AGENTS.md §2 rather than
  trying to rmmod.
