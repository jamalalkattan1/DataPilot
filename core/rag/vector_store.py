"""Embedded vector database for DataPilot's semantic index.

Backed by a dedicated SQLite file (separate from app_data.db): embeddings are
stored as float32 BLOBs and searched by exact cosine similarity with numpy,
combined with an FTS5/BM25 keyword index. Every read and write is scoped by
`user_id`, so one user's index can never be reached through another user's
session even if an index id is guessed."""
from __future__ import annotations

import itertools
import json
import re
import sqlite3
import threading
from datetime import datetime, timezone

import numpy as np

from core.rag import lexicon


class VectorStoreError(Exception):
    pass


INDEX_FIELDS = {
    "label", "db_type", "dialect", "status", "phase", "progress", "message", "error", "embedder_id",
    "embedding_dim", "schema_fingerprint", "table_fingerprints", "builder_version", "doc_count",
    "table_count", "semantic_mode", "degraded", "stats", "last_check_at", "started_at", "finished_at",
}
_JSON_FIELDS = {"table_fingerprints", "stats"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_STORE_TOKENS = itertools.count(1)


class VectorStore:
    def __init__(self, path: str):
        self.path = path
        self.token = next(_STORE_TOKENS)
        self._lock = threading.RLock()
        self._cache: dict[int, tuple] = {}
        self.fts_available = False
        self._init()

    def _connect(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        except sqlite3.Error as exc:
            raise VectorStoreError(f"Vector store unavailable: {exc}") from exc
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init(self) -> None:
        try:
            conn = self._connect()
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS vs_indexes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                connection_key TEXT NOT NULL,
                label TEXT DEFAULT '', db_type TEXT DEFAULT '', dialect TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                phase TEXT DEFAULT '', progress REAL DEFAULT 0, message TEXT DEFAULT '', error TEXT DEFAULT '',
                embedder_id TEXT DEFAULT '', embedding_dim INTEGER DEFAULT 0,
                schema_fingerprint TEXT DEFAULT '', table_fingerprints TEXT DEFAULT '{}',
                builder_version INTEGER DEFAULT 0, doc_count INTEGER DEFAULT 0, table_count INTEGER DEFAULT 0,
                semantic_mode TEXT DEFAULT '', degraded INTEGER DEFAULT 0, stats TEXT DEFAULT '{}',
                version INTEGER NOT NULL DEFAULT 0,
                created_at TEXT, updated_at TEXT, last_check_at TEXT, started_at TEXT, finished_at TEXT,
                UNIQUE (user_id, connection_key)
            );
            CREATE TABLE IF NOT EXISTS vs_docs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                index_id INTEGER NOT NULL REFERENCES vs_indexes(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL,
                object_key TEXT NOT NULL, doc_type TEXT NOT NULL,
                schema_name TEXT DEFAULT '', table_name TEXT DEFAULT '', column_name TEXT DEFAULT '',
                text TEXT NOT NULL, payload TEXT DEFAULT '{}',
                verification TEXT DEFAULT 'verified', confidence REAL DEFAULT 1.0,
                content_hash TEXT NOT NULL, embedding BLOB,
                UNIQUE (index_id, object_key)
            );
            CREATE INDEX IF NOT EXISTS ix_vs_docs_lookup ON vs_docs (index_id, user_id, doc_type);
            CREATE TABLE IF NOT EXISTS vs_table_state (
                index_id INTEGER NOT NULL REFERENCES vs_indexes(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL,
                table_name TEXT NOT NULL, fingerprint TEXT NOT NULL,
                profile TEXT DEFAULT '{}', semantics TEXT DEFAULT '{}',
                PRIMARY KEY (index_id, table_name)
            );
            CREATE TABLE IF NOT EXISTS vs_definitions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL, connection_key TEXT NOT NULL,
                object_key TEXT NOT NULL, text TEXT NOT NULL, updated_at TEXT,
                UNIQUE (user_id, connection_key, object_key)
            );
            """)
            try:
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS vs_fts USING fts5("
                    "text, doc_id UNINDEXED, index_id UNINDEXED, tokenize='porter unicode61')")
                self.fts_available = True
            except sqlite3.OperationalError:
                self.fts_available = False
            conn.close()
        except sqlite3.Error as exc:
            raise VectorStoreError(f"Vector store unavailable: {exc}") from exc

    # ------------------------------------------------------------ indexes
    @staticmethod
    def _index_row(row) -> dict | None:
        if row is None:
            return None
        out = dict(row)
        for f in _JSON_FIELDS:
            try:
                out[f] = json.loads(out.get(f) or "{}")
            except json.JSONDecodeError:
                out[f] = {}
        out["degraded"] = bool(out.get("degraded"))
        return out

    def get_index(self, user_id: int, connection_key: str) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM vs_indexes WHERE user_id=? AND connection_key=?",
                               (user_id, connection_key)).fetchone()
            return self._index_row(row)
        finally:
            conn.close()

    def ensure_index(self, user_id: int, connection_key: str, label: str = "", db_type: str = "",
                     dialect: str = "") -> dict:
        conn = self._connect()
        try:
            now = _now()
            conn.execute(
                "INSERT OR IGNORE INTO vs_indexes (user_id, connection_key, label, db_type, dialect, status, "
                "created_at, updated_at) VALUES (?,?,?,?,?, 'pending', ?, ?)",
                (user_id, connection_key, label, db_type, dialect, now, now))
            row = conn.execute("SELECT * FROM vs_indexes WHERE user_id=? AND connection_key=?",
                               (user_id, connection_key)).fetchone()
            return self._index_row(row)
        finally:
            conn.close()

    def update_index(self, user_id: int, index_id: int, bump_version: bool = False, **fields) -> None:
        unknown = set(fields) - INDEX_FIELDS
        if unknown:
            raise VectorStoreError(f"Unknown index fields: {sorted(unknown)}")
        sets, values = [], []
        for key, value in fields.items():
            if key in _JSON_FIELDS:
                value = json.dumps(value, default=str)
            if key == "degraded":
                value = 1 if value else 0
            sets.append(f"{key}=?")
            values.append(value)
        sets.append("updated_at=?")
        values.append(_now())
        if bump_version:
            sets.append("version=version+1")
        conn = self._connect()
        try:
            conn.execute(f"UPDATE vs_indexes SET {', '.join(sets)} WHERE id=? AND user_id=?",
                         (*values, index_id, user_id))
        finally:
            conn.close()

    def delete_index(self, user_id: int, connection_key: str) -> bool:
        conn = self._connect()
        try:
            row = conn.execute("SELECT id FROM vs_indexes WHERE user_id=? AND connection_key=?",
                               (user_id, connection_key)).fetchone()
            if not row:
                return False
            index_id = row["id"]
            conn.execute("BEGIN IMMEDIATE")
            if self.fts_available:
                conn.execute("DELETE FROM vs_fts WHERE index_id=?", (index_id,))
            conn.execute("DELETE FROM vs_docs WHERE index_id=? AND user_id=?", (index_id, user_id))
            conn.execute("DELETE FROM vs_table_state WHERE index_id=? AND user_id=?", (index_id, user_id))
            conn.execute("DELETE FROM vs_definitions WHERE user_id=? AND connection_key=?",
                         (user_id, connection_key))
            conn.execute("DELETE FROM vs_indexes WHERE id=? AND user_id=?", (index_id, user_id))
            conn.execute("COMMIT")
            with self._lock:
                self._cache.pop(index_id, None)
            return True
        finally:
            conn.close()

    def mark_interrupted(self, keep: set | None = None) -> int:
        """Running indexes -> failed (the process running them stopped). `keep`: (user_id, connection_key) pairs owned by a
        live durable worker job (Phase 5.3); those are left alone."""
        conn = self._connect()
        try:
            if not keep:
                cur = conn.execute(
                    "UPDATE vs_indexes SET status='failed', phase='', error='Indexing was interrupted by a server "
                    "restart. Use re-index to retry.', updated_at=? WHERE status='running'", (_now(),))
                return cur.rowcount
            rows = conn.execute("SELECT id, user_id, connection_key FROM vs_indexes WHERE status='running'").fetchall()
            ids = [r[0] for r in rows if (r[1], r[2]) not in keep]
            for i in ids:
                conn.execute(
                    "UPDATE vs_indexes SET status='failed', phase='', error='Indexing was interrupted by a server "
                    "restart. Use re-index to retry.', updated_at=? WHERE id=? AND status='running'", (_now(), i))
            return len(ids)
        finally:
            conn.close()

    # --------------------------------------------------------- table state
    def load_table_states(self, user_id: int, index_id: int) -> dict:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT table_name, fingerprint, profile, semantics FROM vs_table_state "
                "WHERE index_id=? AND user_id=?", (index_id, user_id)).fetchall()
            return {r["table_name"]: {"fingerprint": r["fingerprint"], "profile": json.loads(r["profile"] or "{}"),
                                       "semantics": json.loads(r["semantics"] or "{}")} for r in rows}
        finally:
            conn.close()

    def doc_state(self, user_id: int, index_id: int) -> dict:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT object_key, content_hash, embedding IS NOT NULL AS has_vec FROM vs_docs "
                "WHERE index_id=? AND user_id=?", (index_id, user_id)).fetchall()
            return {r["object_key"]: (r["content_hash"], bool(r["has_vec"])) for r in rows}
        finally:
            conn.close()

    def knowledge_fingerprints(self, user_id: int, index_id: int, tables: list[str]) -> dict:
        """table -> hash of the content of every document about that table (meaning, columns, relationships, confirmed
        definitions). Changes when anything the engine knows about the table changes; used for selective cache invalidation."""
        import hashlib
        if not tables:
            return {}
        conn = self._connect()
        try:
            marks = ",".join("?" * len(tables))
            rows = conn.execute(f"SELECT table_name, object_key, content_hash FROM vs_docs WHERE index_id=? AND user_id=? "
                                f"AND table_name IN ({marks}) ORDER BY table_name, object_key", (index_id, user_id, *tables)).fetchall()
        finally:
            conn.close()
        out: dict = {}
        for r in rows:
            out.setdefault(r["table_name"], hashlib.sha256()).update(f"{r['object_key']}={r['content_hash']};".encode())
        return {t: (out[t].hexdigest()[:16] if t in out else "") for t in tables}

    def commit_build(self, user_id: int, index_id: int, upserts: list[dict], delete_keys: list[str],
                     table_states: dict, removed_tables: list[str], index_fields: dict) -> None:
        """Applies a whole (re)build atomically: either every document, table
        state and index-status change lands, or none does."""
        conn = self._connect()
        try:
            owner = conn.execute("SELECT 1 FROM vs_indexes WHERE id=? AND user_id=?", (index_id, user_id)).fetchone()
            if not owner:
                raise VectorStoreError("Index not found for this user.")
            conn.execute("BEGIN IMMEDIATE")
            try:
                for key in delete_keys:
                    self._delete_doc(conn, index_id, user_id, key)
                for doc in upserts:
                    emb = doc.get("embedding")
                    blob = np.asarray(emb, dtype=np.float32).tobytes() if emb is not None else None
                    self._delete_doc(conn, index_id, user_id, doc["object_key"])
                    cur = conn.execute(
                        "INSERT INTO vs_docs (index_id, user_id, object_key, doc_type, schema_name, table_name, "
                        "column_name, text, payload, verification, confidence, content_hash, embedding) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (index_id, user_id, doc["object_key"], doc["doc_type"], doc.get("schema_name", ""),
                         doc.get("table_name", ""), doc.get("column_name", ""), doc["text"],
                         json.dumps(doc.get("payload", {}), default=str), doc.get("verification", "verified"),
                         float(doc.get("confidence", 1.0)), doc["content_hash"], blob))
                    if self.fts_available:
                        conn.execute("INSERT INTO vs_fts (rowid, text, doc_id, index_id) VALUES (?,?,?,?)",
                                     (cur.lastrowid, doc["text"], cur.lastrowid, index_id))
                for table in removed_tables:
                    conn.execute("DELETE FROM vs_table_state WHERE index_id=? AND user_id=? AND table_name=?",
                                 (index_id, user_id, table))
                for table, state in table_states.items():
                    conn.execute(
                        "INSERT OR REPLACE INTO vs_table_state (index_id, user_id, table_name, fingerprint, profile, "
                        "semantics) VALUES (?,?,?,?,?,?)",
                        (index_id, user_id, table, state["fingerprint"],
                         json.dumps(state.get("profile", {}), default=str),
                         json.dumps(state.get("semantics", {}), default=str)))
                fields = dict(index_fields)
                sets, values = [], []
                for key, value in fields.items():
                    if key not in INDEX_FIELDS:
                        raise VectorStoreError(f"Unknown index field {key}")
                    if key in _JSON_FIELDS:
                        value = json.dumps(value, default=str)
                    if key == "degraded":
                        value = 1 if value else 0
                    sets.append(f"{key}=?")
                    values.append(value)
                sets += ["updated_at=?", "version=version+1"]
                values.append(_now())
                conn.execute(f"UPDATE vs_indexes SET {', '.join(sets)} WHERE id=? AND user_id=?",
                             (*values, index_id, user_id))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            with self._lock:
                self._cache.pop(index_id, None)
        except sqlite3.Error as exc:
            raise VectorStoreError(f"Vector store write failed: {exc}") from exc
        finally:
            conn.close()

    def _delete_doc(self, conn, index_id: int, user_id: int, object_key: str) -> None:
        row = conn.execute("SELECT id FROM vs_docs WHERE index_id=? AND user_id=? AND object_key=?",
                           (index_id, user_id, object_key)).fetchone()
        if row:
            if self.fts_available:
                conn.execute("DELETE FROM vs_fts WHERE rowid=?", (row["id"],))
            conn.execute("DELETE FROM vs_docs WHERE id=?", (row["id"],))

    # ----------------------------------------------------------- retrieval
    def _owned_version(self, conn, user_id: int, index_id: int) -> int:
        row = conn.execute("SELECT version FROM vs_indexes WHERE id=? AND user_id=?", (index_id, user_id)).fetchone()
        if not row:
            raise VectorStoreError("Index not found for this user.")
        return row["version"]

    def _matrix(self, conn, user_id: int, index_id: int):
        version = self._owned_version(conn, user_id, index_id)
        with self._lock:
            cached = self._cache.get(index_id)
            if cached and cached[0] == version:
                return cached[1], cached[2], cached[3]
        rows = conn.execute(
            "SELECT object_key, doc_type, embedding FROM vs_docs WHERE index_id=? AND user_id=? "
            "AND embedding IS NOT NULL ORDER BY id", (index_id, user_id)).fetchall()
        keys = [r["object_key"] for r in rows]
        types = [r["doc_type"] for r in rows]
        matrix = (np.vstack([np.frombuffer(r["embedding"], dtype=np.float32) for r in rows])
                  if rows else np.zeros((0, 1), dtype=np.float32))
        with self._lock:
            self._cache[index_id] = (version, keys, types, matrix)
        return keys, types, matrix

    def search_vectors(self, user_id: int, index_id: int, query_vec: np.ndarray, k: int = 40,
                       doc_types: list[str] | None = None) -> list[tuple[str, float]]:
        conn = self._connect()
        try:
            keys, types, matrix = self._matrix(conn, user_id, index_id)
        except sqlite3.Error as exc:
            raise VectorStoreError(f"Vector search failed: {exc}") from exc
        finally:
            conn.close()
        if matrix.shape[0] == 0:
            return []
        q = np.asarray(query_vec, dtype=np.float32)
        if matrix.shape[1] != q.shape[0]:
            raise VectorStoreError("Query embedding dimension does not match the index.")
        scores = matrix @ q
        if doc_types:
            mask = np.array([t in doc_types for t in types])
            scores = np.where(mask, scores, -np.inf)
        order = np.argsort(-scores)[:k]
        return [(keys[i], float(scores[i])) for i in order if np.isfinite(scores[i])]

    @staticmethod
    def _fts_query(text: str) -> str:
        terms = []
        for tok in re.findall(r"[A-Za-z0-9]+", text.lower()):
            if len(tok) >= 2 and tok not in lexicon.FUNCTION_WORDS and tok not in terms:
                terms.append(tok)
        return " OR ".join(f'"{t}"' for t in terms[:40])

    def search_keywords(self, user_id: int, index_id: int, query: str, k: int = 40) -> list[tuple[str, float]]:
        match = self._fts_query(query)
        if not match:
            return []
        conn = self._connect()
        try:
            self._owned_version(conn, user_id, index_id)
            if self.fts_available:
                rows = conn.execute(
                    "SELECT d.object_key AS object_key, bm25(vs_fts) AS score FROM vs_fts "
                    "JOIN vs_docs d ON d.id = vs_fts.rowid "
                    "WHERE vs_fts MATCH ? AND vs_fts.index_id = ? AND d.user_id = ? ORDER BY score LIMIT ?",
                    (match, index_id, user_id, k)).fetchall()
                return [(r["object_key"], -float(r["score"])) for r in rows]
            q_tokens = {lexicon.singularize(t) for t in re.findall(r"[A-Za-z0-9]+", query.lower())}
            scored = []
            for r in conn.execute("SELECT object_key, text FROM vs_docs WHERE index_id=? AND user_id=?",
                                  (index_id, user_id)):
                words = {lexicon.singularize(w) for w in lexicon.split_words(r["text"])}
                overlap = len(q_tokens & words)
                if overlap:
                    scored.append((r["object_key"], float(overlap)))
            return sorted(scored, key=lambda x: -x[1])[:k]
        except sqlite3.Error as exc:
            raise VectorStoreError(f"Keyword search failed: {exc}") from exc
        finally:
            conn.close()

    def get_docs(self, user_id: int, index_id: int, keys: list[str] | None = None,
                 doc_type: str | None = None) -> list[dict]:
        conn = self._connect()
        try:
            self._owned_version(conn, user_id, index_id)
            sql = ("SELECT object_key, doc_type, schema_name, table_name, column_name, text, payload, verification, "
                   "confidence FROM vs_docs WHERE index_id=? AND user_id=?")
            params: list = [index_id, user_id]
            if doc_type:
                sql += " AND doc_type=?"
                params.append(doc_type)
            if keys is not None:
                if not keys:
                    return []
                sql += f" AND object_key IN ({','.join('?' * len(keys))})"
                params.extend(keys)
            out = []
            for r in conn.execute(sql, params):
                d = dict(r)
                d["payload"] = json.loads(d["payload"] or "{}")
                out.append(d)
            return out
        except sqlite3.Error as exc:
            raise VectorStoreError(f"Vector store read failed: {exc}") from exc
        finally:
            conn.close()

    def get_docs_for_tables(self, user_id: int, index_id: int, tables: list[str],
                            doc_types: list[str] | None = None) -> list[dict]:
        if not tables:
            return []
        conn = self._connect()
        try:
            self._owned_version(conn, user_id, index_id)
            sql = ("SELECT object_key, doc_type, table_name, column_name, text, payload, verification, confidence "
                   f"FROM vs_docs WHERE index_id=? AND user_id=? AND table_name IN ({','.join('?' * len(tables))})")
            params: list = [index_id, user_id, *tables]
            if doc_types:
                sql += f" AND doc_type IN ({','.join('?' * len(doc_types))})"
                params.extend(doc_types)
            out = []
            for r in conn.execute(sql, params):
                d = dict(r)
                d["payload"] = json.loads(d["payload"] or "{}")
                out.append(d)
            return out
        except sqlite3.Error as exc:
            raise VectorStoreError(f"Vector store read failed: {exc}") from exc
        finally:
            conn.close()

    # --------------------------------------------------------- definitions
    def put_definition(self, user_id: int, connection_key: str, object_key: str, text: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO vs_definitions (user_id, connection_key, object_key, text, updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(user_id, connection_key, object_key) DO UPDATE SET text=excluded.text, "
                "updated_at=excluded.updated_at", (user_id, connection_key, object_key, text, _now()))
        finally:
            conn.close()

    def list_definitions(self, user_id: int, connection_key: str) -> dict:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT object_key, text FROM vs_definitions WHERE user_id=? AND connection_key=?",
                                (user_id, connection_key)).fetchall()
            return {r["object_key"]: r["text"] for r in rows}
        finally:
            conn.close()

    def delete_definition(self, user_id: int, connection_key: str, object_key: str) -> bool:
        conn = self._connect()
        try:
            cur = conn.execute("DELETE FROM vs_definitions WHERE user_id=? AND connection_key=? AND object_key=?",
                               (user_id, connection_key, object_key))
            return cur.rowcount > 0
        finally:
            conn.close()
