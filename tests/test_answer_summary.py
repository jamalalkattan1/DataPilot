"""Locally computed answer summaries and chart choice (no AI involved)."""
from decimal import Decimal

from core import answer_summary as A


def test_category_totals_and_extremes():
    cols = ["region", "revenue"]
    rows = [{"region": "North", "revenue": Decimal("120.50")}, {"region": "South", "revenue": Decimal("80")}, {"region": "East", "revenue": 99}]
    s = A.summarize("revenue by region", cols, rows)
    assert "3 rows returned" in s and "North (120.5)" in s and "South (80)" in s and "Total" in s
    c = A.primary_chart(cols, rows)
    assert c["type"] in ("bar", "pie") and c["labels"] == ["North", "South", "East"] and c["datasets"][0]["data"][0] == 120.5


def test_averages_are_not_summed():
    s = A.summarize("avg", ["dept", "avg_salary"], [{"dept": "a", "avg_salary": 10.0}, {"dept": "b", "avg_salary": 20.0}])
    assert "Total" not in s


def test_time_series_change():
    rows = [{"month": "2026-01", "orders": 10}, {"month": "2026-03", "orders": 15}, {"month": "2026-02", "orders": 30}]
    s = A.summarize("orders per month", ["month", "orders"], rows)
    assert "from 10 (2026-01) to 15 (2026-03) (+50.0%)" in s and "highest value was 30 (2026-02)" in s
    assert A.primary_chart(["month", "orders"], rows)["type"] == "line"


def test_single_value_empty_and_lists():
    assert A.summarize("q", ["n"], [{"n": 42}]) == "The answer is 42 (n)."
    assert "no rows" in A.summarize("q", ["n"], [])
    assert A.primary_chart(["n"], [{"n": 42}]) is None
    assert A.primary_chart(["name", "email"], [{"name": "a", "email": "x"}, {"name": "b", "email": "y"}]) is None
    t = A.summarize("q", ["a"], [["x"], ["y"]], truncated=True)
    assert t.startswith("Only the first 2 matching rows were returned") and "not all matching records" in t


def test_truncated_results_never_claim_totals_or_completeness():
    rows = [{"region": f"r{i}", "revenue": i} for i in range(1, 6)]
    t = A.summarize("revenue by region", ["region", "revenue"], rows, truncated=True)
    assert "Total" not in t and "In the rows shown, highest revenue: r5 (5)" in t
    c = A.primary_chart(["region", "revenue"], rows, truncated=True)
    assert c["truncated"] and c["title"].endswith("(first 5 rows only)")


def test_non_numeric_and_categorical_only_results_get_no_chart():
    rows = [{"status": "open", "owner": "a"}, {"status": "closed", "owner": "b"}]
    assert A.primary_chart(["status", "owner"], rows) is None
    assert A.summarize("q", ["status", "owner"], rows) == "2 rows returned."
    assert A.primary_chart(["region", "revenue"], []) is None


def test_repeated_categories_get_no_misleading_bar_chart():
    rows = [{"dept": "a", "salary": 1}, {"dept": "a", "salary": 2}]
    assert A.primary_chart(["dept", "salary"], rows) is None
