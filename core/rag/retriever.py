"""RAG retrieval and context construction.

For a user question: analyse it, retrieve candidate knowledge documents with
hybrid search (vector + BM25 keyword + exact identifier match, fused by
reciprocal rank), score them at table level, expand the selection along the
relationship graph so that join paths are complete, check that the evidence is
sufficient, and render a compact, evidence-labelled schema context for the LLM.
The context is always built against the *live* verified schema: knowledge about
objects that no longer exist is discarded."""
from __future__ import annotations

import base64
import heapq
import os
import logging
import re
import threading
import time

import numpy as np
from dataclasses import dataclass, field

from config import Config
from core import security
from core.rag import documents, embeddings, lexicon
from core.rag.vector_store import VectorStore, VectorStoreError

log = logging.getLogger("datapilot.rag")

RRF_K = 60
SELECTION_RATIO = 0.30
MAX_CONNECTORS = 3
FULL_COLUMNS_THRESHOLD = 30
CORE_CONTEXT_TABLES = 4        # RC-7b: the best-ranked tables keep their columns longest when the context is trimmed
COLUMN_ROLE_TIEBREAK = 0.01   # RC-7: one role step is worth 0.01 of cosine similarity when trimming a wide table's columns
MAX_PATH_COST = 7.0
MAX_LOOKUPS = 2
LOOKUP_MAX_ROWS = 60
LOOKUP_MAX_COLS = 6
# Root cause RC-3 (banking_cards_benchmark, 2026-11-22): enterprise code tables carry audit and attribute columns (17-33 columns for
# 4-50 rows), so a width cap alone excluded every one of them as a lookup. A small table referenced through its key that carries a
# text label (name / description / title) is a code table whatever its width; the context renderer still trims its columns.
LOOKUP_LABEL_WORDS = {"name", "description", "title", "label"}


_TEXT_TYPES = ("char", "text", "clob", "string")


def _is_label_table(schema, table: str) -> bool:
    """A non-key text column whose name reads as a label (NTWK_NM, RSP_DSC, M12_DESC)."""
    return any(not c.get("primary_key") and any(x in str(c.get("type", "")).lower() for x in _TEXT_TYPES)
               and set(lexicon.expand_identifier(c["name"])) & LOOKUP_LABEL_WORDS
               for c in schema.tables.get(table, {}).get("columns", []))


_SUFFIXES = ("ments", "ment", "ings", "ing", "ions", "ion", "ies", "es", "ed", "s")
from core.rag.lru import WeightedLRU  # noqa: E402

# Per-index retrieval caches, LRU-bounded by weight (tables / documents held) so that hundreds of companies share them without
# wiping each other (the previous clear-all policy thrashed beyond 64 indexes) and one very large schema cannot exhaust memory.
_BAG_CACHE = WeightedLRU(Config.RAG_CACHE_MAX_WEIGHT, on_evict=lambda bags: _BAG_WORDS.pop(id(bags), None))
LEX_WEIGHT = 0.6
COVER_MIN_AFFINITY = 0.5


def _stem(word: str) -> str:
    w = lexicon.singularize(word.lower())
    for suf in _SUFFIXES:
        if len(w) - len(suf) >= 4 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def _store_key(store):
    """Identity of a store view: its file plus its token. The token is unique per store object and per protection view
    (FilteredStore hides columns and must never share entries with the full store); the index version in the cache key covers
    writes made through any other object on the same file."""
    path = getattr(store, "path", None)
    return (os.path.abspath(path) if isinstance(path, str) else None, getattr(store, "token", None) or ("obj", id(store)))


_DOC_CACHE = WeightedLRU(Config.RAG_CACHE_MAX_WEIGHT)
_DOC_LOCK = threading.Lock()


_KEY_DOCS = WeightedLRU(256)
KEY_DOCS_MAX = 50_000


def _docs_by_key(store, user_id: int, index: dict, keys: list) -> dict:
    """Candidate documents by object key with a per-index-version memo (the key includes store, user, index id, version, doc count
    and update time, so a re-index or another user never sees these entries). Only missing keys are read, through the store's
    ownership-checked get_docs; parsed payloads are shared read-only."""
    vkey = (_store_key(store), user_id, index["id"], index.get("version"), index.get("doc_count"), index.get("updated_at"))
    with _DOC_LOCK:
        memo = _KEY_DOCS.get(vkey)
        if memo is None:
            memo = {}
            _KEY_DOCS.put(vkey, memo, 1)
        missing = [k for k in keys if k not in memo]
    if missing:
        found = {d["object_key"]: d for d in store.get_docs(user_id, index["id"], keys=missing)}
        with _DOC_LOCK:
            if len(memo) > KEY_DOCS_MAX:
                memo.clear()
            for k in missing:
                memo[k] = found.get(k)
    with _DOC_LOCK:
        return {k: memo[k] for k in keys if memo.get(k) is not None}


def _index_docs(store, user_id: int, index: dict, what: str):
    """Per-index-version cache of the whole-index document reads a retrieval needs (table payloads, inferred relationships, tables with
    money columns). The key includes the index's doc count and update time, so any re-index invalidates it; payloads are shared
    read-only."""
    key = (_store_key(store), user_id, index["id"], index.get("version"), index.get("doc_count"), index.get("updated_at"), what)
    with _DOC_LOCK:
        hit = _DOC_CACHE.get(key)
    if hit is not None:
        return hit
    idx = index["id"]
    if what == "tables":
        val = {d["table_name"]: d["payload"] for d in store.get_docs(user_id, idx, doc_type="table")}
    elif what == "inferred":
        # audit references (RC-14) stay joinable: 'who approved / who created' questions need them
        val = [d["payload"] for dt in ("relationship", "audit_reference") for d in store.get_docs(user_id, idx, doc_type=dt)
               if d["payload"].get("kind") == "inferred"]
    elif what == "coltext":  # (table, column) -> lower-case meaning + documentation, for relationship expansion
        val = {}
        for d in store.get_docs(user_id, idx, doc_type="column"):
            val[(d["table_name"], d["column_name"])] = str(d["payload"].get("meaning") or "").lower()
        for d in store.get_docs(user_id, idx, doc_type="user_definition"):
            obj = str(d["payload"].get("object") or "")
            if obj.startswith("column:") and "." in obj:
                t, c = obj[len("column:"):].rsplit(".", 1)
                val[(t, c)] = (val.get((t, c), "") + " " + str(d["payload"].get("definition") or "").lower()).strip()
    else:
        val = {d["table_name"] for d in store.get_docs(user_id, idx, doc_type="column")
               if d["payload"].get("role") == "monetary_amount" or str(d["payload"].get("fin_type") or "").endswith(("amount", "balance"))}
    with _DOC_LOCK:
        _DOC_CACHE.put(key, val, max(1, len(val)))
    return val


def _bags(store, user_id: int, index: dict, schema) -> dict[str, dict[str, float]]:
    key = (_store_key(store), user_id, index["id"], index.get("version"), index.get("doc_count"), index.get("updated_at"),
           hash(frozenset(schema.tables)))
    cached = _BAG_CACHE.get(key)
    if cached is not None:
        return cached
    bags: dict[str, dict[str, float]] = {t: {} for t in schema.tables}
    words: dict[str, str] = {}

    def add(t, text, weight):
        for w in lexicon.content_words(text or ""):
            st = _stem(w)
            if len(st) >= 3:
                bags[t][st] = max(bags[t].get(st, 0.0), weight)
                if weight >= 0.35 and w.isalpha():
                    words.setdefault(st, w)

    for t in schema.tables:
        add(t, " ".join(lexicon.expand_identifier(t)), 0.6)
    for d in store.get_docs(user_id, index["id"], doc_type="table"):
        t = d["table_name"]
        if t in bags:
            meaning = d["payload"].get("meaning", "")
            if d["payload"].get("evidence") and " — " in meaning:
                head, _, rest = meaning.partition(" — ")
                add(t, head.replace("possibly ", ""), 1.0)
                add(t, rest.split(" (")[0], 0.2)
            else:
                add(t, meaning, 1.0)
            # An AI reading that is only a hypothesis stays labelled as such in the context, but its one-sentence description is the
            # most informative vocabulary available for a cryptic table, so it is searched at full weight and not diluted with the
            # heuristic's alternative guesses.
            ai_hypothesis = d["payload"].get("source") == "ai_inferred"
            if not d["payload"].get("open_vocabulary"):
                add(t, d["payload"].get("description", "").split(" - ")[0].replace("Hypothesis only: may hold", ""),
                    0.6 if d["payload"].get("uncertain") and not ai_hypothesis else 0.9)
            if (d["payload"].get("uncertain") or d["payload"].get("conflict")) and not ai_hypothesis:
                for alt in (d["payload"].get("alternatives") or [])[:1]:
                    if isinstance(alt, str) and not alt.startswith("'"):
                        add(t, alt, 0.5)
    for d in store.get_docs(user_id, index["id"], doc_type="column"):
        t = d["table_name"]
        if t in bags:
            add(t, d["payload"].get("meaning", "") or d["column_name"], 0.35)
    for d in store.get_docs(user_id, index["id"], doc_type="user_definition"):
        t = d["table_name"]  # documentation and confirmed definitions are the organisation's own vocabulary for the table
        if t in bags:
            add(t, d["payload"].get("definition", ""), 0.5)
    from core.rag import concepts
    for d in store.get_docs(user_id, index["id"], doc_type="value_profile"):
        t = d["table_name"]
        if t not in bags:
            continue
        for v in (d["payload"].get("top_values") or [])[:10]:
            raw = str(v[0] if isinstance(v, (list, tuple)) else v).strip().lower()
            for tok in lexicon.split_words(raw):
                for w in list(lexicon.ABBREVIATIONS.get(tok, ())) + list(concepts.ALT_ABBREVIATIONS.get(tok, ())) + [tok]:
                    st = _stem(w)
                    if len(st) >= 3 and st not in bags[t]:
                        bags[t][st] = 0.3
    _BAG_WORDS[id(bags)] = words
    _BAG_CACHE.put(key, bags, max(1, len(bags)))
    return bags


_BAG_WORDS: dict = {}
_SEM_CACHE = WeightedLRU(Config.RAG_CACHE_MAX_WEIGHT)
SENTENCE_WEIGHT = 0.25
SENTENCE_TOP = 8
SENTENCE_MIN_AFFINITY = 0.45


def _sentence_scores(store, user_id: int, index: dict, question: str) -> dict:
    """Meaning-based table scores: cosine between the question and each table's semantic card (sentence model), turned into a
    relative score in [0, 1] for the tables that stand out from the rest (above the median by a clear margin). A single similar word
    cannot dominate: the card encodes the table's whole evidence, and the score only adds to lexical/structural evidence."""
    from core.rag import sentence_encoder
    if not sentence_encoder.available():
        return {}
    key = (_store_key(store), user_id, index["id"], index.get("version"), index.get("doc_count"))
    with _DOC_LOCK:
        hit = _SEM_CACHE.get(key)
    if hit is None:
        names, rows = [], []
        for t, p in _index_docs(store, user_id, index, "tables").items():
            v = p.get("semantic_vec")
            if v:
                names.append(t)
                rows.append(np.frombuffer(base64.b64decode(v), dtype=np.float16).astype(np.float32))
        hit = (names, np.vstack(rows) if rows else None)
        _SEM_CACHE.put(key, hit, max(1, len(names)))
    names, mat = hit
    if mat is None or len(names) < 2:
        return {}
    sims = mat @ sentence_encoder.encode_one(question)
    med = float(np.median(sims))
    top = float(sims.max())
    if top - med < 0.08:
        return {}
    out = {}
    for i in np.argsort(-sims)[:SENTENCE_TOP]:
        z = (float(sims[i]) - med) / (top - med)
        if z >= 0.35 and sims[i] >= 0.15:
            out[names[i]] = round(z, 3)
    return out
SEMANTIC_TERM_MIN = 0.7
SEMANTIC_TERM_WEIGHT = 0.6


def _semantic_terms(bags: dict, terms: dict) -> dict:
    """Question words with no literal match anywhere in the schema are linked, by word-vector similarity, to the schema's own words
    that mean nearly the same ('watch' -> 'playback', 'clients' -> 'owner'). Added at reduced weight; literal matches always dominate."""
    from core.rag import wordvec
    vocab = _BAG_WORDS.get(id(bags))
    if not vocab or not wordvec.available():
        return {}
    present = set()
    for b in bags.values():
        present |= {st for st, w in b.items() if w >= 0.35}
    extra: dict = {}
    for st, wt in terms.items():
        if wt < 1.0 or st in present:
            continue
        q = st
        if wordvec.vector(q) is None:
            continue
        scored = sorted(((wordvec.similarity(q, w), bst) for bst, w in vocab.items() if bst != st and len(w) >= 3), reverse=True)[:3]
        for sim, bst in scored:
            if sim >= SEMANTIC_TERM_MIN:
                extra[bst] = max(extra.get(bst, 0.0), SEMANTIC_TERM_WEIGHT * sim)
    return extra


def _semantic_affinity(bags: dict, analysis) -> tuple[dict, dict]:
    terms: dict[str, float] = {}
    for w in analysis.keywords + analysis.concepts:
        st = _stem(w)
        if len(st) >= 3:
            terms[st] = 1.0
    for w in analysis.expansions:
        st = _stem(w)
        if len(st) >= 3 and st not in terms:
            terms[st] = 0.5
    for st, wt in _semantic_terms(bags, {_stem(w): 1.0 for w in analysis.keywords if len(_stem(w)) >= 3}).items():
        if st not in terms:
            terms[st] = wt
    n = max(1, len(bags))
    idf = {}
    for st in terms:
        df = sum(1 for b in bags.values() if b.get(st, 0) >= 0.6)
        idf[st] = max(0.15, __import__("math").log(1 + n / max(1, df)))
    aff = {t: 0.0 for t in bags}
    covers: dict[str, list] = {}
    for t, b in bags.items():
        for st, wt in terms.items():
            if st in b and idf[st] > 0:
                aff[t] += wt * b[st] * idf[st] * (1.5 if b[st] >= 0.9 else 1.0)
                if wt >= 1.0 and b[st] >= COVER_MIN_AFFINITY:
                    covers.setdefault(st, []).append((b[st] * idf[st], t))
    return aff, covers


ABBREV_MIN_ORTHO = 0.75
ABBREV_TABLE_WEIGHT = 0.8
ABBREV_COLUMN_WEIGHT = 0.35
_ABBR_TOKEN_CACHE: dict = {}


def _identifier_token_index(schema) -> dict:
    """table -> (tokens of the table name, tokens of its column names), lower-case alphabetic tokens of 3+ letters."""
    key = (id(schema), getattr(schema, "fingerprint", None), len(schema.tables))
    hit = _ABBR_TOKEN_CACHE.get(key)
    if hit is not None:
        return hit

    def toks(name: str) -> set:
        raw = set(re.split(r"[^a-z0-9]+", name.lower())) | set(lexicon.identifier_tokens(name, drop_noise=False))
        return {x for x in raw if len(x) >= 3 and x.isalpha()}
    out = {t: (toks(t), set().union(*[toks(c["name"]) for c in info.get("columns", [])] or [set()]))
           for t, info in schema.tables.items()}
    if len(_ABBR_TOKEN_CACHE) > 32:
        _ABBR_TOKEN_CACHE.clear()
    _ABBR_TOKEN_CACHE[key] = out
    return out


def _shared_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def _abbreviation_hits(schema, analysis, bags: dict | None = None) -> dict:
    """Question words that a table or column NAME abbreviates (rent -> RNT_PMT, district -> dist, downtime -> dwn_hrs, inverter ->
    INV_UNIT): {table: {stem: weight}}. Matching goes from the word the user typed to the identifier, so an ambiguous abbreviation
    (out = outlet / outstanding) only matches the reading the question actually uses. A table-name hit weighs like a table reading,
    a column-name hit like a column meaning. Only words that no table's own vocabulary contains are matched this way: 'region' must
    not pull in DEV_REG when a column already means region. Cost grows with the number of DISTINCT identifier tokens (each scored
    once per word), not with tables x columns."""
    from core.rag import abbrev
    index = _identifier_token_index(schema)
    tok_tables, tok_cols = _token_owners(schema, index)
    hits: dict = {}
    prefixes = _bag_prefix_index(bags) if bags else {}
    for w in dict.fromkeys(analysis.keywords):
        target = lexicon.singularize(w.lower())
        if len(target) < 4 or not target.isalpha():
            continue
        st = _stem(w)
        if bags and any(b.get(st, 0) >= ABBREV_COLUMN_WEIGHT for b in bags.values()):
            continue
        if bags and len(st) >= 6:
            # derivations of the same word: prescribed ~ prescription, shipped ~ shipment, delivered ~ delivery
            for bst, t, wt in prefixes.get(st[:6], ()):
                if len(bst) >= 6 and _shared_prefix(bst, st) >= max(6, int(0.75 * min(len(bst), len(st)))) and wt >= ABBREV_COLUMN_WEIGHT:
                    hits.setdefault(t, {})[st] = max(hits.get(t, {}).get(st, 0.0), min(wt, ABBREV_TABLE_WEIGHT))
        for tok, owners in tok_tables.items():
            if tok != target and abbrev.ortho(tok, target) >= ABBREV_MIN_ORTHO:
                for t in owners:
                    hits.setdefault(t, {})[st] = ABBREV_TABLE_WEIGHT
        for tok, owners in tok_cols.items():
            if tok != target and abbrev.ortho(tok, target) >= ABBREV_MIN_ORTHO:
                for t in owners:
                    if hits.get(t, {}).get(st, 0.0) < ABBREV_COLUMN_WEIGHT:
                        hits.setdefault(t, {})[st] = ABBREV_COLUMN_WEIGHT
    return hits


_TOKEN_OWNERS: dict = {}
_BAG_PREFIX: dict = {}


def _token_owners(schema, index: dict) -> tuple[dict, dict]:
    """distinct table-name tokens -> tables, distinct column-name tokens -> tables (cached per schema)."""
    key = (id(schema), getattr(schema, "fingerprint", None), len(schema.tables))
    hit = _TOKEN_OWNERS.get(key)
    if hit is None:
        tt: dict = {}
        tc: dict = {}
        for t, (ttoks, ctoks) in index.items():
            for x in ttoks:
                tt.setdefault(x, []).append(t)
            for x in ctoks:
                tc.setdefault(x, []).append(t)
        if len(_TOKEN_OWNERS) > 32:
            _TOKEN_OWNERS.clear()
        hit = _TOKEN_OWNERS[key] = (tt, tc)
    return hit


def _bag_prefix_index(bags: dict) -> dict:
    """6-letter prefix -> [(stem, table, weight)] over the word bags (cached per bag object)."""
    key = id(bags)
    hit = _BAG_PREFIX.get(key)
    if hit is None or hit[0] is not bags:
        idx: dict = {}
        for t, b in bags.items():
            for bst, wt in b.items():
                if len(bst) >= 6:
                    idx.setdefault(bst[:6], []).append((bst, t, wt))
        if len(_BAG_PREFIX) > 64:
            _BAG_PREFIX.clear()
        hit = _BAG_PREFIX[key] = (bags, idx)
    return hit[1]


@dataclass
class QueryAnalysis:
    question: str
    intent: str = "lookup"
    keywords: list = field(default_factory=list)
    concepts: list = field(default_factory=list)
    expansions: list = field(default_factory=list)
    temporal: bool = False
    llm_used: bool = False

    def as_dict(self) -> dict:
        return {"intent": self.intent, "keywords": self.keywords, "concepts": self.concepts,
                "expansions": self.expansions, "temporal": self.temporal, "llm_used": self.llm_used}


@dataclass
class RetrievalResult:
    context: str = ""
    tables: list = field(default_factory=list)
    connectors: list = field(default_factory=list)
    insufficient: bool = False
    clarification: str = ""
    reason: str = ""
    mode: str = "hybrid"
    warnings: list = field(default_factory=list)
    analysis: dict = field(default_factory=dict)
    scores: dict = field(default_factory=dict)
    docs_considered: int = 0
    inferred_relationships_used: list = field(default_factory=list)
    columns_included: dict = field(default_factory=dict)
    relationships_included: list = field(default_factory=list)
    timings_ms: dict = field(default_factory=dict)
    undefined_terms: list = field(default_factory=list)  # question words nothing in this database explains (possible business terms)
    focus_args: dict = field(default_factory=dict, repr=False)  # OPT-4: what refocus() needs to render a subset of these tables


_INTENT_PATTERNS = [
    ("count", r"\bhow many\b|\bnumber of\b|\bcount\b"),
    ("ranking", r"\btop\b|\bmost\b|\bhighest\b|\blargest\b|\bbest\b|\bleast\b|\blowest\b|\bsmallest\b|\bworst\b"),
    ("trend", r"\btrend\b|\bover time\b|\bmonthly\b|\byearly\b|\bper (month|year|week|day)\b|\bgrowth\b"),
    ("comparison", r"\bcompare\b|\bversus\b|\bvs\b|\bdifference between\b"),
    ("aggregation", r"\baverage\b|\bavg\b|\bmean\b|\bsum\b|\btotal\b|\bmedian\b"),
]
_TEMPORAL_RE = re.compile(r"\blast (year|month|week|quarter)\b|\bthis (year|month|week|quarter)\b|\byesterday\b|\btoday\b|"
                          r"\bsince\b|\bbefore\b|\bafter\b|\bin (19|20)\d{2}\b|\b(19|20)\d{2}\b|\brecent", re.I)


def analyze_heuristic(question: str, history: list | None = None) -> QueryAnalysis:
    text = question.strip()
    keywords = lexicon.content_words(text)
    if len(keywords) <= 2 and history:
        prior = next((m["content"] for m in reversed(history) if m.get("role") == "user"), "")
        keywords = keywords + [w for w in lexicon.content_words(prior) if w not in keywords]
    intent = "lookup"
    for name, pattern in _INTENT_PATTERNS:
        if re.search(pattern, text, re.I):
            intent = name
            break
    temporal = bool(_TEMPORAL_RE.search(text))
    expansions = lexicon.question_expansions(keywords)
    from core import packs
    for w in keywords:
        hit = packs.lookup(lexicon.singularize(w))
        if hit:
            expansions += [r for r in hit[0].related if r not in expansions and r not in keywords]
    if temporal:
        expansions += [w for w in ("date", "created", "time", "year") if w not in expansions]
    if intent in ("ranking", "aggregation", "count") and any(k in text.lower() for k in ("spent", "revenue", "sales")):
        expansions += [w for w in ("amount", "total") if w not in expansions]
    return QueryAnalysis(question=text, intent=intent, keywords=keywords, expansions=expansions, temporal=temporal)


def _name_tokens(name: str) -> set:
    return set(lexicon.expand_identifier(name))


def _exact_matches(schema, terms: set) -> list[tuple[str, float]]:
    hits = []
    for table, info in schema.tables.items():
        tt = _name_tokens(table)
        if tt and (overlap := len(tt & terms)):
            strength = overlap / len(tt)
            if strength >= 0.5:
                hits.append((f"table:{table}", strength))
        for col in info["columns"]:
            ct = _name_tokens(col["name"]) - {"identifier", "number", "code"} or _name_tokens(col["name"])
            if ct and (overlap := len(ct & terms)):
                strength = overlap / len(ct)
                if strength >= 0.99 or (strength >= 0.5 and len(ct) > 1):
                    hits.append((f"column:{table}.{col['name']}", strength * 0.9))
    hits.sort(key=lambda h: -h[1])
    return hits[:60]


def _key_table(key: str) -> str | None:
    if key.startswith("table:"):
        return key[6:]
    if key.startswith(("column:", "values:")):
        return key.split(":", 1)[1].rsplit(".", 1)[0]
    return None


def _prev_sql_tables(previous_sql: str, schema) -> list[str]:
    if not previous_sql:
        return []
    low = {t.lower(): t for t in schema.tables}
    found = []
    for m in re.finditer(r"\b(?:from|join)\s+[\"`]?([A-Za-z_][\w]*)", previous_sql, re.I):
        t = low.get(m.group(1).lower())
        if t and t not in found:
            found.append(t)
    return found


JOIN_TIERS = ("declared", "human_confirmed", "strong")
_TIER_RANK = {"declared": 4, "human_confirmed": 4, "strong": 3, "weak": 2, "candidate": 1}


def relationship_tier(rel: dict) -> str:
    """The evidence tier of a relationship record (declared / human_confirmed / strong / weak / candidate); records stored before
    tiers existed are classified on the fly."""
    if rel.get("kind") == "verified":
        return "declared"
    if rel.get("human_confirmed") or rel.get("kind") == "human_confirmed":
        return "human_confirmed"
    if rel.get("tier"):
        return rel["tier"]
    from core.rag import relationships as _rels
    return _rels.classify_relationship(dict(rel)).get("tier", "candidate")


def is_join_path(rel: dict) -> bool:
    """Only established relationships are join paths (Config.JOIN_PATHS_STRONG_ONLY): an uncertain inference never silently
    becomes one. With the flag off, every non-ambiguous inference is a join path (previous behaviour)."""
    if rel.get("ambiguous"):
        return False
    if not getattr(Config, "JOIN_PATHS_STRONG_ONLY", True):
        return True
    return relationship_tier(rel) in JOIN_TIERS


class Graph:
    def __init__(self, schema, inferred: list[dict]):
        self.edges: dict[str, list[tuple]] = {}
        self.rel_by_pair: dict[frozenset, dict] = {}
        self.hypotheses: list[dict] = []
        for table, info in schema.tables.items():
            for fk in info.get("foreign_keys", []):
                if fk.get("ref_table") in schema.tables:
                    self._add({"kind": "verified", "child_table": table, "child_column": fk["column"],
                              "parent_table": fk["ref_table"], "parent_column": fk["ref_column"], "confidence": 1.0})
        for r in inferred:
            if r["child_table"] in schema.tables and r["parent_table"] in schema.tables and not is_join_path(r) \
                    and not r.get("ambiguous"):
                self.hypotheses.append(r)
                continue
            if (r["child_table"] in schema.tables and r["parent_table"] in schema.tables
                    and not r.get("ambiguous")):
                cols = {c["name"] for c in schema.tables[r["child_table"]]["columns"]}
                pcols = {c["name"] for c in schema.tables[r["parent_table"]]["columns"]}
                if r["child_column"] in cols and r["parent_column"] in pcols:
                    self._add(r)

    def _add(self, rel: dict) -> None:
        cost = 1.0 if rel["kind"] == "verified" else 1.0 + (1 - rel.get("confidence", 0.5)) * 2
        a, b = rel["child_table"], rel["parent_table"]
        self.edges.setdefault(a, []).append((b, cost, rel))
        self.edges.setdefault(b, []).append((a, cost, rel))
        pair = frozenset((a, b))
        existing = self.rel_by_pair.get(pair)
        # one relationship per table pair is shown: the best-evidenced one (declared, then by tier, then by confidence)
        if existing is None or (_TIER_RANK.get(relationship_tier(rel), 0), float(rel.get("confidence") or 0)) > \
                (_TIER_RANK.get(relationship_tier(existing), 0), float(existing.get("confidence") or 0)):
            self.rel_by_pair[pair] = rel

    def _single_source(self, src: str) -> tuple[dict, dict]:
        """Dijkstra from src over the whole graph (nodes beyond MAX_PATH_COST are reached but not expanded), cached per source:
        the join-tree builder asks for many (source, target) pairs, and one search per source answers all of them. Entries pop in
        (cost, node) order and a node is re-pushed only on a strictly lower cost, so every path is the one the per-pair search
        returned."""
        cache = self.__dict__.setdefault("_sssp", {})
        hit = cache.get(src)
        if hit is not None:
            return hit
        best, pred = {src: 0.0}, {}
        heap = [(0.0, src)]
        while heap:
            cost, node = heapq.heappop(heap)
            if cost > best.get(node, 1e9) or cost > MAX_PATH_COST:
                continue
            for nxt, w, rel in self.edges.get(node, []):
                nc = cost + w
                if nc < best.get(nxt, 1e9):
                    best[nxt] = nc
                    pred[nxt] = (node, rel)
                    heapq.heappush(heap, (nc, nxt))
        cache[src] = (best, pred)
        return best, pred

    def shortest_path(self, src: str, dst: str) -> tuple[float, list[tuple[str, dict]]] | None:
        best, pred = self._single_source(src)
        if dst not in best:
            return None
        path, node = [], dst
        while node != src:
            prev, rel = pred[node]
            path.append((node, rel))
            node = prev
        return best[dst], path[::-1]


def _rrf(ranked: list[tuple[str, float]], weight: float, into: dict) -> None:
    for rank, (key, _score) in enumerate(ranked):
        into[key] = into.get(key, 0.0) + weight / (RRF_K + rank + 1)


def _candidate_pass(store: VectorStore, user_id: int, index: dict, provider, schema, analysis: QueryAnalysis,
                    follow_up_text: str, result: RetrievalResult) -> dict:
    idx = index["id"]
    terms = set(analysis.keywords) | set(analysis.concepts)
    expanded_terms = terms | set(analysis.expansions)
    qtext = " ".join([analysis.question, follow_up_text] + analysis.concepts + analysis.expansions)
    kw_text = " ".join(analysis.keywords + analysis.concepts + analysis.expansions)

    fused: dict[str, float] = {}
    vec_scores: dict[str, float] = {}
    qv = None
    t0 = time.time()
    if provider is not None:
        try:
            qv = provider.embed_query(qtext)
            vec_hits = store.search_vectors(user_id, idx, qv, Config.RAG_TOP_K)
            vec_scores = dict(vec_hits)
            _rrf(vec_hits, 1.0, fused)
        except (embeddings.EmbeddingError, VectorStoreError) as exc:
            result.mode = "keyword-only"
            msg = "Semantic (vector) search was unavailable; used keyword and name matching only."
            if msg not in result.warnings:
                result.warnings.append(msg)
            log.warning("Vector retrieval degraded: %s", type(exc).__name__)
    result.timings_ms["vector"] = round((time.time() - t0) * 1000, 1)

    t0 = time.time()
    kw_hits = store.search_keywords(user_id, idx, kw_text, Config.RAG_TOP_K)
    _rrf(kw_hits, 1.0, fused)
    exact = _exact_matches(schema, expanded_terms)
    _rrf(exact, 1.5, fused)
    result.timings_ms["keyword"] = round((time.time() - t0) * 1000, 1)
    return {"fused": fused, "vec": vec_scores, "kw": dict(kw_hits), "exact": dict(exact), "qv": qv}


def _column_relevance(store, user_id: int, idx: int, qv, tables: list) -> dict:
    """RC-7 (banking full run, 2026-11-22): how close each column of the context tables is to the question (cosine of the question
    vector and the column's own documents: its reading and its stored values). Used to choose which columns of a wide table are
    shown when the context must be trimmed; {} when no vector is available (the role order then decides, as before)."""
    if qv is None or not tables:
        return {}
    wanted = set(tables)
    try:
        hits = store.search_vectors(user_id, idx, qv, 1_000_000, doc_types=["column", "value_profile"])
    except VectorStoreError:
        return {}
    out: dict = {}
    for key, score in hits:
        dtype, _, rest = key.partition(":")
        t, _, col = rest.rpartition(".")
        if dtype in ("column", "values") and t in wanted and col:
            cur = out.setdefault(t, {})
            cur[col] = max(cur.get(col, -1.0), score)
    return out


def _score_tables(store, user_id, idx, schema, cand: dict, index: dict | None = None) -> tuple[dict, dict, dict, int]:
    keys = list(cand["fused"])
    if index is not None:
        docs = _docs_by_key(store, user_id, index, keys)
    else:
        docs = {d["object_key"]: d for d in store.get_docs(user_id, idx, keys=keys)}
    table_scores: dict[str, list[float]] = {}
    best_cos: dict[str, float] = {}
    matched_cols: dict[str, set] = {}
    weights = {"table": 1.0, "column": 0.6, "value_profile": 0.5, "user_definition": 0.8, "relationship": 0.3}
    for key, score in cand["fused"].items():
        doc = docs.get(key)
        if doc is None:
            dtype = key.split(":", 1)[0]
            tables = [_key_table(key)] if _key_table(key) else []
            weight = weights.get({"table": "table", "column": "column", "values": "value_profile"}.get(dtype, ""), 0.5)
            col = key.split(":", 1)[1].rsplit(".", 1)[1] if dtype in ("column", "values") else None
        else:
            weight = weights.get(doc["doc_type"], 0.0)
            tables = [doc["table_name"]] if doc["doc_type"] != "relationship" else [
                doc["payload"].get("child_table"), doc["payload"].get("parent_table")]
            col = doc["column_name"] or None
            if doc["doc_type"] == "relationship":
                col = None
        if weight == 0:
            continue
        for t in tables:
            if not t or t not in schema.tables:
                continue
            table_scores.setdefault(t, []).append(weight * score)
            if key in cand["vec"]:
                best_cos[t] = max(best_cos.get(t, -1.0), cand["vec"][key])
            if col and doc is not None and doc["doc_type"] != "table" or (doc is None and col):
                matched_cols.setdefault(t, set()).add(col)
    totals = {}
    for t, vals in table_scores.items():
        vals.sort(reverse=True)
        total = sum(vals[:4])
        if schema.tables[t].get("kind") == "view":
            total *= 0.85
        totals[t] = total
    return totals, best_cos, matched_cols, len(docs)


def _closest_text(ranked: list[str], payloads: dict) -> str:
    items = []
    for t in ranked[:4]:
        meaning = payloads.get(t, {}).get("meaning")
        items.append(f"{t} ({meaning})" if meaning else t)
    return ", ".join(items)


COLUMN_COVER_WEIGHT = 0.3
MAX_COLUMN_COVER = 2
MAX_COVER_CANDIDATES = 3


MONEY_WORDS = {"revenue", "amount", "amounts", "sales", "spend", "spent", "cost", "costs", "charges", "charged", "income", "value", "paid",
               "billed", "price", "earnings", "turnover", "money", "fees"}
TEMPORAL_WORDS = {"month", "monthly", "year", "yearly", "annual", "week", "weekly", "day", "daily", "quarter", "quarterly", "date", "when",
                  "period", "trend", "over time", "since", "before", "after", "between", "ytd", "mtd"}
_DATE_TYPES = ("date", "time")
_DATE_TOKENS = {"date", "dt", "ts", "timestamp", "time", "tm", "dte", "day", "month", "period", "prd", "cycle"}


def _has_date(schema, table: str) -> bool:
    for c in schema.tables.get(table, {}).get("columns", []):
        if any(k in str(c.get("type", "")).lower() for k in _DATE_TYPES):
            return True
        if set(lexicon.split_words(c["name"])) & _DATE_TOKENS:
            return True
    return False


def _column_cover(bags: dict, analysis, selected: list, totals: dict, graph_ready=None, abbr: dict | None = None) -> list:
    """Missing-table detection: a question word that no selected table mentions (even in a column name, or an abbreviating column
    name such as dist for district) but that appears in few tables pulls in the best such table, so the question's entities are all
    represented."""
    abbr = abbr or {}

    def ev(t, st):
        return max(bags.get(t, {}).get(st, 0), abbr.get(t, {}).get(st, 0))
    out = list(selected)
    added = 0
    for w in analysis.keywords:
        st = _stem(w)
        if len(st) < 4 or added >= MAX_COLUMN_COVER:
            continue
        if any(ev(t, st) >= COLUMN_COVER_WEIGHT for t in out):
            continue
        holders = [t for t in bags if ev(t, st) >= COLUMN_COVER_WEIGHT]
        if not holders or len(holders) > MAX_COVER_CANDIDATES:
            continue
        best = max(holders, key=lambda t: (ev(t, st), totals.get(t, 0.0)))
        out.append(best)
        added += 1
    return out


_ACRONYM_STOP = {"of", "and", "the", "for", "per", "by", "in", "to", "a", "an", "on", "at", "with"}


def _acronym_cover(bags: dict, question: str, selected: list, totals: dict) -> list:
    """A multi-word business phrase in the question ('line of business', 'cost centre') written as an acronym in the schema (LOB, CC):
    the table that holds the acronym is pulled in when no selected table has it."""
    words = [w for w in re.split(r"[^a-z]+", question.lower()) if w]
    acr = set()
    for n in (2, 3, 4):
        for i in range(len(words) - n + 1):
            win = words[i:i + n]
            if win[0] in _ACRONYM_STOP or win[-1] in _ACRONYM_STOP:
                continue
            acr.add("".join(w[0] for w in win))
            core = [w for w in win if w not in _ACRONYM_STOP]
            if len(core) >= 2:
                acr.add("".join(w[0] for w in core))
    out = list(selected)
    for a in sorted(acr):
        if len(a) < 3 or any(bags.get(t, {}).get(a, 0) > 0 for t in out):
            continue
        holders = [t for t, b in bags.items() if b.get(a, 0) > 0]
        if 1 <= len(holders) <= 2:
            out.append(max(holders, key=lambda t: totals.get(t, 0.0)))
    return out


def _abbreviation_cover(schema, analysis, selected: list, bags: dict, totals: dict) -> list:
    """A question word that no table describes but that a table name abbreviates (discrepancy -> DISCRCD, captain -> CAPT):
    the abbreviating table is pulled in when it is unambiguous."""
    from core.rag import abbrev
    out = list(selected)
    added = 0
    for w in analysis.keywords:
        st = _stem(w)
        if len(w) < 6 or added >= MAX_COLUMN_COVER or any(st in bags.get(t, {}) for t in bags):
            continue
        holders = []
        target = lexicon.singularize(w)
        for t in schema.tables:
            toks = set(lexicon.identifier_tokens(t)) | {x for x in bags.get(t, {}) if len(x) <= 5}
            if any(3 <= len(x) < len(target) and not lexicon.is_english(x) and abbrev.ortho(x, target) >= 0.75 for x in toks):
                holders.append(t)
        holders = [t for t in holders if t not in out]
        if 1 <= len(holders) <= 2:
            out.append(max(holders, key=lambda t: totals.get(t, 0.0)))
            added += 1
    return out


_VARIANT_MARKERS = {"archive", "archived", "arch", "stg", "staging", "bak", "backup", "bkp", "hist", "history", "historical", "tmp",
                    "temp", "old", "snapshot", "snap", "shadow"}
_VARIANT_CUES = {"archive", "archived", "archives", "staging", "staged", "backup", "backups", "history", "historical", "old", "older",
                 "snapshot", "snapshots", "temporary", "previous", "former", "deleted", "loaded", "load"}


def _drop_variants(selected: list, question: str) -> tuple[list, list]:
    """Archive / staging / backup / history copies of a selected table (TXN_ARCHIVE, STG_TXN_LOAD next to BANK_TRANSACTION) are
    left out unless the question asks about them; they duplicate the main table and invite double counting. Returns
    (kept, dropped)."""
    qwords = set(re.findall(r"[a-z]+", (question or "").lower()))
    if qwords & _VARIANT_CUES:
        return selected, []

    def raw(t):
        return {x for x in re.split(r"[^a-z0-9]+", t.lower()) if x}
    variants = {t for t in selected if raw(t) & _VARIANT_MARKERS}
    mains = [t for t in selected if t not in variants]
    dropped = []
    for v in variants:
        core = {w for w in _name_tokens(v)} - _VARIANT_MARKERS - {"load", "ld", "table"}
        if core and any(core & _name_tokens(m) for m in mains):
            dropped.append(v)
    return [t for t in selected if t not in dropped], dropped


MAX_RELATIONSHIP_EXPANSION = 3
_EXPLICIT_QUANTITY_WORDS = {"quantity", "quantities", "units", "qty", "pieces"}
DIMENSION_EVIDENCE = 0.5  # documentation / definitions (0.5) or readings (>= 0.6); a foreign-key column meaning (0.35) is not enough


def _relationship_expansion(selected: list, analysis, question: str, bags: dict, schema, rels: list, coltext: dict,
                            anchors: list | None = None) -> list:
    """Tables reached through a relationship that the question needs but whose own names say nothing (meaningless identifiers):
      A  a question concept matches a column of a selected table that REFERENCES another table ('region of the customer' on
         X_REF_09.COL_B3 -> the region table TBL_0407): the referenced table is added (for its labels);
      B  a grouping dimension ('by each customer') has evidence in a table DIRECTLY related to a selected table: that table is
         added, even when other, unrelated tables carry the word in their names.
    At most MAX_RELATIONSHIP_EXPANSION tables are added; only declared or discovered relationships are followed."""
    from core import sql_semantics_check
    stems = {_stem(w) for w in analysis.keywords if len(_stem(w)) >= 3}
    dims = {_stem(w) for words in sql_semantics_check.dimension_phrases(question) for w in words[-1:]}
    out, added = list(selected), 0
    edges = []
    for r in rels:
        a, ac, b, bc = r.get("child_table"), r.get("child_column"), r.get("parent_table"), r.get("parent_column")
        if a in schema.tables and b in schema.tables and a != b:
            edges.append((a, ac, b, bc))
    anchor_list = list(dict.fromkeys(selected[:4] + [t for t in (anchors or []) if t in selected]))  # + value-linked tables
    for t in anchor_list:
        for a, ac, b, bc in edges:
            if added >= MAX_RELATIONSHIP_EXPANSION:
                return out
            if a == t and b not in out:
                text = coltext.get((a, ac), "")
                words = {_stem(w) for w in re.findall(r"[a-z]+", text)}
                if stems & words:  # rule A
                    out.append(b)
                    added += 1
                    continue
            other = b if a == t else a if b == t else None
            if other and other not in out and dims:  # rule B
                linked = {x for e in edges for x in (e[0], e[2]) if t in (e[0], e[2])}
                for d in dims:
                    if any(bags.get(o, {}).get(d, 0) >= TABLE_LEVEL_EVIDENCE for o in out if o in linked):
                        continue  # a table that names this dimension is already joined to the anchor
                    if bags.get(other, {}).get(d, 0) >= DIMENSION_EVIDENCE:  # documentation or reading, not a bare FK column
                        out.append(other)
                        added += 1
                        break
    # rule C: the question asks for a money / quantity measure that no selected table holds; a table directly related to a
    # selected one that holds such a column is added (order lines with AMT_V2 next to the product found by value linking)
    from core import financial_checks
    words = set(re.findall(r"[a-z]+", (question or "").lower()))
    needs = []
    if words & MONEY_WORDS:
        needs.append(lambda t: any(financial_checks.is_money_column(c["name"]) for c in schema.tables.get(t, {}).get("columns", [])))
    if words & _EXPLICIT_QUANTITY_WORDS:  # "volume" / "items" usually mean a row count, not a quantity column
        needs.append(lambda t: any(set(lexicon.identifier_tokens(c["name"], drop_noise=False)) & _QUANTITY_TOKENS
                                   for c in schema.tables.get(t, {}).get("columns", [])))
    for need in needs:
        for t in anchor_list:
            if added >= MAX_RELATIONSHIP_EXPANSION or need(t):
                continue
            related = [a if b == t else b for a, _ac, b, _bc in edges if t in (a, b)]
            if any(r in out and need(r) for r in related):  # the measure is already next to this entity
                continue
            cands = [c for c in dict.fromkeys(related) if c not in out and need(c)]
            if cands:
                out.append(cands[0])
                added += 1
    return out


_COVER_GENERIC = {"total", "number", "many", "much", "average", "avg", "count", "sum", "amount", "value", "list", "show", "all",
                  "each", "per", "most", "top", "highest", "lowest", "different", "distinct", "unique", "record", "records", "data"}
TABLE_LEVEL_EVIDENCE = 0.6
# words that modify a question rather than name a thing (they never justify keeping a table)
_MODIFIER_WORDS = {"more", "less", "multiple", "several", "often", "most", "least", "monthly", "yearly", "daily", "weekly", "march",
                   "april", "january", "february", "june", "july", "august", "september", "october", "november", "december",
                   "difference", "distribution", "volume", "based", "after", "before", "through", "since", "until", "yet", "not",
                   "made", "placed", "sold", "came", "given", "happened", "marked", "raised", "signed", "collected", "installed",
                   "assessed", "scored", "loaned", "cancelled", "settled", "completed", "overdue", "unpaid", "paid", "international"}
PRUNE_KEEP_RATIO = 0.85
VALUE_LEVEL_EVIDENCE = 0.3  # a data value that names the concept (status 'UPHELD', type 'COMPANY')
# words about the database itself or about the request, never business terms of the data ("how many tables are in the database")
_META_WORDS = {"database", "databases", "table", "tables", "column", "columns", "field", "fields", "rows", "schema", "schemas",
               "structure", "information", "entries", "entry", "dataset", "results", "result", "highest", "lowest", "sort",
               "sorted", "order", "ordered", "include", "including", "specified", "recorded", "stored", "contain", "contains",
               "find", "identify", "calculate", "compare", "explain", "describe", "analyze", "analyse", "connected", "available"}


_QUANTITY_WORDS = {"quantity", "quantities", "sold", "units", "unit", "volume", "qty", "pieces", "items"}
_QUANTITY_TOKENS = {"qty", "quantity", "units", "unit", "pcs", "cnt", "count", "num", "volume", "vol"}


def _role_requirements(schema, question: str, analysis) -> list:
    """What kind of column the answer needs beyond named entities: a money measure ('revenue', 'spent'), a quantity ('sold',
    'units') or a date ('last year', 'monthly'). Each is a predicate over a table."""
    from core import financial_checks
    words = set(re.findall(r"[a-z]+", (question or "").lower()))
    reqs = []
    def has_qty(t):
        return any(set(lexicon.identifier_tokens(c["name"], drop_noise=False)) & _QUANTITY_TOKENS
                   for c in schema.tables.get(t, {}).get("columns", []))

    def money_event(t):  # a money measure recorded per event (with a date or a quantity), not a master table's list price
        cols = schema.tables.get(t, {}).get("columns", [])
        return any(financial_checks.is_money_column(c["name"]) for c in cols) and (_has_date(schema, t) or has_qty(t))
    if words & MONEY_WORDS:
        reqs.append(money_event)
    if words & _QUANTITY_WORDS:
        reqs.append(has_qty)
    if analysis.temporal or words & TEMPORAL_WORDS:
        reqs.append(lambda t: _has_date(schema, t))
    return reqs


def unexplained_entity_tables(store, user_id: int, connection_key: str, schema) -> list:
    """Visible entity / reference tables whose meaning the index could not establish (an uncertain or unclear reading). While such
    tables exist, a missing word for a thing the question asks about is not evidence that the database does not record that thing:
    one of those tables may hold it under an opaque name ('customers' in ac_hdr). Read-only."""
    index = store.get_index(user_id, connection_key)
    if not index:
        return []
    visible = set(schema.tables)
    return sorted(d["table_name"] for d in store.get_docs(user_id, index["id"], doc_type="table")
                  if d["table_name"] in visible and (d["payload"] or {}).get("kind") in ("entity", "lookup")
                  and ((d["payload"] or {}).get("uncertain") or str((d["payload"] or {}).get("meaning", "")).lower().startswith(("unclear", "possibly"))))


def term_evidence(store, user_id: int, connection_key: str, schema, question: str, words: list) -> dict:
    """{word: strongest evidence that a table name, reading, column, abbreviation or data value of this database names the word}
    for the given words (any length), from the same cached vocabularies retrieval uses. Read-only; used by core/answerability.py."""
    index = store.get_index(user_id, connection_key)
    if not index or not words:
        return {}
    bags = _bags(store, user_id, index, schema)
    analysis = analyze_heuristic(question)
    analysis.keywords = list(dict.fromkeys(words))
    abbr = _abbreviation_hits(schema, analysis, bags)
    # the words of the schema's own table and column names (the bags hold readings and may omit a plain name such as Salary)
    names = {_stem(p) for t, info in schema.tables.items()
             for ident in [t] + [c["name"] for c in info.get("columns", [])] for p in lexicon.split_words(ident) if p}
    out = {}
    for w in analysis.keywords:
        st = _stem(w)
        out[w] = max([1.0 if st in names else 0.0] + [b.get(st, 0.0) for b in bags.values()] +
                     [a.get(st, 0.0) for a in abbr.values()])
    return out


def _undefined_terms(analysis, bags: dict, abbr: dict) -> list:
    """Content words of the question that no table name, reading, column, abbreviation or data value of this database explains
    (e.g. 'exposure', 'settled'): candidate business terms whose meaning the database itself does not establish."""
    out = []
    for w in analysis.keywords:
        lw = w.lower()
        st = _stem(w)
        if (len(lw) < 4 or not lw.isalpha() or lw in _COVER_GENERIC or lw in _MODIFIER_WORDS or lw in TEMPORAL_WORDS
                or lw in MONEY_WORDS or lw in _QUANTITY_WORDS or lw in _META_WORDS):  # measure words are answered through column roles
            continue
        best = max([b.get(st, 0.0) for b in bags.values()] + [a.get(st, 0.0) for a in abbr.values()] + [0.0])
        if best < VALUE_LEVEL_EVIDENCE and lw not in out:
            out.append(lw)
    return out[:5]


def _prune_to_cover(selected: list, analysis, bags: dict, abbr: dict, totals: dict, keep_always: list,
                    requirements: list | None = None, fact_rank: dict | None = None, neighbours: set | None = None) -> list:
    """Precision stage: keep the smallest set of the selected tables that together explain every question concept, so tables that
    were pulled in by ranking or covers but explain nothing the others do not are dropped (join connectors are added afterwards
    from the relationship graph). A concept that some selected table carries in its name or reading (table-level evidence) must be
    covered by such a table ('customer' keeps the customer table, not any table with a cust_id column); column-level evidence
    covers a concept only when no table names it. The top-ranked table is always kept."""
    if len(selected) <= 1:
        return selected

    def ev(t, st):
        return max(bags.get(t, {}).get(st, 0.0), abbr.get(t, {}).get(st, 0.0))
    terms = {}
    unexplained: list = []
    for w in analysis.keywords:
        st = _stem(w)
        if len(st) < 3 or w.lower() in _COVER_GENERIC:
            continue
        best = max((ev(t, st) for t in selected), default=0.0)
        if best < VALUE_LEVEL_EVIDENCE:
            # a concept the selected tables do not explain but some other table does: retrieval may have missed something, so
            # nothing is pruned (recall first). A word no table explains (a modifier, a month, an undefined business term) is skipped.
            if any(ev(t, st) >= ABBREV_COLUMN_WEIGHT for t in bags if t not in selected):
                return selected
            if w.lower() not in _MODIFIER_WORDS and len(w) >= 4:
                unexplained.append(w)
            continue
        thr = TABLE_LEVEL_EVIDENCE if best >= TABLE_LEVEL_EVIDENCE else min(best, ABBREV_COLUMN_WEIGHT)
        terms[st] = {t for t in selected if ev(t, st) >= thr}
    if not terms:
        return selected
    keep = [selected[0]]
    covered = {st for st, holders in terms.items() if selected[0] in holders}
    while len(covered) < len(terms):
        def gain(t):
            return sum(ev(t, st) for st, holders in terms.items() if st not in covered and t in holders)
        rest = [t for t in selected if t not in keep]
        if not rest:
            break
        best = max(rest, key=lambda t: (gain(t), totals.get(t, 0.0)))
        if gain(best) <= 0:
            break
        keep.append(best)
        covered |= {st for st, holders in terms.items() if best in holders}
    for st in terms:  # ties: every table with the best evidence for a covered concept stays (no arbitrary choice)
        best = max(ev(t, st) for t in selected)
        if any(t in keep and ev(t, st) >= best for t in selected):
            keep += [t for t in selected if ev(t, st) >= best and t not in keep]
    if unexplained and neighbours:
        # a content word no identifier explains (an unknown abbreviation: fn = fine, lob = line of business): the tables the ranking
        # selected next to the kept ones may carry it, so selected direct neighbours of kept tables stay
        keep += [t for t in selected if t not in keep and any(frozenset((t, k)) in neighbours for k in keep)]
    for need in requirements or []:
        # The measure / date the answer needs must stay in the context, taken from the most fact-like holder: the table that
        # references the most other tables (order lines -> orders, products) rather than a master table with a list price.
        holders = [t for t in selected if need(t)]
        if holders:
            best = max(holders, key=lambda t: (fact_rank or {}).get(t, 0) * 10 + totals.get(t, 0.0))
            if best not in keep:
                keep.append(best)
    top = max((totals.get(t, 0.0) for t in selected), default=0.0)
    for t in selected:  # strong ranking evidence (lexical + meaning similarity) is kept even if no single concept needs it
        if top > 0 and totals.get(t, 0.0) >= PRUNE_KEEP_RATIO * top and t not in keep:
            keep.append(t)
    for t in keep_always:
        if t in selected and t not in keep:
            keep.append(t)
    return [t for t in selected if t in keep]


def build_context(store: VectorStore, user_id: int, connection_key: str, schema, question: str,
                  history: list | None = None, previous_sql: str = "", analyzer=None, overrides: dict | None = None,
                  value_hits: list | None = None) -> RetrievalResult:
    t_start = time.time()
    result = RetrievalResult()
    index = store.get_index(user_id, connection_key)
    if index is None or index["status"] != "ready":
        raise VectorStoreError("The semantic index is not ready.")
    idx = index["id"]
    try:
        provider = embeddings.provider_from_id(index["embedder_id"])
    except Exception:  # noqa: BLE001
        provider = None
        result.mode = "keyword-only"

    analysis = analyze_heuristic(question, history)
    follow_up = ""
    if len(analysis.keywords) <= 2 and history:
        follow_up = next((m["content"] for m in reversed(history) if m.get("role") == "user"), "")

    def run(an: QueryAnalysis):
        cand = _candidate_pass(store, user_id, index, provider, schema, an, follow_up, result)
        totals, best_cos, matched, n_docs = _score_tables(store, user_id, idx, schema, cand, index)
        return cand, totals, best_cos, matched, n_docs

    cand, totals, best_cos, matched, n_docs = run(analysis)

    abbr = _abbreviation_hits(schema, analysis, _bags(store, user_id, index, schema))
    abbr_lexical = any(w >= ABBREV_TABLE_WEIGHT for b in abbr.values() for w in b.values())

    def weak(c, tot, cos) -> bool:
        lexical = bool(c["kw"] or c["exact"]) or abbr_lexical
        top_cos = max(cos.values()) if cos else -1.0
        return (not tot) or (not lexical and top_cos < Config.RAG_MIN_SIMILARITY)

    if weak(cand, totals, best_cos) and analyzer is not None and Config.RAG_LLM_QUERY_EXPANSION:
        extra = analyzer(question, history or [])
        if extra:
            analysis.llm_used = True
            analysis.intent = extra.get("intent") or analysis.intent
            analysis.concepts = [lexicon.singularize(w) for c in extra.get("concepts", []) for w in lexicon.split_words(c)]
            analysis.expansions += [w for t in extra.get("search_terms", []) for w in lexicon.split_words(t)
                                    if w not in analysis.expansions]
            cand, totals, best_cos, matched, n_docs = run(analysis)

    bags = _bags(store, user_id, index, schema)
    affinity, covers = _semantic_affinity(bags, analysis)
    abbr = _abbreviation_hits(schema, analysis, bags)  # again: an LLM expansion above may have changed the keywords
    result.undefined_terms = _undefined_terms(analysis, bags, abbr)
    if abbr:
        n_t = max(1, len(bags))
        for t, stems in abbr.items():
            for st, wt in stems.items():
                if bags.get(t, {}).get(st, 0.0) >= wt:
                    continue  # the table's own vocabulary already says it
                df = sum(1 for b in abbr.values() if b.get(st, 0) >= wt)
                idf = max(0.15, __import__("math").log(1 + n_t / max(1, df)))
                affinity[t] = affinity.get(t, 0.0) + wt * idf
                if wt >= COVER_MIN_AFFINITY:
                    covers.setdefault(st, []).append((wt * idf, t))
        if not totals:
            totals = {t: 0.0 for t in abbr}
    if totals and max(affinity.values(), default=0) > 0:
        top_f, top_a = max(totals.values()) or 1.0, max(affinity.values())
        for t in set(totals) | {t for t, a in affinity.items() if a >= 0.5 * top_a}:
            totals[t] = (totals.get(t, 0.0) / top_f) + LEX_WEIGHT * affinity.get(t, 0.0) / top_a
    sem = _sentence_scores(store, user_id, index, question)
    if sem and totals:
        top_now = max(totals.values())
        aff_top = max(affinity.values(), default=0.0)
        for t, z in sem.items():
            # reranks tables that already have solid lexical evidence; meaning similarity alone never promotes a table
            if t in totals and (z < 0 or affinity.get(t, 0) >= SENTENCE_MIN_AFFINITY * aff_top):
                totals[t] = totals[t] + SENTENCE_WEIGHT * top_now * z
        result.notes = (getattr(result, "notes", None) or []) + ["meaning-based ranking (sentence model) combined with lexical evidence"]
    result.analysis = analysis.as_dict()
    result.docs_considered = n_docs
    ranked = sorted(totals, key=lambda t: -totals[t])
    result.scores = {t: round(totals[t], 5) for t in ranked[:12]}
    _all_tables = _index_docs(store, user_id, index, "tables")
    table_payloads = {t: _all_tables[t] for t in ranked[:6] if t in _all_tables}

    data_first = False
    names_mute = Config.DATA_FIRST_RETRIEVAL and names_uninformative(schema)
    if names_mute and weak(cand, totals, best_cos):
        # names carry no evidence here: the absence of name matches is not evidence of absence; every table stays a candidate,
        # ranked by whatever evidence exists (meaning similarity of the data-derived descriptions, lexical hits)
        for t in schema.tables:
            totals.setdefault(t, 1e-6)
        ranked = sorted(totals, key=lambda t: -totals[t])
        data_first = True
        result.notes = (getattr(result, "notes", None) or []) + ["names carry no evidence: data-first candidate set"]
    if not data_first and weak(cand, totals, best_cos):
        result.insufficient = True
        result.reason = "no_evidence"
        terms = ", ".join(analysis.keywords[:6]) or question
        closest = _closest_text(ranked, table_payloads)
        result.clarification = (
            f"I couldn't find anything in this database that clearly matches \"{terms}\"."
            + (f" The closest objects I found are: {closest}." if closest else "")
            + " Could you tell me which table or column holds this information, or rephrase using terms from your data?")
        result.timings_ms["total"] = round((time.time() - t_start) * 1000, 1)
        return result

    forced = _prev_sql_tables(previous_sql, schema)
    for h in (value_hits or []):  # tables that hold a value the question names (core/rag/value_linking.py)
        if h.get("table") in schema.tables and h["table"] not in forced and len({x["table"] for x in value_hits}) <= 6:
            forced.append(h["table"])
    top_score = totals[ranked[0]]
    top_aff = max(affinity.values(), default=0.0)
    pool = [t for t in ranked if totals[t] >= SELECTION_RATIO * top_score]
    if top_aff > 0:
        pool = [t for t in pool if affinity.get(t, 0) >= 0.2 * top_aff or totals[t] >= 0.85 * top_score] or pool[:1]
    selected = pool[:Config.RAG_MAX_TABLES]
    if names_mute and len(schema.tables) <= Config.RAG_SMALL_SCHEMA_TABLES:
        # names carry no evidence and the schema is small: every table is shown with its data description and the model
        # chooses by the data; a larger schema is ranked by the meaning of its data descriptions instead
        selected = list(dict.fromkeys(selected + ranked + list(schema.tables)))
    for st, hits in covers.items():
        hits.sort(reverse=True)
        if hits and not any(t in selected for _s, t in hits[:2]) and hits[0][1] in totals:
            selected.append(hits[0][1])
    selected = _column_cover(bags, analysis, selected, totals, graph_ready=None, abbr=abbr)
    selected = _acronym_cover(bags, question, selected, totals)
    selected = _abbreviation_cover(schema, analysis, selected, bags, totals)
    for t in forced:
        if t not in selected:
            selected.append(t)
    table_docs = _index_docs(store, user_id, index, "tables")
    meanings = {t: (p.get("meaning") or "").lower() for t, p in table_docs.items()}
    for t in list(selected):
        same = [o for o in ranked if o not in selected and meanings.get(o) and meanings.get(o) == meanings.get(t)
                and not meanings[o].startswith(("possibly", "unclear")) and affinity.get(o, 0) >= 0.9 * affinity.get(t, 0) > 0]
        for o in same[:2]:
            selected.append(o)
    try:
        # only join paths are followed: a hypothesis (weak or ambiguous inference) does not pull a table into the context
        rel_list = [r for r in _index_docs(store, user_id, index, "inferred")
                    if is_join_path(r) or not getattr(Config, "JOIN_PATHS_STRONG_ONLY", True)]
        for t, info in schema.tables.items():
            rel_list += [{"kind": "verified", "child_table": t, "child_column": fk["column"], "parent_table": fk["ref_table"],
                          "parent_column": fk["ref_column"]} for fk in info.get("foreign_keys", [])]
        selected = _relationship_expansion(selected, analysis, question, bags, schema, rel_list,
                                           _index_docs(store, user_id, index, "coltext"),
                                           anchors=[h["table"] for h in (value_hits or []) if h.get("table") in schema.tables])
    except Exception as exc:  # noqa: BLE001 - expansion is an optional signal
        log.info("Relationship expansion skipped: %s", type(exc).__name__)
    if Config.RAG_PRUNE_TO_COVER:
        selected, variants_dropped = _drop_variants(selected, question)
        refs: dict = {}
        pairs: set = set()
        for t, info in schema.tables.items():
            refs[t] = len({fk["ref_table"] for fk in info.get("foreign_keys", [])})
            pairs |= {frozenset((t, fk["ref_table"])) for fk in info.get("foreign_keys", [])}
        for r in _index_docs(store, user_id, index, "inferred"):
            if r.get("child_table") in refs and r.get("parent_table") != r.get("child_table"):
                refs[r["child_table"]] += 1
                pairs.add(frozenset((r["child_table"], r["parent_table"])))
        selected = _prune_to_cover(selected, analysis, bags, abbr, totals, forced, _role_requirements(schema, question, analysis),
                                   fact_rank=refs, neighbours=pairs)
        if variants_dropped:
            result.notes = (getattr(result, "notes", None) or []) + [
                "left out archive/staging copies (ask about them explicitly to include them): " + ", ".join(sorted(variants_dropped))]

    inferred = list(_index_docs(store, user_id, index, "inferred"))
    if overrides:
        rejected = overrides.get("reject") or set()
        inferred = [r for r in inferred if (r["child_table"], r["child_column"], r["parent_table"], r["parent_column"]) not in rejected]
        inferred += overrides.get("confirm") or []
    graph = Graph(schema, inferred)
    connectors: list[str] = []
    path_edges: list[tuple[str, str, dict]] = []
    tree = [selected[0]]
    pending = list(selected[1:])
    while pending:
        best = None
        for t in pending:
            for src in tree:
                found = graph.shortest_path(src, t)
                if found and (best is None or found[0] < best[0]):
                    best = (found[0], src, t, found[1])
        if best is None:
            tree.append(pending.pop(0))
            continue
        _cost, src, t, steps = best
        pending.remove(t)
        prev = src
        for nxt, rel in steps:
            path_edges.append((prev, nxt, rel))
            if nxt not in selected and nxt not in connectors and len(connectors) < MAX_CONNECTORS:
                connectors.append(nxt)
            if nxt not in tree:
                tree.append(nxt)
            prev = nxt
    for w in analysis.keywords:
        st = _stem(w)
        if len(st) < 4:
            continue
        for t in list(selected):
            for nxt, _w, rel in graph.edges.get(t, []):
                if rel.get("child_table") != t or nxt in selected or nxt in connectors or len(connectors) >= MAX_CONNECTORS + 2:
                    continue
                col_words = {_stem(x) for x in lexicon.expand_identifier(rel.get("child_column", ""))}
                raw = lexicon.identifier_tokens(rel.get("child_column", ""))
                from core.rag import abbrev as _ab
                if st in col_words or any(len(x) >= 3 and _ab.ortho(x, lexicon.singularize(w)) >= 0.75 for x in raw):
                    connectors.append(nxt)
                    path_edges.append((t, nxt, rel))
    lookups: list[str] = []
    for t in selected[:2]:
        for nxt, _w, rel in graph.edges.get(t, []):
            info = table_docs.get(nxt, {})
            if (nxt not in selected and nxt not in connectors and nxt not in lookups and len(lookups) < MAX_LOOKUPS and nxt in schema.tables
                    and (info.get("row_count") if info.get("row_count") is not None else 10 ** 9) <= LOOKUP_MAX_ROWS
                    and (len(info.get("columns", schema.tables[nxt].get("columns", []))) <= LOOKUP_MAX_COLS or _is_label_table(schema, nxt))
                    and rel.get("confidence", 0) >= 0.5 and not rel.get("condition")
                    and rel.get("parent_table") == nxt and (not schema.tables[nxt].get("primary_key")
                         or rel.get("parent_column") in schema.tables[nxt]["primary_key"])):
                lookups.append(nxt)
                path_edges.append((t, nxt, rel))
    connectors = connectors + lookups
    if TEMPORAL_WORDS & set(analysis.keywords) | TEMPORAL_WORDS & set(lexicon.split_words(question)):
        present = selected + connectors
        if not any(_has_date(schema, t) for t in present):
            options = []
            for t in present:
                for nxt, w, rel in graph.edges.get(t, []):
                    if nxt not in present and _has_date(schema, nxt):
                        options.append((w - 0.5 * totals.get(nxt, 0.0), nxt, t, rel))
            if options:
                options.sort()
                _w, nxt, frm, rel = options[0]
                connectors.append(nxt)
                path_edges.append((frm, nxt, rel))
                result.notes = (getattr(result, "notes", None) or []) + [f"added {nxt} for the date needed by the time grouping"]
    if MONEY_WORDS & set(lexicon.split_words(question)):
        present = selected + connectors
        money = _index_docs(store, user_id, index, "money")
        if money and not any(t in money for t in present):
            options = [(w - 0.5 * totals.get(nxt, 0.0), nxt, t, rel) for t in present for nxt, w, rel in graph.edges.get(t, [])
                       if nxt not in present and nxt in money]
            if options:
                options.sort()
                _w, nxt, frm, rel = options[0]
                connectors.append(nxt)
                path_edges.append((frm, nxt, rel))
    all_tables = selected + [c for c in connectors if c not in selected]
    result.tables = selected
    result.connectors = connectors

    ambiguity_notes = _ambiguity_notes(selected, totals, graph)

    docs = store.get_docs_for_tables(user_id, idx, all_tables,
                                     ["table", "column", "value_profile", "user_definition", "relationship", "audit_reference"])
    col_rel = _column_relevance(store, user_id, idx, cand.get("qv"), all_tables)
    result.context, used_inferred, shown, rel_keys = _render(
        schema, all_tables, selected, docs, matched, path_edges, ambiguity_notes, Config.RAG_CONTEXT_MAX_CHARS, graph, selected[2:] + list(lookups),
        value_words=_question_value_words(question), column_relevance=col_rel)
    result.focus_args = {"schema": schema, "all_tables": all_tables, "selected": selected, "docs": docs, "matched": matched,
                         "path_edges": path_edges, "graph": graph, "question": question, "column_relevance": col_rel,
                         "value_hits": value_hits}
    result.inferred_relationships_used = used_inferred
    result.columns_included = shown
    result.relationships_included = rel_keys
    if value_hits:
        from core.rag import value_linking
        note = value_linking.context_note([h for h in value_hits if h.get("table") in schema.tables])
        if note:
            result.context = (result.context + "\n\n" + note) if result.context else note
        linked = {w.lower() for h in value_hits for w in re.findall(r"[A-Za-z]+", str(h.get("value") or ""))}
        result.undefined_terms = [t for t in result.undefined_terms if t not in linked]
    result.timings_ms["total"] = round((time.time() - t_start) * 1000, 1)
    return result


def _ambiguity_notes(selected: list, totals: dict, graph) -> list:
    """Notes for pairs of selected tables with similar names and comparable scores. A table that a cover rule added to the
    selection has no retrieval score: it counts as 0 (DEV1, 2026-11-28: indexing a fresh index crashed here with KeyError)."""
    notes = []
    for i, a in enumerate(selected):
        for b in selected[i + 1:]:
            ta, tb = _name_tokens(a), _name_tokens(b)
            if frozenset((a, b)) in graph.rel_by_pair or not ta or not tb:
                continue
            similar = ta <= tb or tb <= ta or len(ta & tb) / len(ta | tb) >= 0.6
            if similar and totals.get(b, 0.0) >= 0.5 * totals.get(a, 0.0):
                notes.append(f"'{a}' and '{b}' look similar; choose the one that matches the question, "
                             "or ask for clarification if the choice changes the answer.")
    return notes


def refocus(result: RetrievalResult, keep) -> RetrievalResult | None:
    """OPT-4: the same retrieval rendered for a subset of its tables (the ones a schema-linking step chose), so those tables get their
    full columns and stored values within the same budget. Tables that join two kept tables (a bridge on a listed path) and small
    lookups next to a kept table stay. Rendering uses the documents already fetched for this request (the same protected store and
    visible schema), so nothing outside the original context can appear. None when the subset is empty or unchanged."""
    a = result.focus_args or {}
    if not a:
        return None
    names = {str(t).lower(): t for t in a["all_tables"]}
    chosen = [names[k] for k in dict.fromkeys(str(x).lower() for x in keep or []) if k in names]
    if not chosen or len(chosen) >= len(a["all_tables"]):
        return None
    final = list(chosen)
    adj: dict = {}
    for x, y, _rel in a["path_edges"]:
        adj.setdefault(x, set()).add(y)
        adj.setdefault(y, set()).add(x)
    for pair in getattr(a["graph"], "rel_by_pair", {}) or {}:
        x, y = tuple(pair) if len(pair) == 2 else (next(iter(pair)),) * 2
        adj.setdefault(x, set()).add(y)
        adj.setdefault(y, set()).add(x)
    words = _question_value_words(a["question"])
    named: set = set()
    for d in a["docs"]:
        # a retrieved table that stores a value the question names ('annual fees' -> DSC_TXT = ANNUAL FEE) holds that filter
        if d["doc_type"] == "value_profile" and _is_code_list(d["payload"].get("top_values")) \
                and _values_named(d["payload"].get("top_values"), words):
            named.add(d["table_name"])
    for t in a["all_tables"]:
        if t in final:
            continue
        near = adj.get(t, set()) & set(chosen)
        if len(near) >= 2 or (near and t in result.connectors and _is_label_table(a["schema"], t)) or (near and t in named):
            final.append(t)
    final = [t for t in a["all_tables"] if t in final]
    edges = [e for e in a["path_edges"] if e[0] in final and e[1] in final]
    selected = [t for t in a["selected"] if t in final] or final[:1]
    docs = [d for d in a["docs"] if d["table_name"] in final]
    out = RetrievalResult(tables=[t for t in result.tables if t in final] or selected,
                          connectors=[t for t in result.connectors if t in final], mode=result.mode, analysis=result.analysis,
                          scores=result.scores, docs_considered=result.docs_considered, undefined_terms=result.undefined_terms)
    out.context, out.inferred_relationships_used, out.columns_included, out.relationships_included = _render(
        a["schema"], final, selected, docs, a["matched"], edges, [], Config.RAG_CONTEXT_MAX_CHARS, a["graph"], [],
        value_words=_question_value_words(a["question"]), column_relevance=a["column_relevance"])
    if a.get("value_hits"):
        from core.rag import value_linking
        note = value_linking.context_note([h for h in a["value_hits"] if h.get("table") in final])
        if note:
            out.context = out.context + "\n\n" + note
    return out


def join_condition(rel: dict) -> str:
    """The full join condition of a relationship: every column pair of a composite reference, and the discriminator of a
    conditional (polymorphic) one - joining a composite reference on its first column alone multiplies rows."""
    ct, pt = rel["child_table"], rel["parent_table"]
    pairs = [(rel["child_column"], rel["parent_column"])] + [tuple(x) for x in rel.get("extra_pairs") or [] if len(x) == 2 and x[1]]
    base = " AND ".join(f"{ct}.{a} = {pt}.{b}" for a, b in pairs)
    cond = rel.get("condition")
    if cond and cond.get("column"):
        base += f" (only rows with {ct}.{cond['column']} IN ({', '.join(repr(str(v)) for v in cond.get('values') or [])}))"
    return base


def _rel_text(rel: dict) -> str:
    base = join_condition(rel)
    if rel["kind"] == "verified":
        return f"VERIFIED foreign key: {base}"
    if getattr(Config, "JOIN_PATHS_STRONG_ONLY", True) and not rel.get("ambiguous") and not is_join_path(rel):
        if getattr(Config, "RAG_COMPACT_CONTEXT", False):
            return f"HYPOTHESIS (not established - do not join on it unless the user confirms it): {base}"
        return (f"HYPOTHESIS (not an established relationship - do not join on it unless the user confirms it; if the question needs "
                f"it, say that the link between these tables is not established): {base}")
    cls = rel.get("engine_class")
    if cls in ("confirmed", "probable"):
        # discovery engine record (DISCOVERY_ENGINE): its class and the independent evidence behind it
        src = [s for s in ((rel.get("engine_evidence") or {}).get("sources") or []) if s != "containment"]
        how = (f"CONFIRMED by data evidence ({', '.join(src)})" if cls == "confirmed" and src else
               "PROBABLE: value overlap only, not confirmed - check that this join is the intended one")
        return f"INFERRED (not a declared foreign key; {how}): {base}"
    if getattr(Config, "RAG_COMPACT_CONTEXT", False):
        return f"INFERRED (not a declared foreign key, {rel.get('confidence')}): {base}"
    return (f"INFERRED (not a declared foreign key; confidence {rel.get('confidence')}, "
            f"{round(rel.get('containment', 0) * 100)}% value overlap): {base}")


_DEF_FAMILY = (("date", r"\b(date|day|time|timestamp|when|month|year)\b"),
               ("measure", r"\b(amount|price|cost|revenue|salary|total|sum|fee|value|balance|quantity|qty|count|number of)\b"),
               ("key", r"\b(identifier|id|key|reference to|code)\b"),
               ("flag", r"\b(flag|yes/no|boolean|true/false|whether)\b"))
_ROLE_FAMILY = {"date": "date", "datetime": "date", "monetary_amount": "measure", "quantity": "measure", "measure": "measure",
                "count": "measure", "percentage": "measure", "identifier": "key", "foreign_key": "key", "code": "key", "flag": "flag"}


def definition_conflict(definition, column_payload) -> str:
    """'' unless a documented column meaning and the column's data disagree on what KIND of value it holds (a definition saying
    'date of payment' for a column whose values are amounts). Both are kept; the conflict is shown so neither is trusted blindly.
    Only data roles from the data (source 'data', confidence >= 0.75) count; a heuristic reading is not evidence against documentation."""
    if not definition or not column_payload or column_payload.get("source") != "data":
        return ""
    if float(column_payload.get("confidence") or 0) < 0.75:
        return ""
    data_family = _ROLE_FAMILY.get(column_payload.get("role"))
    if not data_family:
        return ""
    text = str(definition).lower()
    said = [f for f, rx in _DEF_FAMILY if re.search(rx, text)]
    if not said or data_family in said:
        return ""
    return (f"the documentation describes a {said[0]} value, but the column's data shows {column_payload.get('meaning') or column_payload.get('role')}"
            "; verify which is right before relying on it")


def names_uninformative(schema) -> bool:
    """True when most column names carry no recognisable word (random / internal codes): name matching is then no evidence."""
    return names_mute_for(tuple(sorted((t, c["name"]) for t, info in schema.tables.items() for c in info.get("columns", []))))


def names_mute_for(names: tuple) -> bool:
    """names_uninformative on (table, column) name pairs."""
    hit = _NAMES_MUTE_CACHE.get(names)
    if hit is not None:
        return hit
    known = sum(any(t in lexicon.ABBREVIATIONS or lexicon.is_english(t)
                    for t in lexicon.identifier_tokens(c) if t and not t.isdigit()) for _t, c in names)
    out = bool(names) and known < 0.5 * len(names)
    if len(_NAMES_MUTE_CACHE) > 64:
        _NAMES_MUTE_CACHE.clear()
    _NAMES_MUTE_CACHE[names] = out
    return out


_NAMES_MUTE_CACHE: dict = {}


def _render(schema, tables: list[str], selected: list[str], docs: list[dict], matched: dict, path_edges: list,
            ambiguity_notes: list, budget: int, graph: Graph, droppable: list | None = None,
            value_words: set | None = None, column_relevance: dict | None = None) -> tuple[str, list, dict, list]:
    value_words = value_words or set()
    column_relevance = column_relevance or {}
    by_table: dict[str, dict] = {t: {"table": None, "columns": {}, "values": {}, "defs": []} for t in tables}
    for d in docs:
        t = d["table_name"]
        if t not in by_table:
            continue
        if d["doc_type"] == "table":
            by_table[t]["table"] = d["payload"]
        elif d["doc_type"] == "column":
            by_table[t]["columns"][d["column_name"]] = d["payload"]
        elif d["doc_type"] == "value_profile":
            by_table[t]["values"][d["column_name"]] = d["payload"]
        elif d["doc_type"] == "user_definition":
            by_table[t]["defs"].append(d["payload"])

    def choose_columns(t: str, limit: int) -> list[dict]:
        cols = schema.tables[t]["columns"]
        if len(cols) <= limit:
            return cols
        fk_cols = {fk["column"] for fk in schema.tables[t].get("foreign_keys", [])}
        keep = [c for c in cols if c["primary_key"] or c["name"] in fk_cols or c["name"] in matched.get(t, set())]
        referenced = {r["parent_column"] for (_a, _b, r) in path_edges if r["parent_table"] == t}
        keep += [c for c in cols if c["name"] in referenced and c not in keep]
        # a coded column whose stored values the question names (AC_TYP = SAV <- 'savings') outranks audit columns (RC-5)
        keep += [c for c in cols if c not in keep and value_words and _is_code_list(by_table[t]["values"].get(c["name"], {}).get("top_values"))
                 and _values_named(by_table[t]["values"][c["name"]]["top_values"], value_words)]
        rest = [c for c in cols if c not in keep]
        # RC-7: the role order alone put status, category and flag columns last, yet those are the columns questions filter on
        # (gender code for 'female', document type for 'passport', an Islamic flag, a lock flag): on wide tables they were the
        # ones cut. Closeness to the question now ranks first; the role order only breaks near-ties.
        rel = column_relevance.get(t, {})
        prio = lambda c: documents_priority(by_table[t]["columns"].get(c["name"], {}).get("role", "unknown"))  # noqa: E731
        rest.sort(key=lambda c: (-(rel.get(c["name"], -1.0) - COLUMN_ROLE_TIEBREAK * prio(c)), prio(c)) if rel else prio(c))
        return [c for c in cols if c in keep or c in rest[:max(0, limit - len(keep))]]

    shown_columns: dict[str, list] = {}

    def render_table(t: str, limit: int, with_values: bool, with_ranges: bool = True) -> str:
        info = schema.tables[t]
        tp = by_table[t]["table"] or {}
        label = ""
        if tp:
            src = "verified" if tp.get("source") == "verified" else (
                "uncertain" if tp.get("uncertain") else f"inferred {tp.get('confidence')}")
            label = f" -- {security.neutralise_text(documents._searchable_meaning(tp), 200)} ({src})" + (f"; ~{tp['row_count']} rows" if tp.get("row_count") is not None else "")
            ref_as = _referenced_as(graph, t, info) if getattr(Config, "RAG_REFERENCED_AS", False) else None
            if ref_as:
                # E8: how the rest of the database names this table (12 tables call CM_CRACCT's key CR_ACCT_ID) is evidence of
                # what it is, independent of the model's reading
                label += f"; other tables refer to it as {ref_as[0]} ({ref_as[1]} tables)"
        fks = {fk["column"]: fk for fk in info.get("foreign_keys", [])}
        lines = [f"{'VIEW' if info['kind'] == 'view' else 'TABLE'} {t}{label}"]
        for rl in _data_rule_lines(tp.get("data_rules")):
            lines.append(f"  -- {rl}")
        shown = choose_columns(t, limit)
        shown_columns[t] = [c["name"] for c in shown]
        for c in shown:
            cp = by_table[t]["columns"].get(c["name"], {})
            compact = getattr(Config, "RAG_COMPACT_CONTEXT", False)
            bits = f"  {c['name']} {_short_type(c['type']) if compact else c['type']}" + (" PRIMARY KEY" if c["primary_key"] else "")
            if c["name"] in fks:
                bits += f" [FK -> {fks[c['name']]['ref_table']}.{fks[c['name']]['ref_column']}, verified]"
            note = []
            if cp.get("meaning"):
                # readings can quote data values (data-derived categories): neutralised like the values themselves
                meaning = security.neutralise_text(cp["meaning"], 200)
                if cp.get("source") == "verified":
                    note.append(f"{meaning} (verified)")
                elif cp.get("uncertain"):
                    note.append(f"unclear meaning; guess: {meaning}")
                elif compact:
                    note.append(meaning)          # OPT-1: a per-column confidence number costs ~15 characters and no decision uses it
                else:
                    note.append(f"{meaning} (inferred {cp.get('confidence')})")
            keyish = c["primary_key"] or c["name"] in fks or cp.get("role") in ("identifier", "foreign_key")
            if cp.get("range") and with_ranges and not (compact and keyish):
                # OPT-1: the range of a surrogate key (5000001..5004512) answers no question; dates and measures keep theirs
                note.append(f"range {_num(cp['range'][0])}..{_num(cp['range'][1])}" if compact else f"range {cp['range'][0]}..{cp['range'][1]}")
            if cp.get("sensitive"):
                note.append("sensitive")
            if with_values and c["name"] in by_table[t]["values"]:
                vals = by_table[t]["values"][c["name"]]["top_values"]
                # OPT-1: in the compact form every shown status / type / flag column keeps its short code list at level 1: the codes
                # ARE what a filter must use (ACCT_STS = CHGOFF for 'charged off', CNTC_TYP = EML for 'email'); without them the
                # model guessed a code ('C') or filtered another table's status column
                code_level = _is_code_list(vals) and (compact and not keyish or c["name"] in matched.get(t, set())
                                                      or _values_named(vals, value_words))
                if with_values >= 2 or code_level:
                    vm = by_table[t]["values"][c["name"]].get("meanings") or {}   # OPT-5: the model's reading of each code
                    if getattr(Config, "CODE_GLOSSARY_SHOW", "matched") == "matched":
                        # E5b: a reading is shown only for a code whose reading the question names ("declined" -> DCL): shown on
                        # every coded column the readings became distractors (CRD_STS 'F (Frozen)' beside ACCT_STS 'FRZN') and a
                        # wrong reading misled ('CD (Cash Deposit)' for a cash dispenser)
                        vm = {k: m for k, m in vm.items() if _gloss_named(m, value_words)}
                    note.append("values: " + ", ".join(security.neutralise_text(v[0], 40)
                                                       + (f" ({security.neutralise_text(vm[str(v[0])], 30)})" if str(v[0]) in vm else "")
                                                       for v in vals[:12 if _is_code_list(vals) else 8]))
            lines.append(bits + (" -- " + "; ".join(note) if note else ""))
        if len(shown) < len(info["columns"]):
            lines.append(f"  ({len(info['columns']) - len(shown)} more columns not shown)")
        return "\n".join(lines)

    verified_keys = {(t, fk["column"], fk["ref_table"], fk["ref_column"])
                     for t in tables for fk in schema.tables[t].get("foreign_keys", [])}
    # RC-5 (banking_cards_benchmark full run, 2026-11-22): the values of coded columns were the FIRST thing dropped when the context
    # ran over budget, so on wide enterprise tables (20-33 columns) no question ever saw VRF_SRC = PAYSLIP/SSC/LETTER, AC_TYP =
    # CUR/SAV/SAL, and the model guessed codes or asked for a clarification. Degradation order now: all values -> the code lists the
    # question names (a value or the column matches a question word) -> fewer columns (lowest-priority first, those lists kept) ->
    # no values -> no ranges.
    limit, with_values, with_ranges = FULL_COLUMNS_THRESHOLD, 2, True
    # RC-7b: every table used to be trimmed to the same width, so the best-ranked tables (where the question's filter and measure
    # columns live) lost columns as early as a connector or a low-ranked candidate. The lower-ranked tables now give up their
    # columns first; the best-ranked CORE_CONTEXT_TABLES are trimmed only once the others are down to the floor.
    core = set(selected[:CORE_CONTEXT_TABLES])
    side_limit = limit
    while True:
        side_limit = min(side_limit, limit)
        blocks = [render_table(t, limit if t in core else side_limit, with_values, with_ranges) for t in tables]
        rel_lines, used_inferred, seen = [], [], set()
        for a, b, rel in path_edges:
            key = (rel["child_table"], rel["child_column"], rel["parent_table"], rel["parent_column"])
            if key in seen:
                continue
            seen.add(key)
            rel_lines.append("- " + _rel_text(rel))
            if rel["kind"] == "inferred":
                used_inferred.append(rel)
        for t in selected:
            for fk in schema.tables[t].get("foreign_keys", []):
                if fk["ref_table"] in tables:
                    key = (t, fk["column"], fk["ref_table"], fk["ref_column"])
                    if key not in seen:
                        seen.add(key)
                        rel_lines.append("- " + _rel_text({"kind": "verified", "child_table": t, "child_column": fk["column"],
                                                           "parent_table": fk["ref_table"],
                                                           "parent_column": fk["ref_column"]}))
        for pair, rel in graph.rel_by_pair.items():
            if rel["kind"] == "inferred" and all(x in tables for x in pair):
                key = (rel["child_table"], rel["child_column"], rel["parent_table"], rel["parent_column"])
                if key not in seen:
                    seen.add(key)
                    rel_lines.append("- " + _rel_text(rel))
                    used_inferred.append(rel)
        for rel in graph.hypotheses:
            # a self-reference (wrk.sup_tid -> wrk.tid: who reports to whom) is listed too: without it a reporting-line question
            # cannot be answered, and the model never learns the column exists
            if rel["child_table"] in tables and rel["parent_table"] in tables:
                key = (rel["child_table"], rel["child_column"], rel["parent_table"], rel["parent_column"])
                if key not in seen and frozenset((rel["child_table"], rel["parent_table"])) not in graph.rel_by_pair:
                    seen.add(key)
                    rel_lines.append("- " + _rel_text(rel))
        defs = []
        for t in tables:
            for d in by_table[t]["defs"]:
                col = str(d.get("object") or "").split(".", 1)[-1] if "." in str(d.get("object") or "") else None
                clash = definition_conflict(d.get("definition"), by_table[t]["columns"].get(col) if col else None)
                defs.append(f"- {d['object']}: {d['definition']}" + (f" [CONFLICT: {clash}]" if clash else ""))
        parts = ["## Tables and columns", "\n\n".join(blocks)]
        if rel_lines:
            parts += ["## Relationships between these tables", "\n".join(rel_lines)]
        elif len(tables) > 1:
            parts += ["## Relationships between these tables",
                      "- No declared or inferred relationship connects these tables; do not assume a join."]
        if defs:
            parts += ["## User-confirmed definitions (authoritative)", "\n".join(defs)]
        notes = []
        if used_inferred:
            notes.append("Inferred relationships are unverified hypotheses; prefer verified joins.")
        notes.extend(graph_notes(selected, path_edges))
        notes.extend(ambiguity_notes)
        if notes:
            parts += ["## Notes", "\n".join("- " + n for n in notes)]
        text = "\n".join(parts)
        floor = limit <= 8 and not with_values and not with_ranges
        if floor and len(text) > budget and droppable:
            gone = droppable.pop()
            if gone in tables:
                tables = [t for t in tables if t != gone]
                selected = [t for t in selected if t != gone]
                path_edges = [e for e in path_edges if gone not in (e[0], e[1])]
                continue
        if len(text) <= budget or floor:
            return text, used_inferred, shown_columns, [list(k) + [("verified" if k in verified_keys else "inferred")]
                                                        for k in seen]
        if with_values == 2:
            with_values = 1
        elif with_values and side_limit > 8 and len(core) < len(tables):
            side_limit = max(8, side_limit - 8)
        elif with_values and limit > 8:
            limit = max(8, limit - 8)
        elif with_values:
            with_values = 0
        elif limit > 8:
            limit = max(8, limit - 8)
        else:
            with_ranges = False


_TYPE_WORDS = (("timestamp", "timestamp"), ("datetime", "timestamp"), ("date", "date"), ("time", "time"), ("bool", "bool"),
               ("int", "int"), ("serial", "int"), ("dec", "num"), ("num", "num"), ("real", "num"), ("float", "num"),
               ("double", "num"), ("money", "num"), ("char", "text"), ("text", "text"), ("clob", "text"), ("string", "text"),
               ("blob", "blob"), ("json", "json"), ("uuid", "uuid"))


def _num(v):
    """5000001.0 -> 5000001; dates and text unchanged."""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def _short_type(type_name) -> str:
    """OPT-1: 'NUMERIC(15, 3)' -> 'num', 'VARCHAR(6)' -> 'text', 'TIMESTAMP' -> 'timestamp' (the storage class is what the SQL needs;
    a length is not). An integer column whose reading says it is a date stays 'int', which is how an encoded date is recognised."""
    t = str(type_name or "").lower()
    for key, short in _TYPE_WORDS:
        if key in t:
            return short
    return t.split("(")[0] or "?"


def _referenced_as(graph, table: str, info: dict):
    """(column name, number of tables) for the name most referencing tables use for this table's key, when at least two tables use
    it and it is not simply the table's own key name; else None."""
    from collections import Counter
    users: dict = {}
    for nxt, _w, rel in graph.edges.get(table, []):
        if rel.get("parent_table") == table and rel.get("child_table") != table:
            users.setdefault(str(rel.get("child_column")).upper(), set()).add(rel.get("child_table"))
    if not users:
        return None
    name, tabs = max(users.items(), key=lambda kv: (len(kv[1]), kv[0]))
    own = {str(c).upper() for c in info.get("primary_key", [])}
    if len(tabs) < 2 or name in own:
        return None
    return name, len(tabs)


def _is_code_list(top_values) -> bool:
    """A short list of short codes (PAYSLIP / SSC / LETTER, CUR / SAV / SAL, M / F): the values ARE the column's vocabulary."""
    vals = [str(v[0]) for v in (top_values or []) if v and v[0] is not None]
    return 1 <= len(vals) <= 12 and all(len(v) <= 24 for v in vals)


def _question_value_words(question: str) -> set:
    return {lexicon.singularize(w.lower()) for w in re.findall(r"[A-Za-z]{3,}", question or "")} - {
        "how", "many", "what", "which", "the", "and", "for", "with", "are", "was", "were", "has", "have", "each", "all", "per",
        "show", "give", "total", "number", "average", "count", "list"}


def _gloss_named(meaning, words: set) -> bool:
    """E5b: the question names this code's reading ('declined' -> 'Declined', 'charged off' -> 'Charge-off')."""
    toks = {lexicon.singularize(w) for w in re.findall(r"[a-z]{3,}", str(meaning or "").lower())}
    toks -= {"the", "and", "for", "with", "not", "card", "account", "type", "status", "code"}
    return bool(toks) and any(any(t == w or (len(t) >= 5 and len(w) >= 5 and t[:5] == w[:5]) for w in words) for t in toks)


def _values_named(top_values, words: set) -> bool:
    """A stored code the question names: PAYSLIP <- 'payslip', SAV <- 'savings', MOB <- 'mobile'."""
    from core.rag import abbrev
    for v in top_values or []:
        for tok in re.findall(r"[a-z]{3,}", str(v[0] if v else "").lower()):
            for w in words:
                if tok == w or (len(tok) >= 3 and w.startswith(tok)) or (len(w) > len(tok) and abbrev.ortho(tok, w) >= 0.75):
                    return True
    return False


def graph_notes(selected: list[str], path_edges: list) -> list[str]:
    connected = {t for e in path_edges for t in (e[0], e[1])} | {selected[0]}
    return [f"No known join path connects '{t}' to '{selected[0]}'." for t in selected[1:] if t not in connected]


RULE_TEXT = {  # stage-7 data rules worth stating to the SQL generator (core/understanding/business.py)
    "value_variants": lambda r: f"{', '.join(r['columns'])}: one value is spelled several ways; compare {r.get('normalize')}",
    "negative_state": lambda r: f"cancelled / void rows: {r.get('predicate')}",
    "outcome_pending": lambda r: f"{r['columns'][0]} IS NULL means the event has not happened yet (still open / active / pending)",
    "validity_interval": lambda r: f"history rows: the current row has {r.get('predicate')}",
    "line_value": lambda r: f"line value = {r.get('expression')}",
    "derived_measure": lambda r: f"stored formula: {r.get('value')}",
    "negative_amount": lambda r: f"{r['columns'][0]} < 0 are refunds / reversals",
    "duplicate_entities": lambda r: f"duplicate records: the same {r.get('normalize')} appears on several rows",
    "scheduled_date": lambda r: f"{r['columns'][0]} is a planned / due date, not an event",
    "status_implies_date": lambda r: f"{r['columns'][1]} is set exactly when {r.get('predicate')}",
}


def _data_rule_lines(rules) -> list:
    out = []
    for r in rules or []:
        fn = RULE_TEXT.get(r.get("kind"))
        if fn:
            try:
                out.append(fn(r))
            except (KeyError, IndexError, TypeError):
                continue
    return out[:6]


def documents_priority(role: str) -> int:
    from core.rag.documents import ROLE_PRIORITY
    return ROLE_PRIORITY.get(role, 5)
