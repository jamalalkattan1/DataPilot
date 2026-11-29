"""The question-answering pipeline shared by the chat route, the tests and the
evaluation harness:

  freshness check -> RAG retrieval -> LLM SQL generation -> backend validation
  (AST, schema, joins, EXPLAIN) -> read-only execution -> bounded self-repair

Safety is enforced here and in the validator/executor, never delegated to the
prompt."""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field

from config import Config
from core import (answer_summary, approvals, business_rules, catalog_answer, data_protection, db_connector, feedback, financial_checks,
                  financial_results, llm_engine, local_models, narration_check, query_cache, query_executor, result_completeness,
                  sql_missing_values, sql_semantics_check)
from core import intent_checks
from core import sql_validator
from core import query_grain
from core import sql_repairs
from core import answer_evidence
from core.rag import indexer, retriever
from core.rag.vector_store import VectorStoreError
from core.safety import redact_secrets, safe_error_for_llm
from core.sql_validator import FixableSQLError, SQLValidationError, validate_query

log = logging.getLogger("datapilot.rag")


class SoftFinding(FixableSQLError):
    """A heuristic correctness finding (e.g. a filter the question does not state): worth one repair, never a reason to refuse."""


class CertainFinding(FixableSQLError):
    """A certain correctness finding (core/query_grain.py: fan-out, one-row groups, repeated rows, invalid units, wrong date
    unit, a plural ranking cut to one row). Checked on every attempt; when no repair removes it, no figure is presented."""


CERTAIN_FAILURE_PREFIX = "DataPilot could not compute this correctly, so no figures are given: "

# Words that mark a "clarification" as commentary on SQL rather than a question about the user's request.
_SQL_DEBUG_TALK = re.compile(r"(?i)\b(error|syntax|misspel\w*|alias|not recognized|no such|ambiguous column|the query|the sql|"
                             r"select clause|where clause|group by|join condition|sql query|provided sql|provided query)\b")

MAX_JOIN_PROBES = 6


@dataclass
class PipelineResult:
    status: str = "ok"
    http_status: int = 200
    sql: str = ""
    raw_sql: str = ""
    error: str = ""
    clarification: str = ""
    candidates: dict = field(default_factory=dict)  # self-consistency vote, when enabled
    cache: dict = field(default_factory=dict)  # query-cache hit / store
    result: dict | None = None
    narration: str = ""
    summary: str = ""
    chart: dict | None = None
    warnings: list = field(default_factory=list)
    rag: dict = field(default_factory=dict)
    attempts: int = 1
    usage: dict = field(default_factory=dict)
    timings_ms: dict = field(default_factory=dict)
    evidence: dict = field(default_factory=dict)  # ANSWER_EVIDENCE_CAPTURE only (core/answer_evidence.py); empty otherwise
    parts: list = field(default_factory=list)  # a multi-result question: one entry per separately answered part (_part_view)


def _index_blocked_message(status: dict) -> str:
    state = status.get("state")
    if state == "running":
        pct = round(float(status.get("progress") or 0) * 100)
        return f"DataPilot is still learning this database ({pct}% - {status.get('message') or 'indexing'}). Try again in a moment."
    if state == "failed":
        return f"Indexing this database failed: {status.get('error') or 'unknown error'}. Use Re-index to retry."
    if state == "none":  # a shared database its owner has not opened yet (readers never start indexing; 2026-11-29)
        return ("This database has not been prepared yet. Its owner or an administrator needs to open it once so DataPilot can "
                "learn it.")
    if state in ("stale", "pending"):
        return "The database schema changed and is being re-indexed. Try again in a moment."
    return "The semantic index is unavailable right now."


def _check_joins(engine, schema, joins: list, inferred: list, warnings: list, hypotheses: list | None = None) -> list:
    """Returns the joins that rest on an inferred relationship not allowed in financial calculations; joins on a relationship that
    is not established (not a join path, retriever.is_join_path) are added to `hypotheses` and carry a warning saying so."""
    unapproved = []
    verified = set()
    for table, info in schema.tables.items():
        for fk in info.get("foreign_keys", []):
            verified.add(frozenset(((table.lower(), fk["column"].lower()),
                                    (str(fk["ref_table"]).lower(), str(fk["ref_column"]).lower()))))
    inferred_map = {}
    for r in inferred:   # several records may describe one pair (plain / conditional / name-supported): the best one counts
        k = frozenset(((r["child_table"].lower(), r["child_column"].lower()), (r["parent_table"].lower(), r["parent_column"].lower())))
        old = inferred_map.get(k)
        if old is None or (bool(r.get("financial_use_allowed")), float(r.get("confidence") or 0)) > \
                (bool(old.get("financial_use_allowed")), float(old.get("confidence") or 0)):
            inferred_map[k] = r
    # a composite reference joined on part of its columns multiplies rows (each child row meets every parent row sharing the
    # first column): certain, so it is a repair finding on every attempt
    joined = {frozenset(((j["left_table"], j["left_column"]), (j["right_table"], j["right_column"]))) for j in joins}
    for r in inferred:
        cc, pc = r.get("child_columns") or [], r.get("parent_columns") or []
        if len(cc) < 2 or len(cc) != len(pc):
            continue
        want = [frozenset(((r["child_table"].lower(), a.lower()), (r["parent_table"].lower(), b.lower()))) for a, b in zip(cc, pc)]
        hit = [w in joined for w in want]
        if any(hit) and not all(hit):
            full = " AND ".join(f"{r['child_table']}.{a} = {r['parent_table']}.{b}" for a, b in zip(cc, pc))
            raise CertainFinding(f"The join between {r['child_table']} and {r['parent_table']} uses only part of their composite key, "
                                 f"so each {r['child_table']} row meets several {r['parent_table']} rows. Join on all of it: {full}.")
    probes = 0
    for j in joins:
        pair = frozenset(((j["left_table"], j["left_column"]), (j["right_table"], j["right_column"])))
        label = f"{j['left_table']}.{j['left_column']} = {j['right_table']}.{j['right_column']}"
        if pair in verified:
            continue
        if pair in inferred_map:
            r = inferred_map[pair]
            if not retriever.is_join_path(r):
                warnings.append(f"Join {label} rests on a relationship that is not established from the data (a hypothesis, tier "
                                f"{retriever.relationship_tier(r)}): the link between these tables may be wrong.")
                # E12: a hypothesis that the data and the names support as a reference is not sent back for repair
                if hypotheses is not None and not (Config.SQL_JOIN_DATA_CHECK and sql_semantics_check.join_supported_by_data(
                        engine, schema, j["left_table"], j["left_column"], j["right_table"], j["right_column"])):
                    hypotheses.append(label)
            else:
                warnings.append(f"Join {label} relies on an inferred (unverified) relationship, confidence {r['confidence']}"
                                f" (tier: {r.get('tier', 'unclassified')}).")
            if r.get("financial_use_allowed") is False:
                unapproved.append(label)
            continue
        if probes >= MAX_JOIN_PROBES:
            warnings.append(f"Join {label} is not backed by a known relationship (not probed).")
            continue
        probes += 1
        real = {t.lower(): t for t in schema.tables}
        cols = {t.lower(): {c["name"].lower(): c["name"] for c in i["columns"]} for t, i in schema.tables.items()}
        try:
            probe = query_executor.probe_join(
                engine, real[j["left_table"]], cols[j["left_table"]][j["left_column"]],
                real[j["right_table"]], cols[j["right_table"]][j["right_column"]])
        except (query_executor.ExecutionError, KeyError):
            continue
        if probe["sampled"] and probe["matched"] == 0:
            raise FixableSQLError(
                f"Join {label} matches no values between the two columns and is not a known relationship; "
                "it is probably not a valid join. Use the relationships listed in the context.")
        rate = round(100 * probe["matched"] / probe["sampled"]) if probe["sampled"] else 0
        warnings.append(f"Join {label} is not a declared foreign key ({rate}% of sampled values match).")
    return unapproved


def _scopes(user_id: int, state, protection) -> list:
    key = getattr(state, "connection_key", None)
    if protection is None:
        return [(user_id, key, "user")] if key else []
    return approvals.visible_scopes(protection.principal, key, getattr(state, "connection_id", None))


def _merged_lookup(scopes: list, question: str, tables, schema) -> dict:
    fstore = feedback.get_store()
    merged = {"examples": [], "notes": [], "confirm": [], "reject": [], "ids": [], "owned": []}
    for owner, key, _label in scopes:
        found = fstore.lookup(owner, key, question, tables=tables, schema=schema)
        merged["examples"] += [{**e, "_owner": owner} for e in found["examples"]]
        merged["notes"] += [{**n, "_owner": owner} for n in found["notes"]]
    merged["examples"] = sorted(merged["examples"], key=lambda e: -e["score"])[:2]
    merged["notes"] = merged["notes"][:feedback.MAX_APPLIED]
    merged["owned"] = [(e["_owner"], e["id"]) for e in merged["examples"] + merged["notes"]]
    merged["ids"] = [i for _o, i in merged["owned"]]
    return merged


def _date_scope_check(engine, schema, sql: str, warnings: list, first_attempt: bool) -> None:
    """I1 (DATE_SCOPE_CHECKS): the date column and range of `sql` against the question's period and the date-role evidence
    (core/planning/date_scope.py). Adds statements to `warnings`, or raises FixableSQLError (wrong date column, strong evidence),
    SoftFinding (wrong column on name evidence / boundary error; first attempt only) or ClarificationNeeded (unresolved role
    whose readings give different results). Never silent; an unexpected failure of the check itself only skips it."""
    from core.planning import date_scope
    ev = date_scope.current()
    if ev is None:
        return
    try:
        d = date_scope.analyze(sql, schema, schema.dialect, ev, engine=engine)
    except Exception as exc:  # noqa: BLE001 - the check is a safeguard; the query is not blocked by its own failure
        log.info("Date scope check skipped: %s", type(exc).__name__)
        return
    period = (d.get("period") or {}).get("text", "")
    record = {"question": ev.question, "sql": sql, "first_attempt": first_attempt, "period": d.get("period"),
              "windows": d.get("windows"), "pinned": d.get("pinned"), "tables": d.get("tables"), "error": d.get("error"),
              "actions": []}
    try:
        for a in d["actions"]:
            kind = a["kind"]
            if kind == "wrong_column":
                record["actions"].append({"kind": kind, "strength": a["strength"], "filtered": a["filtered"],
                                          "intended": a["intended"], "table": a["table"]})
                if a["strength"] == "strong":
                    raise FixableSQLError(a["hint"])
                if first_attempt:
                    raise SoftFinding(a["hint"])
                warnings.append("Check this answer (date): " + a["hint"])
            elif kind == "needs_invariance":
                inv = date_scope.invariance(engine, sql, schema, schema.dialect, a["table"], a["filtered"], a["candidates"],
                                            Config.QUERY_TIMEOUT_SECONDS, Config.MAX_RESULT_ROWS)
                record["actions"].append({"kind": "invariance", "table": a["table"], "filtered": a["filtered"], **inv,
                                          "role": "unresolved", "invariant": not inv["different"]})
                if inv["different"]:
                    raise financial_checks.ClarificationNeeded(
                        date_scope.ambiguity_question(period, a["table"], [a["filtered"]] + inv["different"], ev))
                w = a["window"]
                span = date_scope.describe_window(w)
                text = date_scope.invariance_statement(period, a["table"], a["filtered"], inv["identical"], span)
                if inv["failed"]:
                    text += " Other date columns could not be compared: " + ", ".join(inv["failed"]) + "."
                warnings.append(text)
            elif kind == "boundary":
                record["actions"].append({"kind": kind, "table": a["table"], "column": a["column"], "text": a["text"]})
                if first_attempt:
                    raise SoftFinding(a["text"] + " Use a half-open range: >= the first day of the period and < the first day "
                                                  "after it.")
                warnings.append("Check this answer (date): " + a["text"])
            else:
                record["actions"].append({"kind": kind, "text": a["text"]})
                warnings.append(a["text"])
        record["result"] = "accepted"
    except financial_checks.ClarificationNeeded:
        record["result"] = "clarification"
        raise
    except FixableSQLError as exc:
        record["result"] = "soft_finding" if isinstance(exc, SoftFinding) else "repair"
        raise
    except Exception as exc:  # noqa: BLE001 - e.g. the invariance re-run failed: disclose instead of blocking
        record["result"] = f"check_failed:{type(exc).__name__}"
        log.info("Date scope check incomplete: %s", type(exc).__name__)
        if period:
            warnings.append(f"Date note: the date column used for '{period}' could not be verified.")
    finally:
        date_scope.trace(Config.DATE_SCOPE_TRACE_PATH, record)


def _temporal_intent_check(schema, sql: str, question: str | None, warnings: list) -> None:
    """TEMPORAL_INTENT_CHECKS: warnings only (core/planning/temporal_checks.py). Never raises, blocks, rewrites or repairs; a
    failure of the check itself only skips it. Uses the indexed profiles of the bound date evidence when available."""
    if not question:
        return
    try:
        from core.planning import date_scope, temporal_checks
        ev = date_scope.current()
        lines = temporal_checks.warnings_for(question, sql, schema, profiles=(ev.profiles if ev is not None else {}),
                                             as_of=(ev.as_of if ev is not None else Config.AS_OF_DATE), dialect=schema.dialect,
                                             existing=warnings)
        warnings.extend(w for w in lines if w not in warnings)
    except Exception as exc:  # noqa: BLE001 - a safeguard; the query is never affected by its own failure
        log.info("Temporal intent check skipped: %s", type(exc).__name__)


def _schema_changed(engine, schema) -> bool:
    """True when the engine's schema-change counter differs from the one recorded with `schema` (unknown -> False)."""
    seen = getattr(schema, "schema_marker", None)
    if not seen:
        return False
    now = db_connector.schema_marker(engine)
    return bool(now) and now != seen


def _index_user(user_id, state, manager) -> int:
    """The id the open connection's index is stored under (shared indexes, 2026-11-29): the connection owner's for a saved
    connection, the asker's own otherwise. Used ONLY for index reads and refreshes; history, cache, feedback, learned meanings
    and audit stay with the asker. Access to the connection was checked by the application before the question runs."""
    key = getattr(state, "connection_key", None)
    if not key:
        return user_id
    try:
        return (manager or indexer.get_manager()).index_owner(user_id, key)
    except Exception:  # noqa: BLE001 - the asker's own id: never another person's index by accident
        return user_id


def _guard_schema_version(user_id, state, engine, schema, manager):
    """AC-EVO-1: a schema changed since it was read is read again before the question uses it (the index is refreshed by the
    same check the interval would have run). Never raises: on failure the question continues with the schema it had."""
    try:
        if not _schema_changed(engine, schema):
            return schema
        key = getattr(state, "connection_key", None)
        if key:
            mgr = manager or indexer.get_manager()
            live, _st = mgr.refresh_if_stale(user_id, key, engine, schema, label=getattr(state, "connection_label", ""),
                                             db_type=getattr(state, "db_type", ""), force_check=True)
        else:
            with db_connector.engine_lease(engine):
                live = db_connector.introspect_schema(engine)
        log.info("Schema changed since it was read; re-read before answering")
        state.schema = live
        return live
    except Exception as exc:  # noqa: BLE001
        log.warning("Schema version check failed: %s", type(exc).__name__)
        return schema


def _rule_grounded(findings: list) -> list:
    """Drops "filter not asked for" findings on a column whose filter a bound, validated organisation rule requires (the question
    uses the rule's term, so the filter is grounded by the rule). Unchanged when BUSINESS_RULE_CHECKS is off (no rules bound)."""
    if not Config.BUSINESS_RULE_CHECKS or not findings:
        return findings
    from core import rule_enforcement
    cols = rule_enforcement.grounded_columns()
    if not cols:
        return findings
    pat = re.compile(r"^The filter (?:[\w\"`\[\]]+\.)?[\"`\[]?(" + "|".join(map(re.escape, sorted(cols))) + r")[\"`\]]? = '", re.I)
    return [f for f in findings if not pat.match(f)]


def _business_rule_check(engine, schema, sql: str) -> tuple[list, list]:
    """Bound organisation rules (rule_enforcement.current()) judged on the SQL: (repair hints, user warnings). Both name only
    the values the rule itself declares, never values read from the data. Never raises."""
    from core import rule_enforcement
    if not rule_enforcement.current():
        return [], []
    answer_evidence.call("mark", "business_rules")
    try:
        verdicts = rule_enforcement.judge(sql, rule_enforcement.current(), engine, schema, schema.dialect)
    except Exception as exc:  # noqa: BLE001 - no verdict rather than a failed question
        log.info("Business rule check skipped: %s", type(exc).__name__)
        return [], []
    answer_evidence.call("rule_checks", verdicts)
    bad = [v for v in verdicts if v["outcome"] in rule_enforcement.VIOLATIONS]
    return ([rule_enforcement.hint(v) for v in bad], ["Check this answer: " + rule_enforcement.user_message(v) for v in bad])


def _prepare_and_execute(engine, schema, raw_sql: str, inferred: list, warnings: list, timings: dict, protection=None,
                         approved_columns: set | None = None, question: str | None = None,
                         semantic_checks: bool = False, relationships: list | None = None,
                         targeted_checks: bool = False) -> tuple[str, dict]:
    t0 = time.time()
    raw_sql = sql_semantics_check.qualify_equijoined_columns(raw_sql, schema, schema.dialect)
    raw_sql = sql_semantics_check.rewrite_degenerate_count(raw_sql, schema.dialect)
    raw_sql = sql_semantics_check.requalify_misplaced_columns(raw_sql, schema, schema.dialect)
    raw_sql = sql_semantics_check.fix_integer_division(raw_sql, schema.dialect)
    raw_sql = sql_semantics_check.wrap_compound_arms(raw_sql, schema.dialect)
    raw_sql = sql_semantics_check.order_first_n(raw_sql, question or "", schema, schema.dialect)
    raw_sql = sql_semantics_check.count_grouped_rows(raw_sql, question or "", schema.dialect)                          # RC-24
    raw_sql = sql_semantics_check.limit_single_superlative(raw_sql, question or "", schema.dialect, Config.MAX_RESULT_ROWS)  # RC-25
    if Config.SQL_SEMANTIC_CHECKS:
        # deterministic repairs whose intent is provable (core/sql_repairs.py), disclosed to the user; join paths only along
        # declared foreign keys and established (join-path) relationships
        fixed = sql_repairs.rebuild_join_path(raw_sql, schema, list(inferred or []), schema.dialect)
        if fixed != raw_sql:
            warnings.append("The joins were rebuilt along the established relationships between the tables (a connecting table "
                            "was missing, or a join followed no known relationship).")
            raw_sql = fixed
        fixed = sql_repairs.rank_projection(raw_sql, question or "", schema.dialect)
        if fixed != raw_sql:
            warnings.append("The question asks which records rank highest, so the answer lists those records; the ranking measure "
                            "is used for ordering only.")
            raw_sql = fixed
        fixed = sql_repairs.drop_extra_grouping(raw_sql, question or "", schema, schema.dialect)
        if fixed != raw_sql:
            warnings.append("The result is grouped by the requested dimension only (individual record labels were removed from "
                            "the grouping).")
            raw_sql = fixed
        fixed = sql_repairs.drop_key_beside_label(raw_sql, question or "", schema, list(inferred or []), schema.dialect)
        if fixed != raw_sql:
            warnings.append("Records are shown by their names; their internal keys are used for grouping only.")
            raw_sql = fixed
        fixed = sql_repairs.count_entities_not_records(raw_sql, question or "", schema, schema.dialect)
        if fixed != raw_sql:
            warnings.append("The question counts entities, so each entity is counted once (not each of its records).")
            raw_sql = fixed
        # deterministic, provably intended rewrites (core/query_grain.py), disclosed to the user
        grain_sql = query_grain.rewrite_entity_counts(raw_sql, question or "", schema, engine, schema.dialect)
        if grain_sql != raw_sql:
            warnings.append("Each record was counted once: the joins in the query repeat records, so the count uses "
                            "COUNT(DISTINCT ...).")
            raw_sql = grain_sql
        grain_sql = query_grain.rewrite_plural_ranking(raw_sql, question or "", schema.dialect)
        if grain_sql != raw_sql:
            warnings.append("The question asks for several results, so the full ranking is shown instead of only the first row.")
            raw_sql = grain_sql
        grain_sql = sql_semantics_check.rewrite_count_threshold(raw_sql, question or "", schema,
                                                                list(inferred or []) + list(relationships or []), schema.dialect)
        if grain_sql != raw_sql:
            warnings.append("The question counts records per entity, so the records were counted for each entity (a record "
                            "number was compared with the count before).")
            raw_sql = grain_sql
    protected = ((lambda t, c: protection.resolver.decide(t, c).action != "allow") if protection is not None else None)
    if Config.SQL_SEMANTIC_CHECKS:
        cased = sql_semantics_check.rewrite_literal_case(raw_sql, schema, engine, schema.dialect, protected)
        if cased != raw_sql:
            warnings.append("A filter value was written with different capitals than the stored value; the stored spelling was used.")
            raw_sql = cased
    raw_sql, missing_notes = sql_missing_values.rewrite(raw_sql, schema, engine, schema.dialect, protected=protected)
    answer_evidence.call("mark", "validation")
    visible_schema = protection.visible_schema() if protection is not None else schema
    try:
        vq = validate_query(raw_sql, schema=schema, dialect=schema.dialect, max_rows=Config.MAX_RESULT_ROWS, hint_schema=visible_schema)
    except FixableSQLError as exc:
        # RC-17: a misspelled or wrongly qualified column is corrected from the visible schema before a model repair is spent on it
        if "unknown or ambiguous column" not in str(exc):
            raise
        fixed, notes = sql_validator.correct_unknown_columns(raw_sql, visible_schema, schema.dialect)
        if not fixed:
            raise
        vq = validate_query(fixed, schema=schema, dialect=schema.dialect, max_rows=Config.MAX_RESULT_ROWS, hint_schema=visible_schema)
        warnings.extend(notes)
    answer_evidence.call("joins", vq.joins)
    rule_hints, rule_warnings = (_business_rule_check(engine, protection.visible_schema() if protection is not None else schema,
                                                      vq.sql) if Config.BUSINESS_RULE_CHECKS else ([], []))
    if Config.SQL_SEMANTIC_CHECKS:
        answer_evidence.call("mark", "semantic_checks")
        # Executable-but-wrong patterns. A fan-out always inflates a total, so it is checked on every attempt (when repairs cannot
        # remove it the user gets a transparent failure, not a wrong figure). Filters the question never mentions are a heuristic
        # finding (SoftFinding): checked on the first SQL only; if no repair succeeds, the first SQL is used with a warning.
        fan = sql_semantics_check.fanout_findings(vq.sql, schema, engine, schema.dialect)
        if fan:
            # A fan-out in a query without grouping is repaired deterministically by pre-aggregating each total over its own table.
            fixed = sql_semantics_check.rewrite_scalar_fanout(vq.sql, schema, schema.dialect)
            if fixed != vq.sql:
                vq2 = validate_query(fixed, schema=schema, dialect=schema.dialect, max_rows=Config.MAX_RESULT_ROWS)
                if not sql_semantics_check.fanout_findings(vq2.sql, schema, engine, schema.dialect):
                    vq, fan = vq2, []
                    warnings.append("Each total was computed over its own table, because joining the tables would have counted "
                                    "some values more than once.")
        fan += sql_semantics_check.degenerate_count_findings(vq.sql, schema.dialect)
        if fan:
            raise FixableSQLError(" ".join(fan))
        answer_evidence.call("mark", "grain_checks")
        certain = query_grain.findings(vq.sql, question or "", schema, engine, schema.dialect)
        if Config.REQUESTED_ENTITY_STRICT:
            # the question names an entity's name / title, the entity's table is never read, and nothing read holds a copy: the
            # answer would silently miss a requested column - checked on every attempt, never presented as complete
            certain += sql_semantics_check.requested_entity_certain_findings(vq.sql, question or "", schema, schema.dialect)
        if certain:
            raise CertainFinding(" ".join(certain))
        if semantic_checks:
            answer_evidence.call("mark", "semantic_soft_checks")
            soft = _rule_grounded(sql_semantics_check.ungrounded_findings(vq.sql, question or "", schema.dialect))
            soft += sql_semantics_check.unknown_join_findings(vq.joins, schema, list(inferred or []) + list(relationships or []),
                                                              engine=engine)
            soft += sql_semantics_check.aggregation_choice_findings(vq.sql, question or "", schema, schema.dialect)
            soft += sql_semantics_check.missing_aggregation_findings(vq.sql, question or "", schema.dialect)
            soft += sql_semantics_check.distinct_count_findings(vq.sql, question or "", schema.dialect)
            soft += sql_semantics_check.grouping_findings(vq.sql, question or "", schema, schema.dialect)
            soft += sql_semantics_check.requested_entity_findings(vq.sql, question or "", schema, schema.dialect)
            soft += sql_semantics_check.label_grouping_findings(vq.sql, schema, engine, schema.dialect)
            _rels = list(inferred or []) + list(relationships or [])
            soft += sql_semantics_check.key_measure_findings(vq.sql, schema, _rels, schema.dialect)
            soft += sql_semantics_check.count_threshold_findings(vq.sql, question or "", schema, _rels, schema.dialect)
            soft += sql_semantics_check.current_date_findings(vq.sql, question or "", schema, _rels, schema.dialect)
            soft += sql_semantics_check.hierarchy_findings(vq.sql, question or "", schema, _rels, schema.dialect)
            soft += sql_semantics_check.unit_scaling_findings(vq.sql, question or "", schema.dialect)
            soft += sql_semantics_check.never_findings(vq.sql, question or "", schema.dialect)
            soft += sql_semantics_check.absent_value_findings(vq.sql, schema, engine, schema.dialect, protected)
            soft += sql_semantics_check.encoded_date_findings(vq.sql, schema, engine, schema.dialect, protected)      # RC-20
            soft += sql_semantics_check.qualifier_value_findings(vq.sql, question or "", schema, engine, schema.dialect, protected)  # RC-19
            soft += rule_hints
            if soft:
                raise SoftFinding(" ".join(soft))
        elif targeted_checks:
            # A repair of a finding is checked again by the precise checks (a small model often answers a hint with a different
            # wrong query: today's date written out, a subquery instead of the named self-join). One more targeted repair is
            # allowed by the caller; the last attempt is never re-checked, so this cannot loop.
            answer_evidence.call("mark", "targeted_recheck")
            _rels = list(inferred or []) + list(relationships or [])
            again = (sql_semantics_check.current_date_findings(vq.sql, question or "", schema, _rels, schema.dialect)
                     + sql_semantics_check.hierarchy_findings(vq.sql, question or "", schema, _rels, schema.dialect)
                     + sql_semantics_check.unit_scaling_findings(vq.sql, question or "", schema.dialect)
                     + sql_semantics_check.never_findings(vq.sql, question or "", schema.dialect))
            if again:
                raise SoftFinding("The previous correction did not resolve this. " + " ".join(again))
    if rule_hints and semantic_checks:
        raise SoftFinding(" ".join(rule_hints))
    enforced = None
    if protection is not None:
        answer_evidence.call("mark", "data_protection")
        try:
            relaxed = intent_checks.relax_masked_grouping(vq.sql, schema, schema.dialect, protected)
            if relaxed != vq.sql:        # a masked column grouped next to its own table's key: output only, still masked
                vq.sql = relaxed
            enforced = protection.enforce(vq.sql, schema.dialect, engine=engine)
        except data_protection.PolicyDenied as exc:
            raise FixableSQLError(f"Not permitted for your role: {exc}") from exc
    local_warnings = list(vq.warnings) + [n for n in missing_notes if n not in vq.warnings]
    answer_evidence.call("tag", local_warnings, 0, "validator")
    answer_evidence.call("mark", "relationships")
    _ev = len(local_warnings)
    hypothesis_joins: list = []
    unapproved = _check_joins(engine, schema, vq.joins, inferred, local_warnings, hypothesis_joins)
    answer_evidence.call("tag", local_warnings, _ev, "relationships")
    if hypothesis_joins and semantic_checks:
        # a join on a relationship that is not established: one repair (a join path, or no join); if none succeeds the first SQL
        # is used and its answer carries the warning above
        raise SoftFinding(f"The join {hypothesis_joins[0]} rests on a relationship that is not established (a hypothesis, not a "
                          "known link between these tables). Use a relationship listed as a foreign key or as inferred, or "
                          "answer without this join if the question allows it.")
    if Config.FINANCIAL_CHECKS:
        answer_evidence.call("mark", "financial_checks")
        _ev = len(local_warnings)
        fin = financial_checks.check(vq.sql, schema, engine, schema.dialect, approved=approved_columns, question=question)
        if unapproved and fin.get("touches_money"):
            raise financial_checks.ClarificationNeeded(
                f"This calculation joins on {unapproved[0]}, which is only a weak or unconfirmed relationship. "
                "Confirm that this join is correct (or name the right one) before it is used for a financial figure.")
        if fin["clarifications"]:
            raise financial_checks.ClarificationNeeded(fin["clarifications"][0])
        if fin["errors"]:
            raise FixableSQLError(fin["errors"][0])
        local_warnings.extend(w for w in fin["warnings"] if w not in local_warnings)
        answer_evidence.call("tag", local_warnings, _ev, "financial_checks")
    if rule_warnings:
        _ev = len(local_warnings)
        local_warnings.extend(w for w in rule_warnings if w not in local_warnings)
        answer_evidence.call("tag", local_warnings, _ev, "business_rules")
    if Config.DATE_SCOPE_CHECKS:
        answer_evidence.call("mark", "date_scope")
        _ev = len(local_warnings)
        _date_scope_check(engine, schema, vq.sql, local_warnings, semantic_checks)
        answer_evidence.call("tag", local_warnings, _ev, "date_scope")
    if Config.TEMPORAL_INTENT_CHECKS:
        answer_evidence.call("mark", "temporal_intent")
        _ev = len(local_warnings)
        _temporal_intent_check(schema, vq.sql, question, local_warnings)
        answer_evidence.call("tag", local_warnings, _ev, "temporal_intent")
    if Config.EXPLAIN_VALIDATION:
        answer_evidence.call("mark", "explain_cost")
        try:
            plan = query_executor.explain_query(engine, vq.sql, Config.QUERY_TIMEOUT_SECONDS, schema=schema)
        except query_executor.ExecutionError as exc:
            raise FixableSQLError(f"The database rejected the query: {exc}") from exc
        if Config.MAX_ESTIMATED_COST and plan.get("estimated_cost") and plan["estimated_cost"] > Config.MAX_ESTIMATED_COST:
            raise FixableSQLError("The query is estimated to be too expensive; add filters or aggregate the data.")
        if schema.dialect == "mssql" and Config.MSSQL_MAX_PLAN_ROWS and (plan.get("estimated_rows") or 0) > Config.MSSQL_MAX_PLAN_ROWS:
            raise FixableSQLError(f"The query is estimated to return about {plan['estimated_rows']:,} rows; add filters or aggregate the data.")
        if schema.dialect == "sqlite" and Config.SQLITE_MAX_PLAN_ROWS:
            from core import sql_cost
            refusal = sql_cost.cost_refusal(plan.get("estimated_rows"), plan.get("cost_reason", ""), Config.SQLITE_MAX_PLAN_ROWS)
            if refusal:
                raise FixableSQLError("The query is estimated to be too expensive: " + refusal + ".")
    timings["validation"] = round((time.time() - t0) * 1000, 1) + timings.get("validation", 0)
    if Config.SCHEMA_VERSION_GUARD and _schema_changed(engine, schema):
        raise SQLValidationError("The database structure changed while this question was being answered, so nothing was run. "
                                 "Please ask the question again.")
    if semantic_checks and Config.SQL_SEMANTIC_CHECKS:
        # business-intent checks (core/intent_checks.py), only on SQL the database has accepted
        intent = intent_checks.findings(vq.sql, question or "", schema, engine, schema.dialect,
                                        list(inferred or []) + list(relationships or []), protection)
        if intent:
            raise SoftFinding(" ".join(intent))
    if Config.SQL_SEMANTIC_CHECKS:
        local_warnings.extend(w for w in intent_checks.warnings(vq.sql, question or "", schema, schema.dialect)
                              if w not in local_warnings)
    t1 = time.time()
    answer_evidence.call("mark", "execution")
    run_sql = enforced.sql if enforced is not None else vq.sql
    result = query_executor.execute_query(engine, run_sql, Config.QUERY_TIMEOUT_SECONDS, Config.MAX_RESULT_ROWS)
    timings["execution"] = round((time.time() - t1) * 1000, 1)
    if Config.SQL_SEMANTIC_CHECKS:
        # I3: a list of one table's records that the joins repeat, confirmed on the returned rows (before any masking)
        repeated = query_grain.result_findings(vq.sql, result.get("rows") or [], question or "", schema, engine, schema.dialect)
        if repeated:
            raise CertainFinding(" ".join(repeated))
    # completeness of the executed result (core/result_completeness.py): complete / limited / truncated / unverified, counted on
    # the same enforced statement, so row filters apply to every count
    comp = result_completeness.assess(engine, run_sql, result, question or "", schema.dialect,
                                      app_limit_added=bool(getattr(vq, "limit_added", False)), row_cap=Config.MAX_RESULT_ROWS,
                                      timeout=Config.QUERY_TIMEOUT_SECONDS, relationships=_known_relationships(schema, inferred, relationships),
                                      schema=schema, protection=protection)
    result["completeness"] = comp
    if comp["state"] == "truncated":
        result["truncated"] = True   # more rows match than were returned: "at least N" / "M in total", never "N"
        if comp.get("total") is not None:
            result["total_rows"] = comp["total"]
    _ev = len(local_warnings)
    if enforced is not None:
        data_protection.apply_masks(result, enforced.masks)
        result["classifications"] = sorted(enforced.classifications)
        if enforced.row_filtered_tables:
            local_warnings.append("Row-level policy applied to: " + ", ".join(sorted(set(enforced.row_filtered_tables))) + ".")
        if enforced.masks:
            local_warnings.append("Some columns are masked for your role.")
    answer_evidence.call("tag", local_warnings, _ev, "data_protection")
    result = financial_results.annotate(result, run_sql, schema.dialect, schema)
    _ev = len(local_warnings)
    local_warnings.extend((result.get("financial") or {}).get("warnings", []))
    answer_evidence.call("tag", local_warnings, _ev, "financial_results")
    warnings.extend(w for w in local_warnings if w not in warnings)
    return vq.sql, result


def _known_relationships(schema, inferred, relationships) -> list:
    """Declared foreign keys plus the relationships the retrieval used, as child/parent records (for completeness checks)."""
    out = []
    for t, info in (getattr(schema, "tables", {}) or {}).items():
        for fk in info.get("foreign_keys") or []:
            out.append({"child_table": t, "child_column": fk.get("column"), "parent_table": fk.get("ref_table"),
                        "parent_column": fk.get("ref_column")})
    for r in list(inferred or []) + list(relationships or []):
        if isinstance(r, dict) and r.get("child_table") and r.get("parent_table"):
            out.append(r)
    return out


_APPENDED_LIMIT = re.compile(r"\s+LIMIT\s+\d+\s*$", re.I)


def _total_rows(engine, run_sql: str, dialect: str) -> int | None:
    """How many rows the query matches when the appended row cap cut it off: COUNT(*) over the same validated, policy-enforced
    statement without the cap (one bounded read-only query). None when it cannot be counted cheaply."""
    if dialect in ("mssql", "mongodb") or not _APPENDED_LIMIT.search(run_sql or ""):
        return None
    try:
        r = query_executor.execute_query(engine, "SELECT COUNT(*) AS n FROM (" + _APPENDED_LIMIT.sub("", run_sql) + ") AS _all",
                                         Config.QUERY_TIMEOUT_SECONDS, 1)
        return int(r["rows"][0]["n"])
    except Exception as exc:  # noqa: BLE001 - "at least N" is still said
        log.info("Total row count skipped: %s", type(exc).__name__)
        return None


def _result_key(result: dict) -> tuple:
    """Order-insensitive fingerprint of a result (rows and columns), for comparing candidate answers."""
    def norm(v):
        if isinstance(v, bool):
            return float(v)
        if isinstance(v, (int, float)) or hasattr(v, "quantize"):
            return round(float(v), 2)
        return str(v).strip().lower() if v is not None else None
    rows = result.get("rows") or []
    canon = sorted((tuple(sorted((norm(v) for v in (r.values() if isinstance(r, dict) else r)), key=repr)) for r in rows), key=repr)
    return (len(result.get("columns") or []), tuple(canon))


def _vote_is_decided(cands: list, remaining: int) -> bool:
    """True when the vote can no longer change the main answer: the main answer is replaced only when strictly more candidates
    agree on another result, so once the main answer's group is at least as large as the largest other group plus every candidate
    still to come, further samples cannot change the outcome (exact early stop; the result is identical to sampling them all)."""
    if not cands or cands[0][0] != "main":
        return False
    groups: dict = {}
    for c in cands:
        groups.setdefault(_result_key(c[2]), []).append(c)
    main_key = _result_key(cands[0][2])
    other = max((len(g) for k, g in groups.items() if k != main_key), default=0)
    return len(groups[main_key]) >= other + remaining


def _self_consistency(out, llm, engine, schema, question, context_text, history, state, inferred, protection, approved_columns,
                      deadline: float | None = None):
    """Execution-guided self-consistency: sample further SQL candidates, run each through the same validation and checks, and keep
    the result that most candidates agree on. The main answer is replaced only when strictly more candidates agree on another
    result; a failed main answer is rescued only by at least two agreeing candidates. Clarifications are never overridden."""
    cands = []
    if out.status == "ok":
        cands.append(("main", out.sql, out.result, []))
    base_seed = Config.SQL_CANDIDATE_SEED
    samples = Config.SQL_CANDIDATES - 1
    stopped_early = False
    for i in range(samples):
        if out.status == "ok" and _vote_is_decided(cands, samples - i):
            stopped_early = True   # no remaining candidates could outvote the main answer
            break
        if deadline is not None and time.time() > deadline:
            out.warnings.append(f"The time limit for this question was reached after {i} of {samples} additional candidate "
                                f"queries were generated ({max(0, len(cands) - (1 if out.status == 'ok' else 0))} passed every "
                                "check); the answer was chosen among those.")
            break
        try:
            raw = llm.generate_rag_sql(question, context_text, schema.dialect, history, state.last_sql,
                                       temperature=Config.SQL_CANDIDATE_TEMPERATURE,
                                       seed=None if base_seed < 0 else base_seed + i)
        except llm_engine.LLMError:
            break
        kind, value = llm.split_clarification(raw)
        if kind != "sql":
            continue
        try:
            w: list = []
            sql_i, res_i = _prepare_and_execute(engine, schema, value, inferred, w, {}, protection, approved_columns, question,
                                                semantic_checks=True)
            cands.append(("sample", sql_i, res_i, w))
        except Exception:  # noqa: BLE001 - a candidate that fails any check simply does not vote
            continue
    groups: dict = {}
    for c in cands:
        groups.setdefault(_result_key(c[2]), []).append(c)
    if not groups:
        return
    best = max(groups.values(), key=lambda g: (len(g), any(c[0] == "main" for c in g)))
    main_group = next((g for g in groups.values() if any(c[0] == "main" for c in g)), None)
    if main_group is not None:
        if best is main_group or len(best) <= len(main_group):
            out.candidates = {"sampled": len(cands) - 1, "agreeing_with_answer": len(main_group), "stopped_early": stopped_early}
            return
    elif len(best) < 2:
        return
    winner = best[0]
    out.sql, out.result, out.status, out.http_status, out.error = winner[1], winner[2], "ok", 200, ""
    out.warnings.extend(w for w in winner[3] if w not in out.warnings)
    out.candidates = {"sampled": len(cands) - (1 if main_group else 0), "agreeing_with_answer": len(best), "replaced_main": True}


_FUTURE_Q = re.compile(r"(?i)\b(forecast\w*|predict\w*|projection\w*)\b|\bwill\b.*\b(next|coming|upcoming)\s+(day|days|week|weekend|month|"
                       r"quarter|year|summer|winter|spring|autumn|fall|season)\b|\bin the future\b")
FORECAST_REFUSAL = ("The database holds recorded data only, and it has no records for that future period, so this cannot be answered "
                    "from it: DataPilot does not forecast. You can ask for the same figure for a past period (for example last month).")


def _no_recorded_answer(result: dict | None) -> bool:
    """No rows, or only zero/NULL values (COUNT = 0, SUM = NULL)."""
    rows = (result or {}).get("rows") or []
    if not rows:
        return True
    vals = [v for r in rows for v in (r.values() if isinstance(r, dict) else r)]
    return all(v is None or (isinstance(v, (int, float)) and not isinstance(v, bool) and v == 0) for v in vals)


def run_question(*, user_id: int, state, question: str, history: list, manager=None, llm=llm_engine,
                 narrate: bool = True, use_rag: bool | None = None, protection=None, approved_columns: set | None = None) -> PipelineResult:
    engine = state.engine
    token = None
    ev_token = None
    if Config.ANSWER_EVIDENCE_CAPTURE:
        from core import answer_evidence
        ev_token = answer_evidence.start(question=question, user_id=user_id, connection_key=getattr(state, "connection_key", None))
    if Config.DATE_SCOPE_CHECKS or Config.TEMPORAL_INTENT_CHECKS:
        from core.planning import date_scope
        token = date_scope.bind(date_scope.DateEvidence(question=question or "", as_of=Config.AS_OF_DATE))
    br_token = None
    if Config.BUSINESS_RULE_CHECKS:
        from core import rule_enforcement
        br_token = rule_enforcement.bind([])     # filled in _run_question once tenant, connection and tables are known
    try:
        with db_connector.engine_lease(engine):
            out = _run_multi_part(user_id=user_id, state=state, engine=engine, question=question, history=history,
                                  manager=manager, llm=llm, narrate=narrate, use_rag=use_rag, protection=protection,
                                  approved_columns=approved_columns)
        _record_history(user_id, state, question, history, protection, out)
        if ev_token is not None:
            exported = answer_evidence.call("export", out)     # never raises
            if isinstance(exported, dict):
                out.evidence = exported
        return out
    finally:
        if token is not None:
            date_scope.unbind(token)
        if br_token is not None:
            rule_enforcement.unbind(br_token)
        if ev_token is not None:
            answer_evidence.finish(ev_token)


# a reply that asks WHERE something is (which table / column / which X is meant) rather than what the user means
_LOCATION_Q = re.compile(r"\b(which|what)\s+(table|column|field)s?\b|\bcolumn name\b|\b(table|column)s?\s+(contains?|holds?|"
                         r"represents?|identif\w*|indicates?)\b|\bare you referring to\b|\bwhich (specific )?\w+ (do you mean|should)\b",
                         re.I)
LOCATION_RETRY_NOTE = ("IMPORTANT: the table and column names here are internal codes, so the user cannot tell you which table or column "
                       "holds something. Do not ask that. Choose the columns whose data descriptions and value examples fit the question "
                       "(for example a category column whose values are genres for 'genre'), and answer with SQL. Questions that say "
                       "'each X' or 'per X' mean all X, not one specific X. Only if no column could plausibly hold the information, "
                       "reply that the database does not record it.")


class _SkipHistory(Exception):
    pass


def _part_view(question: str, o: PipelineResult) -> dict:
    res = o.result or {}
    return {"question": question, "status": o.status, "sql": o.sql or o.raw_sql, "columns": res.get("columns") or [],
            "rows": res.get("rows") or [], "row_count": res.get("row_count") or 0, "truncated": bool(res.get("truncated")),
            "total_rows": res.get("total_rows"), "execution_time_ms": res.get("execution_time_ms") or 0,
            "narration": o.narration, "summary": o.summary, "chart": o.chart, "warnings": list(o.warnings),
            "error": o.error, "clarification": o.clarification, "attempts": o.attempts}


def _run_multi_part(*, user_id, state, engine, question, history, manager, llm, narrate, use_rag, protection, approved_columns):
    """A question asking for several separate results is answered part by part (core/planning/decompose.py); every other question
    goes through _run_question unchanged. Also used when the model answered one question with several statements."""
    def one(q):
        return _run_question(user_id=user_id, state=state, engine=engine, question=q, history=history, manager=manager, llm=llm,
                             narrate=narrate, use_rag=use_rag, protection=protection, approved_columns=approved_columns)
    if not Config.MULTI_PART_QUESTIONS or catalog_answer.classify(question):
        return one(question)
    from core.planning import decompose
    t0 = time.time()
    parts = decompose.split(question, llm, Config.MULTI_PART_MAX) if decompose.may_be_multi(question) else None
    split_ms = round((time.time() - t0) * 1000, 1)
    first = None
    if not parts:
        first = one(question)
        if not (first.status == "blocked" and "single SELECT" in (first.error or "")):
            if split_ms > 1:
                first.timings_ms["split"] = split_ms
            return first
        # the model answered with several statements: the question asks for several results
        parts = decompose.split(question, llm, Config.MULTI_PART_MAX)
        if not parts:
            return first
    t_start = time.time()
    outs = [(p, one(p)) for p in parts]
    ok = [o for _p, o in outs if o.status == "ok"]
    main = ok[0] if ok else outs[0][1]
    out = PipelineResult(status=main.status, http_status=main.http_status, sql=main.sql, raw_sql=main.raw_sql, error=main.error,
                         clarification=main.clarification, result=main.result, summary=main.summary, chart=main.chart,
                         rag=main.rag, attempts=sum(o.attempts for _p, o in outs))
    if ok and len(ok) < len(outs):
        out.status, out.error, out.clarification, out.http_status = "ok", "", "", 200
    out.parts = [_part_view(p, o) for p, o in outs]
    lines = []
    for i, (p, o) in enumerate(outs, 1):
        said = o.narration or o.summary if o.status == "ok" else (o.clarification or o.error)
        lines.append(f"{i}. {p}\n{said}")
        out.warnings.extend(f"Part {i}: {w}" for w in o.warnings if f"Part {i}: {w}" not in out.warnings)
    out.narration = f"This question asks for {len(outs)} separate results, so each was answered on its own.\n\n" + "\n\n".join(lines)
    out.summary = out.narration if not ok else main.summary
    out.timings_ms = {"split": split_ms, "parts": [o.timings_ms for _p, o in outs], "total": round((time.time() - t_start) * 1000 + split_ms, 1)}
    out.usage = llm.get_usage()
    out.rag = {**(main.rag or {}), "parts": len(outs), "tables": sorted({t for _p, o in outs for t in ((o.rag or {}).get("tables") or [])})}
    return out


def _record_history(user_id, state, question, history, protection, out) -> None:
    """Every outcome is recorded for the organisation's history knowledge; only successful first questions are ever retrieved."""
    ckey = getattr(state, "connection_key", None)
    if not (Config.HISTORY_KNOWLEDGE and ckey and question):
        return
    try:
        from core.rag import history_knowledge
        store = history_knowledge.get_store()
        if store is None:
            return
        tenant = getattr(getattr(protection, "principal", None), "tenant_id", None) if protection is not None else None
        tenant = tenant if tenant is not None else (local_models.current_tenant() or f"user:{user_id}")
        tables = list((out.rag or {}).get("tables") or [])
        fps = getattr(getattr(state, "schema", None), "table_fingerprints", None) or {}
        sql_tables = [t for t in fps if re.search(r"\b" + re.escape(t) + r"\b", out.sql or "", re.I)] if out.sql else []
        store.record(tenant, ckey, user_id, question=question, sql=out.sql or "", status=out.status,
                     row_count=(out.result or {}).get("row_count"), answer=out.narration or out.clarification or out.error or "",
                     tables=sql_tables or tables, fingerprints={t: fps.get(t, "") for t in (sql_tables or tables)},
                     follow_up=bool(history) and history_knowledge.depends_on_context(question))
    except Exception as exc:  # noqa: BLE001 - recording never affects the answer
        log.warning("History knowledge record failed: %s", type(exc).__name__)


def _bind_date_evidence(user_id, ckey, manager, rules, tenant, question) -> None:
    """I1: fills the bound date-scope evidence (index table states, user-confirmed definitions, validated terms) in place."""
    from core.planning import date_scope
    ev = date_scope.current()
    if ev is None:
        return
    store = index_id = None
    if ckey:
        try:
            store = (manager or indexer.get_manager()).store
            row = store.get_index(user_id, ckey)
            index_id = row["id"] if row else None
        except Exception as exc:  # noqa: BLE001 - evidence is optional; the check then has less of it
            log.info("Date evidence lookup failed: %s", type(exc).__name__)
    loaded = date_scope.load_evidence(question, store=store, user_id=user_id, index_id=index_id, connection_key=ckey,
                                      rules=rules, tenant=tenant, as_of=ev.as_of)
    ev.question, ev.profiles, ev.definitions, ev.terms = loaded.question, loaded.profiles, loaded.definitions, loaded.terms



def _finish_answer(out: PipelineResult, llm, question: str, narrate: bool, protection, t_start: float) -> PipelineResult:
    """Local summary, chart and narration of an answered question (shared by the SQL and the MongoDB paths)."""
    if out.status == "ok":
        try:
            res = out.result
            out.summary = answer_summary.summarize(question, res["columns"], res["rows"], res.get("row_count"), bool(res.get("truncated")),
                                                   masked=res.get("masked_columns"))
            units = narration_check.sql_units(out.sql) if out.sql else []
            if units and out.summary:
                out.summary += " (" + "; ".join(units) + ".)"
            out.chart = answer_summary.primary_chart(res["columns"], res["rows"], bool(res.get("truncated")))
        except Exception as exc:  # noqa: BLE001
            log.warning("Local answer summary failed: %s", type(exc).__name__)
    if out.status == "ok" and narrate and protection is not None and not protection.ai_may_see_result(set(out.result.get("classifications", []))):
        narrate = False
        out.warnings.append("The AI-written explanation was skipped because this result may not be given to the AI model under "
                            "your organisation's policy; the summary below is computed from the rows.")
    if out.status == "ok" and narrate and not out.narration:
        out.narration = _checked_narration(out, llm, question)
    if out.status == "ok" and (not out.narration or out.narration.startswith("Returned ")):
        out.narration = out.summary or out.narration
    if out.status == "ok":
        _disclose_completeness(out)
    out.usage = llm.get_usage()
    out.timings_ms["total"] = round((time.time() - t_start) * 1000, 1)
    return out


def _disclose_completeness(out: PipelineResult) -> None:
    """A result that is not plainly complete is never presented as complete: its completeness notes are added to the warnings, and
    the first note is appended to the answer text unless the answer already states the limitation (the total and 'first N')."""
    comp = (out.result or {}).get("completeness") or {}
    notes = [n for n in comp.get("notes") or [] if n]
    if not notes:
        return
    out.warnings.extend(n for n in notes if n not in out.warnings)
    text = out.narration or ""
    if notes[0] in text:
        return
    total = comp.get("total")
    mentions_total = total is not None and bool(re.search(r"(?<![\d.,])(" + re.escape(f"{total:,}") + "|" + str(total) + r")(?![\d])",
                                                          text))
    partial_words = bool(re.search(r"(?i)\b(first|shown|top|of the|at least)\b", text))
    if comp.get("state") == "truncated" and mentions_total and partial_words:
        return       # the answer already says "M in total, the first N shown"
    if comp.get("state") == "limited" and not comp.get("ties") and (total is None or mentions_total):
        return
    out.narration = (text.rstrip() + "\n\n" if text else "") + "Note: " + notes[0]


def _checked_narration(out: PipelineResult, llm, question: str) -> str:
    """Narration from all rows of a small result and exact column statistics, checked against the full result
    (core/narration_check.py). A narration with problems is rewritten once with the problems named; if it is still wrong, the
    answer is the summary computed from the rows (never a narration that misstates the result)."""
    res = out.result
    kw = {}
    units = narration_check.sql_units(out.sql) if out.sql else []
    if units:
        kw["units"] = units
    if res.get("truncated"):
        kw["truncated"] = True          # "at least N" / "N in total, the first M shown", never "there are N"
        if res.get("total_rows") is not None:
            kw["total_rows"] = res["total_rows"]
    comp = res.get("completeness") or {}
    if comp.get("notes"):
        kw["completeness_notes"] = list(comp["notes"])
    try:
        text = llm.generate_narration(question, res["columns"], res["rows"], res["row_count"], **kw)
    except TypeError:   # a narration provider that knows only the cut-off flag
        for k in ("total_rows", "units", "completeness_notes"):
            kw.pop(k, None)
        text = llm.generate_narration(question, res["columns"], res["rows"], res["row_count"], **kw)
    if not text or text.startswith("Returned "):
        return text

    def check(t):
        return narration_check.problems(t, question, res["columns"], res["rows"], res["row_count"], total_rows=res.get("total_rows"),
                                        truncated=bool(res.get("truncated")), completeness=comp)
    try:
        found = check(text)
    except Exception as exc:  # noqa: BLE001 - the check is a safeguard; an unchecked narration is still better than none
        log.info("Narration check skipped: %s", type(exc).__name__)
        return text
    if not found:
        return text
    out.timings_ms["narration_retries"] = 1
    answer_evidence.call("narration_problems", found)
    try:
        second = llm.generate_narration(question, res["columns"], res["rows"], res["row_count"], problems=found, previous=text, **kw)
    except TypeError:   # a narration provider without the correction parameters
        second = ""
    left = check(second) if second and not second.startswith("Returned ") else None
    if left == []:
        return second
    if left and all(narration_check.is_list_problem(p) for p in left):
        # every fact is right and only the list is partial: keep the AI text and say plainly that it names some of the rows
        return second.rstrip() + f" (These are some of the {res['row_count']:,} rows; the table lists all of them.)"
    listed = narration_check.listing(res["columns"], res["rows"])
    return (out.summary or "") + (f" All rows: {listed}." if listed else "")


def _hidden_paths(schema, visible) -> set:
    """MongoDB field paths (dotted) a protected user may not see: in the catalog but not in the visible catalog."""
    from core.engines import mongodb
    def paths(sc):
        return {(t, mongodb.mongo_path(c["name"])) for t, info in sc.tables.items() for c in info.get("columns", [])}
    return {p for _t, p in paths(schema) - paths(visible)}


def _answer_mongo(out: PipelineResult, llm, engine, schema, question: str, context: str, state, t_start: float,
                  hidden: set | None = None) -> None:
    """Generate (local model) -> validate (core/mongo_query.validate) -> execute read-only; bounded repair like the SQL path.
    `schema` is the catalog the user may see (column protection); `hidden` field paths are also removed from every result row,
    because a pipeline can return whole documents."""
    from core import mongo_query
    today = llm.reference_date() if hasattr(llm, "reference_date") else ""
    prompt = mongo_query.PROMPT.format(database=getattr(engine, "database", ""), today=today, context=context,
                                       previous=getattr(state, "last_sql", "") or "", question=question)
    t0 = time.time()
    try:
        raw = llm.generate_json(prompt)
    except Exception as exc:  # noqa: BLE001 - a non-JSON reply is repaired below
        raw = str(exc)
    out.timings_ms["generation"] = round((time.time() - t0) * 1000, 1)
    attempt = 0
    while True:
        try:
            spec = mongo_query.parse_reply(raw)
            if "clarification" in spec:
                out.status, out.clarification = "clarification", spec["clarification"]
                break
            coll, pipeline, warns = mongo_query.validate(spec, schema, Config.MAX_RESULT_ROWS)
            out.raw_sql = mongo_query.render(spec["collection"], spec["pipeline"])
            out.warnings.extend(warns)
            t1 = time.time()
            out.result = mongo_query.execute(engine, coll, pipeline, Config.MAX_RESULT_ROWS)
            if hidden:
                mongo_query.drop_hidden(out.result, hidden)
            out.timings_ms["execution"] = round((time.time() - t1) * 1000, 1)
            out.sql = mongo_query.render(coll, pipeline)
            out.status = "ok"
            break
        except (mongo_query.FixableMongoError, query_executor.ExecutionError) as exc:
            out_of_time = time.time() - t_start > Config.QUESTION_DEADLINE_SECONDS
            if attempt >= Config.SQL_MAX_REPAIR_ATTEMPTS or out_of_time:
                if isinstance(exc, query_executor.ExecutionError):
                    out.status, out.http_status, out.error = "error", 400, f"Database error: {exc}"
                else:
                    out.status, out.http_status, out.error = "blocked", 400, str(exc)
                break
            attempt += 1
            failed = out.raw_sql or (raw if isinstance(raw, str) else json.dumps(raw, default=str))
            try:
                raw = llm.generate_json(mongo_query.REPAIR.format(error=safe_error_for_llm(str(exc)), context=context,
                                                                 failed=str(failed)[:4000], question=question))
            except Exception as gen_exc:  # noqa: BLE001
                raw = str(gen_exc)
        except mongo_query.MongoQueryError as exc:
            out.status, out.http_status, out.error = "blocked", 400, str(exc)
            break
    out.attempts = attempt + 1

def _run_question(*, user_id: int, state, engine, question: str, history: list, manager, llm, narrate: bool,
                  use_rag: bool | None, protection=None, approved_columns: set | None = None) -> PipelineResult:
    out = PipelineResult()
    if protection is not None:
        question, redacted = data_protection.redact_text(question)
        if redacted:
            out.warnings.append("Sensitive values in the question (" + ", ".join(sorted(set(redacted))) + ") were removed before processing.")
    llm.reset_usage()
    t_start = time.time()
    schema = state.schema
    iuid = _index_user(user_id, state, manager)
    if Config.SCHEMA_VERSION_GUARD:
        schema = _guard_schema_version(iuid, state, engine, schema, manager)
    use_rag = Config.RAG_ENABLED if use_rag is None else use_rag
    kind = catalog_answer.classify(question) if Config.CATALOG_ANSWERS else None
    if kind:
        # questions about the database itself are answered from the catalog the user may see, never from engine catalogs
        vis = protection.visible_schema() if protection is not None else schema
        cstore = None
        if getattr(state, "connection_key", None):
            try:
                cstore = (manager or indexer.get_manager()).store
                cstore = protection.wrap_store(cstore) if protection is not None else cstore
            except Exception:  # noqa: BLE001 - meanings are optional
                cstore = None
        t0 = time.time()
        res = catalog_answer.answer(kind, question, vis, engine=engine, store=cstore, user_id=iuid,
                                    connection_key=getattr(state, "connection_key", None), llm=llm if narrate else None,
                                    protection=protection)
        out.timings_ms["catalog"] = round((time.time() - t0) * 1000, 1)
        out.rag = {"used": False, "catalog": kind}
        if "clarification" in res:
            out.status, out.clarification = "clarification", res["clarification"]
        else:
            out.status, out.result, out.sql, out.narration, out.summary = "ok", res, "", res["narration"], res["summary"]
        out.usage, out.timings_ms["total"] = llm.get_usage(), round((time.time() - t_start) * 1000, 1)
        return out
    context_text = ""
    inferred: list = []
    rel_hints: list = []  # relationships shown in the context; used for concrete repair hints
    out.rag = {"used": False}

    if use_rag and getattr(state, "connection_key", None):
        mgr = manager or indexer.get_manager()
        key = state.connection_key
        try:
            schema, idx_status = mgr.refresh_if_stale(
                iuid, key, engine, schema, label=getattr(state, "connection_label", ""),
                db_type=getattr(state, "db_type", ""))
            state.schema = schema
        except Exception as exc:  # noqa: BLE001
            log.warning("Freshness check failed: %s", type(exc).__name__)
            idx_status = mgr.status(iuid, key, schema.fingerprint)
        out.rag["index_state"] = idx_status.get("state")
        answer_evidence.call("index_state", idx_status.get("state"))
        if idx_status.get("state") == "ready":
            t0 = time.time()
            try:
                overrides = None
                try:
                    overrides = {"confirm": [], "reject": set()}
                    for owner, skey, _l in _scopes(user_id, state, protection):
                        part = feedback.get_store().relationship_overrides(owner, skey, schema)
                        overrides["confirm"] += part["confirm"]
                        overrides["reject"] |= part["reject"]
                except Exception as exc:  # noqa: BLE001 - retrieval continues without human relationship decisions; logged
                    log.warning("Relationship confirmations could not be loaded: %s", type(exc).__name__)
                    out.warnings.append("Confirmed or rejected relationships could not be loaded; inferred relationships were used.")
                value_hits = []
                if Config.VALUE_LINKING:
                    from core.rag import value_linking
                    vis_schema = protection.visible_schema() if protection else schema
                    visible = ({f"{tn}.{c['name']}".lower() for tn, info in vis_schema.tables.items() for c in info.get("columns", [])}
                               if protection else None)
                    value_hits = value_linking.link_values(engine, vis_schema, question, Config.VALUE_LINKING_BUDGET_SECONDS,
                                                           visible_columns=visible)
                    out.rag["value_hits"] = value_hits
                retrieval = retriever.build_context(protection.wrap_store(mgr.store) if protection else mgr.store, iuid, key,
                                                    protection.visible_schema() if protection else schema, question, history,
                                                    state.last_sql, analyzer=llm.analyze_question, overrides=overrides,
                                                    value_hits=value_hits)
            except Exception as exc:  # noqa: BLE001
                log.warning("Retrieval failed: %s", type(exc).__name__)
                retrieval = None
                out.warnings.append("Semantic retrieval failed; used the full schema instead.")
                answer_evidence.call("retrieval_failed", exc)
            out.timings_ms["retrieval"] = round((time.time() - t0) * 1000, 1)
            if retrieval is not None:
                out.rag.update({"used": True, "mode": retrieval.mode, "tables": retrieval.tables,
                                "connectors": retrieval.connectors, "analysis": retrieval.analysis,
                                "docs_considered": retrieval.docs_considered,
                                "context_chars": len(retrieval.context),
                                "columns": {t: list(c or []) for t, c in (retrieval.columns_included or {}).items()}})
                _ev_n = len(out.warnings)
                out.warnings.extend(w for w in retrieval.warnings if w not in out.warnings)
                answer_evidence.call("retrieval", retrieval, value_hits, list(retrieval.relationships_included or []))
                answer_evidence.call("tag", out.warnings, _ev_n, "retrieval")
                if retrieval.insufficient:
                    out.status, out.clarification = "clarification", retrieval.clarification
                    out.usage, out.timings_ms["total"] = llm.get_usage(), round((time.time() - t_start) * 1000, 1)
                    return out
                context_text = retrieval.context
                out.rag["undefined_terms"] = list(getattr(retrieval, "undefined_terms", []) or [])
                inferred = retrieval.inferred_relationships_used
                rel_hints = list(retrieval.relationships_included or [])
        elif len(schema.tables) > Config.LEGACY_FULL_SCHEMA_MAX_TABLES:
            out.status, out.http_status = "indexing", 409
            out.error = _index_blocked_message(idx_status)
            return out
        else:
            out.warnings.append(
                f"The semantic index is not ready ({idx_status.get('state')}); answered from the full schema instead.")

    learned = None
    if getattr(state, "connection_key", None):
        try:
            fstore = feedback.get_store()
            learned = _merged_lookup(_scopes(user_id, state, protection), question, out.rag.get("tables"), schema)
            section = fstore.render_prompt_section(learned)
            if section:
                context_text = (context_text or (protection.visible_schema().schema_text if protection else schema.schema_text)) + "\n" + section
                for owner in {o for o, _i in learned["owned"]}:
                    fstore.mark_applied(owner, [i for o, i in learned["owned"] if o == owner])
                out.rag["learned"] = learned["ids"]
                if protection is not None:
                    out.rag["learned_explanation"] = approvals.get_service().explain(protection.principal, learned["owned"])
        except Exception as exc:  # noqa: BLE001
            log.warning("Learning memory lookup failed: %s", type(exc).__name__)

    prompt_schema_text = protection.visible_schema().schema_text if protection else schema.schema_text
    tenant = getattr(getattr(protection, "principal", None), "tenant_id", None) if protection is not None else None
    tenant = tenant if tenant is not None else (local_models.current_tenant() or f"user:{user_id}")
    ckey = getattr(state, "connection_key", None)
    if ckey and Config.HISTORY_KNOWLEDGE:
        # the organisation's earlier answers to similar questions (12 months), re-validated against the current visible schema;
        # for any self-contained question, also in the middle of a conversation (not for one that depends on earlier turns)
        try:
            from core.rag import history_knowledge
            if history and history_knowledge.depends_on_context(question):
                raise _SkipHistory
            hstore = history_knowledge.get_store()
            vis_schema = protection.visible_schema() if protection is not None else schema
            examples = hstore.search(tenant, ckey, question, schema=vis_schema, dialect=schema.dialect,
                                     verdicts=lambda uids: history_knowledge.feedback_verdicts(uids, ckey)) if hstore else []
            if examples:
                context_text = (context_text or prompt_schema_text) + "\n" + history_knowledge.render_section(examples)
                out.rag["history_examples"] = [{"id": e["id"], "similarity": e["similarity"], "verified": e["verified"],
                                                "created_at": e["created_at"], "schema_changed": e["schema_changed"]} for e in examples]
        except _SkipHistory:
            pass
        except Exception as exc:  # noqa: BLE001 - history is supporting knowledge; the question is still answered without it
            log.warning("History knowledge lookup failed: %s", type(exc).__name__)
    if ckey and Config.COMPANY_DOCS:
        # passages of the organisation's uploaded documents that concern this question, with their source
        try:
            from core.rag import company_docs
            dstore = company_docs.get_store()
            words = {w for t, info in schema.tables.items() for n in [t] + [c["name"] for c in info.get("columns", [])]
                     for w in company_docs._hk.tokens(" ".join(re.split(r"[_\W]+", n)))}
            passages = dstore.search(tenant, ckey, question, schema_words=words) if dstore else []
            if passages:
                context_text = (context_text or prompt_schema_text) + "\n" + company_docs.render_section(passages)
                out.rag["documents"] = [{"doc_id": p["doc_id"], "filename": p["filename"], "version": p["version"],
                                         "passage": p["passage"], "score": p["score"]} for p in passages]
        except Exception as exc:  # noqa: BLE001 - documents are supporting knowledge
            log.warning("Company documents lookup failed: %s", type(exc).__name__)
    rtables = list(out.rag.get("tables") or []) + list(out.rag.get("connectors") or [])
    rules = business_rules.get_store() if ckey else None
    answer_evidence.call("set_tenant", tenant)
    answer_evidence.call("learned", out.rag.get("learned"))
    if Config.DATE_SCOPE_CHECKS or Config.TEMPORAL_INTENT_CHECKS:
        _bind_date_evidence(iuid, ckey, manager, rules, tenant, question)
        if answer_evidence.current() is not None:
            from core.planning import date_scope as _ds
            answer_evidence.call("date_evidence", _ds.current())
    if Config.TEMPORAL_ENGINE and engine.dialect.name == "sqlite" and out.rag.get("tables"):
        try:  # date-column roles from the data for the retrieved tables (no values; only columns the user may see)
            from core.discovery import service as discovery
            vis = protection.visible_schema() if protection else schema
            visible = {(t, c["name"]) for t, info in vis.tables.items() for c in info["columns"]}
            section = discovery.prompt_section(engine, schema, question, [t for t in out.rag["tables"] if t in vis.tables], visible)
            if section:
                context_text = (context_text or prompt_schema_text) + "\n" + section
                out.rag["date_roles"] = True
        except Exception as exc:  # noqa: BLE001 - optional context; the question is still answered
            log.warning("Temporal engine context failed: %s", type(exc).__name__)
    if rules is not None and rtables:
        try:
            section = rules.prompt_section(tenant, ckey, rtables)
            if section:
                context_text = (context_text or prompt_schema_text) + "\n" + section
                out.rag["business_rules"] = True
                if answer_evidence.current() is not None:     # the rules prompt_section rendered (same store call, read-only)
                    answer_evidence.call("business_rules", rules.active(tenant, ckey, rtables))
        except Exception as exc:  # noqa: BLE001 - rules are optional context; the question is still answered
            log.warning("Business rules lookup failed: %s", type(exc).__name__)
    if Config.BUSINESS_RULE_CHECKS and rules is not None:
        try:  # validated, declared rules whose term the question uses (the tenant's own rules for this connection only)
            from core import rule_enforcement
            rule_enforcement.load(rule_enforcement.applicable(rules.active(tenant, ckey, validation="validated"), question))
        except Exception as exc:  # noqa: BLE001 - enforcement is optional; the question is still answered
            log.warning("Business rule enforcement setup failed: %s", type(exc).__name__)
    names_mute = False
    if Config.DATA_FIRST_RETRIEVAL:
        try:
            names_mute = retriever.names_uninformative(schema)
        except Exception:  # noqa: BLE001
            names_mute = False
        if names_mute and context_text:
            context_text = ("NOTE: table and column names in this database are not meaningful. Identify the right tables and "
                            "columns from their data descriptions, value examples, value types, date roles and relationships "
                            "below; ask which column holds something only if no column fits.\n" + context_text)
    if Config.ANSWERABILITY_CHECK and out.rag.get("used") and not history and not out.rag.get("learned") and not names_mute:
        # A question that asks FOR an attribute the database does not record is declined with the reason, instead of being answered
        # from a loosely related column. Terms the organisation has defined (validated business rules) are not missing.
        try:
            from core import answerability
            words = answerability.target_words(question)
            if words:
                rstore = protection.wrap_store(mgr.store) if protection else mgr.store
                ev = retriever.term_evidence(rstore, iuid, state.connection_key, protection.visible_schema() if protection else schema,
                                             question, words)
                defined = ({r["name"] for r in rules.active(tenant, ckey, validation="validated")} if rules is not None else set())
                values = {w.lower() for h in (out.rag.get("value_hits") or []) for w in str(h.get("value", "")).split()}
                opaque = (retriever.unexplained_entity_tables(rstore, iuid, state.connection_key,
                                                              protection.visible_schema() if protection else schema)
                          if answerability.subject_target(question) else [])
                verdict = answerability.assess(question, ev, defined, values, opaque)
                if verdict:
                    closest = ", ".join((out.rag.get("tables") or [])[:4])
                    out.status = "clarification"
                    out.clarification = (verdict["reason"] + (f" The closest information here is in: {closest}." if closest else "")
                                         + " If your organisation derives this from existing data, an administrator can define it"
                                           " under Business terms, and it will be used from then on.")
                    out.rag["answerability"] = verdict
                    out.usage, out.timings_ms["total"] = llm.get_usage(), round((time.time() - t_start) * 1000, 1)
                    return out
        except Exception as exc:  # noqa: BLE001 - the check is a safeguard; the question is still attempted
            log.info("Answerability check skipped: %s", type(exc).__name__)
    if getattr(schema, "dialect", "") == "mongodb":
        # Phase 5.7: MongoDB questions are answered with a native aggregation pipeline (core/mongo_query.py), not SQL
        vis = protection.visible_schema() if protection is not None else schema
        _answer_mongo(out, llm, engine, vis, question, context_text or prompt_schema_text, state, t_start,
                      hidden=_hidden_paths(schema, vis) if protection is not None else set())
        return _finish_answer(out, llm, question, narrate, protection, t_start)
    # Versioned query cache: validated SQL for a repeated first question (never a follow-up). A hit replaces generation only;
    # the SQL still goes through validation, checks and execution below, against the current data.
    cache = query_cache.get_cache() if (ckey and not history and manager is not None) else None
    cache_deps = None
    if cache is not None:
        try:
            idx_row = manager.store.get_index(iuid, ckey)
            if idx_row and idx_row.get("status") == "ready":
                def cache_deps(tables):
                    k = manager.store.knowledge_fingerprints(iuid, idx_row["id"], tables)
                    return {t: [schema.table_fingerprints.get(t, ""), k.get(t, "")] for t in tables}
                cached_sql = cache.lookup(tenant, user_id, ckey, question, cache_deps, lambda ts: rules.version_of(tenant, ckey, ts))
                if cached_sql:
                    out.cache = {"hit": True}
        except Exception as exc:  # noqa: BLE001 - the cache is an optimisation; never a reason to fail
            log.warning("Query cache lookup failed: %s", type(exc).__name__)
            cache = None
    broad_context = context_text
    if (getattr(Config, "SQL_SCHEMA_LINKING", False) and context_text and not out.cache.get("hit") and hasattr(llm, "link_tables")
            and "retrieval" in locals() and retrieval is not None and retrieval.context and retrieval.context in context_text
            and len(retrieval.tables) + len(retrieval.connectors) > Config.SQL_LINK_MIN_TABLES):
        # OPT-4: schema linking. The model first names the tables the question needs (from the full retrieved context); those tables
        # are then rendered with their full columns and stored values (retriever.refocus: the same documents, store and visible
        # schema) and the SQL is written from that focused context. The retrieved context stays what the repair step sees.
        t_l = time.time()
        try:
            chosen = llm.link_tables(question, context_text)
        except llm_engine.LLMError:
            chosen = []
        focused = retriever.refocus(retrieval, chosen) if chosen else None
        out.timings_ms["linking"] = round((time.time() - t_l) * 1000, 1)
        if focused is not None:
            context_text = context_text.replace(retrieval.context, focused.context, 1)
            out.rag["linked_tables"] = list(focused.tables) + list(focused.connectors)
            cols = out.rag.setdefault("columns", {})
            for t, cs in (focused.columns_included or {}).items():
                cols[t] = list(dict.fromkeys(list(cols.get(t) or []) + list(cs or [])))
    t0 = time.time()
    if out.cache.get("hit"):
        raw = cached_sql
    elif context_text:
        raw = llm.generate_rag_sql(question, context_text, schema.dialect, history, state.last_sql)
    else:
        raw = llm.generate_sql(question=question, schema_text=prompt_schema_text, dialect=schema.dialect,
                               history=history, previous_sql=state.last_sql)
    out.timings_ms["generation"] = round((time.time() - t0) * 1000, 1)

    repair_context = broad_context or context_text or prompt_schema_text
    attempt = 0
    located_retry = False
    soft_sql, soft_reason = None, ""
    policy_reason = ""   # a role-policy refusal of an earlier attempt: the user is told that, not that "the SQL failed"
    while True:
        kind, value = llm.split_clarification(raw)
        if kind == "clarification":
            answer_evidence.call("model_clarification", attempt, value, bool(attempt > 0 and _SQL_DEBUG_TALK.search(value)))
        if kind == "clarification" and attempt > 0 and _SQL_DEBUG_TALK.search(value):
            # A repair reply that uses the clarification channel to discuss the failed SQL (small local models do this) is not a
            # question for the user: showing it would present the model's debugging text as if DataPilot were asking something.
            log.info("Repair attempt %d returned commentary instead of SQL or a user question", attempt)
            out.status, out.http_status = "error", 422
            out.error = ("DataPilot could not produce a valid query for this question (the generated SQL failed validation and the "
                         "repair did not succeed). Please rephrase the question or name the tables or columns you mean.")
            break
        if kind == "clarification" and attempt == 0 and names_mute and not located_retry and _LOCATION_Q.search(value or "") \
                and not _FUTURE_Q.search(question or ""):
            # Names carry no evidence here, so the user cannot say which opaque table or column holds something either: asking is
            # no help. One regeneration, told to choose from the data descriptions and value examples - or to state plainly that
            # nothing in the data fits (that answer is kept).
            located_retry = True
            answer_evidence.call("model_clarification_retry", value)
            raw = llm.generate_rag_sql(question, (context_text or prompt_schema_text) + "\n" + LOCATION_RETRY_NOTE, schema.dialect,
                                       history, state.last_sql)
            continue
        if kind == "clarification" and attempt > 0 and policy_reason:
            # the repair model reworded a role-policy refusal as a question ("involves sensitive data ... needs clarification"):
            # the user gets the policy's own reason instead (message set after the loop)
            out.status, out.http_status, out.error = "blocked", 400, policy_reason
            break
        if kind == "clarification":
            # a forecast question gets the standard plain statement, not the small model's rewording of its instruction
            # (seen: "What data only covers recorded history?")
            out.status, out.clarification = "clarification", (FORECAST_REFUSAL if _FUTURE_Q.search(question or "") else value)
            break
        out.raw_sql = value
        answer_evidence.call("attempt_begin", attempt, "cache" if (attempt == 0 and out.cache.get("hit")) else
                             ("initial" if attempt == 0 else "repair"), value, attempt == 0)
        try:
            out.sql, out.result = _prepare_and_execute(engine, schema, value, inferred, out.warnings,
                                                       out.timings_ms, protection, approved_columns, question,
                                                       semantic_checks=(attempt == 0), relationships=rel_hints,
                                                       targeted_checks=(0 < attempt < Config.SQL_MAX_REPAIR_ATTEMPTS
                                                                        and bool(soft_sql)))
            out.status = "ok"
            answer_evidence.call("attempt_ok", out.sql, out.result)
            break
        except (FixableSQLError, query_executor.ExecutionError) as exc:
            answer_evidence.call("attempt_failed", exc, "execution_error" if isinstance(exc, query_executor.ExecutionError) else
                                 ("soft_finding" if isinstance(exc, SoftFinding) else "fixable"))
            if isinstance(exc, SoftFinding) and attempt == 0:
                soft_sql, soft_reason = value, str(exc)
            if str(exc).startswith("Not permitted for your role"):
                policy_reason = str(exc)
            out_of_time = time.time() - t_start > Config.QUESTION_DEADLINE_SECONDS
            if out_of_time and attempt < Config.SQL_MAX_REPAIR_ATTEMPTS:
                out.warnings.append("The time limit for this question was reached, so no further repair was attempted.")
            if attempt >= Config.SQL_MAX_REPAIR_ATTEMPTS or out_of_time:
                if isinstance(exc, query_executor.ExecutionError):
                    out.status, out.http_status, out.error = "error", 400, f"Database error: {exc}"
                elif isinstance(exc, CertainFinding):
                    # a provable error that no repair removed: no figure is presented as an answer (fail closed)
                    out.status, out.http_status = "blocked", 422
                    out.error = CERTAIN_FAILURE_PREFIX + str(exc) + " The generated query was therefore not used."
                else:
                    out.status, out.http_status, out.error = "blocked", 400, str(exc)
                break
            attempt += 1
            log.info("Repairing SQL (attempt %d): %s", attempt, type(exc).__name__)
            error_text = safe_error_for_llm(str(exc))
            hint = sql_semantics_check.repair_hints(error_text, value, schema, rel_hints, schema.dialect)
            answer_evidence.call("repair_request", attempt, error_text, hint)
            raw = llm.repair_sql(question, repair_context, schema.dialect, value, (error_text + " " + hint).strip())
        except financial_checks.ClarificationNeeded as exc:
            answer_evidence.call("attempt_failed", exc, "check_clarification")
            out.status, out.clarification = "clarification", str(exc)
            break
        except SQLValidationError as exc:
            answer_evidence.call("attempt_failed", exc, "blocked")
            out.status, out.http_status, out.error = "blocked", 400, str(exc)
            break
    out.attempts = attempt + 1
    if out.status in ("error", "blocked") and policy_reason:
        out.status, out.http_status = "blocked", 400
        out.error = (policy_reason + " An administrator can change the data policy for this column, or ask for the information in "
                     "a form your role may see (for example a count).")
    if out.status in ("error", "blocked") and soft_sql:
        # The first SQL was valid and only carried a heuristic finding; a failed repair must not leave the user worse off.
        answer_evidence.call("attempt_begin", attempt + 1, "first_sql_fallback", soft_sql, False)
        try:
            out.sql, out.result = _prepare_and_execute(engine, schema, soft_sql, inferred, out.warnings, out.timings_ms, protection,
                                                       approved_columns, question, semantic_checks=False)
            out.status, out.http_status, out.error, out.raw_sql = "ok", 200, "", soft_sql
            answer_evidence.call("attempt_ok", out.sql, out.result)
            out.warnings.append("Check this answer: " + soft_reason.split(". ")[0] + ". It could not be corrected automatically.")
        except Exception as exc:  # noqa: BLE001 - keep the original failure; the fallback is best effort
            answer_evidence.call("attempt_failed", exc, "fallback_failed")
            log.info("Fallback to the first SQL failed: %s", type(exc).__name__)
    elif out.status == "ok" and soft_sql and not any(w.startswith("Check this answer") for w in out.warnings):
        # the repair was accepted (heuristic findings are not re-enforced), but if the finding is still there the user is told
        try:
            vq_final = validate_query(out.sql, schema=schema, dialect=schema.dialect, max_rows=Config.MAX_RESULT_ROWS)
            left = (_rule_grounded(sql_semantics_check.ungrounded_findings(out.sql, question, schema.dialect))
                    + sql_semantics_check.unknown_join_findings(vq_final.joins, schema, list(inferred or []) + rel_hints,
                                                                engine=engine)
                    + sql_semantics_check.aggregation_choice_findings(out.sql, question, schema, schema.dialect)
                    + sql_semantics_check.missing_aggregation_findings(out.sql, question, schema.dialect)
                    + sql_semantics_check.distinct_count_findings(out.sql, question, schema.dialect)
                    + sql_semantics_check.grouping_findings(out.sql, question, schema, schema.dialect)
                    + sql_semantics_check.requested_entity_findings(out.sql, question, schema, schema.dialect)
                    + sql_semantics_check.label_grouping_findings(out.sql, schema, engine, schema.dialect)
                    + sql_semantics_check.key_measure_findings(out.sql, schema, list(inferred or []) + rel_hints, schema.dialect)
                    + sql_semantics_check.count_threshold_findings(out.sql, question, schema, list(inferred or []) + rel_hints,
                                                                   schema.dialect)
                    + sql_semantics_check.current_date_findings(out.sql, question, schema, list(inferred or []) + rel_hints, schema.dialect)
                    + sql_semantics_check.hierarchy_findings(out.sql, question, schema, list(inferred or []) + rel_hints, schema.dialect)
                    + sql_semantics_check.unit_scaling_findings(out.sql, question, schema.dialect)
                    + sql_semantics_check.never_findings(out.sql, question, schema.dialect)
                    + intent_checks.findings(out.sql, question, schema, engine, schema.dialect, list(inferred or []) + rel_hints,
                                             protection))
            if left:
                out.warnings.append("Check this answer: " + left[0].split(". ")[0] + ".")
        except Exception as exc:  # noqa: BLE001 - the warning is best effort
            log.info("Final re-check skipped: %s", type(exc).__name__)
    first_try_clean = (out.status == "ok" and out.attempts == 1 and not soft_sql
                       and not any(w.startswith("Check this answer") for w in out.warnings))
    if Config.SQL_CANDIDATES > 1 and context_text and out.status in ("ok", "error", "blocked") and not out.cache.get("hit") \
            and not (Config.SQL_CANDIDATES_ADAPTIVE and first_try_clean):
        _self_consistency(out, llm, engine, schema, question, context_text, history, state, inferred, protection, approved_columns,
                          deadline=t_start + Config.QUESTION_DEADLINE_SECONDS)
    if out.status == "ok" and _FUTURE_Q.search(question or "") and _no_recorded_answer(out.result):
        # A question about a future period that the data has no records for would otherwise be answered with 0 or an empty
        # table, which reads as a forecast. Scheduled future rows (maturities, due dates) are non-empty and are still answered.
        out.status, out.clarification, out.http_status = "clarification", FORECAST_REFUSAL, 200
    if cache is not None and cache_deps is not None and out.status == "ok" and not out.cache.get("hit") \
            and not any(w.startswith("Check this answer") for w in out.warnings):
        try:
            tables = sorted(sql_semantics_check.referenced_tables(out.sql, schema, schema.dialect))
            if tables:
                cache.store(tenant, user_id, ckey, question, out.sql, cache_deps(tables), rules.version_of(tenant, ckey, tables))
                out.cache = {"stored": True}
        except Exception as exc:  # noqa: BLE001
            log.warning("Query cache store failed: %s", type(exc).__name__)

    if out.status == "ok" and out.rag.get("undefined_terms") and rules is not None:
        # Business terms the database does not define are disclosed, unless the organisation has defined them (validated entry).
        try:
            defined = {r["name"].lower() for r in rules.active(tenant, ckey, validation="validated")}
            open_terms = [t for t in out.rag["undefined_terms"] if not any(t in d or d in t for d in defined)]
            if open_terms:
                out.warnings.append("Not defined in this database: " + ", ".join(f"'{t}'" for t in open_terms) +
                                    ". The answer uses the most likely reading; an administrator can define these terms under "
                                    "Business terms so that every answer uses the organisation's definition.")
        except Exception as exc:  # noqa: BLE001 - the disclosure is best effort
            log.info("Undefined-term check skipped: %s", type(exc).__name__)
    return _finish_answer(out, llm, question, narrate, protection, t_start)
