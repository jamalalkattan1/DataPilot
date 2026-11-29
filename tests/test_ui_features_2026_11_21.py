"""Chat history management (rename, delete, clear all), profile pictures and changeable feedback, through the real Flask app."""
import io

import pytest
from PIL import Image

from config import Config
from tests.test_app_e2e import SPEND_SQL, _client, _connect_demo, _register, _uid, mgr  # noqa: F401 - fixture re-used


def _png(size=(40, 30), color=(200, 30, 30), fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _avatar_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "AVATAR_DIR", str(tmp_path / "avatars"))


def _ask(c, scripted_llm, q="average salary by department"):
    scripted_llm.sql_by_question["salary"] = SPEND_SQL
    body = c.post("/api/chat", json={"message": q}).get_json()
    assert body["ok"], body
    return body


def test_rename_delete_and_clear_conversations(mgr, scripted_llm):
    c = _client()
    uid = _uid(_register(c))
    _connect_demo(c, mgr, uid)
    first = _ask(c, scripted_llm)["conversation_id"]
    convos = c.get("/api/conversations").get_json()["conversations"]
    assert convos[0]["id"] == first

    assert c.patch(f"/api/conversations/{first}", json={"title": "   "}).status_code == 400
    r = c.patch(f"/api/conversations/{first}", json={"title": "  Salary   review  "}).get_json()
    assert r["ok"] and r["title"] == "Salary review"
    assert c.get("/api/conversations").get_json()["conversations"][0]["title"] == "Salary review"

    # someone else cannot rename or delete it
    other = _client()
    _register(other)
    assert other.patch(f"/api/conversations/{first}", json={"title": "x"}).status_code == 404
    assert other.delete(f"/api/conversations/{first}").status_code == 404
    other.post("/api/connect", json={"db_type": "sqlite"})
    assert other.delete("/api/conversations").get_json()["deleted"] == 1      # only the other user's own conversation
    assert c.get(f"/api/conversations/{first}").get_json()["ok"]

    # deleting the active conversation: the next question starts a new one on the same connection
    assert c.delete(f"/api/conversations/{first}").get_json()["ok"]
    assert c.get(f"/api/conversations/{first}").status_code == 404
    second = _ask(c, scripted_llm)["conversation_id"]
    assert second                                     # (SQLite may reuse the deleted row id; what matters is a fresh conversation)
    assert [m["role"] for m in c.get(f"/api/conversations/{second}").get_json()["messages"]] == ["user", "assistant"]

    assert c.delete("/api/conversations").get_json()["deleted"] >= 1
    assert c.get("/api/conversations").get_json()["conversations"] == []


def test_profile_picture_upload_is_reencoded_and_private(tmp_path):
    c = _client()
    uid = _uid(_register(c))
    assert c.get("/api/me/avatar").status_code == 404
    assert c.get("/api/me").get_json()["user"]["avatar_version"] is None

    bad = c.post("/api/me/avatar", data={"avatar": (io.BytesIO(b"<script>alert(1)</script>"), "x.png")},
                 content_type="multipart/form-data")
    assert bad.status_code == 400
    jpeg = _png((300, 120), fmt="JPEG")
    ok = c.post("/api/me/avatar", data={"avatar": (io.BytesIO(jpeg), "me.jpg")}, content_type="multipart/form-data").get_json()
    assert ok["ok"] and ok["avatar_version"]
    got = c.get("/api/me/avatar")
    assert got.status_code == 200 and got.mimetype == "image/png" and got.headers["X-Content-Type-Options"] == "nosniff"
    img = Image.open(io.BytesIO(got.data))
    assert img.format == "PNG" and img.size == (256, 256)
    assert 'src="/api/me/avatar?v=' in c.get("/").get_data(as_text=True)

    # another user sees only their own (none)
    other = _client()
    _register(other)
    assert other.get("/api/me/avatar").status_code == 404

    assert c.delete("/api/me/avatar").get_json()["ok"]
    assert c.get("/api/me/avatar").status_code == 404


def test_too_large_picture_is_refused(monkeypatch):
    monkeypatch.setattr(Config, "AVATAR_MAX_BYTES", 1000)
    c = _client()
    _register(c)
    noisy = Image.effect_noise((400, 400), 80).convert("RGB")
    buf = io.BytesIO()
    noisy.save(buf, format="PNG")
    r = c.post("/api/me/avatar", data={"avatar": (io.BytesIO(buf.getvalue()), "n.png")}, content_type="multipart/form-data")
    assert r.status_code == 400 and "larger than" in r.get_json()["error"]


def test_rating_can_be_changed_and_undone(mgr, scripted_llm):
    c = _client()
    uid = _uid(_register(c))
    _connect_demo(c, mgr, uid)
    _ask(c, scripted_llm)
    first = c.post("/api/feedback", json={"rating": "correct"}).get_json()["feedback"]
    changed = c.post("/api/feedback", json={"rating": "incorrect", "comment": "wrong grouping", "replaces": first["id"]}).get_json()
    assert changed["ok"] and changed["feedback"]["rating"] == "incorrect"
    rows = {f["id"]: f for f in c.get("/api/feedback").get_json()["feedback"]}
    assert rows[first["id"]]["status"] == "withdrawn" and rows[changed["feedback"]["id"]]["status"] == "open"
    assert [f for f in rows.values() if f["status"] == "open"] == [rows[changed["feedback"]["id"]]]   # only the latest counts

    assert c.post(f"/api/feedback/{changed['feedback']['id']}/withdraw").get_json()["ok"]
    assert c.post(f"/api/feedback/{changed['feedback']['id']}/withdraw").status_code == 409
    assert c.post("/api/feedback", json={"rating": "correct", "replaces": "1"}).status_code == 400

    # a rating that someone already acted on cannot be replaced silently
    again = c.post("/api/feedback", json={"rating": "incorrect", "corrected_sql": SPEND_SQL}).get_json()["feedback"]
    from core import feedback
    assert feedback.get_store().reject(uid, again["id"])
    refused = c.post("/api/feedback", json={"rating": "correct", "replaces": again["id"]})
    assert refused.status_code == 400 and "already rejected" in refused.get_json()["error"]

    # nobody else can undo it
    other = _client()
    other_uid = _uid(_register(other))
    _connect_demo(other, mgr, other_uid)
    mine = c.post("/api/feedback", json={"rating": "correct"}).get_json()["feedback"]
    assert other.post(f"/api/feedback/{mine['id']}/withdraw").status_code == 409


def test_coming_back_to_the_live_conversation_keeps_the_connection(mgr, scripted_llm):
    """Reading an older conversation that cannot be reconnected and then going back to the conversation whose database is still
    connected (no saved connection, e.g. an uploaded file) continues it instead of saying 'choose a database'."""
    c = _client()
    uid = _uid(_register(c))
    _connect_demo(c, mgr, uid)
    old = _ask(c, scripted_llm)["conversation_id"]
    _connect_demo(c, mgr, uid)                                  # a new conversation on a new (unsaved) connection
    live = _ask(c, scripted_llm)["conversation_id"]
    assert live != old
    assert c.post(f"/api/conversations/{old}/resume").status_code == 400      # read-only: nothing to reconnect to
    back = c.post(f"/api/conversations/{live}/resume").get_json()
    assert back["ok"] and back["dbms"] == "sqlite" and [m["role"] for m in back["messages"]] == ["user", "assistant"]
    assert _ask(c, scripted_llm)["conversation_id"] == live    # the conversation goes on, same database


def test_self_registered_accounts_join_as_normal_users(monkeypatch):
    """Registration mode 'join': a new account becomes a Normal User of the existing organisation, never an administrator."""
    from models import Tenant, get_session
    monkeypatch.setattr(Config, "SELF_REGISTRATION_MODE", "join")
    db = get_session()
    try:
        oldest = db.query(Tenant).order_by(Tenant.id).first()
    finally:
        db.close()
    if oldest is None:                                           # an empty installation: the first account sets it up
        _register(_client())
    c = _client()
    name = _register(c)
    me = c.get("/api/me").get_json()
    assert me["workspace_role"] == "user" and me["roles"] == ["business_user"]
    assert c.get("/api/admin/users").status_code == 403
    page = c.get("/").get_data(as_text=True)
    assert 'data-tab="admin"' not in page and 'data-tab="connections"' not in page

    monkeypatch.setattr(Config, "SELF_REGISTRATION_TENANT", "no-such-organisation")
    r = _client().post("/api/auth/register", json={"username": "nobody_x1", "email": "nobody_x1@example.com", "password": "password123"})
    assert r.status_code == 503
    assert _client().post("/api/auth/login", json={"identifier": "nobody_x1", "password": "password123"}).get_json()["ok"] is False
    assert name


def test_admin_changes_access_level_of_a_member(monkeypatch):
    """The Admin page's access level: a Normal User who joined is raised to SQL Expert by the organisation's administrator."""
    from models import AppUser, Tenant, get_session
    admin = _client()
    admin_name = _register(admin)                                  # own_workspace: administers a new organisation
    db = get_session()
    try:
        tenant_slug = db.get(Tenant, db.query(AppUser).filter_by(username=admin_name).first().tenant_id).slug
    finally:
        db.close()
    monkeypatch.setattr(Config, "SELF_REGISTRATION_MODE", "join")
    monkeypatch.setattr(Config, "SELF_REGISTRATION_TENANT", tenant_slug)
    member = _client()
    member_name = _register(member)
    assert member.get("/api/me").get_json()["workspace_role"] == "user"
    users = {u["username"]: u for u in admin.get("/api/admin/users").get_json()["users"]}
    assert users[member_name]["roles"] == ["business_user"]
    uid = users[member_name]["id"]
    refused = admin.post(f"/api/admin/users/{uid}/level", json={"level": "expert"})
    assert refused.status_code == 409 and "Deactivate" in refused.get_json()["error"]          # not while the account is active
    assert admin.post(f"/api/admin/users/{uid}/active", json={"active": False}).get_json()["ok"]
    assert admin.post(f"/api/admin/users/{uid}/level", json={"level": "boss"}).status_code == 400
    assert admin.post(f"/api/admin/users/{uid}/level", json={"level": "expert"}).get_json()["ok"]
    assert admin.post(f"/api/admin/users/{uid}/active", json={"active": True}).get_json()["ok"]
    again = _client()
    assert again.post("/api/auth/login", json={"identifier": member_name, "password": "password123"}).get_json()["ok"]
    me = again.get("/api/me").get_json()
    assert me["workspace_role"] == "expert" and sorted(me["roles"]) == ["data_analyst", "data_engineer"]
    me_id = next(u["id"] for u in admin.get("/api/admin/users").get_json()["users"] if u["username"] == admin_name)
    assert admin.post(f"/api/admin/users/{me_id}/level", json={"level": "user"}).status_code == 403       # never your own


def _org_with_member(monkeypatch):
    from models import AppUser, Tenant, get_session
    admin = _client()
    admin_name = _register(admin)
    db = get_session()
    try:
        slug = db.get(Tenant, db.query(AppUser).filter_by(username=admin_name).first().tenant_id).slug
    finally:
        db.close()
    monkeypatch.setattr(Config, "SELF_REGISTRATION_MODE", "join")
    monkeypatch.setattr(Config, "SELF_REGISTRATION_TENANT", slug)
    member = _client()
    member_name = _register(member)
    mid = next(u["id"] for u in admin.get("/api/admin/users").get_json()["users"] if u["username"] == member_name)
    return admin, member, member_name, mid


def test_admin_sees_members_profile_pictures_only_in_own_organisation(monkeypatch):
    admin, member, _name, mid = _org_with_member(monkeypatch)
    row = next(u for u in admin.get("/api/admin/users").get_json()["users"] if u["id"] == mid)
    assert row["avatar_version"] is None and admin.get(f"/api/admin/users/{mid}/avatar").status_code == 404
    member.post("/api/me/avatar", data={"avatar": (io.BytesIO(_png()), "m.png")}, content_type="multipart/form-data")
    row = next(u for u in admin.get("/api/admin/users").get_json()["users"] if u["id"] == mid)
    got = admin.get(f"/api/admin/users/{mid}/avatar")
    assert row["avatar_version"] and got.status_code == 200 and got.mimetype == "image/png"
    assert member.get(f"/api/admin/users/{mid}/avatar").status_code == 403          # a Normal User is no administrator
    outsider = _client()
    monkeypatch.setattr(Config, "SELF_REGISTRATION_MODE", "own_workspace")
    _register(outsider)                                                             # administrator of another organisation
    assert outsider.get(f"/api/admin/users/{mid}/avatar").status_code == 404


def test_admin_sends_password_reset_to_the_registered_email(monkeypatch, tmp_path):
    import email as email_lib
    import glob
    from core import password_reset
    monkeypatch.setattr(Config, "PASSWORD_RESET_DELIVERY", "outbox")
    monkeypatch.setattr(Config, "PASSWORD_RESET_OUTBOX_DIR", str(tmp_path / "outbox"))
    monkeypatch.setattr(Config, "PUBLIC_BASE_URL", "")
    monkeypatch.setattr(Config, "PRODUCTION", False)
    password_reset.limiter.clear()
    admin, member, member_name, mid = _org_with_member(monkeypatch)
    r = admin.post(f"/api/admin/users/{mid}/password-reset").get_json()
    assert r["ok"] and r["outcome"] == "sent" and "token" not in r and "reset-password" not in str(r)   # the admin sees no link
    mails = sorted(glob.glob(str(tmp_path / "outbox" / "*.eml")))
    msg = email_lib.message_from_bytes(open(mails[-1], "rb").read())
    assert len(mails) == 1 and msg["To"] == f"{member_name}@example.com" and "/reset-password?token=" in msg.get_payload(decode=True).decode()
    again = admin.post(f"/api/admin/users/{mid}/password-reset")
    assert again.status_code == 429 and again.get_json()["outcome"] == "cooldown"
    assert member.post(f"/api/admin/users/{mid}/password-reset").status_code == 403
    admin.post(f"/api/admin/users/{mid}/active", json={"active": False})
    monkeypatch.setattr(Config, "PASSWORD_RESET_COOLDOWN_SECONDS", 0)
    assert admin.post(f"/api/admin/users/{mid}/password-reset").status_code == 409             # deactivated account
    outsider = _client()
    monkeypatch.setattr(Config, "SELF_REGISTRATION_MODE", "own_workspace")
    _register(outsider)
    assert outsider.post(f"/api/admin/users/{mid}/password-reset").status_code == 404           # another organisation's member
