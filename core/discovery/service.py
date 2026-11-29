"""Integration of the discovery engines (flags DISCOVERY_ENGINE, TEMPORAL_ENGINE; both off by default; SQLite only).

* relationships: `merge(inferred, engine_records)` - for every child column the engine evaluated, a decision at least as strong
  as the existing record replaces it (confirmed -> tier strong, probable -> weak; a probable reading never displaces an existing
  strong record); ambiguous / unestablished readings add no join path and mark the existing record; `vet_existing` tests the rest
  and caps what it cannot test or establish at weak (no join path, no financial use). Tables and columns the engine could not
  profile are reported by `not_evaluated`.
* temporal: `analysis(engine, schema)` is cached per database and schema marker; `prompt_section` gives the model the role of
  each date column of the retrieved tables and, for this question, the column the data supports - or says that the data cannot
  decide. No data values are shown; columns the user may not see are left out."""
from __future__ import annotations

import logging
import re
import threading

from core.discovery import relationships_engine, stats as st, temporal_engine

log = logging.getLogger(__name__)
_lock = threading.Lock()
_cache: dict = {}
_MAX_CACHE = 16

ROLE_TEXT = {"creation": "when the record was created (its main event)", "lifecycle": "a later event of the record",
             "modification": "the last change of the record", "due": "a planned / due date (can lie in the future)",
             "validity_start": "start of the period the record is in effect", "validity_end": "end of the period the record is in effect",
             "static": "a date attribute (not an event of the record)"}
TIER = {"confirmed": "strong", "probable": "weak", "ambiguous": "candidate", "unestablished": "candidate", "rejected": "candidate",
        "strong": "strong", "possible": "weak", "invalid": "candidate"}      # (v1 names kept for stored records)
_RANK = {"declared": 4, "human_confirmed": 4, "strong": 3, "weak": 2, "candidate": 1}
USABLE = ("confirmed", "probable", "strong", "possible")


def _key(engine, schema):
    marker = getattr(schema, "fingerprint", None) or tuple(sorted((t, getattr(schema, "table_fingerprints", {}).get(t, ""))
                                                                    for t in schema.tables))
    return (str(engine.url), marker)


def analysis(engine, schema) -> dict:
    if not st.supported(engine):
        return {}
    k = _key(engine, schema)
    with _lock:
        if k in _cache:
            return _cache[k]
    report: dict = {}
    try:
        stats = st.all_stats(engine, schema, report)
        res = {"stats": stats, "temporal": temporal_engine.analyse(engine, schema, stats), "report": report}
    except Exception as exc:  # noqa: BLE001 - the engines are optional evidence; failures are logged, never guessed over
        log.warning("temporal analysis failed: %s", type(exc).__name__)
        res = {"stats": {}, "temporal": {}, "report": {"tables_not_evaluated": [{"table": "*", "reason": type(exc).__name__}]}}
    for x in report.get("tables_not_evaluated", []):
        log.warning("discovery: table %s not evaluated (%s); its relationships come from the existing inference only", x["table"],
                    x["reason"])
    with _lock:
        if len(_cache) >= _MAX_CACHE:
            _cache.pop(next(iter(_cache)))
        _cache[k] = res
    return res


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def relationships(engine, schema) -> list[dict]:
    a = analysis(engine, schema)
    if not a.get("stats"):
        return []
    return relationships_engine.discover(engine, schema, stats=a["stats"], temporal=a["temporal"], report=dict(a.get("report") or {}))


def not_evaluated(engine, schema) -> dict:
    """Tables and columns the engine could not evaluate (profiling limits, free text): their relationships rest on the existing
    inference alone. Reported, never hidden."""
    return dict((analysis(engine, schema) or {}).get("report") or {})


def combine(engine, schema, inferred: list[dict], engine_records: list[dict] | None = None) -> list[dict]:
    """What the index stores with DISCOVERY_ENGINE on: the engine's decisions merged over the existing inference, and every
    remaining record of the existing inference put through the engine's own evidence test before it can be a join path
    (vet_existing)."""
    if engine_records is None:
        engine_records = relationships(engine, schema)
    return vet_existing(engine, schema, merge(inferred, engine_records))


def vet_existing(engine, schema, records: list[dict]) -> list[dict]:
    """Records of the existing inference (not the engine's own, not declared) are tested with the engine's evidence for that exact
    pair: a reference the data contradicts (distribution, multiplication, orphans, measure names on small domains, ...) is dropped.
    Format-normalised, conditional / polymorphic and composite records cannot be tested exactly and stay as they are."""
    a = analysis(engine, schema)
    if not a.get("stats"):
        return records
    keys = None
    out = []
    for r in records:
        prov = r.get("provenance") or {}
        if r.get("kind") != "inferred" or str(prov.get("algorithm", "")).startswith("discovery-engine") or prov.get("normalized") \
                or r.get("condition") or r.get("type") == "composite" or r.get("child_columns"):
            out.append(r)
            continue
        if keys is None:
            keys = relationships_engine._keys(engine, schema, a["stats"])
        verdict = relationships_engine.assess_pair(engine, schema, r["child_table"], r["child_column"], r["parent_table"],
                                                   r["parent_column"], stats=a["stats"], temporal=a["temporal"], keys=keys)
        if verdict["status"] == "rejected":
            log.info("existing relationship %s.%s -> %s.%s dropped by the discovery engine: %s", r["child_table"], r["child_column"],
                     r["parent_table"], r["parent_column"], verdict["reason"])
            continue
        r = dict(r)
        r.setdefault("validation", {})["discovery_engine"] = verdict
        if verdict["status"] in ("untested", "unestablished") and r.get("tier") == "strong":
            # the engine could not test it, or its data does not establish it: kept, but not as a join path for calculations
            r["tier"], r["financial_use_allowed"] = "weak", False
            r["risks"] = list(r.get("risks") or []) + [f"not confirmed by the discovery engine ({verdict['reason']})"]
        out.append(r)
    for i, r in enumerate(out):
        prov = r.get("provenance") or {}
        if r.get("kind") == "inferred" and r.get("tier") == "strong" and not str(prov.get("algorithm", "")).startswith("discovery-engine") \
                and (r.get("child_columns") or r.get("condition") or prov.get("normalized") or r.get("type") == "composite"):
            # format-normalised, conditional and composite records of the existing inference cannot be tested exactly
            r = dict(r)
            r["tier"], r["financial_use_allowed"] = "weak", False
            r["risks"] = list(r.get("risks") or []) + ["not testable by the discovery engine"]
            out[i] = r
    return out


def merge(inferred: list[dict], engine_records: list[dict]) -> list[dict]:
    """Engine decisions for the child columns the engine evaluated:
    * confirmed         - replaces the existing inference for that column;
    * probable          - replaces it only when the existing record is not strong (otherwise the engine reading is dropped);
    * unestablished     - no new record; an existing record stays, with the engine's doubt stated as a risk;
    * ambiguous         - no new record (hypotheses are not join paths); an existing record for the column is kept, marked as
                          ambiguous with the engine's other candidate parents, and loses financial use;
    * invalid           - an existing record the data contradicts is kept only when it is strong (name and data evidence), and then
                          carries the contradiction as a risk; otherwise it is dropped."""
    from core.rag import relationships as legacy

    def cols(r):
        return {(r["child_table"], c) for c in (r.get("child_columns") or [r["child_column"]])}
    # an engine decision replaces the existing inference for a column only when it is at least as strong as the existing record:
    # a 'probable' engine reading never displaces an existing strong record (it is dropped instead)
    legacy_rank = {}
    for r in inferred:
        if r.get("kind") == "inferred":
            tier = r.get("tier") or legacy.classify_relationship(dict(r))["tier"]
            for k in cols(r):
                legacy_rank[k] = max(legacy_rank.get(k, 0), _RANK.get(tier, 1))
    engine_records = [r for r in engine_records if not (r.get("engine_class") in ("probable", "possible")
                                                        and any(legacy_rank.get(k, 0) > _RANK["weak"] for k in cols(r)))]
    decided, ambiguous, invalid, doubt = set(), {}, {}, {}
    for r in engine_records:
        cls = r.get("engine_class")
        for k in cols(r):
            if cls in USABLE:
                decided.add(k)
            elif cls == "ambiguous":
                ambiguous.setdefault(k, []).append(f"{r['parent_table']}.{r['parent_column']}")
            elif cls == "unestablished":
                doubt[k] = r
            elif cls in ("rejected", "invalid"):
                invalid[k] = r
    out = []
    for r in inferred:
        ks = cols(r)
        if r.get("kind") != "inferred":
            out.append(r)
            continue
        if ks & decided:
            continue
        hit = next((k for k in ks if k in doubt), None)
        if hit is not None:
            r = dict(r)
            d = doubt[hit]
            r["risks"] = list(r.get("risks") or []) + ["the data alone does not establish this reference (discovery engine): it rests "
                                                       "on the existing inference's evidence"]
            if (d["parent_table"], d["parent_column"]) != (r["parent_table"], r["parent_column"]):
                # the engine's best-fitting parent is a different table: the existing reading is one of several, not a join path
                r["tier"], r["financial_use_allowed"] = ("weak" if r.get("tier") == "strong" else r.get("tier")), False
                r["alternatives"] = sorted(set(r.get("alternatives") or []) | {f"{d['parent_table']}.{d['parent_column']}"})
                r["risks"].append(f"the data fits {d['parent_table']}.{d['parent_column']} at least as well (discovery engine)")
        hit = next((k for k in ks if k in ambiguous), None)
        if hit is not None:
            r = dict(r)
            r["ambiguous"] = True
            r["alternatives"] = sorted(set(r.get("alternatives") or []) | set(ambiguous[hit]))
            r["tier"], r["financial_use_allowed"] = "candidate", False
            r["risks"] = list(r.get("risks") or []) + ["the data fits several parents equally (discovery engine)"]
        hit = next((k for k in ks if k in invalid), None)
        if hit is not None and not r.get("condition"):     # a conditional (polymorphic) record models what the engine rejected
            if r.get("tier") != "strong":
                continue
            r = dict(r)
            r["risks"] = list(r.get("risks") or []) + ["the data contradicts this reference (discovery engine): "
                                                       + "; ".join(invalid[hit].get("evidence", [])[-1:])]
            r["financial_use_allowed"] = False
        out.append(r)
    for r in engine_records:
        cls = r.get("engine_class")
        if cls not in USABLE:
            continue
        rec = legacy.classify_relationship(dict(r))
        rec["tier"] = TIER[cls]
        rec["financial_use_allowed"] = cls in ("confirmed", "strong")
        rec["verification_status"] = {"confirmed": "confirmed by independent data evidence, not declared",
                                      "strong": "confirmed by independent data evidence, not declared",
                                      "probable": "consistent with the data, not discriminated",
                                      "possible": "consistent with the data, not discriminated"}[cls]
        out.append(rec)
    return out


_TIME_WORDS = re.compile(r"\b(when|date|dates|day|days|week|weeks|month|months|monthly|year|years|yearly|annual|quarter|quarterly|"
                         r"since|before|after|between|during|last|recent|recently|latest|earliest|oldest|newest|today|yesterday|ago|"
                         r"period|daily|weekly|time|until|as of|(19|20)\d\d)\b", re.I)


def _temporal_question(question: str) -> bool:
    it = temporal_engine.question_intent(question)
    if it["intent"] in ("event", "as_of"):
        return True
    try:
        from core.planning import date_scope
        if date_scope.parse_period(question) is not None:
            return True
    except Exception:  # noqa: BLE001 - the word test below still applies
        pass
    return bool(_TIME_WORDS.search(question or ""))


def prompt_section(engine, schema, question: str, tables: list, visible: set | None = None) -> str:
    """Date-column roles of the retrieved tables and the column the data supports for this question. Only for questions about time
    (a period, a date, an event or an as-of state) and only for tables with more than one date column: elsewhere there is no
    choice to inform, and extra context costs prompt space."""
    if not tables or not _temporal_question(question):
        return ""
    t_an = analysis(engine, schema).get("temporal") or {}
    lines = []
    for t in tables:
        a = t_an.get(t)
        if not a:
            continue
        cols = {c: r for c, r in a["columns"].items() if visible is None or (t, c) in visible}
        if len(cols) < 2:
            continue
        roles = "; ".join(f"{c}: {ROLE_TEXT.get(r['role'], r['role'])}" for c, r in cols.items())
        res = temporal_engine.resolve(question, t, {t: {**a, "columns": cols,
                                                         "creation": a["creation"] if a["creation"] in cols else None,
                                                         "creation_ambiguous": [c for c in a["creation_ambiguous"] if c in cols]}})
        line = f"- {t}: {roles}."
        if res["status"] == "resolved":
            col = res["column"]
            line += (f" For this question use {t}.{col[0]} <= date <= {t}.{col[1]}." if isinstance(col, list)
                     else f" For this question the data supports {t}.{col}.")
        elif res["status"] == "ambiguous":
            line += f" The data cannot decide between {', '.join(res.get('candidates') or [])} for this question: say which one you used."
        elif res["status"] in ("none", "unknown") and res.get("intent") == "event":
            line += " No date column is known to record the event this question names: say so instead of using another date."
        lines.append(line)
    if not lines:
        return ""
    return "DATE COLUMNS (roles read from the data, not from the names):\n" + "\n".join(lines)


def resolve_for_check(engine, schema, table: str, candidates: list, question: str) -> dict | None:
    """date_scope.resolve_role adapter: {"status": resolved|unresolved, "column", "evidence", "cue"}, or None to leave the decision to
    the existing resolution (core/planning/date_roles.py and the name rules after it).

    The engine decides only where its DATA evidence is decisive: the question names an event, the table has several candidate
    dates, and the chosen column is tied to that event by a status link or by its role (due, last change, validity, ...).
    * a status link outweighs a column name that suggests another event - the conflict is stated;
    * a role read from the date order alone never overrides a contradicting name - unresolved, so the existing ambiguity
      handling (invariance test, then a clarification) runs;
    * period questions without an event word, single-date tables, name-only matches and events the data does not show are
      left to the existing resolution unchanged."""
    t_an = analysis(engine, schema).get("temporal") or {}
    a = t_an.get(table)
    if not a:
        return None
    cand = {c.lower() for c in candidates}
    cols = {c: r for c, r in a["columns"].items() if c.lower() in cand}
    if len(cols) < 2:
        return None
    it = temporal_engine.question_intent(question)
    if it["intent"] != "event" or not it["classes"]:
        return None
    res = temporal_engine.resolve(question, table, {table: {**a, "columns": cols, "creation": a["creation"] if a["creation"] in cols else None,
                                                    "creation_ambiguous": [c for c in a["creation_ambiguous"] if c in cols]}})
    if res["status"] != "resolved" or isinstance(res["column"], list):
        return None
    col = res["column"]
    r = cols[col]
    cue = it["classes"][0]
    data_classes = set(temporal_engine.ROLE_CLASSES.get(r["role"], set())) | (set(r.get("event_classes", [])) if r.get("status_column") else set())
    if not set(it["classes"]) & data_classes:
        return None                         # matched through the name only: the existing name rules decide
    named = sorted(c for c, x in cols.items() if set(it["classes"]) & set(x.get("name_classes") or []))
    conflict = bool(named) and col not in named
    why = "data evidence (discovery engine): " + "; ".join(r.get("evidence", [])[-1:])
    if conflict and r.get("status_column"):
        return {"status": "resolved", "column": col.lower(), "cue": cue,
                "evidence": why + "; the name of " + ", ".join(named) + " suggests otherwise"}
    if conflict:
        return {"status": "unresolved", "column": None, "cue": cue,
                "evidence": f"column name and data disagree ({why}; name suggests {', '.join(named)})"}
    return {"status": "resolved", "column": col.lower(), "evidence": why, "cue": cue}
