import json
import sqlite3
import tempfile
import unittest
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from backend.storage.personal_memory import PersonalMemory


class TestPersonalMemory(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "identity.sqlite3"
        self.mem = PersonalMemory(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE people(person_id TEXT PRIMARY KEY)")
            db.executemany("INSERT INTO people VALUES(?)", [("a",), ("b",)])
            db.commit()

    def save(self, person, question, answer="听到了。"):
        return self.mem.remember(person, question, answer, consent=True)

    def test_consent_identity_separation_and_restart(self):
        for consent in (False, None, 1, "可以"):
            with self.assertRaises(PermissionError):
                self.mem.remember("a", "我要搬家。", "", consent=consent)
        self.assertEqual(self.mem.list("a"), [])
        memory_id = self.save("a", "家里的装修进度到了铺地板。", "选好了地板吗？")
        self.save("b", "我的旅行目的地是舟山。")
        self.mem = PersonalMemory(self.path)
        greeting = self.mem.recall("a", "")
        self.assertIn("装修", greeting["summaries"][0]["text"])
        self.assertNotIn("舟山", str(greeting))
        self.assertEqual(greeting["turns"][0]["memory_id"], memory_id)
        self.assertFalse(self.mem.update("b", memory_id, "窜改", "", consent=True))
        self.assertFalse(self.mem.delete("b", memory_id))
        with self.assertRaises(sqlite3.IntegrityError):
            self.save("unknown", "今天有点累。")

    def test_targeted_search_and_bounded_prompt(self):
        self.save("a", "天台的番茄苗发芽。", "浇水了吗？")
        for i in range(25):
            self.save("a", f"工作记录编号{i}。")
        targeted = self.mem.recall("a", "番茄苗长得怎么样？")
        self.assertEqual(targeted["turns"][0]["question"], "天台的番茄苗发芽。")
        self.assertNotIn("工作记录", str(targeted))
        recent = self.mem.recall("a")
        self.assertLessEqual(len(recent["facts"]), 6)
        self.assertLessEqual(len(recent["turns"]), 2)
        self.assertLessEqual(len(recent["summaries"]), 4)

    def test_correction_or_deletion_cannot_resurrect_stale_replies(self):
        self.save("a", "我住在北京。我的猫叫雪球。", "下回接着聊北京吧。")
        self.save("b", "我住在厦门。")
        updated = self.save("a", "我现在住在上海。")
        active = json.dumps(self.mem.recall("a"), ensure_ascii=False)
        self.assertNotIn("北京", active)
        self.assertIn("上海", active)
        self.assertIn("雪球", active)
        self.assertTrue(self.mem.delete("a", updated))
        self.assertFalse(self.mem.recall("a","北京")["turns"])
        self.assertNotIn("上海", str(self.mem.recall("a")))
        self.assertIn("厦门", str(self.mem.recall("b")))
        # An original transcript is still available to its owner unless explicitly deleted.
        self.assertIn("北京", self.mem.list("a")[0]["question"])

    def test_manual_edit_and_cascading_purge(self):
        memory_id = self.save("a", "最近在试制手工陶器。")
        self.assertTrue(self.mem.update("a", memory_id, "最近在学习木工。", "好的。", consent=True))
        self.assertNotIn("陶器", str(self.mem.recall("a")))
        self.assertEqual(self.mem.list("a")[0]["memory_id"], memory_id)
        self.save("b", "我住在成都。")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("DELETE FROM people WHERE person_id='a'")
            db.commit()
            for table in ("personal_turns", "personal_facts", "personal_terms"):
                self.assertEqual(0, db.execute(f"SELECT count(*) FROM {table} WHERE person_id='a'").fetchone()[0])
        self.assertEqual(len(self.mem.list("b")), 1)
        self.assertEqual(self.mem.clear("b"), 1)
        self.assertFalse(self.mem.recall("b")["facts"])

    def test_calendar_scope_and_idempotent_turn(self):
        identifier = str(uuid4())
        first = self.mem.remember("a", "我的猫叫点点。", "", consent=True, turn_id=identifier)
        self.assertEqual(first, identifier)
        self.assertEqual(first, self.mem.remember("a", "我的猫叫点点。", "", consent=True, turn_id=identifier))
        with self.assertRaises(ValueError):
            self.mem.remember("b", "我的猫叫点点。", "", consent=True, turn_id=identifier)
        second = self.save("a", "晚上打羽毛球。")
        other = self.save("b", "重新练习大提琴。")
        today = self.mem.list("b")[0]["day"]
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE personal_turns SET saved_at='2020-01-01T23:45:00+08:00' WHERE memory_id=?", (first,))
            db.commit()
        self.assertEqual(self.mem.days("a"), [{"day":today,"count":1},{"day":"2020-01-01","count":1}])
        self.assertEqual([r["id"] for r in self.mem.for_day("a","2020-01-01")], [first])
        self.assertEqual(self.mem.delete_day("a",today,first), [])
        self.assertEqual(self.mem.delete_day("a",today,other), [])
        self.assertEqual(self.mem.delete_day("a",today), [second])
        self.assertEqual([r["id"] for r in self.mem.for_day("b",today)], [other])
        self.assertNotIn("羽毛球",str(self.mem.recall("a")))
        self.assertEqual(self.mem.delete_day("a","2020-01-01",first), [first])


    def test_concurrent_repeats_do_not_create_duplicate_facts(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: self.save("a", "我住在南京。"), range(8)))
        self.assertEqual(len(set(results)), 1)
        self.save("a", "我住在南京。", "好的，很高兴认识你。")
        self.assertEqual([v["text"] for v in self.mem.recall("a")["facts"]], ["我住在南京。"])


if __name__ == "__main__":
    unittest.main()
