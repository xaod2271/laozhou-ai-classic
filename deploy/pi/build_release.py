"""Produce a verified Pi package from a source allowlist, optionally with ARM wheels."""
import argparse
import hashlib
import io
from pathlib import Path
import re
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[2]
BASE_FILES = (
    "main.py", "requirements-device.lock", "deploy/pi/README.md",
    "frontend/index.html", "assets/avatar/listening.mp4", "assets/avatar/poster.jpg",
    "assets/avatar/使用说明.txt", "device/avatar/idle.mp4", "device/avatar/mouth.png",
    "device/avatar/track.json", "device/vision/face_models/LICENSE",
    "device/vision/face_models/LICENSE-SFace", "device/vision/face_models/SOURCES.md",
    "device/vision/face_models/face_detection_yunet_2023mar.onnx",
    "device/vision/face_models/face_recognition_sface_2021dec.onnx",
)
SOURCE_PATTERNS = ("backend/**/*.py", "device/**/*.py", "frontend/css/*.css",
                   "frontend/js/*.js", "deploy/pi/*.py", "deploy/pi/manage",
                   "deploy/pi/kiosk", "deploy/pi/autostart", "deploy/pi/graphical-session", "deploy/pi/units/laozhou-*")


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def members(root, wheels=None):
    files = {name: root / name for name in BASE_FILES}
    for pattern in SOURCE_PATTERNS:
        for path in root.glob(pattern):
            if path.is_file() and not any(part.startswith(".") for part in path.relative_to(root).parts):
                files[path.relative_to(root).as_posix()] = path
    missing = [name for name, path in files.items() if not path.is_file()]
    if missing:
        raise ValueError("missing release files: " + ", ".join(missing))
    if wheels:
        expected = set(re.findall(r"--hash=sha256:([0-9a-f]{64})", files["requirements-device.lock"].read_text()))
        found = set()
        for path in sorted(wheels.glob("*.whl")):
            checksum = digest(path)
            if checksum in expected:
                files["wheels/" + path.name] = path
                found.add(checksum)
        if not expected or found != expected:
            raise ValueError("wheel directory does not cover the complete device lock")
    return files


def build(destination, wheels=None):
    files = members(ROOT, wheels)
    sums = "".join(f"{digest(files[name])}  {name}\n" for name in sorted(files)).encode()
    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".partial", delete=False) as tmp:
        partial = Path(tmp.name)
    try:
        with tarfile.open(partial, "w:gz", compresslevel=2) as archive:
            for name, path in sorted(files.items()):
                meta = tarfile.TarInfo("laozhou/" + name)
                meta.size = path.stat().st_size
                meta.mode = 0o755 if name in {"deploy/pi/manage", "deploy/pi/kiosk", "deploy/pi/autostart", "deploy/pi/graphical-session"} else 0o644
                with path.open("rb") as f:
                    archive.addfile(meta, f)
            meta = tarfile.TarInfo("laozhou/SHA256SUMS")
            meta.size = len(sums)
            archive.addfile(meta, io.BytesIO(sums))
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)
    print(f"{destination}  archive sha256={digest(destination)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--wheels", type=Path, help="verified CPython 3.13 ARM64 offline wheels")
    args = parser.parse_args()
    build(args.destination, args.wheels)
