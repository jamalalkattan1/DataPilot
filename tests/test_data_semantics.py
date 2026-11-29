"""Data-derived semantics (core/rag/data_semantics.py, DATA_SEMANTICS): meanings from the DATA, with random table / column names.
Positive cases need their evidence; negative cases (no e-mail, wrong shape) must not get a business concept."""
import random
import sqlite3

import pytest

from config import Config
from core.rag import data_semantics as D
from tests.conftest import build_index


def test_column_value_types_are_read_from_values_only():
    assert D.column_type({"non_null": 50, "value_kind": "text", "uniqueness": 1.0, "distinct": 50,
                          "examples": ["a1@x.org", "b2@y.com", "c3@z.net"]})[0] == "email"
    assert D.column_type({"non_null": 50, "value_kind": "numeric", "min": 0.0, "max": 0.3, "all_integers": False})[0] == "fraction"
    assert D.column_type({"non_null": 50, "value_kind": "numeric", "min": -40.5, "max": 900.1, "all_integers": False})[0] == "money_signed"
    assert D.column_type({"non_null": 50, "value_kind": "numeric", "min": 1, "max": 25, "all_integers": True, "uniqueness": 0.01,
                          "top_values": [[1, 30], [2, 10], [25, 1]]})[0] == "quantity"
    assert D.column_type({"non_null": 50, "value_kind": "text", "distinct": 3, "uniqueness": 0.06,
                          "top_values": [["EUR", 30], ["USD", 10], ["GBP", 10]]})[0] == "currency_code"
    assert D.column_type({"non_null": 50, "value_kind": "numeric", "min": 2021, "max": 2025, "all_integers": True, "distinct": 5,
                          "top_values": [[2021, 10], [2025, 10]]})[0] == "year"


@pytest.fixture
def opaque_shop(tmp_path):
    """people (e-mails) <- headers (dates, lifecycle status) <- lines (qty x price) -> items (price); a named dimension without
    e-mails is referenced by the headers too. Every name is a random token."""
    r = random.Random(3)
    p = tmp_path / "o.db"
    c = sqlite3.connect(p)
    c.executescript("CREATE TABLE qup (vix INTEGER PRIMARY KEY, mor TEXT, tal TEXT);"          # people: name, e-mail
                    "CREATE TABLE zem (bok INTEGER PRIMARY KEY, nis TEXT);"                    # a dimension with names only
                    "CREATE TABLE lar (wep INTEGER PRIMARY KEY, kuz REAL, sif TEXT);"          # items: price, code
                    "CREATE TABLE fod (hab INTEGER PRIMARY KEY, vix INTEGER, bok INTEGER, dor TEXT, gal TEXT);"   # headers
                    "CREATE TABLE yin (hab INTEGER, ruk INTEGER, wep INTEGER, dun INTEGER, pez REAL);")           # lines
    c.executemany("INSERT INTO qup VALUES (?,?,?)", [(i, f"Person {i}", f"p{i}@mail.example") for i in range(1, 301)])
    c.executemany("INSERT INTO zem VALUES (?,?)", [(i, f"Unit {i}") for i in range(1, 9)])
    c.executemany("INSERT INTO lar VALUES (?,?,?)", [(i, round(r.uniform(3, 900), 2), f"K{i:05d}X") for i in range(1, 121)])
    hdr, ln = [], []
    for h in range(1, 3001):
        hdr.append((h, r.randint(1, 300), r.randint(1, 8), f"2024-{r.randint(1, 12):02d}-{r.randint(1, 28):02d}",
                    r.choice(["open", "shipped", "delivered", "cancelled"])))
        for k in range(1, r.randint(1, 4) + 1):
            ln.append((h, k, r.randint(1, 120), r.choice([1, 1, 2, 3, 5]), round(r.uniform(3, 900), 2)))
    c.executemany("INSERT INTO fod VALUES (?,?,?,?,?)", hdr)
    c.executemany("INSERT INTO yin VALUES (?,?,?,?,?)", ln)
    c.commit()
    c.close()
    return p


def _cards(manager, path, monkeypatch, flag=True):
    monkeypatch.setattr(Config, "DATA_SEMANTICS", flag)
    build_index(manager, path, force=True)
    row = manager.store.get_index(1, "k")
    states = manager.store.load_table_states(1, row["id"])
    return {t: (st.get("semantics") or {}).get("table") or {} for t, st in states.items()}


def test_business_concepts_from_data_under_random_names(manager, opaque_shop, monkeypatch):
    tabs = _cards(manager, opaque_shop, monkeypatch)
    card = {t: v.get("data_card") or {} for t, v in tabs.items()}
    assert card["yin"]["concept"] == "order line item"
    assert card["fod"]["concept"] == "sales order"
    assert card["qup"]["concept"] == "customer" and card["qup"]["confidence"] >= 0.8 and card["qup"]["evidence"]
    assert card["lar"]["concept"] == "product"
    # names alone (no e-mail) never make a customer: the dimension is at most a weak hypothesis, never the table meaning
    assert card["zem"]["concept"] != "customer" or card["zem"]["confidence"] < 0.8
    assert "customer" not in str(tabs["zem"].get("meaning")).lower()
    for t, v in card.items():
        assert v["text"] and all(isinstance(e, str) for e in v["evidence"])


def test_flag_off_leaves_meanings_unchanged(manager, opaque_shop, monkeypatch):
    tabs = _cards(manager, opaque_shop, monkeypatch, flag=False)
    assert all("data_card" not in v for v in tabs.values())


def test_sensitivity_inferred_from_a_name_is_not_person_evidence():
    by_name = {"non_null": 50, "value_kind": "text", "uniqueness": 1.0, "distinct": 50, "sensitive": "pii", "sensitive_source": "name"}
    by_values = {**by_name, "sensitive_source": "values"}
    assert D.column_type(by_name)[0] != "personal" and D.column_type(by_values)[0] == "personal"
