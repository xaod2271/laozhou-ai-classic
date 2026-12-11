"""Offline checks. Set LAOZHOU_TEST_FACE to test a local consenting subject separately."""
import os
from pathlib import Path
import tempfile
import unittest

import cv2
import numpy as np

from backend.storage.people_store import PeopleStore
from device.vision.presence import detect_faces, open_detector
from device.vision.recognizer import FaceRecognizer, decode_camera_jpeg, match_face


def jpeg(image):
    ok, encoded = cv2.imencode(".jpg", image)
    assert ok
    return encoded.tobytes()


class StoreChecks(unittest.TestCase):
    def test_consent_isolation_and_restart(self):
        unit_vectors = np.eye(128, dtype=np.float32)
        photo = jpeg(np.zeros((112, 112, 3), dtype=np.uint8))
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "private.db"
            store = PeopleStore(file)
            with self.assertRaises(PermissionError):
                store.register("测试", unit_vectors[0], photo, consent=False)
            self.assertEqual(store.features(), [])
            a = store.register("访客", unit_vectors[0], photo, consent=True)
            b = store.register("访客", unit_vectors[1], photo, consent=True)
            again = PeopleStore(file)
            self.assertFalse(file.stat().st_mode & 0o077)
            self.assertNotEqual(a, b)
            self.assertTrue(again.rename(a, "测试昵称"))
            self.assertEqual(again.profile(a)["name"], "测试昵称")
            self.assertNotIn("vector", again.profile(a))
            self.assertEqual(match_face(unit_vectors[0], again.features()), a)
            self.assertIsNone(match_face(unit_vectors[2], again.features()))
            tied = (unit_vectors[0] + unit_vectors[1]) / np.sqrt(2)
            self.assertIsNone(match_face(tied, again.features()))
            self.assertTrue(again.delete(a))
            self.assertIsNone(again.profile(a))
            self.assertEqual([k for k, _ in store.features()], [b])

    def test_bad_image(self):
        with self.assertRaises(ValueError):
            decode_camera_jpeg(b"invalid")
        huge = b"\xff\xd8\xff\xc0\x00\x08\x08\x7f\xff\x7f\xff\x00"
        with self.assertRaises(ValueError):
            decode_camera_jpeg(huge)


class SyntheticDetectionChecks(unittest.TestCase):
    def test_geometric_frame_has_no_faces(self):
        frame = np.full((360, 640, 3), 225, np.uint8)
        cv2.rectangle(frame, (45, 160), (200, 300), (160, 75, 40), -1)
        cv2.circle(frame, (430, 100), 40, (50, 145, 120), -1)
        name, detector = open_detector()
        decoded = decode_camera_jpeg(jpeg(frame))
        self.assertEqual(len(detect_faces(decoded, name, detector)), 0)


@unittest.skipUnless(os.environ.get("LAOZHOU_TEST_FACE"),
                     "Optional face tests require LAOZHOU_TEST_FACE pointing to a consenting subject's photo")
class ModelChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = FaceRecognizer()
        path = Path(os.environ["LAOZHOU_TEST_FACE"]).expanduser()
        source = cv2.imread(str(path)) if path.is_file() else None
        if source is None:
            raise ValueError("LAOZHOU_TEST_FACE must identify a readable local front-facing portrait")
        height, width = source.shape[:2]
        scale = min(640 / width, 360 / height)
        picture = cv2.resize(source, (max(1, round(width * scale)), max(1, round(height * scale))))
        cls.avatar = np.full((360, 640, 3), 127, dtype=np.uint8)
        h, w = picture.shape[:2]
        top, left = (360 - h) // 2, (640 - w) // 2
        cls.avatar[top:top + h, left:left + w] = picture

    def test_one_face_and_lighting(self):
        source = jpeg(self.avatar)
        state, v, face = self.engine.extract(source)
        self.assertEqual(state, "single")
        self.assertIsNone(face)
        self.assertEqual(v.shape, (128,))
        alternate = cv2.convertScaleAbs(self.avatar, alpha=.93, beta=5)
        state, other, photo = self.engine.extract(jpeg(alternate), enrollment=True)
        self.assertEqual(state, "single")
        self.assertEqual(decode_camera_jpeg(photo).shape[:2], (112, 112))
        self.assertEqual(match_face(other, [("sample", v)]), "sample")

    def test_no_face_or_more_than_one(self):
        blank = np.zeros_like(self.avatar)
        self.assertEqual(self.engine.extract(jpeg(blank)), ("none", None, None))
        two = np.hstack([self.avatar, self.avatar])
        self.assertEqual(self.engine.extract(jpeg(two)), ("multiple", None, None))

    def test_low_quality_does_not_unlock(self):
        blurred = cv2.GaussianBlur(self.avatar, (61, 61), 18)
        state, vector, photo = self.engine.extract(jpeg(blurred), enrollment=True)
        self.assertIn(state, {"none", "poor"})
        self.assertIsNone(vector)
        self.assertIsNone(photo)
