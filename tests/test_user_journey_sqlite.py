"""Complete user journey on SQLite through the real Flask app and production prompt formatting (scripted model):
sign-up -> connect -> automatic indexing with the ten-stage data understanding -> company document upload -> question (schema +
document knowledge reach the prompt) -> answer -> history recorded -> similar question (history reaches the prompt) ->
invalidation -> another organisation sees none of it -> unsafe SQL refused -> Dashboard / Insights still work."""
import io
import os
import uuid

import pytest

import app as app_module
from config import Config
from core.rag import embeddings, indexer
from core.rag.vector_store import VectorStore

SPEND_SQL = ("SELECT d.Department_Name, AVG(e.Salary) AS avg_salary FROM Employees e "
             "JOIN Departments d ON d.Department_ID = e.Department_ID GROUP BY d.Department_Name")
POLICY = (b"Payroll policy\n\nSalary means the monthly base salary before bonuses. Average salary figures are reported per department "
          b"and exclude contractors.\n\nThe office cafeteria opens at 8 am.")


@pytest.fixture()
def journey(tmp_path, monkeypatch, scripted_llm):
    for k in ("DATA_UNDERSTANDING", "HISTORY_KNOWLEDGE", "COMPANY_DOCS"):
        monkeypatch.setattr(Config, k, True)
    m = indexer.IndexManager(VectorStore(str(tmp_path / "v.db")), provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    indexer.set_manager(m)
    scripted_llm.sql_by_question["salary"] = SPEND_SQL
    yield m, scripted_llm
    indexer.set_manager(None)


def _user(mgr):
    """A new user connected to an UPLOADED COPY of the demo database (the test sends a destructive statement; it must never be able
    to reach the project's own sample file)."""
    c = app_module.app.test_client()
    name = f"u_{uuid.uuid4().hex[:8]}"
    assert c.post("/api/auth/register", json={"username": name, "email": f"{name}@example.com", "password": "password123"}).get_json()["ok"]
    with open(os.path.join(app_module.SAMPLE_DIR, "demo_company.db"), "rb") as fh:
        data = fh.read()
    body = c.post("/api/connect", data={"db_type": "sqlite", "sqlite_file": (io.BytesIO(data), "journey_copy.db")},
                  content_type="multipart/form-data").get_json()
    assert body["ok"], body
    from models import AppUser, get_session
    db = get_session()
    try:
        uid = db.query(AppUser).filter_by(username=name).first().id
    finally:
        db.close()
    mgr.wait(uid, indexer.make_connection_key(uid, "sqlite", sqlite_name="journey_copy.db"))
    return c


def _ask(c, llm, q):
    n = len(llm.prompts)
    r = c.post("/api/chat", json={"message": q})
    prompt = next((p for p in reversed(llm.prompts[n:]) if "Retrieved database context" in p), "")
    return r, r.get_json(), prompt


def test_complete_user_journey(journey):
    mgr, llm = journey
    a = _user(mgr)
    st = a.get("/api/index/status").get_json()["index"]
    assert st["state"] == "ready"

    up = a.post("/api/company-documents", data={"file": (io.BytesIO(POLICY), "payroll_policy.md")}, content_type="multipart/form-data")
    assert up.status_code == 200 and up.get_json()["document"]["chunks"] >= 1, up.get_json()
    assert [d["filename"] for d in a.get("/api/company-documents").get_json()["documents"]] == ["payroll_policy.md"]

    r, body, prompt = _ask(a, llm, "What is the average salary per department?")
    assert r.status_code == 200 and body["ok"] and body["rows"], body
    assert "TABLE Employees" in prompt and "COMPANY DOCUMENTS" in prompt and "monthly base salary" in prompt
    assert body["rag"]["documents"][0]["filename"] == "payroll_policy.md"
    assert "PREVIOUSLY ANSWERED" not in prompt

    hist = a.get("/api/history-knowledge").get_json()["entries"]
    assert hist and hist[0]["status"] == "ok" and "Department_Name" in hist[0]["sql_text"]

    r, body, prompt = _ask(a, llm, "Show the average salary for each department")
    assert body["ok"] and "PREVIOUSLY ANSWERED SIMILAR QUESTIONS" in prompt and body["rag"].get("history_examples")

    for e in a.get("/api/history-knowledge").get_json()["entries"]:
        assert a.post(f"/api/history-knowledge/{e['id']}", json={"action": "invalidate", "reason": "test"}).get_json()["ok"]
    r, body, prompt = _ask(a, llm, "What is the average salary in each department?")
    assert body["ok"] and "PREVIOUSLY ANSWERED" not in prompt

    # another organisation: same database file, nothing of the first one's documents or history
    b = _user(mgr)
    assert b.get("/api/company-documents").get_json()["documents"] == []
    doc_id = a.get("/api/company-documents").get_json()["documents"][0]["id"]
    assert b.delete(f"/api/company-documents/{doc_id}").status_code == 404
    r, body, prompt = _ask(b, llm, "What is the average salary per department?")
    assert body["ok"] and "COMPANY DOCUMENTS" not in prompt and "PREVIOUSLY ANSWERED" not in prompt
    b_hist = b.get("/api/history-knowledge").get_json()["entries"]
    assert len(b_hist) == 1 and b_hist[0]["user_id"] != hist[0]["user_id"]        # only its own question

    # read-only safety on the same path
    llm.sql_by_question["drop"] = "DROP TABLE Employees"
    r, body, _p = _ask(a, llm, "please drop the employees table")
    assert r.status_code == 400 and body["ok"] is False
    r, body, _p = _ask(a, llm, "What is the average salary per department?")
    assert body["ok"] and body["rows"]                                            # the table is still there

    # existing features
    assert a.get("/api/dashboard").get_json()["ok"] and a.get("/api/insights").get_json()["ok"]
    assert a.delete(f"/api/company-documents/{doc_id}").get_json()["ok"]
    assert a.get("/api/company-documents").get_json()["documents"] == []
