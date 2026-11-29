"""Context-based interpretation of abbreviated and concatenated identifiers.

No identifier is looked up in a fixed answer table. For each name token the resolver
  1. segments run-together legacy names (CIFMAST -> cif + mast) by dynamic programming over known words, listed abbreviations and
     orthographically resolvable pieces;
  2. generates candidate expansions: the literal word, conventional abbreviations listed by the core lexicon or an industry pack, and
     orthographic matches against the glossary vocabulary (prefix, consonant skeleton / ordered subsequence with the same first letter);
  3. scores each candidate with evidence: orthographic fit, whether the abbreviation is a listed convention, overlap of the candidate's
     glossary context with the table's own column words, with neighbouring tables (shared key columns / relationships) and with the
     whole schema, agreement with the detected industry, and whether the full word is attested elsewhere in the schema;
  4. resolves only when the best candidate is supported and clearly ahead of the runner-up; otherwise reports the token as ambiguous with
     its alternatives so the caller abstains.
Industry detection itself uses these expansions, because abbreviated schemas contain few full words."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from functools import lru_cache

from core import packs
from core.rag import lexicon, wordvec

MIN_SCORE = 1.3
MIN_MARGIN = 0.5
SUFFIX_PIECES = {"mst": "master", "mstr": "master", "mast": "master", "tbl": "table", "tb": "table", "hdr": "header", "dtl": "detail",
                 "hist": "history", "hst": "history", "arch": "archive", "arc": "archive", "archv": "archive", "dly": "daily", "mthly": "monthly", "mth": "monthly", "xref": "cross reference",
                 "ref": "reference", "lkp": "lookup", "sch": "schedule", "reg": "register", "dir": "directory", "log": "log", "evt": "event",
                 "evnt": "event", "stg": "staging", "wrk": "work", "tmp": "temporary", "bk": "book", "ln": "line"}
STOP = {"the", "a", "an", "of", "and", "or", "to", "in", "for", "by", "with", "on", "at", "is", "be", "as", "that", "which", "from", "such"}
VOWELS = set("aeiou")


def _gloss_words(text: str) -> set:
    return {lexicon.singularize(w) for w in re.split(r"[^a-z]+", text.lower()) if len(w) > 2 and w not in STOP}


@lru_cache(maxsize=1)
def vocabulary() -> dict:
    """word -> {pack_key: Term}; every glossary word of every pack plus words the core lexicon expands abbreviations to."""
    out: dict = {}
    for key, p in packs.packs().items():
        for w, t in p.terms.items():
            out.setdefault(w, {})[key] = t
    for full in list(lexicon.ABBREVIATIONS.values()) + list(lexicon.AMBIGUOUS_ABBREVIATIONS.values()):
        for phrase in full:
            if " " not in phrase and len(phrase) > 2:
                out.setdefault(phrase, {})
    return out


@lru_cache(maxsize=1)
def _by_initial() -> dict:
    idx: dict = {}
    for w in vocabulary():
        if w.isalpha():
            idx.setdefault(w[0], []).append(w)
    return idx


@lru_cache(maxsize=1)
def listed() -> dict:
    """abbreviation -> {expansion: source}; core lexicon conventions plus every pack's listed abbreviations."""
    out: dict = {}
    for a, full in lexicon.ABBREVIATIONS.items():
        for f in full[:1] if len(full) > 1 and " " not in " ".join(full) else [" ".join(full)]:
            out.setdefault(a, {})[f] = "lexicon"
    for a, full in lexicon.AMBIGUOUS_ABBREVIATIONS.items():
        for f in full:
            out.setdefault(a, {}).setdefault(f, "lexicon")
    for key, p in packs.packs().items():
        for a, fulls in getattr(p, "abbreviations", {}).items():
            for f in fulls:
                out.setdefault(a, {})[f] = key
    return out


def _subseq(a: str, w: str) -> bool:
    it = iter(w)
    return all(ch in it for ch in a)


@lru_cache(maxsize=200_000)
def ortho(abbr: str, word: str) -> float:
    if abbr == word:
        return 1.0
    if len(word) <= len(abbr) or not word.isalpha() or abbr[0] != word[0]:
        return 0.0
    if word.startswith(abbr):
        return 1.05 if len(abbr) >= 4 else 0.9 if len(abbr) == 3 else 0.45
    if not _subseq(abbr, word):
        return 0.0
    if len(abbr) < 3:
        return 0.25
    skeleton = word[0] + "".join(c for c in word[1:-1] if c not in VOWELS) + word[-1]
    if _subseq(abbr, skeleton):
        pos, span = 0, 0
        for ch in abbr:
            pos = skeleton.index(ch, pos) + 1
            span = pos
        return round(0.45 + 0.35 * len(abbr) / span, 3)
    pos, span = 0, 0
    for ch in abbr:
        pos = word.index(ch, pos) + 1
        span = pos
    return round(0.3 + 0.3 * len(abbr) / span, 3)


@lru_cache(maxsize=50_000)
def orthographic_candidates(abbr: str) -> tuple:
    if len(abbr) < 2 or not abbr.isalpha():
        return ()
    found = [(w, s) for w in _by_initial().get(abbr[0], []) if (s := ortho(abbr, w)) >= (0.5 if len(abbr) >= 3 else 0.45)]
    found.sort(key=lambda x: (-x[1], len(x[0]), x[0]))
    return tuple(found[:12])


def _spelled_word(w: str) -> bool:
    """A full word (not an abbreviation or code) as written in a schema or its values."""
    return len(w) >= 3 and w.isalpha() and w not in STOP and (w in vocabulary() or lexicon.is_english(w) or bool(packs.general_lookup(w)))


def is_known_word(tok: str) -> bool:
    return tok in vocabulary() or tok in _COMMON


_COMMON = set()


def _piece_cost(piece: str, at_end: bool = False) -> float | None:
    if len(piece) >= 4 and piece.endswith("s") and piece not in vocabulary() and piece not in listed() and piece not in SUFFIX_PIECES:
        base = _piece_cost(piece[:-1], at_end)
        return None if base is None else base + 0.1
    if piece in vocabulary() and len(piece) >= 3:
        return 1.0
    if piece in SUFFIX_PIECES:
        return 0.8 if at_end else 1.1
    if piece in listed():
        return 1.6 if len(piece) <= 2 and len(listed()[piece]) > 1 else 1.1
    if len(piece) >= 3 and orthographic_candidates(piece) and orthographic_candidates(piece)[0][1] >= 0.6:
        return 1.7
    if len(piece) >= 4 and (lexicon.is_english(piece) or packs.general_lookup(piece)):
        return 1.2
    if len(piece) == 3 and at_end and piece in lexicon._english():
        return 1.5
    if len(piece) >= 4 and _general_ortho(piece):
        return 1.8
    return None


@lru_cache(maxsize=50_000)
def shadows_term(tok: str) -> bool:
    """A short ordinary word that is also the conventional abbreviation of a business term ('arch' archive, 'snap' snapshot,
    'tech' technician): read it as the abbreviation."""
    if tok in SUFFIX_PIECES or tok in listed():
        return True
    return len(tok) <= 5 and any(w.startswith(tok) and len(w) > len(tok) + 1 and w[len(tok):] not in _INFLECTIONS
                                 for w in _by_initial().get(tok[0], []))


_INFLECTIONS = {"r", "s", "er", "or", "es", "ed", "ers", "ors", "ing", "ings"}  # 'deal' -> 'dealer' derives a word; it does not expand one


@lru_cache(maxsize=50_000)
def _general_ortho(piece: str) -> str | None:
    """Best ordinary English noun the piece abbreviates (skeleton match), used only to segment run-together names."""
    best = None
    for w in _general_by_initial().get(piece[0], ()):
        sc = ortho(piece, w)
        if sc >= 0.75 and (best is None or sc > best[1]):
            best = (w, sc)
    return best[0] if best else None


SEMANTIC_BASELINE = 0.45
SEMANTIC_ACCEPT = 0.55
SEMANTIC_MARGIN = 0.06
SENTENCE_ACCEPT = 0.25
SENTENCE_BASELINE = 0.15
SENTENCE_MARGIN = 0.05
_SEMANTIC_STOP = {"identifier", "number", "code", "date", "name", "type", "status", "flag", "amount", "time", "key", "the", "and",
                  "record", "table", "value", "description", "text", "count", "total", "master", "detail", "header", "reference", "history",
                  "list", "none", "null", "data", "info", "item", "line", "sequence", "category", "class", "indicator", "percent"}


@lru_cache(maxsize=1)
def _proper_nouns() -> frozenset:
    """WordNet nouns whose every sense is a named instance (people, places): never readings of a business abbreviation."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "proper_nouns.txt")
    try:
        with open(path, encoding="utf-8") as fh:
            return frozenset(line.strip() for line in fh if line.strip())
    except OSError:
        return frozenset()


def _sentence_ok() -> bool:
    from core.rag import sentence_encoder
    return sentence_encoder.available()


@lru_cache(maxsize=50_000)
def _general_candidates(tok: str) -> tuple:
    """Ordinary English nouns and words the token can abbreviate (prefix or consonant skeleton), for open-vocabulary reading when no
    glossary covers the industry. Semantic context, not the dictionary, decides between them."""
    found = []
    nouns = set(_general_by_initial().get(tok[0], ())) - _proper_nouns()
    pool = nouns or set(_english_by_initial().get(tok[0], ()))
    for w in pool:
        if len(w) <= len(tok) or len(w) > 16:
            continue
        sc = ortho(tok, w)
        if sc >= 0.7 and wordvec.vector(w) is not None:
            found.append((w, round(sc - 0.1, 3)))
    found.sort(key=lambda x: (-x[1], len(x[0]), x[0]))
    return tuple(found[:400])


@lru_cache(maxsize=1)
def _english_by_initial() -> dict:
    idx: dict = {}
    for w in lexicon._english():
        if w.isalpha() and len(w) >= 4:
            idx.setdefault(w[0], []).append(w)
    return idx


@lru_cache(maxsize=1)
def _general_by_initial() -> dict:
    idx: dict = {}
    for w in packs._general():
        idx.setdefault(w[0], []).append(w)
    return idx


_PREFIXES = {"re", "un", "de", "in", "ex", "pre", "non", "dis", "mis", "co", "en", "em", "im", "ir", "il"}


@lru_cache(maxsize=50_000)
def segment(token: str) -> tuple:
    """Splits a run-together token into known pieces; returns (token,) when no confident split exists."""
    if len(token) < 5 or not token.isalpha() or is_known_word(token) or token in listed() or token in SUFFIX_PIECES or lexicon.is_english(token):
        return (token,)
    if len(token) >= 7 and wordvec.vector(token) is not None:
        return (token,)  # a closed compound in common English use ('watchlist', 'headcount'): splitting it loses its sense
    n = len(token)
    best = [(0.0, [])] + [(float("inf"), None)] * n
    for i in range(n):
        cost_i, path = best[i]
        if path is None:
            continue
        for j in range(i + 2, min(n, i + 9) + 1):
            c = _piece_cost(token[i:j], j == n)
            if c is None:
                continue
            if cost_i + c < best[j][0]:
                best[j] = (cost_i + c, path + [token[i:j]])
        if path is not None and i + 1 <= n and cost_i + 3.0 < best[i + 1][0]:
            best[i + 1] = (cost_i + 3.0, path + [token[i:i + 1]])
    cost, path = best[n]
    if not path or len(path) < 2 or any(len(p) == 1 for p in path) or cost / len(path) > 1.75:
        for k in (2, 3):
            rest = token[k:]
            if len(rest) >= 5 and (rest in vocabulary() or lexicon.is_english(rest)) and token[:k] not in _PREFIXES:
                return (token[:k], rest)
        return (token,)
    whole = orthographic_candidates(token)
    if whole and whole[0][1] >= 0.9 and cost > 2.5:
        return (token,)
    return tuple(p for p in path if len(p) > 1)


def name_tokens(name: str) -> list:
    """Identifier tokens with run-together pieces split before singularisation (AWBPCS -> awb + pcs, not 'awbpc')."""
    out = []
    for raw in lexicon.split_words(name):
        raw = re.sub(r"\d+$", "", raw)
        if not raw or raw in lexicon.NOISE_PREFIXES and len(lexicon.split_words(name)) > 1:
            continue
        pieces = segment(raw)
        out.extend(lexicon.singularize(p) if len(p) > 4 else p for p in pieces)
    return out


@dataclass
class Resolution:
    token: str
    word: str | None
    confidence: float
    evidence: list = field(default_factory=list)
    alternatives: list = field(default_factory=list)
    candidates: list = field(default_factory=list)


def _context(word: str) -> set:
    ctx = {word}
    for t in vocabulary().get(word, {}).values():
        ctx |= set(t.related) | {lexicon.singularize(x) for x in t.related} | _gloss_words(t.gloss)
    return ctx


def _related(w: str) -> set:
    out = set()
    for t in vocabulary().get(w, {}).values():
        out |= set(t.related)
    return out


def _same_concept(a: str, b: str) -> bool:
    wa, wb = set(a.split()), set(b.split())
    if wa & wb:
        return True
    if len(wa) == 1 and len(wb) == 1:
        if (b in _related(a) and a in _related(b)) or (min(len(a), len(b)) >= 4 and (_same_stem(a, b) or a.startswith(b) or b.startswith(a))):
            return True
        ta, tb = vocabulary().get(a, {}), vocabulary().get(b, {})
        if (b in _related(a) or a in _related(b)) and ({t.kind for t in ta.values()} & {t.kind for t in tb.values()}):
            ga = set().union(*(_gloss_words(t.gloss) for t in ta.values())) - _GENERIC_GLOSS
            gb = set().union(*(_gloss_words(t.gloss) for t in tb.values())) - _GENERIC_GLOSS
            if ga & gb:
                return True

    for x in wa:
        for t in vocabulary().get(x, {}).values():
            if wb & (set(t.related) | _gloss_words(t.gloss)) and len(wb) > 1:
                return True
    for y in wb:
        for t in vocabulary().get(y, {}).values():
            if wa & (set(t.related) | _gloss_words(t.gloss)) and len(wa) > 1:
                return True
    return False


_DERIVATIONAL = ("ations", "ation", "ments", "ment", "ings", "ing", "ions", "ion", "ers", "er", "ors", "or", "ies", "es", "ed", "s",
                 "ances", "ance", "ences", "ence", "ity", "al", "ive")


def _bases(w: str) -> set:
    out = {w}
    for suf in _DERIVATIONAL:
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            b = w[: -len(suf)]
            out |= {b, b + "e"}
            if len(b) >= 4 and b[-1] == b[-2] and b[-1] not in "aeious":
                out.add(b[:-1])
    return out


def _same_stem(a: str, b: str) -> bool:
    """Inflections and derivations of one word ('travel'/'traveller', 'assignment'/'assigned'), not compounds that merely
    start with another word ('charge'/'chargeback')."""
    return bool(_bases(a) & _bases(b))


_GENERIC_GLOSS = {"record", "data", "information", "list", "set", "something", "thing", "organisation", "business", "used", "one", "single"}


def _merge_synonyms(scored: list) -> list:
    """Candidates that name the same concept (literal 'cdr' vs 'call detail record', 'ledger' vs 'general ledger') do not compete."""
    out = []
    for item in scored:
        hit = next((i for i, kept in enumerate(out) if _same_concept(item[1], kept[1])), None)
        if hit is None:
            out.append(item)
            continue
        kept = out[hit]
        if " " not in item[1] and " " not in kept[1] and kept[1].startswith(item[1]):
            out[hit] = (kept[0], item[1], item[2], item[3])
    return out


_ATTRIBUTE_WORDS = {"date", "time", "timestamp", "datetime", "amount", "flag", "number", "identifier", "indicator"}


class Resolver:
    """Schema-scoped resolver. `relationships` (child_table, child_col, parent_table, parent_col) and shared key columns define
    neighbourhoods."""

    def __init__(self, schema, relationships: list | None = None, profiles: dict | None = None):
        self.schema = schema
        self.value_words: dict = {}
        for t, prof in (profiles or {}).items():
            vals = set()
            for cp in (prof or {}).get("columns", {}).values():
                if cp.get("sensitive"):
                    continue
                for v in (cp.get("top_values") or [])[:12]:
                    raw = str(v[0] if isinstance(v, (list, tuple)) else v).lower()
                    if raw.isalpha() and 3 <= len(raw) <= 20:
                        vals.add(lexicon.singularize(raw))
            self.value_words[t] = vals
        self.table_words: dict = {}
        self.col_tokens: dict = {}
        key_owners: dict = {}
        all_tokens: set = set()
        for t, info in schema.tables.items():
            toks = set()
            for c in info["columns"]:
                toks.update(name_tokens(c["name"]))
                if c["name"].lower().endswith(("_id", "_no", "_cd", "_key", "id", "_nbr")):
                    key_owners.setdefault(c["name"].lower(), set()).add(t)
            name_toks = set(name_tokens(t))
            self.col_tokens[t] = toks
            self.table_words[t] = name_toks
            all_tokens |= toks | name_toks
        self.neighbors: dict = {t: set() for t in schema.tables}
        self.out_refs: dict = {t: 0 for t in schema.tables}
        for owners in key_owners.values():
            if 1 < len(owners) <= 12:
                for t in owners:
                    self.neighbors[t] |= owners - {t}
        for r in relationships or []:
            a, b = r[0], r[2]
            if a in self.neighbors and b in self.neighbors and a != b:
                self.out_refs[a] += 1
                self.neighbors[a].add(b)
                self.neighbors[b].add(a)
        self.attested = {w for w in all_tokens if len(w) >= 4 and w in vocabulary()}
        # Words this database writes out in full: column and table name tokens and the words of its sampled text values. A
        # database names things consistently, so an abbreviation is most likely a word the same database spells out elsewhere
        # (bn_reg next to bin_no; dpt referenced by a column called 'depot'; lft next to rate_per_lift).
        self.spelled: dict = {t: set() for t in schema.tables}
        for t, info in schema.tables.items():
            for c in info["columns"]:
                self.spelled[t].update(w for w in name_tokens(c["name"]) if _spelled_word(w))
            self.spelled[t].update(w for w in name_tokens(t) if _spelled_word(w))
        for t, prof in (profiles or {}).items():
            if t not in self.spelled:
                continue
            for cp in (prof or {}).get("columns", {}).values():
                if cp.get("sensitive"):
                    continue
                for v in (cp.get("top_values") or [])[:12]:
                    raw = str(v[0] if isinstance(v, (list, tuple)) else v).lower()
                    if len(raw) <= 60:
                        self.spelled[t].update(lexicon.singularize(w) for w in re.findall(r"[a-z]{3,}", raw) if _spelled_word(w))
        self.spelled_all = set().union(*self.spelled.values()) if self.spelled else set()
        # Columns that reference a table name the entity they point at ('depot' -> dpt): (parent table) -> words of child columns.
        self.ref_words: dict = {}
        for r in relationships or []:
            if r[2] in self.spelled and r[0] != r[2]:
                self.ref_words.setdefault(r[2], set()).update(w for w in name_tokens(r[1]) if _spelled_word(w))
        self.df: dict = {}
        for t in schema.tables:
            for w in self._raw_words(t):
                self.df[w] = self.df.get(w, 0) + 1
        self.n_tables = max(1, len(schema.tables))
        self.all_tokens = all_tokens
        self.industry_info = self._detect_industry()
        self.industry = self.industry_info["industry"] if self.industry_info["confidence"] in ("medium", "high") else None
        self._cache: dict = {}
        self._sem_cache: dict = {}
        self._global = self._global_words()

    def _expansions_for_detection(self, tok: str) -> dict:
        cands = {}
        if tok in vocabulary():
            cands[tok] = 1.0
            for f in listed().get(tok, {}):
                for w in f.split():
                    cands.setdefault(w, 1.0)
            return cands
        for f in listed().get(tok, {}):
            for w in f.split():
                cands[w] = 1.0
        if not cands:
            for w, s in orthographic_candidates(tok)[:4]:
                if s >= 0.7:
                    cands[w] = s
        return cands

    def _detect_industry(self) -> dict:
        reg = packs.packs()
        universal = reg["universal"].terms
        score = {k: 0.0 for k in reg if k != "universal"}
        seen = set()
        for tok in self.all_tokens:
            exp = self._expansions_for_detection(tok)
            if not exp:
                continue
            for w, s in exp.items():
                if w in universal or (w, tok) in seen:
                    continue
                seen.add((w, tok))
                owners = [k for k in score if w in reg[k].terms]
                for k in owners:
                    score[k] += (1.0 if tok == w else 0.6 * s) / len(owners) / max(1, len(exp))
        ranked = sorted(score.items(), key=lambda kv: (-kv[1], kv[0])) + [("", 0.0), ("", 0.0)]
        top, second = ranked[0], ranked[1]
        if top[0] and top[1] >= 3.0 and top[1] >= 1.6 * max(0.5, second[1]):
            conf = "high" if top[1] >= 6 else "medium"
            return {"industry": top[0], "confidence": conf, "scores": {k: round(v, 2) for k, v in score.items()}}
        if top[1] >= 2.0 and top[1] >= 1.3 * max(0.5, second[1]):
            return {"industry": top[0], "confidence": "low", "scores": {k: round(v, 2) for k, v in score.items()}}
        return {"industry": "unknown", "confidence": "none", "scores": {k: round(v, 2) for k, v in score.items()}}

    def _global_words(self) -> set:
        out = set(self.attested)
        for tok in self.all_tokens:
            for w in self._expansions_for_detection(tok):
                out.add(w)
        return out

    def _raw_words(self, table: str) -> set:
        out = set()
        for tok in self.col_tokens.get(table, set()) | self.table_words.get(table, set()):
            out.add(tok)
            for f in listed().get(tok, {}):
                out.update(f.split())
        return out

    def _weight(self, w: str) -> float:
        df = self.df.get(w, 0)
        share = df / self.n_tables
        return 1.0 if df <= 2 or share <= 0.12 else 0.5 if share <= 0.3 else 0.2

    @staticmethod
    def _ctx_expansions(tok: str) -> set:
        out = {tok}
        for f in listed().get(tok, {}):
            out.update(f.split())
        if len(tok) >= 3 and tok.isalpha() and tok not in vocabulary():
            out.update(w for w, sc in orthographic_candidates(tok)[:2] if sc >= 0.75)
        return out

    def _name_words(self, table: str, exclude: str | None = None) -> set:
        out = set()
        for tok in self.table_words.get(table, set()) - {exclude}:
            out |= self._ctx_expansions(tok)
        return out

    def _words_of(self, table: str) -> set:
        out = set(self.value_words.get(table, set()))
        for tok in self.col_tokens.get(table, set()) | self.table_words.get(table, set()):
            out |= self._ctx_expansions(tok)
        return out

    def candidates(self, tok: str, table: str | None = None) -> list:
        cands: dict = {}
        if tok in vocabulary() or tok in _COMMON:
            cands[tok] = {"ortho": 1.0, "listed": 0.4, "source": "word"}
        for f, src in listed().get(tok, {}).items():
            own = src in ("lexicon", "universal") or src == self.industry
            cands.setdefault(f, {"ortho": 0.8, "listed": 0.8 if own else 0.2, "source": src})
        for w, s in orthographic_candidates(tok):
            if w not in cands:
                cands[w] = {"ortho": s, "listed": 0.0, "source": "orthographic"}
        if len(tok) >= 4 and not lexicon.is_english(tok) and not any(d["ortho"] >= 0.6 for d in cands.values()):
            g = _general_ortho(tok)
            if g:
                cands[g] = {"ortho": ortho(tok, g), "listed": 0.5, "source": "general-english"}
        bar = 0.7 if packs.industry_packs_enabled() else 0.9
        explained = any(d["source"] != "general-english" and (d["listed"] > 0 or d["ortho"] >= bar) for d in cands.values())
        if len(tok) >= 3 and tok.isalpha() and not explained and (not lexicon.is_english(tok) or (len(tok) <= 4 and not packs.general_lookup(tok))) \
                and wordvec.available():
            ctx = self._semantic_context(table, tok) if table and not getattr(self, "_no_semantic", 0) else ()
            general = list(_general_candidates(tok))
            if packs.general_lookup(tok) and tok not in _proper_nouns() and len(tok) >= 3:
                general = [(tok, 0.9)] + [g for g in general if g[0] != tok]  # an ordinary noun written in full ('hub', 'lot')
            if ctx:
                general.sort(key=lambda x: (-round(self._meaning_fit(x[0], ctx), 6), x[0]))
            for g, sc in general[:6]:
                if g not in cands:
                    cands[g] = {"ortho": sc, "listed": 0.0, "source": "general-english"}
        for w, d in cands.items():
            if d["source"] == "orthographic" and any(v != w and len(v) >= 4 and w.startswith(v) and len(w) - len(v) >= 3 and " " not in v
                                                     for v in cands):
                d["ortho"] = round(d["ortho"] - 0.2, 3)
        stems = [tok] + ([tok[:-1]] if len(tok) >= 3 and tok.endswith("s") else [])
        for st in stems:
            if len(st) == 2 and st.isalpha():
                for w in _by_initial().get(st[0], []):
                    if w not in cands and len(w) >= 4 and vocabulary().get(w) and _subseq(st, w):
                        cands[w] = {"ortho": 0.25, "listed": 0.0, "source": "orthographic"}
            elif st != tok:
                for w, sc in orthographic_candidates(st):
                    cands.setdefault(w, {"ortho": sc - 0.05, "listed": 0.0, "source": "orthographic"})
        if 2 <= len(tok) <= 5 and tok.isalpha() and not (tok in vocabulary() or tok in _COMMON or lexicon.is_english(tok)):
            for w in getattr(self, "spelled_all", ()):
                if w != tok and len(w) > len(tok) and w[0] == tok[0] and _subseq(tok, w) and w not in cands:
                    cands[w] = {"ortho": max(0.5, ortho(tok, w)), "listed": 0.0, "source": "spelled"}
        return [(w, d) for w, d in cands.items()]

    def spelled_evidence(self, word: str, table: str | None, tok: str | None) -> tuple[float, str | None]:
        """Support for reading `tok` (an abbreviation in `table`'s name) as `word` because the database writes `word` out: in a column
        that references the table, in the table's own values or columns, in a neighbouring table, or elsewhere."""
        if not table or not tok or word == tok or " " in word or not _subseq(tok, word) or word[0] != tok[0]:
            return 0.0, None
        if word in self.ref_words.get(table, set()):
            return 2.0, f"a column that references this table is called '{word}'"
        own = self.spelled.get(table, set())
        if word in own:
            return 1.2, f"'{word}' is written out in the table's own columns or values"
        if len(tok) <= 2:
            return 0.0, None   # two letters fit too many words: only the table's own words or a referencing column count
        if any(word in self.spelled.get(n, set()) for n in self.neighbors.get(table, ())):
            return 0.7, f"'{word}' is written out in a neighbouring table"
        if word in self.spelled_all:
            return 0.5, f"'{word}' is written out elsewhere in this database"
        return 0.0, None

    def _semantic_context(self, table: str | None, tok: str | None) -> tuple:
        """Readable words describing a table, for semantic disambiguation of one of its tokens: its column names and other name
        tokens (with conventional abbreviations expanded), sampled categorical values, and the names of neighbouring tables. The
        token being resolved, and every reading of it, are excluded so a candidate never supports itself."""
        key = (table, tok)
        hit = self._sem_cache.get(key)
        if hit is not None:
            return hit
        words = set()
        if table and table in self.schema.tables:
            names = [c["name"] for c in self.schema.tables[table]["columns"]] + [table]
            for n in names:
                for w in lexicon.expand_identifier(n):
                    if w != tok:
                        words.add(lexicon.singularize(w))
            if not getattr(self, "_no_semantic", 0):
                for n in sorted(self.neighbors.get(table, ()))[:8]:
                    words |= set(self._plain_words(n))
            words |= {v for v in self.value_words.get(table, set())}
        own_readings = set(listed().get(tok, {})) | {w for w, _s in orthographic_candidates(tok)} if tok else set()
        words = {w for w in words if len(w) >= 3 and w.isalpha() and (packs.general_lookup(w) or (len(w) >= 5 and lexicon.is_english(w)))
                 and w not in _SEMANTIC_STOP
                 and w not in own_readings and not (tok and w.startswith(tok))}
        out = tuple(sorted(w for w in words if wordvec.vector(w) is not None))
        self._sem_cache[key] = out
        return out

    def score(self, word: str, d: dict, table: str | None, role: str | None = None, tok: str | None = None) -> tuple[float, list]:
        ev = []
        total = d["ortho"] + d["listed"]
        ctx_words = self._semantic_context(table, tok) if (wordvec.available() and d.get("source") == "general-english"
                                                           and not getattr(self, "_no_semantic", 0)) else ()
        if ctx_words and len(ctx_words) >= 2:
            sem = self._meaning_fit(word, ctx_words)
            base, scale = SEMANTIC_BASELINE, 2.5
            bonus = max(-0.4, min(0.9, scale * (sem - base)))
            if abs(bonus) >= 0.05:
                total += bonus
                if bonus > 0:
                    ev.append(f"semantically close to the table's own and neighbouring words (similarity {sem:.2f})")
        head = word.split()[-1]
        terms = vocabulary().get(head, {})
        if terms:
            total += 0.3
        if role and terms:
            from core.rag.open_semantics import ROLE_KINDS
            if any(t.kind in ROLE_KINDS.get(role, set()) for t in terms.values()):
                total += 0.3
                ev.append(f"a '{role}' table fits the meaning '{head}'")
        ctx = set()
        for w in word.split():
            ctx |= _context(w)
        own = self._words_of(table) if table else set()
        neigh = set()
        if table:
            for n in self.neighbors.get(table, ()):
                neigh |= self.table_words.get(n, set()) | self._words_of(n)
        own_name = self._name_words(table, tok) if table else set()
        me = set(word.split()) | {self_tok for self_tok in ()}
        nm = (ctx & own_name) - me
        o = (ctx & own) - me - nm
        nb = (ctx & neigh) - me - o - nm
        g = (ctx & self._global) - me - o - nb - nm
        back = {w for w in own_name if w not in me and head in _related(w)} - nm
        nm = nm | back
        c = min(2.2, sum(0.8 * self._weight(w) for w in nm) + sum(0.5 * self._weight(w) for w in o)
                + sum(0.25 * self._weight(w) for w in nb) + 0.1 * min(3, len(g)))
        total += c
        if nm:
            ev.append("the rest of the table name means " + ", ".join(sorted(nm)[:3]))
        if o:
            ev.append("own columns mention " + ", ".join(sorted(o)[:3]))
        if nb:
            ev.append("neighbouring tables mention " + ", ".join(sorted(nb)[:3]))
        if self.industry:
            if self.industry in terms:
                total += 0.4
                ev.append(f"term of the detected industry ({self.industry})")
            elif "universal" in terms:
                total += 0.2
            elif terms:
                total -= 0.4
        elif "universal" in terms:
            total += 0.2
        name_toks = name_tokens(table) if table else []
        if (word in _ATTRIBUTE_WORDS and tok and tok in name_toks and len(name_toks) > 1 and name_toks[-1] != tok):
            total -= 0.3
            ev.append(f"penalty: '{word}' names an attribute; as a modifier in a table name it is unlikely")
        bonus, why = self.spelled_evidence(word, table, tok)
        if bonus:
            total += bonus
            ev.append(why)
        elif table and head in self.col_tokens.get(table, set()) and tok and head != tok:
            total += 0.8
            ev.append(f"'{head}' is written out in the table's own column names")
        elif head in self.attested and head != word:
            total += 0.3
            ev.append(f"'{head}' is written out elsewhere in the schema")
        return round(total, 3), ev

    def resolve(self, tok: str, table: str | None = None, role: str | None = None) -> Resolution:
        key = (tok, table, role, bool(getattr(self, "_no_semantic", 0)))
        if key in self._cache:
            return self._cache[key]
        if len(tok) >= 4 and (tok in vocabulary() or ((packs.general_lookup(tok) or packs.general_lookup(lexicon.singularize(tok)))
                                                       and not shadows_term(tok))):
            res = Resolution(tok, tok, 0.9, ["a known business term"])
            self._cache[key] = res
            return res
        if len(tok) >= 7 and tok.isalpha() and tok not in _proper_nouns() and wordvec.vector(tok) is not None and not orthographic_candidates(tok):
            res = Resolution(tok, tok, 0.5, [f"'{tok}' kept as written: a word in common English use (closed compound)"])
            self._cache[key] = res
            return res
        scored = []
        for w, d in self.candidates(tok, table):
            s, ev = self.score(w, d, table, role, tok)
            scored.append((s, w, d["source"], ev))
        scored.sort(key=lambda x: (-round(x[0], 6), x[1]))
        scored = _merge_synonyms(scored)
        if not scored:
            res = Resolution(tok, None, 0.0, [f"no interpretation found for '{tok}'"])
        else:
            best = scored[0]
            second = scored[1] if len(scored) > 1 else None
            margin = best[0] - (second[0] if second else 0.0)
            alts = [w for _s, w, _src, _e in scored[1:4]]
            ctx_only = (any(not e.startswith("penalty:") for e in best[3]) and second is not None
                        and not any(not e.startswith("penalty:") for e in second[3]) and margin >= 0.15)
            # a reading the database itself spells out, clearly ahead of the rest, resolves below the general score bar
            spelled = (best[0] >= 0.9 and margin >= MIN_MARGIN
                       and any(e.startswith(("a column that references this table", f"'{best[1]}' is written out")) for e in best[3]))
            if (best[0] >= MIN_SCORE or spelled) and (margin >= MIN_MARGIN or ctx_only):
                conf = 0.85 if margin >= 1.0 and best[3] else 0.7 if best[3] or best[2] != "orthographic" else 0.55
                if margin < 0.8:
                    conf = min(conf, 0.45)
                if best[2] not in ("lexicon", "universal", "word", "orthographic", self.industry):
                    conf = min(conf, 0.4)
                if best[2] == "general-english":
                    conf = min(conf, 0.45)
                why = [f"'{tok}' read as '{best[1]}' ({best[2]}, score {best[0]:.2f}" + (f", next '{second[1]}' {second[0]:.2f}" if second else "") + ")"] + best[3]
                res = Resolution(tok, best[1], conf, why, alts, [(w, s) for s, w, _x, _y in scored[:5]])
            elif best[1] == tok and best[2] == "general-english" and best[0] >= 0.8 and margin >= 0.4:
                res = Resolution(tok, tok, 0.45, [f"'{tok}' kept as written: an ordinary noun ('{packs.general_lookup(tok).gloss[:60]}'), "
                                                   f"clearly ahead of '{second[1] if second else '-'}'"], alts, [(w, s) for s, w, _x, _y in scored[:5]])
            else:
                res = self._semantic_resolution(tok, table, scored)
                if res is None:
                    res = Resolution(tok, None, 0.0, [f"'{tok}' is ambiguous: " + " / ".join(f"{w} ({s:.2f})" for s, w, _x, _y in scored[:3])],
                                     [w for _s, w, _x, _y in scored[:4]], [(w, s) for s, w, _x, _y in scored[:5]])
        self._cache[key] = res
        return res

    def _meaning_fit(self, word: str, ctx_words) -> float:
        """How well a candidate reading fits the table's evidence as a whole: sentence-model similarity between the reading and a
        short description built from all context words (falls back to the word-vector centroid)."""
        return wordvec.context_similarity(word, ctx_words)

    def _plain_words(self, table: str) -> list:
        """Readable words of a (neighbouring) table name: tokens resolved without semantic inference, to avoid circularity."""
        key = ("__plain__", table)
        if key in self._sem_cache:
            return self._sem_cache[key]
        out = []
        self._no_semantic = getattr(self, "_no_semantic", 0) + 1
        try:
            for t in name_tokens(table):
                if lexicon.is_english(t) and len(t) >= 4:
                    out.append(lexicon.singularize(t))
                    continue
                r = self.resolve(t, table)
                if r.word and r.confidence >= 0.4:
                    out.extend(r.word.split())
        finally:
            self._no_semantic -= 1
        self._sem_cache[key] = out
        return out

    def _semantic_resolution(self, tok: str, table: str | None, scored: list):
        """When orthography and glossaries leave a token ambiguous or unsupported, choose the reading that is clearly closest in meaning
        to the table's own column words and its neighbours. Always low confidence: it is a semantic inference, not a definition."""
        if not table or len(tok) < 2 or getattr(self, "_no_semantic", 0) or tok in SUFFIX_PIECES:
            return None
        use_sentence = False
        if not wordvec.available():
            return None
        ctx = self._semantic_context(table, tok)
        if len(ctx) < 2:
            return None
        cands = [(w, ortho(tok, w.split()[0]) if " " not in w else 0.8) for _s, w, _src, _e in scored[:8]]
        cands = [(w, o) for w, o in cands if o >= 0.45 or len(tok) <= 2]
        if not cands:
            return None
        if use_sentence:
            sims = sorted(((self._meaning_fit(w, ctx), w) for w, _o in cands), reverse=True)
            accept, margin = SENTENCE_ACCEPT, SENTENCE_MARGIN
        else:
            sims = sorted(((wordvec.context_similarity(w, ctx), w) for w, _o in cands), reverse=True)
            accept, margin = SEMANTIC_ACCEPT, SEMANTIC_MARGIN
        best_sim, best = sims[0]
        second = sims[1][0] if len(sims) > 1 else accept - margin
        if best_sim >= accept and best_sim - second >= margin:
            return Resolution(tok, best, 0.42, [f"'{tok}' read as '{best}' by meaning: closest to the table's own and neighbouring words "
                                               f"(similarity {best_sim:.2f}, next {second:.2f})"], [w for _s, w in sims[1:4]],
                              [(w, round(s_, 3)) for s_, w in sims[:5]])
        return None

    def table_tokens(self, table: str) -> list:
        return name_tokens(table)
