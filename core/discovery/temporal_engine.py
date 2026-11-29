"""Temporal Semantics Engine (SQLite): what each date column records, and which one a question means.

Roles are read from the DATA; column names are one signal only and are dropped for a table whose names contradict its data.
Per table (one bounded read of the date and status columns):
  * profile    - presence, span, time of day, share beyond the table's own creation horizon ("future-reaching")
  * order      - P(date(A) <= date(B)) for every pair of date columns -> a partial order of events
  * presence   - a nullable date filled for exactly the rows whose status-like column has certain values ("paid_at iff status in
                 {paid, shipped, delivered}") gives the event from the status VALUE words
Roles: creation (always present, never later than the table's other events), lifecycle (an event after creation), modification
(always present, never earlier than any other event, never beyond the creation horizon), due (after creation, reaches beyond the
creation horizon, not paired), validity_start / validity_end (a start <= end pair whose end reaches beyond the horizon), static
(a date attribute decades away from the database's activity, e.g. a birth date).
Question resolution maps the temporal intent (period filter, named event, as-of state) to a column; when the data cannot decide
between candidates, or the table records no such event, the engine says so instead of choosing silently."""
from __future__ import annotations

import datetime as dt
import re
import statistics

from core.discovery import stats as st
from core.planning import date_roles

SAMPLE_ROWS = 50_000
ALWAYS = 0.98
ORDER_OK = 0.97
FUTURE_MIN = 0.003
STATIC_YEARS = 10
EXTRA_CLASSES = {"creation": {"recorded", "added", "inserted", "made"},
                 "birth": {"born", "birth", "birthday", "dob"},
                 "start": {"start", "started", "begin", "began", "effective", "from", "commence", "commenced"},
                 "end": {"end", "ended", "until", "finish", "finished", "expire", "expired", "expiry"}}
ROLE_CLASSES = {"creation": {"creation"}, "modification": {"modification"}, "due": {"due"}, "validity_start": {"start", "activation"},
                "validity_end": {"end", "expiry"}, "static": {"birth"}}
_WORD = re.compile(r"[a-z]+")
_IRREGULAR_EVENTS = {"lost", "stolen", "broken", "won", "given", "taken", "held", "done", "withdrawn", "written", "begun", "frozen",
                     "hidden", "forgotten", "chosen", "drawn", "driven", "ridden", "torn", "worn", "shut", "hit", "split", "spent"}
_AS_OF = re.compile(r"\b(in effect|in force|active|valid|current|as of|open)\b.*\b(on|at|as of)\b|\bas of\b")


def _day(v) -> int | None:
    if v is None:
        return None
    s = str(v)[:10]
    try:
        return dt.date.fromisoformat(s).toordinal()
    except ValueError:
        return None


def _word_classes(word: str) -> set:
    out = set()
    c = date_roles._word_class(word)
    if c:
        out.add(c)
    for cls, words in EXTRA_CLASSES.items():
        if word in words:
            out.add(cls)
    return out


def _name_classes(column: str) -> set:
    out = set()
    try:
        out |= date_roles.name_classes(column)
    except Exception:  # noqa: BLE001 - lexicon unavailable: names give nothing
        pass
    for w in _WORD.findall(re.sub(r"([a-z])([A-Z])", r"\1_\2", column).lower()):
        for cls, words in EXTRA_CLASSES.items():
            if w in words:
                out.add(cls)
    return out


def _date_columns(tstats: dict) -> list:
    return [c for c, s in tstats["columns"].items() if s["kind"] == "date" and s["nonnull"] > 0]


def _status_columns(tstats: dict, exclude: set) -> list:
    return [c for c, s in tstats["columns"].items() if c not in exclude and s["kind"] == "text" and 2 <= s["distinct"] <= 20
            and s["nonnull"] >= 0.5 * max(1, tstats["rows"])]


def _read(engine, table: str, cols: list) -> list:
    sel = ", ".join(st.q(engine, c) for c in cols)
    return st.run(engine, st.limit(engine, f"SELECT {sel} FROM {st.q(engine, table)}", SAMPLE_ROWS))


def analyse_table(engine, table: str, tstats: dict, reference_day: int | None = None) -> dict | None:
    dcols = _date_columns(tstats)
    if not dcols:
        return None
    scols = _status_columns(tstats, set(dcols))
    rows = _read(engine, table, dcols + scols)
    n = len(rows)
    if not n:
        return None
    days = {c: [_day(r[i]) for r in rows] for i, c in enumerate(dcols)}
    status = {c: [None if r[len(dcols) + i] is None else str(r[len(dcols) + i]).strip() for r in rows] for i, c in enumerate(scols)}
    prof = {}
    for c in dcols:
        v = [x for x in days[c] if x is not None]
        prof[c] = {"present": len(v) / n, "min": min(v) if v else None, "max": max(v) if v else None,
                   "median": statistics.median(v) if v else None, "span_days": (max(v) - min(v)) if v else 0,
                   "timed": tstats["columns"][c]["timed"] > 0}
    order = {}
    for a in dcols:
        for b in dcols:
            if a == b:
                continue
            both = [(x, y) for x, y in zip(days[a], days[b]) if x is not None and y is not None]
            if len(both) < 5:
                continue
            le = sum(1 for x, y in both if x <= y) / len(both)
            lt = sum(1 for x, y in both if x < y) / len(both)
            lags = sorted(y - x for x, y in both)
            order[(a, b)] = {"n": len(both), "le": le, "lt": lt, "lag_median": lags[len(lags) // 2],
                             "lag_iqr": lags[(3 * len(lags)) // 4] - lags[len(lags) // 4]}
    # static attributes: decades away from the database's activity
    static = set()
    for c in dcols:
        p = prof[c]
        if reference_day is not None and p["median"] is not None and p["median"] < reference_day - STATIC_YEARS * 365 \
                and p["span_days"] > 15 * 365:
            static.add(c)
    active = [c for c in dcols if c not in static]

    def le(a, b):
        o = order.get((a, b))
        return None if o is None else o["le"]

    # creation: always present, never later than any other event of the row
    cands = []
    for c in active:
        if prof[c]["present"] < ALWAYS:
            continue
        ok = all((le(c, o) is None) or le(c, o) >= ORDER_OK for o in active if o != c)
        if ok:
            worst = min([le(c, o) for o in active if o != c and le(c, o) is not None] or [1.0])
            cands.append((c, worst))
    creation, creation_ambiguous = None, []
    if len(cands) == 1:
        creation = cands[0][0]
    elif len(cands) > 1:
        # several always-present columns that are never later than the others: they hold the same day; prefer the one that
        # is strictly earlier more often, otherwise the creation event is ambiguous
        cands.sort(key=lambda x: -sum((order.get((x[0], o)) or {}).get("lt", 0) for o in active if o != x[0]))
        a, b = cands[0][0], cands[1][0]
        if (order.get((a, b)) or {}).get("lt", 0) > (order.get((b, a)) or {}).get("lt", 0) + 0.2:
            creation = a
        else:
            creation_ambiguous = [c for c, _ in cands]
    horizon = prof[creation]["max"] if creation else None
    roles = {}
    for c in static:
        roles[c] = {"role": "static", "confidence": 0.9, "evidence": [
            f"values lie decades before the database's activity (median {dt.date.fromordinal(int(prof[c]['median']))}) and span "
            f"{round(prof[c]['span_days'] / 365)} years: a date attribute of the record, not an event"]}
    if creation:
        roles[creation] = {"role": "creation", "confidence": round(min([le(creation, o) or 1.0 for o in active if o != creation] or [1.0]), 3),
                           "evidence": [f"present in {round(prof[creation]['present'] * 100)}% of rows and never later than the "
                                        f"table's other dates: the event that creates the record"]}
    for c in creation_ambiguous:
        roles[c] = {"role": "creation", "confidence": 0.5, "ambiguous_with": [x for x in creation_ambiguous if x != c],
                    "evidence": ["always present and never later than the other dates, but so is " +
                                 ", ".join(x for x in creation_ambiguous if x != c) + ": the data cannot tell which records the creation"]}

    def future(c):
        if horizon is None:
            return 0.0
        v = [x for x in days[c] if x is not None]
        return sum(1 for x in v if x > horizon + 1) / max(1, len(v))

    rest = [c for c in active if c not in roles]
    fut = {c: future(c) for c in rest}
    always_rest = [c for c in rest if prof[c]["present"] >= ALWAYS]
    pairs = []
    for s_ in always_rest:
        for e in always_rest:
            if s_ == e:
                continue
            o = order.get((s_, e))
            if o and o["le"] >= 0.99 and o["lt"] >= 0.5 and fut[e] >= FUTURE_MIN and (creation is None or (le(creation, s_) or 0) >= ORDER_OK):
                # the end of a period is anchored on its start at least as tightly as on the creation event; a due date fixed
                # from creation (+30 days) that merely follows a "last change" column is not a period
                ce = order.get((creation, e)) if creation else None
                if ce is not None and o["lag_iqr"] > ce["lag_iqr"] + 1:
                    continue
                pairs.append((s_, e, o))
    used = set()
    for s_, e, o in sorted(pairs, key=lambda p: -p[2]["lag_median"]):
        if s_ in used or e in used:
            continue
        used |= {s_, e}
        roles[s_] = {"role": "validity_start", "confidence": 0.8, "pair": e, "evidence": [
            f"always present, after the creation event, and never later than {e} (typically {o['lag_median']} days earlier)"]}
        roles[e] = {"role": "validity_end", "confidence": 0.8, "pair": s_, "evidence": [
            f"never earlier than {s_}; {round(fut[e] * 100, 1)}% of values lie beyond the latest creation date: the end of a period"]}
    for c in rest:
        if c in roles:
            continue
        p = prof[c]
        after_creation = creation is None or (le(creation, c) or 0) >= ORDER_OK
        if p["present"] >= ALWAYS and fut[c] >= FUTURE_MIN and after_creation:
            lag = (order.get((creation, c)) or {}) if creation else {}
            roles[c] = {"role": "due", "confidence": 0.8 if lag.get("lag_iqr", 99) <= 7 else 0.65, "evidence": [
                f"after the creation event and {round(fut[c] * 100, 1)}% of values lie beyond the latest creation date: a planned or "
                f"due date" + (f" (usually {lag['lag_median']} days after creation)" if lag else "")]}
            continue
        lag_c = order.get((creation, c)) if creation else None
        if p["present"] >= ALWAYS and after_creation and lag_c and lag_c["lag_iqr"] <= 1 and lag_c["lag_median"] >= 1:
            roles[c] = {"role": "due", "confidence": 0.75, "evidence": [
                f"always {lag_c['lag_median']} days after the creation event: a date set at a fixed interval (planned / due)"]}
            continue
        if p["present"] >= ALWAYS and fut[c] < FUTURE_MIN and creation and \
                all((le(o, c) is None) or le(o, c) >= ORDER_OK for o in active if o != c and fut.get(o, 0.0) < FUTURE_MIN):
            roles[c] = {"role": "modification", "confidence": 0.8, "evidence": [
                "always present, never earlier than any other date of the row and never beyond the latest creation date: the last change"]}
            continue
        if creation is None and len(active) == 1 and p["present"] >= ALWAYS:
            roles[c] = {"role": "creation", "confidence": 0.7, "evidence": ["the table's only date"]}
            continue
        roles[c] = {"role": "lifecycle", "confidence": 0.7 if after_creation else 0.5, "evidence": [
            f"present in {round(p['present'] * 100)}% of rows" + (", after the creation event" if after_creation and creation else "")]}
    # presence aligned with status values -> event words from the data
    links = {}
    for c in dcols:
        if prof[c]["present"] >= ALWAYS:
            continue
        for s_ in scols:
            by = {}
            for d, v in zip(days[c], status[s_]):
                if v is None:
                    continue
                b = by.setdefault(v, [0, 0])
                b[0] += 1
                b[1] += d is not None
            shares = {v: k / t for v, (t, k) in by.items() if t >= 3}
            if len(shares) < 2 or not all(x >= 0.75 or x <= 0.1 for x in shares.values()):
                continue
            pres = frozenset(v for v, x in shares.items() if x >= 0.75)
            if pres and len(pres) < len(shares):
                links[c] = (s_, pres)
                break
    for c, (s_, pres) in links.items():
        smaller = [p for x, (s2, p) in links.items() if x != c and s2 == s_ and p < pres]
        own = set(pres) - set().union(*smaller) if smaller else set(pres)
        words = {w for v in own for w in _WORD.findall(v.lower())}
        classes = set().union(*[_word_classes(w) for w in words]) if words else set()
        r = roles.setdefault(c, {"role": "lifecycle", "confidence": 0.7, "evidence": []})
        r.update({"status_column": s_, "status_values": sorted(pres), "event_words": sorted(words), "event_classes": sorted(classes)})
        r["evidence"].append(f"filled exactly for rows whose {s_} is {', '.join(sorted(pres))}: records the '{', '.join(sorted(own))}' event")
        r["confidence"] = max(r["confidence"], 0.9)
    # names: a signal only where they agree with the data
    conflicts = []
    for c in dcols:
        nc = _name_classes(c)
        r = roles.get(c)
        if not nc or not r:
            continue
        data_cls = set(ROLE_CLASSES.get(r["role"], set())) | set(r.get("event_classes", []))
        lifecycle_free = r["role"] == "lifecycle" and not r.get("event_classes")
        if lifecycle_free:
            if nc & {"creation", "modification", "due", "birth"}:
                conflicts.append(c)
        elif not (nc & data_cls):
            conflicts.append(c)
    names_reliable = not conflicts
    for c in dcols:
        r = roles.get(c)
        if not r:
            continue
        r["name_classes"] = sorted(_name_classes(c))
        r.setdefault("event_classes", [])
        if names_reliable and r["role"] == "lifecycle" and not r["event_classes"] and r["name_classes"]:
            r["event_classes"] = r["name_classes"]
            r["evidence"].append("event taken from the column name (the table's names agree with its data)")
        r["classes"] = sorted(set(ROLE_CLASSES.get(r["role"], set())) | set(r["event_classes"]))
        r["profile"] = {"present": round(prof[c]["present"], 4), "timed": prof[c]["timed"],
                        "min": dt.date.fromordinal(prof[c]["min"]).isoformat() if prof[c]["min"] else None,
                        "max": dt.date.fromordinal(prof[c]["max"]).isoformat() if prof[c]["max"] else None,
                        "future_share": round(fut.get(c, 0.0), 4)}
    return {"columns": roles, "creation": creation, "creation_ambiguous": creation_ambiguous, "names_reliable": names_reliable,
            "name_conflicts": conflicts, "status_columns": scols, "rows_read": n}


def analyse(engine, schema, stats: dict | None = None) -> dict:
    if not st.supported(engine):
        return {}
    stats = stats if stats is not None else st.all_stats(engine, schema)
    # reference day: median of the always-present date columns' medians (the database's activity)
    meds = []
    for t, ts in stats.items():
        for c in _date_columns(ts):
            s = ts["columns"][c]
            d1, d2 = _day(s["min"]), _day(s["max"])
            if d1 and d2 and s["nonnull"] >= ALWAYS * max(1, ts["rows"]):
                meds.append((d1 + d2) // 2)
    ref = int(statistics.median(meds)) if meds else None
    out = {}
    for t, ts in stats.items():
        try:
            a = analyse_table(engine, t, ts, ref)
        except Exception:  # noqa: BLE001 - one unreadable table must not stop the others
            a = None
        if a:
            out[t] = a
    return out


def cross_table_order(engine, analysis: dict, relationships: list, max_rows: int = 50_000) -> list:
    """For each single-column relationship: share of joined rows whose child creation date is not before the parent's creation."""
    out = []
    for r in relationships:
        ct, pt = r["child_table"], r["parent_table"]
        cc, pc = (analysis.get(ct) or {}).get("creation"), (analysis.get(pt) or {}).get("creation")
        if not cc or not pc or r.get("extra_pairs"):
            continue
        share = consistency(engine, ct, r["child_column"], cc, pt, r["parent_column"], pc, max_rows)
        if share is not None:
            out.append({"child_table": ct, "parent_table": pt, "child_event": cc, "parent_event": pc, "share_not_before": share[0], "n": share[1]})
    return out


def consistency(engine, ct, ccol, cdate, pt, pcol, pdate, max_rows: int = 50_000):
    q = lambda n: st.q(engine, n)  # noqa: E731
    sql = (f"SELECT COUNT(*), SUM(CASE WHEN date(c.d) >= date(p.{q(pdate)}) THEN 1 ELSE 0 END) FROM "
           "(" + st.limit(engine, f"SELECT {q(ccol)} AS k, {q(cdate)} AS d FROM {q(ct)} WHERE {q(ccol)} IS NOT NULL AND {q(cdate)} IS NOT NULL",
                          max_rows) + ") c "
           f"JOIN {q(pt)} p ON p.{q(pcol)} = c.k AND p.{q(pdate)} IS NOT NULL")
    try:
        n, k = st.run(engine, sql)[0]
    except Exception:  # noqa: BLE001
        return None
    if not n:
        return None
    return round((k or 0) / n, 4), int(n)


# ------------------------------------------------------------------ question resolution
def question_intent(question: str) -> dict:
    ql = (question or "").lower()
    words = _WORD.findall(ql)
    classes, cue_words = [], []
    for c in date_roles.question_classes(question):
        if c not in classes:
            classes.append(c)
    for w in words:
        for c in _word_classes(w):
            if c in EXTRA_CLASSES and c not in classes:
                classes.append(c)
                cue_words.append(w)
    past = [w for w in words if len(w) >= 4 and w.endswith("ed")]
    # "were archived": a named event the vocabulary does not know is still an event, never a plain period filter
    unknown = [w for w in re.findall(r"\b(?:were|was|been|being|got|get|is|are)\s+([a-z]{3,}ed)\b", ql) if not _word_classes(w)]
    # irregular participles of events ("were lost", "were stolen"); "sold" / "bought" stay period questions on the record's date
    unknown += [w for w in re.findall(r"\b(?:were|was|been|being|got|get|is|are)\s+([a-z]+)\b", ql)
                if w in _IRREGULAR_EVENTS and not _word_classes(w)]
    past += [w for w in unknown if w not in past]
    if _AS_OF.search(ql) and re.search(r"\d{4}-\d{2}-\d{2}|\b(today|now)\b", ql):
        return {"intent": "as_of", "classes": classes, "past_words": past}
    if classes or unknown:
        return {"intent": "event", "classes": classes, "past_words": past, "unknown_events": unknown}
    return {"intent": "period", "classes": [], "past_words": past}


def resolve(question: str, table: str, analysis: dict) -> dict:
    a = analysis.get(table)
    if not a:
        return {"status": "none", "column": None, "reason": "the table has no date column"}
    it = question_intent(question)
    cols = a["columns"]
    if it["intent"] == "as_of":
        starts = [c for c, r in cols.items() if r["role"] == "validity_start"]
        if len(starts) == 1:
            return {"status": "resolved", "intent": "as_of", "column": [starts[0], cols[starts[0]]["pair"]],
                    "confidence": cols[starts[0]]["confidence"], "reason": "the table records a validity period (start <= end)"}
        return {"status": "ambiguous" if starts else "none", "intent": "as_of", "column": None, "candidates": starts,
                "reason": "no single validity period in the data"}
    if it["intent"] == "period" or "creation" in it["classes"]:
        if a["creation"]:
            return {"status": "resolved", "intent": it["intent"], "column": a["creation"], "confidence": cols[a["creation"]]["confidence"],
                    "reason": "the record's creation event (period filters apply to when the record happened)"}
        if a["creation_ambiguous"]:
            return {"status": "ambiguous", "intent": it["intent"], "column": None, "candidates": a["creation_ambiguous"],
                    "reason": "several columns could record the creation event"}
        return {"status": "ambiguous", "intent": it["intent"], "column": None, "candidates": list(cols),
                "reason": "no date column behaves like the creation event"}
    # named event: data-linked columns first (status values), then roles, then names that agree with the data
    hits, weak = [], []
    for c, r in cols.items():
        data_classes = set(ROLE_CLASSES.get(r["role"], set())) | (set(r.get("event_classes", [])) if r.get("status_column") else set())
        if set(it["classes"]) & data_classes:
            hits.append(c)
        elif set(it["classes"]) & set(r.get("classes", [])):
            weak.append(c)
        elif r.get("event_words") and set(it["past_words"]) & set(r["event_words"]):
            hits.append(c)
    chosen = hits or weak
    if len(chosen) == 1:
        c = chosen[0]
        return {"status": "resolved", "intent": "event", "column": c, "confidence": cols[c]["confidence"] * (1.0 if hits else 0.8),
                "reason": "; ".join(cols[c]["evidence"][-1:])}
    if len(chosen) > 1:
        return {"status": "ambiguous", "intent": "event", "column": None, "candidates": chosen,
                "reason": "several date columns record this kind of event"}
    unexplained = [c for c, r in cols.items() if r["role"] == "lifecycle" and not r.get("event_classes")]
    return {"status": "unknown" if unexplained else "none", "intent": "event", "column": None, "candidates": unexplained,
            "reason": ("no date column is known to record this event; " + ", ".join(unexplained) + " record events the data does not name")
            if unexplained else "the table records no such event"}
