"""Private, local enrollment data. Public profile reads never include biometrics."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

import numpy as np

from device.vision.recognizer import MODEL_SHA256, normalized_feature


def clean_name(name):
    if not isinstance(name, str):
        raise ValueError("请输入姓名或昵称")
    name = name.strip()
    if not 1 <= len(name) <= 40 or not name.isprintable():
        raise ValueError("姓名或昵称需要 1 到 40 个可显示字符")
    return name


class PeopleStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with self._db(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS people(
                person_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                face_model TEXT NOT NULL,
                vector BLOB NOT NULL,
                photo BLOB NOT NULL,
                consent_at TEXT NOT NULL
            )""")

    @contextmanager
    def _db(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("PRAGMA secure_delete=ON")
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db

    def register(self, name, vector, photo, *, consent):
        if consent is not True:
            raise PermissionError("需要当前访客明确同意保存人脸")
        name = clean_name(name)
        feature = normalized_feature(vector).astype("<f4")
        if not isinstance(photo, bytes) or not photo.startswith(b"\xff\xd8") or len(photo) > 65536:
            raise ValueError("需要本次同意后采集的人脸照片")
        person_id = str(uuid4())
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._db(write=True) as db:
            db.execute("INSERT INTO people VALUES(?,?,?,?,?,?)",
                       (person_id, name, MODEL_SHA256, feature.tobytes(), photo, timestamp))
        return person_id

    def features(self):
        with self._db() as db:
            rows = db.execute("SELECT person_id,vector FROM people WHERE face_model=?", (MODEL_SHA256,))
            return [(row["person_id"], normalized_feature(np.frombuffer(row["vector"], dtype="<f4")))
                    for row in rows]

    def profile(self, person_id):
        with self._db() as db:
            row = db.execute("SELECT person_id,name,consent_at FROM people WHERE person_id=?",
                             (person_id,)).fetchone()
            return dict(row) if row is not None else None

    def rename(self, person_id, name):
        with self._db(write=True) as db:
            return bool(db.execute("UPDATE people SET name=? WHERE person_id=?",
                                   (clean_name(name), person_id)).rowcount)

    def delete(self, person_id):
        with self._db(write=True) as db:
            return bool(db.execute("DELETE FROM people WHERE person_id=?", (person_id,)).rowcount)
