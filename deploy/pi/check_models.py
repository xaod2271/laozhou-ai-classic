"""Exercise both packaged OpenCV DNN graphs with generated pixels and landmarks."""
import argparse
import hashlib
import json
from pathlib import Path
from time import perf_counter

import cv2
import numpy as np


def check(models):
    detector_model = models / "face_detection_yunet_2023mar.onnx"
    recognizer_model = models / "face_recognition_sface_2021dec.onnx"
    detector = cv2.FaceDetectorYN.create(str(detector_model), "", (320, 320), 0.80)
    recognizer = cv2.FaceRecognizerSF.create(str(recognizer_model), "")
    yy, xx = np.indices((320, 320))
    image = np.stack([xx % 256, yy % 256, (xx + yy) % 256], axis=-1).astype("uint8")
    started = perf_counter()
    _, faces = detector.detect(image)
    count = 0 if faces is None else len(faces)
    if count != 0:
        raise RuntimeError("YuNet unexpectedly classified generated gradients as a face")
    # Geometry is invented solely to exercise alignment and embedding on this CPU.
    landmarks = np.array([60, 70, 180, 180, 116, 132, 196, 132, 156, 162,
                          124, 202, 188, 202, 1], dtype=np.float32)
    aligned = recognizer.alignCrop(image, landmarks)
    embedding = recognizer.feature(aligned)
    if embedding.shape != (1, 128) or not np.isfinite(embedding).all():
        raise RuntimeError("Invalid SFace embedding")
    match = recognizer.match(embedding, embedding, cv2.FaceRecognizerSF_FR_COSINE)
    if match < 0.999:
        raise RuntimeError(f"SFace self comparison failed: {match}")
    result = {"opencv": cv2.__version__, "synthetic_frame_detections": count,
              "synthetic_embedding_dimensions": int(embedding.size), "self_cosine": float(match),
              "first_inference_ms": round(1000 * (perf_counter() - started), 1)}
    for path in (detector_model, recognizer_model):
        with path.open("rb") as stream:
            result[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model_directory", type=Path)
    print(json.dumps(check(parser.parse_args().model_directory), indent=2))
