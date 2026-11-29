"""Plain-language corrections -> PROPOSED company rules, grounded in the company's own data (core/feedback_interpret.py)."""
import sqlite3

import pytest

from core import business_rules, db_connector, feedback_interpret as fi


@pytest.fixture()
def shop(tmp_path):
    p = str(tmp_path / "s.db")
    c = sqlite3.connect(p)
    c.executescript("CREATE TABLE SHP_HDR (SHP_ID INTEGER PRIMARY KEY, ST_CD TEXT, CUST_NO INTEGER, SHP_AMT REAL);"
                    "CREATE TABLE CUST_MST (CUST_NO INTEGER PRIMARY KEY, CUST_NM TEXT, RGN_CD TEXT);")
    c.executemany("INSERT INTO SHP_HDR VALUES (?,?,?,?)",
                  [(i, ["DELIVERED", "CANCELLED", "IN_TRANSIT", "RETURNED"][i % 4], i % 7, i * 3.5) for i in range(1, 120)])
    c.executemany("INSERT INTO CUST_MST VALUES (?,?,?)", [(i, f"Cust {i}", ["NORTH", "SOUTH"][i % 2]) for i in range(7)])
    c.commit()
    c.close()
    eng = db_connector.connect("sqlite", sqlite_path=p)
    yield eng, db_connector.introspect_schema(eng)
    db_connector.dispose_engine(eng)


SQL = "SELECT COUNT(*) FROM SHP_HDR"
Q = "How many shipments were delivered last month?"


@pytest.mark.parametrize("comment, inc, exc", [
    ("This is incorrect. You included cancelled shipments. Only delivered shipments with status DELIVERED should be counted.",
     ["DELIVERED"], ["CANCELLED"]),
    ("Count delivered but not cancelled shipments.", ["DELIVERED"], ["CANCELLED"]),
    ("Cancelled and returned shipments must be excluded.", [], ["CANCELLED", "RETURNED"]),
])
def test_values_in_a_correction_are_located_in_the_data(shop, comment, inc, exc):
    eng, schema = shop
    r = fi.interpret(comment, Q, SQL, schema, eng)
    assert r["kind"] == "term" and r["column"] == "SHP_HDR.ST_CD"
    assert r["include_values"] == inc and r["exclude_values"] == exc
    assert all("is a value of SHP_HDR.ST_CD" in e for e in r["evidence"])


def test_column_meaning_correction_names_the_real_column_and_what_it_replaces(shop):
    eng, schema = shop
    r = fi.interpret("In our database, column ST_CD means Shipment Status Code, not State Code.", Q, SQL, schema, eng)
    assert r["kind"] == "column_meaning" and r["name"] == "SHP_HDR.ST_CD"
    assert r["definition"] == "Shipment Status Code" and r["replaces"] == "State Code"


@pytest.mark.parametrize("comment", ["column XYZ_CD means region", "The number looks too high to me.", ""])
def test_corrections_the_data_does_not_support_are_not_turned_into_rules(shop, comment):
    eng, schema = shop
    r = fi.interpret(comment, Q, SQL, schema, eng)
    assert r["kind"] == "unsupported" and r["reason"]
    assert fi.propose(None, "t1", "k", r, 1) is None


def test_an_interpreted_correction_is_only_a_proposal_scoped_to_its_tenant(shop, tmp_path):
    eng, schema = shop
    rules = business_rules.RuleStore(str(tmp_path / "rules.db"))
    r = fi.interpret("Only delivered shipments with status DELIVERED should be counted.", Q, SQL, schema, eng)
    stored = fi.propose(rules, "tenant-a", "conn", r, 7)
    assert stored["validation"] == "proposed" and stored["source"] == "user"
    assert rules.active("tenant-a", "conn", validation="validated") == []
    assert rules.active("tenant-b", "conn") == []                           # another company never sees it
    section = rules.prompt_section("tenant-a", "conn", ["SHP_HDR"])
    assert "NOT approved" in section and "approved by the organisation" not in section
    rules.validate("tenant-a", "conn", stored["name"], 9, accept=True)      # a data owner confirms it
    assert [x["name"] for x in rules.active("tenant-a", "conn", validation="validated")] == [stored["name"]]
    assert "approved by the organisation" in rules.prompt_section("tenant-a", "conn", ["SHP_HDR"])


def test_exclusion_stated_in_a_later_sentence_is_understood(shop):
    """Cycle-5 feedback evaluation: 'Paid installments are not overdue. Exclude installments that are PAID.' had been read as
    'count only PAID' because only the first sentence mentioning the value was considered."""
    eng, schema = shop
    r = fi.interpret("Cancelled shipments are not delivered. Exclude shipments that are CANCELLED.", Q, SQL, schema, eng)
    assert r["kind"] == "term" and r["exclude_values"] == ["CANCELLED"]
    assert "DELIVERED" not in r["exclude_values"]   # 'are not delivered': delivered is the concept being defined
    r = fi.interpret("Returned shipments are not deliveries.", Q, SQL, schema, eng)
    assert r["exclude_values"] == ["RETURNED"]


def test_column_meaning_picks_the_table_the_meaning_names(tmp_path):
    """'column sts means the transaction status' must point at the transaction table, not the first table with an sts column."""
    import sqlite3
    p = str(tmp_path / "b.db")
    c = sqlite3.connect(p)
    c.executescript("CREATE TABLE acct_mst (acct_id INTEGER PRIMARY KEY, sts TEXT); CREATE TABLE txn_mst (txn_id INTEGER PRIMARY KEY, sts TEXT);"
                    "INSERT INTO acct_mst VALUES (1, 'OPEN'); INSERT INTO txn_mst VALUES (1, 'COMPLETED');")
    c.commit()
    c.close()
    eng = db_connector.connect("sqlite", sqlite_path=p)
    schema = db_connector.introspect_schema(eng)
    r = fi.interpret("In our database, column sts means the transaction status, not a state.", "", "", schema, eng)
    assert r["kind"] == "column_meaning" and r["name"] == "txn_mst.sts" and r["tables"][0] == "txn_mst"
    r = fi.interpret("column sts means the account status", "", "", schema, eng)
    assert r["name"] == "acct_mst.sts"
    r = fi.interpret("column sts means a status", "", "SELECT COUNT(*) FROM txn_mst", schema, eng)   # the answer's own table first
    assert r["name"] == "txn_mst.sts"
    db_connector.dispose_engine(eng)
