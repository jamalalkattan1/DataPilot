"""Historical questions, SQL and answers as retrieval knowledge (12 months back from today).

Every answered question is recorded per tenant and connection (question, SQL, outcome, row count, a short answer, the tables used,
the schema fingerprints of those tables, time). For a new first question the store is searched over the whole look-back window
(HISTORY_LOOKBACK_DAYS, default 365) with lexical (BM25 over stemmed words) and meaning (sentence embeddings) similarity combined,
then ranked by:
  - reliability: a user-verified answer (feedback rating "correct") > a successful answer > never a failed, refused, rejected
    (rating "incorrect"/"partial") or invalidated one;
  - freshness: a mild decay over the window;
  - validity now: the SQL is re-validated against the CURRENT (visible) schema with the safety validator; an example whose tables
    or columns no longer exist, or that the asking user may not see, is dropped; changed table structure is flagged.
The best few are given to the model as supporting examples ("previously answered similar questions"); they are never executed
as they are: the generated SQL still goes through validation, checks and execution against the current data, and relative
dates in an old example are flagged for recomputation.
Isolation: records are keyed by tenant and connection key; a search only sees its own scope. Follow-up questions are recorded
but not retrieved (their meaning depends on the earlier conversation)."""
from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import numpy as np

from config import Config

log = logging.getLogger("datapilot.history")

OK_STATUSES = ("ok",)
_WORD = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "of", "in", "on", "for", "to", "by", "and", "or", "what", "which", "how", "is", "are", "was", "were",
         "do", "does", "did", "me", "show", "list", "give", "per", "each", "with", "from", "that", "this", "it", "be", "has", "have",
         "there", "their", "i", "we", "our", "my", "all", "many", "much"}
_DATE_LIT = re.compile(r"'(19|20)\d{2}(-\d{2}){0,2}'")
_RELATIVE = re.compile(r"\b(last|this|next|previous|past|current)\s+(year|month|week|quarter|day)s?\b|\byesterday\b|\btoday\b|"
                       r"\bytd\b|\byear to date\b|\brecent(ly)?\b|\blast \d+ (days|weeks|months|years)\b", re.I)


_CONTINUATION = re.compile(r"^\s*(and|but|also|or|plus|then|now|instead|only|just|same|what about|how about|and what|"
                           r"what if|remove|drop the|add|sort|order|filter|exclude|include|limit|show only|break (it|that|this) down|"
                           r"split|group (it|them|that)|compare (it|them|that))\b", re.I)
_BACK_REFERENCE = re.compile(r"\b(that|those|these|them|it|its|this one|the same|previous|above|earlier|the result|the list|"
                             r"the table|the query|last answer|the ones)\b", re.I)


def depends_on_context(question: str) -> bool:
    """True when a question in a conversation only makes sense with the earlier turns ('and by region?', 'only those over 30',
    'sort it by date'); a self-contained question ('What is the average salary per department?') is not, even mid-conversation."""
    q = (question or "").strip()
    if _CONTINUATION.search(q) or _BACK_REFERENCE.search(q):
        return True
    return len(tokens(q)) < 3


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stem(w: str) -> str:
    for suf in ("ies", "es", "s", "ing", "ed"):
        if len(w) > len(suf) + 2 and w.endswith(suf):
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


def tokens(text: str) -> list[str]:
    return [_stem(w) for w in _WORD.findall((text or "").lower()) if w not in _STOP]


class HistoryStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS hk_entry (
                id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, connection_key TEXT NOT NULL, user_id INTEGER,
                question TEXT NOT NULL, sql_text TEXT, status TEXT NOT NULL, row_count INTEGER, answer TEXT, tables TEXT,
                fingerprints TEXT, follow_up INTEGER NOT NULL DEFAULT 0, embedder TEXT, vec BLOB, invalidated INTEGER NOT NULL DEFAULT 0,
                invalid_reason TEXT, created_at TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS ix_hk_scope ON hk_entry (tenant, connection_key, created_at);
            """)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(hk_entry)")}
            if "source" not in cols:   # migration: where a record came from (a conversation message), for idempotent backfill
                conn.execute("ALTER TABLE hk_entry ADD COLUMN source TEXT")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_hk_source ON hk_entry (source) WHERE source IS NOT NULL")
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    # ---------------------------------------------------------------- writing
    def record(self, tenant, connection_key: str, user_id, *, question: str, sql: str, status: str, row_count=None,
               answer: str = "", tables=None, fingerprints=None, follow_up: bool = False, created_at: datetime | None = None,
               embed: bool = True, source: str | None = None) -> int:
        question = (question or "").strip()[:1000]
        if not question or not connection_key:
            return 0
        emb, vec = None, None
        if embed and status in OK_STATUSES and not follow_up:
            emb, vec = _embed(question)
        when = (created_at or _now()).astimezone(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO hk_entry (tenant, connection_key, user_id, question, sql_text, status, row_count, answer, "
                    "tables, fingerprints, follow_up, embedder, vec, created_at, source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (str(tenant), connection_key, user_id, question, (sql or "")[:8000], status, row_count, (answer or "")[:600],
                     json.dumps(list(tables or [])), json.dumps(dict(fingerprints or {})), int(bool(follow_up)), emb, vec, when, source))
                if not cur.rowcount:
                    return 0
                self._prune(conn)
                return cur.lastrowid
            finally:
                conn.close()

    def _prune(self, conn) -> None:
        """Retention: records older than the look-back window are deleted (they are never retrieved)."""
        cutoff = (_now() - timedelta(days=Config.HISTORY_LOOKBACK_DAYS)).isoformat(timespec="seconds")
        conn.execute("DELETE FROM hk_entry WHERE created_at < ?", (cutoff,))

    def invalidate(self, tenant, connection_key: str, entry_id: int, reason: str = "") -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("UPDATE hk_entry SET invalidated = 1, invalid_reason = ? WHERE id = ? AND tenant = ? AND "
                                   "connection_key = ?", ((reason or "invalidated")[:200], entry_id, str(tenant), connection_key))
                return cur.rowcount > 0
            finally:
                conn.close()

    def delete(self, tenant, connection_key: str, entry_id: int) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM hk_entry WHERE id = ? AND tenant = ? AND connection_key = ?",
                                   (entry_id, str(tenant), connection_key))
                return cur.rowcount > 0
            finally:
                conn.close()

    def purge_connection(self, tenant, connection_key: str) -> int:
        with self._lock:
            conn = self._connect()
            try:
                return conn.execute("DELETE FROM hk_entry WHERE tenant = ? AND connection_key = ?",
                                    (str(tenant), connection_key)).rowcount
            finally:
                conn.close()

    def purge(self, *, connection_keys=(), tenants=(), user_ids=()) -> int:
        """Data lifecycle: removes every record of the given connections, tenants or users (any of them)."""
        clauses, args = [], []
        for col, vals in (("connection_key", [str(v) for v in connection_keys]), ("tenant", [str(v) for v in tenants]),
                          ("user_id", [int(v) for v in user_ids])):
            if vals:
                clauses.append(f"{col} IN ({','.join('?' * len(vals))})")
                args += vals
        if not clauses:
            return 0
        with self._lock:
            conn = self._connect()
            try:
                return conn.execute("DELETE FROM hk_entry WHERE " + " OR ".join(clauses), args).rowcount
            finally:
                conn.close()

    # ---------------------------------------------------------------- reading
    def list(self, tenant, connection_key: str, *, limit: int = 200) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM hk_entry WHERE tenant = ? AND connection_key = ? ORDER BY id DESC LIMIT ?",
                                (str(tenant), connection_key, int(limit))).fetchall()
        finally:
            conn.close()
        return [_public(r) for r in rows]

    def search(self, tenant, connection_key: str, question: str, *, schema=None, dialect=None, verdicts=None, k: int | None = None,
               as_of: datetime | None = None) -> list[dict]:
        """Ranked, currently valid examples for `question` from this scope's last HISTORY_LOOKBACK_DAYS days.
        `verdicts` maps (question_lower, sql_stripped) -> "correct" | "incorrect" | "partial" (user feedback)."""
        k = k or Config.HISTORY_MAX_EXAMPLES
        now = as_of or _now()
        cutoff = (now - timedelta(days=Config.HISTORY_LOOKBACK_DAYS)).isoformat(timespec="seconds")
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM hk_entry WHERE tenant = ? AND connection_key = ? AND created_at >= ? AND created_at <= ? "
                "AND status = 'ok' AND invalidated = 0 AND follow_up = 0 AND sql_text <> '' ORDER BY id DESC LIMIT ?",
                (str(tenant), connection_key, cutoff, now.isoformat(timespec="seconds"), Config.HISTORY_MAX_SCAN)).fetchall()
        finally:
            conn.close()
        if not rows:
            return []
        if callable(verdicts):
            verdicts = verdicts({r["user_id"] for r in rows if r["user_id"] is not None})
        verdicts = verdicts or {}
        q_tok = tokens(question)
        lex = _bm25(q_tok, [tokens(r["question"]) for r in rows])
        sem = _cosines(question, rows)
        out, seen_sql = [], set()
        for i, r in enumerate(rows):
            verdict = verdicts.get((r["question"].strip().lower(), (r["sql_text"] or "").strip()))
            if verdict in ("incorrect", "partial"):
                continue
            sim = 0.5 * lex[i] + 0.5 * sem[i] if sem is not None else lex[i]
            if sim < Config.HISTORY_MIN_SIMILARITY:
                continue
            age = max(0.0, (now - datetime.fromisoformat(r["created_at"])).days)
            score = sim * (1.15 if verdict == "correct" else 1.0) * (1 - 0.15 * min(1.0, age / max(1, Config.HISTORY_LOOKBACK_DAYS)))
            out.append((score, sim, verdict, r))
        out.sort(key=lambda x: -x[0])
        if out:   # examples far less similar than the best one add noise, not support
            best = max(x[1] for x in out)
            out = [x for x in out if x[1] >= Config.HISTORY_RELATIVE_CUTOFF * best]
        ranked = []
        for score, sim, verdict, r in out:
            key = re.sub(r"\s+", " ", (r["sql_text"] or "").strip().lower())
            if key in seen_sql:
                continue
            check = _still_valid(r, schema, dialect)
            if check is None:
                continue
            seen_sql.add(key)
            e = _public(r)
            e.update({"score": round(score, 4), "similarity": round(sim, 4), "verified": verdict == "correct", **check,
                      "relative_dates": bool(_RELATIVE.search(question or "") and _DATE_LIT.search(r["sql_text"] or ""))})
            ranked.append(e)
            if len(ranked) >= k:
                break
        return ranked


def backfill_from_messages(store: "HistoryStore", *, days: int | None = None) -> dict:
    """Imports the application's stored conversations of the look-back window into the history knowledge, so the last 12 months are
    searchable from the first day (not only questions asked after this feature). A user message followed by an assistant message
    with SQL is a successful answer; followed by an error message, a failed one; a question after earlier turns that depends on
    them is a follow-up. Only saved connections (stable keys) are imported; tenant = the connection's tenant. Idempotent."""
    from models import Conversation, Message, SavedConnection, get_session
    days = days or Config.HISTORY_LOOKBACK_DAYS
    since = datetime.utcnow() - timedelta(days=days)
    out = {"conversations": 0, "imported": 0, "skipped": 0}
    db = get_session()
    try:
        convs = (db.query(Conversation, SavedConnection).join(SavedConnection, SavedConnection.id == Conversation.connection_id)
                 .filter(Conversation.created_at >= since - timedelta(days=1)).all())
        for conv, sc in convs:
            out["conversations"] += 1
            msgs = db.query(Message).filter(Message.conversation_id == conv.id).order_by(Message.id).all()
            for i, m in enumerate(msgs):
                if m.role != "user" or not (m.content or "").strip() or (m.created_at and m.created_at < since):
                    continue
                nxt = msgs[i + 1] if i + 1 < len(msgs) else None
                if nxt is None:
                    continue
                if nxt.role == "assistant" and (nxt.sql_text or "").strip():
                    status = "ok"
                elif nxt.role == "error":
                    status = "error"
                else:
                    status = "clarification"
                earlier = any(x.role == "user" for x in msgs[:i])
                rid = store.record(sc.tenant_id if sc.tenant_id is not None else f"user:{conv.user_id}", f"saved:{sc.id}", conv.user_id,
                                   question=m.content, sql=nxt.sql_text or "", status=status, answer=nxt.content or "",
                                   follow_up=earlier and depends_on_context(m.content),
                                   created_at=(m.created_at or datetime.utcnow()).replace(tzinfo=timezone.utc), source=f"message:{m.id}")
                out["imported" if rid else "skipped"] += 1
    finally:
        db.close()
    return out


def _public(r) -> dict:
    d = dict(r)
    d.pop("vec", None)
    for f in ("tables", "fingerprints"):
        try:
            d[f] = json.loads(d.get(f) or ("[]" if f == "tables" else "{}"))
        except ValueError:
            d[f] = [] if f == "tables" else {}
    return d


def _still_valid(r, schema, dialect) -> dict | None:
    """None when the old SQL cannot run on the current (visible) schema; otherwise what changed since it was recorded."""
    if schema is None:
        return {"revalidated": False, "schema_changed": []}
    from core.sql_validator import SQLValidationError, validate_query
    try:
        validate_query(r["sql_text"], schema=schema, dialect=dialect or getattr(schema, "dialect", None), max_rows=Config.MAX_RESULT_ROWS)
    except SQLValidationError:
        return None
    except Exception:  # noqa: BLE001 - a validator failure is not a reason to trust the example
        return None
    try:
        then = json.loads(r["fingerprints"] or "{}")
    except ValueError:
        then = {}
    now = getattr(schema, "table_fingerprints", None) or {}
    changed = sorted(t for t, fp in then.items() if fp and now.get(t) and now.get(t) != fp)
    return {"revalidated": True, "schema_changed": changed}


def _bm25(q: list[str], docs: list[list[str]], k1: float = 1.2, b: float = 0.75) -> list[float]:
    if not q or not docs:
        return [0.0] * len(docs)
    n = len(docs)
    avg = sum(len(d) for d in docs) / n or 1.0
    df = {}
    for d in docs:
        for w in set(d):
            df[w] = df.get(w, 0) + 1
    qs = set(q)
    # the best possible score for this query: every query word present once in an average-length document
    best = sum(math.log(1 + (n - df.get(w, 0) + 0.5) / (df.get(w, 0) + 0.5)) for w in qs) or 1.0
    out = []
    for d in docs:
        tf = {}
        for w in d:
            tf[w] = tf.get(w, 0) + 1
        s = 0.0
        for w in qs:
            f = tf.get(w, 0)
            if f:
                idf = math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5))
                s += idf * f * (k1 + 1) / (f + k1 * (1 - b + b * len(d) / avg))
        # coverage of the query matters as much as the overlap weight: "revenue per region" vs "revenue"
        cover = len(qs & set(d)) / len(qs)
        out.append(min(1.0, s / best) * (0.5 + 0.5 * cover))
    return out


SENTENCE_ID = "minilm-l6:384"


def _embed(text: str):
    """Meaning vector of a question / passage: the bundled local sentence model (all-MiniLM-L6), else the hashing embedder."""
    try:
        from core.rag import sentence_encoder
        if sentence_encoder.available():
            return SENTENCE_ID, np.asarray(sentence_encoder.encode_one(text[:2000]), dtype=np.float32).tobytes()
    except Exception as exc:  # noqa: BLE001
        log.info("sentence model unavailable: %s", type(exc).__name__)
    try:
        from core.rag import embeddings
        provider = embeddings.get_provider()
        try:
            vec = provider.embed_query(text)
        except Exception:  # noqa: BLE001
            provider = embeddings.local_provider()
            vec = provider.embed_query(text)
        return provider.id, np.asarray(vec, dtype=np.float32).tobytes()
    except Exception as exc:  # noqa: BLE001 - lexical search still works without a vector
        log.info("history embedding unavailable: %s", type(exc).__name__)
        return None, None


_PROVIDERS: dict = {}


def _cosines(question: str, rows) -> list[float] | None:
    by_emb = {}
    for i, r in enumerate(rows):
        if r["embedder"] and r["vec"]:
            by_emb.setdefault(r["embedder"], []).append(i)
    if not by_emb:
        return None
    out = [0.0] * len(rows)
    from core.rag import embeddings
    for emb, idx in by_emb.items():
        try:
            if emb == SENTENCE_ID:
                from core.rag import sentence_encoder
                if not sentence_encoder.available():
                    continue
                qv = np.asarray(sentence_encoder.encode_one(question[:2000]), dtype=np.float32)
            else:
                p = _PROVIDERS.get(emb) or embeddings.provider_from_id(emb)
                _PROVIDERS[emb] = p
                qv = np.asarray(p.embed_query(question), dtype=np.float32)
        except Exception:  # noqa: BLE001
            continue
        qn = float(np.linalg.norm(qv)) or 1.0
        for i in idx:
            v = np.frombuffer(rows[i]["vec"], dtype=np.float32)
            if v.shape != qv.shape:
                continue
            out[i] = max(0.0, float(v @ qv) / (qn * (float(np.linalg.norm(v)) or 1.0)))
    return out


def feedback_verdicts(user_ids, connection_key: str) -> dict:
    """(question, sql) -> latest rating from the feedback store, for the users whose history is in scope."""
    out = {}
    try:
        from core import feedback
        store = feedback.get_store()
        for uid in user_ids:
            for f in sorted(store.list_feedback(uid, connection_key), key=lambda x: x.get("id") or 0):
                out[(str(f.get("question") or "").strip().lower(), str(f.get("sql_text") or "").strip())] = f.get("rating")
    except Exception as exc:  # noqa: BLE001
        log.info("feedback verdicts unavailable: %s", type(exc).__name__)
    return out


def render_section(examples: list[dict]) -> str:
    if not examples:
        return ""
    lines = ["PREVIOUSLY ANSWERED SIMILAR QUESTIONS (this organisation's history for this database, re-validated against the "
             "current schema; use them as examples of the right tables, joins and filters when they fit the new question - "
             "do not copy one that answers a different question):"]
    for e in examples:
        tag = "verified by a user" if e.get("verified") else "answered successfully"
        when = str(e.get("created_at") or "")[:10]
        lines.append(f"- Q ({tag}, {when}): {e['question']}")
        one_line = re.sub(r"\s+", " ", e["sql_text"]).strip()
        lines.append(f"  SQL: {one_line}")
        if e.get("schema_changed"):
            lines.append(f"  note: the structure of {', '.join(e['schema_changed'])} changed since; check the columns")
        if e.get("relative_dates"):
            lines.append(f"  note: its dates were fixed on {when}; recompute relative dates for today")
    return "\n".join(lines)


_STORE: HistoryStore | None = None
_STORE_LOCK = threading.Lock()


def get_store() -> HistoryStore | None:
    global _STORE
    if not Config.HISTORY_KNOWLEDGE:
        return None
    with _STORE_LOCK:
        if _STORE is None or _STORE.path != Config.HISTORY_DB_PATH:
            os.makedirs(os.path.dirname(os.path.abspath(Config.HISTORY_DB_PATH)) or ".", exist_ok=True)
            _STORE = HistoryStore(Config.HISTORY_DB_PATH)
        return _STORE
