"""Table and column interpretations must not depend on the interpreter's hash seed (set iteration order): the same database must
always be read the same way, with Industry Packs on and off."""
import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DBS = [os.path.join(ROOT, "evaluation", "universal", "data", "dev", "dev_logistics.db"),
       os.path.join(ROOT, "evaluation", "universal", "data", "dev", "dev_retail.db")]

CODE = """
import json, sys
from core import db_connector
from core.rag import profiler, relationships, semantics
from config import Config
eng = db_connector.connect("sqlite", sqlite_path=sys.argv[1])
schema = db_connector.introspect_schema(eng)
for t, (n, _e) in db_connector.fetch_row_counts(eng, schema).items():
    schema.tables[t]["row_count"] = n
prof = {t: profiler.profile_table(eng, t, schema.tables[t], sample_rows=Config.INDEX_SAMPLE_ROWS, collect_values=Config.INDEX_SAMPLE_VALUES,
                                  minmax_max_rows=Config.INDEX_MINMAX_MAX_ROWS) for t in schema.tables}
rels = relationships.declared_relationships(schema) + relationships.infer_relationships(eng, schema, prof)
sem, _ = semantics.build_semantics(schema, prof, list(schema.tables), {}, use_llm=False, relationships=rels)
out = {t: [v["table"]["meaning"], v["table"]["confidence"], sorted((c, x["meaning"], x["role"]) for c, x in v["columns"].items())]
       for t, v in sorted(sem.items())}
print(json.dumps({"sem": out, "rels": sorted((r["child_table"], r["child_column"], r["parent_table"], r["parent_column"]) for r in rels)}))
"""


def _run(db, seed, packs_off):
    env = dict(os.environ, PYTHONHASHSEED=str(seed), LLM_PROVIDER="none")
    if packs_off:
        env["DATAPILOT_DISABLE_INDUSTRY_PACKS"] = "1"
    r = subprocess.run([sys.executable, "-c", CODE, db], cwd=ROOT, env=env, capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr[-2000:]
    return r.stdout.strip().splitlines()[-1]


@pytest.mark.skipif(not all(os.path.exists(d) for d in DBS), reason="evaluation data not shipped in this install")
@pytest.mark.parametrize("packs_off", [False, True])
def test_same_reading_under_different_hash_seeds(packs_off, tmp_path):
    for db in DBS:
        copy = tmp_path / os.path.basename(db)
        shutil.copy(db, copy)
        outs = {_run(str(copy), seed, packs_off) for seed in (1, 4, 977)}
        assert len(outs) == 1, f"{os.path.basename(db)} is read differently depending on the hash seed"
