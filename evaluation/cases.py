"""Gold-annotated evaluation questions. Every gold item is a list of
acceptable alternatives (any one satisfies it). Joins are table pairs."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Case:
    question: str
    tables: list
    columns: list = field(default_factory=list)
    joins: list = field(default_factory=list)
    sql: str = ""


def J(a, b):
    return frozenset((a, b))


SHOP = [
    Case("Which customers spent the most money last year?",
         [["customers"], ["orders"], ["payments", "order_items"]],
         [["customers.first_name", "customers.last_name"], ["payments.amount", "order_items.unit_price"],
          ["orders.order_date", "payments.paid_at"]],
         [[J("orders", "customers")], [J("payments", "orders"), J("order_items", "orders")]],
         "SELECT c.customer_id, SUM(p.amount) AS total FROM customers c JOIN orders o ON o.customer_id = c.customer_id "
         "JOIN payments p ON p.order_id = o.order_id WHERE o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01' "
         "GROUP BY c.customer_id ORDER BY total DESC LIMIT 10"),
    Case("How many orders were shipped by each carrier?", [["shipments"]], [["shipments.carrier"]], [],
         "SELECT carrier, COUNT(*) FROM shipments GROUP BY carrier"),
    Case("What is the average salary per department?", [["employees"], ["departments"]],
         [["employees.salary"], ["departments.department_name"]], [[J("employees", "departments")]],
         "SELECT d.department_name, AVG(e.salary) FROM employees e JOIN departments d ON d.department_id = e.department_id "
         "GROUP BY d.department_name"),
    Case("List the top 5 products by quantity sold", [["products"], ["order_items"]],
         [["order_items.quantity"], ["products.product_name"]], [[J("order_items", "products")]],
         "SELECT p.product_name, SUM(i.quantity) q FROM order_items i JOIN products p ON p.product_id = i.product_id "
         "GROUP BY p.product_id ORDER BY q DESC LIMIT 5"),
    Case("Which suppliers provide products in the Electronics category?", [["suppliers"], ["products"], ["categories"]],
         [["categories.category_name"], ["suppliers.supplier_name"]],
         [[J("products", "suppliers")], [J("products", "categories")]],
         "SELECT DISTINCT s.supplier_name FROM suppliers s JOIN products p ON p.supplier_id = s.supplier_id "
         "JOIN categories c ON c.category_id = p.category_id WHERE c.category_name = 'Electronics'"),
    Case("How many customers signed up in 2025?", [["customers"]], [["customers.signup_date"]], [],
         "SELECT COUNT(*) FROM customers WHERE signup_date >= '2025-01-01' AND signup_date < '2026-01-01'"),
    Case("Total payments by payment method", [["payments"]], [["payments.method"], ["payments.amount"]], [],
         "SELECT method, SUM(amount) FROM payments GROUP BY method"),
    Case("Which employees were hired after 2021?", [["employees"]], [["employees.hire_date"]], [],
         "SELECT full_name FROM employees WHERE hire_date > '2021-12-31'"),
    Case("Average delivery time in days per carrier", [["shipments"]],
         [["shipments.shipped_date"], ["shipments.delivered_date"], ["shipments.carrier"]], [],
         "SELECT carrier, AVG(julianday(delivered_date) - julianday(shipped_date)) FROM shipments "
         "WHERE delivered_date IS NOT NULL GROUP BY carrier"),
    Case("How many orders were cancelled per month?", [["orders"]], [["orders.status"], ["orders.order_date"]], [],
         "SELECT strftime('%Y-%m', order_date) m, COUNT(*) FROM orders WHERE status = 'cancelled' GROUP BY m"),
]

OBFUSCATED = [
    Case("Which customers spent the most money last year?", [["TBL_CST_MST"], ["TBL_ORD_HDR"]],
         [["TBL_CST_MST.CST_NM"], ["TBL_ORD_HDR.AMT_01"], ["TBL_ORD_HDR.DT_02"]], [[J("TBL_ORD_HDR", "TBL_CST_MST")]],
         "SELECT c.CST_NO, SUM(h.AMT_01) t FROM TBL_CST_MST c JOIN TBL_ORD_HDR h ON h.CST_NO = c.CST_NO "
         "WHERE h.DT_02 >= '2025-01-01' AND h.DT_02 < '2026-01-01' GROUP BY c.CST_NO ORDER BY t DESC LIMIT 10"),
    Case("What is the average salary per department?", [["TBL_EMP_MST"], ["TBL_DPT_MST"]],
         [["TBL_EMP_MST.SAL"], ["TBL_DPT_MST.DPT_NM"]], [[J("TBL_EMP_MST", "TBL_DPT_MST")]],
         "SELECT d.DPT_NM, AVG(e.SAL) FROM TBL_EMP_MST e JOIN TBL_DPT_MST d ON d.DPT_CD = e.DPT_CD GROUP BY d.DPT_NM"),
    Case("List the top 5 products by quantity sold", [["TBL_PRD_MST"], ["TBL_ORD_DTL"]],
         [["TBL_ORD_DTL.QTY"], ["TBL_PRD_MST.PRD_NM"]], [[J("TBL_ORD_DTL", "TBL_PRD_MST")]],
         "SELECT p.PRD_NM, SUM(l.QTY) q FROM TBL_ORD_DTL l JOIN TBL_PRD_MST p ON p.PRD_CD = l.PRD_CD "
         "GROUP BY p.PRD_CD ORDER BY q DESC LIMIT 5"),
    Case("How many orders are there for each status?", [["TBL_ORD_HDR"]], [["TBL_ORD_HDR.STS"]], [],
         "SELECT STS, COUNT(*) FROM TBL_ORD_HDR GROUP BY STS"),
    Case("Total revenue by product category", [["TBL_CAT_MST"], ["TBL_PRD_MST"], ["TBL_ORD_DTL"]],
         [["TBL_CAT_MST.CAT_DSC"], ["TBL_ORD_DTL.QTY"], ["TBL_ORD_DTL.PRC"]],
         [[J("TBL_PRD_MST", "TBL_CAT_MST")], [J("TBL_ORD_DTL", "TBL_PRD_MST")]],
         "SELECT c.CAT_DSC, SUM(l.QTY * l.PRC) FROM TBL_ORD_DTL l JOIN TBL_PRD_MST p ON p.PRD_CD = l.PRD_CD "
         "JOIN TBL_CAT_MST c ON c.CAT_CD = p.CAT_CD GROUP BY c.CAT_DSC"),
    Case("How many customers signed up in 2025?", [["TBL_CST_MST"]], [["TBL_CST_MST.SGN_DT"]], [],
         "SELECT COUNT(*) FROM TBL_CST_MST WHERE SGN_DT >= '2025-01-01' AND SGN_DT < '2026-01-01'"),
    Case("Which employees were hired after 2021?", [["TBL_EMP_MST"]], [["TBL_EMP_MST.HIR_DT"]], [],
         "SELECT EMP_NM FROM TBL_EMP_MST WHERE HIR_DT > '2021-12-31'"),
    Case("Which city do most customers live in?", [["TBL_CST_MST"]], [["TBL_CST_MST.CTY_NM"]], [],
         "SELECT CTY_NM, COUNT(*) c FROM TBL_CST_MST GROUP BY CTY_NM ORDER BY c DESC LIMIT 1"),
]

SAKILA = [
    Case("Which customers spent the most money?", [["customer"], ["payment"]],
         [["payment.amount"], ["customer.first_name", "customer.last_name"]], [[J("payment", "customer")]],
         "SELECT c.customer_id, SUM(p.amount) t FROM customer c JOIN payment p ON p.customer_id = c.customer_id "
         "GROUP BY c.customer_id ORDER BY t DESC LIMIT 10"),
    Case("What are the top 5 most rented films?", [["film"], ["rental"], ["inventory"]],
         [["film.title"]], [[J("rental", "inventory")], [J("inventory", "film")]],
         "SELECT f.title, COUNT(*) c FROM rental r JOIN inventory i ON i.inventory_id = r.inventory_id "
         "JOIN film f ON f.film_id = i.film_id GROUP BY f.film_id ORDER BY c DESC, f.title LIMIT 5"),
    Case("How many films are in each category?", [["film_category"], ["category"]], [["category.name"]],
         [[J("film_category", "category")]],
         "SELECT c.name, COUNT(*) FROM film_category fc JOIN category c ON c.category_id = fc.category_id GROUP BY c.name"),
    Case("Which actors appear in the most films?", [["actor"], ["film_actor"]],
         [["actor.first_name", "actor.last_name"]], [[J("film_actor", "actor")]],
         "SELECT a.actor_id, COUNT(*) c FROM actor a JOIN film_actor fa ON fa.actor_id = a.actor_id "
         "GROUP BY a.actor_id ORDER BY c DESC, a.actor_id LIMIT 10"),
    Case("Which city has the most customers?", [["customer"], ["address"], ["city"]], [["city.city"]],
         [[J("customer", "address")], [J("address", "city")]],
         "SELECT ci.city, COUNT(*) c FROM customer cu JOIN address a ON a.address_id = cu.address_id "
         "JOIN city ci ON ci.city_id = a.city_id GROUP BY ci.city_id ORDER BY c DESC, ci.city LIMIT 5"),
    Case("Average rental duration by film rating", [["film"]], [["film.rating"], ["film.rental_duration"]], [],
         "SELECT rating, AVG(rental_duration) FROM film GROUP BY rating"),
    Case("How many rentals did each staff member process?", [["rental"], ["staff"]], [["staff.first_name", "staff.last_name"]],
         [[J("rental", "staff")]],
         "SELECT s.staff_id, COUNT(*) FROM rental r JOIN staff s ON s.staff_id = r.staff_id GROUP BY s.staff_id"),
]

CASE_SETS = {"shop": SHOP, "obfuscated": OBFUSCATED, "obfuscated_no_constraints": OBFUSCATED, "large": SHOP[:7],
             "sakila": SAKILA}
