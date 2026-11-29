"""Database access requests ("Open a ticket" on the waiting screen).

Opening a ticket stores it with a unique number and returns a pre-filled email draft for the requester to review. Nothing is sent
then: the email goes out only when the requester presses Send (through the configured delivery - SMTP, or the development outbox),
or the requester sends the same draft from their own mail app. Recipients are SUPPORT_EMAIL when configured, otherwise the email
addresses of the organisation's Admins and SQL Experts (their own accounts) - no address is made up.

The draft names the requester and the organisation only. It never contains database names or any other database content (the
requester has no access to any)."""
from __future__ import annotations

import logging
import os
import secrets
import smtplib
from datetime import datetime, timedelta
from email.message import EmailMessage
from urllib.parse import quote

from config import Config
from core import audit, rbac
from models import AccessTicket, AppUser, Tenant, get_session

log = logging.getLogger(__name__)
MAX_NOTE = 1000
MAX_PER_HOUR = 5


class TicketError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _new_number(db) -> str:
    for _ in range(20):
        number = f"DP-{datetime.utcnow():%Y%m%d}-{secrets.token_hex(3).upper()}"
        if not db.query(AccessTicket.id).filter_by(number=number).first():
            return number
    raise TicketError("Could not allocate a ticket number; try again.", 500)


def recipients(tenant_id: int | None) -> list[str]:
    if Config.SUPPORT_EMAIL:
        return [Config.SUPPORT_EMAIL]
    if tenant_id is None:
        return []
    db = get_session()
    try:
        users = db.query(AppUser).filter(AppUser.tenant_id == tenant_id, AppUser.is_active.isnot(False)).order_by(AppUser.id).all()
        rows = [(u.id, u.email) for u in users]
    finally:
        db.close()
    out = []
    for uid, email in rows:
        p = rbac.load_principal(uid)
        if p and email and (p.has("connection:manage") or p.has("tenant:manage")) and email not in out:
            out.append(email)
    return out


def _draft(ticket: AccessTicket, user: AppUser, tenant: Tenant | None, to: list[str]) -> dict:
    app = Config.APP_NAME
    org = tenant.name if tenant else "your organisation"
    subject = f"[{ticket.number}] Database access request - {user.username}"
    lines = [
        "Hello,",
        "",
        f"I would like access to a database in {app}. My account has no database connected or shared with it yet, so I cannot "
        "view any data or ask questions.",
        "",
        f"Ticket number: {ticket.number}",
        f"Requested by: {user.username} ({user.email})",
        f"Organisation: {org}",
        f"Opened: {ticket.created_at:%Y-%m-%d %H:%M} UTC",
        "",
        "Request: please connect the database I need for my work and grant my account access to it "
        "(view the database overview and ask questions), or let me know who can approve this.",
    ]
    if ticket.message:
        lines += ["", "Details from me:", ticket.message]
    lines += ["", "Thank you,", user.username]
    body = "\n".join(lines)
    mailto = ("mailto:" + ",".join(quote(a, safe="@") for a in to) + "?subject=" + quote(subject) + "&body=" + quote(body)) if to else ""
    return {"to": to, "subject": subject, "body": body, "reply_to": user.email, "mailto": mailto}


def _json(ticket: AccessTicket, draft: dict | None = None, requester: str | None = None) -> dict:
    out = {"id": ticket.id, "number": ticket.number, "status": ticket.status, "created_at": ticket.created_at.isoformat() if ticket.created_at else None,
           "sent_at": ticket.sent_at.isoformat() if ticket.sent_at else None, "sent_via": ticket.sent_via, "message": ticket.message or ""}
    if requester is not None:
        out["requester"] = requester
    if draft is not None:
        out["draft"] = draft
    return out


def open_ticket(principal, note: str = "") -> dict:
    """Creates the ticket and returns it with its email draft. Sends nothing."""
    note = " ".join(str(note or "").split())[:MAX_NOTE]
    db = get_session()
    try:
        recent = db.query(AccessTicket).filter(AccessTicket.user_id == principal.user_id,
                                               AccessTicket.created_at >= datetime.utcnow() - timedelta(hours=1)).count()
        if recent >= MAX_PER_HOUR:
            raise TicketError("You opened several requests in the last hour. Please wait before opening another one.", 429)
        user = db.get(AppUser, principal.user_id)
        tenant = db.get(Tenant, principal.tenant_id) if principal.tenant_id else None
        t = AccessTicket(number=_new_number(db), tenant_id=principal.tenant_id, user_id=principal.user_id, message=note)
        db.add(t)
        db.commit()
        db.refresh(t)
        to = recipients(principal.tenant_id)
        out = _json(t, _draft(t, user, tenant, to))
    finally:
        db.close()
    audit.record("access_ticket_opened", user_id=principal.user_id, tenant_id=principal.tenant_id, action="ticket:open",
                 resource=f"ticket:{out['number']}", decision="allow", outcome="success", risk="low")
    return out


def _own(db, principal, ticket_id) -> AccessTicket:
    t = db.query(AccessTicket).filter_by(id=int(ticket_id), user_id=principal.user_id).first()
    if t is None:
        raise TicketError("Ticket not found.", 404)
    return t


def get_draft(principal, ticket_id) -> dict:
    db = get_session()
    try:
        t = _own(db, principal, ticket_id)
        user = db.get(AppUser, principal.user_id)
        tenant = db.get(Tenant, t.tenant_id) if t.tenant_id else None
        return _json(t, _draft(t, user, tenant, recipients(t.tenant_id)))
    finally:
        db.close()


def _deliver(draft: dict) -> str:
    msg = EmailMessage()
    msg["Subject"] = draft["subject"]
    msg["From"] = Config.SMTP_FROM or f"no-reply@{(Config.APP_NAME or 'datapilot').lower()}.local"
    msg["To"] = ", ".join(draft["to"])
    if draft.get("reply_to"):
        msg["Reply-To"] = draft["reply_to"]
    msg.set_content(draft["body"])
    mode = Config.PASSWORD_RESET_DELIVERY
    if mode == "outbox":
        if Config.PRODUCTION:
            raise TicketError("The outbox delivery is for development only; configure SMTP for production.", 503)
        os.makedirs(Config.PASSWORD_RESET_OUTBOX_DIR, exist_ok=True)
        name = f"{datetime.utcnow().strftime('%Y%m%dT%H%M%S%f')}-{secrets.token_hex(4)}.eml"
        with open(os.path.join(Config.PASSWORD_RESET_OUTBOX_DIR, name), "wb") as fh:
            fh.write(bytes(msg))
        log.info("Access request email written to the local outbox (%s)", name)
        return "outbox"
    if mode == "smtp":
        if not Config.SMTP_HOST:
            raise TicketError("Email sending is not configured (SMTP_HOST). Use 'Open in my email app' instead.", 503)
        with smtplib.SMTP(Config.SMTP_HOST, Config.SMTP_PORT, timeout=15) as s:
            if Config.SMTP_STARTTLS:
                s.starttls()
            if Config.SMTP_USER:
                s.login(Config.SMTP_USER, Config.SMTP_PASSWORD)
            s.send_message(msg)
        return "smtp"
    raise TicketError("Email sending is not configured. Use 'Open in my email app' instead.", 503)


def send(principal, ticket_id, *, via: str = "app") -> dict:
    """The requester pressed Send. via='app' delivers the draft; via='mail_app' records that the requester sent it from their own
    mail program (the mailto draft). A ticket is sent at most once through the app."""
    db = get_session()
    try:
        t = _own(db, principal, ticket_id)
        if t.sent_at is not None and via == "app":
            raise TicketError("This request was already sent.", 409)
        user = db.get(AppUser, principal.user_id)
        tenant = db.get(Tenant, t.tenant_id) if t.tenant_id else None
        draft = _draft(t, user, tenant, recipients(t.tenant_id))
        if via == "app":
            if not draft["to"]:
                raise TicketError("No recipient is configured for access requests (SUPPORT_EMAIL, or an Admin / SQL Expert with an email).", 503)
            channel = _deliver(draft)
        elif via == "mail_app":
            channel = "mail_app"
        else:
            raise TicketError("Unknown sending method.", 400)
        t.sent_at, t.sent_via = datetime.utcnow(), channel
        db.commit()
        out = _json(t)
    finally:
        db.close()
    audit.record("access_ticket_sent", user_id=principal.user_id, tenant_id=principal.tenant_id, action="ticket:send",
                 resource=f"ticket:{out['number']}", decision="allow", outcome=channel, risk="low")
    return out


def mine(principal) -> list[dict]:
    db = get_session()
    try:
        return [_json(t) for t in db.query(AccessTicket).filter_by(user_id=principal.user_id).order_by(AccessTicket.id.desc()).limit(20)]
    finally:
        db.close()


def for_managers(principal, status: str = "open") -> list[dict]:
    """The organisation's tickets, for people who can grant access (connection:manage)."""
    if not rbac.authorize(principal, "connection:manage").allowed:
        raise TicketError("You do not have permission to do that.", 403)
    db = get_session()
    try:
        q = db.query(AccessTicket).filter_by(tenant_id=principal.tenant_id)
        if status in ("open", "resolved"):
            q = q.filter_by(status=status)
        out = []
        for t in q.order_by(AccessTicket.id.desc()).limit(100):
            u = db.get(AppUser, t.user_id)
            row = _json(t, requester=u.username if u else None)
            row["requester_id"] = t.user_id
            out.append(row)
        return out
    finally:
        db.close()


def resolve(principal, ticket_id) -> dict:
    if not rbac.authorize(principal, "connection:manage").allowed:
        raise TicketError("You do not have permission to do that.", 403)
    db = get_session()
    try:
        t = db.query(AccessTicket).filter_by(id=int(ticket_id), tenant_id=principal.tenant_id).first()
        if t is None:
            raise TicketError("Ticket not found.", 404)
        t.status, t.resolved_by, t.resolved_at = "resolved", principal.user_id, datetime.utcnow()
        db.commit()
        out = _json(t)
    finally:
        db.close()
    audit.record("access_ticket_resolved", user_id=principal.user_id, tenant_id=principal.tenant_id, action="ticket:resolve",
                 resource=f"ticket:{out['number']}", decision="allow", outcome="success", risk="low")
    return out
