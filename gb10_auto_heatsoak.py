#!/usr/bin/env python3
"""
Automated GB10 thermal run:
- Runs gpu_burn for N seconds
- Logs nvidia-smi telemetry to CSV in real time (flush each row)
- Detects heat soak + throttling moment (clock drop after heat soak)
- Decodes clocks_event_reasons.active (SW_POWER_CAP vs SW_THERMAL_SLOWDOWN)
- Detects sustained power-cap behavior (POWER_CAP_SUSTAINED)
- Computes power-cap fraction over the run (POWER_CAP_FRACTION)
- Prints a summary at the end

USAGE:
  python3 gb10_auto_heatsoak.py --tag dell --duration 2700 --gpu-burn-dir ~/Code/gpu-burn
  python3 gb10_auto_heatsoak.py --tag spark --duration 2700 --auto-setup-gpu-burn

OUTPUT:
  out/<tag>_<UTCtimestamp>/
    telemetry.csv
    events.jsonl
    gpu_burn_stdout.log
    run_meta.json
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass
from typing import Dict, List, Optional


# ------------------------
# Helpers
# ------------------------

@dataclass
class _Event:
    utc_iso: str
    event_type: str
    details: Dict[str, object]


def _utc_iso_now() -> str:
    # timezone-aware (no DeprecationWarning)
    return dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _mkdir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def _run(cmd: List[str], cwd: Optional[str] = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, check=check)


def _write_event(fp, event_type: str, **details: object) -> None:
    evt = _Event(utc_iso=_utc_iso_now(), event_type=event_type, details=details)
    fp.write(json.dumps(evt.__dict__) + "\n")
    fp.flush()


def _safe_float(x: str) -> Optional[float]:
    x = x.strip()
    if not x or x in {"[N/A]", "N/A"}:
        return None
    x = re.sub(r"\s*(W|MHz|C|%|)\s*$", "", x)
    try:
        return float(x)
    except Exception:
        return None


def _try_query_fields(fields: List[str]) -> bool:
    cmd = ["nvidia-smi", f"--query-gpu={','.join(fields)}", "--format=csv,noheader,nounits"]
    try:
        _run(cmd, check=True)
        return True
    except Exception:
        return False


def _choose_query_fields() -> List[str]:
    # Prefer util + clocks if possible; tolerate some values being [N/A]
    candidates = [
        ["timestamp", "utilization.gpu", "temperature.gpu", "power.draw", "clocks.sm", "pstate", "clocks_event_reasons.active"],
        ["timestamp", "utilization.gpu", "temperature.gpu", "power.draw", "clocks.sm", "clocks_event_reasons.active"],
        ["timestamp", "utilization.gpu", "temperature.gpu", "power.draw", "clocks.sm"],
        ["timestamp", "temperature.gpu", "power.draw", "clocks.sm"],
        ["timestamp", "temperature.gpu", "power.draw"],
        ["timestamp", "temperature.gpu"],
    ]
    for f in candidates:
        if _try_query_fields(f):
            return f
    raise RuntimeError("Could not query nvidia-smi fields. Is nvidia-smi present and working?")


def _sample_nvidia_smi(fields: List[str]) -> Dict[str, object]:
    cmd = ["nvidia-smi", f"--query-gpu={','.join(fields)}", "--format=csv,noheader,nounits"]
    out = _run(cmd, check=True).stdout.strip()
    parts = [p.strip() for p in out.split(",")]
    result: Dict[str, object] = {}
    for field, raw in zip(fields, parts):
        if field == "timestamp":
            result[field] = raw
        else:
            val = _safe_float(raw)
            result[field] = val if val is not None else raw
    return result


def _start_process_group(shell_cmd: str, stdout_path: str, cwd: Optional[str] = None) -> subprocess.Popen:
    fp = open(stdout_path, "w", buffering=1)  # line-buffered
    return subprocess.Popen(
        shell_cmd,
        shell=True,
        cwd=cwd,
        stdout=fp,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        preexec_fn=os.setsid,
    )


def _stop_process_group(p: subprocess.Popen, grace_s: float = 2.0) -> None:
    if p.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(p.pid), signal.SIGTERM)
    except Exception:
        pass
    deadline = time.time() + grace_s
    while time.time() < deadline:
        if p.poll() is not None:
            return
        time.sleep(0.05)
    try:
        os.killpg(os.getpgid(p.pid), signal.SIGKILL)
    except Exception:
        pass


def _decode_clocks_event_reasons(reason_value) -> List[str]:
    """
    Decode NVML 'clocks_event_reasons.active' bitmask.
    We include the bits you care about for your video and preserve unknown bits.
    """
    if reason_value is None:
        return []
    if isinstance(reason_value, str):
        try:
            v = int(reason_value, 16)
        except Exception:
            return []
    else:
        v = int(reason_value)

    reasons: List[str] = []
    if v & 0x4:
        reasons.append("SW_POWER_CAP")
    if v & 0x20:
        reasons.append("SW_THERMAL_SLOWDOWN")
    if v & 0x10:
        reasons.append("SYNC_BOOST")

    known_mask = 0x4 | 0x10 | 0x20
    unknown = v & ~known_mask
    if unknown:
        reasons.append(f"UNKNOWN_BITS_0x{unknown:x}")
    return reasons


# ------------------------
# gpu-burn setup
# ------------------------

def _ensure_gpu_burn(gpu_burn_dir: str, auto_setup: bool) -> str:
    """
    Returns absolute path to gpu_burn binary.
    If auto_setup True, will clone/build if needed.
    """
    gpu_burn_dir = os.path.expanduser(gpu_burn_dir)
    gpu_burn_bin = os.path.join(gpu_burn_dir, "gpu_burn")

    if os.path.isfile(gpu_burn_bin) and os.access(gpu_burn_bin, os.X_OK):
        return gpu_burn_bin

    if not auto_setup:
        raise RuntimeError(
            f"gpu_burn not found/executable at: {gpu_burn_bin} "
            f"(use --auto-setup-gpu-burn or point --gpu-burn-dir)"
        )

    # Clone if directory missing
    if not os.path.isdir(gpu_burn_dir):
        parent = os.path.dirname(gpu_burn_dir)
        if parent:
            _mkdir(parent)
        _run(["git", "clone", "https://github.com/wilicc/gpu-burn.git", gpu_burn_dir], check=True)

    # Build
    _run(["make", f"-j{os.cpu_count() or 4}"], cwd=gpu_burn_dir, check=True)

    if not (os.path.isfile(gpu_burn_bin) and os.access(gpu_burn_bin, os.X_OK)):
        raise RuntimeError("gpu_burn build finished but binary not found/executable.")
    return gpu_burn_bin


# ------------------------
# Main runner
# ------------------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True, help="Machine tag (spark, dell, gx10, msi)")
    ap.add_argument("--duration", type=int, default=2700, help="Run duration seconds (default 2700 = 45 min)")
    ap.add_argument("--interval", type=float, default=1.0, help="Telemetry sampling interval seconds (default 1.0)")
    ap.add_argument("--outdir", default="out", help="Base output directory (default out)")
    ap.add_argument("--gpu-burn-dir", default="~/gpu-burn", help="Directory containing gpu-burn repo/binary (default ~/gpu-burn)")
    ap.add_argument("--auto-setup-gpu-burn", action="store_true", help="Clone/build gpu-burn automatically if missing")

    # Heat soak detection
    ap.add_argument("--heatsok-window", type=int, default=300, help="Heat-soak window length in seconds (default 300)")
    ap.add_argument("--heatsok-deltaC", type=float, default=1.0, help="Max temp delta in window to call heat soak (default 1.0C)")

    # Throttle detection (clock drop + under-load gate)
    ap.add_argument("--util-min", type=float, default=85.0, help="Min util%% to consider under-load (default 85)")
    ap.add_argument("--pwr-min", type=float, default=25.0, help="Fallback: min watts to consider under-load (default 25W)")
    ap.add_argument("--clock-drop-pct", type=float, default=12.0, help="Clock drop percent from rolling max to flag throttling (default 12%%)")
    ap.add_argument("--throttle-hold", type=int, default=5, help="Consecutive samples to confirm throttling (default 5)")

    # Sustained limiter detection (power-cap)
    ap.add_argument("--pwr-cap-window", type=int, default=15,
                    help="Rolling window (in samples) to detect sustained SW_POWER_CAP (default 15)")
    ap.add_argument("--pwr-cap-min", type=int, default=10,
                    help="Min samples within window that must show SW_POWER_CAP to trigger POWER_CAP_SUSTAINED (default 10)")

    args = ap.parse_args()

    run_id = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    run_dir = os.path.join(args.outdir, f"{args.tag}_{run_id}")
    _mkdir(run_dir)

    # Save meta
    meta_path = os.path.join(run_dir, "run_meta.json")
    with open(meta_path, "w") as fp:
        json.dump(
            {
                "tag": args.tag,
                "duration_s": args.duration,
                "interval_s": args.interval,
                "gpu_burn_dir": os.path.expanduser(args.gpu_burn_dir),
                "utc_start": _utc_iso_now(),
                "argv": sys.argv,
            },
            fp,
            indent=2,
        )

    # Pick fields
    fields = _choose_query_fields()

    # Ensure gpu_burn binary
    gpu_burn_bin = _ensure_gpu_burn(args.gpu_burn_dir, args.auto_setup_gpu_burn)

    # Start gpu_burn
    burn_stdout = os.path.join(run_dir, "gpu_burn_stdout.log")
    burn_cmd = f'"{gpu_burn_bin}" {args.duration}'
    burn_proc = _start_process_group(burn_cmd, burn_stdout, cwd=os.path.dirname(gpu_burn_bin))

    telemetry_path = os.path.join(run_dir, "telemetry.csv")
    events_path = os.path.join(run_dir, "events.jsonl")

    # Detection state
    samples_in_window = max(3, int(round(args.heatsok_window / max(args.interval, 0.1))))
    temp_window = deque(maxlen=samples_in_window)

    rolling_max_clock: Optional[float] = None
    heat_soak_reached = False
    heat_soak_time_s: Optional[float] = None

    throttle_time_s: Optional[float] = None
    throttle_consecutive = 0

    # First-seen limiter events
    first_power_cap_s: Optional[float] = None
    first_thermal_slow_s: Optional[float] = None

    # Sustained SW_POWER_CAP detection
    power_cap_window = deque(maxlen=args.pwr_cap_window)  # holds 0/1 values
    power_cap_sustained_s: Optional[float] = None

    # Power-cap fraction over the run
    total_samples = 0
    power_cap_samples = 0

    start_t = time.time()
    end_t = start_t + args.duration

    def cleanup():
        _stop_process_group(burn_proc)

    def on_sig(_signum, _frame):
        cleanup()
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, on_sig)
    signal.signal(signal.SIGTERM, on_sig)

    # CSV headers: add a decoded reasons column (even if field not present, we’ll fill blank)
    csv_fields = ["utc_iso", "elapsed_s"] + fields + ["clocks_event_reasons.decoded"]

    with open(events_path, "w", buffering=1) as events_fp, open(telemetry_path, "w", newline="", buffering=1) as csv_fp:
        writer = csv.DictWriter(csv_fp, fieldnames=csv_fields)
        writer.writeheader()
        csv_fp.flush()

        _write_event(events_fp, "RUN_START", tag=args.tag, fields=fields, duration_s=args.duration, interval_s=args.interval, gpu_burn_bin=gpu_burn_bin)

        try:
            while time.time() < end_t:
                # If gpu_burn died early, end run (not comparable)
                if burn_proc.poll() is not None:
                    _write_event(events_fp, "GPU_BURN_EXITED", return_code=burn_proc.returncode)
                    raise RuntimeError(f"gpu_burn exited early (rc={burn_proc.returncode}). Check gpu_burn_stdout.log")

                loop_t = time.time()
                elapsed = loop_t - start_t

                smi = _sample_nvidia_smi(fields)

                temp = smi.get("temperature.gpu")
                util = smi.get("utilization.gpu")
                pwr = smi.get("power.draw")
                clk = smi.get("clocks.sm")

                reasons_raw = smi.get("clocks_event_reasons.active")
                reasons_decoded = _decode_clocks_event_reasons(reasons_raw)

                # ---- Power-cap counters (fraction over the run) ----
                total_samples += 1
                is_power_cap = 1 if ("SW_POWER_CAP" in reasons_decoded) else 0
                power_cap_samples += is_power_cap

                # ---- Sustained SW_POWER_CAP detection ----
                power_cap_window.append(is_power_cap)

                if power_cap_sustained_s is None and len(power_cap_window) == power_cap_window.maxlen:
                    if sum(power_cap_window) >= args.pwr_cap_min:
                        power_cap_sustained_s = elapsed
                        _write_event(
                            events_fp,
                            "POWER_CAP_SUSTAINED",
                            elapsed_s=elapsed,
                            window_samples=args.pwr_cap_window,
                            required_samples=args.pwr_cap_min,
                            observed_samples=sum(power_cap_window),
                            tempC=temp,
                            util_pct=util,
                            powerW=pwr,
                            clock_mhz=clk,
                        )

                # First-seen limiter events (super useful for your comparison)
                if ("SW_POWER_CAP" in reasons_decoded) and first_power_cap_s is None:
                    first_power_cap_s = elapsed
                    _write_event(
                        events_fp,
                        "POWER_CAP_FIRST_SEEN",
                        elapsed_s=elapsed,
                        tempC=temp,
                        util_pct=util,
                        powerW=pwr,
                        clock_mhz=clk,
                        reasons=reasons_decoded,
                    )

                if ("SW_THERMAL_SLOWDOWN" in reasons_decoded) and first_thermal_slow_s is None:
                    first_thermal_slow_s = elapsed
                    _write_event(
                        events_fp,
                        "THERMAL_SLOWDOWN_FIRST_SEEN",
                        elapsed_s=elapsed,
                        tempC=temp,
                        util_pct=util,
                        powerW=pwr,
                        clock_mhz=clk,
                        reasons=reasons_decoded,
                    )

                # Update windows
                if isinstance(temp, (int, float)):
                    temp_window.append(float(temp))

                # Under-load gate
                under_load = False
                if isinstance(util, (int, float)):
                    under_load = float(util) >= args.util_min
                elif isinstance(pwr, (int, float)):
                    under_load = float(pwr) >= args.pwr_min

                # Heat soak: temp window delta small
                if (not heat_soak_reached) and len(temp_window) == temp_window.maxlen:
                    delta = max(temp_window) - min(temp_window)
                    if delta <= args.heatsok_deltaC:
                        heat_soak_reached = True
                        heat_soak_time_s = elapsed
                        _write_event(
                            events_fp,
                            "HEAT_SOAK_REACHED",
                            elapsed_s=elapsed,
                            tempC=float(temp_window[-1]),
                            window_deltaC=delta,
                            window_s=args.heatsok_window,
                        )

                # Rolling max clock under load
                if under_load and isinstance(clk, (int, float)):
                    c = float(clk)
                    rolling_max_clock = c if rolling_max_clock is None else max(rolling_max_clock, c)

                    # Throttling detection:
                    # After heat soak, a sustained clock drop from rolling max.
                    if heat_soak_reached and rolling_max_clock and rolling_max_clock > 0:
                        thresh = rolling_max_clock * (1.0 - args.clock_drop_pct / 100.0)
                        is_throttle = c < thresh

                        if is_throttle:
                            throttle_consecutive += 1
                        else:
                            throttle_consecutive = 0

                        if throttle_time_s is None and throttle_consecutive >= args.throttle_hold:
                            throttle_time_s = elapsed
                            _write_event(
                                events_fp,
                                "THROTTLING_DETECTED",
                                elapsed_s=elapsed,
                                rolling_max_clock_mhz=rolling_max_clock,
                                current_clock_mhz=c,
                                threshold_clock_mhz=thresh,
                                tempC=temp,
                                util_pct=util,
                                powerW=pwr,
                                hold_samples=args.throttle_hold,
                                reasons=reasons_decoded,
                            )

                # Write telemetry row (flush each row)
                row = {"utc_iso": _utc_iso_now(), "elapsed_s": round(elapsed, 3)}
                for f in fields:
                    row[f] = smi.get(f)
                row["clocks_event_reasons.decoded"] = "|".join(reasons_decoded)
                writer.writerow(row)
                csv_fp.flush()

                # Sleep remainder
                spent = time.time() - loop_t
                time.sleep(max(0.0, args.interval - spent))

        except KeyboardInterrupt:
            _write_event(events_fp, "RUN_INTERRUPTED")
        except Exception as e:
            _write_event(events_fp, "RUN_ERROR", error=str(e))
            print(f"[{args.tag}] ERROR: {e}", file=sys.stderr)
        finally:
            cleanup()

            power_cap_fraction = (power_cap_samples / total_samples) if total_samples > 0 else 0.0
            _write_event(
                events_fp,
                "POWER_CAP_FRACTION",
                total_samples=total_samples,
                power_cap_samples=power_cap_samples,
                fraction=power_cap_fraction,
            )

            _write_event(
                events_fp,
                "RUN_END",
                heat_soak_time_s=heat_soak_time_s,
                throttle_time_s=throttle_time_s,
                first_power_cap_s=first_power_cap_s,
                power_cap_sustained_s=power_cap_sustained_s,
                first_thermal_slow_s=first_thermal_slow_s,
                power_cap_fraction=power_cap_fraction,
                total_samples=total_samples,
                power_cap_samples=power_cap_samples,
            )

    # Print summary
    power_cap_fraction = (power_cap_samples / total_samples) if total_samples > 0 else 0.0

    print(f"\n[{args.tag}] Run complete: {run_dir}")
    print(f"  Logged fields: {fields}")
    if heat_soak_time_s is not None:
        print(f"  Heat soak reached at: {heat_soak_time_s:.1f}s ({heat_soak_time_s/60:.1f} min)")
    else:
        print("  Heat soak: not detected (maybe too short duration or delta threshold too strict)")
    if throttle_time_s is not None:
        print(f"  Throttling detected at: {throttle_time_s:.1f}s ({throttle_time_s/60:.1f} min)")
    else:
        print("  Throttling: not detected (may have held clocks, or thresholds need tuning)")
    if first_power_cap_s is not None:
        print(f"  First SW_POWER_CAP seen at: {first_power_cap_s:.1f}s ({first_power_cap_s/60:.1f} min)")
    else:
        print("  SW_POWER_CAP: never seen")
    if power_cap_sustained_s is not None:
        print(f"  POWER_CAP_SUSTAINED at: {power_cap_sustained_s:.1f}s ({power_cap_sustained_s/60:.1f} min)")
    else:
        print("  POWER_CAP_SUSTAINED: not detected")
    print(f"  POWER_CAP_FRACTION: {power_cap_fraction:.3f} ({power_cap_fraction*100:.1f}%)")
    if first_thermal_slow_s is not None:
        print(f"  First SW_THERMAL_SLOWDOWN seen at: {first_thermal_slow_s:.1f}s ({first_thermal_slow_s/60:.1f} min)")
    else:
        print("  SW_THERMAL_SLOWDOWN: never seen")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
