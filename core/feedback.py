"""Human-in-the-loop feedback and persistent learning memory.

Feedback (correct / incorrect / partial) is recorded, analysed for a likely root
cause, and -- only after explicit confirmation -- promoted to a versioned
learning-memory entry. Memory lives in its own SQLite file so it survives
application restarts and index rebuilds, and every row is scoped to
(user_id, connection_key): a correction made for one user or database is never
visible to another. Stored SQL is re-validated against the live schema before it
is ever shown to the LLM, and no result rows are stored."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime, timezone

import numpy as np
import sqlglot
from sqlglot import exp

from config import Config
from core.rag import embeddings, lexicon
from core.safety import redact_secrets
from core.sql_validator import SQLValidationError, validate_query

RATINGS = ("correct", "incorrect", "partial")
KINDS = ("verified_sql", "terminology", "table_note", "column_note", "relationship_confirm", "relationship_reject")
MAX_TEXT = 600
EXAMPLE_MIN_SCORE = 0.7
TERM_MIN_OVERLAP = 0.5
MAX_APPLIED = 4
PARAPHRASE_MIN_SIMILARITY = 0.85

_SUFFIXES = ("ments", "ment", "ings", "ing", "ions", "ion", "ers", "er", "ies", "es", "ed", "s")
_SYN = {"purchase": "order", "buy": "order", "sale": "order", "sell": "order", "client": "customer", "buyer": "customer",
        "shopper": "customer", "revenue": "sale", "money": "sale", "spending": "sale", "income": "sale", "turnover": "sale", "spend": "sale", "spent": "sale",
        "pay": "payment", "paid": "payment", "worker": "employee", "staff": "employee", "salary": "pay", "wage": "pay",
        "total": "sum", "overall": "sum", "number": "count", "many": "count", "amount": "sum", "top": "highest",
        "best": "highest", "avg": "average", "mean": "average", "unique": "distinct", "largest": "highest", "biggest": "highest", "most": "highest", "lowest": "least",
        "smallest": "least", "fewest": "least"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean(text, limit: int = MAX_TEXT) -> str:
    return " ".join(redact_secrets(str(text or ""), max_len=limit * 2).split())[:limit]


def _stem(word: str) -> str:
    w = lexicon.singularize(word.lower())
    w = _SYN.get(w, w)
    for suf in _SUFFIXES:
        if len(w) - len(suf) >= 4 and w.endswith(suf):
            w = w[: -len(suf)]
            break
    return _SYN.get(w, w)


_MARKERS = {"highest", "least", "sum", "count", "average", "avg", "mean", "distinct", "unique", "per", "each", "monthly", "yearly",
            "daily", "weekly", "total", "most", "top", "best", "largest", "biggest", "lowest", "smallest", "fewest", "many",
            "number", "amount", "overall"}


def _concepts(text: str) -> set[str]:
    out = {_stem(w) for w in lexicon.content_words(text or "") if len(w) >= 2}
    for w in lexicon.split_words(text or ""):
        if w.lower() in _MARKERS:
            out.add(_stem(w))
    return out


def _overlap(a: set, b: set) -> float:
    return len(a & b) / min(len(a), len(b)) if a and b else 0.0


def analyze_root_cause(original_sql: str, corrected_sql: str, dialect: str | None = None) -> dict:
    """Compare the rejected SQL with the user's corrected SQL and name the differences."""
    causes: list[dict] = []
    try:
        a = sqlglot.parse_one(original_sql, read=dialect)
        b = sqlglot.parse_one(corrected_sql, read=dialect)
    except Exception:  # noqa: BLE001
        return {"category": "unknown", "causes": [{"type": "unparseable", "detail": "One of the queries could not be parsed."}]}

    def tables(t):
        return {x.name.lower() for x in t.find_all(exp.Table)}

    def columns(t):
        return {x.name.lower() for x in t.find_all(exp.Column)}

    def clause(t, kind):
        node = t.find(kind)
        return node.sql().lower() if node else ""

    ta, tb = tables(a), tables(b)
    if ta != tb:
        causes.append({"type": "wrong_table", "detail": f"tables differ: used {sorted(ta - tb) or '-'}, should use {sorted(tb - ta) or '-'}"})
    ca, cb = columns(a), columns(b)
    if (ca != cb) and ta == tb:
        causes.append({"type": "wrong_column", "detail": f"columns differ: used {sorted(ca - cb) or '-'}, should use {sorted(cb - ca) or '-'}"})
    ja = sorted(j.sql().lower() for j in a.find_all(exp.Join))
    jb = sorted(j.sql().lower() for j in b.find_all(exp.Join))
    if ja != jb and ta == tb:
        causes.append({"type": "wrong_join", "detail": "join conditions or join types differ"})
    if clause(a, exp.Where) != clause(b, exp.Where):
        causes.append({"type": "wrong_filter", "detail": "WHERE conditions differ"})
    aggs_a = sorted(f.key for f in a.find_all(exp.AggFunc))
    aggs_b = sorted(f.key for f in b.find_all(exp.AggFunc))
    if aggs_a != aggs_b or clause(a, exp.Group) != clause(b, exp.Group):
        causes.append({"type": "wrong_aggregation", "detail": "aggregation or grouping differs"})
    if not causes:
        causes.append({"type": "other", "detail": "the queries differ in ways not classified automatically"})
    return {"category": causes[0]["type"], "causes": causes}


def _subject_in_schema(subject: str, schema) -> bool:
    """A table/column note applies only while its object still exists. Subjects are 'table:T', 'column:T.C', 'T.C' or 'T'."""
    s = subject.strip()
    if s.startswith("table:"):
        return s[6:] in schema.tables
    s = s[7:] if s.startswith("column:") else s
    table, _, column = s.rpartition(".")
    if not table:
        return s in schema.tables or not any(ch in s for ch in "._")
    info = schema.tables.get(table)
    return info is not None and column in {c["name"] for c in info["columns"]}


def _relationship_in_schema(p: dict, schema) -> bool:
    for t, c in ((p.get("child_table"), p.get("child_column")), (p.get("parent_table"), p.get("parent_column"))):
        info = schema.tables.get(t or "")
        if info is None or c not in {x["name"] for x in info["columns"]}:
            return False
    return True


_GENERIC = {_stem(w) for w in ("count", "number", "many", "much", "each", "per", "every", "all", "total", "sum", "show", "list", "give",
                                  "find", "what", "which", "how", "by", "for", "of", "the")}


_QUALIFIER_CANON = {
    **{w: "year" for w in ("year", "years", "yearly", "annual", "annually")}, **{w: "month" for w in ("month", "months", "monthly")},
    **{w: "week" for w in ("week", "weeks", "weekly")}, **{w: "day" for w in ("day", "days", "daily", "today", "yesterday")},
    **{w: "quarter" for w in ("quarter", "quarters", "quarterly")}, **{w: "last" for w in ("last", "previous", "past", "prior")},
    "next": "next", "since": "since", "before": "before", "after": "after", "between": "between", "ytd": "ytd", "mtd": "mtd",
    **{w: "top" for w in ("top", "most", "highest", "largest", "biggest", "best", "max", "maximum")},
    **{w: "bottom" for w in ("bottom", "least", "lowest", "fewest", "smallest", "worst", "min", "minimum")},
    **{w: "avg" for w in ("average", "avg", "mean")}, **{w: "not" for w in ("not", "without", "except", "excluding")}, "only": "only"}


class FeedbackStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._provider_cache: dict = {}
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS fb_feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, connection_key TEXT NOT NULL,
                question TEXT NOT NULL, sql_text TEXT, rating TEXT NOT NULL, category TEXT, comment TEXT,
                corrected_sql TEXT, analysis TEXT, status TEXT NOT NULL DEFAULT 'open', memory_id INTEGER,
                created_at TEXT, resolved_at TEXT);
            CREATE INDEX IF NOT EXISTS ix_fb_scope ON fb_feedback (user_id, connection_key, status);
            CREATE TABLE IF NOT EXISTS fb_memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, connection_key TEXT NOT NULL,
                kind TEXT NOT NULL, subject TEXT NOT NULL, payload TEXT NOT NULL, embedder TEXT, vec BLOB,
                status TEXT NOT NULL DEFAULT 'active', version INTEGER NOT NULL DEFAULT 1, root_id INTEGER,
                confidence REAL NOT NULL DEFAULT 0.9, confirmations INTEGER NOT NULL DEFAULT 1, times_applied INTEGER NOT NULL DEFAULT 0,
                provenance TEXT, conflict_with INTEGER, created_at TEXT, updated_at TEXT);
            CREATE INDEX IF NOT EXISTS ix_fm_scope ON fb_memory (user_id, connection_key, status, kind);
            CREATE TABLE IF NOT EXISTS fb_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, memory_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                action TEXT NOT NULL, detail TEXT, at TEXT);
            """)
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _embed(self, text: str) -> tuple[str, bytes]:
        provider = embeddings.get_provider()
        try:
            vec = provider.embed_query(text)
        except Exception:  # noqa: BLE001
            provider = embeddings.local_provider()
            vec = provider.embed_query(text)
        return provider.id, np.asarray(vec, dtype=np.float32).tobytes()

    def _query_vec(self, embedder_id: str, text: str):
        try:
            provider = self._provider_cache.get(embedder_id) or embeddings.provider_from_id(embedder_id)
            self._provider_cache[embedder_id] = provider
            return np.asarray(provider.embed_query(text), dtype=np.float32)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _row(r) -> dict:
        d = dict(r)
        d.pop("vec", None)
        for k in ("payload", "provenance", "analysis"):
            if d.get(k):
                try:
                    d[k] = json.loads(d[k])
                except ValueError:
                    pass
        return d

    # ------------------------------------------------------------ feedback
    def submit(self, user_id: int, connection_key: str, *, question: str, sql: str, rating: str, comment: str = "",
               corrected_sql: str = "", schema=None, category: str = "", replaces: int | None = None) -> dict:
        """Records a rating. `replaces` is the user's earlier rating of the same answer: it is withdrawn so only the latest one counts
        (an earlier rating that was already confirmed or rejected is left as it is and the change is refused)."""
        if rating not in RATINGS:
            raise ValueError("rating must be correct, incorrect or partial")
        question, comment = _clean(question, 500), _clean(comment)
        if not question:
            raise ValueError("question is required")
        sql = (sql or "").strip()[:4000]
        corrected_sql = (corrected_sql or "").strip()[:4000]
        analysis: dict = {"rating": rating}
        if corrected_sql:
            try:
                validate_query(corrected_sql, schema=schema, dialect=getattr(schema, "dialect", None),
                                    max_rows=Config.MAX_RESULT_ROWS)
                analysis["corrected_sql_valid"] = True
            except SQLValidationError as exc:
                raise ValueError(f"The corrected SQL was rejected by the safety validator: {_clean(exc, 200)}") from exc
            if sql:
                analysis.update(analyze_root_cause(sql, corrected_sql, getattr(schema, "dialect", None)))
        elif rating != "correct":
            analysis["category"] = category or "needs_clarification"
            analysis["next_step"] = ("Provide the corrected SQL or a definition of the business term so the correction can be confirmed.")
        if replaces is not None:
            analysis["replaces"] = int(replaces)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")      # withdrawing the earlier rating and recording the new one happen together
                if replaces is not None:
                    old = conn.execute("SELECT status FROM fb_feedback WHERE id=? AND user_id=? AND connection_key=?",
                                       (int(replaces), user_id, connection_key)).fetchone()
                    if old is None:
                        raise ValueError("the earlier rating was not found")
                    if old["status"] not in ("open", "withdrawn"):
                        raise ValueError(f"the earlier rating is already {old['status']} and cannot be changed here")
                    conn.execute("UPDATE fb_feedback SET status='withdrawn', resolved_at=? WHERE id=? AND user_id=? AND status='open'",
                                 (_now(), int(replaces), user_id))
                cur = conn.execute(
                    "INSERT INTO fb_feedback (user_id, connection_key, question, sql_text, rating, category, comment, corrected_sql,"
                    " analysis, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (user_id, connection_key, question, sql, rating, analysis.get("category") or category, comment,
                     corrected_sql, json.dumps(analysis), "open", _now()))
                fid = cur.lastrowid
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return self.get_feedback(user_id, fid)

    def get_feedback(self, user_id: int, feedback_id: int) -> dict | None:
        conn = self._connect()
        try:
            r = conn.execute("SELECT * FROM fb_feedback WHERE id=? AND user_id=?", (feedback_id, user_id)).fetchone()
            return self._row(r) if r else None
        finally:
            conn.close()

    def list_feedback(self, user_id: int, connection_key: str, status: str | None = None) -> list[dict]:
        conn = self._connect()
        try:
            q, args = "SELECT * FROM fb_feedback WHERE user_id=? AND connection_key=?", [user_id, connection_key]
            if status:
                q, args = q + " AND status=?", args + [status]
            return [self._row(r) for r in conn.execute(q + " ORDER BY id DESC", args)]
        finally:
            conn.close()

    # -------------------------------------------------------------- memory
    def confirm(self, user_id: int, feedback_id: int, *, schema=None, kind: str = "", subject: str = "",
                definition: str = "", sql: str = "", replace_conflict: bool = False) -> dict:
        fb = self.get_feedback(user_id, feedback_id)
        if not fb:
            raise LookupError("feedback not found")
        if fb["status"] != "open":
            raise ValueError(f"feedback is already {fb['status']}")
        kind = kind or "verified_sql"
        if kind == "verified_sql":
            use_sql = (sql or fb["corrected_sql"] or (fb["sql_text"] if fb["rating"] == "correct" else "")).strip()
            if not use_sql:
                raise ValueError("a verified SQL example needs corrected SQL (or a 'correct' rating on generated SQL)")
            payload = {"question": fb["question"], "sql": use_sql}
            subject = fb["question"]
        else:
            if not subject or not _clean(definition):
                raise ValueError("subject and definition are required")
            payload = {"text": _clean(definition)}
        mem = self.add_memory(user_id, fb["connection_key"], kind=kind, subject=subject, payload=payload, schema=schema,
                              provenance={"feedback_id": feedback_id, "rating": fb["rating"], "confirmed_by_user": user_id,
                                          "root_cause": (fb.get("analysis") or {}).get("category")},
                              replace_conflict=replace_conflict)
        conn = self._connect()
        try:
            conn.execute("UPDATE fb_feedback SET status='confirmed', memory_id=?, resolved_at=? WHERE id=?",
                         (mem["id"], _now(), feedback_id))
        finally:
            conn.close()
        return mem

    def withdraw(self, user_id: int, feedback_id: int) -> bool:
        """Undo of the user's own rating while nobody has acted on it yet (status open). Nothing was learned from an open rating."""
        with self._lock:
            conn = self._connect()
            try:
                return conn.execute("UPDATE fb_feedback SET status='withdrawn', resolved_at=? WHERE id=? AND user_id=? AND status='open'",
                                    (_now(), feedback_id, user_id)).rowcount > 0
            finally:
                conn.close()

    def reject(self, user_id: int, feedback_id: int) -> bool:
        conn = self._connect()
        try:
            return conn.execute("UPDATE fb_feedback SET status='rejected', resolved_at=? WHERE id=? AND user_id=? AND status='open'",
                                (_now(), feedback_id, user_id)).rowcount > 0
        finally:
            conn.close()

    def add_memory(self, user_id: int, connection_key: str, *, kind: str, subject: str, payload: dict, schema=None,
                   provenance: dict | None = None, replace_conflict: bool = False) -> dict:
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        if kind == "verified_sql":
            try:
                validate_query(payload["sql"], schema=schema, dialect=getattr(schema, "dialect", None), max_rows=Config.MAX_RESULT_ROWS)
            except SQLValidationError as exc:
                raise ValueError(f"The SQL was rejected by the safety validator: {_clean(exc, 200)}") from exc
        embedder, vec = self._embed(subject)
        with self._lock:
            conflict = self._find_conflict(user_id, connection_key, kind, subject, payload, embedder, vec)
            if conflict and not replace_conflict:
                raise ConflictError(conflict)
            conn = self._connect()
            try:
                now = _now()
                root, version = None, 1
                if conflict:
                    conn.execute("UPDATE fb_memory SET status='superseded', updated_at=? WHERE id=?", (now, conflict["id"]))
                    conn.execute("INSERT INTO fb_history (memory_id, user_id, action, detail, at) VALUES (?,?,?,?,?)",
                                 (conflict["id"], user_id, "superseded", "replaced by a newer confirmed correction", now))
                    root, version = conflict.get("root_id") or conflict["id"], conflict["version"] + 1
                cur = conn.execute(
                    "INSERT INTO fb_memory (user_id, connection_key, kind, subject, payload, embedder, vec, version, root_id,"
                    " provenance, conflict_with, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (user_id, connection_key, kind, subject, json.dumps(payload), embedder, vec, version, root,
                     json.dumps(provenance or {}), conflict["id"] if conflict else None, now, now))
                mid = cur.lastrowid
                if root is None:
                    conn.execute("UPDATE fb_memory SET root_id=? WHERE id=?", (mid, mid))
                conn.execute("INSERT INTO fb_history (memory_id, user_id, action, detail, at) VALUES (?,?,?,?,?)",
                             (mid, user_id, "created", f"{kind} v{version}", now))
            finally:
                conn.close()
        return self.get_memory(user_id, mid)

    def _find_conflict(self, user_id, connection_key, kind, subject, payload, embedder, vec) -> dict | None:
        qv = np.frombuffer(vec, dtype=np.float32)
        subj = _concepts(subject)
        for m in self.list_memory(user_id, connection_key, kind=kind, with_vec=True):
            same = _overlap(subj, _concepts(m["subject"])) >= 0.9 and (
                kind not in ("verified_sql",) or self._score(subject, qv, embedder, m) >= 0.85)
            if kind in ("table_note", "column_note", "terminology", "relationship_confirm", "relationship_reject"):
                same = m["subject"].strip().lower() == subject.strip().lower()
            if same and m["payload"] != payload:
                return {k: v for k, v in m.items() if k != "vec"}
        return None

    def get_memory(self, user_id: int, memory_id: int) -> dict | None:
        conn = self._connect()
        try:
            r = conn.execute("SELECT * FROM fb_memory WHERE id=? AND user_id=?", (memory_id, user_id)).fetchone()
            return self._row(r) if r else None
        finally:
            conn.close()

    def list_memory(self, user_id: int, connection_key: str, *, kind: str | None = None, status: str = "active",
                    with_vec: bool = False) -> list[dict]:
        conn = self._connect()
        try:
            q, args = "SELECT * FROM fb_memory WHERE user_id=? AND connection_key=?", [user_id, connection_key]
            if status:
                q, args = q + " AND status=?", args + [status]
            if kind:
                q, args = q + " AND kind=?", args + [kind]
            rows = conn.execute(q + " ORDER BY id", args).fetchall()
            out = []
            for r in rows:
                d = self._row(r)
                if with_vec:
                    d["vec"] = r["vec"]
                out.append(d)
            return out
        finally:
            conn.close()

    def history(self, user_id: int, memory_id: int) -> list[dict]:
        conn = self._connect()
        try:
            root = conn.execute("SELECT root_id FROM fb_memory WHERE id=? AND user_id=?", (memory_id, user_id)).fetchone()
            if not root:
                return []
            ids = [r["id"] for r in conn.execute("SELECT id FROM fb_memory WHERE root_id=? AND user_id=?", (root["root_id"], user_id))]
            if not ids:
                return []
            marks = ",".join("?" * len(ids))
            return [dict(r) for r in conn.execute(
                f"SELECT * FROM fb_history WHERE memory_id IN ({marks}) AND user_id=? ORDER BY id", ids + [user_id])]
        finally:
            conn.close()

    def reverse(self, user_id: int, memory_id: int, reason: str = "") -> bool:
        conn = self._connect()
        try:
            n = conn.execute("UPDATE fb_memory SET status='reversed', updated_at=? WHERE id=? AND user_id=? AND status='active'",
                             (_now(), memory_id, user_id)).rowcount
            if n:
                conn.execute("INSERT INTO fb_history (memory_id, user_id, action, detail, at) VALUES (?,?,?,?,?)",
                             (memory_id, user_id, "reversed", _clean(reason, 200), _now()))
            return n > 0
        finally:
            conn.close()

    def update(self, user_id: int, memory_id: int, *, payload: dict, schema=None) -> dict:
        old = self.get_memory(user_id, memory_id)
        if not old or old["status"] != "active":
            raise LookupError("active memory entry not found")
        return self.add_memory(user_id, old["connection_key"], kind=old["kind"], subject=old["subject"], payload=payload,
                               schema=schema, provenance={**(old.get("provenance") or {}), "updated_from": memory_id},
                               replace_conflict=True)

    # ------------------------------------------------------------- lookup
    def _score(self, question: str, qvec_local, embedder_id: str, m: dict) -> float:
        qv = self._query_vec(embedder_id, question)
        stored = np.frombuffer(m["vec"], dtype=np.float32) if m.get("vec") else None
        cos = float(np.dot(qv, stored)) if (qv is not None and stored is not None and qv.shape == stored.shape) else 0.0
        a, b = _concepts(question), _concepts(m["subject"])
        jac = len(a & b) / len(a | b) if (a | b) else 0.0
        score = 0.3 * max(cos, 0.0) + 0.7 * jac
        # A paraphrase ("number of complaints for each customer" ~ "how many complaints per customer") is reused only when the sentence
        # model sees the same meaning AND no content word differs: a different grouping, filter or period is a different question.
        qualifiers = lambda t: {_QUALIFIER_CANON.get(w, w) for w in re.findall(r"[a-z0-9]+", t.lower())  # noqa: E731
                                if w in _QUALIFIER_CANON or w.isdigit()}
        if qualifiers(question) != qualifiers(m["subject"]):
            return min(score, EXAMPLE_MIN_SCORE - 0.01)  # another period, ranking or filter: not the same question
        if score < EXAMPLE_MIN_SCORE and not ((a ^ b) - _GENERIC):
            try:
                from core.rag import sentence_encoder
                if sentence_encoder.available() and sentence_encoder.similarity(question, m["subject"]) >= PARAPHRASE_MIN_SIMILARITY:
                    score = max(score, EXAMPLE_MIN_SCORE)
            except Exception:  # noqa: BLE001
                pass
        return score

    def lookup(self, user_id: int, connection_key: str, question: str, *, tables: list[str] | None = None,
               schema=None) -> dict:
        """Memory relevant to a question: {'examples': [...], 'notes': [...], 'relationships': {...}}."""
        out = {"examples": [], "notes": [], "confirm": [], "reject": [], "ids": []}
        qc = _concepts(question)
        for m in self.list_memory(user_id, connection_key, with_vec=True):
            kind = m["kind"]
            if kind == "verified_sql":
                embedder = m["embedder"] or ""
                score = self._score(question, None, embedder, m) if embedder else 0.0
                if score >= EXAMPLE_MIN_SCORE:
                    if schema is not None:
                        try:
                            validate_query(m["payload"]["sql"], schema=schema, dialect=schema.dialect, max_rows=Config.MAX_RESULT_ROWS)
                        except SQLValidationError:
                            continue
                    out["examples"].append({**{k: v for k, v in m.items() if k != "vec"}, "score": round(score, 3)})
            elif kind in ("terminology", "table_note", "column_note"):
                subj = m["subject"]
                if kind != "terminology" and schema is not None and not _subject_in_schema(subj, schema):
                    continue  # the table/column this note describes is gone or renamed: never reuse it
                relevant = _overlap(_concepts(subj.replace("_", " ").replace(".", " ")), qc) >= TERM_MIN_OVERLAP
                if kind != "terminology" and tables:
                    target_table = (subj[len("column:"):].rpartition(".")[0] if subj.startswith("column:")
                                    else subj.replace("table:", ""))
                    relevant = relevant or target_table in tables
                if relevant:
                    out["notes"].append({k: v for k, v in m.items() if k != "vec"})
            elif kind in ("relationship_confirm", "relationship_reject"):
                if schema is not None and not _relationship_in_schema(m["payload"] or {}, schema):
                    continue
                out["confirm" if kind == "relationship_confirm" else "reject"].append(m)
        out["examples"].sort(key=lambda e: -e["score"])
        out["examples"] = out["examples"][:2]
        out["notes"] = out["notes"][:MAX_APPLIED]
        out["ids"] = [e["id"] for e in out["examples"]] + [n["id"] for n in out["notes"]]
        return out

    def mark_feedback(self, user_id: int, feedback_id: int, status: str, memory_id: int | None = None) -> None:
        conn = self._connect()
        try:
            conn.execute("UPDATE fb_feedback SET status=?, memory_id=COALESCE(?, memory_id), resolved_at=? WHERE id=? AND user_id=?",
                         (status, memory_id, _now(), feedback_id, user_id))
        finally:
            conn.close()

    def mark_applied(self, user_id: int, ids: list[int]) -> None:
        if not ids:
            return
        conn = self._connect()
        try:
            conn.executemany("UPDATE fb_memory SET times_applied = times_applied + 1 WHERE id=? AND user_id=?",
                             [(i, user_id) for i in ids])
        finally:
            conn.close()

    def relationship_overrides(self, user_id: int, connection_key: str, schema=None) -> dict:
        confirm, reject = [], set()
        for m in self.list_memory(user_id, connection_key):
            if m["kind"] in ("relationship_confirm", "relationship_reject") and schema is not None \
                    and not _relationship_in_schema(m["payload"] or {}, schema):
                continue
            if m["kind"] == "relationship_confirm":
                p = m["payload"]
                if all(p.get(k) for k in ("child_table", "child_column", "parent_table", "parent_column")):
                    confirm.append({"kind": "inferred", "confidence": 0.99, "containment": 1.0, "ambiguous": False, "human_confirmed": True,
                                    "tier": "human_confirmed", "financial_use_allowed": True,
                                    "evidence": ["confirmed by a user correction"], **{k: p[k] for k in (
                                        "child_table", "child_column", "parent_table", "parent_column")}})
            elif m["kind"] == "relationship_reject":
                p = m["payload"]
                reject.add((p.get("child_table"), p.get("child_column"), p.get("parent_table"), p.get("parent_column")))
        return {"confirm": confirm, "reject": reject}

    def approved_columns(self, user_id: int, connection_key: str) -> set:
        out = set()
        for m in self.list_memory(user_id, connection_key, kind="column_note"):
            if (m["payload"] or {}).get("fin_type"):
                out.add(m["subject"].replace("column:", "").strip().lower())
        return out

    def render_prompt_section(self, found: dict) -> str:
        parts = []
        if found["examples"]:
            lines = ["User-confirmed examples from earlier corrections on THIS database (authoritative for the logic they show; "
                     "adapt filters, dates and limits to the current question):"]
            for e in found["examples"]:
                lines.append(f"- Question: {e['payload']['question']}\n  Verified SQL: {e['payload']['sql']}")
            parts.append("\n".join(lines))
        if found["notes"]:
            parts.append("User-confirmed business definitions for THIS database:\n" +
                         "\n".join(f"- {n['subject']}: {n['payload'].get('text', '')}" for n in found["notes"]))
        return "## Learned knowledge (user-confirmed)\n" + "\n\n".join(parts) if parts else ""

    # ------------------------------------------------------------ metrics
    def metrics(self, user_id: int, connection_key: str) -> dict:
        conn = self._connect()
        try:
            fb = {r["rating"]: r["n"] for r in conn.execute(
                "SELECT rating, COUNT(*) n FROM fb_feedback WHERE user_id=? AND connection_key=? GROUP BY rating", (user_id, connection_key))}
            st = {r["status"]: r["n"] for r in conn.execute(
                "SELECT status, COUNT(*) n FROM fb_feedback WHERE user_id=? AND connection_key=? GROUP BY status", (user_id, connection_key))}
            mem = {r["status"]: r["n"] for r in conn.execute(
                "SELECT status, COUNT(*) n FROM fb_memory WHERE user_id=? AND connection_key=? GROUP BY status", (user_id, connection_key))}
            applied = conn.execute("SELECT COALESCE(SUM(times_applied),0) s FROM fb_memory WHERE user_id=? AND connection_key=?",
                                   (user_id, connection_key)).fetchone()["s"]
            causes = {r["category"] or "none": r["n"] for r in conn.execute(
                "SELECT category, COUNT(*) n FROM fb_feedback WHERE user_id=? AND connection_key=? AND rating!='correct' GROUP BY category",
                (user_id, connection_key))}
            return {"feedback_by_rating": fb, "feedback_by_status": st, "memory_by_status": mem,
                    "times_memory_applied": applied, "root_causes": causes}
        finally:
            conn.close()

    def delete_scope(self, user_id: int, connection_key: str) -> None:
        conn = self._connect()
        try:
            conn.execute("DELETE FROM fb_memory WHERE user_id=? AND connection_key=?", (user_id, connection_key))
            conn.execute("DELETE FROM fb_feedback WHERE user_id=? AND connection_key=?", (user_id, connection_key))
        finally:
            conn.close()


class ConflictError(Exception):
    def __init__(self, existing: dict):
        super().__init__("A different confirmed correction already exists for this subject; confirm replacement to supersede it.")
        self.existing = existing


_STORE: FeedbackStore | None = None


def get_store() -> FeedbackStore:
    global _STORE
    from core.storage import shards
    path = Config.FEEDBACK_DB_PATH if not shards.sharded() else ("sharded", Config.SHARD_ROOT)
    if _STORE is None or getattr(_STORE, "_layout_key", _STORE.path) != path:
        _STORE = FeedbackStore(path) if not shards.sharded() else shards.feedback_store()
        if shards.sharded():
            _STORE._layout_key = path
    return _STORE
