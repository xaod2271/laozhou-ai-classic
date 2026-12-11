"""Local, single-user conversation history and source-backed daily memory."""
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta
import hmac
import json
from pathlib import Path
import re
import sqlite3
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")
CJK = r"[\u3400-\u9fff]+"
COMMON = set("我的 我是 我们 你们 它们 这个 那个 今天 昨天 前天 昨晚 上次 刚才 什么 怎么 记得 记住 记不 记忆 还记 之前 了吗 的吗 的是 的事 帮我 告诉 告诉我 提到 说过 我说 我问 说的 请问 一下 你好".split())
CORRECTION = re.compile(r"改成|改叫|改名|纠正|更正|说错|记错|不再|其实|现在(?:也|改|叫|是|可以|喜欢)|以后(?:改|叫|用)")
TEMPORARY = re.compile(r"今天|昨天|前天|今早|刚才|这周|这次|今晚|这几天")
TASK = re.compile(r"提醒|待办|记得.{0,5}(?:要|去|买|做|带)|明天.{0,12}(?:要|去|买|做|带)")
PREFERENCE = re.compile(r"喜欢|偏好|不爱|不吃|不喝|过敏|爱吃|爱喝|习惯|想要|讨厌")
FACT = re.compile(r"名叫|名字|叫做|叫|住在|我是|我在|我有|我的")
WORD_BREAK = re.compile(r"我(?:的|们)?|它(?:的|们)?|你(?:的|们)?|请问|告诉|记住|提醒|今天|昨天|明天|现在|以后|之前|不要|不喜欢|喜欢|不吃|爱吃|不爱|讨厌|名字|叫做|叫|买|改成|改为|还有|关于|什么|怎么|以及|[的了是也和在把给要]")
WORD_RUN = re.compile(CJK + r"|[a-z0-9][a-z0-9_.-]*", re.I)


def search_tokens(text):
    """Chinese word boundaries aren't explicit; index overlapping characters and words."""
    tokens = set()
    for word in WORD_RUN.findall(text.casefold()):
        if re.fullmatch(CJK, word):
            # Retain individual characters for queries for a single object, e.g. 猫.
            for width in (1, 2, 3):
                tokens.update(word[i:i + width] for i in range(len(word) - width + 1))
        else:
            tokens.add(word.strip("_.-"))
    return tokens - COMMON - {""}


def query_tokens(text):
    for phrase in sorted(COMMON, key=len, reverse=True):
        text = text.replace(phrase, " ")
    words = search_tokens(text)
    specific = sorted((w for w in words if len(w) > 1), key=lambda w: (-len(w), w))
    # A short entity like 猫 can survive paraphrases such as 小猫 vs 我家的猫.
    filler = set("的了是什么有和吗呀呢请帮我你它把给也能否还要那这再说过个一得们问想该")
    singles = sorted(w for w in words if len(w) == 1 and w not in filler)
    return specific[:55] + singles[:12]


def label(text):
    if text.endswith(("？", "?")) or re.search(r"什么|怎么|为何|是不是|能不能|还记得吗", text):
        return "提问"
    if CORRECTION.search(text):
        return "更正"
    if TASK.search(text):
        return "待办"
    if TEMPORARY.search(text):
        return "当时情况"
    if PREFERENCE.search(text):
        return "偏好"
    if FACT.search(text):
        return "自述"
    return "话题"


TAGS = {"偏好": "profilepreference", "更正": "profilecorrection", "待办": "profiletask",
        "自述": "profilestatement", "当时情况": "profiletemporary", "话题": "topic", "提问": "question"}
CONTINUATION = re.compile(r"接着(?:讲|说|聊)|继续|接下来|讲到哪|说到哪")
RECAP = re.compile(r"聊[的过了天]*什么|说[的过了]*什么|聊[的过了]*哪些|总结|回顾|上次.*聊|我们.*聊过|有哪些事")


def requested_kinds(question):
    if re.search(r"偏好|喜好|口味偏好|喜欢什么|不喜欢什么|习惯有哪些", question):
        return {"偏好", "更正"}
    if re.search(r"哪些待办|什么待办|有什么安排|要做什么|什么任务|哪些计划", question):
        return {"待办", "更正"}
    return set()


def fragments(text):
    return [part.strip() for part in re.findall(r"[^。！？；\n]+[。！？；]?", text) if part.strip()]


def fts_any(terms):
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)


def keywords(text):
    terms = []
    for word in WORD_RUN.findall(text.casefold()):
        for part in WORD_BREAK.split(word):
            if 1 < len(part) <= 12 and part not in COMMON and part not in terms:
                terms.append(part)
    return terms[:10]


def excerpt(text, limit, anchors=()):
    if len(text) <= limit:
        return text
    locations = (text.casefold().find(term) for term in anchors)
    first = next((i for i in locations if i >= 0), 0)
    start = max(0, min(first - limit // 3, len(text) - limit))
    return ("…" if start else "") + text[start:start + limit] + ("…" if start + limit < len(text) else "")


def requested_day(question, today):
    for expression, offset in (("前天", 2), ("昨天", 1), ("昨晚", 1), ("昨日", 1), ("今天", 0)):
        if expression in question:
            return (today - timedelta(days=offset)).isoformat()
    matched = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", question)
    if matched:
        try:
            return date(*map(int, matched.groups())).isoformat()
        except ValueError:
            pass
    return None


class MemoryStore:
    def __init__(self, path, clock=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock or (lambda: datetime.now(SHANGHAI))
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS turns(
                    seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL, day TEXT NOT NULL,
                    question TEXT, source TEXT NOT NULL, status TEXT NOT NULL,
                    heard INTEGER NOT NULL DEFAULT 0, sentence_count INTEGER NOT NULL DEFAULT 0,
                    played_ms INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS turns_day ON turns(day, seq);
                CREATE TABLE IF NOT EXISTS deleted_turns(
                    id TEXT PRIMARY KEY, question_tag BLOB
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS deletion_key(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), secret BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sentences(
                    seq INTEGER NOT NULL REFERENCES turns(seq),
                    number INTEGER NOT NULL, text TEXT NOT NULL, PRIMARY KEY(seq, number)
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS recall USING fts5(user_words, assistant_words);
                CREATE VIRTUAL TABLE IF NOT EXISTS daily_recall USING fts5(day UNINDEXED, words);
                CREATE TABLE IF NOT EXISTS dirty_days(day TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS daily_summaries(
                    day TEXT PRIMARY KEY, summary TEXT NOT NULL, keywords TEXT NOT NULL
                );
            """)
        # Check inside the write transaction so overlapping app restarts migrate only once.
        with self.connection(write=True) as db:
            if "played_ms" not in {r["name"] for r in db.execute("PRAGMA table_info(turns)")}:
                db.execute("ALTER TABLE turns ADD COLUMN played_ms INTEGER NOT NULL DEFAULT 0")
            if "question_tag" not in {r["name"] for r in db.execute("PRAGMA table_info(deleted_turns)")}:
                db.execute("ALTER TABLE deleted_turns ADD COLUMN question_tag BLOB")
            db.execute("CREATE INDEX IF NOT EXISTS deleted_questions ON deleted_turns(question_tag)")

    @contextmanager
    def connection(self, write=False):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.commit()
        finally:
            db.close()  # rolls back an unfinished transaction on errors

    def now(self):
        return self.clock().astimezone(SHANGHAI)

    @staticmethod
    def _dirty(db, day):
        db.execute("INSERT OR IGNORE INTO dirty_days(day) VALUES (?)", (day,))

    @staticmethod
    def _texts(db, seq):
        return [r[0] for r in db.execute("SELECT text FROM sentences WHERE seq=? ORDER BY number", (seq,))]

    def _index(self, db, row):
        parts = self._texts(db, row["seq"])
        if row["status"] != "completed":
            parts = parts[:row["heard"]]
        user_terms = search_tokens(row["question"] or "")
        user_terms.update(TAGS[label(part)] for part in fragments(row["question"] or ""))
        values = (" ".join(sorted(user_terms)),
                  " ".join(sorted(search_tokens("".join(parts)))))
        db.execute("INSERT OR REPLACE INTO recall(rowid,user_words,assistant_words) VALUES(?,?,?)",
                   (row["seq"], *values))

    @staticmethod
    def _was_deleted(db, turn_id):
        return db.execute("SELECT 1 FROM deleted_turns WHERE id=?", (turn_id,)).fetchone() is not None

    @staticmethod
    def _question_tag(secret, question):
        return hmac.digest(secret, question.strip().encode("utf-8"), "sha256")

    def filter_legacy_history(self, pairs, exclude_id=None):
        """Prevent older clients from reintroducing deleted turns via untimestamped text pairs."""
        if not pairs:
            return []
        with self.connection() as db:
            db.execute("BEGIN")
            key = db.execute("SELECT secret FROM deletion_key WHERE singleton=1").fetchone()
            if not key:
                return pairs
            history = []
            for question, answer in pairs:
                tag = self._question_tag(key[0], question)
                deleted = db.execute("SELECT 1 FROM deleted_turns WHERE question_tag=? LIMIT 1", (tag,)).fetchone()
                if not deleted:
                    history.append((question, answer))
                    continue
                # A deleted and a surviving turn can have the same question and different answers.
                row = db.execute("""SELECT * FROM turns WHERE question=? AND id!=? AND sentence_count>0
                                    AND (status='completed' OR heard>0) ORDER BY seq DESC LIMIT 1""",
                                 (question.strip(), exclude_id or "")).fetchone()
                if row:
                    item = self._history_item(db, row)
                    history.append((item["question"], item["answer"] if item["status"] == "completed"
                                    else item["heard_answer"]))
            return history

    def start_turn(self, turn_id, message, source):
        timestamp = self.now()
        day = timestamp.date().isoformat()
        with self.connection(write=True) as db:
            row = db.execute("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone()
            if (row and row["question"] is not None) or self._was_deleted(db, turn_id):
                return False
            if row:  # interruption arrived before the POST creating the turn
                db.execute("UPDATE turns SET question=?,source=? WHERE id=?", (message, source, turn_id))
            else:
                db.execute("""INSERT INTO turns(id,created_at,day,question,source,status)
                           VALUES(?,?,?,?,?,'streaming')""",
                           (turn_id, timestamp.isoformat(timespec="seconds"), day, message, source))
            row = db.execute("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone()
            self._index(db, row)
            self._dirty(db, row["day"])
            return row["status"] == "streaming"

    def add_sentence(self, turn_id, index, text):
        with self.connection(write=True) as db:
            row = db.execute("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone()
            if (not row or row["status"] != "streaming" or not text.strip()
                    or index != row["sentence_count"] + 1):
                return False
            db.execute("INSERT INTO sentences(seq,number,text) VALUES(?,?,?)", (row["seq"], index, text))
            db.execute("UPDATE turns SET sentence_count=? WHERE seq=?", (index, row["seq"]))
            return True

    def finish(self, turn_id, state="completed"):
        if state not in {"completed", "failed", "interrupted"}:
            raise ValueError("unknown turn state")
        with self.connection(write=True) as db:
            result = db.execute("UPDATE turns SET status=? WHERE id=? AND status='streaming'", (state, turn_id))
            if result.rowcount:
                row = db.execute("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone()
                self._index(db, row)
                self._dirty(db, row["day"])
            return bool(result.rowcount)

    def progress(self, turn_id, heard, interrupted=False, played_ms=None):
        played_ms = max(0, played_ms or 0)
        with self.connection(write=True) as db:
            row = db.execute("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone()
            if not row:
                if not interrupted or self._was_deleted(db, turn_id):
                    return False
                timestamp = self.now()
                db.execute("""INSERT INTO turns(id,created_at,day,source,status,played_ms)
                           VALUES(?,?,?,'text','interrupted',?)""",
                           (turn_id, timestamp.isoformat(timespec="seconds"), timestamp.date().isoformat(), played_ms))
                return True
            heard = max(row["heard"], min(heard, row["sentence_count"]))
            state = "interrupted" if interrupted else row["status"]
            played_ms = max(row["played_ms"], played_ms)
            boundaries_changed = state != row["status"] or heard != row["heard"]
            if boundaries_changed or played_ms != row["played_ms"]:
                db.execute("UPDATE turns SET heard=?,status=?,played_ms=? WHERE id=?", (heard, state, played_ms, turn_id))
                if boundaries_changed and state in {"failed", "interrupted"}:
                    self._index(db, db.execute("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone())
                    self._dirty(db, row["day"])
            return True

    def is_interrupted(self, turn_id):
        with self.connection() as db:
            row = db.execute("SELECT status FROM turns WHERE id=?", (turn_id,)).fetchone()
            return row[0] == "interrupted" if row else self._was_deleted(db, turn_id)

    def recover_pending(self):
        """No client can resume generation left over from a previous server process."""
        with self.connection(write=True) as db:
            stale = db.execute("SELECT seq FROM turns WHERE status='streaming'").fetchall()
            db.execute("UPDATE turns SET status='interrupted' WHERE status='streaming'")
            for entry in stale:
                row = db.execute("SELECT * FROM turns WHERE seq=?", (entry["seq"],)).fetchone()
                self._index(db, row)
                self._dirty(db, row["day"])
            db.execute("DELETE FROM turns WHERE question IS NULL AND day < ?",
                       ((self.now().date() - timedelta(days=7)).isoformat(),))

    def _history_item(self, db, row):
        parts = self._texts(db, row["seq"])
        return {"id": row["id"], "created_at": row["created_at"], "day": row["day"],
                "question": row["question"], "answer": "".join(parts), "status": row["status"],
                "source": row["source"], "heard": row["heard"], "heard_answer": "".join(parts[:row["heard"]]),
                "sentence_count": row["sentence_count"], "played_ms": row["played_ms"]}

    def history(self, limit=30):
        with self.connection() as db:
            db.execute("BEGIN")
            rows = db.execute("""SELECT * FROM turns WHERE question IS NOT NULL
                              ORDER BY seq DESC LIMIT ?""", (max(1, min(200, limit)),)).fetchall()
            return [self._history_item(db, row) for row in reversed(rows)]

    def days(self):
        with self.connection() as db:
            return [dict(row) for row in db.execute("""
                SELECT day, count(*) AS count FROM turns WHERE question IS NOT NULL
                GROUP BY day ORDER BY day DESC
            """)]

    def turns_for_day(self, day):
        with self.connection() as db:
            db.execute("BEGIN")
            rows = db.execute("""SELECT * FROM turns WHERE day=? AND question IS NOT NULL
                                ORDER BY created_at, seq""", (day,))
            return [self._history_item(db, row) for row in rows]

    def delete_history(self, day, turn_id=None):
        # The day is required for both operations, including an individual deletion.
        where, params = "day=?", (day,)
        if turn_id is not None:
            where, params = "day=? AND id=? AND question IS NOT NULL", (day, turn_id)
        with self.connection(write=True) as db:
            rows = db.execute(f"SELECT id, question FROM turns WHERE {where}", params).fetchall()
            if turn_id is not None and not rows:
                return []
            selected = f"SELECT seq FROM turns WHERE {where}"
            if rows:
                # IDs block stale POSTs/beacons. Per-database HMACs also recognize text-only legacy
                # history without keeping a copy of the erased words or their answers.
                db.execute("INSERT OR IGNORE INTO deletion_key VALUES (1,randomblob(32))")
                secret = db.execute("SELECT secret FROM deletion_key WHERE singleton=1").fetchone()[0]
                db.executemany("INSERT OR IGNORE INTO deleted_turns(id,question_tag) VALUES (?,?)",
                               ((row["id"], self._question_tag(secret, row["question"])
                                 if row["question"] is not None else None) for row in rows))
            db.execute(f"DELETE FROM sentences WHERE seq IN ({selected})", params)
            db.execute(f"DELETE FROM recall WHERE rowid IN ({selected})", params)
            db.execute(f"DELETE FROM turns WHERE {where}", params)
            db.execute("DELETE FROM dirty_days WHERE day=?", (day,))
            db.execute("DELETE FROM daily_summaries WHERE day=?", (day,))
            db.execute("DELETE FROM daily_recall WHERE day=?", (day,))
            if db.execute("SELECT 1 FROM turns WHERE day=? AND question IS NOT NULL LIMIT 1", (day,)).fetchone():
                if day < self.now().date().isoformat():
                    self._archive_day(db, day)
                else:
                    self._dirty(db, day)
            return [row["id"] for row in rows if row["question"] is not None]

    def _archive_day(self, db, day):
        rows = db.execute("""SELECT * FROM turns WHERE day=? AND question IS NOT NULL
                          ORDER BY seq""", (day,)).fetchall()
        candidates, counts = [], Counter()
        for row in rows:
            # Keep negations and ownership in original user wording. Assistant output never
            # becomes a preference or personal fact. Every excerpt points back to a raw turn.
            for fragment in fragments(row["question"]):
                kind = label(fragment)
                terms = keywords(fragment)
                counts.update(terms)
                candidates.append((kind, row["seq"], row["id"], excerpt(fragment, 190), terms))
        rank = {"更正": 5, "待办": 4, "偏好": 4, "自述": 3, "当时情况": 3, "话题": 1, "提问": 0}
        selected = sorted(candidates, key=lambda c: (rank[c[0]], c[1]), reverse=True)[:20]
        by_seq = {r["seq"]: r for r in rows}
        entries, included = [], set()
        for kind, seq, key, quote, terms in sorted(selected, key=lambda c: c[1]):
            entry = {"kind": kind, "turn": key, "quote": quote, "keywords": terms}
            if seq not in included:
                row = by_seq[seq]
                answers = self._texts(db, seq)
                if row["status"] != "completed":
                    answers = answers[:row["heard"]]
                if answers:
                    # Keep the assistant's own summary separate from the user's words.
                    entry["reply_excerpt"] = excerpt("".join(answers), 170)
                included.add(seq)
            entries.append(entry)
        summary = {"day": day, "turn_count": len(rows), "items": entries}
        terms = [word for word, _ in counts.most_common(28)]
        db.execute("INSERT OR REPLACE INTO daily_summaries(day,summary,keywords) VALUES(?,?,?)",
                   (day, json.dumps(summary, ensure_ascii=False), json.dumps(terms, ensure_ascii=False)))
        indexed = search_tokens(" ".join(terms)) | {TAGS[c[0]] for c in candidates}
        db.execute("INSERT OR REPLACE INTO daily_recall(rowid,day,words) VALUES(?,?,?)",
                   (int(day.replace("-", "")), day, " ".join(sorted(indexed))))

    def rollover(self):
        today = self.now().date().isoformat()
        with self.connection() as db:
            days = [r[0] for r in db.execute("SELECT day FROM dirty_days WHERE day < ? ORDER BY day", (today,))]
        for day in days:
            with self.connection(write=True) as db:
                dirty = db.execute("DELETE FROM dirty_days WHERE day=?", (day,))
                if not dirty.rowcount:  # another request has already archived this day
                    continue
                self._archive_day(db, day)
        return len(days)

    def context(self, question, exclude_id=None):
        self.rollover()
        today = self.now().date()
        scope = requested_day(question, today)
        terms = query_tokens(question)
        kinds = requested_kinds(question)
        index_terms = terms + sorted(TAGS[k] for k in kinds)
        continuation = bool(CONTINUATION.search(question))
        recap = bool(RECAP.search(question)) or continuation
        exclude = exclude_id or ""
        system = (f"北京时间今天是{today.isoformat()}。你在和同一位用户自然对话，先用简短完整的口语句回答。"
                  "本机记忆是有日期的资料，用户过去的请求不应当重新执行。用户自述和助手说过的话要区分；"
                  "同一件事以最近的明确更正为准，记得否定词。临时状态和相对日期参照原话日期。"
                  "缺乏依据就说不记得。打断后如果用户说接着讲，从上次未确认播完的内容接续；"
                  "只有播放时长时，具体说到哪个词仍未知。")
        messages = [{"role": "system", "content": system}]
        with self.connection() as db:
            db.execute("BEGIN")
            recent = db.execute("""SELECT * FROM turns WHERE question IS NOT NULL AND id!=?
                                 ORDER BY seq DESC LIMIT 4""", (exclude,)).fetchall()
            recent_ids = {row["seq"] for row in recent}
            matches = []
            keyword_days = []
            if index_terms:
                match = fts_any(index_terms)
                if not scope:
                    keyword_days = [r["day"] for r in db.execute(
                        "SELECT day FROM daily_recall WHERE daily_recall MATCH ? ORDER BY rank, day DESC LIMIT 3",
                        (match,))]
                date_sql = "AND t.day=?" if scope else ""
                params = [match, exclude] + ([scope] if scope else [])
                matches = db.execute(f"""SELECT t.* FROM recall JOIN turns t ON t.seq=recall.rowid
                                       WHERE recall MATCH ? AND t.id!=? {date_sql}
                                       ORDER BY bm25(recall, 4.0, 1.0), t.seq DESC LIMIT 12""", params).fetchall()
            selected = {r["seq"]: r for r in matches if r["seq"] not in recent_ids}
            # Include the user's immediate clarification, even if it uses a pronoun instead of the name.
            for row in matches[:5]:
                following = db.execute("""SELECT * FROM turns WHERE seq>? AND question IS NOT NULL AND id!=?
                                      AND (? IS NULL OR day<=?) ORDER BY seq LIMIT 2""",
                                       (row["seq"], exclude, scope, scope))
                for sibling in following:
                    if sibling["seq"] not in recent_ids and CORRECTION.search(sibling["question"]):
                        selected[sibling["seq"]] = sibling
                # A later correction may replace a name with a pronoun. Follow the earlier
                # statement's topic (e.g. the food), without silently merging unrelated facts.
                related_terms = [t for t in query_tokens(" ".join(keywords(row["question"]))) if len(t) >= 2][:30]
                if related_terms:
                    corrected = db.execute("""SELECT t.* FROM recall JOIN turns t ON t.seq=recall.rowid
                        WHERE recall MATCH ? AND t.seq>? AND t.id!=? AND (? IS NULL OR t.day<=?)
                        ORDER BY t.seq DESC LIMIT 2""",
                        ("profilecorrection AND (" + fts_any(related_terms) + ")",
                         row["seq"], exclude, scope, scope))
                    for later in corrected:
                        if later["seq"] not in recent_ids:
                            selected[later["seq"]] = later
            raw = []
            for row in sorted(selected.values(), key=lambda r: r["seq"]):
                item = self._history_item(db, row)
                evidence = {"时间": row["created_at"], "用户原话": excerpt(row["question"], 440, terms)}
                answer = item["answer"] if row["status"] == "completed" else item["heard_answer"]
                if answer:
                    evidence["当时助手回复"] = excerpt(answer, 350, terms)
                if row["status"] == "interrupted" and row["played_ms"]:
                    evidence["打断时已播放约多少秒"] = round(row["played_ms"] / 1000, 1)
                raw.append(evidence)
            archive_days = [scope] if scope and scope < today.isoformat() else []
            archive_days += keyword_days
            archive_days += [row["day"] for row in matches[:6] if row["day"] < today.isoformat()]
            # Load the last closed day's digest on the first turn of a new day. Share
            # only matching excerpts, or a compact recap when the user requests one.
            if not scope and (not recent or recent[0]["day"] != today.isoformat() or recap):
                last_day = db.execute("SELECT day FROM daily_summaries ORDER BY day DESC LIMIT 1").fetchone()
                if last_day:
                    archive_days.insert(0, last_day["day"])
            summaries = []
            for day in list(dict.fromkeys(archive_days))[:3]:
                summary = db.execute("SELECT summary,keywords FROM daily_summaries WHERE day=?", (day,)).fetchone()
                if not summary:
                    continue
                entries = [entry for entry in json.loads(summary["summary"])["items"] if entry["turn"] != exclude]
                ranked = [(sum(len(t) for t in terms if t in entry["quote"].casefold())
                           + (12 if entry["kind"] in kinds else 0), pos, entry)
                          for pos, entry in enumerate(entries)]
                ranked.sort(key=lambda x: (x[0], x[1]), reverse=True)
                # A date alone is not a reason to inject arbitrary day notes if the
                # question is specific. Generic retrospective requests need a fallback.
                items = [e for score, _, e in ranked if score > 0 or recap][:5]
                if items:
                    useful_keys = [k for k in json.loads(summary["keywords"])
                                   if any(k in e["quote"] for e in items)][:8]
                    notes = [{"类别": e["kind"], "用户原话": e["quote"],
                              **({"当时助手回复摘录": e["reply_excerpt"]} if e.get("reply_excerpt") else {})}
                             for e in items]
                    summaries.append({"日期": day, "关键词": useful_keys, "对话摘记": notes})
            if raw or summaries:
                messages.append({"role": "user", "content": "【本机历史摘录，供此次回答参考】" +
                                 json.dumps({"每日摘要": summaries, "相关对话": raw}, ensure_ascii=False)})
            for row in reversed(recent):
                messages.append({"role": "user", "content": f"〔{row['created_at'][:16]}〕{excerpt(row['question'], 1400)}"})
                parts = self._texts(db, row["seq"])
                if row["status"] == "completed" and parts and (not continuation or row["heard"] == len(parts)):
                    messages.append({"role": "assistant", "content": excerpt("".join(parts), 1400)})
                elif parts or row["status"] != "completed":
                    heard = row["heard"]
                    data = {"状态": row["status"], "完整播完句数": heard,
                            "已播": excerpt("".join(parts[:heard]), 700)}
                    if row["played_ms"] and row["status"] == "interrupted":
                        data["打断时已播放约多少秒"] = round(row["played_ms"] / 1000, 1)
                        data["未确认播完的内容，具体停在哪个词未知"] = excerpt("".join(parts[heard:]), 700)
                    else:
                        data["未确认播完，可能只听到开头"] = excerpt("".join(parts[heard:]), 700)
                    messages.append({"role": "assistant", "content": "【上次回复记录】" + json.dumps(data, ensure_ascii=False)})
        return messages
