#!/usr/bin/env python3
"""Summarise one 24-hour Pi acceptance run from private rotated local JSONL files."""
import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import tempfile
import time

DAY = 24 * 3600
EXPECTED = 1441
INTERVAL = 60


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def read_latest_run(log, boot_id):
    """An elapsed clock reset (including on the same boot) begins a new run."""
    rows = []
    run_count = unreadable_lines = 0
    files = [Path(f"{log}.{n}") for n in (3, 2, 1)] + [log]
    for path in files:
        if not path.exists():
            continue
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    sample = json.loads(line)
                except (ValueError, TypeError):
                    unreadable_lines += 1
                    continue
                if not isinstance(sample, dict) or not sample.get("boot_id"):
                    unreadable_lines += 1
                    continue
                if sample.get("boot_id") != boot_id:
                    continue
                elapsed, clock = sample.get("elapsed_s"), sample.get("monotonic_s")
                if not number(elapsed) or not number(clock) or elapsed < 0:
                    unreadable_lines += 1
                    continue
                if rows and clock == rows[-1]["monotonic_s"] and elapsed == rows[-1]["elapsed_s"]:
                    continue
                # Both clock fields are written within the same sample; their
                # difference estimates service start with 0.1s rounding error.
                previous_start = rows[-1]["monotonic_s"] - rows[-1]["elapsed_s"] if rows else None
                if previous_start is None or abs(clock - elapsed - previous_start) > 1:
                    rows = []
                    run_count += 1
                rows.append(sample)
    return rows, run_count, unreadable_lines


def stats(rows, key):
    values = [r[key] for r in rows if number(r.get(key))]
    if not values:
        return {"observations": 0, "min": None, "median": None, "max": None}
    return {"observations": len(values), "min": min(values),
            "median": round(statistics.median(values), 3), "max": max(values)}


def memory_trend(rows, role):
    byte_key, basis_key = role + "_memory_bytes", role + "_memory_basis"
    windows = [[r for r in rows if (hour-1) * 3600 <= r["elapsed_s"] < hour * 3600]
               for hour in (2, 24)]
    stats_by_hour = [stats(w, byte_key) for w in windows]
    result = {"hour_2": stats_by_hour[0], "hour_24": stats_by_hour[1],
              "median_growth_percent": None, "comparable_workload_verified": None}
    basis = {r.get(basis_key) for w in windows for r in w}
    if (len(basis) == 1 and None not in basis and
            all(s["observations"] >= 59 for s in stats_by_hour) and stats_by_hour[0]["median"] > 0):
        first, last = (s["median"] for s in stats_by_hour)
        result.update(basis=basis.pop(), median_growth_percent=round(100 * (last / first - 1), 3))
    return result


def throttle_value(value):
    if not isinstance(value, str) or not value.startswith("throttled=0x"):
        return None
    try:
        return int(value.split("=", 1)[1], 16)
    except ValueError:
        return None


def summarise(log, boot_id, before=None, after=None):
    rows, runs, unreadable = read_latest_run(log, boot_id)
    report = {"boot_id": boot_id, "runs_found_on_boot": runs,
              "unattributed_or_invalid_rows_in_files": unreadable, "samples": len(rows),
              "expected_samples": EXPECTED, "interval_s": INTERVAL, "whole_device_pass": None,
              "unexpected_app_restarts": None, "kernel_oom_events": None}
    if before is not None and after is not None:
        report["endpoint_counter_checks"] = compare_counters(before, after, boot_id, rows)
    if not rows:
        return {**report, "sampled_checks": "no_samples"}
    first, last = rows[0], rows[-1]
    span = round(last["monotonic_s"] - first["monotonic_s"], 3)
    gaps = [b["monotonic_s"] - a["monotonic_s"] for a, b in zip(rows, rows[1:])]
    longest_gap = round(max(gaps), 3) if gaps else None
    # The first and last probes finish at slightly different times; expose
    # measured span separately from the collector's elapsed duration.
    coverage = (len(rows) >= EXPECTED and first["elapsed_s"] < INTERVAL and
                last["elapsed_s"] >= DAY and span >= DAY - 5 and
                all(0 < gap <= INTERVAL * 1.5 for gap in gaps))
    flags = [throttle_value(r.get("throttle_flags")) for r in rows]
    ready_count = sum(r.get("ready") is True for r in rows)
    ready_failures = sum(r.get("ready") is False for r in rows)
    memory = stats(rows, "memory_available_kib")
    seen = 0
    for flag in flags:
        if flag is not None:
            seen |= flag
    baseline = flags[0]
    # The low four bits are live conditions; the corresponding upper four
    # bits are latched since boot. A preexisting latch obscures recurrence
    # between samples, so never certify clean power from such a baseline.
    newly_latched = None if baseline is None else (seen & 0xF0000) & ~baseline
    live_flags = seen & 0xF
    issue = bool(ready_failures or live_flags or newly_latched or
                 (memory["min"] is not None and memory["min"] < 400 * 1024))
    complete_inputs = (coverage and unreadable == 0 and ready_count == len(rows) and
                       None not in flags and baseline == 0 and memory["observations"] == len(rows))
    if issue:
        status = "issue_observed"
    elif complete_inputs:
        status = "sampled_readiness_memory_and_power_pass"
    else:
        status = "insufficient_evidence"
    report.update(sampled_checks=status, coverage_complete=coverage,
                  start_utc=first.get("timestamp_utc"), last_utc=last.get("timestamp_utc"),
                  first_elapsed_s=first["elapsed_s"], last_elapsed_s=last["elapsed_s"],
                  observed_span_s=span, largest_gap_s=longest_gap,
                  gaps_over_90s=sum(g > 90 for g in gaps),
                  ready_count=ready_count, unready_count=ready_failures,
                  memory_available_kib=memory, temperature_c=stats(rows, "temperature_c"),
                  cpu_busy_percent=stats(rows, "cpu_busy_percent"),
                  gpu_busy_percent=stats(rows, "gpu_busy_percent"),
                  disk_free_bytes=stats(rows, "disk_free_bytes"),
                  throttle={"valid_samples": sum(v is not None for v in flags),
                            "baseline": baseline, "observed_live_mask": live_flags,
                            "new_latched_mask": newly_latched},
                  backend_memory=memory_trend(rows, "backend"), kiosk_memory=memory_trend(rows, "kiosk"))
    return report


def system_counters():
    def read(path):
        try:
            return Path(path).read_text().strip()
        except OSError:
            return ""
    oom = next((line.split()[-1] for line in read("/proc/vmstat").splitlines()
                if line.startswith("oom_kill ")), None)
    services = {}
    for role in ("backend", "kiosk"):
        unit = "laozhou-" + role + ".service"
        try:
            query = subprocess.run(["systemctl", "--user", "show", unit,
                                    "--property=ActiveState,NRestarts,InvocationID"],
                                   capture_output=True, text=True, timeout=4, check=True)
            props = dict(line.split("=", 1) for line in query.stdout.splitlines() if "=" in line)
        except (OSError, subprocess.SubprocessError):
            props = {}
        count = props.get("NRestarts", "")
        services[role] = {"active_state": props.get("ActiveState") or None,
                          "nrestarts": int(count) if count.isdigit() else None,
                          "invocation_id": props.get("InvocationID") or None}
    raw_uptime = read("/proc/uptime").split()
    return {"timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "boot_id": read("/proc/sys/kernel/random/boot_id") or None,
            "monotonic_s": round(time.monotonic(), 3),
            "uptime_s": float(raw_uptime[0]) if raw_uptime else None,
            "system_oom_kill": int(oom) if oom and oom.isdigit() else None,
            "services": services}


def compare_counters(before, after, boot_id, rows):
    result = {"baseline": before, "endpoint": after, "system_oom_kill_delta": None,
              "oom_scope": "entire_device", "services": {},
              "unmonitored_initial_s": None, "unmonitored_final_s": None}
    if before.get("boot_id") != boot_id or after.get("boot_id") != boot_id:
        return result
    start, end = before.get("monotonic_s"), after.get("monotonic_s")
    if not number(start) or not number(end) or end < start:
        return result
    if rows:
        result["unmonitored_initial_s"] = round(max(0, start - rows[0]["monotonic_s"]), 3)
        result["unmonitored_final_s"] = round(max(0, rows[-1]["monotonic_s"] - end), 3)
        result["endpoint_after_last_sample_s"] = round(max(0, end - rows[-1]["monotonic_s"]), 3)
    a, b = before.get("system_oom_kill"), after.get("system_oom_kill")
    if number(a) and number(b) and b >= a:
        result["system_oom_kill_delta"] = b - a
    for role in ("backend", "kiosk"):
        a = before.get("services", {}).get(role, {})
        b = after.get("services", {}).get(role, {})
        state = "unknown"
        na, nb = a.get("nrestarts"), b.get("nrestarts")
        delta = nb - na if number(na) and number(nb) and nb >= na else None
        if delta is not None and delta > 0:
            state = "automatic_restart_observed"
        elif a.get("invocation_id") and b.get("invocation_id"):
            if a["invocation_id"] != b["invocation_id"]:
                state = "invocation_changed_cause_unconfirmed"
            elif a.get("active_state") == b.get("active_state") == "active" and delta == 0:
                state = "same_active_invocation_at_endpoints"
        result["services"][role] = {"observation": state, "nrestarts_counter_delta": delta}
    return result


def save(data, path, protected, *, create=False):
    if path.resolve() in protected:
        raise ValueError("Output would overwrite a monitoring input")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(json.dumps(data, indent=2, allow_nan=False) + "\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            name.unlink(missing_ok=True)
            raise
    try:
        if create:
            os.link(name, path)
        else:
            name.replace(path)
    finally:
        name.unlink(missing_ok=True)


def main():
    default = Path(os.environ.get("XDG_STATE_HOME", Path.home()/".local/state")) / "laozhou/soak.jsonl"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--boot-id", required=True)
    parser.add_argument("--log", type=Path, default=default)
    parser.add_argument("--output", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--capture-baseline", type=Path,
                      help="Create a new private file of this boot's counters and exit")
    mode.add_argument("--baseline", type=Path, help="Compare the saved baseline to current Pi counters")
    args = parser.parse_args()
    protected = {Path(str(args.log) + suffix).resolve() for suffix in ("", ".1", ".2", ".3")}
    try:
        if args.capture_baseline:
            if args.output or args.capture_baseline.exists() or args.capture_baseline.is_symlink():
                parser.error("Baseline capture requires a new path and no --output")
            counters = system_counters()
            if counters["boot_id"] != args.boot_id:
                parser.error("Requested boot does not match this device")
            save(counters, args.capture_baseline, protected, create=True)
            return
        before = after = None
        if args.baseline:
            protected.add(args.baseline.resolve())
            with args.baseline.open() as stream:
                before = json.load(stream)
            if not isinstance(before, dict):
                parser.error("Invalid counter baseline")
            after = system_counters()
        report = summarise(args.log, args.boot_id, before, after)
        if args.output:
            save(report, args.output, protected)
        else:
            print(json.dumps(report, indent=2, allow_nan=False))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
