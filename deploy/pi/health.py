"""Observe only local health; restore wedged HTTP and reconcile UAC device defaults."""
import json
from pathlib import Path
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request


def run(*cmd):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=4, check=True)
    except (OSError, subprocess.SubprocessError):
        return ""
    return p.stdout


def select_usb(nodes):
    parents = {obj["id"]: obj.get("info", {}).get("props", {}) for obj in nodes if "id" in obj}
    chosen = {}
    for obj in nodes:
        props = parents.get(obj.get("id"), {})
        kind = props.get("media.class")
        if kind not in ("Audio/Sink", "Audio/Source"):
            continue
        parent_id = str(props.get("device.id", ""))
        card = dict(parents.get(int(parent_id), {})) if parent_id.isdigit() else {}
        card.update(props)
        def usb_id(key):
            return str(card.get(key, "")).lower().removeprefix("0x")
        identified = (usb_id("device.vendor.id"), usb_id("device.product.id")) == ("4c4a", "4155")
        if identified or any("uacdemo" in str(card.get(key, "")).lower()
                             for key in ("node.name", "node.description", "device.description", "api.alsa.card.name")):
            chosen.setdefault(kind, obj["id"])
    return chosen


def audio(repair):
    try:
        selected = select_usb(json.loads(run("pw-dump") or "[]"))
    except (TypeError, ValueError):
        return {}
    if repair:
        for kind, node in selected.items():
            token = "@DEFAULT_AUDIO_SINK@" if kind == "Audio/Sink" else "@DEFAULT_AUDIO_SOURCE@"
            current = re.search(r"\bid\s+(\d+),", run("wpctl", "inspect", token))
            if not current or current.group(1) != str(node):
                run("wpctl", "set-default", str(node))
    return selected


def healthy(path):
    try:
        request = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with request.open("http://127.0.0.1:18866" + path, timeout=3) as response:
            return json.load(response)
    except (OSError, ValueError, urllib.error.URLError):
        return None


def sys_value(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def main():
    report = "--report" in sys.argv
    devices = audio(not report)
    health = healthy("/api/health")
    if report:
        result = {"api":health, "ready":healthy("/api/ready"), "usb_audio":devices,
                  "camera_paths":[str(p) for p in Path("/dev/v4l/by-id").glob("*")],
                  "temperature_millicelsius":sys_value("/sys/class/thermal/thermal_zone0/temp"),
                  "power_throttle_flags":run("vcgencmd","get_throttled").strip() or None,
                  "disk_free_bytes":os.statvfs(Path.home()).f_bavail * os.statvfs(Path.home()).f_frsize,
                  "available_memory":next((s for s in (sys_value("/proc/meminfo") or "").splitlines()
                                           if s.startswith("MemAvailable:")), None)}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    # Three independent probes distinguish a wedged listener from an update or short restart.
    if run("systemctl","--user","is-active","laozhou-backend.service").strip() != "active":
        return
    marker = Path(os.environ["XDG_RUNTIME_DIR"]) / "laozhou-health-misses"
    if health is not None:
        marker.unlink(missing_ok=True)
    else:
        raw = sys_value(marker) or "0"
        count = int(raw) + 1 if raw.isdigit() else 1
        if count >= 3:
            print("Local HTTP health timed out in three probes; restarting the backend.")
            run("systemctl", "--user", "--no-block", "restart", "laozhou-backend.service")
            marker.unlink(missing_ok=True)
        else:
            marker.write_text(str(count))


if __name__ == "__main__":
    main()
