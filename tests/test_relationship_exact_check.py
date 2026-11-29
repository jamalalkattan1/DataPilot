"""Exact referential evidence for inferred relationships (no declared foreign keys): orphans that a distinct-value sample misses,
true coverage, duplicates and cardinality - the m_ledger2.v2_id -> cm_r1.v2_id situation from the messy benchmark."""
import sqlite3

from core import db_connector
from core.rag import profiler, relationships


def _db(path):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE m_ord (v2_id INTEGER PRIMARY KEY, amt REAL)")
    c.execute("CREATE TABLE cm_x (row_no INTEGER, v2_id INTEGER, pct REAL)")
    c.executemany("INSERT INTO m_ord VALUES (?, ?)", [(20000 + i, i * 1.5) for i in range(1, 1001)])
    rows = [(i, 20000 + (i % 400) + 1, 0.1) for i in range(1, 801)]          # 400 parents referenced, each twice
    rows += [(900 + i, 30000 + i, 0.1) for i in range(1, 21)]                # 20 orphans, outside the parent range, at the end
    c.executemany("INSERT INTO cm_x VALUES (?, ?, ?)", rows)
    c.commit()
    c.close()


def test_exact_check_reports_orphans_coverage_and_cardinality(tmp_path):
    path = str(tmp_path / "m.db")
    _db(path)
    engine = db_connector.connect("sqlite", sqlite_path=path)
    schema = db_connector.introspect_schema(engine)
    try:
        profiles = {t: profiler.profile_table(engine, t, info) for t, info in schema.tables.items()}
        rels = relationships.infer_relationships(engine, schema, profiles)
    finally:
        db_connector.dispose_engine(engine)
    rel = next(r for r in rels if r["child_table"] == "cm_x" and r["child_column"] == "v2_id")
    assert rel["parent_table"] == "m_ord" and rel["cardinality"] == "many-to-one"
    ex = rel["validation"]["exact_check"]
    assert ex["child_rows_checked"] == 820 and ex["orphan_rows"] == 20 and ex["orphan_values"] == 20
    assert ex["child_distinct"] == 420 and ex["duplicate_child_values"] == 400
    assert abs(ex["row_containment"] - 800 / 820) < 1e-3 and abs(ex["coverage"] - 0.4) < 1e-3
    assert rel["containment"] == ex["row_containment"]
    assert rel["tier"] != "strong" and rel["financial_use_allowed"] is False and any("orphan" in r for r in rel["risks"])
    assert rel.get("structural_only") is True
    assert not any("fills 0%" in e for e in rel["evidence"])
    assert any("orphan" in e for e in rel["data_quality"]) and any("400 rows repeat" in e for e in rel["data_quality"])


def test_strong_label_is_consistent_with_financial_flag():
    rec = {"kind": "inferred", "child_table": "a", "child_column": "b_id", "parent_table": "b", "parent_column": "id",
           "confidence": 0.9, "containment": 1.0, "evidence": ["name evidence: identical column name"], "provenance": {"mode": "named"}}
    out = relationships.classify_relationship(rec)
    assert out["tier"] == "strong" and out["financial_use_allowed"] is True
    assert "required for financial use" not in out["approval_status"]
