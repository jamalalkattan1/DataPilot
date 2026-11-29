"""Compact spec -> SQLite generator used for the universal-engine development, validation and holdout sets.

A table spec is {"t": name, "n": rows, "c": [(column, kind, *args)], "m": [meaning keywords], "q": optional}
Kinds: pk | fk(table) | cat(values) | name | amt(lo,hi) | bal(lo,hi) | pct | date(span) | ts | ccy | int(lo,hi) | txt | code(prefix)
Relationships are the fk columns (ground truth). DDL declares foreign keys only for tables listed in `declare`.
Added 2026-11-18 (holdout9; existing kinds unchanged): person (a person's name) | after(col, lo, hi[, null_share]) (a date lo..hi
days after another date column of the row) | seq(col) (1, 2, 3 ... inside each value of another column: a line number), and a
table-level "key": [columns] (composite primary key over the listed columns; duplicate key rows are dropped)."""
import hashlib
import json
import os
import random
import sqlite3
from datetime import date, timedelta

BASE = date(2025, 1, 1)
SQLTYPE = {"pk": "INTEGER", "fk": "INTEGER", "int": "INTEGER", "amt": "REAL", "bal": "REAL", "pct": "REAL", "seq": "INTEGER"}
FIRST = ["Lina", "Omar", "Sara", "Yousef", "Maya", "Karim", "Nadia", "Tariq", "Hana", "Rami", "Dana", "Fadi", "Leila", "Samir", "Rana",
         "Ziad", "Noor", "Basel", "Huda", "Adam", "Elena", "Marco", "Grace", "Victor", "Iris", "Paul", "Mona", "Hugo", "Alice", "Ivan"]
LAST = ["Haddad", "Khoury", "Nasser", "Saleh", "Rahman", "Fischer", "Moreau", "Rossi", "Novak", "Silva", "Okafor", "Tanaka", "Larsen",
        "Costa", "Weber", "Ibrahim", "Mansour", "Aziz", "Bauer", "Duarte"]


def build_db(path, spec, seed):
    r = random.Random(seed)
    if os.path.exists(path):
        os.remove(path)
    con = sqlite3.connect(path)
    sizes = {t["t"]: t["n"] for t in spec["tables"]}
    declare = set(spec.get("declare", []))
    for t in spec["tables"]:
        cols = []
        pks = [c for c in t["c"] if c[1] == "pk"]
        for c in t["c"]:
            decl = f'"{c[0]}" {SQLTYPE.get(c[1], "TEXT")}'
            if c[1] == "pk" and len(pks) == 1 and not t.get("key"):
                decl += " PRIMARY KEY"
            if c[1] == "fk" and t["t"] in declare:
                decl += f' REFERENCES "{c[2]}"'
            cols.append(decl)
        if t.get("key"):
            cols.append("PRIMARY KEY (" + ",".join(f'"{c}"' for c in t["key"]) + ")")
        elif len(pks) > 1:
            cols.append("PRIMARY KEY (" + ",".join(f'"{c[0]}"' for c in pks) + ")")
        con.execute(f'CREATE TABLE "{t["t"]}" ({", ".join(cols)})')
    for t in spec["tables"]:
        rows, seqs, seen = [], {}, set()
        names = [c[0] for c in t["c"]]
        for i in range(1, t["n"] + 1):
            row = []
            for c in t["c"]:
                k = c[1]
                if k == "pk":
                    row.append(i)
                elif k == "fk":
                    row.append(None if (len(c) > 3 and r.random() < c[3]) else r.randint(1, sizes[c[2]]))
                elif k == "cat":
                    row.append(r.choice(c[2]))
                elif k == "name":
                    row.append(f"{c[0][:4]} {i}")
                elif k in ("amt", "bal"):
                    row.append(round(r.uniform(c[2], c[3]), 2))
                elif k == "pct":
                    row.append(round(r.uniform(0, 15), 3))
                elif k == "date":
                    row.append((BASE + timedelta(days=r.randint(-c[2], c[2]))).isoformat())
                elif k == "ts":
                    row.append((BASE + timedelta(days=r.randint(0, 300))).isoformat() + f" {r.randint(0, 23):02d}:{r.randint(0, 59):02d}:00")
                elif k == "ccy":
                    row.append(r.choice(c[2] if len(c) > 2 else ["JOD", "USD", "EUR"]))
                elif k == "int":
                    row.append(r.randint(c[2], c[3]))
                elif k == "txt":
                    row.append(" ".join(r.choice(["pending", "review", "see", "note", "customer", "called", "follow", "up", "item"]) for _ in range(6)))
                elif k == "code":
                    row.append(f"{c[2]}{r.randint(1000, 9999)}")
                elif k == "person":
                    row.append(f"{r.choice(FIRST)} {r.choice(LAST)}")
                elif k == "after":
                    base = row[names.index(c[2])]
                    if base is None or (len(c) > 5 and r.random() < c[5]):
                        row.append(None)
                    else:
                        row.append((date.fromisoformat(base[:10]) + timedelta(days=r.randint(c[3], c[4]))).isoformat())
                elif k == "seq":
                    g = row[names.index(c[2])]
                    seqs[g] = seqs.get(g, 0) + 1
                    row.append(seqs[g])
                else:
                    raise ValueError(k)
            if t.get("key"):
                kv = tuple(row[names.index(x)] for x in t["key"])
                if kv in seen:
                    continue
                seen.add(kv)
            rows.append(tuple(row))
        con.executemany(f'INSERT INTO "{t["t"]}" VALUES ({",".join("?" * len(t["c"]))})', rows)
    con.commit()
    con.close()


def truth_of(spec):
    rels = []
    for t in spec["tables"]:
        for c in t["c"]:
            if c[1] == "fk":
                rels.append([t["t"], c[0], c[2], next(x[0] for tt in spec["tables"] if tt["t"] == c[2] for x in tt["c"] if x[1] == "pk")])
    # truth v2 (cycle 2): every column's generator kind, the label for column-role accuracy/recall (evaluation only)
    kinds = {f"{t['t']}.{c[0]}": c[1] for t in spec["tables"] for c in t["c"]}
    return {"tables": {t["t"]: t["m"] for t in spec["tables"]}, "columns": spec.get("important", {}), "relationships": rels,
            "questions": spec["questions"], "industry": spec.get("industry", "unknown"), "column_kinds": kinds}


def sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def build_set(specs, out, seed0):
    os.makedirs(out, exist_ok=True)
    manifest = {}
    for i, (name, spec) in enumerate(specs.items()):
        db = os.path.join(out, f"{name}.db")
        build_db(db, spec, seed0 + i)
        tp = os.path.join(out, f"{name}.truth.json")
        json.dump(truth_of(spec), open(tp, "w"), indent=1, sort_keys=True)
        manifest[name] = {"db_sha256": sha(db), "truth_sha256": sha(tp)}
    json.dump(manifest, open(os.path.join(out, "MANIFEST.json"), "w"), indent=1)
    return manifest
