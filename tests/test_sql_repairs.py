"""Final phase (2026-11-18): deterministic repairs whose intent is provable (core/sql_repairs.py). Databases are built here."""
import sqlite3

from core import db_connector, sql_repairs as X


def _db(tmp_path):
    p = tmp_path / "r.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE clinic (clinic_id INTEGER PRIMARY KEY, city TEXT);
        CREATE TABLE doctor (doctor_id INTEGER PRIMARY KEY, clinic_id INTEGER, doc_name TEXT, specialty TEXT);
        CREATE TABLE visit (visit_id INTEGER PRIMARY KEY, attending INTEGER, room INTEGER);
        CREATE TABLE invoice (invoice_id INTEGER PRIMARY KEY, visit_id INTEGER, amount REAL);
        CREATE TABLE ward (ward_id INTEGER PRIMARY KEY, clinic_id INTEGER);
        INSERT INTO clinic VALUES (1, 'AMMAN'), (2, 'IRBID');
        INSERT INTO doctor VALUES (1, 1, 'A', 'X'), (2, 2, 'B', 'Y');
        INSERT INTO visit VALUES (1, 1, 1), (2, 2, 1), (3, 2, 2);
        INSERT INTO invoice VALUES (1, 1, 10), (2, 2, 20), (3, 3, 5);
        INSERT INTO ward VALUES (1, 1);
    """)
    con.commit()
    con.close()
    eng = db_connector.connect("sqlite", sqlite_path=str(p))
    rels = [("doctor", "clinic_id", "clinic", "clinic_id"), ("visit", "attending", "doctor", "doctor_id"),
            ("invoice", "visit_id", "visit", "visit_id")]
    return eng, db_connector.introspect_schema(eng), rels


def test_skipped_bridge_tables_are_added_along_the_established_path(tmp_path):
    eng, schema, rels = _db(tmp_path)
    sql = "SELECT c.city, SUM(i.amount) FROM clinic c JOIN invoice i ON c.clinic_id = i.clinic_id GROUP BY c.city"
    out = X.rebuild_join_path(sql, schema, rels, "sqlite")
    assert "visit" in out and "doctor" in out
    with eng.connect() as conn:
        assert sorted(conn.exec_driver_sql(out).fetchall()) == [("AMMAN", 10.0), ("IRBID", 25.0)]


def test_valid_joins_and_unprovable_paths_are_left_alone(tmp_path):
    eng, schema, rels = _db(tmp_path)
    ok = "SELECT d.specialty, COUNT(*) FROM visit v JOIN doctor d ON d.doctor_id = v.attending GROUP BY d.specialty"
    assert X.rebuild_join_path(ok, schema, rels, "sqlite") == ok
    # ward has no established relationship: nothing is invented
    bad = "SELECT w.ward_id, SUM(i.amount) FROM ward w JOIN invoice i ON w.ward_id = i.ward_id GROUP BY w.ward_id"
    assert X.rebuild_join_path(bad, schema, rels, "sqlite") == bad
    outer = "SELECT c.city, SUM(i.amount) FROM clinic c LEFT JOIN invoice i ON c.clinic_id = i.clinic_id GROUP BY c.city"
    assert X.rebuild_join_path(outer, schema, rels, "sqlite") == outer


def test_a_joined_table_is_never_dropped(tmp_path):
    # dropping an inner-joined table changes the rows: such a query is left to validation and repair
    eng, schema, rels = _db(tmp_path)
    sql = "SELECT COUNT(*) FROM invoice i JOIN ward w ON i.invoice_id = w.ward_id WHERE i.amount > 6"
    assert X.rebuild_join_path(sql, schema, rels, "sqlite") == sql


def test_ranking_returns_the_requested_entities_only():
    q = "Which 3 doctors generated the highest total invoiced amount?"
    sql = "SELECT d.doc_name, SUM(i.amount) AS total FROM doctor d JOIN visit v ON v.attending = d.doctor_id JOIN invoice i " \
          "ON i.visit_id = v.visit_id GROUP BY d.doc_name ORDER BY total DESC LIMIT 3"
    out = X.rank_projection(sql, q)
    assert out.startswith("SELECT d.doc_name FROM") and "ORDER BY SUM(i.amount) DESC" in out
    assert X.rank_projection(sql, "Which 3 doctors generated the highest invoiced amount, and how much did each generate?") == sql
    assert X.rank_projection(sql, "Total invoiced amount per doctor") == sql


def test_record_labels_grouped_next_to_the_requested_dimension_are_removed(tmp_path):
    eng, schema, rels = _db(tmp_path)
    sql = "SELECT doc_name, specialty, COUNT(*) FROM doctor JOIN visit ON visit.attending = doctor.doctor_id GROUP BY doc_name, specialty"
    out = X.drop_extra_grouping(sql, "How many visits did each doctor specialty handle?", schema)
    assert "doc_name" not in out and "GROUP BY specialty" in out
    both = "SELECT doc_name, specialty, COUNT(*) FROM doctor GROUP BY doc_name, specialty"
    assert X.drop_extra_grouping(both, "Visits per doctor name and specialty", schema) == both


def test_key_beside_its_label_leaves_the_select_list_only(tmp_path):
    eng, schema, rels = _db(tmp_path)
    sql = "SELECT d.doctor_id, d.doc_name, COUNT(*) FROM doctor d JOIN visit v ON v.attending = d.doctor_id GROUP BY d.doctor_id, d.doc_name"
    out = X.drop_key_beside_label(sql, "How many visits did each doctor have?", schema, rels)
    assert out.startswith("SELECT d.doc_name, COUNT(*)") and "GROUP BY d.doctor_id, d.doc_name" in out
    assert X.drop_key_beside_label(sql, "Show each doctor's id, name and visit count", schema, rels) == sql


def test_count_of_entities_not_of_their_records():
    sql = "SELECT COUNT(*) FROM visit WHERE attending IN (SELECT attending FROM visit GROUP BY attending HAVING COUNT(*) > 1)"
    out = X.count_entities_not_records(sql, "How many doctors have more than 1 visit?", None)
    assert out.startswith("SELECT COUNT(DISTINCT attending)")
    assert X.count_entities_not_records(sql, "How many visits belong to doctors with more than 1 visit?", None) == sql


def test_an_invented_column_is_not_routed_to_an_unrelated_table(tmp_path):
    # 'room' exists only on visit, which the query does not use: the model invented doctor.room. Routing to visit would answer a
    # different question, so the SQL is left to validation (whose 'unknown column' message drives the repair).
    eng, schema, rels = _db(tmp_path)
    sql = "SELECT c.city, SUM(d.room) FROM clinic c JOIN doctor d ON d.clinic_id = c.clinic_id GROUP BY c.city"
    assert X.rebuild_join_path(sql, schema, rels, "sqlite") == sql
