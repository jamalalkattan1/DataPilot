"""I1 / AC-I1-1: the vendored WrenAI code is the upstream code.

* every verbatim copy in third_party/wrenai/6e8ac818/ still has the git blob SHA recorded in SOURCES.txt;
* every symbol taken into core/planning/date_windows.py is AST-equal to the upstream symbol after the one documented
  sqlglot rename (modification 4), and the module adds nothing else besides the documented class shell and alias.
"""
import ast
import hashlib
import os
import re

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "third_party", "wrenai", "6e8ac818")
VENDORED = os.path.join(ROOT, "core", "planning", "date_windows.py")

import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "build_vendored", os.path.join(ROOT, "third_party", "wrenai", "tools", "build_vendored.py"))
build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build)


def _blob_sha(path):
    data = open(path, "rb").read()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest(), len(data)


def _recorded():
    rows = {}
    for line in open(os.path.join(SRC, "SOURCES.txt"), encoding="utf-8"):
        m = re.match(r"^([0-9a-f]{40})\s+(\d+)\s+\S+\s+(\S+)\s*$", line)
        if m:
            rows[m.group(3)] = (m.group(1), int(m.group(2)))
    return rows


def test_verbatim_copies_match_the_recorded_blob_shas():
    rows = _recorded()
    assert set(rows) == {"agent_sql.py", "read_only.py", "agent_service.py", "test_agent_sql.py", "LICENSE",
                         "LICENSE-APACHE-2.0"}
    for name, (sha, size) in rows.items():
        assert _blob_sha(os.path.join(SRC, name)) == (sha, size), name


def _top(tree, name):
    return build.top(tree, name)


def _upstream_symbols():
    out = {}
    a = ast.parse(open(os.path.join(SRC, "agent_sql.py"), encoding="utf-8").read())
    r = ast.parse(open(os.path.join(SRC, "read_only.py"), encoding="utf-8").read())
    s = ast.parse(open(os.path.join(SRC, "agent_service.py"), encoding="utf-8").read())
    for n in build.AGENT_SQL_CONSTANTS:
        out[n] = _top(a, n)
    for n in build.READ_ONLY_FUNCS:
        out[n] = _top(r, n)
    for n in build.SERVICE_ITEMS:
        out[n] = _top(s, n)
    adhoc = _top(a, "AdHocSQL")
    methods = {m.name: m for m in adhoc.body if isinstance(m, ast.FunctionDef)}
    for n in build.ADHOC_METHODS:
        out["AdHocSQL." + n] = methods[n]
    return out


def _renamed_dump(node):
    text = ast.unparse(node)
    text, _ = build.apply_renames(text)
    return ast.dump(ast.parse(text))


def _vendored_symbols():
    tree = ast.parse(open(VENDORED, encoding="utf-8").read())
    out, cls = {}, None
    for n in tree.body:
        if isinstance(n, ast.ClassDef) and n.name == "DateWindowReader":
            cls = n
        elif isinstance(n, (ast.FunctionDef, ast.ClassDef)):
            out[n.name] = n
        elif isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Name):
                    out[t.id] = n
    for m in cls.body:
        if isinstance(m, ast.FunctionDef):
            out["AdHocSQL." + m.name] = m
    return tree, out


def test_every_vendored_symbol_is_ast_equal_to_upstream_after_the_documented_rename():
    upstream = _upstream_symbols()
    _tree, vendored = _vendored_symbols()
    for name, node in upstream.items():
        assert name in vendored, name
        assert ast.dump(ast.parse(ast.unparse(vendored[name]))) == _renamed_dump(node), name


def test_the_vendored_module_adds_only_the_documented_shell():
    upstream = _upstream_symbols()
    _tree, vendored = _vendored_symbols()
    extra = set(vendored) - set(upstream)
    assert extra == {"AdHocSQL.__init__", "AdHocSQL"}, extra     # DateWindowReader.__init__ and the alias (modifications 1-2)


def test_the_rename_is_the_only_textual_change_and_is_counted_in_the_header():
    header = open(VENDORED, encoding="utf-8").read().split('"""', 2)[1]
    assert "Renames applied (modification 4): {'.union_scopes': 6}" in header
    assert "6e8ac818d443eb3a42bd58f63b564a4b459c2da6" in header
    assert "Apache License, Version 2.0" in header


@pytest.mark.parametrize("path", ["LICENSE", "LICENSE-APACHE-2.0"])
def test_licence_texts_are_shipped(path):
    text = open(os.path.join(SRC, path), encoding="utf-8").read()
    assert "Apache" in text
