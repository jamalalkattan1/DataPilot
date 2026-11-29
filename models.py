"""
DataPilot's own persistent storage -- separate from whatever external
database a user connects to for querying. Holds user accounts, saved
database connection profiles (passwords encrypted at rest), conversations,
and message history, per the "Web Pipeline" spec (sections 2 and 7:
User Authentication, Conversation and History Management).
"""
from __future__ import annotations

import os
from datetime import datetime

from sqlalchemy import (Boolean, Column, DateTime, ForeignKey, Integer, String, Text,
                         create_engine, event)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

Base = declarative_base()

APP_DB_PATH = os.getenv("DATAPILOT_APP_DB") or os.path.join(os.path.dirname(__file__), "app_data.db")
# Several users at once (waitress threads): the driver waits up to 30 s for a lock instead of failing with "database is locked",
# and WAL lets readers continue while one request writes (2026-11-29, multi-user deployment phase 2). WAL is a property of the
# file; DATAPILOT_APP_DB_WAL=0 leaves the journal mode as it is.
APP_DB_BUSY_TIMEOUT_SECONDS = 30
_engine = create_engine(f"sqlite:///{APP_DB_PATH}",
                        connect_args={"check_same_thread": False, "timeout": APP_DB_BUSY_TIMEOUT_SECONDS})


@event.listens_for(_engine, "connect")
def _secure_delete(dbapi_conn, _):
    dbapi_conn.execute("PRAGMA secure_delete=ON")
    dbapi_conn.execute(f"PRAGMA busy_timeout={APP_DB_BUSY_TIMEOUT_SECONDS * 1000}")
    if os.getenv("DATAPILOT_APP_DB_WAL", "1") != "0":
        dbapi_conn.execute("PRAGMA journal_mode=WAL")

SessionLocal = sessionmaker(bind=_engine)


class Tenant(Base):
    __tablename__ = "tenants"
    id = Column(Integer, primary_key=True)
    slug = Column(String(60), unique=True, nullable=False)
    name = Column(String(200), nullable=False)
    status = Column(String(20), default="active")
    settings_json = Column(Text, default="{}")
    created_at = Column(DateTime, default=datetime.utcnow)


class Role(Base):
    __tablename__ = "roles"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=True)
    name = Column(String(80), nullable=False)
    permissions_json = Column(Text, default="[]")
    clearance = Column(String(20), default="internal")
    builtin = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class UserRole(Base):
    __tablename__ = "user_roles"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("app_users.id"), nullable=False)
    role_id = Column(Integer, ForeignKey("roles.id"), nullable=False)
    granted_by = Column(Integer, nullable=True)
    granted_at = Column(DateTime, default=datetime.utcnow)


class ConnectionGrant(Base):
    __tablename__ = "connection_grants"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    connection_id = Column(Integer, ForeignKey("saved_connections.id"), nullable=False)
    role_id = Column(Integer, ForeignKey("roles.id"), nullable=True)
    user_id = Column(Integer, ForeignKey("app_users.id"), nullable=True)
    # core/db_access.py: "view" (use the database: overview, chat, results, dashboards; the default) or "query" (view plus managing
    # the connection and its sharing; only for people who hold connection:manage).
    access = Column(String(20), default="view")
    granted_by = Column(Integer, nullable=True)
    granted_at = Column(DateTime, default=datetime.utcnow)


class AccessTicket(Base):
    """A request for database access opened by someone who has none (core/access_tickets.py). The email draft is built from it;
    nothing is sent until the requester presses Send."""
    __tablename__ = "access_tickets"
    id = Column(Integer, primary_key=True)
    number = Column(String(32), unique=True, nullable=False)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=True)
    user_id = Column(Integer, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True)
    message = Column(Text, default="")
    status = Column(String(20), default="open")          # open | resolved
    sent_at = Column(DateTime, nullable=True)
    sent_via = Column(String(20), nullable=True)          # smtp | outbox | mail_app
    resolved_by = Column(Integer, nullable=True)
    resolved_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class DataPolicy(Base):
    __tablename__ = "data_policies"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    connection_id = Column(Integer, ForeignKey("saved_connections.id"), nullable=True)
    table_name = Column(String(200), nullable=False)
    column_name = Column(String(200), nullable=True)
    role_id = Column(Integer, ForeignKey("roles.id"), nullable=True)
    classification = Column(String(20), nullable=True)
    action = Column(String(20), nullable=True)
    row_filter = Column(Text, nullable=True)
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class AppUser(Base):
    __tablename__ = "app_users"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=True)
    is_active = Column(Boolean, default=True)
    session_epoch = Column(Integer, default=0)
    mfa_enabled = Column(Boolean, default=False)
    mfa_secret = Column(Text, nullable=True)
    mfa_pending_secret = Column(Text, nullable=True)
    mfa_recovery = Column(Text, nullable=True)
    mfa_last_step = Column(Integer, nullable=True)
    sso_issuer = Column(String(300), nullable=True)
    sso_subject = Column(String(300), nullable=True)
    username = Column(String(80), unique=True, nullable=False)
    email = Column(String(200), unique=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    connections = relationship("SavedConnection", backref="user", cascade="all, delete-orphan")
    conversations = relationship("Conversation", backref="user", cascade="all, delete-orphan")


class SavedConnection(Base):
    __tablename__ = "saved_connections"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("app_users.id"), nullable=False)
    name = Column(String(120), nullable=False)
    db_type = Column(String(20), nullable=False)
    host = Column(String(200), default="")
    port = Column(String(10), default="")
    database = Column(String(200), default="")
    username = Column(String(200), default="")
    encrypted_password = Column(Text, default="")
    sqlite_path = Column(String(500), default="")
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=True)
    visibility = Column(String(20), default="private")
    created_at = Column(DateTime, default=datetime.utcnow)


class Conversation(Base):
    __tablename__ = "conversations"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("app_users.id"), nullable=False)
    connection_id = Column(Integer, ForeignKey("saved_connections.id"), nullable=True)
    title = Column(String(200), default="New conversation")
    created_at = Column(DateTime, default=datetime.utcnow)

    messages = relationship("Message", backref="conversation", cascade="all, delete-orphan",
                             order_by="Message.id")
    connection = relationship("SavedConnection")


class Message(Base):
    __tablename__ = "messages"
    id = Column(Integer, primary_key=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id"), nullable=False)
    role = Column(String(20), nullable=False)   # 'user' | 'assistant' | 'error'
    content = Column(Text, default="")
    sql_text = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow)


class PasswordResetToken(Base):
    """A self-service password reset (core/password_reset.py). Only a SHA-256 digest of the emailed token is stored, so a copy of
    this table cannot be used to reset anyone's password. A token is valid until expires_at and only once (used_at)."""
    __tablename__ = "password_reset_tokens"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash = Column(String(64), unique=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)


def init_db():
    from core import migrations
    migrations.apply(_engine, Base)
    from core import rbac
    rbac.provision_legacy_accounts()


def get_session():
    return SessionLocal()
