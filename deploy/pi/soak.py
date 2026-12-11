"""Record bounded device health samples without sending media or model requests."""
import argparse
import datetime
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import time

from health import healthy, run, sys_value


def cpu_ticks():
    fields = (sys_value("/proc/stat") or "").splitlines()
    if not fields or not fields[0].startswith("cpu "):
        return None
    # Guest/guest_nice duplicate time already counted under user/nice.
    ticks = list(map(int, fields[0].split()[1:9]))
    return sum(ticks), sum(ticks[3:5])


def cpu_util(previous, now):
    if not previous or not now or now[0] <= previous[0]:
        return None
    return round(100 * (1 - (now[1] - previous[1]) / (now[0] - previous[0])), 2)


def gpu_util():
    for path in Path("/sys/class/devfreq").glob("*v3d*/load"):
        raw = (sys_value(path) or "").strip().removesuffix("%")
        try:
            value = float(raw)
        except ValueError:
            continue
        if 0 <= value <= 100:
            return value
    return None


def memory_available_kib():
    for line in (sys_value("/proc/meminfo") or "").splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1])
    return None


def service_memory(name):
    info = dict(row.split("=", 1) for row in run("systemctl", "--user", "show",
                "--property=ControlGroup,MemoryCurrent", name).splitlines() if "=" in row)
    value = info.get("MemoryCurrent", "")
    if value.isdigit() and int(value) < 2**62:
        return int(value), "cgroup"
    group = info.get("ControlGroup", "")
    if not group.startswith("/") or not group.endswith("/"+name):
        return None, None
    root = Path("/sys/fs/cgroup") / group.lstrip("/")
    pids = set()
    for file in root.rglob("cgroup.procs"):
        pids.update((sys_value(file) or "").splitlines())
    sizes = []
    for pid in pids:
        if pid.isdigit():
            for line in (sys_value(f"/proc/{pid}/smaps_rollup") or "").splitlines():
                if line.startswith("Pss:"):
                    sizes.append(int(line.split()[1]) * 1024)
                    break
    return (sum(sizes), "visible_process_pss") if sizes else (None, None)


def sample(previous, started):
    now = cpu_ticks()
    instant = time.monotonic()
    ready = healthy("/api/ready")
    latency = time.monotonic() - instant
    temp = sys_value("/sys/class/thermal/thermal_zone0/temp")
    usage = os.statvfs(Path.home())
    backend, backend_source = service_memory("laozhou-backend.service")
    kiosk, kiosk_source = service_memory("laozhou-kiosk.service")
    return now, {
        "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "monotonic_s": round(time.monotonic(), 3), "elapsed_s": round(time.monotonic()-started, 1),
        "boot_id": sys_value("/proc/sys/kernel/random/boot_id"),
        "temperature_c": round(float(temp)/1000, 2) if temp and temp.isdigit() else None,
        "cpu_busy_percent": cpu_util(previous, now), "gpu_busy_percent": gpu_util(),
        "memory_available_kib": memory_available_kib(),
        "backend_memory_bytes": backend, "backend_memory_basis": backend_source,
        "kiosk_memory_bytes": kiosk, "kiosk_memory_basis": kiosk_source,
        "throttle_flags": run("vcgencmd", "get_throttled").strip() or None,
        "disk_free_bytes": usage.f_bavail * usage.f_frsize,
        "ready": bool(ready and ready.get("ready")), "ready_request_ms": round(1000*latency, 1),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=1441)
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--output", type=Path, default=Path(os.environ.get(
        "XDG_STATE_HOME", Path.home()/".local/state"))/"laozhou/soak.jsonl")
    args = parser.parse_args()
    if not (1 <= args.samples <= 10080 and 1 <= args.interval <= 3600):
        parser.error("samples must be 1–10080; interval must be 1–3600 seconds")
    os.umask(0o077)
    args.output.parent.mkdir(exist_ok=True, parents=True, mode=0o700)
    handler = RotatingFileHandler(args.output, maxBytes=1024*1024, backupCount=3)
    log = logging.getLogger("laozhou.soak")
    log.setLevel(logging.INFO)
    log.addHandler(handler)
    try:
        previous = None
        started = time.monotonic()
        deadline = started
        for index in range(args.samples):
            try:
                previous, event = sample(previous, started)
                log.info(json.dumps(event, separators=(",",":")))
            except (OSError, TypeError, ValueError) as exc:
                log.info(json.dumps({"elapsed_s": round(time.monotonic()-started, 1),
                                     "sample_error": type(exc).__name__}))
            if index+1 < args.samples:
                deadline = max(deadline + args.interval, time.monotonic())
                time.sleep(max(0,deadline-time.monotonic()))

    finally:
        log.removeHandler(handler)
        handler.close()


if __name__ == "__main__":
    main()
