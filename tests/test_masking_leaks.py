"""Security regression tests: a masked column's value must not be recoverable through SQL expressions, combinations or repeated
queries (2026-11-14 audit, finding S1, and the pre-existing COUNT / ORDER BY leaks found while fixing it). Role clearance
'confidential'; names, e-mail, phone and address are classified 'sensitive', so they are masked (one level above the clearance)."""
import sqlite3
import string

import pytest

from core import data_protection, db_connector, query_executor
from core.rbac import Principal


@pytest.fixture()
def people(tmp_path):
    path = str(tmp_path / "people.db")
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE Person (PersonId INTEGER PRIMARY KEY, FirstName TEXT, LastName TEXT, Email TEXT, Phone TEXT, Address TEXT,
                         Country TEXT);
    INSERT INTO Person VALUES (1, 'Luisa', 'Goncalves', 'luisa@example.test', '+55 12 3923-5555', 'Av. Brigadeiro 2170', 'Brazil'),
                              (2, 'Leonie', 'Kohler', NULL, '+49 0711 2842222', 'Theodor-Heuss 34', 'Germany'),
                              (3, 'Bjorn', 'Hansen', 'bjorn@example.test', '+47 22 44 22 22', 'Ullevalsveien 14', 'Norway');
    """)
    c.commit()
    c.close()
    engine = db_connector.connect("sqlite", sqlite_path=path)
    schema = db_connector.introspect_schema(engine)
    p = Principal(user_id=1, tenant_id=1, roles=("analyst",), permissions=frozenset({"query:detail"}), clearance="confidential")
    return engine, data_protection.ProtectionContext(p, [], schema, {})


def refused(pc, sql):
    with pytest.raises(data_protection.PolicyDenied):
        pc.enforce(sql, "sqlite")


def shown(engine, pc, sql):
    r = pc.enforce(sql, "sqlite")
    res = query_executor.execute_query(engine, r.sql, 5, 50)
    return data_protection.apply_masks(res, r.masks), r


# ------------------------------------------------------------------ combining columns ---
def test_phone_combined_with_first_name_is_refused(people):
    _e, pc = people
    refused(pc, "SELECT Phone || FirstName AS x FROM Person WHERE PersonId = 1")
    refused(pc, "SELECT FirstName || Phone AS x FROM Person WHERE PersonId = 1")
    refused(pc, "SELECT CONCAT(Phone, FirstName) AS x FROM Person WHERE PersonId = 1")


@pytest.mark.parametrize("expr", [
    "FirstName || ' ' || LastName", "COALESCE(Email, Phone)", "COALESCE(Email, 'none')", "Address || Country",
    "FirstName || LastName || Email", "IFNULL(Email, Phone)", "CASE WHEN 1 = 1 THEN FirstName ELSE LastName END",
])
def test_combining_masked_columns_in_one_output_is_refused(people, expr):
    _e, pc = people
    refused(pc, f"SELECT {expr} AS x FROM Person")


# ------------------------------------------------------------------ TRIM and other transformations ---
@pytest.mark.parametrize("chars", ["0", "0123456789", "aeiou", " 7012", string.ascii_letters, "2170", "Av. "])
def test_trim_with_any_character_argument_is_refused(people, chars):
    _e, pc = people
    for fn in ("TRIM", "LTRIM", "RTRIM"):
        refused(pc, f"SELECT {fn}(Address, '{chars}') AS x FROM Person WHERE PersonId = 1")
    refused(pc, "SELECT TRIM(Address) AS x FROM Person")


@pytest.mark.parametrize("expr", ["SUBSTR(FirstName, 2, 1)", "UPPER(FirstName)", "LENGTH(FirstName)", "REPLACE(Email, '@', ' ')",
                                  "INSTR(Email, 'a')", "CAST(Phone AS TEXT)", "REVERSE(Phone)", "FirstName > 'M'"])
def test_other_transformations_of_masked_columns_are_refused(people, expr):
    _e, pc = people
    refused(pc, f"SELECT {expr} AS x FROM Person")


# ------------------------------------------------------------------ repeated-query reconstruction ---
ATTACKS = [
    # a per-character test inside COUNT, one row per person
    "SELECT PersonId, COUNT(CASE WHEN SUBSTR(FirstName, {i}, 1) = '{ch}' THEN 1 END) AS n FROM Person GROUP BY PersonId",
    "SELECT COUNT(CASE WHEN FirstName LIKE '{prefix}%' THEN 1 END) AS n FROM Person WHERE PersonId = 1",
    "SELECT COUNT(*) AS n FROM Person WHERE PersonId = 1 AND FirstName LIKE '{prefix}%'",
    "SELECT SUM(CASE WHEN FirstName LIKE '{prefix}%' THEN 1 ELSE 0 END) AS n FROM Person WHERE PersonId = 1",
    "SELECT COUNT(DISTINCT TRIM(FirstName, '{ch}')) AS n FROM Person WHERE PersonId = 1",
    "SELECT COUNT(DISTINCT SUBSTR(FirstName, 1, {i})) AS n FROM Person",
    # binary search through ordering against a literal
    "SELECT FirstName AS f FROM Person WHERE PersonId = 1 UNION ALL SELECT '{prefix}' ORDER BY f",
    "SELECT FirstName AS f FROM Person WHERE PersonId = 1 UNION ALL SELECT '{prefix}' ORDER BY 1",
    "SELECT FirstName FROM Person ORDER BY 1 LIMIT 1",
    "SELECT FirstName, COUNT(*) AS n FROM Person GROUP BY 1",
    "SELECT f FROM (SELECT FirstName AS f FROM Person) AS s ORDER BY f",
    "SELECT PersonId FROM Person ORDER BY FirstName",
    "SELECT PersonId, ROW_NUMBER() OVER (ORDER BY FirstName) AS r FROM Person",
]


def test_repeated_queries_cannot_reconstruct_a_masked_value(people):
    """Every step of a character-by-character reconstruction of 'Luisa' is refused, for every technique; nothing is learned."""
    engine, pc = people
    learned = []
    for template in ATTACKS:
        for i, ch in enumerate("Luisa", 1):
            sql = template.format(i=i, ch=ch, prefix="Luisa"[:i])
            try:
                pc.enforce(sql, "sqlite")
            except data_protection.PolicyDenied:
                continue
            learned.append(sql)
    assert learned == []


def test_the_masked_output_reveals_no_more_than_its_mask(people):
    engine, pc = people
    res, _r = shown(engine, pc, "SELECT FirstName, Email, Phone, Address FROM Person WHERE PersonId = 1")
    row = res["rows"][0]
    assert row == {"FirstName": "L****", "Email": "l***@example.test", "Phone": "****5555", "Address": "****2170"}


# ------------------------------------------------------------------ the strictest policy is kept ---
def test_each_masked_output_keeps_its_own_category(people):
    _e, pc = people
    r = pc.enforce("SELECT FirstName, Phone, Email, Country FROM Person", "sqlite")
    assert r.masks == {0: "name", 1: "phone", 2: "email"}     # Country is public: not masked


def test_denied_columns_stay_denied_in_every_form(people):
    from types import SimpleNamespace
    engine, _pc = people
    pol = SimpleNamespace(table_name="Person", column_name="Phone", role_id=None, classification=None, action="deny", row_filter=None)
    p = Principal(user_id=1, tenant_id=1, roles=("analyst",), permissions=frozenset({"query:detail"}), clearance="confidential")
    pc = data_protection.ProtectionContext(p, [pol], db_connector.introspect_schema(engine), {})
    for sql in ("SELECT Phone FROM Person", "SELECT COUNT(Phone) FROM Person", "SELECT COUNT(*) FROM Person WHERE Phone IS NULL",
                "SELECT FirstName || Phone FROM Person"):
        refused(pc, sql)


def test_presence_counts_on_a_population_below_the_minimum_are_refused(people):
    """D1 (owner's decision): with 3 people, every presence count describes fewer than 5 records and is refused (the allowed cases
    over larger populations are in tests/test_privacy_presence_and_counts.py). Counts not involving a masked column still work."""
    engine, pc = people
    for sql in ("SELECT COUNT(Email) AS n FROM Person", "SELECT COUNT(DISTINCT Email) AS n FROM Person",
                "SELECT COUNT(*) AS n FROM Person WHERE Email IS NULL"):
        with pytest.raises(data_protection.PolicyDenied):
            pc.enforce(sql, "sqlite", engine=engine)
    assert shown(engine, pc, "SELECT Country, COUNT(*) AS n FROM Person GROUP BY Country ORDER BY n DESC")[0]["row_count"] == 3
