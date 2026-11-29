"""Orchestrates the semantic indexing pipeline:

  schema + metadata extraction -> sampling/profiling -> relationship discovery
  -> semantic inference -> document generation -> embeddings -> vector store

Jobs run in a background thread with progress persisted in the vector store.
Rebuilds are incremental: per-table fingerprints decide which tables are
re-profiled, and document content hashes decide which documents are
re-embedded. Results are committed atomically; a failed job never leaves a
half-updated index and can be retried."""
from __future__ import annotations

import copy
import hashlib
import logging
import re
import sqlite3
import threading
import time

from config import Config
from core import data_dictionary, db_connector, jobs, llm_engine, local_models
from core.rag import documents, embeddings, profiler, relationships, semantics
from core.rag.vector_store import VectorStore, VectorStoreError
from core.safety import redact_secrets

log = logging.getLogger("datapilot.rag")


def make_connection_key(user_id: int, db_type: str, saved_id: int | None = None, host: str = "",
                        port: str = "", database: str = "", sqlite_name: str = "") -> str:
    if saved_id:
        return f"saved:{saved_id}"
    raw = "|".join([str(user_id), db_type, host or "", str(port or ""), database or "", sqlite_name or ""])
    return "adhoc:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def make_label(db_type: str, host: str = "", database: str = "", sqlite_name: str = "") -> str:
    if db_type == "sqlite":
        return f"sqlite:{sqlite_name or 'database'}"
    return f"{db_type}://{host or 'host'}/{database}"


class IndexManager:
    def __init__(self, store: VectorStore, provider_factory=None, llm_enabled=None):
        self.store = store
        self.provider_factory = provider_factory or embeddings.get_provider
        self._llm_enabled = llm_enabled
        self._threads: dict[tuple, object] = {}  # (user, key) -> jobs.Job (thread-like: is_alive / join)
        self._job_refs: dict[tuple, dict] = {}   # (user, key) -> worker-resolvable reference (5.3), e.g. a saved connection id
        self._lock = threading.Lock()
        # Indexing runs as jobs on a bounded, tenant-fair scheduler with durable records next to the vector store.
        try:
            job_store = jobs.JobStore(store.path + ".jobs") if getattr(store, "path", None) else None
        except sqlite3.Error as exc:
            log.warning("Job records unavailable (%s); jobs still run but are not recorded", type(exc).__name__)
            job_store = None
        self.job_store = job_store
        try:
            # an index whose durable job is still queued/running belongs to a worker process and is not "interrupted"
            keep = set()
            if job_store is not None:
                keep = {tuple(k.split(":", 2)[1:]) for k in job_store.live_durable_keys() if k and k.startswith("index:")}
            store.mark_interrupted(keep={(int(u), key) for u, key in keep if u.lstrip("-").isdigit()})
        except (VectorStoreError, sqlite3.Error):
            pass
        self.scheduler = jobs.FairScheduler(Config.INDEX_MAX_WORKERS, Config.INDEX_TENANT_MAX_CONCURRENCY, job_store,
                                            max_queued=Config.INDEX_MAX_QUEUED, tenant_max_queued=Config.INDEX_TENANT_MAX_QUEUED)

    # ----------------------------------------------------------- worker role (Phase 5.3, ADR-001)
    def set_job_ref(self, user_id: int, key: str, ref: dict | None) -> None:
        """Register how a worker process can reopen this connection (a saved connection id; never credentials). Without a
        reference (ad-hoc connections whose credentials are not stored) indexing stays in the web process."""
        with self._lock:
            if ref:
                self._job_refs[(user_id, key)] = dict(ref)
            else:
                self._job_refs.pop((user_id, key), None)

    def _durable_ref(self, user_id: int, key: str) -> dict | None:
        if (Config.JOB_EXECUTION or "inline") != "worker" or self.job_store is None:
            return None
        with self._lock:
            return self._job_refs.get((user_id, key))

    def run_index_job(self, job: dict, resolver) -> None:
        """Worker side of a durable 'index' job: `resolver(ref) -> engine` reopens the connection; the work is the same `_run`
        the web process would do."""
        p = job["payload"]
        user_id, key = int(p["user_id"]), p["key"]
        engine = resolver(p["ref"])
        try:
            schema = db_connector.introspect_schema(engine)
            db_connector.acquire_engine(engine)  # released by _run
            tenant = p.get("tenant")
            with local_models.tenant_scope(tenant), local_models.background_scope():
                self._run(user_id, key, engine, schema, bool(p.get("force")))
        finally:
            db_connector.dispose_engine(engine)

    def on_job_reaped(self, job: dict) -> None:
        """A worker died while indexing: leave the index retryable instead of 'running' forever."""
        p = job.get("payload") or {}
        try:
            row = self.store.get_index(int(p["user_id"]), p["key"])
            if row and row["status"] == "running":
                self.store.update_index(int(p["user_id"]), row["id"], status="failed", phase="",
                                        message="", error="Indexing was interrupted (the worker stopped). Use re-index to retry.")
        except (KeyError, ValueError, VectorStoreError):
            pass

    def llm_enabled(self) -> bool:
        if self._llm_enabled is not None:
            return bool(self._llm_enabled())
        return bool(Config.SEMANTIC_LLM_ENABLED and llm_engine.llm_configured())

    # ------------------------------------------------------ shared indexes
    def index_owner(self, user_id: int, key: str) -> int:
        """The user id under which `key`'s index is stored: the connection owner's for a saved connection (one shared index per
        database), the person's own for an ad-hoc connection. Falls back to `user_id` when no owner can be resolved."""
        if _INDEX_OWNER is None or not is_shared_key(key):
            return user_id
        try:
            owner = _INDEX_OWNER(user_id, key)
        except Exception as exc:  # noqa: BLE001 - never fail a request on the lookup; the person's own index is used
            log.warning("Index owner lookup failed for %s: %s", key, type(exc).__name__)
            return user_id
        return int(owner) if owner is not None else user_id

    # ------------------------------------------------------ confirmations
    def confirmations(self, user_id: int, key: str, schema) -> dict:
        """User-approved meanings for this index (data dictionary), from the registered provider; {} when none or on error."""
        if _CONFIRMATIONS is None:
            return {}
        try:
            return _CONFIRMATIONS(user_id, key, schema) or {}
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not read confirmed meanings: %s", type(exc).__name__)
            return {}

    def confirmations_changed(self, user_id: int, key: str, row: dict, schema) -> bool:
        return data_dictionary.fingerprint(self.confirmations(user_id, key, schema)) != ((row.get("stats") or {}).get("confirmations_fp") or "")

    # --------------------------------------------------------------- status
    def _is_running(self, user_id: int, key: str) -> bool:
        with self._lock:
            t = self._threads.get((user_id, key))
            if t and t.is_alive():
                return True
        if self.job_store is not None and (Config.JOB_EXECUTION or "inline") == "worker":
            try:
                return self.job_store.live_durable(f"index:{user_id}:{key}") is not None
            except sqlite3.Error:
                return False
        return False

    def public_status(self, row: dict | None, live_fingerprint: str | None = None, user_id: int | None = None,
                      key: str | None = None) -> dict:
        if row is None:
            return {"state": "none", "progress": 0, "message": "Not indexed yet.", "error": "", "stale": False}
        state = row["status"]
        if state == "running" and user_id is not None and not self._is_running(user_id, key):
            state = "failed"
            row = {**row, "error": row.get("error") or "Indexing was interrupted. Use re-index to retry."}
        stale = bool(state == "ready" and live_fingerprint and live_fingerprint != row["schema_fingerprint"])
        readiness = self.readiness(row, state, stale)
        return {
            "readiness": readiness,
            "state": "stale" if stale else state, "phase": row.get("phase", ""),
            "progress": round(float(row.get("progress") or 0), 3), "message": row.get("message", ""),
            "error": row.get("error", ""), "doc_count": row.get("doc_count", 0),
            "table_count": row.get("table_count", 0), "embedder": row.get("embedder_id", ""),
            "degraded": bool(row.get("degraded")), "semantic_mode": row.get("semantic_mode", ""),
            "stale": stale, "updated_at": row.get("updated_at"), "stats": row.get("stats", {}),
        }

    PHASES = ("queued", "extracting", "profiling", "relationships", "semantics", "documents", "embedding", "storing")

    @classmethod
    def readiness(cls, row: dict, state: str, stale: bool) -> dict:
        """What is actually done, stage by stage: connected -> introspected -> profiled -> relationships -> indexed -> semantically
        understood -> validated -> ready for use. 'Indexed' is not 'understood': tables whose meaning is only a guess and meanings
        nobody confirmed are reported, and the overall completion reaches 100 % only when every table meaning is clear and confirmed
        (indexing counts for 70 %, understanding for up to 20 %, human validation for up to 10 %)."""
        stats = row.get("stats") or {}
        phase = row.get("phase") or ""
        ready = state in ("ready", "stale")
        reached = cls.PHASES.index(phase) if phase in cls.PHASES else (len(cls.PHASES) if ready else -1)
        total = int(row.get("table_count") or 0)
        unclear = int(stats.get("uncertain_tables") or 0)
        confirmed = int(stats.get("confirmed_meanings") or 0)
        understood = (total - unclear) / total if ready and total else 0.0
        validated = min(1.0, confirmed / total) if ready and total else 0.0
        stages = [
            {"stage": "connected", "done": True},
            {"stage": "introspected", "done": ready or reached > cls.PHASES.index("extracting")},
            {"stage": "profiled", "done": ready or reached > cls.PHASES.index("profiling")},
            {"stage": "relationships_discovered", "done": ready or reached > cls.PHASES.index("relationships")},
            {"stage": "indexed", "done": ready},
            {"stage": "semantically_understood", "done": ready and total > 0 and unclear == 0,
             "detail": f"{total - unclear} of {total} tables have a clear meaning ({row.get('semantic_mode') or 'heuristic'})" if ready else ""},
            {"stage": "validated", "done": ready and total > 0 and confirmed >= total,
             "detail": f"{confirmed} meanings confirmed by people" if ready else ""},
            {"stage": "ready_for_use", "done": state == "ready" and not stale},
        ]
        index_part = 1.0 if ready else float(row.get("progress") or 0)
        completion = round(0.7 * index_part + 0.2 * understood + 0.1 * validated, 3)
        return {"stages": stages, "completion": completion, "tables": total, "tables_unclear": unclear if ready else None,
                "meanings_confirmed": confirmed if ready else None}

    def status(self, user_id: int, key: str, live_fingerprint: str | None = None) -> dict:
        try:
            return self.public_status(self.store.get_index(user_id, key), live_fingerprint, user_id, key)
        except VectorStoreError as exc:
            return {"state": "unavailable", "progress": 0, "message": "", "error": redact_secrets(str(exc)),
                    "stale": False}

    # --------------------------------------------------------------- control
    def ensure(self, user_id: int, key: str, engine, schema, *, label: str = "", db_type: str = "",
               force: bool = False, wait: bool = False, rebuild: bool = False) -> dict:
        try:
            row = self.store.ensure_index(user_id, key, label, db_type, schema.dialect)
            if self._is_running(user_id, key):
                return self.public_status(row, schema.fingerprint, user_id, key)
            provider = self.provider_factory()
            needs = (force or rebuild or row["status"] in ("pending", "failed", "running")
                     or (row["status"] == "ready" and self.confirmations_changed(user_id, key, row, schema))
                     or row["schema_fingerprint"] != schema.fingerprint
                     or row["builder_version"] != documents.BUILDER_VERSION
                     or row["embedder_id"] != provider.id)
            if not needs:
                return self.public_status(row, schema.fingerprint, user_id, key)
            self.store.update_index(user_id, row["id"], status="running", phase="queued", progress=0.0,
                                    message="Queued for indexing", error="", started_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
            tenant = local_models.current_tenant()
            tenant = tenant if tenant is not None else f"user:{user_id}"
            ref = self._durable_ref(user_id, key)
            if ref is not None:  # worker role: a durable job with a reference to the connection, executed by worker.py
                self.job_store.enqueue("index", tenant, key, {"user_id": user_id, "key": key, "ref": ref, "tenant": tenant,
                                                              "force": bool(force or rebuild)},
                                       idem_key=f"index:{user_id}:{key}")
                self.store.update_index(user_id, row["id"], message="Queued for indexing (worker)")
                if wait:
                    self.wait(user_id, key)
                return self.status(user_id, key, schema.fingerprint)

            def work():
                db_connector.acquire_engine(engine)  # released by _run; taken only when the job starts (a cancelled queued job holds nothing)
                with local_models.tenant_scope(tenant), local_models.background_scope():  # fair slot; interactive calls go first
                    self._run(user_id, key, engine, schema, force)
            try:
                job = self.scheduler.submit("index", tenant, key, work, idem_key=f"index:{user_id}:{key}")
            except jobs.CapacityExceeded as exc:  # explicit capacity answer; the index stays as it was and can be retried
                self.store.update_index(user_id, row["id"], status=row["status"] if row["status"] != "running" else "pending",
                                        phase="", progress=0.0, message=str(exc), error="")
                return {"state": "busy", "progress": 0, "message": str(exc), "error": "", "stale": False, "retry": True}
            with self._lock:
                self._threads[(user_id, key)] = job
            if wait:
                job.join()
            return self.status(user_id, key, schema.fingerprint)
        except VectorStoreError as exc:
            return {"state": "unavailable", "progress": 0, "message": "", "error": redact_secrets(str(exc)),
                    "stale": False}

    def wait(self, user_id: int, key: str, timeout: float = 120) -> None:
        with self._lock:
            t = self._threads.get((user_id, key))
        if t:
            t.join(timeout)
            return
        if self.job_store is not None and (Config.JOB_EXECUTION or "inline") == "worker":
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline and self._is_running(user_id, key):
                time.sleep(0.2)

    def refresh_if_stale(self, user_id: int, key: str, engine, current_schema, *, label: str = "",
                         db_type: str = "", force_check: bool = False):
        row = self.store.get_index(user_id, key)
        if row is None:
            return current_schema, self.public_status(None)
        last = row.get("last_check_at")
        if not force_check and last and (time.time() - _parse_ts(last)) < Config.SCHEMA_CHECK_INTERVAL_SECONDS:
            return current_schema, self.public_status(row, current_schema.fingerprint, user_id, key)
        with db_connector.engine_lease(engine):
            live = db_connector.introspect_schema(engine)
        self.store.update_index(user_id, row["id"], last_check_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
        if row["status"] == "ready" and (live.fingerprint != row["schema_fingerprint"] or self.confirmations_changed(user_id, key, row, live)):
            status = self.ensure(user_id, key, engine, live, label=label, db_type=db_type)
            return live, status
        return live, self.status(user_id, key, live.fingerprint)

    # ------------------------------------------------------------------ job
    def _run(self, user_id: int, key: str, engine, schema, force: bool) -> None:
        try:
            row = self.store.get_index(user_id, key)
            if row is None:
                return
            try:
                self._build(user_id, row, engine, schema, force)
            except jobs.JobCancelled:
                try:
                    self.store.update_index(user_id, row["id"], status="failed", phase="", message="Indexing cancelled",
                                            error="Cancelled by an administrator. Use re-index to run it again.")
                except VectorStoreError:
                    pass
                raise
            except Exception as exc:  # noqa: BLE001
                log.error("Indexing failed for %s: %s: %s", key, type(exc).__name__, redact_secrets(str(exc), max_len=200))
                try:
                    self.store.update_index(
                        user_id, row["id"], status="failed", phase="", message="Indexing failed",
                        error=redact_secrets(f"{type(exc).__name__}: {exc}", max_len=300))
                except VectorStoreError:
                    pass
        finally:
            db_connector.release_engine(engine)

    def _build(self, user_id: int, row: dict, engine, schema, force: bool) -> None:
        store, idx = self.store, row["id"]
        started = time.time()

        def setp(phase: str, frac: float, message: str) -> None:
            jobs.check_cancelled()  # every progress step is a safe cancellation point
            store.update_index(user_id, idx, status="running", phase=phase, progress=round(frac, 3), message=message)

        provider = self.provider_factory()
        prev_states = store.load_table_states(user_id, idx)
        reprofile_all = force or not prev_states or row["builder_version"] != documents.BUILDER_VERSION
        all_tables = list(schema.tables)
        changed = all_tables if reprofile_all else [
            t for t in all_tables if prev_states.get(t, {}).get("fingerprint") != schema.table_fingerprints[t]]
        removed = [t for t in prev_states if t not in schema.tables]
        incremental = not reprofile_all

        setp("extracting", 0.03, f"Reading schema: {len(all_tables)} tables/views")
        counts = db_connector.fetch_row_counts(engine, schema)
        for t, (n, exact) in counts.items():
            schema.tables[t]["row_count"], schema.tables[t]["row_count_exact"] = n, exact

        states: dict = {}
        for t in all_tables:
            if t not in changed:
                states[t] = prev_states[t]
        for i, t in enumerate(changed):
            setp("profiling", 0.08 + 0.30 * (i / max(1, len(changed))), f"Sampling {t} ({i + 1}/{len(changed)})")
            prof = profiler.profile_table(
                engine, t, schema.tables[t], sample_rows=Config.INDEX_SAMPLE_ROWS,
                collect_values=Config.INDEX_SAMPLE_VALUES, minmax_max_rows=Config.INDEX_MINMAX_MAX_ROWS,
                **({"sketches": True, "sketch_max_rows": Config.VALUE_SKETCH_MAX_ROWS,
                    "sketch_max_columns": Config.VALUE_SKETCH_MAX_COLUMNS} if Config.VALUE_SKETCHES else {}))
            prof["row_count"] = schema.tables[t].get("row_count")
            states[t] = {"fingerprint": schema.table_fingerprints[t], "profile": prof, "semantics": {}}
        unreadable = [t for t in changed if (states[t].get("profile") or {}).get("error")]
        if changed and len(unreadable) == len(changed):
            # nothing could be read: the database is unreachable, corrupted or not permitted - never report that as "ready"
            first = (states[unreadable[0]].get("profile") or {}).get("error") or "unknown error"
            raise RuntimeError(f"The database could not be read ({len(unreadable)} of {len(changed)} tables failed): {first}")

        setp("relationships", 0.40, "Discovering relationships")
        declared = relationships.declared_relationships(schema)
        for r in declared:
            r["cardinality"] = relationships.declared_cardinality(engine, schema, r)
        prev_inferred = None
        if incremental:
            prev_inferred = [d["payload"] for dt in ("relationship", "audit_reference") for d in store.get_docs(user_id, idx, doc_type=dt)
                             if d["payload"].get("kind") == "inferred"]
        profiles = {t: states[t]["profile"] for t in all_tables}
        inferred = relationships.infer_relationships(
            engine, schema, profiles, changed=None if reprofile_all else set(changed), previous=prev_inferred,
            max_probes=Config.INDEX_MAX_RELATIONSHIP_PROBES,
            progress=lambda i, n: setp("relationships", 0.40 + 0.10 * i / max(1, n), "Testing candidate joins"))
        probe_stats = dict(getattr(relationships, "LAST_RUN", {}) or {})
        if probe_stats.get("exhausted"):
            # visible, never silent: candidate references after this point were not tested (INDEX_MAX_RELATIONSHIP_PROBES)
            log.warning("relationship search: probe budget spent (%s probes, %s refused); some candidate references were not tested",
                        probe_stats.get("probe_budget"), probe_stats.get("refused"))
        if Config.DISCOVERY_ENGINE and engine.dialect.name == "sqlite":
            try:
                from core.discovery import service as discovery
                setp("relationships", 0.49, "Deciding references from the data")
                inferred = discovery.combine(engine, schema, inferred)
                gaps = discovery.not_evaluated(engine, schema)
                if gaps:
                    # visible, never silent: these tables / columns rest on the existing inference alone
                    log.warning("discovery engine: %d table(s) and %d column(s) not evaluated: %s",
                                len(gaps.get("tables_not_evaluated", [])), len(gaps.get("columns_not_evaluated", [])),
                                "; ".join(f"{x['table']}.{x.get('column', '*')} ({x['reason']})"
                                          for x in (gaps.get("tables_not_evaluated", []) + gaps.get("columns_not_evaluated", []))[:10]))
            except Exception as exc:  # noqa: BLE001 - the existing inference stays in place; the fallback is logged
                log.exception("discovery engine failed (%s); existing relationship inference kept", type(exc).__name__)
        rels = declared + inferred
        model = None
        if Config.DATA_UNDERSTANDING and changed and engine.dialect.name == "sqlite":
            # ten-stage data understanding (core/understanding): relationships, roles, kinds, concepts and rules from the data with
            # names hidden; name-based readings only fill what the data leaves unknown (stage 10)
            try:
                from core.understanding import knowledge, names as name_stage, pipeline as understanding
                from core.understanding.common import Reader
                setp("relationships", 0.50, "Understanding the data")
                km = understanding.understand(engine, schema, base_profiles=profiles)
                model = knowledge.build(km)
                rels, model["name_relationships"] = name_stage.merge_relationships(model, inferred, engine, schema, Reader(engine))
                self._understanding_status()[(user_id, row["id"])] = {"state": "applied", "error": None}
            except Exception as exc:  # noqa: BLE001 - the name-based path stays available, but the fallback is never silent
                log.exception("data understanding failed (%s); using the standard semantic layer", type(exc).__name__)
                self._understanding_status()[(user_id, row["id"])] = {"state": "failed", "error": f"{type(exc).__name__}: {exc}"[:300]}
                model = None
        elif not Config.DATA_UNDERSTANDING:
            self._understanding_status()[(user_id, row["id"])] = {"state": "off", "error": None}
        referenced_by: dict[str, int] = {}
        for r in rels:
            if r["kind"] == "verified" or r.get("confidence", 0) >= 0.6:
                referenced_by[r["parent_table"]] = referenced_by.get(r["parent_table"], 0) + 1

        use_llm = self.llm_enabled()
        setp("semantics", 0.52, "Inferring business meaning" + (" with AI" if use_llm else ""))
        mode = row.get("semantic_mode") or "heuristic-only"
        if changed:
            sem, mode = semantics.build_semantics(
                schema, profiles, changed, referenced_by, use_llm=use_llm,
                max_llm_tables=Config.SEMANTIC_LLM_MAX_TABLES, relationships=rels,
                progress=lambda i, n: setp("semantics", 0.52 + 0.20 * i / max(1, n), "Inferring business meaning"))
            for t in changed:
                states[t]["semantics"] = sem[t]
            reconcile_column_roles(schema, states, changed, rels)
            reconcile_table_kinds(schema, states, changed, rels)
            if Config.DATA_SEMANTICS:
                apply_data_semantics(engine, schema, states, rels)
            if model is not None:
                knowledge.apply_to_states(model, states)
                model["stage10"] = name_stage.investigate(model, states)

        setp("documents", 0.74, "Building knowledge documents")
        definitions = store.list_definitions(user_id, _key_of(row))
        conf = self.confirmations(user_id, _key_of(row), schema)
        doc_states = copy.deepcopy(states) if conf else states
        applied = data_dictionary.apply_to_states(doc_states, conf, schema) if conf else 0
        previous_cards = {}
        if incremental:  # reuse the sentence vectors of unchanged semantic cards
            for d in store.get_docs(user_id, idx, doc_type="table"):
                pl = d["payload"]
                if pl.get("semantic_card") and pl.get("semantic_vec"):
                    previous_cards[pl["semantic_card"]] = pl["semantic_vec"]
        docs = documents.build_documents(
            schema, doc_states, rels, definitions, label=row.get("label", ""), semantic_mode=mode,
            max_column_docs=Config.INDEX_MAX_COLUMN_DOCS_PER_TABLE, previous_cards=previous_cards)

        old = store.doc_state(user_id, idx)
        reembed_all = row["embedder_id"] != provider.id
        to_upsert = [d for d in docs if reembed_all or d["object_key"] not in old
                     or old[d["object_key"]][0] != d["content_hash"] or not old[d["object_key"]][1]]
        delete_keys = [k for k in old if k not in {d["object_key"] for d in docs}]

        degraded = bool(unreadable)
        message = (f"Index ready; {len(unreadable)} of {len(changed)} tables could not be read and are understood from their "
                   f"names only" if unreadable else "Index ready")
        vectors = provider.embed_documents(
            [d["text"] for d in to_upsert],
            progress=lambda i, n: setp("embedding", 0.76 + 0.19 * i / max(1, n), f"Embedding {i}/{n} documents"))
        for d, v in zip(to_upsert, vectors):
            d["embedding"] = v

        setp("storing", 0.96, "Saving index")
        uncertain = sum(1 for t in all_tables for c in states[t]["semantics"].get("columns", {}).values()
                        if c.get("uncertain"))
        uncertain_tables = sum(1 for t in all_tables if (states[t]["semantics"].get("table") or {}).get("uncertain")
                               or str((states[t]["semantics"].get("table") or {}).get("meaning") or "").lower().startswith(("possibly", "unclear")))
        by_type: dict[str, int] = {}
        for d in docs:
            by_type[d["doc_type"]] = by_type.get(d["doc_type"], 0) + 1
        store.commit_build(
            user_id, idx, to_upsert, delete_keys,
            {t: states[t] for t in changed}, removed,
            {"status": "ready", "phase": "", "progress": 1.0, "message": message, "error": "",
             "embedder_id": provider.id, "embedding_dim": provider.dim, "schema_fingerprint": schema.fingerprint,
             "table_fingerprints": schema.table_fingerprints, "builder_version": documents.BUILDER_VERSION,
             "doc_count": len(docs), "table_count": len(all_tables), "semantic_mode": mode, "degraded": degraded,
             "stats": {"documents_by_type": by_type, "incremental": incremental, "changed_tables": len(changed),
                       "removed_tables": len(removed), "embedded_documents": len(to_upsert),
                       "verified_relationships": len(declared), "inferred_relationships": len(inferred),
                       "relationship_probes": probe_stats,
                       "uncertain_columns": uncertain, "uncertain_tables": uncertain_tables, "seconds": round(time.time() - started, 2),
                       "confirmed_meanings": applied, "confirmations_fp": data_dictionary.fingerprint(conf)},
             "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S")})

    # -------------------------------------------------------------- summary
    def summary(self, user_id: int, key: str) -> dict:
        row = self.store.get_index(user_id, key)
        if not row:
            return {"tables": {}, "inferred_relationships": [], "uncertain": []}
        states = self.store.load_table_states(user_id, row["id"])
        tables, uncertain = {}, []
        for t, st in states.items():
            tsem = st["semantics"].get("table", {})
            tables[t] = {"meaning": tsem.get("meaning"), "kind": tsem.get("kind"), "confidence": tsem.get("confidence"),
                         "source": tsem.get("source"), "uncertain": tsem.get("uncertain", False)}
            for c, csem in st["semantics"].get("columns", {}).items():
                if csem.get("uncertain"):
                    uncertain.append({"table": t, "column": c, "guess": csem.get("meaning"),
                                      "confidence": csem.get("confidence")})
        rels = [d["payload"] for dt in ("relationship", "audit_reference") for d in self.store.get_docs(user_id, row["id"], doc_type=dt)
                if d["payload"].get("kind") == "inferred"]
        return {"tables": tables, "inferred_relationships": rels, "uncertain": uncertain[:50],
                "understanding": self._understanding_status().get((user_id, row["id"]))}

    def _understanding_status(self) -> dict:
        """(user, index id) -> {'state': applied | failed | off, 'error'} of the last build in this process, so a fallback from the
        data-understanding pipeline to the standard semantic layer is visible (summary, evaluations) instead of only logged."""
        st = getattr(self, "_understanding", None)
        if st is None:
            st = self._understanding = {}
        return st


_RATE_PER_UNIT = re.compile(r"(?i)(^|_)per_[a-z0-9]+$|_per_[a-z0-9]+")


def reconcile_column_roles(schema, states: dict, changed, rels: list) -> None:
    """Corrects a column role that contradicts structural evidence, after the (heuristic or AI) column reading:
      - a table's single-column primary key, or the referenced key of a relationship, is an identifier;
      - a column that references another table (declared, or inferred with solid evidence) is a foreign key;
      - a text column whose data holds a few short distinct values is a category, not free text;
      - a "rate per <unit>" is an amount per unit, not a percentage.
    Each change is recorded in the column's evidence. Nothing is changed without such evidence."""
    def col(t, c):
        return (states.get(t, {}).get("semantics", {}).get("columns") or {}).get(c) if t in changed else None

    def setrole(entry, role, why):
        entry["role"] = role
        entry.setdefault("evidence", []).append(why)

    def _solid(r):
        if r.get("condition") or r.get("ambiguous"):
            return False
        if r["kind"] == "verified" or r.get("confidence", 0) >= 0.6:
            return True
        # a small labelled lookup referenced with (near) complete containment (messy2: region / currency / carrier codes)
        v = r.get("validation") or {}
        return (r.get("confidence", 0) >= 0.4 and (r.get("provenance") or {}).get("mode") == "lookup"
                and (r.get("containment") or v.get("containment") or 0) >= 0.99)
    solid = [r for r in rels if _solid(r)]
    for t in changed:
        pk = schema.tables.get(t, {}).get("primary_key") or []
        if len(pk) == 1:
            e = col(t, pk[0])
            if e is not None and e.get("role") not in ("identifier", "foreign_key"):
                setrole(e, "identifier", "primary key of the table")
    for r in solid:
        e = col(r["parent_table"], r["parent_column"])
        if e is not None and e.get("role") in ("code", "text", "unknown", "measure", "quantity", "count", "category"):
            setrole(e, "identifier", f"key referenced by {r['child_table']}.{r['child_column']}")
        e = col(r["child_table"], r["child_column"])
        if e is not None and e.get("role") in ("measure", "quantity", "count", "unknown", "code", "text", "identifier", "category"):
            setrole(e, "foreign_key", f"references {r['parent_table']}.{r['parent_column']}")
    for t in changed:
        prof = (states.get(t, {}).get("profile") or {}).get("columns") or {}
        for c, e in (states[t].get("semantics", {}).get("columns") or {}).items():
            p = prof.get(c) or {}
            if e.get("role") in ("text", "description") and p.get("value_kind") not in (None, "numeric", "date", "datetime", "mixed") \
                    and 0 < (p.get("distinct") or 0) <= 25 and (p.get("uniqueness") or 1) <= 0.2 and (p.get("max_len") or 99) <= 20:
                setrole(e, "category", f"{p['distinct']} distinct short values")
            elif e.get("role") in ("measure", "quantity", "count", "unknown") and _int_values(p) is not None:
                vals = _int_values(p)
                if vals and vals <= {0, 1} and (p.get("non_null") or 0) >= 10:
                    setrole(e, "flag", "integer values are only 0 / 1")
                elif vals and len(vals) <= 12 and all(1900 <= v <= 2100 for v in vals) and (p.get("non_null") or 0) >= 10:
                    setrole(e, "category", f"{len(vals)} distinct year values")
            elif e.get("role") == "percentage" and _RATE_PER_UNIT.search(c) and not re.search(r"(?i)pct|percent", c):
                setrole(e, "measure", "rate per unit (an amount per unit, not a percentage)")


def reconcile_table_kinds(schema, states: dict, changed, rels: list) -> None:
    """Table kind from STRUCTURE and DATA, after relationships are known (messy2, 2026-11-14): the name-based reading only knew
    declared foreign keys, so undocumented databases (no declared keys) were mostly read as "entity". Uses the accepted,
    unambiguous, unconditional references; a verified (documented) or AI kind is not changed. Each change is recorded.
      bridge       >= 2 outgoing references, at most 2 other columns, not a dated fact with measures
      lookup       referenced, at most 200 rows, at most 4 columns, at most 1 outgoing reference
      entity       has a near-unique free-text column (names, e-mails: records with their own identity)
      transaction  an outgoing reference and a date column, or a detail of a transaction (references one)
      log          a date column, no references in or out
      entity       otherwise"""
    solid = [r for r in rels if not r.get("condition") and not r.get("ambiguous")
             and (r["kind"] == "verified" or r.get("confidence", 0) >= 0.4)]
    facts = {}
    for t in changed:
        sem = states.get(t, {}).get("semantics", {})
        tab = sem.get("table")
        if not tab or tab.get("source") in ("verified", "ai") or tab.get("kind") == "view":
            continue
        info = schema.tables.get(t, {})
        prof = (states.get(t, {}).get("profile") or {}).get("columns") or {}
        cols = [c["name"] for c in info.get("columns", [])]
        roles = {c: (e or {}).get("role") for c, e in (sem.get("columns") or {}).items()}
        out_cols = {r["child_column"] for r in solid if r["child_table"] == t and r["parent_table"] != t}
        out_tabs = {r["parent_table"] for r in solid if r["child_table"] == t and r["parent_table"] != t}
        in_refs = {(r["child_table"], r["child_column"]) for r in solid if r["parent_table"] == t and r["child_table"] != t}
        others = [c for c in cols if c not in out_cols]
        dated = any(roles.get(c) in ("date", "datetime") for c in cols)
        measures = any(roles.get(c) in ("monetary_amount", "quantity", "measure", "count", "percentage") for c in others)
        unique_text = any(roles.get(c) in ("name", "text", "email", "description") and (prof.get(c) or {}).get("uniqueness", 0) >= 0.9
                          and (prof.get(c) or {}).get("non_null", 0) >= 10 for c in cols)
        facts[t] = {"tab": tab, "rows": info.get("row_count") or 0, "cols": cols, "out_cols": out_cols, "out_tabs": out_tabs,
                    "in_refs": in_refs, "others": others, "dated": dated, "measures": measures, "unique_text": unique_text}
    kinds = {}
    for t, f in facts.items():
        if len(f["out_cols"]) >= 2 and len(f["others"]) <= 2 and not (f["dated"] and f["measures"]):
            kinds[t] = ("bridge", f"links {len(f['out_cols'])} referenced tables and has {len(f['others'])} other column(s)")
        elif f["in_refs"] and f["rows"] <= 200 and len(f["cols"]) <= 4 and len(f["out_cols"]) <= 1:
            kinds[t] = ("lookup", f"small ({f['rows']} rows, {len(f['cols'])} columns), referenced by {len(f['in_refs'])} column(s)")
        elif f["unique_text"]:
            kinds[t] = ("entity", "has a near-unique free-text column (records with their own identity)")
        elif f["out_cols"] and f["dated"]:
            kinds[t] = ("transaction", f"references {len(f['out_cols'])} table(s) and records dates")
        elif f["dated"] and not f["out_cols"] and not f["in_refs"]:
            kinds[t] = ("log", "dated records that neither reference nor are referenced by other tables")
    for t, f in facts.items():   # details of transactions (order lines): reference a transaction, carry no date of their own
        if t not in kinds and any(kinds.get(p, ("",))[0] == "transaction" for p in f["out_tabs"]):
            kinds[t] = ("transaction", "a detail of a transaction table it references")
    for t, f in facts.items():
        kind, why = kinds.get(t) or ("entity", "referenced by other tables" if f["in_refs"] else "records with their own identity")
        if kind != f["tab"].get("kind"):
            f["tab"]["kind"] = kind
            f["tab"].setdefault("evidence", []).append(f"structure: {why}")


CONCEPT_AS_MEANING = 0.8
LIFECYCLE_MEANING = {"earliest": "creation / start date (always set, earliest in each row)",
                     "intermediate": "intermediate event date (between creation and completion, e.g. shipped / dispatched)",
                     "outcome": "completion / outcome date (set only once the event happened, e.g. delivered / closed / ended)",
                     "scheduled": "scheduled date (a fixed number of days after creation, e.g. due date)"}
VALUE_MEANING = {"email": "e-mail address", "money": "amount (decimal)", "money_signed": "amount (negative values = refunds / reversals)",
                 "fraction": "fraction / rate between 0 and 1 (e.g. discount)", "quantity": "quantity / count",
                 "currency_code": "currency code", "country_code": "country code", "year": "year", "flag": "yes / no flag",
                 "code": "code (identifier text)"}


def apply_data_semantics(engine, schema, states: dict, rels: list) -> None:
    """DATA_SEMANTICS: data cards (core/rag/data_semantics.py) for every table; a confident data-derived concept becomes the table
    meaning (the name-based reading is kept as an alternative), and columns whose name gives no meaning get a value-based one."""
    from core.planning import date_roles, date_scope
    from core.rag import data_semantics
    profiles = {t: ((st.get("profile") or {}).get("columns") or {}) for t, st in states.items()}
    dcols = date_scope.date_columns(schema, profiles)
    lifecycles = {}
    for t in states:
        cands = [c for (tt, c) in dcols if tt == t.lower()]
        real = [c["name"] for c in schema.tables.get(t, {}).get("columns", []) if c["name"].lower() in cands]
        if len(real) >= 2:
            try:
                lifecycles[t] = date_roles.table_evidence(engine, schema, t, real, profiles, {c.lower() for c in real})
            except Exception:  # noqa: BLE001 - no lifecycle evidence for this table
                lifecycles[t] = {}
    cards = data_semantics.describe(schema, states, rels, lifecycles)
    for t, card in cards.items():
        sem = states[t].setdefault("semantics", {})
        tab = sem.setdefault("table", {})
        tab["data_card"] = card
        tab["description"] = ((tab.get("description") or "") + " Data evidence: " + card["text"]).strip()
        # calibrated on development data (messy2 dev, 2026-11-14): concepts in the >= 0.8 band were 8/8 correct, 0.6-0.8 about
        # 9/14; below 0.8 a concept stays a recorded hypothesis ("possibly ...") and does not become the table meaning
        if card["concept"] and card["confidence"] < CONCEPT_AS_MEANING:
            tab["data_hypothesis"] = card["concept"]
            tab["description"] = (tab.get("description") or "") + f" Possibly: {card['concept']} (unconfirmed data hypothesis)."
        if card["concept"] and card["confidence"] >= CONCEPT_AS_MEANING and tab.get("source") != "verified":
            if tab.get("meaning") and card["concept"] not in str(tab.get("meaning")).lower():
                tab["name_reading"] = tab.get("meaning")
            tab["meaning"] = card["concept"] + (f" (or {', '.join(card['alternatives'])})" if card["alternatives"] else "")
            tab["confidence"] = max(float(tab.get("confidence") or 0), card["confidence"])
            tab["uncertain"] = bool(card["alternatives"])
            tab.setdefault("evidence", []).extend(["data: " + e for e in card["evidence"]])
        for c, e in (sem.get("columns") or {}).items():
            ty = (card["column_types"].get(c) or {}).get("type")
            life = [k for k, v in ((lifecycles.get(t) or {}).get(c.lower()) or {}).items() if v is True and k in LIFECYCLE_MEANING]
            data_meaning = LIFECYCLE_MEANING[life[0]] if life else VALUE_MEANING.get(ty)
            if data_meaning and (e.get("uncertain") or "unclear" in str(e.get("meaning")) or e.get("role") in ("unknown", "measure")):
                e["meaning"] = data_meaning
                e.setdefault("evidence", []).append(f"data: {(card['column_types'].get(c) or {}).get('evidence') or ', '.join(life)}")


def _int_values(p: dict) -> set | None:
    """The integer value set of a profiled column (from its top values / key sample), or None."""
    if p.get("value_kind") != "numeric" or not p.get("all_integers"):
        return None
    raw = [v[0] if isinstance(v, (list, tuple)) else v for v in (p.get("top_values") or [])] or list(p.get("key_sample") or [])
    try:
        vals = {int(float(v)) for v in raw}
    except (TypeError, ValueError):
        return None
    return vals if vals and (p.get("distinct") or 0) == len(vals) else None


def _key_of(row: dict) -> str:
    return row["connection_key"]


def _parse_ts(value: str) -> float:
    try:
        return time.mktime(time.strptime(value[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, TypeError):
        return 0.0


_manager: IndexManager | None = None
_manager_lock = threading.Lock()


def get_manager() -> IndexManager:
    global _manager
    with _manager_lock:
        if _manager is None:
            from core.storage import shards
            _manager = IndexManager(shards.vector_store())
        return _manager


def set_manager(manager: IndexManager | None) -> None:
    global _manager
    with _manager_lock:
        _manager = manager


_CONFIRMATIONS = None


def set_confirmation_provider(fn) -> None:
    """fn(user_id, connection_key, schema) -> {object_key: confirmation}; registered by the application (it knows the user's scopes)."""
    global _CONFIRMATIONS
    _CONFIRMATIONS = fn


_INDEX_OWNER = None


def set_index_owner_provider(fn) -> None:
    """fn(user_id, connection_key) -> owner user id or None; registered by the application (it knows who owns a saved connection).
    Shared indexes (2026-11-29): a saved connection has ONE index, stored under its owner's id and read by everyone allowed to use
    the connection; access is checked by the application before any index call, and each reader still sees the index only through
    their own data-protection filter (data_protection.ProtectionContext.wrap_store)."""
    global _INDEX_OWNER
    _INDEX_OWNER = fn


def is_shared_key(key) -> bool:
    """A saved connection's key ('saved:<id>'): its index is shared by everyone who may use the connection."""
    return str(key or "").startswith("saved:")
