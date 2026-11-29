"""Final phase (2026-11-18): an aggregate over a key, and a key compared with the number of records the question counts."""
from core import sql_semantics_check as S


class _Schema:
    dialect = "sqlite"
    tables = {
        "pay": {"columns": [{"name": "pay_k"}, {"name": "bill_k"}, {"name": "pay_am"}], "primary_key": ["pay_k"], "foreign_keys": []},
        "bill": {"columns": [{"name": "bill_k"}, {"name": "cust_k"}, {"name": "bill_am"}], "primary_key": ["bill_k"], "foreign_keys": []},
        "bkg": {"columns": [{"name": "bkg_id"}, {"name": "flt_id"}, {"name": "fare"}], "primary_key": ["bkg_id"], "foreign_keys": []},
    }


REL = [{"child_table": "pay", "child_column": "bill_k", "parent_table": "bill", "parent_column": "bill_k"}]


def test_sum_or_avg_of_a_key_is_flagged():
    assert S.key_measure_findings("SELECT SUM(p.pay_k) FROM pay p", _Schema, REL, "sqlite")
    assert S.key_measure_findings("SELECT AVG(bill_k) FROM pay", _Schema, REL, "sqlite")          # a reference column
    assert not S.key_measure_findings("SELECT SUM(pay_am), COUNT(pay_k) FROM pay", _Schema, REL, "sqlite")
    assert not S.key_measure_findings("SELECT MAX(pay_k) FROM pay", _Schema, REL, "sqlite")


def test_key_compared_with_the_counted_number_is_flagged():
    q = "How many flights have more than 5 bookings?"
    assert S.count_threshold_findings("SELECT COUNT(DISTINCT flt_id) FROM bkg WHERE bkg_id > 5", q, _Schema, [], "sqlite")
    assert not S.count_threshold_findings("SELECT COUNT(*) FROM (SELECT flt_id FROM bkg GROUP BY flt_id HAVING COUNT(*) > 5)",
                                          q, _Schema, [], "sqlite")
    assert not S.count_threshold_findings("SELECT COUNT(*) FROM bkg WHERE fare > 5", "How many bookings cost more than 5 dollars?",
                                          _Schema, [], "sqlite")


def test_literal_case_is_rewritten_to_the_single_stored_spelling(tmp_path):
    import sqlite3
    from core import db_connector
    p = tmp_path / "c.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE s (id INTEGER PRIMARY KEY, lvl TEXT, nm TEXT)")
    con.executemany("INSERT INTO s VALUES (?,?,?)", [(1, "PHD", "Ann"), (2, "MASTERS", "ann"), (3, "PHD", "Bob")])
    con.commit(); con.close()
    eng = db_connector.connect("sqlite", sqlite_path=str(p))
    schema = db_connector.introspect_schema(eng)
    out = S.rewrite_literal_case("SELECT COUNT(*) FROM s WHERE lvl = 'PhD'", schema, eng, "sqlite")
    assert "'PHD'" in out
    assert S.rewrite_literal_case("SELECT COUNT(*) FROM s WHERE nm = 'ANN'", schema, eng, "sqlite") == "SELECT COUNT(*) FROM s WHERE nm = 'ANN'"  # two spellings
    assert S.rewrite_literal_case("SELECT COUNT(*) FROM s WHERE lvl = 'PHD'", schema, eng, "sqlite") == "SELECT COUNT(*) FROM s WHERE lvl = 'PHD'"
    assert "'PhD'" in S.rewrite_literal_case("SELECT COUNT(*) FROM s WHERE lvl = 'PhD'", schema, eng, "sqlite", protected=lambda t, c: True)


def test_key_threshold_is_rewritten_to_a_count_per_entity():
    q = "How many flights have more than 5 bookings?"
    out = S.rewrite_count_threshold("SELECT COUNT(DISTINCT flt_id) FROM bkg WHERE bkg_id > 5", q, _Schema, [], "sqlite")
    assert "HAVING COUNT(*) > 5" in out and "GROUP BY flt_id" in out and "bkg_id" not in out
    kept = "SELECT COUNT(DISTINCT flt_id) FROM bkg WHERE fare > 5"                      # a measure: not provably wrong
    assert S.rewrite_count_threshold(kept, q, _Schema, [], "sqlite") == kept
    assert S.rewrite_count_threshold("SELECT COUNT(DISTINCT flt_id) FROM bkg WHERE bkg_id > 5", "How many flights are there?",
                                     _Schema, [], "sqlite") == "SELECT COUNT(DISTINCT flt_id) FROM bkg WHERE bkg_id > 5"
