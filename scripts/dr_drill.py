"""Disaster-recovery drill: build state, back it up (SQLite online backup + checksums), destroy it, restore, verify, time each phase.
    python scripts/dr_drill.py [out_json]
Scope: single-node SQLite stores. Off-site copy, encryption of backups and PostgreSQL PITR are deployment responsibilities (not exercised)."""
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
W = tempfile.mkdtemp(prefix="dr_")
DATA, BACKUP = os.path.join(W, "data"), os.path.join(W, "backup")
os.makedirs(DATA), os.makedirs(BACKUP)
FILES = {"app": "app.db", "audit": "audit.db", "feedback": "fb.db", "vector": "vec.db"}
os.environ.update({"DATAPILOT_APP_DB": os.path.join(DATA, "app.db"), "AUDIT_DB_PATH": os.path.join(DATA, "audit.db"),
                   "AUDIT_LOG_PATH": os.path.join(DATA, "audit.jsonl"), "FEEDBACK_DB_PATH": os.path.join(DATA, "fb.db"),
                   "VECTOR_STORE_PATH": os.path.join(DATA, "vec.db"), "DATAPILOT_MASTER_KEY": "drill-master-key-A", "LLM_PROVIDER": "none",
                   "EMBEDDING_PROVIDER": "local"})

import dotenv  # noqa: E402

dotenv.load_dotenv = lambda *a, **k: False  # keep the drill's isolated paths; a local .env would override them
from core import audit, crypto_utils, feedback, rbac  # noqa: E402
from core.auth import authenticate_user, register_user  # noqa: E402
from models import SavedConnection, get_session, init_db  # noqa: E402

init_db()

T = {}


def timed(name):
    class Ctx:
        def __enter__(self):
            self.t = time.perf_counter()

        def __exit__(self, *a):
            T[name] = round(time.perf_counter() - self.t, 3)
    return Ctx()


def sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def main(out):
    checks = {}
    tid = rbac.create_tenant("dr", "DR Bank")
    u = register_user("drill", "drill@example.com", "password123")
    rbac.add_user_to_tenant(u.id, tid, ["data_analyst"])
    db = get_session()
    db.add(SavedConnection(user_id=u.id, tenant_id=tid, name="c", db_type="postgresql", host="h", database="d", username="u",
                           encrypted_password=crypto_utils.encrypt("s3cret-pw", tenant_id=tid)))
    db.commit()
    db.close()
    for i in range(200):
        audit.record("query", user_id=u.id, tenant_id=tid, outcome="ok", n=i)
    store = feedback.get_store()
    store.add_memory(-tid, f"tenant:{tid}", kind="terminology", subject="balance", payload={"text": "balance means ledger balance"}, schema=None, provenance={})
    sqlite3.connect(os.environ["VECTOR_STORE_PATH"]).executescript("CREATE TABLE IF NOT EXISTS t(x); INSERT INTO t VALUES (1);")
    before = {k: sha(os.path.join(DATA, f)) for k, f in FILES.items() if os.path.exists(os.path.join(DATA, f))}
    pre_verify = audit.verify(all_tenants=True)

    with timed("backup_seconds"):
        manifest = {}
        for k, f in FILES.items():
            src = os.path.join(DATA, f)
            if not os.path.exists(src):
                continue
            s, d = sqlite3.connect(src), sqlite3.connect(os.path.join(BACKUP, f))
            s.backup(d)
            d.close(), s.close()
            manifest[f] = sha(os.path.join(BACKUP, f))
        json.dump(manifest, open(os.path.join(BACKUP, "MANIFEST.json"), "w"))

    with timed("disaster_seconds"):
        from models import _engine
        _engine.dispose()
        for f in os.listdir(DATA):
            os.remove(os.path.join(DATA, f))
    checks["data_gone"] = not os.path.exists(os.path.join(DATA, "app.db"))

    with timed("restore_seconds"):
        m = json.load(open(os.path.join(BACKUP, "MANIFEST.json")))
        for f, digest in m.items():
            assert sha(os.path.join(BACKUP, f)) == digest, f"backup {f} corrupt"
            shutil.copy2(os.path.join(BACKUP, f), os.path.join(DATA, f))

    with timed("verification_seconds"):
        v = audit.verify(all_tenants=True)
        checks["audit_chain_verifies_after_restore"] = v["ok"] and v["checked"] == pre_verify["checked"]
        checks["login_works"] = authenticate_user("drill", "password123").username == "drill"
        db = get_session()
        enc = db.query(SavedConnection).first().encrypted_password
        db.close()
        checks["encrypted_secret_decrypts_with_original_key"] = crypto_utils.decrypt(enc, tenant_id=tid) == "s3cret-pw"
        checks["learning_memory_restored"] = len(feedback.get_store().list_memory(-tid, f"tenant:{tid}")) == 1

    os.environ["DATAPILOT_MASTER_KEY"] = "some-other-key"
    try:
        crypto_utils.decrypt(enc, tenant_id=tid)
        checks["key_loss_is_detected"] = False
    except Exception:  # noqa: BLE001
        checks["key_loss_is_detected"] = True
    os.environ["DATAPILOT_MASTER_KEY"], os.environ["DATAPILOT_MASTER_KEY_PREVIOUS"] = "drill-master-key-B", "drill-master-key-A"
    checks["rotated_key_with_previous_still_decrypts"] = crypto_utils.decrypt(enc, tenant_id=tid) == "s3cret-pw"

    # tamper test on the restored audit chain
    con = sqlite3.connect(os.environ["AUDIT_DB_PATH"])
    checks["append_only_trigger_blocks_plain_update"] = False
    try:
        con.execute("UPDATE audit_events SET payload = payload WHERE seq = 1")
    except sqlite3.IntegrityError:
        checks["append_only_trigger_blocks_plain_update"] = True
    for (trg,) in con.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
        con.execute(f"DROP TRIGGER {trg}")
    con.execute("UPDATE audit_events SET payload = replace(payload, '\"outcome\"', '\"outcxme\"') WHERE seq = (SELECT MAX(seq) FROM audit_events WHERE payload LIKE '%\"outcome\"%')")
    con.commit(), con.close()
    checks["tampering_detected_after_restore"] = not audit.verify(all_tenants=True)["ok"]

    res = {"timings": T, "rto_total_seconds": round(T["restore_seconds"] + T["verification_seconds"], 3), "checks": checks, "passed": all(checks.values()),
           "data_files": {k: os.path.getsize(os.path.join(BACKUP, f)) for k, f in FILES.items() if os.path.exists(os.path.join(BACKUP, f))},
           "scope": "single-node SQLite stores, synthetic small dataset; sizes/timings do not extrapolate to production volumes",
           "not_exercised": ["off-site replication", "backup encryption", "PostgreSQL/MySQL PITR", "HSM/KMS key recovery"]}
    json.dump(res, open(out, "w"), indent=1)
    print(json.dumps(res, indent=1))
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "docs", "evidence", "dr_drill.json")))
