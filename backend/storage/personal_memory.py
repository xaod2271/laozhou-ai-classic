"""Explicitly saved turns and their searchable, person-scoped memory."""
from contextlib import closing, contextmanager
from datetime import date, datetime
import os
from pathlib import Path
import re
import sqlite3
import unicodedata
from uuid import UUID, uuid4

from backend.storage.memory_store import (
    SHANGHAI, excerpt, fragments, keywords, label, query_tokens, search_tokens,
)


def normalized(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"[\W_]+", "", text)


def fact_key(text):
    """Only combine different statements when the subject and attribute are explicit."""
    # Closed, single-value attributes. Preferences may coexist (e.g. tea and coffee).
    if re.search(r"(?:^|[，,])我(?:现在|目前|已经|最近|家)?(?:住在|居住在|搬到|搬到了)", text):
        return "self:residence"
    pet = re.search(r"(?:我的|我家的|我家)([^，。！？,!?]{1,10}?)(?:的名字(?:是|叫)|叫做|改名为|改叫|叫)", text)
    if pet:
        return "named:" + normalized(pet[1])
    attribute = re.search(r"(?:^|[，,])我的([^，。！？,!?]{1,14}?)(?:现在是|改为了|改成了|改为|改成|变成了|是)", text)
    if attribute:
        return "attribute:" + normalized(attribute[1])
    return "quote:" + normalized(text)


def extracts(question):
    items = {}
    for sentence in fragments(question):
        kind = label(sentence)
        if kind == "提问" or not normalized(sentence):
            continue
        items[fact_key(sentence)] = (kind, sentence)
    return items


def check_save(question, answer, consent):
    if consent is not True:
        raise PermissionError("请先明确同意保存本轮对话")
    if not isinstance(question, str) or not question.strip() or len(question) > 10000:
        raise ValueError("待保存的用户原话需要 1 至 10000 个字符")
    if not isinstance(answer, str) or len(answer) > 50000:
        raise ValueError("待保存的回复过长")
    return question.strip(), answer.strip()


SCHEMA = """
CREATE TABLE IF NOT EXISTS personal_turns(
    seq INTEGER PRIMARY KEY, memory_id TEXT NOT NULL UNIQUE,
    person_id TEXT NOT NULL REFERENCES people(person_id) ON DELETE CASCADE,
    saved_at TEXT NOT NULL, question TEXT NOT NULL, answer TEXT NOT NULL,
    summary TEXT NOT NULL, show_raw INTEGER NOT NULL DEFAULT 1,
    UNIQUE(person_id, memory_id)
);
CREATE INDEX IF NOT EXISTS personal_recent ON personal_turns(person_id, saved_at DESC, seq DESC);
CREATE INDEX IF NOT EXISTS personal_day ON personal_turns(person_id,substr(saved_at,1,10),saved_at);
CREATE TABLE IF NOT EXISTS personal_facts(
    person_id TEXT NOT NULL, fact_key TEXT NOT NULL, memory_id TEXT NOT NULL,
    kind TEXT NOT NULL, text TEXT NOT NULL, PRIMARY KEY(person_id, fact_key),
    FOREIGN KEY(person_id, memory_id) REFERENCES personal_turns(person_id, memory_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS personal_facts_source ON personal_facts(person_id, memory_id);
CREATE TABLE IF NOT EXISTS personal_terms(
    person_id TEXT NOT NULL, term TEXT NOT NULL, memory_id TEXT NOT NULL,
    PRIMARY KEY(person_id,term,memory_id),
    FOREIGN KEY(person_id,memory_id) REFERENCES personal_turns(person_id,memory_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS personal_terms_source ON personal_terms(person_id, memory_id);
"""


class PersonalMemory:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with self._db() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def _db(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=5, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA secure_delete = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()

    def remember(self, person_id, question, answer, *, consent, turn_id=None):
        question, answer = check_save(question, answer, consent)
        with self._db(write=True) as db:
            if turn_id is not None:
                memory_id = str(UUID(str(turn_id)))
                row = db.execute("SELECT person_id, question, answer FROM personal_turns WHERE memory_id=?",
                                 (memory_id,)).fetchone()
                if row:
                    if tuple(row) == (person_id, question, answer):
                        return memory_id
                    raise ValueError("该轮次无法再次保存")
            else:
                existing = db.execute("""SELECT memory_id FROM personal_turns WHERE person_id=?
                    AND show_raw=1 AND question=? AND answer=? ORDER BY seq DESC LIMIT 1""",
                                      (person_id, question, answer)).fetchone()
                if existing:
                    return existing["memory_id"]
                memory_id = str(uuid4())
            now = datetime.now(SHANGHAI).isoformat(timespec="microseconds")
            self._insert(db, person_id, memory_id, question, answer, now)
            return memory_id

    def update(self, person_id, memory_id, question, answer, *, consent):
        question, answer = check_save(question, answer, consent)
        with self._db(write=True) as db:
            row = db.execute("SELECT saved_at FROM personal_turns WHERE person_id=? AND memory_id=?",
                             (person_id, memory_id)).fetchone()
            if not row:
                return False
            db.execute("DELETE FROM personal_turns WHERE person_id=? AND memory_id=?", (person_id, memory_id))
            self._insert(db, person_id, memory_id, question, answer, row["saved_at"])
            return True

    def _insert(self, db, person_id, memory_id, question, answer, now):
        db.execute("""INSERT INTO personal_turns(person_id,memory_id,saved_at,question,answer,summary)
                   VALUES(?,?,?,?,?,'')""", (person_id, memory_id, now, question, answer))
        old_sources = set()
        for key, (kind, text) in extracts(question).items():
            old = db.execute("SELECT memory_id FROM personal_facts WHERE person_id=? AND fact_key=?",
                             (person_id, key)).fetchone()
            if old:
                old_sources.add(old["memory_id"])
            db.execute("""INSERT INTO personal_facts(person_id,fact_key,memory_id,kind,text) VALUES(?,?,?,?,?)
                    ON CONFLICT(person_id,fact_key) DO UPDATE SET memory_id=excluded.memory_id,
                    kind=excluded.kind, text=excluded.text""", (person_id, key, memory_id, kind, text))
        for source in old_sources:
            # Keep the explicitly saved transcript visible in management history. In model
            # context, use only its still-current facts; outdated words must not leak via answer or summary.
            db.execute("UPDATE personal_turns SET show_raw=0 WHERE person_id=? AND memory_id=?",
                       (person_id, source))
            self._index(db, person_id, source)
        self._index(db, person_id, memory_id)

    def _index(self, db, person_id, memory_id):
        record = db.execute("SELECT question,show_raw FROM personal_turns WHERE person_id=? AND memory_id=?",
                            (person_id, memory_id)).fetchone()
        facts = [r["text"] for r in db.execute("""SELECT text FROM personal_facts WHERE
                 person_id=? AND memory_id=? ORDER BY rowid""", (person_id, memory_id))]
        source = record["question"] if record["show_raw"] else " ".join(facts)
        # An extractive summary uses only the visitor's words and keeps negations intact.
        summary = excerpt(" ".join(facts[:3]) if facts else source, 210)
        db.execute("UPDATE personal_turns SET summary=? WHERE person_id=? AND memory_id=?",
                   (summary, person_id, memory_id))
        db.execute("DELETE FROM personal_terms WHERE person_id=? AND memory_id=?", (person_id, memory_id))
        words = search_tokens(source) | set(keywords(source))
        db.executemany("INSERT INTO personal_terms(person_id,term,memory_id) VALUES(?,?,?)",
                       ((person_id, word, memory_id) for word in words))

    def recall(self, person_id, query=""):
        """Select at most four source memories. Empty query retrieves the latest conversation topics."""
        tokens = query_tokens(query[:2000])
        with self._db() as db:
            if tokens:
                marks = ",".join("?" for _ in tokens)
                rows = db.execute(f"""SELECT t.*, SUM(length(k.term)*length(k.term)) score
                    FROM personal_terms k JOIN personal_turns t USING(person_id,memory_id)
                    WHERE k.person_id=? AND k.term IN({marks})
                    GROUP BY k.memory_id ORDER BY score DESC,t.saved_at DESC,t.seq DESC LIMIT 4""",
                                  (person_id, *tokens)).fetchall()
            else:
                rows = db.execute("""SELECT * FROM personal_turns WHERE person_id=? AND summary!=''
                    ORDER BY saved_at DESC,seq DESC LIMIT 4""", (person_id,)).fetchall()
            result = {"facts": [], "summaries": [], "turns": []}
            for row in rows:
                source = {"memory_id": row["memory_id"], "saved_at": row["saved_at"]}
                result["summaries"].append({**source, "text": row["summary"]})
                facts = db.execute("""SELECT kind,text FROM personal_facts
                    WHERE person_id=? AND memory_id=? ORDER BY rowid LIMIT 4""", (person_id, row["memory_id"]))
                for fact in facts:
                    if len(result["facts"]) < 6:
                        result["facts"].append({**source, "kind": fact["kind"], "text": excerpt(fact["text"], 160, tokens)})
                if row["show_raw"] and len(result["turns"]) < 2:
                    result["turns"].append({**source, "question": excerpt(row["question"], 280, tokens),
                                            "answer": excerpt(row["answer"], 220, tokens)})
            return result

    @staticmethod
    def _history(row):
        return {"id": row["memory_id"], "memory_id": row["memory_id"], "created_at": row["saved_at"],
                "day": row["saved_at"][:10], "question": row["question"], "answer": row["answer"],
                "summary": row["summary"], "status": "completed"}

    def list(self, person_id, limit=50):
        with self._db() as db:
            return [self._history(r) for r in db.execute("""SELECT * FROM personal_turns WHERE person_id=?
                ORDER BY saved_at DESC,seq DESC LIMIT ?""", (person_id, max(1, min(200, limit))))]

    def days(self, person_id):
        with self._db() as db:
            return [dict(row) for row in db.execute("""SELECT substr(saved_at,1,10) AS day,count(*) AS count
                    FROM personal_turns WHERE person_id=? GROUP BY day ORDER BY day DESC""", (person_id,))]

    @staticmethod
    def _checked_day(day):
        parsed = date.fromisoformat(day)
        if parsed.isoformat() != day:
            raise ValueError("日期请使用 YYYY-MM-DD 格式")
        return day

    def for_day(self, person_id, day):
        with self._db() as db:
            return [self._history(row) for row in db.execute("""SELECT * FROM personal_turns
                WHERE person_id=? AND substr(saved_at,1,10)=? ORDER BY saved_at,seq""",
                (person_id, self._checked_day(day)))]

    def delete_day(self, person_id, day, memory_id=None):
        where = "person_id=? AND substr(saved_at,1,10)=?"
        params = [person_id, self._checked_day(day)]
        if memory_id is not None:
            where += " AND memory_id=?"
            params.append(memory_id)
        with self._db(write=True) as db:
            selected = [r[0] for r in db.execute("SELECT memory_id FROM personal_turns WHERE " + where, params)]
            db.execute("DELETE FROM personal_turns WHERE " + where, params)
            return selected

    def delete(self, person_id, memory_id):
        with self._db(write=True) as db:
            return bool(db.execute("DELETE FROM personal_turns WHERE person_id=? AND memory_id=?",
                                   (person_id, memory_id)).rowcount)

    def clear(self, person_id):
        with self._db(write=True) as db:
            return db.execute("DELETE FROM personal_turns WHERE person_id=?", (person_id,)).rowcount
