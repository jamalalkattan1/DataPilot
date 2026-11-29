"""Root cause RC-1 (banking_cards_benchmark pilot, 2026-11-22): on a wide schema the fixed relationship probe budget was spent on
one-time per-column work (loading every candidate parent's key domain) before most child columns were evaluated, so perfect
same-name references with 100 % coverage (e.g. BL_FEE_TXN.CRD_ID -> CM_CRDMST.CRD_ID) were silently never tested.

The reproduction is synthetic and generic: many tables, each with several unique-looking columns (each one a candidate parent whose
domain costs one probe), and a plain reference to a keyed master table placed late in the search order."""
import os
import random
import sqlite3
import tempfile

from core import db_connector
from core.rag import profiler, relationships as R


def _wide_schema(n_tables=40, seed=5):
    rnd = random.Random(seed)
    p = os.path.join(tempfile.mkdtemp(), "wide.db")
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE card_master (card_id INTEGER PRIMARY KEY, card_label TEXT)")
    con.executemany("INSERT INTO card_master VALUES (?,?)", [(7000000 + i, f"card {i}") for i in range(1, 401)])
    for i in range(n_tables):
        # four unique-looking non-key columns per table: each is an 'observed' candidate parent
        con.execute(f"CREATE TABLE aa_misc_{i:03d} (row_id INTEGER PRIMARY KEY, ref_txt TEXT, stamp_ts TEXT, seq_val INTEGER, "
                    f"uniq_code TEXT)")
        base = rnd.randint(1, 10 ** 6)
        con.executemany(f"INSERT INTO aa_misc_{i:03d} VALUES (?,?,?,?,?)",
                        [(base + r, f"R{i}-{r}-{rnd.random():.6f}", f"2024-01-01 00:{r // 60:02d}:{r % 60:02d}.{i:03d}",
                          base * 10 + r, f"U{i:03d}{r:04d}") for r in range(1, 41)])
    # the reference that must be found: placed last in the search order
    con.execute("CREATE TABLE zz_card_txn (txn_id INTEGER PRIMARY KEY, card_id INTEGER, txn_amt REAL)")
    con.executemany("INSERT INTO zz_card_txn VALUES (?,?,?)",
                    [(r, 7000000 + rnd.randint(1, 400), round(rnd.random() * 100, 2)) for r in range(1, 1201)])
    con.commit()
    con.close()
    eng = db_connector.connect("sqlite", sqlite_path=p)
    sch = db_connector.introspect_schema(eng)
    for t, (cnt, _e) in db_connector.fetch_row_counts(eng, sch).items():
        sch.tables[t]["row_count"] = cnt
    return eng, sch, {t: profiler.profile_table(eng, t, sch.tables[t]) for t in sch.tables}


def _pairs(rels):
    return {(r["child_table"], r["child_column"], r["parent_table"], r["parent_column"]) for r in rels}


WANT = ("zz_card_txn", "card_id", "card_master", "card_id")


def test_reference_late_in_search_order_is_found_when_parents_outnumber_the_budget():
    eng, sch, prof = _wide_schema()
    # the precondition of the original failure: more candidate parents than probes
    assert len(R._parents(eng, sch, prof, R.Budget(0))) > 60
    rels = R.infer_relationships(eng, sch, prof, max_probes=60)
    assert WANT in _pairs(rels)


def test_probe_statistics_are_reported():
    eng, sch, prof = _wide_schema(n_tables=10)
    R.infer_relationships(eng, sch, prof, max_probes=1000)
    st = dict(R.LAST_RUN)
    assert {"probe_budget", "probes_used", "refused", "exhausted", "parents", "children"} <= set(st)
    assert st["probe_budget"] >= 1000 and 0 <= st["probes_used"] <= st["probe_budget"]
    assert st["exhausted"] is (st["refused"] > 0)


def test_a_spent_budget_is_reported_not_silent():
    eng, sch, prof = _wide_schema(n_tables=10)
    R.infer_relationships(eng, sch, prof, max_probes=0)
    # with no per-pair budget the per-column grant can still be spent by pair probes: whatever happens is counted
    st = dict(R.LAST_RUN)
    assert st["exhausted"] is (st["refused"] > 0)
    assert st["probes_used"] <= st["probe_budget"]
