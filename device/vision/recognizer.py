"""Local YuNet detection and SFace cosine matching for a single desktop visitor."""
import hashlib
import struct
import threading
from pathlib import Path

import cv2
import numpy as np

from device.vision.presence import detect_face_details, open_detector, prepare_frame


MODEL = "face_recognition_sface_2021dec.onnx"
MODEL_SHA256 = "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"
MIN_SIMILARITY = 0.50
MIN_MARGIN = 0.10
MAX_JPEG_BYTES = 1024 * 1024


def decode_camera_jpeg(data):
    """Read dimensions before allowing native decoding of a camera frame."""
    if len(data) > MAX_JPEG_BYTES or not data.startswith(b"\xff\xd8"):
        raise ValueError("请提交不超过 1 MB 的摄像头 JPEG 画面")
    pos = 2
    while pos + 4 <= len(data) and data[pos] == 0xff:
        while pos < len(data) and data[pos] == 0xff:
            pos += 1
        if pos + 3 > len(data):
            break
        marker = data[pos]
        pos += 1
        size = int.from_bytes(data[pos:pos + 2], "big")
        if size < 2 or pos + size > len(data) or marker in (0xd9, 0xda):
            break
        if marker in (0xc0, 0xc1, 0xc2) and size >= 8:
            height, width = struct.unpack_from(">HH", data, pos + 3)
            if not (1 <= width <= 2560 and 1 <= height <= 2560 and width * height <= 2560 * 1600):
                raise ValueError("摄像头画面尺寸超出范围")
            image = cv2.imdecode(np.frombuffer(data, np.uint8),
                                  cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
            if image is not None and image.shape[:2] == (height, width):
                return image
            break
        pos += size
    raise ValueError("摄像头 JPEG 画面不完整")


def normalized_feature(values):
    vector = np.asarray(values, dtype=np.float32).reshape(-1)
    if vector.size != 128 or not np.isfinite(vector).all():
        raise ValueError("无效的人脸特征")
    length = float(np.linalg.norm(vector))
    if not np.isfinite(length) or length < 1e-8:
        raise ValueError("无效的人脸特征长度")
    return vector / length


def match_face(vector, candidates):
    scores = []
    probe = normalized_feature(vector)
    for person_id, reference in candidates:
        score = float(np.dot(probe, reference))
        scores.append((score, person_id))
    scores.sort(reverse=True)
    if not scores or scores[0][0] < MIN_SIMILARITY:
        return None
    if len(scores) > 1 and scores[0][0] - scores[1][0] < MIN_MARGIN:
        return None
    return scores[0][1]


class FaceRecognizer:
    def __init__(self):
        path = Path(__file__).with_name("face_models") / MODEL
        try:
            with path.open("rb") as file:
                valid = hashlib.file_digest(file, "sha256").hexdigest() == MODEL_SHA256
            if not valid:
                raise RuntimeError("SFace 模型文件校验失败，请恢复模型文件后重新启用摄像头。")
            name, self.detector = open_detector()
            if name != "YuNet":
                raise RuntimeError("缺少用于对齐人脸的 YuNet 检测模型。")
            self.model = cv2.FaceRecognizerSF.create(str(path), "")
        except (OSError, cv2.error) as exc:
            raise RuntimeError("本地人脸模型未能加载，请检查模型文件。") from exc
        self.lock = threading.Lock()

    def extract(self, jpeg, *, enrollment=False):
        frame = prepare_frame(decode_camera_jpeg(jpeg))
        with self.lock:
            faces = detect_face_details(frame, self.detector)
            if faces is None or not len(faces):
                return "none", None, None
            if len(faces) != 1:
                return "multiple", None, None
            face = faces[0]
            x, y, width, height = face[:4]
            if (not np.isfinite(face).all() or min(width, height) < 64 or face[14] < 0.88
                    or x < 0 or y < 0 or x + width > frame.shape[1] or y + height > frame.shape[0]):
                return "poor", None, None
            eyes = face[4:8].reshape(2, 2)
            if np.linalg.norm(eyes[0] - eyes[1]) < width * 0.25:
                return "poor", None, None
            aligned = self.model.alignCrop(frame, face)
            gray = cv2.cvtColor(aligned, cv2.COLOR_BGR2GRAY)
            if not (35 <= gray.mean() <= 225) or cv2.Laplacian(gray, cv2.CV_64F).var() < 30:
                return "poor", None, None
            vector = normalized_feature(self.model.feature(aligned))
        photo = None
        if enrollment:
            ok, encoded = cv2.imencode(".jpg", aligned, [cv2.IMWRITE_JPEG_QUALITY, 90])
            if not ok:
                raise RuntimeError("登记照片编码失败，请重新采集。")
            photo = encoded.tobytes()
        return "single", vector, photo
