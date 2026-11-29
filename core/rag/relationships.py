"""Relationship discovery. Declared foreign keys are verified facts. Everything else is an inference that carries
its evidence, validation numbers, a strength label and its provenance, and is never presented as a foreign key.

Evidence used: identifier normalisation (case, whitespace, prefixes, zero padding), value containment against the
parent's key domain, coverage of that domain, numeric range fit, name affinity, key-like naming, uniqueness /
cardinality, self-reference, small lookup tables, and discriminator-qualified (composite or polymorphic) references.
Ambiguity is resolved by evidence, not by lowering thresholds."""
from __future__ import annotations

import bisect
import logging
import math
import time

import numpy as np

from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError

from functools import lru_cache

from config import Config
from core import db_connector
from core.rag import lexicon, valuenorm
from core.rag.profiler import type_family

log = logging.getLogger("datapilot.rag")

GENERIC_ID_TOKENS = {"id", "identifier", "number", "key", "code"}
SEQUENCE_TOKENS = {"seq", "sequence", "ordinal", "rank", "position", "pos"}
KEYLIKE = {"id", "no", "num", "number", "nr", "nbr", "key", "k", "code", "cd", "ref", "fk", "pk", "idx", "seq"}
# Generic column markers in meaningless identifiers (COL_A7, FLD_12, ATTR_3): they say "this is a column", not a business concept
# ('col' must not be read as 'collateral' and tie a column to loan tables).
COLUMN_MARKERS = {"col", "column", "fld", "field", "attr", "attrib", "attribute"}
# RC-8 (banking full run, 2026-11-22): 73 of 78 'supported/named' references were wrong. Four name readings caused them; each is a
# property of the name, not of a dataset:
#   a measure (its head word is an amount, value, balance, count, score...) was tied to an id through a modifier word
#   (SCR_VAL -> collateral via 'security', RQST_AMT -> application via 'request'): MEASURE_HEADS, checked on the raw head token
#   because the measure list holds full words and abbreviated names never matched it;
#   identical technical names (SEQNO -> SEQNO, LOAD_SEQ -> LOAD_SEQ) were read as naming the same entity: TECHNICAL_TOKENS;
#   a two-letter stem (RV -> RVRS_ID) or a per-parent sequence (ACTV_SEQ -> ACT_ID) passed as an abbreviated column stem;
#   a modifier, not the head, carried the concept (PST_BTCH_NO -> journal via 'posting'): only the head names the referenced entity.
MEASURE_HEADS = {"amt", "amnt", "amount", "val", "value", "bal", "balance", "cnt", "count", "qty", "quantity", "scr", "score", "pct",
                 "percent", "tot", "total", "wgt", "weight", "avg", "average", "sum"}
SEQUENCE_OR_VERSION_TOKENS = {"seq", "sequence", "seqno", "version", "ver", "vers", "rv", "row", "rowid", "hash", "chk", "checksum"}
TECHNICAL_TOKENS = {"seq", "sequence", "seqno", "no", "num", "nbr", "number", "id", "load", "ld", "batch", "btch", "bch", "version", "ver",
                    "vers", "rv", "row", "rowid", "line", "ln", "run", "job", "etl", "hash", "chk", "checksum"}
MIN_CONTAINMENT = 0.9
UNNAMED_CONTAINMENT = 0.98
ACCEPT_CONFIDENCE = 0.4
MIN_COVERAGE = 0.10
MIN_FIT = 0.05
DOMAIN_CAP = 20000
STRONG, SUPPORTED = 0.7, 0.5
MEASURE_TOKENS = {"quantity", "amount", "total", "price", "cost", "rate", "balance", "count", "score", "weight", "percent", "percentage",
                  "discount", "tax", "fee", "value", "credit", "debit", "revenue", "salary", "age", "days", "hours",
                  "duration", "dur", "minute", "minutes", "min", "sec", "second", "seconds", "hour", "gb", "mb", "kb", "byte", "bytes",
                  "volume", "distance", "km", "kg", "length", "size", "affected", "aff", "cnt", "qty", "kwh", "units", "capacity", "target"}
SELF_REF_TOKENS = {"par", "parent", "mgr", "manager", "sup", "supervisor", "boss", "root", "up", "prev", "previous", "orig", "original",
                   "reversal", "rvsl", "rev", "reverses", "reversed", "replaces", "replaced", "prior", "linked", "related"}


class Budget:
    def __init__(self, n: int):
        self.left = int(n)
        self.total = int(n)
        self.refused = 0   # probes (or evaluations) that could not run because the budget was spent

    def grant(self, n: int) -> None:
        self.left += int(n)
        self.total += int(n)

    def take(self) -> bool:
        if self.left <= 0:
            self.refused += 1
            return False
        self.left -= 1
        return True


# Statistics of the last relationship search in this process (indexer reports them; a spent budget is never silent).
LAST_RUN: dict = {}


def declared_relationships(schema) -> list[dict]:
    rels = []
    for table, info in schema.tables.items():
        for fk in info.get("foreign_keys", []):
            if fk.get("ref_table") in schema.tables:
                rels.append({
                    "kind": "verified", "child_table": table, "child_column": fk["column"],
                    "parent_table": fk["ref_table"], "parent_column": fk["ref_column"],
                    "constraint": fk.get("constraint"), "confidence": 1.0, "strength": "declared",
                    "provenance": {"source": "database constraint"},
                })
    return rels


def declared_cardinality(engine, schema, rec: dict) -> str | None:
    """many-to-one when a child value repeats, one-to-one otherwise, for a declared foreign key (inferred relationships get theirs
    from discovery and the exact check). One bounded query; skipped for child tables above EXACT_CHECK_CHILD_MAX rows."""
    if ((schema.tables.get(rec["child_table"]) or {}).get("row_count") or 0) > EXACT_CHECK_CHILD_MAX:
        return None
    q = db_connector.quote_ident
    cc, ct = q(engine, rec["child_column"]), q(engine, rec["child_table"])
    try:
        with db_connector.read_only_connection(engine, 15) as conn:
            dup = conn.execute(text(db_connector.limit_select(engine, f"SELECT 1 FROM {ct} WHERE {cc} IS NOT NULL GROUP BY {cc} HAVING COUNT(*) > 1", 1))).first()
    except Exception:  # noqa: BLE001 - cardinality stays unknown; never guessed
        return None
    return "many-to-one" if dup else "one-to-one"


def _is_keylike(name: str) -> bool:
    toks = lexicon.split_words(name)
    return bool(toks) and (toks[-1] in KEYLIKE or "ref" in toks)


@lru_cache(maxsize=300_000)
def _is_opaque(name: str) -> bool:
    """True when a column name carries no recognisable word (`dh74k`, `c03`, `x7`, `fld_2`): no English word, no known
    abbreviation, no key / structural token. Name-based rules then neither veto nor support a relationship; only data evidence
    decides (requirement: names are never the sole evidence). Phase 6, internal research notes (not published)"""
    toks = [t for t in lexicon.identifier_tokens(name) if t and not t.isdigit()]
    if not toks:
        return True
    for t in toks:
        if t in lexicon.ABBREVIATIONS or t in KEYLIKE or t in STRUCTURAL or t in ROLE_QUALIFIERS or lexicon.is_english(t):
            return False
        if t.isalpha() and len(t) >= 3 and any(v in t for v in "aeiou"):
            return False          # a pronounceable word stem the lexicon does not list (e.g. a domain term): not opaque
    return True


def _group(p: dict) -> str | None:
    kind, family = p.get("value_kind"), p.get("family")
    if family == "int" or (kind == "numeric" and p.get("all_integers")):
        return "int"
    if kind in ("text", "numeric_text", "id_text") and p.get("avg_len", 99) <= 40:
        return "text"
    return None


def _compat(child: dict, parent: dict) -> bool:
    if child["group"] == parent["group"]:
        return True
    text_side = child if child["group"] == "text" else parent
    return text_side["kind"] in ("id_text", "numeric_text")


def _abbreviates(a: str, b: str) -> bool:
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) < 2 or len(long_) - len(short) > 3 or short == long_ or short[0] != long_[0] or short.isdigit():
        return False
    it = iter(long_)
    return all(ch in it for ch in short)


@lru_cache(maxsize=500_000)
@lru_cache(maxsize=300_000)
def _joined(s: str) -> str:
    return "".join(lexicon.split_words(s))


@lru_cache(maxsize=300_000)
def _table_token_set(table: str) -> frozenset:
    return frozenset(lexicon.expand_identifier(table))


def name_affinity(child_table: str, child_col: str, parent_table: str, parent_col: str) -> tuple[float, str]:
    c_tokens = lexicon.expand_identifier(child_col)
    p_tokens = lexicon.expand_identifier(parent_col)
    pt_tokens = _table_token_set(parent_table)
    norm = _joined
    p_generic = not (set(p_tokens) - GENERIC_ID_TOKENS)
    if not p_generic and norm(child_col) == norm(parent_col):
        toks = set(lexicon.identifier_tokens(child_col))
        if toks <= TECHNICAL_TOKENS and toks & SEQUENCE_OR_VERSION_TOKENS:
            # RC-8: SEQNO, LOAD_SEQ, ROW_VER number rows or versions, not an entity shared by both tables; RUN_ID, BATCH_ID and
            # LOAD_ID (no sequence or version word) can name a real run / batch / load table and keep their name evidence
            return 0.0, ""
        return 0.8, "identical column name"
    if p_generic:
        core = [t for t in c_tokens if t not in GENERIC_ID_TOKENS]
        if core and set(core) <= pt_tokens:
            return 0.8, f"'{child_col}' names the parent table '{parent_table}'"
        if core and set(core) & pt_tokens:
            return 0.4, f"'{child_col}' partially matches parent table '{parent_table}'"
        return 0.0, ""
    c_core = {t for t in lexicon.identifier_tokens(child_col) if t not in KEYLIKE}
    p_core = {t for t in lexicon.identifier_tokens(parent_col) if t not in KEYLIKE}
    c_tail = [t for t in lexicon.identifier_tokens(child_col) if t not in KEYLIKE]
    if c_core and c_core == p_core:
        if any(t in SEQUENCE_TOKENS for t in lexicon.identifier_tokens(child_col)) and not any(t in SEQUENCE_TOKENS for t in lexicon.identifier_tokens(parent_col)):
            return 0.0, ""
        return 0.5, "same column stem"
    if len(p_core) == 1 and len(c_tail) >= 2 and c_tail[-1] in p_core and c_tail[-1] not in GENERIC_ID_TOKENS:
        return 0.6, f"role-qualified reference: '{child_col}' ends with the key stem '{c_tail[-1]}' of '{parent_table}'"
    if len(c_core) == 1 and len(p_core) == 1 and _abbreviates(next(iter(c_core)), next(iter(p_core))):
        all_c, all_p = lexicon.identifier_tokens(child_col), lexicon.identifier_tokens(parent_col)
        if len(next(iter(c_core))) < 3:
            return 0.0, ""      # RC-8: a two-letter child stem (RV -> RVRS) abbreviates too many words to name an entity
        if any(t in SEQUENCE_TOKENS for t in all_c) and not any(t in SEQUENCE_TOKENS for t in all_p):
            return 0.0, ""      # RC-8: ACTV_SEQ numbers rows within an activity; it is not the activity's key
        return 0.4, "abbreviated column stem"
    union = set(c_tokens) | set(p_tokens)
    jac = len(set(c_tokens) & set(p_tokens)) / len(union) if union else 0
    if jac >= 0.5:
        bonus = 0.2 if (set(c_tokens) & pt_tokens) else 0.0
        return min(0.7, 0.3 + bonus + 0.2 * jac), "similar column names"
    if c_core and p_core and c_core < p_core and not (c_core & GENERIC_ID_TOKENS):
        return 0.5, f"'{child_col}' names part of the parent key '{parent_col}'"
    raw = lexicon.split_words(child_col)
    if len(raw) >= 2 and raw[-1] == "by" and pt_tokens & PERSON_WORDS:
        return 0.4, f"actor reference: '{child_col}' names who acted, and '{parent_table}' holds people"
    return _concept_affinity(child_col, parent_table, parent_col, child_table)


PERSON_WORDS = {"employee", "user", "staff", "person", "people", "worker", "member", "operator", "agent", "officer", "personnel"}


ROLE_QUALIFIERS = {"old", "new", "orig", "original", "src", "source", "dst", "dest", "destination", "from", "to", "prev", "previous", "curr",
                   "current", "a", "b", "primary", "secondary", "alt", "home", "billing", "bill", "ship", "shipping", "ord", "ordering",
                   "attending", "attn", "assigned", "responsible", "owner", "by"}
STRUCTURAL = {"master", "mst", "mstr", "mast", "ref", "reference", "tbl", "table", "dir", "directory", "hist", "history", "dly", "daily", "log",
              "xref", "lkp", "lookup", "dim", "fact", "fct", "stg", "tmp", "arch", "archive", "inv", "data", "reg", "registry", "roster", "list"}


@lru_cache(maxsize=100_000)
def literal_words(token: str) -> frozenset:
    """The token itself and its listed (conventional) expansions."""
    from core.rag import abbrev
    out = {token, lexicon.singularize(token)}
    for full in list(abbrev.listed().get(token, {})) + list(lexicon.ABBREVIATIONS.get(token, ())):
        if " " not in full:
            out.add(full)
    return frozenset(w for w in out if len(w) >= 3)


@lru_cache(maxsize=100_000)
def concept_words(token: str) -> frozenset:
    """Words a name token may stand for: itself, listed abbreviation expansions, strong orthographic matches in the glossary vocabulary."""
    from core.rag import abbrev
    out = set(literal_words(token))
    for w, score in abbrev.orthographic_candidates(token)[:5]:
        if score >= 0.6:
            out.add(w)
    return frozenset(w for w in out if len(w) >= 3)


@lru_cache(maxsize=100_000)
def _top_ortho(token: str) -> str | None:
    from core.rag import abbrev
    cands = abbrev.orthographic_candidates(token)
    return cands[0][0] if cands and cands[0][1] >= 0.75 else None


ENTITY_KINDS = {"entity", "reference", "document"}


@lru_cache(maxsize=100_000)
def _entity_term(word: str) -> bool:
    from core import packs
    hit = packs.lookup(word, None)
    return bool(hit) and hit[0].kind in ENTITY_KINDS


@lru_cache(maxsize=100_000)
def _related(word: str) -> frozenset:
    from core import packs
    hit = packs.lookup(word, None)
    return frozenset(hit[0].related) if hit else frozenset()


@lru_cache(maxsize=300_000)
def _child_concept_tokens(child_col: str) -> tuple | None:
    all_c = lexicon.identifier_tokens(child_col)
    if set(all_c) & (SEQUENCE_TOKENS | SELF_REF_TOKENS) or set(all_c) & MEASURE_TOKENS:
        return None
    c_toks = tuple(t for t in all_c if t not in KEYLIKE and t not in ROLE_QUALIFIERS and t not in COLUMN_MARKERS and not t.isdigit())
    return c_toks or None


@lru_cache(maxsize=300_000)
def _parent_concepts(parent_table: str, parent_col: str) -> tuple | None:
    all_pc = lexicon.identifier_tokens(parent_col)
    if set(all_pc) & SEQUENCE_TOKENS:
        return None
    p_toks = tuple(t for t in lexicon.identifier_tokens(parent_table) + all_pc if t not in KEYLIKE and t not in STRUCTURAL
                   and t not in COLUMN_MARKERS and not t.isdigit())
    if not p_toks:
        return None
    pc = frozenset().union(*(concept_words(t) for t in p_toks))
    pl = frozenset().union(*(literal_words(t) for t in p_toks))
    top = frozenset(x for x in (_top_ortho(t) for t in p_toks) if x)
    linked_from = {}
    for x in pc:
        for w in _related(x):
            linked_from.setdefault(w, set()).add(x)
    return p_toks, pc, pl, top, {w: frozenset(v) for w, v in linked_from.items()}


@lru_cache(maxsize=300_000)
def _own_concepts(child_table: str) -> frozenset:
    if not child_table:
        return frozenset()
    return frozenset().union(*(concept_words(x) for x in lexicon.identifier_tokens(child_table) if x not in STRUCTURAL and x not in KEYLIKE))


def _concept_affinity(child_col: str, parent_table: str, parent_col: str, child_table: str = "") -> tuple[float, str]:
    """Child key names the parent entity through an abbreviation or a closely related business concept (agent -> employee,
    visit -> encounter, mtr -> meter). Weaker than a literal name match; the caller demands near-complete value containment."""
    c_toks = _child_concept_tokens(child_col)
    if not c_toks:
        return 0.0, ""
    parent = _parent_concepts(parent_table, parent_col)
    if parent is None:
        return 0.0, ""
    p_toks, pc, pl, top, linked_from = parent
    for t in c_toks:
        cw = concept_words(t)
        both = {w for w in (cw & pc) - GENERIC_ID_TOKENS if w in literal_words(t) or w in pl
                or (w == _top_ortho(t) and w in top)}
        if both:
            return 0.45, f"concept: '{t}' and the parent '{parent_table}' both read as '{sorted(both)[0]}'"
    for t in c_toks[-1:]:   # RC-8: only the head names the referenced entity (PST_BTCH_NO is a batch, not a posting journal)
        senses = {w for w in concept_words(t) if w not in (t, lexicon.singularize(t))}
        if len(t) >= 4 and _related(t):
            senses = {t}
        own = _own_concepts(child_table)
        if senses & own:
            continue
        linked = {}
        for w in senses:
            if not _entity_term(w):
                continue
            rel = {x for x in (_related(w) & pc) | linked_from.get(w, frozenset()) if _entity_term(x)}
            if rel:
                linked[w] = rel
        if len(linked) == 1:
            w, rel = next(iter(linked.items()))
            return 0.3, f"concept: '{w}' (from '{t}') is a related business concept of '{sorted(rel)[0]}' ({parent_table})"
    return 0.0, ""


# ------------------------------------------------------------------ database probes
def _fetch_distinct(engine, table: str, column: str, limit: int, where: str = "", params: dict | None = None) -> list | None:
    q = lambda n: db_connector.quote_ident(engine, n)  # noqa: E731
    sql = db_connector.limit_select(engine, f"SELECT DISTINCT {q(column)} FROM {q(table)} WHERE {q(column)} IS NOT NULL"
                                    + (f" AND {where}" if where else ""), limit)
    stmt = text(sql.replace(":", "\\:") if not params else sql)
    try:
        with db_connector.read_only_connection(engine, 8) as conn:
            return [r[0] for r in conn.execute(stmt, params or {}).fetchall()]
    except SQLAlchemyError as exc:
        log.info("Domain fetch failed: %s", type(exc).__name__)
        return None


def _exact_distinct(engine, table: str, column: str, status: dict | None = None) -> int | None:
    """Exact distinct count, used only to settle one strong candidate. F-24: runs in a read-only session with a database-side
    timeout (SOURCE_PROBE_TIMEOUT_SECONDS); on timeout or error it returns None and the candidate keeps its sampled coverage
    (it is never upgraded on missing evidence). `status["reason"]` records why no count was produced."""
    t0 = time.monotonic()
    timeout = float(Config.SOURCE_PROBE_TIMEOUT_SECONDS)
    try:
        q = lambda n: db_connector.quote_ident(engine, n)  # noqa: E731 - namespace-aware (5.5)
        with db_connector.read_only_connection(engine, timeout) as conn:
            value = int(conn.exec_driver_sql(f"SELECT COUNT(DISTINCT {q(column)}) FROM {q(table)}").scalar() or 0)
        if status is not None:
            status["reason"] = "ok"
        return value
    except Exception as exc:  # noqa: BLE001 - optional refinement; never fatal
        if status is not None:
            timed_out = time.monotonic() - t0 >= timeout * 0.9 or "interrupt" in str(exc).lower() or "timeout" in str(exc).lower()
            status["reason"] = "timeout" if timed_out else f"error:{type(exc).__name__}"
        log.info("Exact distinct count skipped for %s.%s: %s", table, column, type(exc).__name__)
        return None


HIERARCHY_CHECK_ROWS = 50000


def _no_self_loops(engine, table: str, child_col: str, key_col: str) -> bool:
    """Structural hierarchy test (Phase 6, opaque names): the (key -> child value) links of the table, read once and bounded,
    must form a forest - no row points at itself and following the links from any row ends at a root instead of looping.
    A measure column whose values merely fall inside the key range forms cycles almost surely; a real parent reference cannot."""
    q = db_connector.quote_ident
    sql = db_connector.limit_select(engine, f"SELECT {q(engine, key_col)}, {q(engine, child_col)} FROM {q(engine, table)} "
                                            f"WHERE {q(engine, child_col)} IS NOT NULL", HIERARCHY_CHECK_ROWS)
    try:
        with db_connector.read_only_connection(engine, 8) as conn:
            links = {valuenorm.norm_key(k): valuenorm.norm_key(v) for k, v in conn.execute(text(sql)).fetchall()}
    except Exception:  # noqa: BLE001 - unknown: not accepted
        return False
    if not links or any(k == v for k, v in links.items()):
        return False
    state: dict = {}
    for start in links:
        path, node = [], start
        while node in links and state.get(node) != "done":
            if state.get(node) == "open":
                return False                  # a cycle
            state[node] = "open"
            path.append(node)
            node = links[node]
            if len(path) > 64:
                return False                  # deeper than any plausible business hierarchy
        for n in path:
            state[n] = "done"
    return True


def _verify_unique(engine, table: str, column: str) -> bool:
    q = lambda n: db_connector.quote_ident(engine, n)  # noqa: E731
    try:
        with db_connector.read_only_connection(engine, 8) as conn:
            total, distinct = conn.execute(db_connector.as_text(
                f"SELECT COUNT({q(column)}), COUNT(DISTINCT {q(column)}) FROM {q(table)}")).fetchone()
        return bool(total) and total == distinct
    except SQLAlchemyError:
        return False


def _probe_in(engine, parent: dict, values: list) -> int | None:
    q = lambda n: db_connector.quote_ident(engine, n)  # noqa: E731
    stmt = text(f"SELECT COUNT(DISTINCT {q(parent['column'])}) FROM {q(parent['table'])} "
                f"WHERE {q(parent['column'])} IN :vals").bindparams(bindparam("vals", expanding=True))
    try:
        with db_connector.read_only_connection(engine, 5) as conn:
            return int(conn.execute(stmt, {"vals": values}).scalar() or 0)
    except SQLAlchemyError:
        return None


# ------------------------------------------------------------------ candidate construction
def _parents(engine, schema, profiles: dict, budget: Budget) -> list[dict]:
    out = []
    for table, info in schema.tables.items():
        if info.get("kind") != "table":
            continue
        declared = set()
        if len(info.get("primary_key", [])) == 1:
            declared.add(info["primary_key"][0])
        for u in info.get("unique_constraints", []):
            if len(u["columns"]) == 1:
                declared.add(u["columns"][0])
        for i in info.get("indexes", []):
            if i["unique"] and len(i["columns"]) == 1:
                declared.add(i["columns"][0])
        prof = profiles.get(table) or {}
        for col in info["columns"]:
            p = (prof.get("columns") or {}).get(col["name"])
            if not p or ("key_sample" not in p and "key_digest" not in p):
                continue
            group = _group(p)
            if not group:
                continue
            full = bool(prof.get("sampled_all"))
            observed = p.get("uniqueness", 0) >= 0.99 and (p.get("non_null", 0) >= 20 or (full and p.get("non_null", 0) >= 3))
            if col["name"] in declared or observed:
                out.append({"table": table, "column": col["name"], "group": group, "kind": p.get("value_kind"),
                            "strength": "declared" if col["name"] in declared else "observed", "full_sample": full,
                            "rows": info.get("row_count") or p.get("distinct") or 0, "small": (info.get("row_count") or 0) < 20,
                            "min": p.get("min"), "max": p.get("max"), "distinct": p.get("distinct", 0), "domain": None,
                            "domain_loaded": False, "unique_checked": col["name"] in declared or full,
                            "hashed": "key_sample" not in p,
                            "has_label": any(type_family(c["type"]) == "text" and c["name"] != col["name"] for c in info["columns"])})
    return out


def _load_domain(engine, parent: dict, budget: Budget) -> None:
    if parent["domain_loaded"]:
        return
    parent["domain_loaded"] = True
    if parent["rows"] and parent["rows"] > DOMAIN_CAP:
        return
    if not budget.take():
        return
    vals = _fetch_distinct(engine, parent["table"], parent["column"], DOMAIN_CAP + 1)
    if vals is None or len(vals) > DOMAIN_CAP:
        return
    parent["domain"] = {k for k in (valuenorm.norm_key(v) for v in vals) if k is not None}
    parent["domain_raw"] = {str(v) for v in vals}
    parent["domain_h"] = {d for d in (valuenorm.key_digest(v) for v in vals) if d is not None}
    nums = [float(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if nums:
        parent["min"], parent["max"] = min(nums), max(nums)
    parent["dense"] = _dense_range(parent["domain"])
    if parent["dense"] is not None and parent.get("_dense_box") is not None:
        parent["_dense_box"].mark()


def _dense_range(domain: set) -> tuple | None:
    """(lo, hi) when the normalised domain is exactly the canonical decimal strings lo..hi (a gap-free surrogate key)."""
    if not domain or not all(k.isdigit() and (k == "0" or k[0] != "0") for k in domain):
        return None
    ints = [int(k) for k in domain]
    lo, hi = min(ints), max(ints)
    return (lo, hi) if hi - lo + 1 == len(domain) and hi < _INT_CAP else None


_INT_CAP = 2 ** 62


KEEP_CANDIDATES = 6
POLY_BASES = {"object", "entity", "target", "ref", "reference", "related", "record", "subject", "resource", "owner", "source", "parent"}
POLY_DISCRIMINATORS = {"type", "kind", "class", "category", "table", "entity"}
ID_TOKENS = {"id", "identifier", "key", "k", "no", "num", "number", "code", "cd", "ref"}


def _polymorphic_columns(info: dict) -> set:
    """Key columns that are paired with a type column naming what they point at (object_id + object_type)."""
    toks = {c["name"]: lexicon.expand_identifier(c["name"]) for c in info["columns"]}
    found = set()
    for name, t in toks.items():
        base = [x for x in t if x not in ID_TOKENS]
        if not base or not t or t[-1] not in ID_TOKENS or " ".join(base) not in POLY_BASES:
            continue
        for other, ot in toks.items():
            if other != name and len(ot) == len(base) + 1 and ot[:-1] == base and ot[-1] in POLY_DISCRIMINATORS:
                found.add(name)
    return found


def _children(schema, profiles: dict, declared: set) -> list[dict]:
    out = []
    for table, info in schema.tables.items():
        if info.get("kind") != "table":
            continue
        prof = (profiles.get(table) or {}).get("columns", {})
        pk1 = info["primary_key"][0] if len(info.get("primary_key", [])) == 1 else None
        poly = _polymorphic_columns(info)
        for col in info["columns"]:
            p = prof.get(col["name"])
            if not p or ("key_sample" not in p and "key_digest" not in p) or (table, col["name"]) in declared:
                continue
            group = _group(p)
            if not group:
                continue
            hashed = "key_sample" not in p
            norm = set(p["key_digest"]) if hashed else {k for k in (valuenorm.norm_key(v) for v in p["key_sample"]) if k is not None}
            if not norm:
                continue
            out.append({"table": table, "column": col["name"], "group": group, "kind": p.get("value_kind"), "raw": [] if hashed else p["key_sample"],
                        "hashed": hashed,
                        "norm": norm, "raw_strs": set() if hashed else {str(v) for v in p["key_sample"]}, "distinct": p.get("distinct", len(norm)),
                        "uniqueness": p.get("uniqueness", 0), "min": p.get("min"), "max": p.get("max"),
                        "keylike": _is_keylike(col["name"]), "declared_pk": col["name"] == pk1, "opaque": _is_opaque(col["name"]),
                        "polymorphic": col["name"] in poly, "rows": info.get("row_count") or 0})
    return out


def _refresh_child_sample(engine, child: dict, row_count: int | None, budget: Budget) -> None:
    if child.get("hashed"):
        return
    if len(child["norm"]) >= 20 or not row_count or row_count <= len(child["raw"]) or child["uniqueness"] >= 0.99:
        return
    if not budget.take():
        return
    vals = _fetch_distinct(engine, child["table"], child["column"], 400)
    if not vals or len(vals) <= len(child["raw"]):
        return
    norm = {k for k in (valuenorm.norm_key(v) for v in vals) if k is not None}
    if not norm:
        return
    child["raw"], child["norm"], child["raw_strs"] = vals, norm, {str(v) for v in vals}
    child["distinct"] = max(child["distinct"], len(norm))
    nums = [float(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if nums and len(nums) == len(vals):
        child["min"], child["max"] = min(nums), max(nums)


def _fit(child_min, child_max, parent: dict):
    if None in (child_min, child_max, parent.get("min"), parent.get("max")) or parent["group"] != "int":
        return None
    span = parent["max"] - parent["min"]
    if span <= 0:
        return 1.0
    if child_min < parent["min"] or child_max > parent["max"]:
        return 0.0
    return (child_max - child_min) / span


LOW_CONTAINMENT = 0.3
BLOCKING = True


def _int_view(child: dict) -> list:
    """Sorted integers among the child's normalised sample keys (canonical decimal strings only), cached on the child."""
    if child.get("_iv_src") is not child["norm"]:
        child["_iv"] = sorted(int(k) for k in child["norm"] if k.isdigit() and (k == "0" or k[0] != "0"))
        child["_iv_src"] = child["norm"]
    return child["_iv"]


def _quick_containment(child: dict, parent: dict) -> float | None:
    """Containment of the child sample in an already-loaded parent domain, computed without the name analysis. Exact: a gap-free
    integer domain is tested by range arithmetic, any other domain by set intersection."""
    if parent["domain"] is None or not child["norm"]:
        return None
    if child.get("hashed"):
        return len(child["norm"] & parent.get("domain_h", set())) / len(child["norm"])
    rng = parent.get("dense")
    if rng is not None:
        iv = _int_view(child)
        return (bisect.bisect_right(iv, rng[1]) - bisect.bisect_left(iv, rng[0])) / len(child["norm"])
    return len(child["norm"] & parent["domain"]) / len(child["norm"])


@lru_cache(maxsize=300_000)
def _parent_name_keys(parent_table: str, parent_col: str) -> frozenset:
    """Keys under which a parent can show any name affinity with a child (a superset of every rule in name_affinity)."""
    keys = {("norm", _joined(parent_col))}
    p_tokens = lexicon.expand_identifier(parent_col)
    pt_tokens = _table_token_set(parent_table)
    if not (set(p_tokens) - GENERIC_ID_TOKENS):
        keys |= {("ptw", w) for w in pt_tokens}
    p_core = frozenset(t for t in lexicon.identifier_tokens(parent_col) if t not in KEYLIKE)
    keys.add(("core", p_core))
    keys |= {("pcw", w) for w in p_core}
    if len(p_core) == 1:
        keys.add(("first", next(iter(p_core))[:1]))
    keys |= {("ptok", w) for w in p_tokens}
    if pt_tokens & PERSON_WORDS:
        keys.add(("person",))
    parent = _parent_concepts(parent_table, parent_col)
    if parent is not None:
        _p_toks, pc, _pl, _top, linked_from = parent
        keys |= {("pc", w) for w in pc} | {("lnk", w) for w in linked_from}
    return frozenset(keys)


@lru_cache(maxsize=300_000)
def _child_name_keys(child_col: str) -> frozenset:
    keys = {("norm", _joined(child_col))}
    c_tokens = lexicon.expand_identifier(child_col)
    keys |= {("ptw", w) for w in c_tokens if w not in GENERIC_ID_TOKENS}
    c_core = frozenset(t for t in lexicon.identifier_tokens(child_col) if t not in KEYLIKE)
    keys.add(("core", c_core))
    keys |= {("pcw", w) for w in c_core}
    if len(c_core) == 1:
        keys.add(("first", next(iter(c_core))[:1]))
    generic_ok = 2 * len(set(c_tokens) & GENERIC_ID_TOKENS) >= len(set(c_tokens)) + 1
    keys |= {("ptok", w) for w in c_tokens if generic_ok or w not in GENERIC_ID_TOKENS}
    raw = lexicon.split_words(child_col)
    if len(raw) >= 2 and raw[-1] == "by":
        keys.add(("person",))
    c_toks = _child_concept_tokens(child_col)
    for t in c_toks or ():
        keys |= {("pc", w) for w in concept_words(t) if w not in GENERIC_ID_TOKENS}
        senses = {w for w in concept_words(t) if w not in (t, lexicon.singularize(t))}
        if len(t) >= 4 and _related(t):
            senses = {t}
        for w in senses:
            keys.add(("lnk", w))
            keys |= {("pc", x) for x in _related(w)}
    return frozenset(keys)


class _DenseBlocker:
    """Exact candidate blocking for the child x parent search. A parent whose loaded key domain is a gap-free integer range can only
    yield a relationship when (a) it is in the child's own table, (b) at least UNNAMED_CONTAINMENT of the child sample falls in its
    range, or (c) at least LOW_CONTAINMENT falls in it and the names share a key under which name_affinity can be non-zero. Every
    other such parent is rejected by _evaluate/_accept without side effects, so it is not visited. Range containment is computed
    for all dense parents in one vectorised step; parents without a dense loaded domain are always visited, in the original order."""

    def __init__(self, parents: list, budget: Budget):
        self.parents = parents
        self.budget = budget
        self.live = None
        self.live_mask = None
        self.index: dict = {}
        for i, p in enumerate(parents):
            p["_dense_box"] = self
            for k in _parent_name_keys(p["table"], p["column"]):
                self.index.setdefault(k, []).append(i)
        self.by_table: dict = {}
        for i, p in enumerate(parents):
            self.by_table.setdefault(p["table"], []).append(i)
        self.version = 0
        self.seen = -1
        self.dense = np.zeros(0, dtype=np.int64)
        self.lo = self.hi = self.dense

    def mark(self) -> None:
        self.version += 1

    def _refresh(self) -> None:
        if self.seen == self.version:
            return
        self.seen = self.version
        idx = [i for i, p in enumerate(self.parents) if p.get("dense") is not None]
        self.dense = np.array(idx, dtype=np.int64)
        self.lo = np.array([self.parents[i]["dense"][0] for i in idx], dtype=np.int64)
        self.hi = np.array([self.parents[i]["dense"][1] for i in idx], dtype=np.int64)

    def _frozen(self) -> bool:
        """Once the probe budget is spent no further parent domain can be loaded, so a parent without a loaded domain can only
        return None from _evaluate; the loaded set is fixed from then on."""
        if self.budget.left > 0:
            return False
        if self.live is None:
            self.live_mask = np.array([p["domain"] is not None for p in self.parents], dtype=bool)
            self.live = [p for p in self.parents if p["domain"] is not None]
        return True

    def _live(self) -> list:
        return self.live if self._frozen() else self.parents

    def candidates(self, child: dict):
        if not BLOCKING:
            return self.parents
        self._refresh()
        if not len(self.dense) or child.get("hashed") or not child["norm"]:
            return self._live()
        iv = _int_view(child)
        n = len(child["norm"])
        if iv:
            arr = np.asarray([v for v in iv if v < _INT_CAP], dtype=np.int64)
            cont = (np.searchsorted(arr, self.hi, side="right") - np.searchsorted(arr, self.lo, side="left")) / n
        else:
            cont = np.zeros(len(self.dense))
        named = np.zeros(len(self.parents), dtype=bool)
        hits = [self.index.get(k, ()) for k in _child_name_keys(child["column"])]
        for h in hits:
            if h:
                named[h] = True
        named[self.by_table.get(child["table"], [])] = True
        keep_dense = (cont >= UNNAMED_CONTAINMENT) | ((cont >= LOW_CONTAINMENT) & named[self.dense])
        keep = np.ones(len(self.parents), dtype=bool)
        keep[self.dense[~keep_dense]] = False
        if self._frozen():
            keep &= self.live_mask
        if keep.all():
            return self.parents
        return [self.parents[i] for i in np.flatnonzero(keep).tolist()]


def _evaluate(engine, child: dict, parent: dict, budget: Budget) -> dict | None:
    if parent["domain"] is None and budget.left <= 0:
        parent["domain_loaded"] = True
        budget.refused += 1
        return None
    quick = _quick_containment(child, parent)
    if quick is not None and quick < LOW_CONTAINMENT:
        return None
    affinity, reason = name_affinity(child["table"], child["column"], parent["table"], parent["column"])
    if affinity and _is_opaque(child["column"]) and _is_opaque(parent["column"]):
        # two names that carry no word (c01 / c01, f2 / f2): their sameness is a coincidence, not evidence (Phase 6)
        affinity, reason = 0.0, ""
    fit = _fit(child["min"], child["max"], parent)
    if affinity == 0.0 and fit == 0.0:
        return None
    if parent["domain"] is None:
        _load_domain(engine, parent, budget)
    if parent["domain"] is not None and child.get("hashed"):
        matched = child["norm"] & parent.get("domain_h", set())
        containment = len(matched) / len(child["norm"])
        matched_n, parent_n, normalized = len(matched), max(1, len(parent["domain"])), False
        method = "key-domain containment (keyed digests of sensitive identifiers)"
    elif parent["domain"] is not None:
        matched = child["norm"] & parent["domain"]
        containment = len(matched) / len(child["norm"])
        matched_n, parent_n = len(matched), max(1, len(parent["domain"]))
        raw_hits = len(child["raw_strs"] & parent["domain_raw"]) / max(1, len(child["raw_strs"]))
        normalized = containment - raw_hits > 0.02
        method = "key-domain containment (normalised)" if normalized else "key-domain containment"
    else:
        if child.get("hashed") or (parent.get("strength") != "declared" and (parent.get("rows") or 0) > ROW_CHECK_PARENT_MAX) \
                or not budget.take():
            return None  # an IN-probe on an unindexed key of a very large table is a full scan per candidate
        matched_n = _probe_in(engine, parent, child["raw"])
        if not matched_n:
            return None
        containment, parent_n, normalized, method = matched_n / len(child["raw"]), max(1, parent["rows"]), False, "IN-probe of sampled values"
    # share of the parent's keys the child references: from the child's profiled distinct count when the value sample is capped
    # (200 sampled values of a child that references all 1,600 order keys are not "12 % coverage")
    est_referenced = containment * max(len(child.get("norm") or ()), int(child.get("distinct") or 0))
    coverage = min(1.0, max(matched_n, est_referenced) / parent_n)
    if (coverage < 0.5 and containment >= UNNAMED_CONTAINMENT and fit is not None and fit >= 0.9 and not child.get("keylike")
            and not child.get("hashed")):
        # a strong unnamed candidate that only the (sampled) coverage keeps out: one exact distinct count settles it
        if "exact_distinct" not in child and budget.take():
            st: dict = {}
            child["exact_distinct"] = _exact_distinct(engine, child["table"], child["column"], status=st)
            child["exact_distinct_status"] = st.get("reason")
        if child.get("exact_distinct"):
            coverage = min(1.0, containment * child["exact_distinct"] / parent_n)
    orphan_rate = None
    if containment < MIN_CONTAINMENT and affinity >= 0.3 and containment >= 0.3 and budget.take():
        rc = _row_containment(engine, child, parent)
        if rc is not None and rc >= ROW_CONTAINMENT:
            orphan_rate = round(1 - rc, 4)
            containment = rc
            method = "row-level referential check (child rows whose key exists in the parent)"
    return {"affinity": affinity, "reason": reason, "fit": fit, "containment": containment, "coverage": coverage,
            "matched": matched_n, "parent_n": parent_n, "normalized": normalized, "method": method, "orphan_rate": orphan_rate}


ROW_CONTAINMENT = 0.95
ROW_CHECK_LIMIT = 50000
ROW_CHECK_PARENT_MAX = 1_000_000


def _row_containment(engine, child: dict, parent: dict) -> float | None:
    """Share of (sampled) non-null child rows whose value exists in the parent key: tolerant of a few orphan rows, which make
    distinct-value containment look far worse than the data quality really is."""
    q = db_connector.quote_ident
    indexed = parent.get("strength") == "declared"
    if not indexed and (parent.get("rows") or 0) > ROW_CHECK_PARENT_MAX:
        return None  # an unindexed key of a very large table: a full DISTINCT scan per candidate would dominate indexing time
    try:
        ct, cc = q(engine, child["table"]), q(engine, child["column"])
        pt, pc = q(engine, parent["table"]), q(engine, parent["column"])
        sample = "(" + db_connector.limit_select(engine, f"SELECT {cc} AS v FROM {ct} WHERE {cc} IS NOT NULL", ROW_CHECK_LIMIT) + ") c"
        if indexed:  # primary / unique key: an index lookup per sampled child row
            sql = (f"SELECT COUNT(*) AS n, SUM(CASE WHEN EXISTS (SELECT 1 FROM {pt} p WHERE p.{pc} = c.v) THEN 0 ELSE 1 END) AS orphans "
                   f"FROM {sample}")
        else:
            sql = (f"SELECT COUNT(*) AS n, SUM(CASE WHEN p.k IS NULL THEN 1 ELSE 0 END) AS orphans FROM {sample} "
                   f"LEFT JOIN (SELECT DISTINCT {pc} AS k FROM {pt}) p ON p.k = c.v")
        with db_connector.read_only_connection(engine, 15) as conn:
            row = conn.execute(text(sql)).fetchone()
        n, orphans = int(row[0] or 0), int(row[1] or 0)
        return None if n == 0 else (n - orphans) / n
    except Exception:  # noqa: BLE001
        return None


TEXT_TOKENS = {"name", "nm", "descr", "desc", "description", "remark", "remarks", "comment", "comments", "note", "notes", "narrative", "memo", "text"}


def _measure_head(column: str) -> bool:
    """The last name token that is not a key marker is a measure word (RQST_AMT, SCR_VAL, PTS_BAL, FRD_SCR)."""
    raw = lexicon.identifier_tokens(column)
    if not raw or raw[-1] in KEYLIKE:
        return False        # SCR_NO is a (screen) number: a name ending in a key marker is not a measure
    toks = [t for t in raw if not t.isdigit()]
    return bool(toks) and toks[-1] in MEASURE_HEADS and "by" not in lexicon.split_words(column)


def _core_tokens(column: str) -> set:
    return {t for t in lexicon.identifier_tokens(column) if (t not in KEYLIKE or t in REFERENCE_MARKERS) and t not in GENERIC_ID_TOKENS
            and not t.isdigit()}


REFERENCE_MARKERS = {"ref", "fk"}


def _accept(child: dict, parent: dict, ev: dict) -> tuple[bool, str]:
    named = ev["affinity"] >= 0.3
    same_table = child["table"] == parent["table"]
    ctail = (lexicon.identifier_tokens(child["column"]) or [""])[-1]
    if ctail in TEXT_TOKENS or (lexicon.expand_identifier(child["column"]) or [""])[-1] in TEXT_TOKENS:
        return False, ""
    if not named and set(lexicon.expand_identifier(child["column"])) & MEASURE_TOKENS and "by" not in lexicon.split_words(child["column"]):
        return False, ""
    if _measure_head(child["column"]) and not str(ev.get("reason", "")).startswith("role-qualified"):
        return False, ""    # RC-8: an amount, value, balance or score is a measure, whatever its modifier words resemble
    if child.get("polymorphic"):
        return False, ""
    self_named = bool(set(lexicon.expand_identifier(child["column"])) & SELF_REF_TOKENS)
    if same_table:
        if child["column"] == parent["column"] or ev["containment"] < MIN_CONTAINMENT:
            return False, ""
        if child.get("opaque") and _is_opaque(parent["column"]):
            # opaque names (Phase 6): a hierarchy is recognised from the data - every value is a key of the same table and only
            # some rows are referenced; the caller still requires that no row points to itself (_no_self_loops)
            ok = (ev["containment"] >= UNNAMED_CONTAINMENT and child["uniqueness"] < 0.99 and len(child["norm"]) >= 3
                  and (child.get("distinct") or len(child["norm"])) < (parent.get("distinct") or 0))
            return ok, "self-reference-evidence"
        if not self_named and _core_tokens(child["column"]) == _core_tokens(parent["column"]):
            return False, ""
        if self_named or (ev.get("reason") == "same column stem" and child["keylike"] and len(child["norm"]) >= 8) \
                or (str(ev.get("reason", "")).startswith("role-qualified") and len(child["norm"]) >= 3):
            return True, "self-reference"
        return False, ""
    ctoks = lexicon.identifier_tokens(child["column"])
    line_number = len(ctoks) == 2 and ctoks[0] in {"line", "ln", "row"} and ctoks[1] in {"no", "num", "nbr", "number"}
    if line_number and not str(ev.get("reason", "")).startswith(("identical", "same column")):
        return False, ""
    if named and str(ev.get("reason", "")).startswith("concept:"):
        need = 0.95 if len(child["norm"]) >= 30 else UNNAMED_CONTAINMENT
        cmin, cmax, pmax = child.get("min"), child.get("max"), parent.get("max")
        seq_like = (child["group"] == "int" and cmin is not None and cmax is not None and pmax is not None
                    and float(cmin) <= 1 and float(cmax) <= 100 and float(pmax) >= 5 * float(cmax))
        narrow = ev["fit"] is not None and ev["fit"] < 0.06 and (ev["coverage"] or 0) < 0.06
        if ev["containment"] >= need and len(child["norm"]) >= 8 and not seq_like and not narrow and child["uniqueness"] < 0.99:
            return True, "named"
        named = False
    if named and child["declared_pk"] and not _tables_share_concept(child["table"], parent["table"]):
        return False, ""
    if named:
        return ev["containment"] >= MIN_CONTAINMENT, "named"
    if child["declared_pk"] or len(child["norm"]) < 2:
        return False, ""
    if child["uniqueness"] >= 0.99 and (_own_surrogate(child) or ev["containment"] < 0.999):
        # a unique column is a reference only when it is not the table's own dense surrogate key and every value is a parent
        # key (one-to-one references: one invoice per order; and sample-unique references into a much larger parent)
        return False, ""
    if _implausible_coverage(child, parent, ev):
        return False, ""
    if (child.get("opaque") or (ev["affinity"] == 0 and not child["keylike"])) and not same_table:
        # no usable name evidence (an opaque token, or a name that neither matches the parent nor looks like a key: names are
        # never the gate, messy2 2026-11-14): data evidence alone. The child's values must lie inside the parent's key domain, span its key range
        # and cover it as far as the sample allows; a small lookup table must be covered almost completely and carry a label.
        if (ev["containment"] < UNNAMED_CONTAINMENT or (ev["fit"] is None and child["group"] == "int")
                or (ev["fit"] is not None and ev["fit"] < 0.9)):
            return False, ""
        if (not child.get("opaque") and child["group"] == "int" and _names_other_concept(child["column"]) and _dense_surrogate(parent)
                and (ev["coverage"] or 0) < 0.9):
            return False, ""    # RC-15: a counter with its own meaning that only overlaps a row-number key (see below)
        if parent["small"]:
            ok = (ev["coverage"] >= 0.9 and parent.get("has_label", False) and len(child["norm"]) >= min(3, parent.get("distinct") or 3))
            return ok, "lookup"
        return ev["coverage"] >= MIN_COVERAGE, "evidence-only"
    if ev["affinity"] == 0 and child["group"] == "int" and _names_other_concept(child["column"]) and max(ev["fit"] or 0, ev["coverage"] or 0) < 0.9:
        return False, ""
    if (ev["affinity"] == 0 and child["group"] == "int" and _names_other_concept(child["column"]) and _dense_surrogate(parent)
            and min(ev["fit"] or 0, ev["coverage"] or 0) < 0.9):
        # RC-15 (banking full run, 2026-11-25): a posting-batch number (1..8,999) "fitting" a journal's row numbers (1..9,215) with
        # no name support: two dense 1..N ranges overlap whatever they mean. Against a row-number key, value evidence alone must
        # both fill AND cover the key range (it was enough to do either).
        return False, ""
    if ev["affinity"] == 0 and set(ctoks) & SEQUENCE_TOKENS:
        return False, ""
    if ev["containment"] < UNNAMED_CONTAINMENT or ev["coverage"] < MIN_COVERAGE:
        return False, ""
    if ev["fit"] is not None and ev["fit"] < MIN_FIT:
        return False, ""
    if parent["small"]:
        if (not child["keylike"] and child["group"] != "int" and ev["containment"] >= 0.999 and ev["coverage"] >= 0.9
                and parent.get("has_label", False) and len(child["norm"]) >= 3):
            return True, "lookup"   # text codes (e.g. carrier 'DHX') all inside a small labelled code table, covering it
        return (child["keylike"] and ev["coverage"] >= 0.5), "lookup"
    if not child["keylike"] and ev["coverage"] < 0.5:
        return False, ""
    if len(child["norm"]) < 8 and not same_table:
        return False, ""
    return True, "self-reference" if same_table else "evidence-only"


def _weaken_value_only(resolved: list) -> None:
    """Evidence tiers (messy2, 2026-11-14): a reference accepted on value overlap alone, with no name support, is kept only as a
    WEAK hypothesis when the data cannot rule out a coincidence: it covers under half of the parent's keys, or its table
    already references the same parent through a stronger link (a party size 1-12 next to an outlet reference, both inside
    outlet ids 1-12). Nothing is dropped; confidence and strength say how far to trust it."""
    for r in resolved:
        mode = (r.get("provenance") or {}).get("mode")
        v = r.get("validation") or {}
        if r.get("kind") != "inferred" or mode not in ("evidence-only", "lookup") or not any(
                "no name similarity" in str(e) for e in r.get("evidence", [])):
            continue
        why = None
        if (v.get("coverage") if v.get("coverage") is not None else 1) < 0.5:
            why = "value overlap only, covering under half of the parent keys: a coincidence of value ranges is not ruled out"
        elif any(o is not r and o["child_table"] == r["child_table"] and o["parent_table"] == r["parent_table"]
                 and o.get("confidence", 0) > r.get("confidence", 0) for o in resolved):
            why = "its table already references this parent through a stronger link; value overlap alone supports this one"
        if why:
            r["confidence"] = min(r.get("confidence", 0), 0.44)
            r["strength"] = "weak"
            r.setdefault("evidence", []).append("weak hypothesis: " + why)


def _dense_surrogate(parent: dict) -> bool:
    """The parent key runs from 1 to (about) its number of distinct values: row numbers, which any other counter overlaps."""
    try:
        # the table's row count, not the sampled distinct count (a 500-row sample of a 9,215-row key is not 'dense')
        lo, hi, n = parent.get("min"), parent.get("max"), max(parent.get("rows") or 0, parent.get("distinct") or 0)
        return lo is not None and hi is not None and n > 0 and float(lo) <= 1 and float(hi) <= 1.05 * n + 1
    except (TypeError, ValueError):
        return False


def _own_surrogate(child: dict) -> bool:
    """An integer column that runs from 1 to (about) exactly the table's own row count looks like the table's own key; a
    reference into a smaller or larger table ends elsewhere (order lines 1-20,000 in a 55,000-row table)."""
    rows = child.get("rows") or 0
    if child["group"] != "int" or child.get("min") is None or child.get("max") is None or not rows:
        return child["group"] == "int"
    try:
        return float(child["min"]) <= 1 and rows * 0.95 <= float(child["max"]) <= rows * 1.05
    except (TypeError, ValueError):
        return True


_SEQ_CACHE: dict = {}


def _is_sequence(engine, schema, profiles: dict, child: dict, budget) -> bool:
    """A small integer column that restarts at 1 and runs without gaps within every group of another column of the same
    table is a sequence number (line 1, 2, 3 of each order), not a reference to a small key table that happens to hold the
    same numbers. Read with bounded GROUP BY queries; unknown -> False."""
    key = (id(engine), child["table"], child["column"])
    if key in _SEQ_CACHE:
        return _SEQ_CACHE[key]
    out = False
    try:
        if child["group"] == "int" and child.get("max") is not None and float(child["max"]) <= 100 and float(child.get("min") or 0) >= 1:
            info = schema.tables.get(child["table"], {})
            prof = (profiles.get(child["table"]) or {}).get("columns", {})
            groups = sorted((c["name"] for c in info.get("columns", []) if c["name"] != child["column"]
                             and (prof.get(c["name"]) or {}).get("distinct", 0) >= 20),
                            key=lambda n: -(prof.get(n) or {}).get("distinct", 0))[:4]
            q = lambda n: db_connector.quote_ident(engine, n)  # noqa: E731
            c, t = q(child["column"]), q(child["table"])
            for g in groups:
                if not budget.take():
                    break
                with db_connector.read_only_connection(engine, 8) as conn:
                    n_groups, bad = conn.execute(text(
                        f"SELECT COUNT(*), SUM(CASE WHEN mn = 1 AND mx = d AND d = n THEN 0 ELSE 1 END) FROM (SELECT {q(g)} AS g, "
                        f"MIN({c}) AS mn, MAX({c}) AS mx, COUNT(*) AS n, COUNT(DISTINCT {c}) AS d FROM {t} WHERE {c} IS NOT NULL "
                        f"GROUP BY {q(g)}) x")).fetchone()
                if n_groups and n_groups >= 20 and (bad or 0) <= 0.01 * n_groups:
                    out = True
                    break
    except Exception:  # noqa: BLE001
        out = False
    _SEQ_CACHE[key] = out
    return out


def _range_implausible(ev: dict, best_ev: dict, rec: dict) -> bool:
    """True when a candidate parent's key range is statistically implausible for the child's observed values while the
    best candidate's is not (both dense integer ranges): the observed distinct values all fall in the lower `fit` share of
    the competitor's range, with probability about fit**k for k distinct values drawn from it (e.g. employee ids 1-300
    against product ids 1-400: 0.75**250 ~ 1e-31)."""
    fit, best_fit = ev.get("fit"), best_ev.get("fit")
    k = ev.get("matched") or 0
    if fit is None or best_fit is None or best_fit < 0.95 or fit >= 0.95 or k < 20:
        return False
    return k * math.log(max(fit, 1e-12)) < math.log(1e-6)


def _implausible_coverage(child: dict, parent: dict, ev: dict) -> bool:
    """Unnamed evidence only: a column drawn by at least 20x as many rows as the parent has keys, yet using fewer than half of
    those keys, is not behaving like a reference to them (e.g. quantities 1-25 in 55,000 order lines vs branch ids 1-25:
    6 of 25 values). A real reference with that many rows would cover most keys, unless the parent is much larger."""
    pd = parent.get("distinct") or 0
    rows = child.get("rows", 0)
    cov = ev.get("coverage")
    if not pd or rows < 20 * pd or cov is None:
        return False
    # coverage as measured by the containment check (its own child sample, not the possibly order-biased profile sample)
    n = min(rows, 500)
    expected = 1 - math.exp(-n / pd)   # share of pd keys that n uniform draws would show
    return cov < 0.3 * expected


@lru_cache(maxsize=300_000)
def _tables_share_concept(a: str, b: str) -> bool:
    """A table's own primary key refers to another table's key only for an extension / subtype table (customer_ext.cust_id ->
    customer.cust_id), whose name repeats the parent's; identically named surrogate keys of unrelated tables are not references."""
    ta = {t for t in lexicon.expand_identifier(a) if t not in STRUCTURAL and t not in KEYLIKE and not t.isdigit()}
    tb = {t for t in lexicon.expand_identifier(b) if t not in STRUCTURAL and t not in KEYLIKE and not t.isdigit()}
    return bool(tb) and tb < ta


def _names_other_concept(column: str) -> bool:
    """A column whose name carries its own meaning (bed_no, dur_min, rec_seq) but shows no name or concept link to the candidate parent
    is not accepted on value overlap alone: integer coincidences between unrelated keys are common."""
    core = [t for t in lexicon.identifier_tokens(column) if t not in KEYLIKE and t not in ROLE_QUALIFIERS and not t.isdigit() and len(t) >= 2]
    return bool(core)


def _confidence(child: dict, parent: dict, ev: dict, mode: str) -> float:
    conf = (0.30 + 0.30 * (ev["affinity"] / 0.8) + 0.12 * (parent["strength"] == "declared") + 0.10 * min(1.0, len(child["norm"]) / 30)
            + 0.10 * min(1.0, ev["coverage"] * 2) + 0.05 * child["keylike"]) * ev["containment"]
    if ev["normalized"]:
        conf *= 0.92
    cap = 0.9 if mode == "named" else 0.65
    return round(min(conf, cap), 2)


def _record(child: dict, parent: dict, ev: dict, mode: str, conf: float, extra: dict | None = None) -> dict:
    evidence = [f"{round(ev['containment'] * 100)}% of {len(child['norm'])} sampled distinct values of {child['table']}.{child['column']} "
                f"exist in {parent['table']}.{parent['column']}" + (" after normalising case/spacing/prefixes/zero-padding" if ev["normalized"] else "")]
    evidence.append(f"name evidence: {ev['reason']}" if ev["reason"] else "no name similarity; relies on value evidence")
    evidence.append(f"{parent['table']}.{parent['column']} is a declared unique/primary key" if parent["strength"] == "declared"
                    else f"{parent['table']}.{parent['column']} is unique in the data (not declared)")
    if ev["coverage"] is not None:
        evidence.append(f"child values cover {round(ev['coverage'] * 100)}% of the parent key domain")
    if ev["fit"] is not None and ev["fit"] == 0.0 and child.get("min") is not None and parent.get("min") is not None and \
            (child["min"] < parent["min"] or child["max"] > parent["max"]):
        evidence.append("some child values lie outside the parent key range (values with no possible parent)")
    elif ev["fit"] is not None:
        evidence.append(f"child value range fills {round(ev['fit'] * 100)}% of the parent key range")
    if ev.get("orphan_rate"):
        evidence.append(f"{round(ev['orphan_rate'] * 100, 2)}% of child rows have no matching parent (orphans): referential integrity is not enforced")
    if mode == "self-reference":
        evidence.append("references another row of the same table")
    if mode == "lookup":
        evidence.append("parent is a small lookup table; accepted only because the child is key-named and covers most of its keys")
    rec = {"kind": "inferred", "child_table": child["table"], "child_column": child["column"], "parent_table": parent["table"],
           "parent_column": parent["column"], "confidence": conf, "containment": round(ev["containment"], 3), "evidence": evidence,
           "ambiguous": False, "alternatives": [], "strength": "strong" if conf >= STRONG else "supported" if conf >= SUPPORTED else "weak",
           "cardinality": "many-to-one" if child["uniqueness"] < 0.99 else "one-to-one",
           "validation": {"method": ev["method"], "child_values_checked": len(child["norm"]), "matched": ev["matched"],
                          "containment": round(ev["containment"], 3), "coverage": round(ev["coverage"], 3),
                          "range_fit": None if ev["fit"] is None else round(ev["fit"], 3), "status": "validated against data"},
           "provenance": {"source": "inferred", "algorithm": "value-evidence-v2", "normalized": ev["normalized"], "mode": mode}}
    if extra:
        rec.update(extra)
    return rec


# ------------------------------------------------------------------ composite / discriminator-qualified references
def _composite_parents(engine, schema, profiles: dict, accepted_parent_tables: set, budget: Budget, max_rows: int = 50000) -> list[dict]:
    out = []
    for table, info in schema.tables.items():
        if info.get("kind") != "table" or (info.get("row_count") or 0) > max_rows or (info.get("row_count") or 0) < 20:
            continue
        prof = (profiles.get(table) or {}).get("columns", {})
        ids = [c["name"] for c in info["columns"] if prof.get(c["name"]) and _group(prof[c["name"]]) and prof[c["name"]].get("distinct", 0) >= 20
               and 0.3 <= prof[c["name"]].get("uniqueness", 0) < 0.99 and not prof[c["name"]].get("sensitive")]
        discs = [c["name"] for c in info["columns"] if prof.get(c["name"]) and 2 <= prof[c["name"]].get("distinct", 0) <= 8
                 and not prof[c["name"]].get("sensitive")]
        for idc in ids:
            for dc in discs:
                if dc == idc or not budget.take():
                    continue
                q = lambda n: db_connector.quote_ident(engine, n)  # noqa: E731
                try:
                    with db_connector.read_only_connection(engine, 8) as conn:
                        dup = conn.execute(db_connector.as_text(
                            f"SELECT COUNT(*) FROM (SELECT 1 FROM {q(table)} WHERE {q(idc)} IS NOT NULL GROUP BY {q(idc)}, {q(dc)} HAVING COUNT(*) > 1)")).scalar()
                        pairs = conn.execute(db_connector.as_text(
                            f"SELECT DISTINCT {q(idc)}, {q(dc)} FROM {q(table)} WHERE {q(idc)} IS NOT NULL AND {q(dc)} IS NOT NULL")).fetchall()
                except SQLAlchemyError:
                    continue
                if dup:
                    continue
                by_disc: dict = {}
                for i, d in pairs:
                    k = valuenorm.norm_key(i)
                    if k is not None:
                        by_disc.setdefault(str(d).strip().casefold(), set()).add(k)
                if len(by_disc) >= 2:
                    out.append({"table": table, "id": idc, "disc": dc, "by_disc": by_disc, "group": _group(prof[idc]), "kind": prof[idc].get("value_kind")})
    return out


def _conditional(engine, schema, profiles: dict, children: list, accepted: set, parents: list, composites: list, budget: Budget) -> list[dict]:
    found = []
    for child in children:
        key = (child["table"], child["column"])
        if key in accepted or child["declared_pk"] or not (child["keylike"] or (len(child["norm"]) >= 50 and not set(lexicon.expand_identifier(child["column"])) & MEASURE_TOKENS)):
            continue
        info = schema.tables[child["table"]]
        prof = (profiles.get(child["table"]) or {}).get("columns", {})
        discs = [c["name"] for c in info["columns"] if c["name"] != child["column"] and prof.get(c["name"]) and 2 <= prof[c["name"]].get("distinct", 0) <= 8
                 and not prof[c["name"]].get("sensitive")][:4]
        for dc in discs:
            if not budget.take():
                return found
            d_vals = _fetch_distinct(engine, child["table"], dc, 9)
            if not d_vals or len(d_vals) > 8:
                continue
            per_d = {}
            for dv in d_vals:
                if not budget.take():
                    break
                kv = _fetch_distinct(engine, child["table"], child["column"], 400, where=f"{db_connector.quote_ident(engine, dc)} = :dv", params={"dv": dv})
                if kv:
                    per_d[dv] = {k for k in (valuenorm.norm_key(v) for v in kv) if k is not None}
            for comp in composites:
                if comp["disc"] != dc or comp["table"] == child["table"] and comp["id"] == child["column"]:
                    continue
                hits = []
                for dv, ks in per_d.items():
                    dom = comp["by_disc"].get(str(dv).strip().casefold())
                    if not dom or len(ks) < 15:
                        continue
                    contain = len(ks & dom) / len(ks)
                    wrong = max([len(ks & other) / len(ks) for d2, other in comp["by_disc"].items() if d2 != str(dv).strip().casefold()] or [0])
                    if contain >= 0.97 and wrong < 0.6:
                        hits.append((dv, contain, len(ks), len(ks & dom) / max(1, len(dom))))
                if hits:
                    found.append({"child": child, "parent_table": comp["table"], "parent_column": comp["id"], "disc_child": dc, "disc_parent": comp["disc"],
                                  "hits": hits, "composite": True})
            for par in parents:
                if par["table"] == child["table"] or not _compat(child, par):
                    continue
                if par["domain"] is None:
                    _load_domain(engine, par, budget)
                if par["domain"] is None or par["small"]:
                    continue
                contains = {dv: len(ks & par["domain"]) / len(ks) for dv, ks in per_d.items() if len(ks) >= 15}
                good = {dv: c for dv, c in contains.items() if c >= 0.97}
                bad = [c for dv, c in contains.items() if dv not in good]
                if good and bad and max(bad) < 0.85:
                    n_matched = max(len(per_d[dv] & par["domain"]) for dv in good)
                    if n_matched / max(1, len(par["domain"])) >= MIN_COVERAGE:
                        found.append({"child": child, "parent_table": par["table"], "parent_column": par["column"], "disc_child": dc, "disc_parent": None,
                                      "hits": [(dv, c, len(per_d[dv]), len(per_d[dv] & par["domain"]) / len(par["domain"])) for dv, c in good.items()],
                                      "composite": False, "strength": par["strength"]})
    return found


def _first_pass_name(child_joined: str, parent: dict) -> bool:
    """The child column carries the parent column's full name: CRD_ID -> CRD_ID, NEW_CRD_ID -> CRD_ID (not ID -> ID)."""
    pj = parent.get("_joined")
    if pj is None:
        pj = parent["_joined"] = "".join(lexicon.split_words(parent["column"]))
    return len(pj) >= 4 and (child_joined == pj or child_joined.endswith(pj))


@lru_cache(maxsize=200_000)
def _same_name(a: str, b: str) -> bool:
    return "".join(lexicon.split_words(a)) == "".join(lexicon.split_words(b))


def _sibling_pass(resolved: list, near_misses: list) -> list:
    accepted = {}
    for r in resolved:
        if r.get("kind") == "inferred" and r["provenance"].get("mode") in ("named", "evidence-only", "lookup") and not r.get("ambiguous"):
            accepted.setdefault((r["parent_table"], r["parent_column"]), []).append(r)
    have = {(r["child_table"], r["child_column"]) for r in resolved}
    out = list(resolved)
    for child, parent, ev in near_misses:
        key = (child["table"], child["column"])
        if key in have:
            continue
        siblings = [r for r in accepted.get((parent["table"], parent["column"]), [])
                    if r["child_table"] != child["table"] and _same_name(r["child_column"], child["column"])]
        if not siblings:
            continue
        if len(child["norm"]) < 8 and (ev["coverage"] or 0) < 0.1:
            continue    # RC-15: 3 values covering 1 % of the key domain do not show a reference, whatever a same-named sibling does
        conf = round(min(0.6, 0.35 + 0.1 * ev["containment"] + 0.1 * min(1, len(siblings) / 2)) , 2)
        rec = _record(child, parent, ev, "sibling-name", conf)
        rec["evidence"].append(f"same column name as {len(siblings)} other column(s) already linked to {parent['table']}.{parent['column']} "
                               f"({', '.join(r['child_table'] for r in siblings[:3])})")
        out.append(rec)
        have.add(key)
    return out


def _alternate_key_pass(engine, schema, profiles: dict, children: list, resolved: list, parents: list, budget: Budget) -> list:
    have = {(r["child_table"], r["child_column"]) for r in resolved}
    out = []
    small = [t for t, i in schema.tables.items() if i.get("kind") == "table" and 1 <= (i.get("row_count") or 0) < 20]
    for child in children:
        key = (child["table"], child["column"])
        if key in have or not child["keylike"] or child["group"] != "text" or len(child["norm"]) < 4:
            continue
        for t in small:
            if t == child["table"]:
                continue
            ucols = [p for p in parents if p["table"] == t and p["group"] == "text"]
            if len(ucols) < 2 or not budget.take():
                continue
            doms = {}
            for p in ucols:
                vals = _fetch_distinct(engine, t, p["column"], 50) or []
                doms[p["column"]] = {k for k in (valuenorm.norm_key(v) for v in vals) if k is not None}
            union = set().union(*doms.values())
            contain = len(child["norm"] & union) / len(child["norm"])
            best_col, best = max(((c, len(child["norm"] & d) / len(child["norm"])) for c, d in doms.items()), key=lambda x: x[1])
            affinity = max(name_affinity(child["table"], child["column"], t, p["column"])[0] for p in ucols)
            if contain >= 0.98 and best >= 0.4 and affinity >= 0.3:
                par = next(p for p in ucols if p["column"] == best_col)
                ev = {"containment": contain, "coverage": len(child["norm"] & doms[best_col]) / max(1, len(doms[best_col])), "fit": None,
                      "affinity": affinity, "reason": "similar column names", "normalized": True, "matched": len(child["norm"] & union),
                      "parent_n": len(union), "method": "containment against the lookup table's alternative keys (code or name)"}
                rec = _record(child, par, ev, "alternate-key", round(min(0.65, 0.4 + 0.2 * contain), 2))
                rec["evidence"].append(f"values are a mix of {t} keys written as codes and as names; all match after normalisation")
                out.append(rec)
                have.add(key)
                break
    return out


MASTER_PROBES = 200   # RC-9: reserve for checking references against the table a declared foreign key names (bounded)


def _prefer_masters(engine, schema, resolved: list, children: list, parents: list) -> list:
    """RC-9 (banking full run, 2026-11-22): 25 true references were attached to a one-to-one extension of the real parent (card id ->
    the card-controls table instead of the card master; credit account id -> the balance table instead of the account master): the
    extension holds the same key set under the same name, so the name match won. Two schema-internal signals now decide:
      1. the database's own declared foreign keys: when every declared reference from a column named X goes to T.K, an inferred
         reference from a column named X elsewhere is checked against T.K and moved there if the data holds;
      2. extension chains: when P.k is itself a one-to-one reference to R.k (both keys of their tables), a reference into P.k is a
         reference to the master R.k (containment is transitive), so it is moved to R.k.
    Moved references keep their evidence plus a line saying why; the exact referential check that follows applies to the new parent."""
    norm = _joined
    targets: dict = {}
    for t, info in schema.tables.items():
        for fk in info.get("foreign_keys", []):
            if fk.get("ref_table") in schema.tables:
                targets.setdefault(norm(fk["column"]), set()).add((fk["ref_table"], fk["ref_column"]))
    convention = {k: next(iter(v)) for k, v in targets.items() if len(v) == 1}
    child_of = {(c["table"], c["column"]): c for c in children}
    parent_of = {(p["table"], p["column"]): p for p in parents}
    reserve = Budget(MASTER_PROBES)
    out = []
    for r in resolved:
        tgt = convention.get(norm(r["child_column"])) if r.get("kind") == "inferred" else None
        if (tgt and tgt != (r["parent_table"], r["parent_column"]) and tgt[0] != r["child_table"]
                and (r["child_table"], r["child_column"]) in child_of and tgt in parent_of):
            child, parent = child_of[(r["child_table"], r["child_column"])], parent_of[tgt]
            ev = _evaluate(engine, child, parent, reserve) if reserve.left > 0 else None
            if ev is not None and ev["containment"] >= MIN_CONTAINMENT:
                moved = _record(child, parent, ev, "named", max(r.get("confidence", 0), _confidence(child, parent, ev, "named")))
                moved["provenance"] = {**(r.get("provenance") or {}), "mode": "named"}
                moved["evidence"].append(f"the database declares references from columns named {r['child_column']} to {tgt[0]}.{tgt[1]}; "
                                         f"this column follows that convention (first matched {r['parent_table']}.{r['parent_column']})")
                r = moved
        out.append(r)
    def is_key(t, c):
        info = schema.tables.get(t) or {}
        pk = [x for x in info.get("columns", []) if x.get("primary_key")]
        return (len(pk) == 1 and pk[0]["name"] == c) or (t, c) in parent_of
    ext, identity = {}, set()
    for r in out:
        own = child_of.get((r["child_table"], r["child_column"])) or {}
        pk = [x["name"] for x in (schema.tables.get(r["child_table"]) or {}).get("columns", []) if x.get("primary_key")]
        # a one-to-one link from a unique column to a key: references INTO that column are references to the key it repeats (a user
        # account's unique employee number -> the employee master, RC-16). Only the extension's OWN key link (its sole primary key,
        # or its table's own key) is its identity and is never moved itself; a renewal's unique new-card id is still moved.
        if (r["child_table"] != r["parent_table"] and r.get("cardinality") == "one-to-one" and is_key(r["parent_table"], r["parent_column"])
                and (schema.tables[r["child_table"]].get("row_count") or 0) <= (schema.tables[r["parent_table"]].get("row_count") or 0)):
            ext[(r["child_table"], r["child_column"])] = (r["parent_table"], r["parent_column"])
            if pk == [r["child_column"]] or own.get("own_key"):
                identity.add((r["child_table"], r["child_column"]))
    for t, info in schema.tables.items():   # declared one-to-one links count too (user account -> its employee, declared)
        for fk in info.get("foreign_keys", []):
            c = child_of.get((t, fk["column"])) or {}
            if (fk.get("ref_table") in schema.tables and fk["ref_table"] != t and ((c.get("uniqueness") or 0) >= 0.99 or (t, fk["column"]) in parent_of)
                    and (t, fk["column"]) not in ext and is_key(fk["ref_table"], fk["ref_column"])):
                ext[(t, fk["column"])] = (fk["ref_table"], fk["ref_column"])
    final = []
    for r in out:
        p, seen = (r["parent_table"], r["parent_column"]), set()
        while p in ext and p not in seen and ext[p] != (r["child_table"], r["child_column"]):
            seen.add(p)
            p = ext[p]
        if (p != (r["parent_table"], r["parent_column"]) and (r["child_table"], r["child_column"]) not in identity
                and not r.get("condition")):   # a conditional (polymorphic) reference names its parent on purpose
            r = {**r, "parent_table": p[0], "parent_column": p[1], "evidence": list(r.get("evidence", [])) + [
                f"{r['parent_table']}.{r['parent_column']} is a one-to-one extension of {p[0]}.{p[1]}: the reference is to the master table"]}
        final.append(r)
    seen_keys, dedup = set(), []
    for r in final:
        k = (r["child_table"], r["child_column"], r["parent_table"], r["parent_column"])
        if k not in seen_keys:
            seen_keys.add(k)
            dedup.append(r)
    LAST_RUN["master_probes"] = reserve.total - max(0, reserve.left)
    return dedup


# ------------------------------------------------------------------ entry point
def _infer_relationships(engine, schema, profiles: dict, *, changed: set | None = None, previous: list | None = None,
                        max_probes: int = 600, ignore_declared: bool = False, progress=None) -> list[dict]:
    declared = set() if ignore_declared else {(r["child_table"], r["child_column"]) for r in declared_relationships(schema)}
    budget = Budget(max_probes)
    carried: list[dict] = []
    if previous is not None and changed is not None:
        for r in previous:
            if (r["child_table"] in schema.tables and r["parent_table"] in schema.tables
                    and r["child_table"] not in changed and r["parent_table"] not in changed):
                carried.append(r)

    parents = _parents(engine, schema, profiles, budget)
    children = _children(schema, profiles, declared)
    # Root cause (banking_cards_benchmark, 100 tables / 2,500 columns, 2026-11-22): a fixed probe count was spent on one-time
    # per-column work (loading each candidate parent's key domain, refreshing each key child's sample) before most children were
    # evaluated, so perfect same-name references with 100 % coverage were never tested. That one-time work is paid per column, so
    # it is granted per column; max_probes keeps bounding the per-pair probes (IN-probes, exact counts, sequence checks) on top.
    budget.grant(len(parents) + sum(1 for c in children if c["keylike"]))
    declared_pk = {(c["table"], c["column"]) for c in children if c["declared_pk"]}
    for c in children:
        core = {t for t in lexicon.split_words(c["column"]) if t not in KEYLIKE}
        c["own_key"] = bool(c["declared_pk"] or (c["uniqueness"] >= 0.99 and core and core <= set(lexicon.split_words(c["table"]))))

    found: dict = {}
    near_misses: list = []
    blocker = _DenseBlocker(parents, budget)
    # RC-1b (banking_cards_benchmark, 2026-11-22): parents with more than DOMAIN_CAP rows (the card master, the clearing ledger, the
    # switch log) never load their key domain, so every pair with them costs a probe. Children were visited in schema order and
    # the probes went to pairs whose names share nothing, so CRD_ID -> CM_CRDMST.CRD_ID in later tables was never tested. Pairs
    # whose child column has the parent column's name (CRD_ID, NEW_CRD_ID -> CRD_ID) are therefore evaluated first, for all
    # children, and the remaining pairs afterwards. (Ordering by any shared name key spent the budget on weak pairs: 142 vs 160.)
    pidx = {id(p): i for i, p in enumerate(parents)}
    visits = []
    for ci, child in enumerate(children):
        if changed is not None and child["table"] not in changed and not any(p["table"] in changed for p in parents):
            continue
        cj = "".join(lexicon.split_words(child["column"]))
        named_idx = {i for i, p in enumerate(parents) if _first_pass_name(cj, p)}
        visits.append((ci, child, named_idx))
    for named_pass in (True, False):
      for ci, child, named_idx in visits:
        if named_pass and child["keylike"]:
            _refresh_child_sample(engine, child, schema.tables[child["table"]].get("row_count"), budget)
        for parent in blocker.candidates(child):
            if (pidx[id(parent)] in named_idx) is not named_pass:
                continue
            if parent["table"] == child["table"] and parent["column"] == child["column"]:
                continue
            if changed is not None and child["table"] not in changed and parent["table"] not in changed:
                continue
            if not _compat(child, parent):
                continue
            if (child["table"], child["column"]) in declared_pk and parent["strength"] == "observed":
                continue
            if child.get("own_key") and parent["table"] != child["table"] and not _same_name(child["column"], parent["column"]):
                continue
            ev = _evaluate(engine, child, parent, budget)
            if ev is None:
                continue
            ok, mode = _accept(child, parent, ev)
            if ok and mode in ("evidence-only", "lookup") and _is_sequence(engine, schema, profiles, child, budget):
                ok = False   # a line / sequence number within groups, not a reference (data evidence)
            opaque_self = mode == "self-reference-evidence"
            if ok and opaque_self:
                ok = budget.take() and _no_self_loops(engine, child["table"], child["column"], parent["column"])
            if opaque_self:
                mode = "self-reference"
            if not ok:
                if ev["containment"] >= UNNAMED_CONTAINMENT and child["keylike"] and parent["table"] != child["table"] and not child["declared_pk"]:
                    near_misses.append((child, parent, ev))
                continue
            if parent["strength"] == "observed" and not parent["unique_checked"]:
                parent["unique_checked"] = True
                parent["unique_ok"] = _verify_unique(engine, parent["table"], parent["column"])
            if parent["strength"] == "observed" and not parent.get("unique_ok", parent["full_sample"]):
                continue
            conf = _confidence(child, parent, ev, mode)
            if conf < ACCEPT_CONFIDENCE:
                continue
            bucket = found.setdefault((child["table"], child["column"]), [])
            shape = (ev["fit"] or 0) + (ev["coverage"] or 0)  # at equal confidence, the key range the child fits best is kept
            if len(bucket) >= KEEP_CANDIDATES and (conf, shape) <= (bucket[-1][0], (bucket[-1][2]["fit"] or 0) + (bucket[-1][2]["coverage"] or 0)):
                continue
            bucket.append((conf, _record(child, parent, ev, mode, conf), ev, "self-reference-opaque" if opaque_self else mode))
            bucket.sort(key=lambda c: (-c[0], -((c[2]["fit"] or 0) + (c[2]["coverage"] or 0))))
            del bucket[KEEP_CANDIDATES:]
        if progress and ci % 20 == 0:
            progress((ci if named_pass else len(children) + ci) // 2, len(children))

    resolved = []
    for cands in found.values():
        if any(c[3] != "self-reference-opaque" for c in cands):
            # an opaque same-table reference is only a fallback: a key of another table that explains the column wins (Phase 6)
            cands[:] = [c for c in cands if c[3] != "self-reference-opaque"]
        if any(c[3] == "named" for c in cands):
            # names are supporting evidence only (messy2, 2026-11-14): a candidate whose key range the child fills and covers
            # (fit >= 0.95, coverage >= 0.9) beats a name match whose range the child barely touches (fit and coverage <= 0.5);
            # e.g. a warehouse reference named 'cust_id' (values 1-8 = every warehouse key) vs a 60-row suppliers table
            shape = lambda c: (c[2]["fit"] if c[2]["fit"] is not None else (c[2]["coverage"] or 0), c[2]["coverage"] or 0)  # noqa: E731
            data_fit = [c for c in cands if c[3] not in ("named", "self-reference", "self-reference-opaque")
                        and shape(c)[0] >= 0.95 and shape(c)[1] >= 0.9]
            named_poor = all(min(shape(c)) <= 0.5 for c in cands if c[3] == "named")
            if data_fit and named_poor:
                lead = max(data_fit, key=lambda c: (sum(shape(c)), c[0]))
                lead[1].setdefault("evidence", []).append(
                    "data evidence outweighs the name: the child fills and covers this key range; the name-suggested "
                    + ", ".join(f"{c[1]['parent_table']}.{c[1]['parent_column']}" for c in cands if c[3] == "named")
                    + " is barely covered")
                cands[:] = [lead]
            else:
                cands[:] = [c for c in cands if c[3] in ("named", "self-reference")]
        cands.sort(key=lambda c: -c[0])
        if cands[0][3] != "named":
            # unnamed candidates of near-equal confidence: the one whose key range the child fits best (fit + coverage) leads
            top = [c for c in cands if cands[0][0] - c[0] <= 0.1]
            lead = max(top, key=lambda c: ((c[2]["fit"] or 0) + (c[2]["coverage"] or 0), c[0]))
            cands.remove(lead)
            cands.insert(0, lead)
        best_conf, best, best_ev, best_mode = cands[0]
        rest = cands[1:]
        near = [c for c in rest if best_conf - c[0] <= 0.1 and c[2]["affinity"] >= best_ev["affinity"] - 0.1]
        # a competitor whose key range the observed values would almost surely have exceeded is not an alternative:
        # k distinct values all inside the lower `fit` share of a dense key range has probability ~ fit**k
        near = [c for c in near if not _range_implausible(c[2], best_ev, c[1])]
        if best_mode != "named" and near:
            fits = sorted([(c[2]["fit"] or 0) for c in cands], reverse=True)
            clear_fit = len(fits) > 1 and fits[0] >= 4 * max(fits[1], 1e-9) and (best_ev["fit"] or 0) == fits[0]
            # a child that fills its parent's key range and covers almost all of its keys, while every competitor is clearly
            # worse on range or coverage (a key range 1-60 referenced by 1-60, not by tables keyed 1-100)
            clear_shape = ((best_ev["fit"] or 0) >= 0.95 and (best_ev["coverage"] or 0) >= 0.9
                           and all((c[2]["fit"] or 0) <= 0.75 or (c[2]["coverage"] or 0) <= 0.75 for c in near))
            if not (clear_fit or clear_shape):
                continue
            if clear_shape and not clear_fit:
                best.setdefault("evidence", []).append("the child fills this key range and covers it almost completely; "
                                                       "other candidate keys are clearly wider or less covered")
            near = []
        if near:
            best["ambiguous"] = True
            best["alternatives"] = [f"{c[1]['parent_table']}.{c[1]['parent_column']}" for c in near]
            best["confidence"] = round(best["confidence"] - 0.1, 2)
            best["strength"] = "strong" if best["confidence"] >= STRONG else "supported" if best["confidence"] >= SUPPORTED else "weak"
        resolved.append(best)

    _weaken_value_only(resolved)
    resolved = _sibling_pass(resolved, near_misses)
    resolved.extend(_alternate_key_pass(engine, schema, profiles, children, resolved, parents, budget))
    accepted_children = {(r["child_table"], r["child_column"]) for r in resolved if r["provenance"].get("mode") == "named"}
    composites = _composite_parents(engine, schema, profiles, set(), budget)
    for item in _conditional(engine, schema, profiles, children, accepted_children, parents, composites, budget):
        child = item["child"]
        vals = [h[0] for h in item["hits"]]
        conf = round(min(0.8, 0.55 + 0.1 * (item["disc_parent"] is not None) + 0.1 * min(1, item["hits"][0][2] / 100)), 2)
        ev = {"containment": min(h[1] for h in item["hits"]), "coverage": max(h[3] for h in item["hits"]), "fit": None, "affinity": 0.0,
              "reason": "", "normalized": True, "matched": max(h[2] for h in item["hits"]), "parent_n": 0, "method": "discriminator-qualified containment"}
        par = {"table": item["parent_table"], "column": item["parent_column"], "strength": item.get("strength", "observed")}
        rec = _record(child, par, ev, "composite" if item["composite"] else "conditional", conf, extra={
            "condition": {"column": item["disc_child"], "values": [str(v) for v in vals]},
            "extra_pairs": [[item["disc_child"], item["disc_parent"]]] if item["disc_parent"] else []})
        rec["evidence"].append(f"holds only when {item['disc_child']} in {sorted(str(v) for v in vals)}; other values refer to a different source")
        if item["composite"]:
            rec["evidence"].append(f"the parent key is composite: ({item['parent_column']}, {item['disc_parent']}) is unique, {item['parent_column']} alone is not")
        rec["type"] = "composite" if item["composite"] else "polymorphic/conditional"
        resolved.append(rec)

    pairs = {(r["child_table"], r["child_column"], r["parent_table"], r["parent_column"]) for r in resolved}
    rows = lambda t: schema.tables[t].get("row_count") or 0  # noqa: E731
    resolved = [r for r in resolved if r["kind"] == "verified" or r["child_table"] == r["parent_table"]
                or (r["parent_table"], r["parent_column"], r["child_table"], r["child_column"]) not in pairs
                or rows(r["child_table"]) > rows(r["parent_table"])]
    # a condition is needed only where the plain reference fails: a plain reference that holds on (nearly) every sampled value and
    # covers more of its parent than the conditional one wins (messy2: hih.zen matches its parent on every row; a 'currency = EUR'
    # subset that happens to fall inside a smaller key range is not a polymorphic reference)
    plain = {(r["child_table"], r["child_column"]): r for r in resolved if not r.get("condition") and r.get("kind") == "inferred"}
    def _beaten(r):
        o = plain.get((r["child_table"], r["child_column"]))
        cov = ((o or {}).get("validation") or {}).get("coverage") or 0
        # a plain reference covering under half of its parent leaves room for a polymorphic reading: the condition stays
        # a tie goes to the plain reference: it holds on every row and needs no condition (a 'line number = 1' subset that also
        # fits a smaller key range explains nothing more)
        return bool(o and (o.get("containment") or 0) >= 0.98 and cov >= 0.5 and cov >= ((r.get("validation") or {}).get("coverage") or 0)
                    and (o.get("containment") or 0) >= (r.get("containment") or 0))
    for r in resolved:
        if r.get("condition") and _beaten(r):
            plain[(r["child_table"], r["child_column"])].setdefault("conditional_alternatives", []).append(
                {"parent": f"{r['parent_table']}.{r['parent_column']}", "condition": r["condition"],
                 "coverage": (r.get("validation") or {}).get("coverage"), "confidence": r.get("confidence")})
    resolved = [r for r in resolved if not (r.get("condition") and _beaten(r))]
    qualified = {(r["child_table"], r["child_column"]) for r in resolved if r.get("condition")}
    for r in resolved:   # the plain reading a condition displaces is kept on the conditional record, for later validation
        if r.get("condition"):
            o = plain.get((r["child_table"], r["child_column"]))
            if o is not None and o.get("provenance", {}).get("mode") != "named":
                r["plain_alternative"] = {k: v for k, v in o.items() if k != "conditional_alternatives"}
    resolved = [r for r in resolved if r.get("condition") or (r["child_table"], r["child_column"]) not in qualified
                or r["provenance"].get("mode") == "named" or r["kind"] == "verified"]
    resolved = _prefer_masters(engine, schema, resolved, children, parents)
    keys = {(r["child_table"], r["child_column"], r["parent_table"], r["parent_column"]) for r in resolved}
    resolved.extend(r for r in carried if (r["child_table"], r["child_column"], r["parent_table"], r["parent_column"]) not in keys)
    master_probes = LAST_RUN.get("master_probes", 0)
    LAST_RUN.clear()
    LAST_RUN.update({"master_probes": master_probes, "probe_budget": budget.total, "probes_used": budget.total - max(0, budget.left), "refused": budget.refused,
                     "exhausted": budget.refused > 0, "parents": len(parents), "children": len(children)})
    return resolved


TIERS = ("declared", "strong", "weak", "candidate", "human_confirmed")


def classify_relationship(rec: dict) -> dict:
    """Adds tier, type, verification status, risks and whether the relationship may be used in financial calculations."""
    risks = []
    if rec.get("kind") == "verified":
        tier, verification = "declared", "declared foreign key"
    elif rec.get("human_confirmed"):
        tier, verification = "human_confirmed", "confirmed by an authorised user"
    else:
        mode = (rec.get("provenance") or {}).get("mode")
        name_ev = any(str(e).startswith("name evidence") and "no name" not in str(e) for e in rec.get("evidence", []))
        conf, contain = rec.get("confidence", 0), rec.get("containment", 0)
        if rec.get("ambiguous"):
            risks.append("more than one plausible parent")
        if not name_ev and mode not in ("conditional", "composite"):
            risks.append("value overlap only; coincidental overlap cannot be excluded")
        if rec.get("condition"):
            risks.append(f"valid only when {rec['condition']['column']} in {rec['condition']['values']}")
        if (rec.get("provenance") or {}).get("normalized"):
            risks.append("matches only after normalisation of formats")
        if mode == "lookup":
            risks.append("small lookup domain")
        if rec.get("ambiguous") or conf < 0.5 or contain < 0.9:
            tier = "candidate"
        elif conf >= STRONG and contain >= 0.98 and not (not name_ev and mode not in ("conditional", "composite")):
            tier = "strong"
        else:
            tier = "weak"
        verification = "validated against data, not declared" if tier != "candidate" else "unverified candidate"
    rtype = ("foreign_key" if rec.get("kind") == "verified" else "composite" if rec.get("type") == "composite" else
             "conditional" if rec.get("condition") else "self_reference" if rec["child_table"] == rec["parent_table"] else "inferred_key")
    rec.update({"tier": tier, "relationship_type": rtype, "verification_status": verification, "risks": risks,
                "approval_status": "approved" if tier in ("declared", "human_confirmed") else
                "not required (strong data evidence); a data steward may still confirm it" if tier == "strong" else
                "approval required for financial use",
                "financial_use_allowed": tier in ("declared", "strong", "human_confirmed"),
                "discovery_method": (rec.get("provenance") or {}).get("algorithm", "declared")})
    return rec


EXACT_CHECK_CHILD_MAX = 2_000_000


def exact_referential_check(engine, schema, rec: dict) -> dict | None:
    """One exact query for an accepted single-column relationship: non-null child rows, distinct child values, orphan rows and orphan
    values (child values absent from the parent), and the parent's distinct key count. Discovery works on a sample of distinct values,
    which can miss a few orphans (a 200-value sample of cm_r1.v2_id showed 100% while 40 of 1,653 rows are orphans) and cannot give
    true coverage. Bounded: at most ROW_CHECK_LIMIT child rows, and only when the parent key is declared/unique-indexed or the parent
    has at most ROW_CHECK_PARENT_MAX rows. Skipped for normalised, composite and conditional matches (values differ by format)."""
    if rec.get("kind") != "inferred" or rec.get("type") == "composite" or rec.get("condition") or \
            (rec.get("provenance") or {}).get("normalized"):
        return None
    ct, pt = rec["child_table"], rec["parent_table"]
    cinfo, pinfo = schema.tables.get(ct) or {}, schema.tables.get(pt) or {}
    prow = pinfo.get("row_count") or 0
    pk = [c.lower() for c in pinfo.get("primary_key", [])]
    indexed = pk == [rec["parent_column"].lower()]
    if (cinfo.get("row_count") or 0) > EXACT_CHECK_CHILD_MAX or (not indexed and prow > ROW_CHECK_PARENT_MAX):
        return None
    q = db_connector.quote_ident
    try:
        cc, pc, qct, qpt = q(engine, rec["child_column"]), q(engine, rec["parent_column"]), q(engine, ct), q(engine, pt)
        sample = "(" + db_connector.limit_select(engine, f"SELECT {cc} AS v FROM {qct} WHERE {cc} IS NOT NULL", ROW_CHECK_LIMIT) + ") c"
        sql = (f"SELECT COUNT(*), COUNT(DISTINCT c.v), SUM(CASE WHEN p.k IS NULL THEN 1 ELSE 0 END), "
               f"COUNT(DISTINCT CASE WHEN p.k IS NULL THEN c.v END) FROM {sample} "
               f"LEFT JOIN (SELECT DISTINCT {pc} AS k FROM {qpt} WHERE {pc} IS NOT NULL) p ON p.k = c.v")
        with db_connector.read_only_connection(engine, 15) as conn:
            n, nd, orphan_rows, orphan_vals = (int(x or 0) for x in conn.execute(text(sql)).fetchone())
            parent_distinct = int(conn.execute(text(f"SELECT COUNT(DISTINCT {pc}) FROM {qpt}")).scalar() or 0)
            null_rows = int(conn.execute(text(f"SELECT COUNT(*) FROM {qct} WHERE {cc} IS NULL")).scalar() or 0) \
                if (cinfo.get("row_count") or 0) <= ROW_CHECK_LIMIT else None
    except Exception:  # noqa: BLE001 - evidence enrichment only; the sampled evidence stays in place
        return None
    if n == 0:
        return None
    return {"child_rows_checked": n, "complete": n < ROW_CHECK_LIMIT, "child_distinct": nd, "child_null_rows": null_rows,
            "duplicate_child_values": n - nd, "orphan_rows": orphan_rows, "orphan_values": orphan_vals,
            "row_containment": round((n - orphan_rows) / n, 4), "parent_distinct": parent_distinct,
            "coverage": round((nd - orphan_vals) / max(1, parent_distinct), 4)}


def apply_exact_check(rec: dict, check: dict) -> dict:
    """Records exact figures. `evidence` (embedded into the search index) keeps its compact wording with the coverage corrected;
    the detailed data-quality facts go to `data_quality`, shown to reviewers but not embedded: long generic text in relationship
    documents shifted retrieval ranking on the messy benchmark (one question lost a required table)."""
    v = rec.setdefault("validation", {})
    v["exact_check"] = check
    v["coverage"] = check["coverage"]
    rec["containment"] = check["row_containment"]
    rec["evidence"] = [f"child values cover {round(check['coverage'] * 100)}% of the parent key domain"
                       if str(e).startswith("child values cover") else e for e in rec.get("evidence", [])]
    scope = "all" if check["complete"] else f"the first {check['child_rows_checked']:,}"
    dq = [f"exact check over {scope} non-null child rows: {check['child_rows_checked'] - check['orphan_rows']:,} of "
          f"{check['child_rows_checked']:,} ({round(check['row_containment'] * 100, 2)}%) have a matching parent key",
          f"child values cover {round(check['coverage'] * 100, 1)}% of the {check['parent_distinct']:,} parent keys"]
    if check["orphan_rows"]:
        dq.append(f"{check['orphan_rows']:,} orphan child rows ({check['orphan_values']:,} distinct values) have no parent: referential "
                  "integrity is not enforced")
    dq.append(f"{check['child_distinct']:,} distinct child values in {check['child_rows_checked']:,} rows"
              + (" (each parent appears at most once: one-to-one)" if check["duplicate_child_values"] == 0 else
                 f" ({check['duplicate_child_values']:,} rows repeat a value: one parent has many child rows)"))
    if check.get("child_null_rows"):
        dq.append(f"{check['child_null_rows']:,} child rows have no value (NULL) in {rec['child_column']}")
    rec["data_quality"] = dq
    if check["complete"]:
        rec["cardinality"] = "one-to-one" if check["duplicate_child_values"] == 0 else "many-to-one"
    rec["structural_only"] = True  # data evidence supports the join; it says nothing about what the link means in the business
    return rec


# RC-14 (banking full run, 2026-11-25): 122 of the 168 wrong references reported on the banking database were actor stamps -
# created-by / updated-by / approved-by columns of 30+ tables pointing at the system-user table. They are real links, but they record
# who touched a row, not a business relationship between the entities; listed as relationships they swamp the business model (and
# the join graph) of every table. They are now their own category ('audit'), decided from the data and the names alone:
#   - the child column is actor-named (..._BY, ..._USR, ..._UID, ..._OPID, actor / maker / checker), not the parent key's own name
#     (a session's USR_ID is the user the session belongs to, not a stamp);
#   - the parent key is an actor sink: at least AUDIT_MIN_TABLES different tables reference it through actor-named columns, and
#     those make up at least AUDIT_MIN_SHARE of all references into it (an employee table referenced as collector / seller / ...
#     employee numbers is not one).
# Audit references stay available to the join graph (who approved / who created questions); they are stored as 'audit_reference'
# documents instead of 'relationship' documents. Declared foreign keys are never reclassified.
AUDIT_ACTOR_TOKENS = {"by", "usr", "user", "uid", "opid", "operator", "oper", "maker", "checker", "actor"}
AUDIT_MIN_TABLES = 5
AUDIT_MIN_SHARE = 0.6


def _actor_named(column: str) -> bool:
    toks = set(lexicon.identifier_tokens(column)) | set(lexicon.split_words(column))
    return bool(toks & AUDIT_ACTOR_TOKENS) or column.lower().endswith("by")


def mark_audit_references(rels: list) -> list:
    """Sets r['category'] = 'audit' on inferred actor-stamp references (see the note above); returns the same list."""
    into: dict = {}
    for r in rels:
        if r.get("kind") == "inferred" and r["child_table"] != r["parent_table"]:
            into.setdefault((r["parent_table"], r["parent_column"]), []).append(r)
    for refs in into.values():
        actor = [r for r in refs if _actor_named(r["child_column"]) and r["child_column"].lower() != r["parent_column"].lower()]
        if len({r["child_table"] for r in actor}) >= AUDIT_MIN_TABLES and len(actor) >= AUDIT_MIN_SHARE * len(refs):
            for r in actor:
                r["category"] = "audit"
                r.setdefault("evidence", []).append(
                    f"audit / actor reference: {r['child_column']} records who acted on the row; {r['parent_table']} is referenced this way "
                    f"by {len({x['child_table'] for x in actor})} tables")
    return rels


def infer_relationships(*args, **kwargs) -> list[dict]:
    first = args[0] if args else kwargs.get("engine")
    if db_connector.is_document_engine(first):
        # MongoDB (5.7): references between collections from data evidence ($in lookups), core/engines/mongodb.py
        from core.engines import mongodb
        a = list(args) + [kwargs.get(k) for k in ("engine", "schema", "profiles")[len(args):]]
        return mongodb.infer_references(a[0], a[1], a[2], max_probes=kwargs.get("max_probes"))
    recs = _infer_relationships(*args, **kwargs)
    engine, schema = (args + (None, None))[:2] if len(args) >= 2 else (kwargs.get("engine"), kwargs.get("schema"))
    out = []
    for r in recs:
        if engine is not None and schema is not None and not (r.get("validation") or {}).get("exact_check"):
            check = exact_referential_check(engine, schema, r)
            if check is not None:
                apply_exact_check(r, check)
        r = classify_relationship(r)
        if r.get("validation", {}).get("exact_check", {}).get("orphan_rows"):
            r["risks"].append(f"{r['validation']['exact_check']['orphan_rows']:,} orphan child rows")
        out.append(r)
    return mark_audit_references(out)
