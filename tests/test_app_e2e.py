"""End-to-end tests through the real Flask app: existing features (auth,
connect, chat, dashboard, insights, export, history) plus the new semantic
index endpoints, with the real prompt formatting and a scripted LLM."""
import os
import uuid

import pytest

import app as app_module
from core import crypto_utils
from core.rag import embeddings, indexer
from core.rag.vector_store import VectorStore
from models import SavedConnection, get_session

SPEND_SQL = ("SELECT d.Department_Name, COUNT(*) AS headcount, AVG(e.Salary) AS avg_salary FROM Employees e "
             "JOIN Departments d ON d.Department_ID = e.Department_ID GROUP BY d.Department_Name ORDER BY avg_salary DESC")


@pytest.fixture()
def mgr(tmp_path):
    m = indexer.IndexManager(VectorStore(str(tmp_path / "v.db")), provider_factory=embeddings.local_provider,
                             llm_enabled=lambda: False)
    indexer.set_manager(m)
    yield m
    indexer.set_manager(None)


def _client():
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


def _register(client, name=None):
    name = name or f"user_{uuid.uuid4().hex[:8]}"
    r = client.post("/api/auth/register", json={"username": name, "email": f"{name}@example.com", "password": "password123"})
    assert r.get_json()["ok"], r.get_json()
    return name


def _uid(name):
    from models import AppUser
    db = get_session()
    try:
        return db.query(AppUser).filter_by(username=name).first().id
    finally:
        db.close()


def _connect_demo(client, mgr, uid):
    r = client.post("/api/connect", json={"db_type": "sqlite"})
    body = r.get_json()
    assert body["ok"], body
    key = indexer.make_connection_key(uid, "sqlite", sqlite_name="demo_company.db")
    mgr.wait(uid, key)
    return body, key


def test_auth_flow_and_protection():
    c = _client()
    assert c.get("/api/index/status").status_code in (302, 401)
    name = _register(c)
    assert c.post("/api/auth/logout").get_json()["ok"]
    assert c.post("/api/auth/login", json={"identifier": name, "password": "password123"}).get_json()["ok"]
    assert not c.post("/api/auth/login", json={"identifier": name, "password": "wrong"}).get_json()["ok"]


def test_connect_indexes_automatically_without_metadata_upload(mgr):
    c = _client()
    uid = _uid(_register(c))
    body, key = _connect_demo(c, mgr, uid)
    assert body["table_count"] >= 2 and body["index"]["state"] in ("running", "ready")
    status = c.get("/api/index/status").get_json()["index"]
    assert status["state"] == "ready" and status["progress"] == 1.0 and status["doc_count"] > 10
    summary = c.get("/api/index/summary").get_json()
    assert "department" in " ".join((t["meaning"] or "") for t in summary["tables"].values()).lower()


def test_chat_uses_rag_and_keeps_existing_response_fields(mgr, scripted_llm):
    scripted_llm.sql_by_question["salary"] = SPEND_SQL
    c = _client()
    uid = _uid(_register(c))
    _connect_demo(c, mgr, uid)
    r = c.post("/api/chat", json={"message": "What is the average salary per department?"})
    body = r.get_json()
    assert r.status_code == 200 and body["ok"], body
    for field in ("sql", "narration", "columns", "rows", "row_count", "execution_time_ms"):
        assert field in body
    assert body["rag"]["used"] and {"Employees", "Departments"} <= set(body["rag"]["tables"] + body["rag"]["connectors"])
    prompt = next(p for p in scripted_llm.prompts if "Retrieved database context" in p)
    assert "TABLE Employees" in prompt and "VERIFIED foreign key" in prompt and "Today's date:" in prompt
    assert c.get("/api/dashboard").get_json()["ok"] and c.get("/api/insights").get_json()["ok"]
    for fmt, magic in (("csv", b"Department"), ("xlsx", b"PK"), ("pdf", b"%PDF")):
        resp = c.get(f"/api/export/{fmt}")
        assert resp.status_code == 200 and magic in resp.data[:2000], fmt


def test_follow_up_modifies_previous_sql(mgr, scripted_llm):
    scripted_llm.sql_by_question["salary"] = SPEND_SQL
    scripted_llm.sql_by_question["only"] = "SELECT Name FROM Employees WHERE Salary > 3000"
    c = _client()
    _connect_demo(c, mgr, _uid(_register(c)))
    c.post("/api/chat", json={"message": "average salary per department"})
    body = c.post("/api/chat", json={"message": "only show the ones above 3000"}).get_json()
    assert body["ok"] and "Salary > 3000" in body["sql"]
    assert any(SPEND_SQL in p for p in scripted_llm.prompts if "only show" in p)


def test_unclear_question_returns_clarification_not_sql(mgr, scripted_llm):
    c = _client()
    _connect_demo(c, mgr, _uid(_register(c)))
    body = c.post("/api/chat", json={"message": "xyzzy plugh quux"}).get_json()
    assert body["ok"] and body["clarification"] and body["sql"] == "" and body["rows"] == []


def test_unsafe_sql_returns_400_and_is_recorded(mgr, scripted_llm):
    scripted_llm.sql_by_question["wipe"] = "DROP TABLE Employees"
    c = _client()
    _connect_demo(c, mgr, _uid(_register(c)))
    r = c.post("/api/chat", json={"message": "wipe the employees table"})
    assert r.status_code == 400 and not r.get_json()["ok"] and r.get_json()["sql"] == "DROP TABLE Employees"
    assert c.post("/api/chat", json={"message": "employees count"}).status_code in (200, 400)


def test_chat_without_connection_is_rejected(mgr):
    c = _client()
    _register(c)
    assert c.post("/api/chat", json={"message": "hi"}).status_code == 400


def test_history_and_resume_restart_indexing(mgr, scripted_llm, tmp_path):
    scripted_llm.sql_by_question["salary"] = SPEND_SQL
    c = _client()
    uid = _uid(_register(c))
    shutil_path = os.path.join(app_module.UPLOAD_DIR, f"resume_{uuid.uuid4().hex[:6]}.db")
    import shutil
    shutil.copy(os.path.join(app_module.SAMPLE_DIR, "demo_company.db"), shutil_path)
    r = c.post("/api/connections", json={"name": "mine", "db_type": "sqlite", "sqlite_path": shutil_path})
    conn_id = r.get_json()["id"]
    assert c.post("/api/connect", json={"connection_id": conn_id}).get_json()["ok"]
    mgr.wait(uid, f"saved:{conn_id}")
    c.post("/api/chat", json={"message": "average salary per department"})
    convos = c.get("/api/conversations").get_json()["conversations"]
    assert convos
    resumed = c.post(f"/api/conversations/{convos[0]['id']}/resume").get_json()
    assert resumed["ok"] and resumed["messages"] and resumed["index"]["state"] in ("ready", "running")
    assert c.get(f"/api/conversations/{convos[0]['id']}").get_json()["ok"]
    c.delete(f"/api/connections/{conn_id}")
    assert mgr.store.get_index(uid, f"saved:{conn_id}") is None
    assert not os.path.exists(shutil_path)


def test_refresh_and_definitions_endpoints(mgr):
    c = _client()
    uid = _uid(_register(c))
    _, key = _connect_demo(c, mgr, uid)
    r = c.post("/api/index/refresh", json={"force": True}).get_json()
    assert r["ok"]
    mgr.wait(uid, key)
    ok = c.post("/api/index/definitions", json={"object": "column:Employees.Salary", "definition": "Monthly gross pay in USD"})
    assert ok.get_json()["ok"]
    mgr.wait(uid, key)
    assert "column:Employees.Salary" in c.get("/api/index/definitions").get_json()["definitions"]
    docs = mgr.store.get_docs(uid, mgr.store.get_index(uid, key)["id"], doc_type="user_definition")
    assert docs and "Monthly gross pay" in docs[0]["text"]
    assert c.post("/api/index/definitions", json={"object": "column:Employees.Nope", "definition": "x"}).status_code == 400
    assert c.post("/api/index/definitions", json={"object": "table:Employees", "definition": ""}).status_code == 400
    assert c.delete("/api/index/definitions", json={"object": "column:Employees.Salary"}).get_json()["ok"]
    assert c.get("/api/index/definitions").get_json()["definitions"] == {}


def test_index_endpoints_require_a_connection(mgr):
    c = _client()
    _register(c)
    for method, url in (("get", "/api/index/status"), ("post", "/api/index/refresh"), ("get", "/api/index/summary"),
                        ("get", "/api/index/definitions")):
        assert getattr(c, method)(url).status_code == 400


def test_users_cannot_see_each_others_indexes_or_definitions(mgr):
    a, b = _client(), _client()
    ua, ub = _uid(_register(a)), _uid(_register(b))
    _, key_a = _connect_demo(a, mgr, ua)
    a.post("/api/index/definitions", json={"object": "table:Employees", "definition": "A-only secret definition"})
    mgr.wait(ua, key_a)
    _, key_b = _connect_demo(b, mgr, ub)
    assert key_a != key_b
    assert b.get("/api/index/definitions").get_json()["definitions"] == {}
    docs_b = mgr.store.get_docs(ub, mgr.store.get_index(ub, key_b)["id"])
    assert not [d for d in docs_b if "A-only secret" in d["text"]]
    with pytest.raises(Exception):
        mgr.store.get_docs(ub, mgr.store.get_index(ua, key_a)["id"])


# ---------------------------------------------------------------- security
def test_saved_sqlite_connection_cannot_point_outside_upload_dir(mgr):
    c = _client()
    _register(c)
    for bad in ("/etc/passwd", os.path.join(app_module.UPLOAD_DIR, "..", "app_data.db"), "../app.py", ""):
        r = c.post("/api/connections", json={"name": "x", "db_type": "sqlite", "sqlite_path": bad})
        assert r.status_code == 400, bad
    db = get_session()
    try:
        rec = SavedConnection(user_id=_uid(_register(_client())), name="evil", db_type="sqlite",
                              encrypted_password=crypto_utils.encrypt(""), sqlite_path="/etc/hostname")
        db.add(rec)
        db.commit()
        rid, owner = rec.id, rec.user_id
    finally:
        db.close()
    c2 = _client()
    c2.post("/api/auth/register", json={"username": "evil_owner", "email": "eo@example.com", "password": "password123"})
    db = get_session()
    try:
        rec = db.get(SavedConnection, rid)
        from models import AppUser
        rec.user_id = _uid("evil_owner")
        rec.tenant_id = db.get(AppUser, rec.user_id).tenant_id
        db.commit()
    finally:
        db.close()
    r = c2.post("/api/connect", json={"connection_id": rid})
    assert r.status_code == 400 and "outside the allowed" in r.get_json()["error"]


def test_uploaded_filename_is_sanitised(mgr):
    import io
    c = _client()
    _register(c)
    before = set(os.listdir(app_module.UPLOAD_DIR))
    shutil_src = os.path.join(app_module.SAMPLE_DIR, "demo_company.db")
    with open(shutil_src, "rb") as fh:
        data = fh.read()
    r = c.post("/api/connect", data={"db_type": "sqlite", "sqlite_file": (io.BytesIO(data), "../../evil name.db")},
               content_type="multipart/form-data")
    assert r.get_json()["ok"]
    new = set(os.listdir(app_module.UPLOAD_DIR)) - before
    assert len(new) == 1 and ".." not in list(new)[0] and "/" not in list(new)[0]
    assert not os.path.exists(os.path.join(os.path.dirname(app_module.UPLOAD_DIR), "evil name.db"))
    # Cleanup: the database is still connected and its background indexing job may still hold the file (Windows locks open files),
    # so disconnect and let the job finish before deleting it.
    import time
    c.post("/api/disconnect")
    deadline = time.time() + 30
    while time.time() < deadline:
        snap = mgr.scheduler.snapshot()
        if not snap["running"] and not snap["queued"]:
            break
        time.sleep(0.05)
    for f in new:
        os.remove(os.path.join(app_module.UPLOAD_DIR, f))


def test_connection_errors_never_echo_passwords(mgr):
    c = _client()
    _register(c)
    r = c.post("/api/connect", json={"db_type": "postgresql", "host": "127.0.0.1", "port": "1", "database": "x",
                                      "username": "bob", "password": "S3cr3tPass!"})
    assert not r.get_json()["ok"] and "S3cr3tPass" not in r.get_data(as_text=True)


def test_credentials_absent_from_every_index_response_and_store(mgr):
    c = _client()
    uid = _uid(_register(c))
    _, key = _connect_demo(c, mgr, uid)
    blob = " ".join(c.get(u).get_data(as_text=True) for u in ("/api/index/status", "/api/index/summary", "/api/connections"))
    idx = mgr.store.get_index(uid, key)
    blob += " ".join(d["text"] for d in mgr.store.get_docs(uid, idx["id"]))
    assert "password" not in blob.lower() and app_module.SAMPLE_DIR not in blob


def test_feedback_learning_api_persists_scopes_and_applies(mgr, monkeypatch):
    from core import feedback, llm_engine
    wrong = "SELECT Name FROM Employees"

    def fake_generate(prompt):
        if "Analyse this question" in prompt:
            return '{"intent": "aggregation", "concepts": [], "search_terms": []}'
        if "In 1-3 plain sentences" in prompt:
            return "Done."
        return SPEND_SQL if "Learned knowledge (user-confirmed)" in prompt else wrong

    monkeypatch.setattr(llm_engine, "_generate", fake_generate)
    from tests.test_tenancy_security import _bank, _login, _mk_user

    expert, uid = _mk_user(_bank(), ["data_analyst", "data_engineer"])
    c = _login(expert)
    _connect_demo(c, mgr, uid)
    first = c.post("/api/chat", json={"message": "What is the average salary per department?"}).get_json()
    assert first["ok"] and "AVG" not in first["sql"].upper()
    fb = c.post("/api/feedback", json={"rating": "incorrect", "comment": "must group by department", "corrected_sql": SPEND_SQL}).get_json()
    assert fb["ok"] and fb["feedback"]["category"] in ("wrong_table", "wrong_column", "wrong_aggregation", "wrong_join")
    assert c.get("/api/learning").get_json()["memory"] == []
    mem = c.post(f"/api/feedback/{fb['feedback']['id']}/confirm", json={}).get_json()
    assert mem["ok"] and mem["memory"]["version"] == 1
    feedback._STORE = None
    again = c.post("/api/chat", json={"message": "mean wage per department"}).get_json()
    assert again["ok"] and "AVG" in again["sql"].upper() and again["rag"]["learned"]
    metrics = c.get("/api/learning").get_json()["metrics"]
    assert metrics["times_memory_applied"] >= 1 and metrics["memory_by_status"] == {"active": 1}
    other_expert, other_uid = _mk_user(_bank(), ["data_analyst", "data_engineer"])
    other = _login(other_expert)
    _connect_demo(other, mgr, other_uid)
    assert other.get("/api/learning").get_json()["memory"] == []
    assert other.put(f"/api/learning/{mem['memory']['id']}", json={"payload": {"question": "x", "sql": SPEND_SQL}}).status_code == 404
    assert other.delete(f"/api/learning/{mem['memory']['id']}").status_code == 404
    assert c.delete(f"/api/learning/{mem['memory']['id']}", json={"reason": "no longer valid"}).get_json()["ok"]
    after = c.post("/api/chat", json={"message": "mean wage per department"}).get_json()
    assert "AVG" not in after["sql"].upper()
    assert [h["action"] for h in c.get(f"/api/learning/{mem['memory']['id']}/history").get_json()["history"]] == ["created", "reversed"]


def test_plain_language_correction_becomes_a_proposed_rule_of_the_tenant(mgr, monkeypatch):
    """An employee corrects an answer in their own words; the correction is interpreted against the company's data and stored as
    a PROPOSED business rule of that organisation only (it is applied after a data owner validates it)."""
    from core import business_rules, llm_engine

    def fake_generate(prompt):
        if "Analyse this question" in prompt:
            return '{"intent": "aggregation", "concepts": [], "search_terms": []}'
        if "In 1-3 plain sentences" in prompt:
            return "Done."
        return "SELECT COUNT(*) FROM Employees"

    monkeypatch.setattr(llm_engine, "_generate", fake_generate)
    c = _client()
    uid = _uid(_register(c))
    _connect_demo(c, mgr, uid)
    assert c.post("/api/chat", json={"message": "How many employees are there?"}).get_json()["ok"]
    body = c.post("/api/feedback", json={"rating": "incorrect",
                                         "comment": "Wrong. Only employees in the Sales department should be counted, not HR."}).get_json()
    assert body["ok"] and body["feedback"]["rating"] == "incorrect"
    interp = body["interpretation"]
    assert interp["kind"] == "term" and interp["column"].lower() == "departments.department_name"
    assert interp["include_values"] == ["SALES"] and interp["exclude_values"] == ["HR"]
    assert interp["proposed_rule"]["validation"] == "proposed"
    rules = c.get("/api/business-rules").get_json()
    if rules.get("ok"):   # visible to a role with learning:manage; a personal tenant owner has it
        assert any(r["name"] == interp["proposed_rule"]["name"] and r["validation"] == "proposed" for r in rules["rules"])
    other = _client()
    other_uid = _uid(_register(other))
    _connect_demo(other, mgr, other_uid)
    theirs = other.get("/api/business-rules").get_json()
    assert not any(r["name"] == interp["proposed_rule"]["name"] for r in (theirs.get("rules") or []))
    vague = c.post("/api/feedback", json={"rating": "incorrect", "comment": "The number looks too high."}).get_json()
    assert vague["ok"] and vague["interpretation"]["kind"] == "unsupported"
