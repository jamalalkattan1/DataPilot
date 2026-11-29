import threading

from core import llm_engine
from tests.test_app_e2e import _client, _connect_demo, _register, _uid, mgr  # noqa: F401


def test_concurrent_users_keep_state_and_answers_separate(mgr, monkeypatch):
    def fake_generate(prompt):
        if "Analyse this question" in prompt:
            return '{"intent": "count", "concepts": [], "search_terms": []}'
        if "In 1-3 plain sentences" in prompt:
            return "ok"
        tag = [w for w in prompt.split("User's new question:")[-1].split() if w.startswith("TAG")]
        return f"SELECT '{tag[0] if tag else 'none'}' AS tag, COUNT(*) AS n FROM Employees"

    monkeypatch.setattr(llm_engine, "_generate", fake_generate)
    clients = [_client() for _ in range(6)]
    uids = [_uid(_register(c)) for c in clients]
    for c, u in zip(clients, uids):
        _connect_demo(c, mgr, u)
    results, errors = {}, []

    def work(i):
        try:
            for round_ in range(4):
                body = clients[i].post("/api/chat", json={"message": f"how many employees TAG{i}x{round_}"}).get_json()
                results[(i, round_)] = body
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [threading.Thread(target=work, args=(i,)) for i in range(len(clients))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    for (i, r), body in results.items():
        assert body["ok"], body
        assert body["rows"][0]["tag"] == f"TAG{i}x{r}"
    for i, c in enumerate(clients):
        audit = [e for e in c.get("/api/audit").get_json()["events"] if e["event"] == "query"]
        assert len(audit) == 4 and all(e["user_id"] == uids[i] for e in audit)
