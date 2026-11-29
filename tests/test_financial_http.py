"""Financial correctness through the real HTTP chat endpoint: question -> (scripted) SQL -> execution -> Decimal processing -> JSON."""
import io
import sqlite3
from decimal import Decimal

from core import financial_ops
from core.rag import indexer
from tests.test_app_e2e import _client, _register, _uid, mgr  # noqa: F401


def test_chat_returns_exact_currency_quantised_amounts(tmp_path, mgr, scripted_llm):
    p = tmp_path / "ledger.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE txns (txn_id INTEGER PRIMARY KEY, amount REAL, currency_code TEXT, status TEXT)")
    rows = [(i, [0.1, 0.2, 1234567.89, 0.005][i % 4], ["USD", "JOD", "JPY"][i % 3], ["POSTED", "PENDING"][i % 5 == 0]) for i in range(1, 301)]
    c.executemany("INSERT INTO txns VALUES (?,?,?,?)", rows)
    c.commit()
    c.close()
    scripted_llm.sql_by_question["posted"] = ("SELECT currency_code, SUM(amount) AS total_amount FROM txns WHERE status = 'POSTED' "
                                              "GROUP BY currency_code ORDER BY currency_code")
    client = _client()
    uid = _uid(_register(client))
    r = client.post("/api/connect", data={"db_type": "sqlite", "sqlite_file": (io.BytesIO(p.read_bytes()), "ledger.db")},
                    content_type="multipart/form-data")
    assert r.get_json()["ok"], r.get_json()
    key = indexer.make_connection_key(uid, "sqlite", sqlite_name="ledger.db")
    mgr.wait(uid, key)
    body = client.post("/api/chat", json={"message": "What is the posted amount per currency?"}).get_json()
    assert body["ok"], body
    expected = financial_ops.sum_by_currency([{"amount": repr(a), "currency": ccy} for _i, a, ccy, st in rows if st == "POSTED"])
    got = {row["currency_code"]: row["total_amount"] for row in body["rows"]}
    for ccy, v in got.items():
        assert isinstance(v, str), "money must be serialised as an exact decimal string, not a JSON float"
        assert Decimal(v) == financial_ops.quantize(expected[ccy], ccy)
        assert Decimal(v).as_tuple().exponent == -financial_ops.minor_units(ccy)
    assert any("floating point" in w.lower() for w in body.get("warnings", []))
