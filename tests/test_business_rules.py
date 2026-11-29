

def test_concurrent_first_use_does_not_race_the_schema_migration(tmp_path, monkeypatch):
    """Several requests opening the registry at the same moment (first use after start, or an old registry being migrated) must
    not fail with 'duplicate column name' (seen in the cycle-5 regression under concurrent users)."""
    import sqlite3
    import threading
    from config import Config
    from core import business_rules
    p = str(tmp_path / "old_rules.db")
    c = sqlite3.connect(p)   # an old-format registry that every opener will try to migrate
    c.execute("CREATE TABLE business_rules (id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, connection_key TEXT NOT NULL,"
              " name TEXT NOT NULL, definition TEXT NOT NULL, tables TEXT DEFAULT '[]', version INTEGER NOT NULL, status TEXT NOT NULL,"
              " created_by INTEGER, created_at TEXT, previous_id INTEGER)")
    c.commit()
    c.close()
    errors = []
    barrier = threading.Barrier(8)

    def open_store():
        try:
            barrier.wait()
            business_rules.RuleStore(p)          # direct construction: the migration itself must tolerate the race
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))
    threads = [threading.Thread(target=open_store) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    monkeypatch.setattr(Config, "BUSINESS_RULES_DB_PATH", str(tmp_path / "fresh.db"))
    monkeypatch.setattr(business_rules, "_store", None)
    stores = []
    barrier2 = threading.Barrier(8)
    threads = [threading.Thread(target=lambda: (barrier2.wait(), stores.append(business_rules.get_store()))) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len({id(s) for s in stores}) == 1      # one shared store
