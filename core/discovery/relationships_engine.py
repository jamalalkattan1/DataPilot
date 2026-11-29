"""Relationship Discovery Engine (SQLite): references between tables when no foreign key is declared.

Containment (an inclusion dependency) is necessary, not sufficient: dense integer ids 1..N contain any measure whose values lie in
1..N, and a reference's data then looks exactly like a measure's. The engine therefore accepts a reference only when the data RULES
OUT that the containment is a coincidence (Root Cause A, 2026-11-16):

  1. keys        - declared primary keys; every unique non-null integer column and every unique code-like text column (alternate
                   keys: an entity is often referenced by its external number, not its surrogate id); unique column PAIRS for
                   composite keys
  2. candidates  - unary inclusion dependencies child column -> single-column key (other tables and the same table: self-references);
                   binary inclusion dependencies column pair -> composite key (never through the key's own columns)
  3. evidence    - graded, not summed into a decision:
       strong positive (independent of the value range): specific containment (the chance that the values all fall inside the key
                   set is <= 10^-6), a name that names the parent (identical key name, names the parent table, same stem), temporal
                   order (the child is not created before the parent in >= 98 % of joined rows), a hierarchy (self-reference whose
                   references form a forest with NULL roots), for composites conditional pair specificity, a confirmed first-column
                   chain, or names on both columns
       strong negative: values in a narrow part of the parent's key range, distribution unlike a sample of the keys, joined dates
                   in near-random order (cross-table, reliable creation events) - range and distribution count only when the
                   containment is not specific (a specific containment already rules out the coincidence; skew then describes usage)
       weak (ranking only, never establishing or waiving): partial name matches, coverage, margins
  4. decision    - confirmed   : a strong positive, no strong negative, one winner
                   probable    : a strong positive AND a strong negative, or an integrity gap (orphan values) under a specific
                                 containment, or a confirmed reference the row validation downgrades
                   ambiguous   : several parents fit equally
                   unestablished: containment without any strong positive - the data cannot tell a reference from a coincidence
                   rejected    : contradicted by the data (no strong positive, a strong negative)
     only confirmed (and declared / human-confirmed) relationships are join paths at question time (core/rag/retriever.Graph).
Records use the index's relationship format (kind "inferred"; composite references carry child_columns / parent_columns /
extra_pairs). All reads are read-only and bounded."""
from __future__ import annotations

import bisect
import math
import re

from core.discovery import stats as st, temporal_engine

ORPHAN_TOLERANT = 0.02          # distinct child values without a parent key: tolerated for any reference
ORPHAN_GAP_MAX = 0.10           # tolerated as an integrity gap when the containment of the other values is specific
MIN_CHILD_DISTINCT = 2
KS_INVALID = 0.3
TEMPORAL_OK = 0.98
TEMPORAL_RANDOM = 0.6           # at or below, over >= TEMPORAL_NEG_ROWS joined rows: the order is near random (or reversed)
TEMPORAL_NEG_ROWS = 100
TEMPORAL_GAP = 0.05             # the order must hold clearly better through the link than with the values permuted
TEMPORAL_ROWS = 50_000
RANGE_SHARE_MIN = 0.75
HIERARCHY_RHO = 0.5
WIDE_MAX = 4                    # references over keys of up to this many columns (declared keys only)
WIDE_PER_COLUMN = 3             # child columns tried per key column
WIDE_TUPLES = 64                # child column tuples tried per key and child table             # a hierarchy's references rise with the row's own key (parents are created before children)          # child value range / parent key range
STRONG_NAME = 0.5
MARGIN = 1.0
SPECIFIC_LOG10 = -6.0           # containment this unlikely by chance is evidence on its own (see _specificity)
MIN_SPECIFIC_VALUES = 10
VALIDATION_ROWS = 500_000       # child rows read by the exact validation of an accepted relationship
FOREST_ROWS = 200_000           # (key, reference) rows read for the hierarchy test
CLASSES = ("confirmed", "probable", "ambiguous", "unestablished", "rejected")
_POSITIONAL = re.compile(r"^(?:c|col|column|f|fld|field|a|attr|x|v|t)_?\d+$", re.I)
_WEAK_NAME_REASONS = ("partially matches", "names part of the parent key", "actor reference", "abbreviated column stem",
                      "similar column names")      # token overlap (often only the shared 'id'): ranks, never establishes


def _keys(engine, schema, ts: dict) -> dict:
    """{table: {"pk": [cols] | None, "single": [cols usable as single-column parent keys], "composite": [(a, b)], "source"}}"""
    out = {}
    for t, s in ts.items():
        info = schema.tables.get(t) or {}
        cols = s["columns"]
        declared = [c for c in (info.get("primary_key") or []) if c in cols]
        uniq = [c for c, x in cols.items() if x["unique"] and x["kind"] in ("integer", "text")]
        k = {"pk": None, "single": [], "composite": [], "source": None, "alternate": []}
        if declared:
            k["pk"], k["source"] = declared, "declared"
        elif uniq:
            ints = [c for c in uniq if cols[c]["kind"] == "integer"]
            k["pk"], k["source"] = [(ints or uniq)[0]], "unique in the data"
        if k["pk"] and len(k["pk"]) == 1:
            k["single"] = list(k["pk"])
        for c in uniq:
            # alternate keys: unique integers (external numbers), and unique code-like text (no spaces: not names or addresses)
            if c in k["single"]:
                continue
            if k["pk"] and len(k["pk"]) == 1 and _identity_share(engine, t, c, k["pk"][0]) > 0.99:
                continue                     # a copy of the primary key in every row is the same identifier, not a second key
            if cols[c]["kind"] == "integer" or (cols[c]["distinct"] >= 10 and _code_like(engine, t, c)):
                k["single"].append(c)
                k["alternate"].append(c)
        for uc in info.get("unique_constraints") or []:
            cc = uc.get("column_names") or []
            if len(cc) == 1 and cc[0] in cols and cc[0] not in k["single"]:
                k["single"].append(cc[0])
        if k["pk"] and len(k["pk"]) == 2:
            k["composite"] = [tuple(k["pk"])]
        elif not k["pk"] and not s["sampled"] and s["rows"] >= 2:
            k["composite"] = _unique_pairs(engine, t, s)
            if k["composite"]:
                k["pk"], k["source"] = list(k["composite"][0]), "unique column pair in the data"
        k["wide"] = [tuple(k["pk"])] if k["pk"] and 3 <= len(k["pk"]) <= WIDE_MAX and k["source"] == "declared" else []
        out[t] = k
    return out


def _code_like(engine, t, c) -> bool:
    try:
        return st.run(engine, f"SELECT COUNT(*) FROM {st.q(engine, t)} WHERE instr(trim({st.q(engine, c)}), ' ') > 0")[0][0] == 0
    except Exception:  # noqa: BLE001
        return False


def _unique_pairs(engine, table: str, s: dict) -> list:
    n = s["rows"]
    cand = [c for c, x in s["columns"].items() if x["kind"] in ("integer", "text") and x["nonnull"] == n and 2 <= x["distinct"] < n]
    found = []
    for i, a in enumerate(cand):
        for b in cand[i + 1:]:
            if s["columns"][a]["distinct"] * s["columns"][b]["distinct"] < n:
                continue
            try:
                k = st.run(engine, f"SELECT COUNT(*) FROM (SELECT DISTINCT {st.q(engine, a)}, {st.q(engine, b)} FROM {st.q(engine, table)})")[0][0]
            except Exception:  # noqa: BLE001
                continue
            if k == n:
                found.append((a, b, _numbers_rows(engine, table, a, b), _numbers_rows(engine, table, b, a)))
    # a pair whose second column numbers the rows of the first (1..k per group) is the natural composite key
    found.sort(key=lambda x: (not (x[2] or x[3]), 0))
    return [(a, b) if (num_ab or not num_ba) else (b, a) for a, b, num_ab, num_ba in found[:3]]


def _numbers_rows(engine, table: str, a: str, b: str) -> bool:
    try:
        bad = st.run(engine, f"SELECT COUNT(*) FROM (SELECT MIN({st.q(engine, b)}) mn, MAX({st.q(engine, b)}) mx, COUNT(*) k FROM "
                             f"{st.q(engine, table)} GROUP BY {st.q(engine, a)}) WHERE mn <> 1 OR mx <> k")[0][0]
        return bad == 0
    except Exception:  # noqa: BLE001
        return False


def _association(engine, ts: dict, keys: dict, vals, pt: str, k1: str, k2: str) -> bool:
    """True when each column of the composite key is contained in another table's single-column key, spread like a sample of it.
    A key column that numbers the rows of the other (line 1..k of an order) is a sequence, so the table is not an association."""
    if _numbers_rows(engine, pt, k1, k2) or _numbers_rows(engine, pt, k2, k1):
        return False

    def refers(col):
        x = ts[pt]["columns"][col]
        cv = vals.get(pt, col)
        if not cv or x["kind"] not in ("integer", "text"):
            return False
        for t, k in keys.items():
            if t == pt:
                continue
            for pc in k["single"]:
                if not _comparable(x, ts[t]["columns"][pc]):
                    continue
                pv = vals.get(t, pc)
                if not pv or not cv <= pv:
                    continue
                srt = vals.sorted(t, pc)
                # dense 1..N keys contain any small numbers: only a containment that cannot be a coincidence makes the key column
                # a reference (otherwise a line / slot number inside an unrelated id range turns a composite key into an 'association')
                if _specificity(cv, pv, srt) <= SPECIFIC_LOG10 and len(cv) >= MIN_SPECIFIC_VALUES and \
                        _ks_uniform([bisect.bisect_left(srt, v) / max(1, len(srt) - 1) for v in cv]) <= KS_INVALID:
                    return True
        return False
    return refers(k1) and refers(k2)


def _line_numbers(engine, table: str, cs: dict) -> set:
    """Columns that number the rows inside the groups of another column (line 1, 2, 3 of an order): a sequence inside the table,
    not a reference. One statement per grouping column for all candidate columns together. Groups of equal size everywhere (every
    hero has all 6 attributes) are a complete association grid, not a numbering, so the group sizes must vary."""
    cand = [c for c, x in cs["columns"].items() if x["kind"] == "integer" and x["min"] == 1 and isinstance(x["max"], int)
            and x["max"] <= 100 and x["distinct"] > 0 and x["nonnull"] >= 2 * x["distinct"]]
    if not cand:
        return set()
    found = set()
    for o, y in cs["columns"].items():
        if y["kind"] not in ("integer", "text") or y["unique"] or y["distinct"] <= 0:
            continue
        todo = [c for c in cand if c != o and c not in found and y["distinct"] > cs["columns"][c]["distinct"]
                and y["nonnull"] >= cs["columns"][c]["nonnull"]]
        if not todo:
            continue
        q = lambda n: st.q(engine, n)  # noqa: E731
        inner = ", ".join(f"MIN({q(c)}) AS mn{i}, MAX({q(c)}) AS mx{i}" for i, c in enumerate(todo))
        outer = ", ".join(f"SUM(CASE WHEN mn{i} <> 1 OR mx{i} <> k THEN 1 ELSE 0 END)" for i in range(len(todo)))
        try:
            row = st.run(engine, f"SELECT {outer}, MIN(k), MAX(k) FROM (SELECT {inner}, COUNT(*) AS k FROM {q(table)} GROUP BY {q(o)})")[0]
        except Exception:  # noqa: BLE001
            continue
        kmin, kmax = row[-2], row[-1]
        if kmin is None or kmin == kmax:
            continue
        for c, bad in zip(todo, row[:-2]):
            if bad == 0:
                found.add(c)
    return found


def _specificity(cv: set, pv: set, srt: list | None = None) -> float:
    """log10 of the probability that the child's distinct values all fall inside the parent's key set BY CHANCE.
    Integers: drawn from the child's own value range [lo, hi], a value is a parent key with probability m / (hi - lo + 1), where m
    is the number of parent keys in that range - dense 1..N keys give 0 (no evidence), sparse or offset keys give strongly negative
    values. Text: distinct, code-like values (>= 20 distinct, median length >= 5) are not contained in another key set by chance
    (-inf); short or few text values give 0."""
    k = len(cv)
    if not k:
        return 0.0
    sample = next(iter(cv))
    if isinstance(sample, int):
        lo, hi = min(cv), max(cv)
        srt = srt if srt is not None else sorted(pv)
        m = bisect.bisect_right(srt, hi) - bisect.bisect_left(srt, lo)
        u = hi - lo + 1
        if m <= 0 or u <= 0:
            return 0.0
        return k * math.log10(min(1.0, m / u))
    lengths = sorted(len(str(v)) for v in cv)
    if k >= 20 and lengths[len(lengths) // 2] >= 5 and not any(" " in str(v).strip() for v in cv):
        return float("-inf")          # distinct codes; free text (addresses, names: values with spaces) is never a code set
    return 0.0


def _pair_specificity(cpairs: set, ppairs: set) -> float:
    """log10 chance that every child pair (a, b) is a parent pair by coincidence: the first values by the unary rule against the
    parent's first-column values; each second value, drawn from the child's own second-column range, falls among the parent's
    second values OF ITS GROUP with probability m_a / range. Groups numbered 1..k with k at least the child's range give 0 (a small
    number always fits a line-number sequence); groups of varying size or sparse members give strongly negative values."""
    groups: dict = {}
    for a, b in ppairs:
        groups.setdefault(a, []).append(b)
    firsts = {a for a, _ in cpairs}
    s = _specificity(firsts, set(groups))
    if s == float("-inf"):
        return s
    bs = [b for _, b in cpairs]
    if not bs:
        return 0.0
    if not all(isinstance(b, int) for b in bs):
        return float("-inf") if _specificity(set(bs), {b for _, b in ppairs}) == float("-inf") else s
    lo, hi = min(bs), max(bs)
    u = hi - lo + 1
    srt = {a: sorted(v) for a, v in groups.items()}
    for a, b in cpairs:
        g = srt.get(a) or []
        m = bisect.bisect_right(g, hi) - bisect.bisect_left(g, lo)
        if m <= 0:
            continue
        s += math.log10(min(1.0, m / u))
    return s


def _ks_uniform(ranks: list) -> float:
    """Kolmogorov-Smirnov distance of ranks in [0, 1] from the uniform distribution."""
    if not ranks:
        return 1.0
    r = sorted(ranks)
    n = len(r)
    return max(max((i + 1) / n - x, x - i / n) for i, x in enumerate(r))


def _forest(engine, t, c, pc) -> dict | None:
    """Hierarchy test for a self-reference: following the references from every row ends at a root (a row whose reference is
    NULL) without a cycle of two or more rows. A measure with small values (1..11 inside ids 1..77) points to rows whose values
    point back into the same small set: cycles, no NULL roots. A peer link (linked account) has cycles too and is not a hierarchy."""
    try:
        rows = st.run(engine, st.limit(engine, f"SELECT {st.q(engine, pc)}, {st.q(engine, c)} FROM {st.q(engine, t)} WHERE "
                                               f"{st.q(engine, pc)} IS NOT NULL", FOREST_ROWS + 1))
    except Exception:  # noqa: BLE001
        return None
    if len(rows) > FOREST_ROWS:
        return None
    ref = {k: v for k, v in rows}
    refs = [v for v in ref.values() if v is not None]
    if len(refs) < 10:
        return None
    null_roots = {k for k, v in ref.items() if v is None}
    referenced_roots = null_roots & set(refs)
    # chains: a referenced row that itself refers to another row (two levels); a measure's small values point to the first rows,
    # whose own value is usually missing - one level only
    deep = sum(1 for v in set(refs) if ref.get(v) is not None and ref.get(v) != v)
    pairs = [(k, v) for k, v in ref.items() if v is not None and isinstance(k, (int, float)) and isinstance(v, (int, float))]
    rho = _spearman([a for a, _ in pairs[:20000]], [b for _, b in pairs[:20000]]) if len(pairs) >= 30 else None
    state = {}
    cycles = 0
    for start in ref:
        path = []
        x = start
        while x is not None and x not in state:
            state[x] = 1                        # on the current path
            path.append(x)
            nx = ref.get(x)
            if nx == x:
                nx = None                       # a self-loop marks a root
            x = nx
        if x is not None and state.get(x) == 1:
            cycles += 1
        for p in path:
            state[p] = 2
    return {"cycles": cycles, "null_roots_with_children": len(referenced_roots), "references": len(refs), "two_level_rows": deep,
            "rho_own_key": rho}


def _ranks(xs: list) -> list:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    r = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            r[order[k]] = (i + j) / 2
        i = j + 1
    return r


def _spearman(a: list, b: list) -> float | None:
    if len(a) < 30:
        return None
    ra, rb = _ranks(a), _ranks(b)
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    num = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    den = math.sqrt(sum((x - ma) ** 2 for x in ra) * sum((y - mb) ** 2 for y in rb))
    return round(num / den, 3) if den else None


def _temporal_test(engine, ct, cols, cc, pt, pcols, pcd, max_rows: int = TEMPORAL_ROWS) -> dict | None:
    """Temporal order with a permutation baseline. `actual`: share of child rows whose creation date is not before the creation
    date of the parent row their value(s) point to. `shuffled`: the same share after the child's values are permuted among the
    child rows (same value distribution, link to the row broken). A measure with small values points to the OLDEST parents (small
    ids are created first), so its actual share is high - and so is its shuffled share: no evidence. A reference keeps the order
    only through the link: actual high, shuffled clearly lower."""
    q = lambda n: st.q(engine, n)  # noqa: E731
    sel = ", ".join(q(c) for c in cols)
    try:
        rows = st.run(engine, st.limit(engine, f"SELECT {sel}, date({q(cc)}) FROM {q(ct)} WHERE "
                                               + " AND ".join(f"{q(c)} IS NOT NULL" for c in cols) + f" AND {q(cc)} IS NOT NULL",
                                       max_rows))
        prow = st.run(engine, st.limit(engine, f"SELECT {', '.join(q(c) for c in pcols)}, date({q(pcd)}) FROM {q(pt)} WHERE "
                                               f"{q(pcd)} IS NOT NULL", 4 * max_rows))
    except Exception:  # noqa: BLE001
        return None
    pdate = {tuple(r[:-1]): r[-1] for r in prow if r[-1]}
    keys = [tuple(r[:-1]) for r in rows]
    dates = [r[-1] for r in rows]
    pairs = [(k, d) for k, d in zip(keys, dates) if d and k in pdate]
    if len(pairs) < 20:
        return None
    actual = sum(1 for k, d in pairs if d >= pdate[k]) / len(pairs)
    import random as _r
    ks = [k for k, _ in pairs]
    _r.Random(0).shuffle(ks)
    shuffled = sum(1 for k, (_, d) in zip(ks, pairs) if d >= pdate[k]) / len(pairs)
    return {"share_not_before": round(actual, 4), "shuffled_share": round(shuffled, 4), "n": len(pairs)}


def _identity_share(engine, t, c, pc) -> float:
    try:
        n, k = st.run(engine, f"SELECT COUNT(*), SUM(CASE WHEN {st.q(engine, c)} = {st.q(engine, pc)} THEN 1 ELSE 0 END) FROM "
                              f"{st.q(engine, t)} WHERE {st.q(engine, c)} IS NOT NULL")[0]
        return (k or 0) / n if n else 0.0
    except Exception:  # noqa: BLE001
        return 0.0


def _name_signal(child_table, child_col, parent_table, parent_col) -> tuple[float, str]:
    try:
        from core.rag import relationships as legacy
        if _POSITIONAL.match(child_col) or _POSITIONAL.match(parent_col):
            return 0.0, ""          # positional names ("c03", "col_7") are equal by numbering, not by meaning
        return legacy.name_affinity(child_table, child_col, parent_table, parent_col)
    except Exception:  # noqa: BLE001 - names are one signal only
        return 0.0, ""


def _abbrev(a: str, b: str) -> bool:
    """`a` and `b` are one word, one an abbreviation of the other: the shorter is a prefix of at most 4 letters of the longer
    ('orig', 'mgr' is not a prefix), or the longer's consonant skeleton keeps the shorter's letters in order after the same first
    letter, with no vowel after the first letter ('mngr', 'prnt', 'lnkd', 'accnt', 'rf'). A plain prefix of 5 letters or more is a
    different word ('origin' is not 'original')."""
    a, b = a.lower(), b.lower()
    if a == b:
        return True
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    if len(short) < 2 or short[0] != long_[0]:
        return False
    if long_.startswith(short):
        return len(short) <= 4
    if any(ch in "aeiou" for ch in short[1:]):
        return False
    it = iter(long_[1:])
    return all(ch in it for ch in short[1:])


def _self_reference_name(table: str, column: str) -> bool:
    """'manager_ref', 'linked_account_ref', 'parent_id', 'up': every token is a self-reference word (parent, manager, linked,
    previous ...), a word of the table's own name, or a key marker, and at least one is a self-reference word. 'buildUpPlaySpeed'
    has other words and is not one."""
    try:
        from core.rag import lexicon, relationships as legacy
        toks = [t for t in lexicon.identifier_tokens(column) if t]
        own = set(lexicon.identifier_tokens(table)) | set(lexicon.expand_identifier(table))

        def like(t, words):
            return t in words or bool(set(lexicon.expand_identifier(t)) & words) or any(_abbrev(t, w) for w in words if len(w) >= 3)
        # a column word may ABBREVIATE a self-reference word ('mngr', 'prnt'), never extend one ('origin' is not 'orig')
        selfw = [t for t in toks if t in legacy.SELF_REF_TOKENS or set(lexicon.expand_identifier(t)) & legacy.SELF_REF_TOKENS
                 or any(len(t) < len(w) and _abbrev(t, w) for w in legacy.SELF_REF_TOKENS if len(w) >= 3)]
        rest = [t for t in toks if t not in selfw]
        ok = all(like(t, own) or t in legacy.KEYLIKE or any(_abbrev(t, k) for k in legacy.KEYLIKE) for t in rest)
        return bool(selfw) and ok
    except Exception:  # noqa: BLE001
        return False


def _role_qualified(child_col: str, parent_table: str) -> bool:
    """'eye_colour_id' -> colour, 'preferred_genre' -> genre, 'winning_aircraft' -> aircraft: after dropping key markers, the
    column's LAST word is the parent table's last word (singular, or an abbreviation of it); the words before it qualify the role."""
    try:
        from core.rag import lexicon, relationships as legacy
        ctoks = [t for t in lexicon.identifier_tokens(child_col) if t and t not in legacy.KEYLIKE and not any(_abbrev(t, k) for k in ("ref", "id"))]
        ttoks = [t for t in lexicon.identifier_tokens(parent_table) if t]
        if not ctoks or not ttoks:
            return False
        last, tlast = lexicon.singularize(ctoks[-1]), lexicon.singularize(ttoks[-1])
        return len(tlast) >= 3 and (last == tlast or (len(last) >= 2 and _abbrev(last, tlast)))
    except Exception:  # noqa: BLE001
        return False


def _strong_name(sig: tuple, child_col: str | None = None, parent_table: str | None = None) -> bool:
    if sig[0] >= STRONG_NAME and not any(w in sig[1] for w in _WEAK_NAME_REASONS):
        return True
    if child_col and parent_table and _role_qualified(child_col, parent_table):
        return True
    # an abbreviated reference ('dpt_rf' -> dprtmnt): the column's concept names the parent table and every other token of the
    # column is a key marker (ref, id, no, ...) or part of the parent's name - nothing else (a measure such as 'order_count' fails)
    m = re.match(r"concept: '([^']+)' and the parent", sig[1] or "")
    if not m or not child_col or not parent_table:
        return False
    try:
        from core.rag import lexicon, relationships as legacy
        table_tokens = set(legacy._table_token_set(parent_table)) | set(lexicon.identifier_tokens(parent_table)) \
            | set(lexicon.expand_identifier(parent_table))
        rest = []
        for tok in lexicon.identifier_tokens(child_col):
            if tok == m.group(1) or tok in table_tokens or set(lexicon.expand_identifier(tok)) & table_tokens:
                continue
            rest.append(tok)
        return all(t in legacy.KEYLIKE or any(_abbrev(t, k) for k in legacy.KEYLIKE) for t in rest)
    except Exception:  # noqa: BLE001
        return False


class _Values:
    def __init__(self, engine, ts):
        self.engine, self.ts, self.cache, self.sorted_cache = engine, ts, {}, {}

    def get(self, t, c):
        k = (t, c)
        if k not in self.cache:
            self.cache[k] = st.distinct_values(self.engine, t, c, self.ts[t]["columns"][c]["kind"])
        return self.cache[k]

    def sorted(self, t, c):
        k = (t, c)
        if k not in self.sorted_cache:
            self.sorted_cache[k] = sorted(self.get(t, c) or ())
        return self.sorted_cache[k]

    def release(self, t, c):
        self.cache.pop((t, c), None)
        self.sorted_cache.pop((t, c), None)


def _comparable(a: dict, b: dict) -> bool:
    # canonical digit text ('17', never '017') is profiled as kind 'integer' with stored_as_text: compared as integers
    if a["kind"] != b["kind"] or a["kind"] not in ("integer", "text"):
        return False
    try:
        # the ranges must overlap: a few orphan values outside the parent's range (integrity not enforced) must not hide a
        # reference; how many values lack a parent, and whether the child spans the parent's range, is decided by the evidence
        return a["min"] <= b["max"] and a["max"] >= b["min"]
    except TypeError:
        return False


def _creation(temporal: dict, t: str):
    return (temporal.get(t) or {}).get("creation")


def discover(engine, schema, *, stats: dict | None = None, temporal: dict | None = None, names: bool = True,
             report: dict | None = None) -> list[dict]:
    if not st.supported(engine):
        return []
    rep = report if report is not None else {}
    ts = stats if stats is not None else st.all_stats(engine, schema, rep)
    if stats is not None:
        for t, s in ts.items():
            for c, why in s.get("not_evaluated", []):
                rep.setdefault("columns_not_evaluated", []).append({"table": t, "column": c, "reason": why})
        for t, info in schema.tables.items():
            if info.get("kind", "table") == "table" and info.get("columns") and t not in ts:
                rep.setdefault("tables_not_evaluated", []).append({"table": t, "reason": "the table could not be profiled"})
    temporal = temporal if temporal is not None else temporal_engine.analyse(engine, schema, ts)
    keys = _keys(engine, schema, ts)
    vals = _Values(engine, ts)
    declared_fk = set()
    for t, info in schema.tables.items():
        for fk in info.get("foreign_keys") or []:
            # DATAPILOT's schema gives {"column", "ref_table", "ref_column"}; SQLAlchemy's raw form gives constrained_columns
            for c in ([fk["column"]] if fk.get("column") else []) + list(fk.get("constrained_columns") or []):
                declared_fk.add((t, c))
    poly = {}
    try:
        from core.rag import relationships as legacy
        poly = {t: legacy._polymorphic_columns(schema.tables[t]) for t in ts if t in schema.tables}
    except Exception:  # noqa: BLE001 - without the lexicon no column is treated as polymorphic
        poly = {}
    parent_cols = {(t, c) for t, k in keys.items() for c in k["single"]} | {(t, c) for t, k in keys.items() for p in k["composite"] for c in p}
    # ---- composite candidates (evidence collected now, decided after the single-column references: a first-column chain needs them)
    comp_cands = _composite_candidates(engine, ts, keys, vals, declared_fk, temporal)
    # ---- single-column references
    out = []
    pending = []
    line_numbers: dict = {}
    for ct, cs in ts.items():
        own_pk = keys[ct]["pk"] if keys[ct]["pk"] and len(keys[ct]["pk"]) == 1 else []
        for c, x in cs["columns"].items():
            if (ct, c) in declared_fk or x["kind"] not in ("integer", "text") or x["distinct"] < 1 or x.get("long_text"):
                continue
            single_value = x["distinct"] < MIN_CHILD_DISTINCT
            shared_pk = c in own_pk     # the table's own key can also be a reference (one-to-one extension, shared primary key)
            if c in poly.get(ct, set()):
                continue
            cands = [(pt, pc) for pt, k in keys.items() for pc in k["single"]
                     if not (pt == ct and pc == c) and _comparable(x, ts[pt]["columns"][pc])]
            if single_value and names:
                # one value proves nothing by itself: only candidates its name points to, and at most 'probable'
                cands = [(pt, pc) for pt, pc in cands if pt != ct and _strong_name(_name_signal(ct, c, pt, pc), c, pt)]
            elif single_value:
                cands = []
            if not cands:
                continue
            if x["kind"] == "integer" and x["min"] == 1:
                if ct not in line_numbers:
                    line_numbers[ct] = _line_numbers(engine, ct, cs)
                if c in line_numbers[ct]:
                    continue
            cv = vals.get(ct, c)
            if not cv:
                continue
            scored = []
            for pt, pc in cands:
                pv = vals.get(pt, pc)
                if not pv:
                    continue
                ev = _evidence(engine, ct, c, cv, pt, pc, pv, temporal, keys, names, nonnull=x["nonnull"], srt=vals.sorted(pt, pc))
                if ev is not None and shared_pk and (ev["self"] or (not _strong_name(ev["name"]) and not ev["specific"])
                                                     or len(cv) >= len(pv)):
                    # a key that is also a reference needs the name or a specific containment to say so, and the extension must
                    # cover a proper subset of the parent's keys: with equal key sets the direction cannot be read from the data
                    continue
                if ev is not None:
                    if single_value:
                        ev["single_value"] = True
                    scored.append(ev)
            if scored:
                pending.append((ct, c, x, scored))
            if (ct, c) not in parent_cols:
                vals.release(ct, c)
    calibration = _name_calibration(pending)
    rep.setdefault("name_calibration", calibration)
    for ct, c, x, scored in pending:
        out.extend(_decide(ct, c, x, _apply_calibration(scored, calibration)))
    out = _extensions_to_roots(out, keys, vals)
    # ---- references over wide keys (3-4 columns): every child column contained in its key column, the tuples in the key's tuples
    for cand in _wide_candidates(engine, ts, keys, vals, declared_fk):
        rec = _wide_record(cand, calibration)
        out.append(rec)
        if rec["engine_class"] == "confirmed":
            ct, rest = rec["child_table"], set(rec["child_columns"][1:])
            out = [r for r in out if r.get("child_columns") or not (r["child_table"] == ct and r["child_column"] in rest)]
    # ---- composite decisions; an accepted composite owns its second column (its single-column readings are dropped)
    singles = {(r["child_table"], r["child_column"]): r for r in out if r["engine_class"] == "confirmed"}
    for cand in comp_cands:
        # a parent key made of two established references to other tables (acct_hldr (acct_id, cust_id) over dense ids, where the
        # pre-candidate association test cannot prove specificity) is an association: a child pair found there is a consistency
        # fact, and the child's columns stay single references to the roots
        if all(((cand["pt"], k) in declared_fk) or ((cand["pt"], k) in singles and singles[(cand["pt"], k)]["parent_table"] != cand["pt"])
               for k in cand["pcols"]):
            continue
        rec = _composite_record(engine, cand, singles, ts, vals, keys, calibration)
        if not rec:
            continue
        out.append(rec)
        if rec["engine_class"] == "confirmed":
            ct, (a, b) = rec["child_table"], rec["child_columns"]
            out = [r for r in out if r.get("child_columns") or not (r["child_table"] == ct and r["child_column"] == b)]
            # the composite's first column refers to what the parent key's first column refers to: a single-column reading of
            # it that names another table (an alternate key of a sibling entity with the same identifiers) is dropped
            up = singles.get((rec["parent_table"], rec["parent_columns"][0]))
            k1v = vals.get(rec["parent_table"], rec["parent_columns"][0]) or set()

            def fits(r):
                if up:
                    return (r["parent_table"], r["parent_column"]) == (up["parent_table"], up["parent_column"])
                # without a known parent of the key's first column: the reading must at least hold all of that column's values
                sv = vals.get(r["parent_table"], r["parent_column"])
                return bool(sv) and k1v <= sv
            out = [r for r in out if r.get("child_columns") or not (r["child_table"] == ct and r["child_column"] == a) or fits(r)]
    for r in out:
        if r["engine_class"] in ("confirmed", "probable") and not r.get("child_columns"):
            het = _heterogeneous(engine, ts, vals, r, keys)
            if het:
                r["engine_class"], r["confidence"] = "rejected", 0.1
                r["evidence"].append(het)
                r["validation"]["status"] = "rejected: polymorphic"
        if r["engine_class"] in ("confirmed", "probable"):
            validate(engine, schema, r)
    return out


def _composite_candidates(engine, ts, keys, vals, declared_fk, temporal) -> list:
    out = []
    for pt, k in keys.items():
        for (k1, k2) in k["composite"]:
            if _association(engine, ts, keys, vals, pt, k1, k2):
                # both key columns refer to other tables' keys (account_holder (account_id, customer_id)): an association table.
                # A child row whose pair appears there is a consistency fact; its columns are tested as single references
                continue
            pk1, pk2 = ts[pt]["columns"][k1], ts[pt]["columns"][k2]
            ppairs = None
            for ct, cs in ts.items():
                ccols = [c for c, x in cs["columns"].items() if x["kind"] in ("integer", "text") and x["nonnull"] and not x.get("long_text")]
                for a in ccols:
                    if (ct, a) in declared_fk or not _comparable(cs["columns"][a], pk1):
                        continue
                    if ct == pt and a in (k1, k2):
                        continue            # a pair through the key's own columns is the key itself, not a reference to it
                    for b in ccols:
                        if b == a or not _comparable(cs["columns"][b], pk2) or (ct == pt and b in (k1, k2)):
                            continue
                        va, vb, p1, p2 = vals.get(ct, a), vals.get(ct, b), vals.get(pt, k1), vals.get(pt, k2)
                        if None in (va, vb, p1, p2) or not va <= p1 or not vb <= p2 or len(va) < 2 or len(vb) < 2:
                            continue
                        if ppairs is None:
                            ppairs = st.distinct_pairs(engine, pt, k1, k2, (pk1["kind"], pk2["kind"])) or set()
                        cpairs = st.distinct_pairs(engine, ct, a, b, (cs["columns"][a]["kind"], cs["columns"][b]["kind"]))
                        if not cpairs or len(cpairs) < 10 or not cpairs <= ppairs:
                            continue
                        out.append({"ct": ct, "cols": (a, b), "pt": pt, "pcols": (k1, k2), "cpairs_n": len(cpairs),
                                    "ppairs_n": len(ppairs), "spec": _pair_specificity(cpairs, ppairs),
                                    "temporal": _composite_temporal(engine, ct, (a, b), pt, (k1, k2), temporal),
                                    "key_source": keys[pt]["source"]})
    return out


def _tuple_specificity(ctuples: set, ptuples: set) -> float:
    """The pair rule for n columns: the first column by the unary rule, then each further column inside the keys of its group (the
    parent tuples sharing the previous columns), drawn from the child's own range of that column."""
    if not ctuples:
        return 0.0
    n = len(next(iter(ctuples)))
    s = _specificity({t[0] for t in ctuples}, {t[0] for t in ptuples})
    if s == float("-inf"):
        return s
    for i in range(1, n):
        groups: dict = {}
        for t in ptuples:
            groups.setdefault(t[:i], []).append(t[i])
        vals_i = [t[i] for t in ctuples]
        if not all(isinstance(v, int) for v in vals_i):
            if _specificity(set(vals_i), {t[i] for t in ptuples}) == float("-inf"):
                return float("-inf")
            continue
        lo, hi = min(vals_i), max(vals_i)
        u = hi - lo + 1
        srt = {g: sorted(v) for g, v in groups.items()}
        for t in ctuples:
            g = srt.get(t[:i]) or []
            m = bisect.bisect_right(g, hi) - bisect.bisect_left(g, lo)
            if m > 0:
                s += math.log10(min(1.0, m / u))
    return s


def _wide_candidates(engine, ts, keys, vals, declared_fk) -> list:
    import itertools
    out = []
    for pt, k in keys.items():
        for key in k.get("wide") or []:
            pkinds = [ts[pt]["columns"][kc]["kind"] for kc in key]
            ptuples = None
            for ct, cs in ts.items():
                per_col = []
                for kc, kind in zip(key, pkinds):
                    pv = vals.get(pt, kc)
                    opts = []
                    for c, x in cs["columns"].items():
                        if (ct, c) in declared_fk or x["kind"] != kind or x.get("long_text") or x["distinct"] < 2 or (ct == pt and c in key):
                            continue
                        if not _comparable(x, ts[pt]["columns"][kc]):
                            continue
                        cv = vals.get(ct, c)
                        if cv and pv and cv <= pv:
                            opts.append(c)
                    # the same column name first, then the others (no name needed: names only order the tries)
                    opts.sort(key=lambda c: (c.lower() != kc.lower(), c))
                    per_col.append(opts[:WIDE_PER_COLUMN])
                if not all(per_col):
                    continue
                tried = 0
                for combo in itertools.product(*per_col):
                    if len(set(combo)) < len(combo):
                        continue
                    tried += 1
                    if tried > WIDE_TUPLES:
                        break
                    if ptuples is None:
                        ptuples = st.distinct_tuples(engine, pt, list(key), pkinds) or set()
                    ctuples = st.distinct_tuples(engine, ct, list(combo), pkinds)
                    if not ctuples or len(ctuples) < 10 or not ctuples <= ptuples:
                        continue
                    own = keys.get(ct) or {}
                    same_grain = set(combo) == set(own.get("pk") or [])
                    out.append({"ct": ct, "cols": tuple(combo), "pt": pt, "pcols": tuple(key), "n": len(ctuples), "pn": len(ptuples),
                                "spec": _tuple_specificity(ctuples, ptuples), "same_grain": same_grain,
                                "key_source": k["source"]})
    return out


def _wide_record(cand, calibration: dict | None) -> dict:
    ct, cols, pt, pcols = cand["ct"], list(cand["cols"]), cand["pt"], list(cand["pcols"])
    pos, support = [], []
    if cand["spec"] <= SPECIFIC_LOG10 and not cand["same_grain"]:
        pos.append("specific tuple containment")
        support.append("the column tuples are not contained in the parent's key tuples by chance " + (
            "(distinct code-like values)" if cand["spec"] == float("-inf") else f"(probability about 10^{round(cand['spec'])})"))
    if ct != pt and not cand["same_grain"] and (calibration or {}).get("state", "calibrated") != "uncalibrated" and \
            all(_strong_name(_name_signal(ct, a, pt, b), a, pt) or a.lower() == b.lower() for a, b in zip(cols, pcols)):
        pos.append("name agreement on every column")
    if cand["same_grain"]:
        support.append(f"{ct} and {pt} are keyed by the same columns (same grain): siblings, not one referring to the other")
    cls = "confirmed" if pos else "unestablished"
    evidence = [f"all {cand['n']} distinct ({', '.join(cols)}) tuples of {ct} exist as ({', '.join(pcols)}) in {pt} "
                f"({cand['key_source']} key)"] + support
    if not pos:
        evidence.append("the tuples fit the key, but nothing rules out a coincidence: not established - a hypothesis, never a join path")
    cov = cand["n"] / max(1, cand["pn"])
    return {"kind": "inferred", "type": "composite", "child_table": ct, "child_column": cols[0], "parent_table": pt, "parent_column": pcols[0],
            "child_columns": cols, "parent_columns": pcols, "extra_pairs": [[a, b] for a, b in zip(cols[1:], pcols[1:])],
            "confidence": 0.9 if pos else 0.3, "containment": 1.0, "evidence": evidence, "ambiguous": not pos, "alternatives": [],
            "strength": "strong" if pos else "weak", "cardinality": "many-to-one", "engine_class": cls,
            "engine_evidence": {"coverage": round(cov, 4), "specificity_log10": cand["spec"] if cand["spec"] != float("-inf") else -999.0,
                                "sources": ["tuple containment"] + pos},
            "validation": {"method": "exact distinct-tuple containment", "child_values_checked": cand["n"], "containment": 1.0,
                           "coverage": round(cov, 4), "status": "validated against data"},
            "provenance": {"source": "inferred", "algorithm": "discovery-engine-v3", "mode": "composite"}}


def _composite_temporal(engine, ct, cols, pt, pcols, temporal):
    cc, pcd = _creation(temporal, ct), _creation(temporal, pt)
    if not (cc and pcd):
        return None
    r = _temporal_test(engine, ct, list(cols), cc, pt, list(pcols), pcd)
    return {**r, "child_event": cc, "parent_event": pcd} if r else None


DATA_SOURCES = ("specific containment", "temporal order")


def _name_calibration(pending: list) -> dict:
    """Do this schema's names agree with its data? Among the references the DATA establishes on its own (specific containment,
    permutation-valid date order, hierarchy), count those whose column also names the same parent; and count name claims the data
    contradicts (a strong name to a parent while the data argues against it and nothing in the data supports it).
      calibrated   - at least 3 data-established references, at least half of them named consistently, no contradicted name:
                     a strong name may establish a reference on its own
      unverified   - too few data-established references to tell: a name alone gives at most 'probable' (never a join path)
      uncalibrated - the names do not follow the data (generic names on data-proven references, or names the data contradicts):
                     names only rank candidates"""
    established, named, claims, contradicted = 0, 0, 0, 0
    for _ct, _c, _x, scored in pending:
        data_backed = [e for e in scored if set(e["pos"]) & set(DATA_SOURCES) and not e["neg"]]
        named_cands = [e for e in scored if "name agreement" in e["pos"]]
        if data_backed:
            best = max(data_backed, key=lambda e: e["score"])
            established += 1
            # the name agrees with the data when it names the data's parent, or the root whose keys contain the data's parent's keys
            # (the data points to an extension table, the name to the entity it extends)
            if "name agreement" in best["pos"] or any(e["_pv"] >= best["_pv"] for e in named_cands) or best["name"][0] > 0 \
                    or not _nameless(_c):
                named += 1
        if named_cands:
            claim = max(named_cands, key=lambda e: e["score"])       # the parent this column's name points to
            claims += 1
            # only structural contradictions count (a copy of the row's key, a second numbering); a skewed or partial use of the
            # parent's keys is normal for real references and says nothing about whether the name is right
            if len(claim["neg"]) > claim.get("soft_neg", 0) and not set(claim["pos"]) & set(DATA_SOURCES):
                contradicted += 1
    # 95 % Wilson bounds instead of raw ratios: one unrecognised name among three references must not flip a database
    agree_lo, agree_hi = _wilson(named, established)
    contra_lo, _contra_hi = _wilson(contradicted, claims)
    if (established and agree_hi < 0.5) or (claims and contra_lo > 0.25):
        state = "uncalibrated"
    elif established and agree_lo >= 0.5:
        state = "calibrated"
    else:
        state = "unverified"      # too few data-proven references to tell: names are used, the state is reported
    return {"state": state, "data_established": established, "also_named": named, "name_claims": claims,
            "names_contradicted": contradicted}


def _nameless(column: str) -> bool:
    """A column name that says nothing about what it holds: positional (c03, col_7) or made only of generic words (attr, val, key,
    sort, group, legacy, num, code, ref ...) and digits."""
    try:
        from core.rag import lexicon, relationships as legacy
        if _POSITIONAL.match(column) or legacy._is_opaque(column):
            return True
        generic = legacy.KEYLIKE | legacy.COLUMN_MARKERS | {"val", "value", "sort", "group", "legacy", "misc", "extra", "tmp", "temp", "x",
                                                            "data", "info", "item", "field", "attr", "ext", "ref", "code"}
        toks = [t for t in lexicon.split_words(column) if t and not t.isdigit()]
        return bool(toks) and all(t in generic for t in toks)
    except Exception:  # noqa: BLE001
        return False


def _wilson(k: int, n: int, z: float = 1.96) -> tuple:
    if not n:
        return 0.0, 1.0
    ph = k / n
    den = 1 + z * z / n
    centre = (ph + z * z / (2 * n)) / den
    half = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / den
    return max(0.0, centre - half), min(1.0, centre + half)


def _apply_calibration(scored: list, calibration: dict) -> list:
    """Uncalibrated names (the schema's data-proven references carry names that say nothing) only rank candidates. Otherwise a
    strong name establishes, and a skewed or partial use of the parent's keys (distribution / range) does not block it."""
    out = []
    for e in scored:
        if "name agreement" in e["pos"]:
            e = dict(e)
            if calibration["state"] == "uncalibrated":
                e["pos"] = [p for p in e["pos"] if p != "name agreement"]
                e["weak"] = list(e["weak"]) + ["name agreement (names in this database do not follow its data)"]
            elif e.get("soft_neg"):
                soft = [n for n in e["neg"] if "key range" in n]
                e["neg"] = [n for n in e["neg"] if n not in soft]
                e["weak"] = list(e["weak"]) + soft
                e["support"] = list(e["support"]) + ["the name agrees; the uneven use of the parent's keys is usage, not a contradiction"]
        out.append(e)
    return out


def _extensions_to_roots(out: list, keys: dict, vals) -> list:
    """A reference whose parent column is itself an established reference into a larger key is a reference through an extension
    table (one row per root entity: advisor.s_id -> student.id): the child refers to the root entity. Its record is moved to the root
    key, keeping its evidence (the specific containment in the extension's identifiers is evidence about the root's identifiers)."""
    conf = {(r["child_table"], r["child_column"]): r for r in out
            if r["engine_class"] == "confirmed" and not r.get("child_columns")}
    for r in out:
        if r.get("child_columns") or r["engine_class"] not in ("confirmed", "probable"):
            continue
        up = conf.get((r["parent_table"], r["parent_column"]))
        if not up or (up["parent_table"], up["parent_column"]) == (r["child_table"], r["child_column"]):
            continue
        root_t, root_c = up["parent_table"], up["parent_column"]
        if root_c not in (keys.get(root_t) or {}).get("single", []):
            continue
        ext_v, root_v = vals.get(r["parent_table"], r["parent_column"]), vals.get(root_t, root_c)
        if not ext_v or not root_v or not ext_v < root_v:
            continue
        via = f"{r['parent_table']}.{r['parent_column']}"
        r["parent_table"], r["parent_column"] = root_t, root_c
        r["evidence"].append(f"its values are identifiers of {via}, an extension of {root_t} (one row per {root_t} record): the "
                             f"reference is to {root_t}.{root_c}")
        r["alternatives"] = sorted(set(r.get("alternatives") or []) | {via})
    return out


def _heterogeneous(engine, ts: dict, vals, rec: dict, keys: dict | None = None) -> str | None:
    """A reference column whose values, split by a low-cardinality column of the same table (2..8 values: a type / kind column),
    are distributed in clearly different ways over the parent's keys is a POLYMORPHIC reference (the kind decides which table each
    value points to): one group that is not a sample of the parent's keys (KS test, >= 30 values) while the whole column is."""
    ct, c, pt, pc = rec["child_table"], rec["child_column"], rec["parent_table"], rec["parent_column"]
    pv = vals.get(pt, pc)
    if not pv:
        return None
    srt = vals.sorted(pt, pc)
    kind = ts[ct]["columns"][c]["kind"]
    for d, x in ts[ct]["columns"].items():
        if d == c or x["kind"] != "text" or not 2 <= x["distinct"] <= 8:
            continue
        try:
            rows = st.run(engine, st.limit(engine, f"SELECT DISTINCT {st.q(engine, d)}, {st.q(engine, c)} FROM {st.q(engine, ct)} WHERE "
                                                   f"{st.q(engine, c)} IS NOT NULL AND {st.q(engine, d)} IS NOT NULL", 200_000))
        except Exception:  # noqa: BLE001
            continue
        groups: dict = {}
        for g, v in rows:
            groups.setdefault(g, set()).add(st.norm(v, kind))
        for g, gv in groups.items():
            inside = [v for v in gv if v in pv]
            if len(inside) < 30:
                continue
            ks = _ks_uniform([bisect.bisect_left(srt, v) / max(1, len(srt) - 1) for v in inside])
            if ks <= max(KS_INVALID, 1.36 / math.sqrt(len(inside)) + 0.1):
                continue
            # a group concentrated in part of the parent's keys is common in real data (codes ordered by region, ids by time);
            # it is a polymorphic reference only when the group is a good sample of ANOTHER table's keys - it points there
            for qt, k in (keys or {}).items():
                for qc in k.get("single", []):
                    if (qt, qc) == (pt, pc) or qt == ct or ts[qt]["columns"][qc]["kind"] != kind:
                        continue
                    qv = vals.get(qt, qc)
                    if not qv or len(qv) >= len(pv) or sum(1 for v in gv if v in qv) < 0.98 * len(gv):
                        continue
                    qs = vals.sorted(qt, qc)
                    # the other key must hold the group SPECIFICALLY: a dense id range contains any small numbers
                    if _specificity({v for v in gv if v in qv}, qv, qs) > SPECIFIC_LOG10:
                        continue
                    qks = _ks_uniform([bisect.bisect_left(qs, v) / max(1, len(qs) - 1) for v in gv if v in qv])
                    if qks <= max(KS_INVALID, 1.36 / math.sqrt(len(gv)) + 0.1):
                        return (f"the values of {ct}.{c} for {d} = {str(g)[:40]!r} are not a sample of {pt}'s keys (KS {round(ks, 2)}) but "
                                f"are a sample of {qt}.{qc} (KS {round(qks, 2)}): {d} decides what {c} refers to (a polymorphic "
                                f"reference), so it is not an unconditional reference to {pt}")
    return None


def assess_pair(engine, schema, ct: str, c: str, pt: str, pc: str, *, stats: dict, temporal: dict, keys: dict | None = None,
                names: bool = True) -> dict:
    """The engine's evidence test for ONE given reference (e.g. a record of the existing inference the engine did not produce):
    {"status": accepted|unestablished|rejected|untested, "reason"}. Untested when the columns cannot be read exactly."""
    keys = keys if keys is not None else _keys(engine, schema, stats)
    try:
        x, px = stats[ct]["columns"][c], stats[pt]["columns"][pc]
    except KeyError:
        return {"status": "untested", "reason": "column statistics unavailable"}
    if x["kind"] not in ("integer", "text") or px["kind"] != x["kind"]:
        return {"status": "untested", "reason": "value kinds are not comparable exactly"}
    cv, pv = st.distinct_values(engine, ct, c, x["kind"]), st.distinct_values(engine, pt, pc, px["kind"])
    if not cv or not pv:
        return {"status": "untested", "reason": "too many distinct values to test exactly"}
    if not px["unique"]:
        return {"status": "rejected", "reason": f"{pt}.{pc} is not unique: a join would multiply {ct} rows"}
    keys = dict(keys)
    keys.setdefault(pt, {"source": "unique in the data"})
    if "source" not in keys[pt] or keys[pt]["source"] is None:
        keys[pt] = {**keys[pt], "source": "unique in the data"}
    ev = _evidence(engine, ct, c, cv, pt, pc, pv, temporal, keys, names, nonnull=x["nonnull"])
    if ev is None:
        return {"status": "rejected", "reason": f"more than {round(ORPHAN_TOLERANT * 100)}% of the values of {ct}.{c} have no parent key"}
    if ev["neg"] and not ev["pos"]:
        return {"status": "rejected", "reason": ev["neg"][0]}
    if not ev["pos"]:
        return {"status": "unestablished", "reason": "contained, but nothing in the data rules out a coincidence of value ranges"}
    return {"status": "accepted", "reason": "established by " + ", ".join(ev["pos"])}


def validate(engine, schema, rec: dict) -> dict:
    """Exact check of an accepted relationship on the rows (bounded, read-only), before it is offered as a join path:
    child rows and unmatched (orphan) rows, rows per parent (cardinality), duplicate parent keys (a join from the child would
    multiply its rows), and for composite keys the uniqueness of the parent's column pair. Duplicate parent keys reject the
    relationship; more than ORPHAN_TOLERANT orphan rows downgrade 'confirmed' to 'probable'."""
    q = lambda n: st.q(engine, n)  # noqa: E731
    ct, pt = rec["child_table"], rec["parent_table"]
    cc = rec.get("child_columns") or [rec["child_column"]]
    pc = rec.get("parent_columns") or [rec["parent_column"]]
    notnull = " AND ".join(f"{q(c)} IS NOT NULL" for c in cc)
    child = "(" + st.limit(engine, f"SELECT {', '.join(q(c) for c in cc)} FROM {q(ct)} WHERE {notnull}", VALIDATION_ROWS) + ") c"
    try:
        # IN (SELECT ...) is materialised once as a temporary index (a correlated NOT EXISTS scans an unindexed parent per row)
        lhs = f"c.{q(cc[0])}" if len(cc) == 1 else "(" + ", ".join(f"c.{q(a)}" for a in cc) + ")"
        has_parent = f"{lhs} IN (SELECT {', '.join(q(b) for b in pc)} FROM {q(pt)})"
        n, orphans = st.run(engine, f"SELECT COUNT(*), SUM(CASE WHEN {has_parent} THEN 0 ELSE 1 END) FROM {child}", timeout=30)[0]
        dup = st.run(engine, f"SELECT COUNT(*) FROM (SELECT 1 FROM {q(pt)} WHERE {' AND '.join(f'{q(b)} IS NOT NULL' for b in pc)} "
                             f"GROUP BY {', '.join(q(b) for b in pc)} HAVING COUNT(*) > 1)", timeout=30)[0][0]
        # rows per parent, over the rows that have a parent (orphans belong to no parent)
        mx, nd = st.run(engine, f"SELECT MAX(k), COUNT(*) FROM (SELECT COUNT(*) AS k FROM {child} WHERE {has_parent} "
                                f"GROUP BY {', '.join('c.' + q(a) for a in cc)})", timeout=30)[0]
    except Exception as exc:  # noqa: BLE001 - not validated: never offered as confirmed
        rec["validation"]["status"] = f"not validated ({type(exc).__name__})"
        if rec["engine_class"] == "confirmed":
            rec["engine_class"], rec["confidence"] = "probable", 0.6
        return rec
    n, orphans, mx, nd = int(n or 0), int(orphans or 0), int(mx or 0), int(nd or 0)
    v = rec["validation"]
    v.update({"child_rows_checked": n, "complete": n < VALIDATION_ROWS, "orphan_rows": orphans,
              "orphan_share": round(orphans / n, 4) if n else 0.0, "parent_duplicate_keys": int(dup or 0),
              "max_child_rows_per_parent": mx, "avg_child_rows_per_parent": round(n / nd, 2) if nd else 0.0,
              "join_multiplies_child_rows": bool(dup)})
    rec["cardinality"] = "one-to-one" if mx == 1 else "many-to-one"
    if dup:
        rec["engine_class"], rec["confidence"] = "rejected", 0.1
        rec["evidence"].append(f"{dup} parent key values occur more than once: joining would multiply {ct} rows")
        v["status"] = "rejected by validation"
    elif n and orphans > ORPHAN_TOLERANT * n:
        if rec["engine_class"] == "confirmed":
            rec["engine_class"], rec["confidence"] = "probable", 0.6
        rec["evidence"].append(f"{orphans} of {n} child rows ({round(100 * orphans / n, 1)}%) have no parent row")
        v["status"] = "validated; referential integrity not enforced"
    else:
        v["status"] = "validated on the rows"
    return rec


def _evidence(engine, ct, c, cv, pt, pc, pv, temporal, keys, names, nonnull: int = 0, srt: list | None = None) -> dict | None:
    orphans = len(cv - pv)
    if orphans > ORPHAN_GAP_MAX * len(cv):
        return None
    srt = srt if srt is not None else sorted(pv)
    inside = cv & pv
    spec = _specificity(inside, pv, srt)
    if orphans and spec < 0 and all(isinstance(v, int) for v in cv):
        # with values outside the key set, chance predicts a share m / u of the child's values inside (m keys in the child's
        # own range of u values): a containment no better than that share is what a coincidence produces - no evidence
        lo, hi = min(cv), max(cv)
        chance = (bisect.bisect_right(srt, hi) - bisect.bisect_left(srt, lo)) / max(1, hi - lo + 1)
        if chance >= (1 - orphans / len(cv)) - 0.05:
            spec = 0.0
    specific = spec <= SPECIFIC_LOG10 and len(inside) >= MIN_SPECIFIC_VALUES
    if orphans > ORPHAN_TOLERANT * len(cv) and not specific:
        return None
    ev = {"parent_table": pt, "parent_column": pc, "containment": round(1 - orphans / len(cv), 4), "orphan_values": orphans,
          "orphan_gap": orphans > ORPHAN_TOLERANT * len(cv),
          "coverage": round(len(inside) / len(pv), 4), "child_distinct": len(cv), "parent_keys": len(pv), "self": pt == ct,
          "parent_key_source": keys[pt]["source"], "parent_is_pk": (keys[pt].get("pk") or []) == [pc],
          "pos": [], "neg": [], "weak": [], "support": [],
          "specificity_log10": spec if spec != float("-inf") else -999.0, "specific": specific, "_pv": pv}
    ranks = [bisect.bisect_left(srt, v) / max(1, len(srt) - 1) for v in inside]
    ev["ks"] = round(_ks_uniform(ranks), 4)
    if specific:
        ev["pos"].append("specific containment")
        ev["support"].append("the containment is specific: a value set like this one is not contained in the parent's keys by "
                             "chance " + ("(distinct code-like values)" if spec == float("-inf")
                                          else f"(probability about 10^{round(spec)})"))
    if orphans:
        ev["support"].append(f"{orphans} distinct values have no parent key (referential integrity not enforced)")
    # range and distribution: evidence against a reference only where a coincidence is not already ruled out
    ev["range_share"] = None
    if inside and isinstance(next(iter(inside)), int) and srt:
        ev["range_share"] = round((max(inside) - min(inside) + 1) / max(1, srt[-1] - srt[0] + 1), 4)
    ks_limit = max(KS_INVALID, 1.36 / math.sqrt(max(1, len(ranks))) + 0.1)
    # values at the start of the key range (the child's smallest value among the first keys): the shape of small counts,
    # coordinates and codes 1..k inside a dense id range. A narrow block elsewhere (a reference to recent parents) is usage, not
    # evidence against a reference
    anchored = bool(inside) and isinstance(next(iter(inside)), int) and srt and \
        bisect.bisect_left(srt, min(inside)) <= max(2, int(0.01 * len(srt)))
    ev["anchored_low"] = anchored
    if not specific and pt != ct and anchored:
        if ev["range_share"] is not None and ev["range_share"] < RANGE_SHARE_MIN:
            ev["neg"].append(f"the values span only {round(ev['range_share'] * 100)}% of the parent's key range: a measure or a "
                             "subset, not shown to be a reference")
            ev["soft_neg"] = ev.get("soft_neg", 0) + 1
        elif len(ranks) >= MIN_SPECIFIC_VALUES and ev["ks"] > ks_limit:
            ev["neg"].append(f"the values sit in a narrow part of the parent's key range (KS distance {ev['ks']}): not a sample "
                             "of its keys")
            ev["soft_neg"] = ev.get("soft_neg", 0) + 1
    # temporal order
    cc, pcd = _creation(temporal, ct), _creation(temporal, pt)
    ev["temporal"] = None
    if cc and pcd:
        r = _temporal_test(engine, ct, [c], cc, pt, [pc], pcd)
        if r:
            ev["temporal"] = {**r, "child_event": cc, "parent_event": pcd}
            # positive only: a date that is not the record's creation (a load date, a last update, a staff member hired after the
            # event) breaks the order for true references, so a broken order is no evidence against a reference
            if r["share_not_before"] >= TEMPORAL_OK and r["shuffled_share"] <= r["share_not_before"] - TEMPORAL_GAP:
                ev["pos"].append("temporal order")
    # self-references
    if pt == ct:
        if _identity_share(engine, ct, c, pc) > 0.5:
            ev["neg"].append(f"{c} equals the row's own key {pc} in most rows: a copy of the key, not a reference")
            ev["hard_neg"] = True
        elif len(cv) == nonnull and ev["coverage"] >= 0.99:
            # every row's value is distinct and every key is used once: a second numbering of the same rows, not a reference
            ev["neg"].append(f"{c} is unique and covers all keys of {pc}: an alternate numbering of the rows, not a reference")
            ev["hard_neg"] = True
        else:
            fr = _forest(engine, ct, c, pc)
            ev["forest"] = fr
            # structure only SUPPORTS a self-reference (ranking, explanation): forests without cycles and references rising with the
            # row's key also arise from small measures and from row order, so they never establish one on their own
            if fr and fr["cycles"] == 0 and fr["null_roots_with_children"] > 0:
                ev["weak"].append("hierarchy-shaped (forest with NULL roots)")
                ev["support"].append(f"following {c} from every row ends at a root row (NULL reference) without a cycle")
            elif fr and fr["cycles"]:
                ev["support"].append(f"following {c} runs into {fr['cycles']} cycle(s): not a hierarchy")
    # names: a strong name establishes; a weak one only ranks. Columns of one table share the entity's stem: no self evidence
    ev["name"] = _name_signal(ct, c, pt, pc) if names else (0.0, "")
    if pt == ct and ev["name"][1] in ("identical column name", "same column stem"):
        ev["name"] = (0.0, "")
    if pt == ct and names and _self_reference_name(ct, c):
        ev["pos"].append("name agreement")
        ev["name"] = (0.6, f"'{c}' reads as a reference to another {ct} row")
    if ev["name"][1]:
        if _strong_name(ev["name"], c, pt) and pt != ct:
            ev["pos"].append("name agreement")
        else:
            ev["weak"].append("name: " + ev["name"][1])
    # saturation: n child rows spread over N parent keys are expected to use 1 - exp(-n/N) of them
    expected = 1 - math.exp(-max(1, nonnull) / max(1, len(pv)))
    ev["coverage_deficit"] = round(max(0.0, expected - ev["coverage"]), 4)
    score = 1.5 * ev["coverage"] - 3.0 * ev["ks"] - 5.0 * ev["coverage_deficit"] + 2.5 * ev["name"][0]
    if "temporal order" in ev["pos"]:
        score += 2.0
    if keys[pt]["source"] == "declared":
        score += 0.3
    if specific:
        score += 2.0
    score -= 2.0 * len(ev["neg"])
    ev["score"] = round(score, 3)
    ev["contradictions"] = ev["neg"]          # (name kept for callers of the v2 format)
    return ev


def _nested_roots(valid: list) -> list:
    """Of candidate parents whose key sets are nested SPECIFICALLY (an extension table whose keys are a non-coincidental subset of
    another table's keys - frpm.CDSCode inside schools.CDSCode), the reference goes to the root, the table whose identifiers define
    the space. Dense 1..N ranges are never 'specifically' nested, so the rule cannot fire on coincidental integer containment."""
    keep = []
    for e in valid:
        root = None
        for o in valid:
            if o is e or not e["_pv"] < o["_pv"]:
                continue
            if _specificity(e["_pv"], o["_pv"]) <= SPECIFIC_LOG10 and len(e["_pv"]) >= 10:
                root = o
                break
        if root is None:
            keep.append(e)
        else:
            e.setdefault("nested_in", f"{root['parent_table']}.{root['parent_column']}")
    return keep or valid


def _same_identifier(cands: list) -> list:
    """Two keys of ONE table with the same value set identify the same rows: the reference is to that entity, read through its
    primary key (the other key is recorded as equivalent, not as a competing parent)."""
    out = []
    for e in sorted(cands, key=lambda e: not e.get("parent_is_pk")):
        twin = next((o for o in out if o["parent_table"] == e["parent_table"] and o["_pv"] == e["_pv"]), None)
        if twin is None:
            out.append(e)
        else:
            twin["support"].append(f"{e['parent_table']}.{e['parent_column']} holds the same identifiers")
    return out


def _drop_extensions(cands: list) -> tuple:
    """Candidate A is an extension of candidate B when A's keys are a proper subset of B's and A's key column has B's key column
    name: an extension table keyed by its root's identifier (film_category.film_id inside film.film_id). The reference is to the
    root B. Without the same name the nesting alone is coincidence-prone (dense 1..n inside 1..m) and stays a tie."""
    drop = []
    for a in cands:
        for b in cands:
            if a is b or not a["_pv"] < b["_pv"]:
                continue
            # an extension is keyed by its root's own identifier: the same key column name. A key column that merely names the
            # other table (trips.trip_id vs trip_legs.leg_id) is a different identifier whose dense range happens to contain it
            same = a["parent_column"].lower() == b["parent_column"].lower()
            if same:
                a.setdefault("nested_in", f"{b['parent_table']}.{b['parent_column']}")
                drop.append(a)
                break
    keep = [e for e in cands if e not in drop]
    return (keep or cands), [e for e in drop if keep]


def _decide(ct, c, x, scored: list) -> list:
    # a structural contradiction (a copy or a second numbering of the row's own key) outweighs any positive source
    # more strong evidence against than for (a name, but a narrow range AND random dates) is not an established reference
    established = [e for e in scored if e["pos"] and not e.get("hard_neg") and len(e["neg"]) <= len(e["pos"])]
    if not established:
        clean = [e for e in scored if not e["neg"]]
        if not clean:
            # every candidate is contradicted: the best one is recorded as rejected (a visible decision, not a silent loss)
            best = max(scored, key=lambda e: (-len(e["neg"]), e["score"]))
            return [_record(ct, c, x, best, "rejected", [o for o in scored if o is not best][:3])]
        clean.sort(key=lambda e: -e["score"])
        tied = [e for e in clean if clean[0]["score"] - e["score"] < MARGIN]
        if len(tied) > 1:
            return [_record(ct, c, x, e, "ambiguous", [o for o in tied if o is not e]) for e in tied]
        return [_record(ct, c, x, clean[0], "unestablished", clean[1:4])]
    valid = _same_identifier(established)
    # a parent that contains every value explains the data better than one that leaves values without a parent
    complete = [e for e in valid if e["orphan_values"] == 0]
    if complete and len(complete) < len(valid):
        valid = complete
    roots = _nested_roots(valid)
    extensions = [e for e in valid if e not in roots]
    roots, ext2 = _drop_extensions(roots)
    extensions += ext2
    valid = sorted(roots, key=lambda e: -e["score"])
    best, others = valid[0], valid[1:]
    # a clearly stronger name decides between otherwise equal candidates (identical name over a concept reading)
    others = [o for o in others if not (best["score"] - o["score"] < MARGIN and best["name"][0] - o["name"][0] >= 0.3
                                         and "name agreement" in best["pos"])]
    valid = [best] + others
    if others and best["score"] - others[0]["score"] < MARGIN and \
            not (len(best["pos"]) > len(others[0]["pos"]) and not best["neg"]):
        tied = [e for e in valid if best["score"] - e["score"] < MARGIN]
        return [_record(ct, c, x, e, "ambiguous", [o for o in tied if o is not e]) for e in tied]
    cls = "probable" if (best["neg"] or best["orphan_gap"] or best.get("single_value")) else "confirmed"
    best["sources"] = ["containment"] + best["pos"]
    unestablished = [e for e in scored if e not in established]
    return [_record(ct, c, x, best, cls, others[:3] + extensions[:2] + unestablished[:1])]


def _record(ct, c, x, e, cls, alternatives) -> dict:
    evidence = [f"{round(e['containment'] * 100, 2)}% of the {e['child_distinct']} distinct values of {ct}.{c} exist in "
                f"{e['parent_table']}.{e['parent_column']} ({e['parent_key_source']} key)",
                f"child values cover {round(e['coverage'] * 100)}% of the parent keys",
                f"distribution over the parent's key range: KS distance {e['ks']}"]
    if e["temporal"]:
        evidence.append(f"{round(e['temporal']['share_not_before'] * 100, 1)}% of {e['temporal']['n']} joined rows: the child's "
                        f"{e['temporal']['child_event']} is not before the parent's {e['temporal']['parent_event']}")
    evidence.append(f"name evidence: {e['name'][1]}" if e["name"][1] else "no name similarity; relies on value evidence")
    evidence += e["support"] + e["neg"]
    if cls == "unestablished":
        evidence.append("nothing in the data rules out that this containment is a coincidence (no specific containment, name, "
                        "temporal order or hierarchy): not established - a hypothesis, never a join path")
    if alternatives:
        evidence.append("other candidate parents: " + ", ".join(f"{a['parent_table']}.{a['parent_column']}" for a in alternatives))
    if e.get("nested_in"):
        evidence.append(f"its keys are a subset of {e['nested_in']}")
    conf = {"confirmed": 0.9, "probable": 0.6, "ambiguous": 0.4, "unestablished": 0.3, "rejected": 0.1}[cls]
    return {"kind": "inferred", "child_table": ct, "child_column": c, "parent_table": e["parent_table"], "parent_column": e["parent_column"],
            "confidence": conf, "containment": e["containment"], "evidence": evidence, "ambiguous": cls in ("ambiguous", "unestablished"),
            "alternatives": [f"{a['parent_table']}.{a['parent_column']}" for a in alternatives],
            "strength": {"confirmed": "strong", "probable": "supported"}.get(cls, "weak"),
            "cardinality": "one-to-one" if x["distinct"] == x["nonnull"] else "many-to-one", "engine_class": cls,
            "engine_evidence": {**{k: e.get(k) for k in ("coverage", "ks", "temporal", "orphan_values", "score", "coverage_deficit",
                                                          "specificity_log10", "range_share")},
                                "sources": ["containment"] + e["pos"], "against": e["neg"], "weak": e["weak"]},
            "validation": {"method": "exact distinct-value containment", "child_values_checked": e["child_distinct"],
                           "containment": e["containment"], "coverage": e["coverage"], "status": "validated against data"},
            "provenance": {"source": "inferred", "algorithm": "discovery-engine-v3", "mode": "self-reference" if e["self"] else "reference"}}


def _composite_record(engine, cand, singles: dict, ts: dict, vals, keys: dict | None = None, calibration: dict | None = None) -> dict | None:
    ct, (a, b), pt, (k1, k2) = cand["ct"], cand["cols"], cand["pt"], cand["pcols"]
    coverage = cand["cpairs_n"] / max(1, cand["ppairs_n"])
    pos, support = [], []
    # same grain: the child's pair is the child's own key, as the parent's pair is the parent's. Two tables keyed by the same
    # (entity, period) are siblings that both refer to the entity and the period; one record in each per pair says nothing about
    # one referring to the other. Pair containment then is no evidence of a reference between them.
    own = (keys or {}).get(ct) or {}
    same_grain = {a, b} == set(own.get("pk") or []) or any({a, b} == set(p) for p in own.get("composite") or [])
    if cand["spec"] <= SPECIFIC_LOG10 and not same_grain:
        pos.append("specific pair containment")
        support.append("the pairs are not contained in the parent's key pairs by chance " + (
            "(distinct code-like values)" if cand["spec"] == float("-inf") else f"(probability about 10^{round(cand['spec'])})"))
    t = cand["temporal"]
    if t and t["n"] >= 20 and t["share_not_before"] >= TEMPORAL_OK and t["shuffled_share"] <= t["share_not_before"] - TEMPORAL_GAP:
        pos.append("temporal order")
    # first-column chain: the child's first column is an established reference to a table Q, and the parent's first key column
    # takes its values from Q's same key - both pairs then speak about the same entity
    s = singles.get((ct, a))
    if s and not s.get("child_columns"):
        q_t, q_c = s["parent_table"], s["parent_column"]
        if (q_t, q_c) != (pt, k1):
            pv1, qv = vals.get(pt, k1), vals.get(q_t, q_c)
            if pv1 and qv and pv1 <= qv:
                pos.append(f"first-column chain through {q_t}.{q_c}")
    n1, n2 = _name_signal(ct, a, pt, k1), _name_signal(ct, b, pt, k2)
    if ct != pt and _strong_name(n1, a, pt) and _strong_name(n2, b, pt) and (calibration or {}).get("state", "calibrated") == "calibrated" \
            and not same_grain:
        pos.append("name agreement on both columns")
    if same_grain:
        pos = [x for x in pos if x == "temporal order"]
        support.append(f"{ct} and {pt} are keyed by the same pair of columns (same grain): siblings, not one referring to the other")
    cls = "confirmed" if pos else "unestablished"
    evidence = [f"all {cand['cpairs_n']} distinct ({a}, {b}) pairs of {ct} exist as ({k1}, {k2}) in {pt} ({cand['key_source']} key)",
                f"child pairs cover {round(coverage * 100)}% of the parent's keys"] + support
    if t:
        evidence.append(f"{round(t['share_not_before'] * 100, 1)}% of {t['n']} joined rows: the child's {t['child_event']} is not before "
                        f"the parent's {t['parent_event']}")
    if not pos:
        evidence.append("the pairs fit the key by construction (small numbers inside per-group sequences) and nothing else links "
                        "them: not established - a hypothesis, never a join path")
    return {"kind": "inferred", "type": "composite", "child_table": ct, "child_column": a, "parent_table": pt, "parent_column": k1,
            "child_columns": [a, b], "parent_columns": [k1, k2], "extra_pairs": [[b, k2]], "confidence": 0.9 if pos else 0.3,
            "containment": 1.0, "evidence": evidence, "ambiguous": not pos, "alternatives": [], "strength": "strong" if pos else "weak",
            "cardinality": "many-to-one", "engine_class": cls,
            "engine_evidence": {"coverage": round(coverage, 4), "temporal": t,
                                "specificity_log10": cand["spec"] if cand["spec"] != float("-inf") else -999.0,
                                "sources": ["pair containment"] + pos},
            "validation": {"method": "exact distinct-pair containment", "child_values_checked": cand["cpairs_n"], "containment": 1.0,
                           "coverage": round(coverage, 4), "status": "validated against data"},
            "provenance": {"source": "inferred", "algorithm": "discovery-engine-v3", "mode": "composite"}}
