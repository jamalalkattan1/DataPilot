from core import query_executor
from tests.conftest import connect


def test_duplicate_result_column_names_do_not_lose_data(shop_path):
    engine, _ = connect(shop_path)
    out = query_executor.execute_query(
        engine, "SELECT a.customer_id, b.customer_id FROM customers a JOIN customers b ON b.customer_id = a.customer_id + 1 ORDER BY 1 LIMIT 3")
    assert out["columns"] == ["customer_id", "customer_id_2"]
    assert [(r["customer_id"], r["customer_id_2"]) for r in out["rows"]] == [(1, 2), (2, 3), (3, 4)]


def test_unique_column_names_are_unchanged(shop_path):
    engine, _ = connect(shop_path)
    out = query_executor.execute_query(engine, "SELECT customer_id, city FROM customers LIMIT 1")
    assert out["columns"] == ["customer_id", "city"]
