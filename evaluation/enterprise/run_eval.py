"""Scores DataPilot on the enterprise environments: python -m evaluation.enterprise.run_eval <db_dir> <truth_dir> [out.json]"""
import json
import os
import sys
import tempfile

from evaluation.holdout import run_holdout as rh
from evaluation.universal import run_set


def main(db_dir, truth_dir, out=None):
    manifest = json.load(open(os.path.join(truth_dir, "MANIFEST.json")))
    res = {n: rh.score_db(n, tempfile.mkdtemp(), db_dir, truth_dir) for n in manifest}
    agg = run_set.aggregate(res)
    if out:
        json.dump({"summary": agg, "databases": res}, open(out, "w"), indent=1, default=str)
    return agg, res


if __name__ == "__main__":
    agg, res = main(*sys.argv[1:4])
    print(json.dumps(agg, indent=1))
    for n, db in res.items():
        for t in db["table_meaning"]["detail"]:
            if not t["hit"]:
                print("TABLE", n, t["table"], "|", t["meaning"], "|", t["state"], "| CONF-WRONG" if t["confidently_wrong"] else "")
        for c in db["important_columns"]["detail"]:
            if not c["hit"]:
                print("COL", n, c)
        for r in db["retrieval"]["detail"]:
            if not r["all_required"]:
                print("RETR", n, r["question"], "missing", r["missing"])
        print("REL", n, "missed", db["relationships"]["missed"], "extra", db["relationships"]["extra"])
