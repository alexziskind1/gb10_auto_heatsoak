# GB10 Thermal Comparison Toolkit (4-box bakeoff)

This folder contains two scripts:

* `gb10_auto_heatsoak.py`
  Runs a long GPU load (`gpu_burn`), logs live telemetry to CSV, and writes events (heat soak / throttling / power-cap metrics) to `events.jsonl`.

* `gb10_rollup.py`
  Aggregates multiple runs (across machines/tags) from an `out/` folder into a single comparison table (CSV + Markdown).

---

## 0) Prereqs

### Confirm tools are installed

You already confirmed these, but here are the checks:

```bash
command -v python3 && python3 --version
command -v nvidia-smi && nvidia-smi --version
command -v git && git --version
command -v make && make --version
command -v gcc && gcc --version
```

### Optional: check Debian packages

```bash
dpkg -s git build-essential >/dev/null 2>&1 && echo "git + build-essential: INSTALLED" || echo "git + build-essential: MISSING"
```

---

## 1) Build `gpu-burn` (if needed)

If you **don’t** already have `gpu_burn` built on that machine:

```bash
cd ~
git clone https://github.com/wilicc/gpu-burn.git
cd gpu-burn
make -j"$(nproc)"
ls -l gpu_burn
```

### If you’re not sure where it is

```bash
find ~ -maxdepth 3 -type f -name gpu_burn 2>/dev/null
```

---

## 2) Run the automated heat soak test (per machine)

### Basic run (45 minutes)

This starts `gpu_burn`, logs telemetry live, and detects:

* `POWER_CAP_FIRST_SEEN`
* `POWER_CAP_SUSTAINED`
* `POWER_CAP_FRACTION`
* `HEAT_SOAK_REACHED`
* `THROTTLING_DETECTED` (clock drop after heat soak)
* `THERMAL_SLOWDOWN_FIRST_SEEN` (if it ever happens)

```bash
python3 gb10_auto_heatsoak.py --tag dell --duration 2700 --gpu-burn-dir ~/Code/gpu-burn
```

Run it once per machine/tag:

```bash
python3 gb10_auto_heatsoak.py --tag spark --duration 2700 --gpu-burn-dir ~/Code/gpu-burn
python3 gb10_auto_heatsoak.py --tag gx10  --duration 2700 --gpu-burn-dir ~/Code/gpu-burn
python3 gb10_auto_heatsoak.py --tag msi  --duration 2700 --gpu-burn-dir ~/Code/gpu-burn
```

### Auto-clone/build gpu-burn (if missing)

```bash
python3 gb10_auto_heatsoak.py --tag gx10 --duration 2700 --auto-setup-gpu-burn
```

### Faster/slower sampling

```bash
# 2Hz sampling (more granular logs)
python3 gb10_auto_heatsoak.py --tag dell --duration 2700 --interval 0.5 --gpu-burn-dir ~/Code/gpu-burn
```

---

## 3) Where outputs go

Each run writes to:

```
out/<tag>_<UTCtimestamp>/
  telemetry.csv
  events.jsonl
  gpu_burn_stdout.log
  run_meta.json
```

Example:

```
out/dell_20260122T211942Z/
```

---

## 4) Sanity checks while a run is active

### Tail the latest telemetry

```bash
tail -n 5 out/dell_*/telemetry.csv
```

### Search for key events

```bash
grep -E "POWER_CAP_FIRST_SEEN|POWER_CAP_SUSTAINED|POWER_CAP_FRACTION|THERMAL_SLOWDOWN_FIRST_SEEN|HEAT_SOAK_REACHED|THROTTLING_DETECTED|RUN_END" out/dell_*/events.jsonl
```

### Just confirm `POWER_CAP_SUSTAINED` happened

```bash
grep -n "POWER_CAP_SUSTAINED" out/dell_*/events.jsonl
```

### Confirm `POWER_CAP_FRACTION` was written

```bash
grep -n "POWER_CAP_FRACTION" out/dell_*/events.jsonl
```

---

## 5) Roll up runs into one comparison table

Run this on the machine that has **all run folders under the same `out/` directory**:

```bash
python3 gb10_rollup.py --base out --latest-by-tag
```

Outputs:

```
out_rollup/
  summary.csv
  latest_by_tag.csv
  summary.md
```

### Change “steady-state” window

Default steady-state stats use the last **300 seconds**. To use last **10 minutes**:

```bash
python3 gb10_rollup.py --base out --latest-by-tag --window-seconds 600
```

### Filter to specific tags

```bash
python3 gb10_rollup.py --base out --latest-by-tag --tags dell spark gx10 msi
```

---

## 6) Running rollup across multiple machines (important)

If each machine has its own local `out/` folder, first collect all run folders into one place:

```bash
mkdir -p out

# Example (adjust hostnames and paths)
scp -r spark1:~/Code/out/spark_* ./out/
scp -r gx10:~/Code/out/gx10_*   ./out/
scp -r msi1:~/Code/out/msi_*    ./out/
scp -r dell1:~/Code/out/dell_*  ./out/
```

Then roll up:

```bash
python3 gb10_rollup.py --base out --latest-by-tag
```

---

## Notes / Interpretation

* `clocks_event_reasons.decoded` includes `SW_POWER_CAP` when the driver is actively capping clocks due to power policy.
* `POWER_CAP_FRACTION` is often the cleanest single metric to compare how “power-governed” each platform is under the same sustained load.
* True “thermal” limiting should show up as `SW_THERMAL_SLOWDOWN` (if/when it occurs) and/or sustained clock drops after heat soak.
