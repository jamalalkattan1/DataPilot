"""Company documents as retrieval knowledge: files an organisation uploads (policies, manuals, glossaries, data documentation,
reports) are parsed, chunked, embedded and indexed per tenant (optionally per connection); relevant passages are retrieved for a
question with their source (file name, version, passage number) and given to SQL generation as supporting knowledge.

Formats: .txt .md .csv .tsv .json .html .htm .xml (text), .docx (Office Open XML, standard library), .xlsx (openpyxl);
.pdf only when the optional `pypdf` package is installed (otherwise refused with a clear message - no other parser is used).
Updates: uploading a file with the same name in the same scope replaces the earlier version (its passages are removed);
an identical re-upload is a no-op. Deletion removes the document and all its passages.
Retrieval: lexical (BM25) and meaning (sentence embeddings) similarity combined; passages below COMPANY_DOCS_MIN_SCORE are not
used, so an unrelated question gets no document context. Isolation: a search sees only its own tenant (and its connection's or
the tenant-wide documents)."""
from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import logging
import os
import re
import sqlite3
import threading
import zipfile
from datetime import datetime, timezone
from xml.etree import ElementTree

import numpy as np

from config import Config
from core.rag import history_knowledge as _hk

log = logging.getLogger("datapilot.docs")

TEXT_EXT = {".txt", ".md", ".csv", ".tsv", ".json", ".html", ".htm", ".xml"}
SUPPORTED = TEXT_EXT | {".docx", ".xlsx", ".pdf"}
CHUNK_CHARS = 900
OVERLAP_CHARS = 150


class UnsupportedDocument(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------ parsing
def extract_text(filename: str, data: bytes) -> str:
    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in SUPPORTED:
        raise UnsupportedDocument(f"unsupported file type '{ext or '?'}' (supported: {', '.join(sorted(SUPPORTED))})")
    if len(data) > Config.COMPANY_DOCS_MAX_MB * 1024 * 1024:
        raise UnsupportedDocument(f"file is larger than {Config.COMPANY_DOCS_MAX_MB} MB")
    if ext in TEXT_EXT:
        text = _decode(data)
        if ext in (".html", ".htm", ".xml"):
            text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
            text = html.unescape(re.sub(r"(?s)<[^>]+>", " ", text))
        elif ext == ".json":
            try:
                text = _flatten_json(json.loads(text))
            except ValueError:
                pass
        elif ext in (".csv", ".tsv"):
            rows = list(csv.reader(io.StringIO(text), delimiter="\t" if ext == ".tsv" else ","))
            text = "\n".join(" | ".join(c.strip() for c in r) for r in rows if any(c.strip() for c in r))
        return _normalise(text)
    if ext == ".docx":
        return _normalise(_docx_text(data))
    if ext == ".xlsx":
        return _normalise(_xlsx_text(data))
    return _normalise(_pdf_text(data))


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _normalise(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    return re.sub(r"\n\s*\n\s*\n+", "\n\n", text).strip()


def _flatten_json(obj, prefix="") -> str:
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.append(_flatten_json(v, f"{prefix}{k}: " if not isinstance(v, (dict, list)) else f"{prefix}{k} > "))
    elif isinstance(obj, list):
        out.extend(_flatten_json(v, prefix) for v in obj)
    else:
        out.append(f"{prefix}{obj}")
    return "\n".join(x for x in out if x)


def _docx_text(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if z.getinfo("word/document.xml").file_size > 50 * 1024 * 1024:
                raise UnsupportedDocument("document body is too large")
            xml = z.read("word/document.xml")
    except (KeyError, zipfile.BadZipFile) as exc:
        raise UnsupportedDocument("not a valid .docx file") from exc
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    root = ElementTree.fromstring(xml)
    paras = []
    for p in root.iter(ns + "p"):
        paras.append("".join(t.text or "" for t in p.iter(ns + "t")))
    return "\n\n".join(x for x in paras if x.strip())


def _xlsx_text(data: bytes) -> str:
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise UnsupportedDocument("not a readable .xlsx file") from exc
    out = []
    for ws in wb.worksheets:
        out.append(f"Sheet: {ws.title}")
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i >= 20000:
                break
            cells = [str(c).strip() for c in row if c is not None and str(c).strip()]
            if cells:
                out.append(" | ".join(cells))
    return "\n".join(out)


def _pdf_text(data: bytes) -> str:
    try:
        import pypdf  # optional; not installed by default
    except ImportError as exc:
        raise UnsupportedDocument("PDF support needs the optional 'pypdf' package (not installed); upload the text, .docx or "
                                  ".md version instead") from exc
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        return "\n\n".join((p.extract_text() or "") for p in reader.pages[:2000])
    except Exception as exc:  # noqa: BLE001
        raise UnsupportedDocument("the PDF could not be read") from exc


def chunk(text: str, size: int = CHUNK_CHARS, overlap: int = OVERLAP_CHARS) -> list[str]:
    """Paragraph-aware chunks of about `size` characters; a long paragraph is split on sentence ends, then hard-split."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    pieces = []
    for p in paras:
        if len(p) <= size:
            pieces.append(p)
            continue
        sent = re.split(r"(?<=[.!?;])\s+", p)
        cur = ""
        for s in sent:
            while len(s) > size:
                pieces.append(s[:size])
                s = s[size - overlap:]
            if len(cur) + len(s) + 1 > size and cur:
                pieces.append(cur)
                cur = cur[-overlap:] + " " + s if overlap else s
            else:
                cur = (cur + " " + s).strip()
        if cur:
            pieces.append(cur)
    out, cur = [], ""
    for p in pieces:   # small paragraphs are packed together so a passage keeps its context
        if cur and len(cur) + len(p) + 2 > size:
            out.append(cur)
            cur = p
        else:
            cur = (cur + "\n\n" + p).strip()
    if cur:
        out.append(cur)
    return out


# ------------------------------------------------------------------ store
class DocStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS cd_document (
                id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, connection_key TEXT, filename TEXT NOT NULL,
                sha256 TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, chars INTEGER, chunks INTEGER, uploaded_by INTEGER,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE UNIQUE INDEX IF NOT EXISTS ux_cd_doc ON cd_document (tenant, IFNULL(connection_key, ''), filename);
            CREATE TABLE IF NOT EXISTS cd_chunk (
                id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id INTEGER NOT NULL REFERENCES cd_document(id) ON DELETE CASCADE,
                n INTEGER NOT NULL, text TEXT NOT NULL, embedder TEXT, vec BLOB);
            CREATE INDEX IF NOT EXISTS ix_cd_chunk ON cd_chunk (doc_id);
            """)
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def ingest(self, tenant, filename: str, data: bytes, *, connection_key: str | None = None, user_id=None) -> dict:
        filename = os.path.basename(str(filename or "")).strip()[:200]
        if not filename:
            raise UnsupportedDocument("a file name is required")
        text = extract_text(filename, data)
        if not text:
            raise UnsupportedDocument("the file contains no readable text")
        digest = hashlib.sha256(data).hexdigest()
        parts = chunk(text)[: Config.COMPANY_DOCS_MAX_CHUNKS]
        vecs = [_hk._embed(p) for p in parts]
        with self._lock:
            conn = self._connect()
            try:
                old = conn.execute("SELECT * FROM cd_document WHERE tenant = ? AND IFNULL(connection_key, '') = ? AND filename = ?",
                                   (str(tenant), connection_key or "", filename)).fetchone()
                if old is not None and old["sha256"] == digest:
                    return {"id": old["id"], "filename": filename, "version": old["version"], "chunks": old["chunks"], "unchanged": True}
                conn.execute("BEGIN")
                if old is not None:
                    conn.execute("DELETE FROM cd_chunk WHERE doc_id = ?", (old["id"],))
                    conn.execute("UPDATE cd_document SET sha256 = ?, version = version + 1, chars = ?, chunks = ?, uploaded_by = ?, "
                                 "updated_at = ? WHERE id = ?", (digest, len(text), len(parts), user_id, _now(), old["id"]))
                    doc_id, version = old["id"], old["version"] + 1
                else:
                    cur = conn.execute("INSERT INTO cd_document (tenant, connection_key, filename, sha256, chars, chunks, uploaded_by, "
                                       "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                                       (str(tenant), connection_key, filename, digest, len(text), len(parts), user_id, _now(), _now()))
                    doc_id, version = cur.lastrowid, 1
                conn.executemany("INSERT INTO cd_chunk (doc_id, n, text, embedder, vec) VALUES (?,?,?,?,?)",
                                 [(doc_id, i + 1, p, e, v) for i, (p, (e, v)) in enumerate(zip(parts, vecs))])
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK") if conn.in_transaction else None
                raise
            finally:
                conn.close()
        return {"id": doc_id, "filename": filename, "version": version, "chunks": len(parts), "chars": len(text),
                "replaced": old is not None}

    def list(self, tenant, connection_key: str | None = None) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM cd_document WHERE tenant = ? AND (connection_key IS NULL OR connection_key = ?) "
                                "ORDER BY filename", (str(tenant), connection_key or "")).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]

    def delete(self, tenant, doc_id: int) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                return conn.execute("DELETE FROM cd_document WHERE id = ? AND tenant = ?", (doc_id, str(tenant))).rowcount > 0
            finally:
                conn.close()

    def purge(self, *, tenants=(), connection_keys=()) -> int:
        clauses, args = [], []
        for col, vals in (("tenant", [str(t) for t in tenants]), ("connection_key", [str(k) for k in connection_keys])):
            if vals:
                clauses.append(f"{col} IN ({','.join('?' * len(vals))})")
                args += vals
        if not clauses:
            return 0
        with self._lock:
            conn = self._connect()
            try:
                return conn.execute("DELETE FROM cd_document WHERE " + " OR ".join(clauses), args).rowcount
            finally:
                conn.close()

    def search(self, tenant, connection_key: str | None, question: str, *, k: int | None = None, schema_words=None) -> list[dict]:
        """`schema_words`: stemmed words of the database's own table / column names. A passage that shares only such a word with
        the question ('customers' in 'how many customers') adds nothing the schema does not say; it needs a question word beyond
        the schema (a business term, a rule) or two shared words."""
        k = k or Config.COMPANY_DOCS_MAX_PASSAGES
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT c.id, c.doc_id, c.n, c.text, c.embedder, c.vec, d.filename, d.version, d.updated_at FROM cd_chunk c "
                "JOIN cd_document d ON d.id = c.doc_id WHERE d.tenant = ? AND (d.connection_key IS NULL OR d.connection_key = ?) "
                "LIMIT ?", (str(tenant), connection_key or "", Config.COMPANY_DOCS_MAX_SCAN)).fetchall()
        finally:
            conn.close()
        if not rows:
            return []
        q_tok = _hk.tokens(question)
        toks = [_hk.tokens(r["text"]) for r in rows]
        lex = _hk._bm25(q_tok, toks)
        schema_words = set(schema_words or ())
        sem = _hk._cosines(question, rows)
        scored = []
        for i, r in enumerate(rows):
            s = 0.55 * lex[i] + 0.45 * sem[i] if sem is not None else lex[i]
            shared = set(q_tok) & set(toks[i])
            if not shared:       # meaning similarity alone is too loose for long passages: a shared word is required
                s *= 0.5
            elif len(shared) < 2 and not (shared - schema_words):
                continue
            if s >= Config.COMPANY_DOCS_MIN_SCORE:
                scored.append((s, r))
        scored.sort(key=lambda x: -x[0])
        out, per_doc = [], {}
        for s, r in scored:
            if per_doc.get(r["doc_id"], 0) >= 2:     # source diversity: at most two passages from one document
                continue
            per_doc[r["doc_id"]] = per_doc.get(r["doc_id"], 0) + 1
            out.append({"doc_id": r["doc_id"], "filename": r["filename"], "version": r["version"], "passage": r["n"],
                        "text": r["text"], "score": round(s, 4), "updated_at": r["updated_at"]})
            if len(out) >= k:
                break
        return out


def render_section(passages: list[dict], budget: int | None = None) -> str:
    if not passages:
        return ""
    budget = budget or Config.COMPANY_DOCS_CONTEXT_CHARS
    lines = ["COMPANY DOCUMENTS (excerpts from this organisation's uploaded files; use their definitions and rules when they apply "
             "to the question; the source of each excerpt is in brackets):"]
    used = len(lines[0])
    for p in passages:
        body = " ".join(p["text"].split())
        head = f"[{p['filename']} v{p['version']}, passage {p['passage']}] "
        room = budget - used - len(head)
        if room < 80:
            break
        line = head + (body if len(body) <= room else body[: room - 3] + "...")
        lines.append(line)
        used += len(line)
    return "\n".join(lines)


_STORE: DocStore | None = None
_STORE_LOCK = threading.Lock()


def get_store() -> DocStore | None:
    global _STORE
    if not Config.COMPANY_DOCS:
        return None
    with _STORE_LOCK:
        if _STORE is None or _STORE.path != Config.COMPANY_DOCS_DB_PATH:
            os.makedirs(os.path.dirname(os.path.abspath(Config.COMPANY_DOCS_DB_PATH)) or ".", exist_ok=True)
            _STORE = DocStore(Config.COMPANY_DOCS_DB_PATH)
        return _STORE


def as_vector(blob) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)
