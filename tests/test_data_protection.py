import sqlite3
from types import SimpleNamespace

import pytest

from core import data_protection as dp
from core import db_connector
from core.rbac import Principal


@pytest.fixture()
def bank(tmp_path):
    path = str(tmp_path / "b.db")
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE customer (customer_id INTEGER PRIMARY KEY, full_name TEXT, email TEXT, national_id TEXT, branch_id INTEGER);
    CREATE TABLE account (account_id INTEGER PRIMARY KEY, customer_id INTEGER, account_number TEXT, ledger_balance REAL, currency_code TEXT);
    INSERT INTO customer VALUES (1,'Ann Lee','ann@x.com','NID123456',1),(2,'Bo Kim','bo@y.org','NID777777',2);
    INSERT INTO account VALUES (1,1,'ACC-1111-2222',100.5,'USD'),(2,2,'ACC-3333-4444',250.0,'USD');""")
    con.commit(); con.close()
    engine = db_connector.connect("sqlite", sqlite_path=path)
    return engine, db_connector.introspect_schema(engine)


def P(clearance, perms=("query:run", "query:detail"), role_ids=(1,)):
    return Principal(user_id=1, tenant_id=1, roles=("r",), role_ids=role_ids, permissions=frozenset(perms), clearance=clearance)


def run(engine, sql):
    from core import query_executor
    return query_executor.execute_query(engine, sql, 5, 100)


def test_default_classification():
    assert dp.classify_column("customer", "national_id")[0] == "restricted"
    assert dp.classify_column("account", "account_number") == ("sensitive", "account_number")
    assert dp.classify_column("account", "ledger_balance")[0] == "confidential"
    assert dp.classify_column("card", "card_number")[0] == "restricted"
    assert dp.classify_column("card", "card_type")[0] != "restricted"
    assert dp.classify_column("customer", "email")[1] == "email"
    assert dp.classify_column("currency", "currency_code")[0] == "public"


def test_masking_and_denial_by_clearance(bank):
    engine, schema = bank
    p = P("confidential")
    r = dp.PolicyResolver(p, [])
    q = dp.enforce("SELECT account_number, ledger_balance FROM account", schema, r, p)
    assert q.masks == {0: "account_number"}
    res = dp.apply_masks(run(engine, q.sql), q.masks)
    assert all(str(row["account_number"]).startswith("****") for row in res["rows"])
    assert res["rows"][0]["account_number"].endswith("2222")
    with pytest.raises(dp.PolicyDenied):
        dp.enforce("SELECT national_id FROM customer", schema, r, p)
    with pytest.raises(dp.PolicyDenied):
        dp.enforce("SELECT customer_id FROM customer WHERE national_id = 'NID123456'", schema, r, p)
    with pytest.raises(dp.PolicyDenied):
        dp.enforce("SELECT account_number FROM account ORDER BY account_number", schema, r, p)
    with pytest.raises(dp.PolicyDenied):
        dp.enforce("SELECT UPPER(account_number) FROM account", schema, r, p)


def test_select_star_is_expanded_to_permitted_columns(bank):
    engine, schema = bank
    p = P("confidential")
    q = dp.enforce("SELECT * FROM customer", schema, dp.PolicyResolver(p, []), p)
    assert "national_id" not in q.sql.lower()
    res = dp.apply_masks(run(engine, q.sql), q.masks)
    assert "national_id" not in res["columns"] and "Ann Lee" not in str(res["rows"])


def test_aggregate_only_numeric_for_low_clearance(bank):
    engine, schema = bank
    p = P("internal")
    r = dp.PolicyResolver(p, [])
    assert run(engine, dp.enforce("SELECT SUM(ledger_balance) AS t FROM account", schema, r, p).sql)["rows"][0]["t"] == 350.5
    for bad in ("SELECT ledger_balance FROM account", "SELECT MAX(ledger_balance) FROM account",
                "SELECT customer_id FROM account WHERE ledger_balance > 100"):
        with pytest.raises(dp.PolicyDenied):
            dp.enforce(bad, schema, r, p)


def test_aggregated_only_role_cannot_list_individual_records(bank):
    _e, schema = bank
    p = P("confidential", perms=("query:run",))
    r = dp.PolicyResolver(p, [])
    with pytest.raises(dp.PolicyDenied):
        dp.enforce("SELECT customer_id FROM account", schema, r, p)
    assert dp.enforce("SELECT currency_code, COUNT(*) FROM account GROUP BY currency_code", schema, r, p)


def test_bank_policy_and_row_filter(bank):
    engine, schema = bank
    p = P("restricted")
    pol_deny = SimpleNamespace(table_name="customer", column_name="email", role_id=None, classification=None, action="deny", row_filter=None)
    pol_row = SimpleNamespace(table_name="customer", column_name=None, role_id=1, classification=None, action=None, row_filter="branch_id = 1")
    r = dp.PolicyResolver(p, [pol_deny, pol_row])
    with pytest.raises(dp.PolicyDenied):
        dp.enforce("SELECT email FROM customer", schema, r, p)
    q = dp.enforce("SELECT c.customer_id, c.full_name FROM customer c", schema, r, p)
    assert [row["customer_id"] for row in run(engine, q.sql)["rows"]] == [1] and q.row_filtered_tables == ["customer"]
    other = P("restricted", role_ids=(9,))
    q2 = dp.enforce("SELECT c.customer_id FROM customer c", schema, dp.PolicyResolver(other, [pol_deny, pol_row]), other)
    assert len(run(engine, q2.sql)["rows"]) == 2


def test_row_filter_rejects_unsafe_expressions(bank):
    _e, schema = bank
    cols = [c["name"] for c in schema.tables["customer"]["columns"]]
    for bad in ("branch_id IN (SELECT 1)", "ABS(branch_id) = 1", "nonexistent = 1", "1=1; DROP TABLE customer"):
        with pytest.raises(dp.PolicyDenied):
            dp.validate_row_filter(cols, bad)
    dp.validate_row_filter(cols, "branch_id = 1 AND full_name LIKE 'A%'")


def test_text_redaction_for_ai_and_logs():
    text, kinds = dp.redact_text("card 4111 1111 1111 1111 iban DE89370400440532013000 mail a.b@bank.com call +962 79 123 4567")
    assert "4111" not in text and "DE89" not in text and "a.b@" not in text and "123 4567" not in text
    assert {"card", "iban", "email", "phone"} <= set(kinds)
    assert dp.redact_text("balance of account 1234567890123 is high")[0].count("[CARD]") == 0
    assert dp.ai_may_receive({"internal", "public"}) and not dp.ai_may_receive({"confidential"})
