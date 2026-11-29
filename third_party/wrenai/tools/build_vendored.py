"""Builds core/planning/date_windows.py from the verbatim WrenAI copies in third_party/wrenai/6e8ac818/.

Exact source text of each listed symbol is cut out by AST line range (decorators included) and written unchanged; only the
enclosing class name, the module header and the imports are DATAPILOT's. Re-running this script reproduces the file.
    python third_party/wrenai/tools/build_vendored.py
"""
import ast
import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
SRC = os.path.join(ROOT, "third_party", "wrenai", "6e8ac818")
OUT = os.path.join(ROOT, "core", "planning", "date_windows.py")

AGENT_SQL_CONSTANTS = ["DATE_TYPE", "DATE_LITERAL", "TEMPORAL_CASTS", "BOUNDS", "FLIPPED"]
ADHOC_METHODS = ["_date_windows", "_every_read_bounded", "_key", "_windows_keep_rows_of", "_effective_partition",
                 "_conditions", "_unfiltered_by", "_conjuncts", "_is_null_check", "_is_join_key", "_date_column",
                 "_date_refs", "_columns_read", "_bounds_of", "_literal", "_tighten", "_window"]
READ_ONLY_FUNCS = ["_identifier_key", "_cte_matches", "_visible_cte_source", "consumed_scopes"]
SERVICE_ITEMS = ["PERIOD_FIELDS", "applied_period"]
# sqlglot API rename between upstream's locked version (29.0.1, core/wren/uv.lock) and DATAPILOT's pinned 30.22.0:
# ``Scope.union_scopes`` is ``Scope.set_operation_scopes``. Applied as an exact textual rename (modification 4).
RENAMES = [(".union_scopes", ".set_operation_scopes")]


def apply_renames(text):
    counts = {}
    for old, new in RENAMES:
        counts[old] = text.count(old)
        text = text.replace(old, new)
    return text, counts


def load(name):
    text = open(os.path.join(SRC, name), encoding="utf-8").read()
    return text, text.splitlines(keepends=True), ast.parse(text)


def segment(lines, node):
    start = min([d.lineno for d in getattr(node, "decorator_list", [])] + [node.lineno])
    return "".join(lines[start - 1:node.end_lineno]), start, node.end_lineno


def top(tree, name):
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name == name:
            return n
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in n.targets):
            return n
    raise KeyError(name)


def main():
    a_text, a_lines, a_tree = load("agent_sql.py")
    r_text, r_lines, r_tree = load("read_only.py")
    s_text, s_lines, s_tree = load("agent_service.py")
    adhoc = top(a_tree, "AdHocSQL")
    methods = {n.name: n for n in adhoc.body if isinstance(n, ast.FunctionDef)}
    parts, provenance = [], []
    for name in AGENT_SQL_CONSTANTS:
        seg, s, e = segment(a_lines, top(a_tree, name))
        parts.append(seg)
        provenance.append(f"agent_sql.py:{s}-{e} {name}")
    for name in READ_ONLY_FUNCS:
        seg, s, e = segment(r_lines, top(r_tree, name))
        parts.append("\n\n" + seg)
        provenance.append(f"read_only.py:{s}-{e} {name}")
    for name in SERVICE_ITEMS:
        seg, s, e = segment(s_lines, top(s_tree, name))
        parts.append("\n\n" + seg)
        provenance.append(f"agent_service.py:{s}-{e} {name}")
    body = []
    for name in ADHOC_METHODS:
        seg, s, e = segment(a_lines, methods[name])
        body.append(seg)
        provenance.append(f"agent_sql.py:{s}-{e} AdHocSQL.{name}")
    header = f'''"""Date-window reading of SQL statements — adapted from WrenAI (Apache License 2.0).

Portions Copyright 2024 Canner, Inc. Licensed under the Apache License, Version 2.0 (the "License"); you may not use this
file except in compliance with the License. A copy of the License is in third_party/wrenai/6e8ac818/LICENSE-APACHE-2.0 and at
http://www.apache.org/licenses/LICENSE-2.0. Distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND.

Upstream: https://github.com/Canner/WrenAI, main @ 6e8ac818d443eb3a42bd58f63b564a4b459c2da6 (core/wren, wrenai 0.18.0);
verbatim copies and blob SHAs in third_party/wrenai/6e8ac818/ (SOURCES.txt).

MODIFIED by DATAPILOT (2026-11-12), and only in these ways:
  1. The listed AdHocSQL methods are placed in the class ``DateWindowReader``, constructed from ``date_columns`` and
     ``primary_keys`` (the only AdHocSQL state they use); the rest of AdHocSQL (MDL project, views, cubes, rules) is not taken.
  2. The upstream bodies refer to the class by its upstream name (``AdHocSQL._conjuncts``); the module alias
     ``AdHocSQL = DateWindowReader`` keeps those bodies unchanged.
  3. Module docstring, imports and this header are DATAPILOT's. Every symbol below the header is upstream source text.
  4. sqlglot API rename only: upstream is locked to sqlglot 29.0.1 (core/wren/uv.lock), DATAPILOT pins 30.22.0, where
     ``Scope.union_scopes`` is named ``Scope.set_operation_scopes``; every ``.union_scopes`` is renamed (count below).
     Nothing else in any body is changed; tests/test_date_windows_upstream.py asserts this (AST equality with the verbatim
     copies after this rename).
Generated by third_party/wrenai/tools/build_vendored.py. Do not edit by hand.

Provenance (upstream file:lines symbol):
''' + "".join(f"  {p}\n" for p in provenance) + '''"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, time

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, ScopeType

'''
    cls = ("\n\nclass DateWindowReader:\n"
           "    \"\"\"The date-window methods of WrenAI ``AdHocSQL`` (see the module header).\"\"\"\n\n"
           "    def __init__(self, date_columns, primary_keys):\n"
           "        self.date_columns = frozenset(date_columns)\n"
           "        self.primary_keys = dict(primary_keys)\n\n")
    code = "\n".join(p.rstrip("\n") + "\n" for p in parts) + cls + "\n".join(body)
    code, counts = apply_renames(code)
    header = header.replace("Provenance (upstream", f"Renames applied (modification 4): {counts}\n\nProvenance (upstream")
    out = header + code + \
        "\n\n# Upstream method bodies name their class AdHocSQL (modification 2).\nAdHocSQL = DateWindowReader\n"
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    open(OUT, "w", encoding="utf-8", newline="\n").write(out)
    print(OUT, len(out.splitlines()), "lines; renames", counts)
    for p in provenance:
        print(" ", p)


if __name__ == "__main__":
    main()
