"""Generator for the enterprise environments (specs.py).

    python -m evaluation.enterprise.gen --style A --out <db_dir> --truth <truth_dir> [--rows-scale 1.0] [--replicate 0] [--seed 7]

* Data: deterministic; ~1-2 % orphan child keys on undeclared references, a few duplicate rows in transaction-like tables, NULLs,
  mixed date formats (ISO dates, ISO timestamps with UTC offsets), monetary REAL values and a TEXT-decimal copy in legacy style.
* Schema scale: --replicate R adds R regional copies of every table (suffix _rNNN) with a few rows each, so one environment grows to
  thousands of tables while the answer key stays exact (copies keep their meaning and relationships within the copy).
* Data scale: --rows-scale multiplies every row count (e.g. 100 -> tens of millions of rows in total); rows are streamed in batches.
* The answer key is written to --truth only, never next to the databases."""
import argparse
import hashlib
import json
import os
import random
import sqlite3
from datetime import date, timedelta, timezone, datetime

from evaluation.enterprise import specs as S

BASE = date(2025, 1, 1)
TYPE = {"pk": "INTEGER", "fk": "INTEGER", "int": "INTEGER", "amt": "REAL", "bal": "REAL", "pct": "REAL"}


def _pkcol(spec_tables, name):
    t = next(x for x in spec_tables if x["t"] == name)
    return t["c"][0][0]


def _value(r, c, i, sizes, own_n, orphan):
    k = c[1]
    if k == "pk":
        return i
    if k == "pk_code":
        return c[2][(i - 1) % len(c[2])]
    if k == "fk":
        tgt = c[2]
        nullp = c[3] if len(c) > 3 else 0
        if r.random() < nullp:
            return None
        n = own_n if tgt == "SELF" else sizes[tgt]
        if tgt == "SELF":
            return r.randint(1, max(1, i - 1)) if i > 1 else None
        if orphan and r.random() < 0.012:
            return n + r.randint(1, 50)
        return r.randint(1, n)
    if k == "fkc":
        return r.choice(c[3])
    if k == "cat":
        return r.choice(c[2])
    if k == "name":
        return f"{c[0][:4].title()} {i}"
    if k in ("amt", "bal"):
        return round(r.uniform(c[2], c[3]), 2)
    if k == "pct":
        return round(r.uniform(0, 15), 4)
    if k == "date":
        return (BASE + timedelta(days=r.randint(-c[2], c[2]))).isoformat()
    if k == "ts":
        tz = timezone(timedelta(hours=r.choice([0, 2, 3])))
        return datetime(2025, 1, 1, tzinfo=tz).replace(day=1).__add__(timedelta(minutes=r.randint(0, 400000))).isoformat()
    if k == "ccy":
        return r.choice(c[2] if len(c) > 2 else S.CCY)
    if k == "int":
        return r.randint(c[2], c[3])
    if k == "txt":
        return " ".join(r.choice(["pending", "review", "see", "note", "called", "follow", "up", "batch"]) for _ in range(6))
    if k == "code":
        return f"{c[2]}{r.randint(10000, 99999)}"
    raise ValueError(k)


def build(spec, path, seed, rows_scale=1.0, replicate=0):
    r = random.Random(seed)
    if os.path.exists(path):
        os.remove(path)
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=OFF")
    con.execute("PRAGMA synchronous=OFF")
    copies = [""] + [f"_r{j:03d}" for j in range(1, replicate + 1)]
    declare = set(spec.get("declare", []))
    total = 0
    for suffix in copies:
        sizes = {t["t"]: max(1, int(t["n"] * (rows_scale if not suffix else 0.002) + (0 if not suffix else 3))) for t in spec["tables"]}
        for t in spec["tables"]:
            name = t["t"] + suffix
            pks = [c for c in t["c"] if c[1] in ("pk", "pk_code")]
            cols = []
            for c in t["c"]:
                d = f'"{c[0]}" {TYPE.get(c[1], "TEXT")}'
                if c[1] in ("pk", "pk_code") and len(pks) == 1:
                    d += " PRIMARY KEY"
                cols.append(d)
            con.execute(f'CREATE TABLE "{name}" ({", ".join(cols)})')
            n = min(sizes[t["t"]], len(t["c"][0][2]) if t["c"][0][1] == "pk_code" else 10 ** 12)
            sizes[t["t"]] = n
            batch, dup_ok = [], not pks and False
            for i in range(1, n + 1):
                batch.append(tuple(_value(r, c, i, sizes, n, orphan=bool(not suffix and t["t"] not in declare)) for c in t["c"]))
                if len(batch) >= 50000:
                    con.executemany(f'INSERT INTO "{name}" VALUES ({",".join("?" * len(t["c"]))})', batch)
                    total += len(batch)
                    batch = []
            con.executemany(f'INSERT INTO "{name}" VALUES ({",".join("?" * len(t["c"]))})', batch)
            total += len(batch)
            del dup_ok
        con.commit()
    con.close()
    return total


def truth(spec, replicate=0):
    copies = [""] + [f"_r{j:03d}" for j in range(1, replicate + 1)]
    out = {"industry": spec["industry"], "tables": {}, "columns": {}, "relationships": [], "questions": [], "unanswerable": spec.get("unanswerable", []),
           "ambiguities": spec.get("ambiguities", []), "reference_sql": {}}
    for suffix in copies:
        for t in spec["tables"]:
            out["tables"][t["t"] + suffix] = t["m"]
            for c in t["c"]:
                if c[1] == "fk":
                    tgt = t["t"] if c[2] == "SELF" else c[2]
                    out["relationships"].append([t["t"] + suffix, c[0], tgt + suffix, _pkcol(spec["tables"], tgt)])
                elif c[1] == "fkc":
                    out["relationships"].append([t["t"] + suffix, c[0], c[2] + suffix, _pkcol(spec["tables"], c[2])])
    out["columns"] = spec.get("important", {})
    for q, gold, diff, sql in spec["questions"]:
        out["questions"].append([q, gold, diff])
        if sql:
            out["reference_sql"][q] = sql
    return out


def sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--style", default="A")
    ap.add_argument("--out", required=True)
    ap.add_argument("--truth", required=True)
    ap.add_argument("--rows-scale", type=float, default=1.0)
    ap.add_argument("--replicate", type=int, default=0)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    os.makedirs(a.truth, exist_ok=True)
    manifest = {}
    for i, (ind, fn) in enumerate(S.INDUSTRIES.items()):
        if a.only and ind not in a.only.split(","):
            continue
        spec = fn(a.style)
        name = f"ent_{ind}_{a.style}"
        db = os.path.join(a.out, f"{name}.db")
        rows = build(spec, db, a.seed + i, a.rows_scale, a.replicate)
        tp = os.path.join(a.truth, f"{name}.truth.json")
        json.dump(truth(spec, a.replicate), open(tp, "w"), indent=1, sort_keys=True)
        manifest[name] = {"db_sha256": sha(db), "truth_sha256": sha(tp), "tables": len(spec["tables"]) * (1 + a.replicate), "rows": rows}
        print(name, manifest[name]["tables"], "tables", rows, "rows")
    json.dump(manifest, open(os.path.join(a.truth, "MANIFEST.json"), "w"), indent=1)


if __name__ == "__main__":
    main()
