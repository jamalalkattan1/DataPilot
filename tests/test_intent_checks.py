"""Root cause 3 - business intent (core/intent_checks.py), the masked-grouping rewrite, and the computed summary. Schemas built here
(a shop with a sales line table and a catalogue; a school without foreign keys); no benchmark names."""
import sqlite3

import pytest

from config import Config
from core import answer_summary, data_protection, db_connector, intent_checks as ic, text_to_sql
from core.rbac import Principal
from tests.conftest import FakeLLM, SessionStub, build_index


@pytest.fixture()
def shop(tmp_path):
    p = str(tmp_path / "shop.db")
    c = sqlite3.connect(p)
    c.executescript("""
    CREATE TABLE Category (CategoryId INTEGER PRIMARY KEY, CategoryName TEXT);
    CREATE TABLE Product (ProductId INTEGER PRIMARY KEY, Title TEXT, CategoryId INTEGER REFERENCES Category(CategoryId), ListPrice REAL);
    CREATE TABLE Client (ClientId INTEGER PRIMARY KEY, FullName TEXT, Region TEXT);
    CREATE TABLE Sale (SaleId INTEGER PRIMARY KEY, ClientId INTEGER REFERENCES Client(ClientId), SoldOn DATE);
    CREATE TABLE SaleLine (LineId INTEGER PRIMARY KEY, SaleId INTEGER REFERENCES Sale(SaleId),
                           ProductId INTEGER REFERENCES Product(ProductId), Quantity INTEGER, UnitPrice REAL);
    """)
    c.executemany("INSERT INTO Category VALUES (?,?)", [(1, "Tools"), (2, "Garden"), (3, "Kitchen"), (4, "Toys")])
    c.executemany("INSERT INTO Product VALUES (?,?,?,?)", [(i, f"Item {i}", 1 + i % 3, 2.5 * i) for i in range(1, 13)])
    c.executemany("INSERT INTO Client VALUES (?,?,?)", [(i, f"Client {i}", "East" if i % 2 else "West") for i in range(1, 9)])
    c.executemany("INSERT INTO Sale VALUES (?,?,?)", [(i, 1 + i % 6, f"202{3 + i % 2}-0{1 + i % 9}-15") for i in range(1, 31)])
    c.executemany("INSERT INTO SaleLine (SaleId, ProductId, Quantity, UnitPrice) VALUES (?,?,?,?)",
                  [(1 + i % 30, 1 + i % 12, 1 + i % 4, 2.5 * (1 + i % 12)) for i in range(90)])
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=p)
    return p, e, db_connector.introspect_schema(e)


def rels(schema):
    return text_to_sql._known_relationships(schema, [], [])


# ------------------------------------------------------------------ entity scope ---
def test_a_single_total_does_not_answer_which_entity(shop):
    _p, _e, s = shop
    q = "Which clients spent the most money?"
    assert ic.entity_scope_findings("SELECT SUM(l.Quantity * l.UnitPrice) FROM SaleLine l", q, s)
    assert ic.entity_scope_findings("SELECT b.ClientId, SUM(l.Quantity * l.UnitPrice) AS t FROM Client b JOIN Sale s ON s.ClientId = "
                                    "b.ClientId JOIN SaleLine l ON l.SaleId = s.SaleId GROUP BY b.ClientId ORDER BY t DESC", q, s) == []
    assert ic.entity_scope_findings("SELECT SUM(Quantity * UnitPrice) FROM SaleLine", "How much was sold in total?", s) == []


# ------------------------------------------------------------------ time grain ---
@pytest.mark.parametrize("q", ["Show yearly sales per region.", "What are the monthly totals?", "Revenue per quarter by region"])
def test_a_time_grain_needs_a_date_part_grouping(shop, q):
    _p, _e, s = shop
    assert ic.time_grain_findings("SELECT b.Region, COUNT(*) FROM Sale s JOIN Client b ON b.ClientId = s.ClientId GROUP BY b.Region", q, s)


def test_a_date_part_grouping_satisfies_the_time_grain(shop):
    _p, _e, s = shop
    q = "Show yearly sales per region."
    assert ic.time_grain_findings("SELECT strftime('%Y', SoldOn) AS y, COUNT(*) FROM Sale GROUP BY strftime('%Y', SoldOn)", q, s) == []
    assert ic.time_grain_findings("SELECT strftime('%Y', SoldOn) AS y, COUNT(*) FROM Sale GROUP BY y", q, s) == []
    assert ic.time_grain_findings("SELECT COUNT(*) FROM Sale GROUP BY ClientId", "Sales per client?", s) == []


# ------------------------------------------------------------------ entity label ---
def test_a_code_without_the_named_entitys_label_is_found(shop):
    _p, _e, s = shop
    q = "How many products are in each category?"
    assert ic.entity_label_findings("SELECT CategoryId, COUNT(*) FROM Product GROUP BY CategoryId", q, s, relationships=rels(s))
    assert ic.entity_label_findings("SELECT c.CategoryName, COUNT(*) FROM Product p JOIN Category c ON c.CategoryId = p.CategoryId "
                                    "GROUP BY c.CategoryId", q, s, relationships=rels(s)) == []
    assert ic.entity_label_findings("SELECT CategoryId, COUNT(*) FROM Product GROUP BY CategoryId", "Products per code?", s,
                                    relationships=rels(s)) == []


# ------------------------------------------------------------------ sales measure ---
def test_sales_measures_must_come_from_the_sales_records(shop):
    _p, _e, s = shop
    q = "Which product is the best-selling?"
    assert ic.sales_measure_findings("SELECT Title, ListPrice FROM Product ORDER BY ListPrice DESC LIMIT 1", q, s) == []   # no measure
    assert ic.sales_measure_findings("SELECT CategoryId, COUNT(*) AS n FROM Product GROUP BY CategoryId ORDER BY n DESC LIMIT 1", q, s)
    assert ic.sales_measure_findings("SELECT ProductId, SUM(Quantity) AS n FROM SaleLine GROUP BY ProductId ORDER BY n DESC LIMIT 1",
                                     q, s) == []
    assert ic.sales_measure_findings("SELECT CategoryId, COUNT(*) FROM Product GROUP BY CategoryId", "How many products per category?",
                                     s) == []


# ------------------------------------------------------------------ zero groups ---
def test_per_entity_counts_from_the_child_table_miss_entities_without_rows(shop):
    _p, e, s = shop
    q = "How many sales did each client make?"
    found = ic.zero_group_findings("SELECT ClientId, COUNT(*) FROM Sale GROUP BY ClientId", q, s, e, relationships=rels(s))
    assert found and "2 of 8" in found[0]
    assert ic.zero_group_findings("SELECT b.ClientId, COUNT(s.SaleId) FROM Client b LEFT JOIN Sale s ON s.ClientId = b.ClientId "
                                  "GROUP BY b.ClientId", q, s, e, relationships=rels(s)) == []


def test_no_foreign_keys_uses_inferred_relationships(tmp_path):
    p = str(tmp_path / "school.db")
    c = sqlite3.connect(p)
    c.executescript("CREATE TABLE course (code TEXT PRIMARY KEY, title TEXT); CREATE TABLE enrol (student TEXT, course_code TEXT);")
    c.executemany("INSERT INTO course VALUES (?,?)", [(f"C{i}", f"Course {i}") for i in range(6)])
    c.executemany("INSERT INTO enrol VALUES (?,?)", [(f"s{j}", f"C{j % 4}") for j in range(20)])
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=p)
    s = db_connector.introspect_schema(e)
    rel = [{"child_table": "enrol", "child_column": "course_code", "parent_table": "course", "parent_column": "code"}]
    assert ic.zero_group_findings("SELECT course_code, COUNT(*) FROM enrol GROUP BY course_code", "Students per course?", s, e,
                                  relationships=rel)
    assert ic.entity_label_findings("SELECT course_code, COUNT(*) FROM enrol GROUP BY course_code", "How many students per course?", s,
                                    relationships=rel)


# ------------------------------------------------------------------ pipeline: a finding leads to a repair ---
def test_an_intent_finding_is_repaired_and_a_failed_repair_keeps_the_first_sql(manager, shop, monkeypatch):
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    path, _e, _s = shop
    engine, schema = build_index(manager, path)
    first = "SELECT SUM(l.Quantity * l.UnitPrice) AS t FROM SaleLine l"
    fixed = ("SELECT b.ClientId, b.FullName, SUM(l.Quantity * l.UnitPrice) AS t FROM Client b JOIN Sale s ON s.ClientId = b.ClientId "
             "JOIN SaleLine l ON l.SaleId = s.SaleId GROUP BY b.ClientId ORDER BY t DESC")
    llm = FakeLLM(lambda q, c: first, repair_fn=lambda *a: fixed)
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="Which clients spent the most money?",
                                   history=[], manager=manager, llm=llm, narrate=False)
    assert out.status == "ok" and "GROUP BY" in out.sql and "repair" in llm.calls
    llm2 = FakeLLM(lambda q, c: first, repair_fn=lambda *a: first)
    out2 = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="Which clients spent the most money?",
                                    history=[], manager=manager, llm=llm2, narrate=False)
    assert out2.status == "ok" and any(w.startswith("Check this answer") for w in out2.warnings)


# ------------------------------------------------------------------ masked grouping ---
def _pc(schema):
    p = Principal(user_id=1, tenant_id=1, roles=("a",), permissions=frozenset({"query:detail"}), clearance="confidential")
    return data_protection.ProtectionContext(p, [], schema, {})


def test_a_masked_column_grouped_next_to_its_key_becomes_a_masked_output(shop):
    _p, e, s = shop
    pc = _pc(s)
    prot = lambda t, c: pc.resolver.decide(t, c).action != "allow"      # noqa: E731
    assert prot("Client", "FullName")
    sql = ("SELECT b.ClientId, b.FullName, COUNT(s.SaleId) AS n FROM Client b JOIN Sale s ON s.ClientId = b.ClientId "
           "GROUP BY b.ClientId, b.FullName ORDER BY n DESC")
    with pytest.raises(data_protection.PolicyDenied):
        pc.enforce(sql, "sqlite", engine=e)
    relaxed = ic.relax_masked_grouping(sql, s, "sqlite", prot)
    assert "GROUP BY b.ClientId ORDER BY" in relaxed
    r = pc.enforce(relaxed, "sqlite", engine=e)
    assert r.masks == {1: "name"}


def test_masked_grouping_without_the_key_stays_refused(shop):
    _p, e, s = shop
    pc = _pc(s)
    prot = lambda t, c: pc.resolver.decide(t, c).action != "allow"      # noqa: E731
    sql = "SELECT b.FullName, COUNT(*) AS n FROM Client b GROUP BY b.FullName"
    assert ic.relax_masked_grouping(sql, s, "sqlite", prot) == sql
    with pytest.raises(data_protection.PolicyDenied):
        pc.enforce(sql, "sqlite", engine=e)
    assert ic.relax_masked_grouping("SELECT b.ClientId, b.FullName FROM Client b GROUP BY b.ClientId, b.FullName", s, "postgres", prot) \
        == "SELECT b.ClientId, b.FullName FROM Client b GROUP BY b.ClientId, b.FullName"


# ------------------------------------------------------------------ computed summary ---
def test_summary_never_uses_an_identifier_as_a_measure_or_a_masked_value_as_a_label():
    rows = [{"EmployeeId": i, "FirstName": "A****"} for i in range(1, 6)]
    assert "EmployeeId" not in answer_summary.summarize("q", ["EmployeeId", "FirstName"], rows, masked=["FirstName"]).split("returned")[1]
    rows = [{"CustomerId": i, "Invoices": 7 if i < 6 else 6} for i in range(1, 7)]
    text = answer_summary.summarize("q", ["CustomerId", "Invoices"], rows)
    assert "the first row" not in text and "7 (5 rows" in text and "CustomerId 6 (6)" in text


def test_summary_names_an_empty_group_and_a_constant_column():
    rows = [{"Company": None, "n": 49}, {"Company": "Acme", "n": 1}, {"Company": "Bolt", "n": 1}]
    assert "(no value) (49)" in answer_summary.summarize("q", ["Company", "n"], rows)
    rows = [{"Shop": f"S{i}", "n": 3} for i in range(4)]
    assert "n is 3 in every row" in answer_summary.summarize("q", ["Shop", "n"], rows)


# ------------------------------------------------------------------ second-round fixes ---
def test_an_inner_join_from_the_parent_also_loses_entities_without_rows(shop):
    _p, e, s = shop
    q = "How many sales did each client make?"
    inner = ("SELECT c.ClientId, COUNT(s.SaleId) FROM Client c JOIN Sale s ON s.ClientId = c.ClientId GROUP BY c.ClientId")
    assert ic.zero_group_findings(inner, q, s, e, relationships=rels(s))
    left = inner.replace(" JOIN Sale", " LEFT JOIN Sale")
    assert ic.zero_group_findings(left, q, s, e, relationships=rels(s)) == []
    assert ic.zero_group_findings(inner + " ORDER BY 2 DESC LIMIT 3", "Which 3 clients made the most sales?", s, e,
                                  relationships=rels(s)) == []


def test_a_sales_ranking_must_total_per_entity_not_sort_single_sales(shop):
    _p, _e, s = shop
    q = "Which products generated the highest revenue?"
    lines = ("SELECT p.Title, l.Quantity * l.UnitPrice AS revenue FROM Product p JOIN SaleLine l ON l.ProductId = p.ProductId "
             "ORDER BY revenue DESC LIMIT 5")
    assert ic.unaggregated_ranking_findings(lines, q, s, relationships=rels(s))
    totals = ("SELECT p.Title, SUM(l.Quantity * l.UnitPrice) AS revenue FROM Product p JOIN SaleLine l ON l.ProductId = p.ProductId "
              "GROUP BY p.ProductId ORDER BY revenue DESC LIMIT 5")
    assert ic.unaggregated_ranking_findings(totals, q, s, relationships=rels(s)) == []
    prices = "SELECT Title, ListPrice FROM Product ORDER BY ListPrice DESC LIMIT 5"
    assert ic.unaggregated_ranking_findings(prices, "Which products are the most expensive?", s, relationships=rels(s)) == []


def test_whole_number_claims_must_match_exactly():
    from core import narration_check
    rows = [{"Name": f"t{i}"} for i in range(500)]
    assert narration_check.problems("Among these, 499 tracks have no composer.", "q", ["Name"], rows, 500, total_rows=977,
                                    truncated=True)
    assert narration_check._close(1.99, 1.990001) and not narration_check._close(499, 500)


def test_the_computed_summary_states_units_traced_from_the_sql(manager, shop, monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    p = str(tmp_path / "media.db")
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE Clip (ClipId INTEGER PRIMARY KEY, Kind TEXT, Milliseconds INTEGER)")
    c.executemany("INSERT INTO Clip (Kind, Milliseconds) VALUES (?,?)", [("a" if i % 2 else "b", 1000 * i) for i in range(1, 9)])
    c.commit()
    c.close()
    engine, schema = build_index(manager, p)
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="Total clip length per kind?", history=[],
                                   manager=manager, narrate=False,
                                   llm=FakeLLM(lambda q, c: "SELECT Kind, SUM(Milliseconds) AS TotalLength FROM Clip GROUP BY Kind"))
    assert "TotalLength is in milliseconds" in out.summary
