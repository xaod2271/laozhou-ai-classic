"""Download and validate the two public OpenCV Zoo weights for the classic release."""
import hashlib
import shutil
import tempfile
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1] / "device/vision/face_models"
REVISION = "48b10fa505aeb51fbd127fc60a5c660040e823b7"
BASE_URL = f"https://media.githubusercontent.com/media/opencv/opencv_zoo/{REVISION}/models"
MODELS = (
    ("face_detection_yunet", "face_detection_yunet_2023mar.onnx",
     "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"),
    ("face_recognition_sface", "face_recognition_sface_2021dec.onnx",
     "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"),
)


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    for folder, name, expected in MODELS:
        target = ROOT / name
        if target.is_file() and checksum(target) == expected:
            print(f"Verified {name}")
            continue
        with tempfile.TemporaryDirectory(dir=ROOT) as work:
            pending = Path(work) / name
            with urlopen(f"{BASE_URL}/{folder}/{name}", timeout=90) as source, pending.open("wb") as sink:
                shutil.copyfileobj(source, sink)
            if checksum(pending) != expected:
                raise ValueError(f"SHA-256 mismatch for {name}")
            pending.replace(target)
        print(f"Verified {name}")


if __name__ == "__main__":
    main()
