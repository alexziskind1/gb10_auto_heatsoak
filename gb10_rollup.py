#!/usr/bin/env python3
"""
gb10_rollup.py

Roll up ALL your per-run outputs into one comparison table.

Reads:
  out/<tag>_<timestamp>/
    events.jsonl
    telemetry.csv
    run_meta.json

Outputs (in --outdir, default: out_rollup/):
  summary.csv        (one row per run)
  latest_by_tag.csv  (latest run per tag)
  summary.md         (markdown table for copy/paste into notes)
  prints a concise console table

What it computes:
- POWER_CAP_FIRST_SEEN / POWER_CAP_SUSTAINED / POWER_CAP_FRACTION
- HEAT_SOAK_REACHED / THROTTLING_DETECTED / THERMAL_SLOWDOWN_FIRST_SEEN
- Steady-state averages over last N seconds (default 300):
    avg_temp_C, avg_power_W, avg_clock_MHz, avg_util_pct
    steady_power_cap_fraction (fraction of samples with SW_POWER_CAP in that window)
- Also exposes max_temp_C, max_power_W, max_clock_MHz (within steady-state window)

USAGE:
  python3 gb10_rollup.py --base out --outdir out_rollup
  python3 gb10_rollup.py --base out --latest-by-tag
  python3 gb10_rollup.py --base out --tags dell spark gx10 msi

TIP:
  After you run the 4 machines, do:
    python3 gb10_rollup.py --base out --latest-by-tag
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


# ----------------------------
# Helpers
# ----------------------------

def _mkdir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def _safe_float(x: str) -> Optional[float]:
    if x is None:
        return None
    x = str(x).strip()
    if not x or x in {"[N/A]", "N/A"}:
        return None
    x = re.sub(r"\s*(W|MHz|C|%|)\s*$", "", x)
    try:
        return float(x)
    except Exception:
        return None


def _read_json(path: str) -> Dict:
    with open(path, "r") as fp:
        return json.load(fp)


def _read_jsonl(path: str) -> List[Dict]:
    out = []
    with open(path, "r") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            out.append(json.loads(line))
    return out


def _parse_run_dir_name(run_dir: str) -> Tuple[str, str]:
    """
    out/dell_20260122T210559Z  => ("dell", "20260122T210559Z")
    Falls back to ("unknown", basename) if it can't parse.
    """
    base = os.path.basename(run_dir.rstrip("/"))
    m = re.match(r"^([A-Za-z0-9\-]+)_(\d{8}T\d{6}Z)$", base)
    if not m:
        return ("unknown", base)
    return (m.group(1), m.group(2))


def _load_events(events_path: str) -> Dict[str, Dict]:
    """
    Returns: { event_type: chosen_event_object }
    - first occurrence for timing events
    - last occurrence for summary events
    """
    events = _read_jsonl(events_path)
    by_type: Dict[str, List[Dict]] = {}
    for e in events:
        t = e.get("event_type")
        by_type.setdefault(t, []).append(e)

    out: Dict[str, Dict] = {}

    # First occurrence events
    for t in ["POWER_CAP_FIRST_SEEN", "THERMAL_SLOWDOWN_FIRST_SEEN", "HEAT_SOAK_REACHED", "THROTTLING_DETECTED", "POWER_CAP_SUSTAINED"]:
        if t in by_type and by_type[t]:
            out[t] = by_type[t][0]

    # Last occurrence events
    for t in ["RUN_END", "POWER_CAP_FRACTION"]:
        if t in by_type and by_type[t]:
            out[t] = by_type[t][-1]

    return out


@dataclass
class TelemetryStats:
    count: int
    avg_temp_C: Optional[float]
    avg_power_W: Optional[float]
    avg_clock_MHz: Optional[float]
    avg_util_pct: Optional[float]
    steady_power_cap_fraction: Optional[float]
    max_temp_C: Optional[float]
    max_power_W: Optional[float]
    max_clock_MHz: Optional[float]


def _compute_telemetry_stats(telemetry_csv: str, window_seconds: float = 300.0) -> TelemetryStats:
    """
    Reads telemetry.csv and computes stats over the last window_seconds using elapsed_s:
      - averages and maxes for: temperature.gpu, power.draw, clocks.sm, utilization.gpu
      - fraction of samples in the window where decoded column includes SW_POWER_CAP
    """
    rows: List[Dict[str, str]] = []
    with open(telemetry_csv, "r", newline="") as fp:
        reader = csv.DictReader(fp)
        for r in reader:
            rows.append(r)

    if not rows:
        return TelemetryStats(0, None, None, None, None, None, None, None, None)

    last_elapsed = _safe_float(rows[-1].get("elapsed_s")) or 0.0
    start_elapsed = max(0.0, last_elapsed - window_seconds)

    win = []
    for r in rows:
        e = _safe_float(r.get("elapsed_s"))
        if e is None:
            continue
        if e >= start_elapsed:
            win.append(r)

    if not win:
        win = rows[-min(len(rows), 10):]

    def series(key: str) -> List[float]:
        out = []
        for r in win:
            v = _safe_float(r.get(key))
            if v is not None:
                out.append(v)
        return out

    temps = series("temperature.gpu")
    pwrs = series("power.draw")
    clks = series("clocks.sm")
    utils = series("utilization.gpu")

    def avg(xs: List[float]) -> Optional[float]:
        return (sum(xs) / len(xs)) if xs else None

    def mx(xs: List[float]) -> Optional[float]:
        return max(xs) if xs else None

    pc_hits = 0
    pc_total = 0
    for r in win:
        decoded = (r.get("clocks_event_reasons.decoded") or "").strip()
        if decoded == "":
            continue
        pc_total += 1
        if "SW_POWER_CAP" in decoded.split("|"):
            pc_hits += 1
    steady_pc_frac = (pc_hits / pc_total) if pc_total > 0 else None

    return TelemetryStats(
        count=len(win),
        avg_temp_C=avg(temps),
        avg_power_W=avg(pwrs),
        avg_clock_MHz=avg(clks),
        avg_util_pct=avg(utils),
        steady_power_cap_fraction=steady_pc_frac,
        max_temp_C=mx(temps),
        max_power_W=mx(pwrs),
        max_clock_MHz=mx(clks),
    )


# ----------------------------
# Rollup
# ----------------------------

def _discover_runs(base: str) -> List[str]:
    base = os.path.expanduser(base)
    if not os.path.isdir(base):
        return []
    runs = []
    for path in glob.glob(os.path.join(base, "*")):
        if os.path.isdir(path) and os.path.isfile(os.path.join(path, "events.jsonl")):
            runs.append(path)
    return sorted(runs)


def _fmt_sec(x: Optional[float]) -> str:
    if x is None:
        return ""
    return f"{x:.1f}"


def _fmt_pct(x: Optional[float]) -> str:
    if x is None:
        return ""
    return f"{x*100:.1f}%"


def _fmt_num(x: Optional[float], digits: int = 1) -> str:
    if x is None:
        return ""
    return f"{x:.{digits}f}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="out", help="Base dir containing run subfolders (default: out)")
    ap.add_argument("--outdir", default="out_rollup", help="Where to write rollup files (default: out_rollup)")
    ap.add_argument("--window-seconds", type=float, default=300.0, help="Steady-state window for telemetry stats (default: 300)")
    ap.add_argument("--tags", nargs="*", default=None, help="Only include these tags (e.g., dell spark gx10 msi)")
    ap.add_argument("--latest-by-tag", action="store_true", help="Keep only the latest run per tag")
    args = ap.parse_args()

    runs = _discover_runs(args.base)
    if not runs:
        print(f"No runs found under: {args.base}")
        return 2

    table: List[Dict[str, object]] = []
    for run_dir in runs:
        tag, ts = _parse_run_dir_name(run_dir)
        if args.tags and tag not in set(args.tags):
            continue

        events_path = os.path.join(run_dir, "events.jsonl")
        telemetry_path = os.path.join(run_dir, "telemetry.csv")
        meta_path = os.path.join(run_dir, "run_meta.json")

        ev = _load_events(events_path)

        def get_elapsed(event_type: str) -> Optional[float]:
            if event_type not in ev:
                return None
            return _safe_float(ev[event_type].get("details", {}).get("elapsed_s"))

        power_cap_first = get_elapsed("POWER_CAP_FIRST_SEEN")
        power_cap_sust = get_elapsed("POWER_CAP_SUSTAINED")
        thermal_first = get_elapsed("THERMAL_SLOWDOWN_FIRST_SEEN")
        heat_soak = get_elapsed("HEAT_SOAK_REACHED")
        throttle = get_elapsed("THROTTLING_DETECTED")

        pc_frac = None
        if "POWER_CAP_FRACTION" in ev:
            pc_frac = _safe_float(ev["POWER_CAP_FRACTION"].get("details", {}).get("fraction"))
        if pc_frac is None and "RUN_END" in ev:
            pc_frac = _safe_float(ev["RUN_END"].get("details", {}).get("power_cap_fraction"))

        stats = TelemetryStats(0, None, None, None, None, None, None, None, None)
        if os.path.isfile(telemetry_path):
            stats = _compute_telemetry_stats(telemetry_path, window_seconds=args.window_seconds)

        duration_s = None
        interval_s = None
        utc_start = ""
        if os.path.isfile(meta_path):
            meta = _read_json(meta_path)
            duration_s = meta.get("duration_s")
            interval_s = meta.get("interval_s")
            utc_start = meta.get("utc_start", "")

        table.append(
            {
                "tag": tag,
                "run_timestamp": ts,
                "run_dir": run_dir,
                "utc_start": utc_start,
                "duration_s": duration_s if duration_s is not None else "",
                "interval_s": interval_s if interval_s is not None else "",

                "power_cap_first_s": power_cap_first if power_cap_first is not None else "",
                "power_cap_sustained_s": power_cap_sust if power_cap_sust is not None else "",
                "power_cap_fraction": pc_frac if pc_frac is not None else "",

                "thermal_slowdown_first_s": thermal_first if thermal_first is not None else "",
                "heat_soak_s": heat_soak if heat_soak is not None else "",
                "throttling_s": throttle if throttle is not None else "",

                "steady_window_s": args.window_seconds,
                "steady_samples": stats.count,

                "steady_avg_temp_C": stats.avg_temp_C if stats.avg_temp_C is not None else "",
                "steady_avg_power_W": stats.avg_power_W if stats.avg_power_W is not None else "",
                "steady_avg_clock_MHz": stats.avg_clock_MHz if stats.avg_clock_MHz is not None else "",
                "steady_avg_util_pct": stats.avg_util_pct if stats.avg_util_pct is not None else "",
                "steady_power_cap_fraction": stats.steady_power_cap_fraction if stats.steady_power_cap_fraction is not None else "",

                "steady_max_temp_C": stats.max_temp_C if stats.max_temp_C is not None else "",
                "steady_max_power_W": stats.max_power_W if stats.max_power_W is not None else "",
                "steady_max_clock_MHz": stats.max_clock_MHz if stats.max_clock_MHz is not None else "",
            }
        )

    if not table:
        print("No matching runs after filtering.")
        return 2

    # Latest-by-tag option
    if args.latest_by_tag:
        latest: Dict[str, Dict[str, object]] = {}
        for row in table:
            t = str(row["tag"])
            ts = str(row["run_timestamp"])
            if t not in latest or ts > str(latest[t]["run_timestamp"]):
                latest[t] = row
        table = [latest[k] for k in sorted(latest.keys())]

    outdir = os.path.expanduser(args.outdir)
    _mkdir(outdir)

    # Write summary.csv
    summary_csv = os.path.join(outdir, "summary.csv")
    fieldnames = list(table[0].keys())
    with open(summary_csv, "w", newline="") as fp:
        w = csv.DictWriter(fp, fieldnames=fieldnames)
        w.writeheader()
        for row in table:
            w.writerow(row)

    # Write latest_by_tag.csv (always)
    latest_csv = os.path.join(outdir, "latest_by_tag.csv")
    latest_by_tag: Dict[str, Dict[str, object]] = {}
    for row in table:
        t = str(row["tag"])
        ts = str(row["run_timestamp"])
        if t not in latest_by_tag or ts > str(latest_by_tag[t]["run_timestamp"]):
            latest_by_tag[t] = row
    latest_rows = [latest_by_tag[k] for k in sorted(latest_by_tag.keys())]
    with open(latest_csv, "w", newline="") as fp:
        w = csv.DictWriter(fp, fieldnames=fieldnames)
        w.writeheader()
        for row in latest_rows:
            w.writerow(row)

    # Write summary.md
    md_path = os.path.join(outdir, "summary.md")
    md_cols = [
        "tag",
        "run_timestamp",
        "power_cap_first_s",
        "power_cap_sustained_s",
        "power_cap_fraction",
        "heat_soak_s",
        "thermal_slowdown_first_s",
        "throttling_s",
        "steady_avg_temp_C",
        "steady_avg_power_W",
        "steady_avg_clock_MHz",
        "steady_power_cap_fraction",
    ]

    def fmt_cell(col: str, val) -> str:
        if col in {"power_cap_first_s","power_cap_sustained_s","heat_soak_s","thermal_slowdown_first_s","throttling_s"}:
            vv = val if isinstance(val, (int, float)) else _safe_float(val)
            return _fmt_sec(vv)
        if col in {"power_cap_fraction","steady_power_cap_fraction"}:
            vv = val if isinstance(val, (int, float)) else _safe_float(val)
            return _fmt_pct(vv)
        if col == "steady_avg_temp_C":
            return _fmt_num(val if isinstance(val, (int, float)) else _safe_float(val), 1)
        if col == "steady_avg_power_W":
            return _fmt_num(val if isinstance(val, (int, float)) else _safe_float(val), 1)
        if col == "steady_avg_clock_MHz":
            return _fmt_num(val if isinstance(val, (int, float)) else _safe_float(val), 0)
        return str(val)

    with open(md_path, "w") as fp:
        fp.write("| " + " | ".join(md_cols) + " |\n")
        fp.write("| " + " | ".join(["---"] * len(md_cols)) + " |\n")
        for row in table:
            fp.write("| " + " | ".join(fmt_cell(c, row.get(c, "")) for c in md_cols) + " |\n")

    print("\nRollup written to:", outdir)
    print("  -", summary_csv)
    print("  -", latest_csv)
    print("  -", md_path)

    print("\nQuick view (latest per tag):")
    quick = latest_rows
    cols = ["tag", "power_cap_fraction", "heat_soak_s", "throttling_s", "steady_avg_temp_C", "steady_avg_power_W", "steady_avg_clock_MHz"]
    header = "  ".join([c.ljust(22) for c in cols])
    print(header)
    print("-" * len(header))
    for r in quick:
        line = []
        for c in cols:
            v = r.get(c, "")
            if c == "power_cap_fraction":
                vv = v if isinstance(v, (int, float)) else _safe_float(v)
                s = _fmt_pct(vv)
            elif c in {"heat_soak_s", "throttling_s"}:
                vv = v if isinstance(v, (int, float)) else _safe_float(v)
                s = _fmt_sec(vv)
            elif c == "steady_avg_temp_C":
                s = _fmt_num(v if isinstance(v, (int, float)) else _safe_float(v), 1)
            elif c == "steady_avg_power_W":
                s = _fmt_num(v if isinstance(v, (int, float)) else _safe_float(v), 1)
            elif c == "steady_avg_clock_MHz":
                s = _fmt_num(v if isinstance(v, (int, float)) else _safe_float(v), 0)
            else:
                s = str(v)
            line.append(s.ljust(22))
        print("  ".join(line))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
