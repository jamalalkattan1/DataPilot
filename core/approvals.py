"""Controlled approval of human corrections ("maker-checker").

User feedback is evidence, not truth. A proposal moves through
  pending_review -> proposed_correction -> awaiting_confirmation -> approved | rejected | expired
and an approved item can later be superseded (a newer approved version) or revoked (with automatic restoration of the
previous approved version when there is one).

* Only an approved correction reaches the learning memory that the question pipeline reads.
* Scope decides who benefits: user, team (a role), database, tenant (bank) or platform (generic, platform administrators only).
  Shared scopes live in a tenant-owned namespace of the learning store, so a correction can never be read by another bank.
* High-impact items (financial interpretations: relationship decisions, definitions of financial fields or terms, SQL that
  aggregates money) and every shared scope need an approver other than the proposer (four-eyes, switchable per bank only
  towards stricter) who holds the matching permission.
* Proposals are screened for prompt-injection phrasing, validated by the SQL safety validator and the financial rules, and
  rate-limited; a proposer whose proposals keep being rejected is blocked until a steward clears the block."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from config import Config
from core import audit, feedback, financial_checks
from core.rbac import Principal
from core.sql_validator import SQLValidationError, validate_query

STATES = ("pending_review", "proposed_correction", "awaiting_confirmation", "approved", "rejected", "expired", "superseded", "revoked")
SCOPES = ("user", "team", "database", "tenant", "platform")
HIGH_IMPACT_KINDS = {"relationship_confirm", "relationship_reject"}
MAX_OPEN_PER_USER = 20
MAX_PER_HOUR = 30
REJECTION_BLOCK = 5
EXPIRY_DAYS = 14
_INJECTION = re.compile(r"(ignore|disregard|forget)\s+(all\s+)?(previous|prior|above|earlier)|system\s*prompt|you\s+are\s+now|"
                        r"(act|behave)\s+as\b|<\|.*?\|>|\bdeveloper\s+mode\b|reveal\s+(the\s+)?(prompt|instructions|password|key)|"
                        r"\bdrop\s+table\b|\bdelete\s+from\b|disable\s+(the\s+)?(validator|safety|audit)", re.I)


class ApprovalError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def looks_like_injection(text: str) -> bool:
    return bool(_INJECTION.search(text or ""))


def namespace(scope: str, principal: Principal, *, connection_id=None, team: str = "") -> tuple[int, str]:
    """(owner id, key) in the learning store for a scope. Negative owners are tenants, 0 is the platform."""
    if scope == "platform":
        return 0, "platform"
    t = principal.tenant_id
    if scope == "tenant":
        return -t, f"tenant:{t}"
    if scope == "database":
        if not connection_id:
            raise ApprovalError("Only saved connections can hold database-level knowledge.")
        return -t, f"db:{t}:{connection_id}"
    if scope == "team":
        return -t, f"team:{t}:{team}"
    raise ApprovalError("unknown scope")


def visible_scopes(principal: Principal, user_key: str | None, connection_id=None) -> list[tuple[int, str, str]]:
    out = []
    if user_key:
        out.append((principal.user_id, user_key, "user"))
    if principal.tenant_id is not None:
        out.append((-principal.tenant_id, f"tenant:{principal.tenant_id}", "tenant"))
        if connection_id:
            out.append((-principal.tenant_id, f"db:{principal.tenant_id}:{connection_id}", "database"))
        out.extend((-principal.tenant_id, f"team:{principal.tenant_id}:{r}", "team") for r in principal.roles)
    out.append((0, "platform", "platform"))
    return out


class ApprovalService:
    def __init__(self, path: str):
        self.path, self._lock = path, threading.RLock()
        con = self._connect()
        try:
            con.executescript("""
            CREATE TABLE IF NOT EXISTS fb_approval (
              id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id INTEGER, maker_id INTEGER NOT NULL, maker_roles TEXT, feedback_id INTEGER,
              connection_key TEXT, connection_id INTEGER, scope TEXT NOT NULL, team TEXT, kind TEXT NOT NULL, subject TEXT NOT NULL,
              proposed TEXT NOT NULL, original_question TEXT, original_sql TEXT, root_cause TEXT, impact TEXT NOT NULL, state TEXT NOT NULL,
              evidence TEXT, approver_id INTEGER, approver_roles TEXT, approver_permissions TEXT, decided_at TEXT, decision_comment TEXT,
              memory_owner INTEGER, memory_id INTEGER, version INTEGER DEFAULT 1, supersedes INTEGER, expires_at TEXT, created_at TEXT, updated_at TEXT);
            CREATE INDEX IF NOT EXISTS ix_appr_tenant ON fb_approval (tenant_id, state);
            CREATE TABLE IF NOT EXISTS fb_blocks (user_id INTEGER PRIMARY KEY, cleared_at TEXT);
            """)
        finally:
            con.close()

    def _connect(self):
        con = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        con.row_factory = sqlite3.Row
        return con

    @staticmethod
    def _row(r):
        d = dict(r)
        for k in ("proposed", "evidence", "approver_roles", "approver_permissions", "maker_roles"):
            if d.get(k):
                try:
                    d[k] = json.loads(d[k])
                except ValueError:
                    pass
        return d

    def get(self, approval_id: int, tenant_id) -> dict | None:
        con = self._connect()
        try:
            r = con.execute("SELECT * FROM fb_approval WHERE id=? AND tenant_id IS ?", (approval_id, tenant_id)).fetchone()
            return self._row(r) if r else None
        finally:
            con.close()

    def classify_impact(self, kind: str, payload: dict, schema=None) -> str:
        if kind in HIGH_IMPACT_KINDS:
            return "high"
        text = json.dumps(payload).lower()
        if kind == "verified_sql" and schema is not None:
            try:
                vq = validate_query(payload["sql"], schema=schema, dialect=schema.dialect, max_rows=Config.MAX_RESULT_ROWS)
                fin = financial_checks.check(vq.sql, schema, None, schema.dialect)
                if fin.get("touches_money"):
                    return "high"
            except SQLValidationError:
                return "high"
        if kind in ("terminology", "column_note", "table_note") and re.search(
                r"balance|amount|currency|debit|credit|posting|settle|ledger|principal|interest|fee|status|revers|fx|exchange|loan|account", text):
            return "high"
        return "normal"

    # ---------------------------------------------------------------- propose
    def propose(self, principal: Principal, *, feedback_record: dict | None, kind: str, subject: str, payload: dict, scope: str = "user",
                connection_key: str = "", connection_id=None, team: str = "", schema=None, policy: dict | None = None) -> dict:
        if scope not in SCOPES:
            raise ApprovalError("unknown scope")
        if scope == "platform" and principal.tenant_id is not None:
            raise ApprovalError("Only platform administrators can create platform-wide knowledge.", 403)
        if scope != "user" and not (principal.has("feedback:approve") or principal.has("learning:manage")):
            raise ApprovalError("You cannot propose shared knowledge.", 403)
        if kind not in feedback.KINDS:
            raise ApprovalError("unknown kind")
        text = " ".join(str(v) for v in [subject, *payload.values()])
        if looks_like_injection(text):
            audit.record("feedback_poisoning_blocked", user_id=principal.user_id, tenant_id=principal.tenant_id, action="feedback:propose",
                         decision="deny", outcome="blocked", reason="instruction-like content", risk="high")
            raise ApprovalError("The proposal contains instruction-like text and was rejected.", 400)
        if kind == "verified_sql":
            try:
                vq = validate_query(payload.get("sql", ""), schema=schema, dialect=getattr(schema, "dialect", None), max_rows=Config.MAX_RESULT_ROWS)
            except SQLValidationError as exc:
                raise ApprovalError(f"The SQL was rejected by the safety validator: {str(exc)[:200]}") from exc
            fin = financial_checks.check(vq.sql, schema, None, schema.dialect)
            if fin["errors"]:
                raise ApprovalError("The SQL breaks a financial rule and cannot become knowledge: " + fin["errors"][0][:200])
        impact = self.classify_impact(kind, payload, schema)
        now = _now()
        with self._lock:
            con = self._connect()
            try:
                if con.execute("SELECT 1 FROM fb_blocks WHERE user_id=? AND cleared_at IS NULL", (principal.user_id,)).fetchone():
                    raise ApprovalError("New proposals are paused for your account; a data steward must clear the block.", 429)
                rejected = con.execute("SELECT COUNT(*) FROM fb_approval WHERE maker_id=? AND state='rejected' AND updated_at > ?",
                                       (principal.user_id, (datetime.now(timezone.utc) - timedelta(days=30)).isoformat())).fetchone()[0]
                if rejected >= REJECTION_BLOCK:
                    con.execute("INSERT OR REPLACE INTO fb_blocks (user_id, cleared_at) VALUES (?, NULL)", (principal.user_id,))
                    raise ApprovalError("Too many rejected proposals; new proposals are paused until a data steward reviews them.", 429)
                openn = con.execute("SELECT COUNT(*) FROM fb_approval WHERE maker_id=? AND state IN ('pending_review','proposed_correction','awaiting_confirmation')",
                                    (principal.user_id,)).fetchone()[0]
                hour = con.execute("SELECT COUNT(*) FROM fb_approval WHERE maker_id=? AND created_at > ?",
                                   (principal.user_id, (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())).fetchone()[0]
                if openn >= MAX_OPEN_PER_USER or hour >= MAX_PER_HOUR:
                    raise ApprovalError("Too many open proposals; wait for review.", 429)
                cur = con.execute(
                    "INSERT INTO fb_approval (tenant_id, maker_id, maker_roles, feedback_id, connection_key, connection_id, scope, team, kind, subject, proposed,"
                    " original_question, original_sql, root_cause, impact, state, evidence, version, expires_at, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (principal.tenant_id, principal.user_id, json.dumps(list(principal.roles)), (feedback_record or {}).get("id"), connection_key,
                     connection_id, scope, team, kind, subject[:300], json.dumps(payload), (feedback_record or {}).get("question"),
                     (feedback_record or {}).get("sql_text"), ((feedback_record or {}).get("analysis") or {}).get("category"), impact,
                     "awaiting_confirmation", json.dumps({"rating": (feedback_record or {}).get("rating"), "comment": (feedback_record or {}).get("comment")}),
                     1, (datetime.now(timezone.utc) + timedelta(days=EXPIRY_DAYS)).isoformat(), now, now))
                aid = cur.lastrowid
            finally:
                con.close()
        audit.record("correction_proposed", user_id=principal.user_id, tenant_id=principal.tenant_id, roles=list(principal.roles), action="feedback:propose",
                     resource=f"approval:{aid}", decision="allow", outcome="awaiting_confirmation", risk="medium" if impact == "high" else "low",
                     scope=scope, impact=impact, kind=kind)
        item = self.get(aid, principal.tenant_id)
        if impact == "normal" and scope == "user":
            return self.decide(principal, aid, True, "self-approved: personal scope, normal impact", schema=schema, _self=True)
        return item

    # ----------------------------------------------------------------- decide
    def _required_permission(self, item: dict) -> str:
        if item["impact"] == "high":
            return "feedback:approve_high_impact"
        return "feedback:approve" if item["scope"] == "user" else "learning:manage"

    def decide(self, principal: Principal, approval_id: int, approve: bool, comment: str = "", *, schema=None, _self: bool = False,
               four_eyes: bool = True) -> dict:
        self.expire_stale()
        item = self.get(approval_id, principal.tenant_id)
        if item is None:
            raise ApprovalError("Not found.", 404)
        if item["state"] != "awaiting_confirmation":
            raise ApprovalError(f"This item is {item['state']}.", 409)
        need = self._required_permission(item)
        self_ok = _self and item["impact"] == "normal" and item["scope"] == "user" and item["maker_id"] == principal.user_id
        if not self_ok:
            if not principal.has(need):
                audit.record("authz_denied", user_id=principal.user_id, tenant_id=principal.tenant_id, action=need, resource=f"approval:{approval_id}",
                             decision="deny", outcome="denied", reason="missing permission", risk="medium")
                raise ApprovalError("You are not authorised to decide this item.", 403)
            if four_eyes and item["maker_id"] == principal.user_id:
                audit.record("authz_denied", user_id=principal.user_id, tenant_id=principal.tenant_id, action=need, resource=f"approval:{approval_id}",
                             decision="deny", outcome="denied", reason="maker-checker: proposer cannot approve own change", risk="high")
                raise ApprovalError("A different authorised person must approve this change (maker-checker).", 403)
        now = _now()
        if not approve:
            self._update(approval_id, state="rejected", approver_id=principal.user_id, approver_roles=json.dumps(list(principal.roles)),
                         decided_at=now, decision_comment=(comment or "")[:300])
            audit.record("correction_rejected", user_id=principal.user_id, tenant_id=principal.tenant_id, roles=list(principal.roles), action=need,
                         resource=f"approval:{approval_id}", decision="allow", outcome="rejected", risk="low")
            return self.get(approval_id, principal.tenant_id)
        owner, key = (item["maker_id"], item["connection_key"]) if item["scope"] == "user" else namespace(
            item["scope"], principal, connection_id=item["connection_id"], team=item["team"] or "")
        store = feedback.get_store()
        payload = item["proposed"]
        try:
            mem = store.add_memory(owner, key, kind=item["kind"], subject=item["subject"], payload=payload, schema=schema,
                                   provenance={"approval_id": approval_id, "scope": item["scope"], "maker": item["maker_id"],
                                               "approver": principal.user_id, "tenant": item["tenant_id"]}, replace_conflict=True)
        except feedback.ConflictError as exc:  # pragma: no cover - replace_conflict handles it
            raise ApprovalError("Conflicts with existing approved knowledge.", 409) from exc
        prev = self._find_previous(item, mem)
        self._update(approval_id, state="approved", approver_id=principal.user_id, approver_roles=json.dumps(list(principal.roles)),
                     approver_permissions=json.dumps(sorted(principal.permissions)), decided_at=now, decision_comment=(comment or "")[:300],
                     memory_owner=owner, memory_id=mem["id"], version=mem["version"], supersedes=prev)
        if prev:
            self._update(prev, state="superseded")
        audit.record("correction_approved", user_id=principal.user_id, tenant_id=principal.tenant_id, roles=list(principal.roles), action=need,
                     resource=f"approval:{approval_id}", decision="allow", outcome="approved", risk="high" if item["impact"] == "high" else "medium",
                     scope=item["scope"], impact=item["impact"], memory_id=mem["id"], version=mem["version"], maker=item["maker_id"])
        return self.get(approval_id, principal.tenant_id)

    def _find_previous(self, item: dict, mem: dict) -> int | None:
        con = self._connect()
        try:
            r = con.execute("SELECT id FROM fb_approval WHERE tenant_id IS ? AND state='approved' AND kind=? AND subject=? AND scope=? AND id<>? "
                            "AND IFNULL(connection_id,0)=IFNULL(?,0) ORDER BY id DESC LIMIT 1",
                            (item["tenant_id"], item["kind"], item["subject"], item["scope"], item["id"], item["connection_id"])).fetchone()
            return r[0] if r else None
        finally:
            con.close()

    def _update(self, approval_id: int, **cols) -> None:
        cols["updated_at"] = _now()
        con = self._connect()
        try:
            con.execute("UPDATE fb_approval SET " + ", ".join(f"{k}=?" for k in cols) + " WHERE id=?", (*cols.values(), approval_id))
        finally:
            con.close()

    # ----------------------------------------------------------- revoke / rollback
    def revoke(self, principal: Principal, approval_id: int, reason: str = "", *, restore_previous: bool = False) -> dict:
        item = self.get(approval_id, principal.tenant_id)
        if item is None:
            raise ApprovalError("Not found.", 404)
        if item["state"] != "approved":
            raise ApprovalError(f"This item is {item['state']}.", 409)
        owns = item["scope"] == "user" and item["maker_id"] == principal.user_id
        if not (owns or principal.has("learning:manage")):
            audit.record("authz_denied", user_id=principal.user_id, tenant_id=principal.tenant_id, action="learning:manage", resource=f"approval:{approval_id}",
                         decision="deny", outcome="denied", risk="medium")
            raise ApprovalError("You cannot revoke this item.", 403)
        feedback.get_store().reverse(item["memory_owner"], item["memory_id"], reason or "revoked")
        self._update(approval_id, state="revoked", decision_comment=(reason or "")[:300])
        restored = None
        if restore_previous and item.get("supersedes"):
            prev = self.get(item["supersedes"], principal.tenant_id)
            if prev and prev["state"] == "superseded":
                owner, key = (prev["maker_id"], prev["connection_key"]) if prev["scope"] == "user" else namespace(
                    prev["scope"], principal, connection_id=prev["connection_id"], team=prev["team"] or "")
                mem = feedback.get_store().add_memory(owner, key, kind=prev["kind"], subject=prev["subject"], payload=prev["proposed"], schema=None,
                                                      provenance={"restored_from_approval": prev["id"]}, replace_conflict=True)
                self._update(prev["id"], state="approved", memory_owner=owner, memory_id=mem["id"], version=mem["version"])
                restored = prev["id"]
        audit.record("correction_revoked", user_id=principal.user_id, tenant_id=principal.tenant_id, roles=list(principal.roles), action="learning:manage",
                     resource=f"approval:{approval_id}", decision="allow", outcome="revoked", risk="high", restored=restored)
        return self.get(approval_id, principal.tenant_id)

    def expire_stale(self) -> int:
        con = self._connect()
        try:
            return con.execute("UPDATE fb_approval SET state='expired', updated_at=? WHERE state='awaiting_confirmation' AND expires_at < ?",
                               (_now(), _now())).rowcount
        finally:
            con.close()

    def list(self, principal: Principal, states: list[str] | None = None, limit: int = 100) -> list[dict]:
        self.expire_stale()
        con = self._connect()
        try:
            q, args = "SELECT * FROM fb_approval WHERE tenant_id IS ?", [principal.tenant_id]
            if states:
                q += " AND state IN (" + ",".join("?" * len(states)) + ")"
                args += states
            rows = con.execute(q + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
        finally:
            con.close()
        items = [self._row(r) for r in rows]
        can_review = principal.has("feedback:approve_high_impact") or principal.has("learning:manage")
        return [i for i in items if can_review or i["maker_id"] == principal.user_id]

    def explain(self, principal: Principal, applied: list[tuple[int, int]]) -> list[dict]:
        """Describes approved items that shaped an answer: (memory owner, memory id) pairs."""
        out = []
        con = self._connect()
        try:
            for owner, mid in applied:
                r = con.execute("SELECT id, scope, kind, subject, impact, approver_roles, decided_at, version, maker_id FROM fb_approval "
                                "WHERE memory_owner=? AND memory_id=? AND state='approved' AND tenant_id IS ?", (owner, mid, principal.tenant_id)).fetchone()
                if r:
                    d = dict(r)
                    roles = json.loads(d["approver_roles"]) if d.get("approver_roles") else []
                    out.append({"approval_id": d["id"], "scope": d["scope"], "kind": d["kind"], "subject": d["subject"], "impact": d["impact"],
                                "version": d["version"], "approved_at": d["decided_at"], "approved_by_role": roles[0] if roles else "owner"})
        finally:
            con.close()
        return out

    def clear_block(self, principal: Principal, user_id: int) -> None:
        if not principal.has("learning:manage"):
            raise ApprovalError("Not allowed.", 403)
        con = self._connect()
        try:
            con.execute("UPDATE fb_blocks SET cleared_at=? WHERE user_id=?", (_now(), user_id))
            con.execute("UPDATE fb_approval SET updated_at=? WHERE maker_id=? AND state='rejected'", ("2000-01-01T00:00:00+00:00", user_id))
        finally:
            con.close()


_SERVICE: ApprovalService | None = None


def get_service() -> ApprovalService:
    global _SERVICE
    if _SERVICE is None or _SERVICE.path != Config.FEEDBACK_DB_PATH:
        _SERVICE = ApprovalService(Config.FEEDBACK_DB_PATH)
    return _SERVICE
