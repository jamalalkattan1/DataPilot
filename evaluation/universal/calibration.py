"""Empirical calibration of table-meaning states against ground truth (dev + validation results)."""
import collections
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
rows = collections.defaultdict(lambda: [0, 0])
for name in sys.argv[1:] or ["dev", "validation"]:
    r = json.load(open(os.path.join(HERE, "results", f"{name}.json")))
    for db in r["databases"].values():
        for t in db["table_meaning"]["detail"]:
            st = t["state"] or "none"
            rows[st][0] += 1
            rows[st][1] += bool(t["hit"])
out = {k: {"n": n, "correct": c, "accuracy_pct": round(100 * c / n, 1)} for k, (n, c) in sorted(rows.items())}
print(json.dumps(out, indent=1))
json.dump(out, open(os.path.join(HERE, "results", "calibration.json"), "w"), indent=1)
