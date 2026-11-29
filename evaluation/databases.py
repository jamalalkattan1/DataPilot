"""Deterministic test databases for the test-suite and the evaluation harness:
a well-named shop schema, an obfuscated legacy-style twin (cryptic names, with
or without constraints), and a large schema with many unrelated and
near-duplicate tables."""
from __future__ import annotations

import os
import random
import sqlite3
from datetime import date, timedelta

CITIES = ["Amman", "Cairo", "Dubai", "Beirut", "Riyadh", "Doha", "Tunis", "Rabat"]
COUNTRIES = {"Amman": "Jordan", "Cairo": "Egypt", "Dubai": "UAE", "Beirut": "Lebanon", "Riyadh": "Saudi Arabia",
             "Doha": "Qatar", "Tunis": "Tunisia", "Rabat": "Morocco"}
FIRST = ["Omar", "Lina", "Sami", "Maya", "Khaled", "Rana", "Yousef", "Dana", "Tariq", "Hala", "Nour", "Adam"]
LAST = ["Haddad", "Nasser", "Khalil", "Saleh", "Farouk", "Mansour", "Darwish", "Aziz", "Barakat", "Qasem"]
CATEGORIES = ["Electronics", "Books", "Clothing", "Home", "Toys", "Sports"]
CARRIERS = ["DHL", "Aramex", "FedEx"]
STATUSES = ["pending", "shipped", "delivered", "cancelled"]
METHODS = ["card", "cash", "paypal"]
DEPARTMENTS = ["Sales", "IT", "HR", "Finance", "Support"]


def _d(base: date, n: int) -> str:
    return (base + timedelta(days=n)).isoformat()


def _gen(seed: int = 7):
    rnd = random.Random(seed)
    customers = []
    for i in range(1, 61):
        city = rnd.choice(CITIES)
        customers.append((i, rnd.choice(FIRST), rnd.choice(LAST), f"user{i}@example.com", city, COUNTRIES[city],
                          _d(date(2023, 1, 1), rnd.randint(0, 900))))
    products = []
    for i in range(1, 41):
        products.append((i, f"Product {i:02d}", rnd.randint(1, len(CATEGORIES)), rnd.randint(1, 8),
                         round(rnd.uniform(5, 500), 2), rnd.randint(0, 200)))
    orders, items, payments, shipments = [], [], [], []
    item_id = pay_id = ship_id = 1
    for oid in range(1, 401):
        cust = rnd.randint(1, 60)
        odate = date(2024, 1, 1) + timedelta(days=rnd.randint(0, 700))
        status = rnd.choice(STATUSES)
        orders.append((oid, cust, odate.isoformat(), status, rnd.choice(CITIES)))
        total = 0.0
        for _ in range(rnd.randint(1, 4)):
            pid = rnd.randint(1, 40)
            qty = rnd.randint(1, 5)
            price = products[pid - 1][4]
            items.append((item_id, oid, pid, qty, price))
            total += qty * price
            item_id += 1
        if status != "cancelled":
            payments.append((pay_id, oid, round(total, 2), (odate + timedelta(days=rnd.randint(0, 5))).isoformat(),
                             rnd.choice(METHODS)))
            pay_id += 1
        if status in ("shipped", "delivered"):
            sd = odate + timedelta(days=rnd.randint(1, 4))
            shipments.append((ship_id, oid, rnd.choice(CARRIERS), sd.isoformat(),
                              (sd + timedelta(days=rnd.randint(1, 6))).isoformat() if status == "delivered" else None))
            ship_id += 1
    employees = [(i, f"{rnd.choice(FIRST)} {rnd.choice(LAST)}", rnd.randint(1, 5), round(rnd.uniform(800, 4000), 2),
                  _d(date(2018, 1, 1), rnd.randint(0, 2000))) for i in range(1, 41)]
    return {"customers": customers, "products": products, "orders": orders, "items": items, "payments": payments,
            "shipments": shipments, "employees": employees}


def build_shop_db(path: str) -> str:
    if os.path.exists(path):
        os.remove(path)
    d = _gen()
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE categories (category_id INTEGER PRIMARY KEY, category_name TEXT NOT NULL);
    CREATE TABLE suppliers (supplier_id INTEGER PRIMARY KEY, supplier_name TEXT NOT NULL, country TEXT);
    CREATE TABLE departments (department_id INTEGER PRIMARY KEY, department_name TEXT NOT NULL);
    CREATE TABLE products (product_id INTEGER PRIMARY KEY, product_name TEXT NOT NULL,
        category_id INTEGER REFERENCES categories(category_id), supplier_id INTEGER REFERENCES suppliers(supplier_id),
        unit_price DECIMAL(10,2), stock_qty INTEGER);
    CREATE TABLE customers (customer_id INTEGER PRIMARY KEY, first_name TEXT, last_name TEXT, email TEXT,
        city TEXT, country TEXT, signup_date DATE);
    CREATE TABLE orders (order_id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(customer_id),
        order_date DATE, status TEXT, shipping_city TEXT);
    CREATE TABLE order_items (order_item_id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(order_id),
        product_id INTEGER NOT NULL REFERENCES products(product_id), quantity INTEGER, unit_price DECIMAL(10,2));
    CREATE TABLE payments (payment_id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(order_id),
        amount DECIMAL(10,2), paid_at DATE, method TEXT);
    CREATE TABLE employees (employee_id INTEGER PRIMARY KEY, full_name TEXT,
        department_id INTEGER REFERENCES departments(department_id), salary DECIMAL(10,2), hire_date DATE);
    CREATE TABLE shipments (shipment_id INTEGER PRIMARY KEY, order_id INTEGER REFERENCES orders(order_id),
        carrier TEXT, shipped_date DATE, delivered_date DATE);
    CREATE INDEX idx_orders_customer ON orders(customer_id);
    """)
    con.executemany("INSERT INTO categories VALUES (?,?)", list(enumerate(CATEGORIES, 1)))
    con.executemany("INSERT INTO suppliers VALUES (?,?,?)",
                    [(i, f"Supplier {i}", COUNTRIES[CITIES[i - 1]]) for i in range(1, 9)])
    con.executemany("INSERT INTO departments VALUES (?,?)", list(enumerate(DEPARTMENTS, 1)))
    con.executemany("INSERT INTO products VALUES (?,?,?,?,?,?)", d["products"])
    con.executemany("INSERT INTO customers VALUES (?,?,?,?,?,?,?)", d["customers"])
    con.executemany("INSERT INTO orders VALUES (?,?,?,?,?)", d["orders"])
    con.executemany("INSERT INTO order_items VALUES (?,?,?,?,?)", d["items"])
    con.executemany("INSERT INTO payments VALUES (?,?,?,?,?)", d["payments"])
    con.executemany("INSERT INTO employees VALUES (?,?,?,?,?)", d["employees"])
    con.executemany("INSERT INTO shipments VALUES (?,?,?,?,?)", d["shipments"])
    con.commit()
    con.close()
    return path


def build_obfuscated_db(path: str, constraints: str = "fk") -> str:
    """constraints: 'fk' (PKs + FKs), 'pk' (PKs only) or 'none' (no constraints)."""
    if os.path.exists(path):
        os.remove(path)
    d = _gen()
    pk = constraints in ("fk", "pk")
    fk = constraints == "fk"
    P = " PRIMARY KEY" if pk else ""
    ref = lambda t, c: f" REFERENCES {t}({c})" if fk else ""  # noqa: E731
    con = sqlite3.connect(path)
    con.executescript(f"""
    CREATE TABLE TBL_CAT_MST (CAT_CD INTEGER{P}, CAT_DSC TEXT);
    CREATE TABLE TBL_DPT_MST (DPT_CD INTEGER{P}, DPT_NM TEXT);
    CREATE TABLE TBL_PRD_MST (PRD_CD INTEGER{P}, PRD_NM TEXT, CAT_CD INTEGER{ref('TBL_CAT_MST', 'CAT_CD')},
        UNT_PRC NUMERIC(10,2), STK_QTY INTEGER);
    CREATE TABLE TBL_CST_MST (CST_NO INTEGER{P}, CST_NM TEXT, CTY_NM TEXT, SGN_DT DATE);
    CREATE TABLE TBL_ORD_HDR (ORD_NO INTEGER{P}, CST_NO INTEGER{ref('TBL_CST_MST', 'CST_NO')}, AMT_01 NUMERIC(12,2),
        DT_02 DATE, STS TEXT);
    CREATE TABLE TBL_ORD_DTL (ORD_NO INTEGER{ref('TBL_ORD_HDR', 'ORD_NO')}, LN_NO INTEGER,
        PRD_CD INTEGER{ref('TBL_PRD_MST', 'PRD_CD')}, QTY INTEGER, PRC NUMERIC(10,2));
    CREATE TABLE TBL_EMP_MST (EMP_NO INTEGER{P}, EMP_NM TEXT, DPT_CD INTEGER{ref('TBL_DPT_MST', 'DPT_CD')},
        SAL NUMERIC(10,2), HIR_DT DATE);
    CREATE TABLE TBL_MISC_01 (X17 TEXT, Y03 INTEGER, Z99 NUMERIC(8,3));
    """)
    totals = {}
    for (iid, oid, pid, qty, price) in d["items"]:
        totals[oid] = totals.get(oid, 0.0) + qty * price
    con.executemany("INSERT INTO TBL_CAT_MST VALUES (?,?)", list(enumerate(CATEGORIES, 1)))
    con.executemany("INSERT INTO TBL_DPT_MST VALUES (?,?)", list(enumerate(DEPARTMENTS, 1)))
    con.executemany("INSERT INTO TBL_PRD_MST VALUES (?,?,?,?,?)", [(p[0], p[1], p[2], p[4], p[5]) for p in d["products"]])
    con.executemany("INSERT INTO TBL_CST_MST VALUES (?,?,?,?)",
                    [(c[0], f"{c[1]} {c[2]}", c[4], c[6]) for c in d["customers"]])
    con.executemany("INSERT INTO TBL_ORD_HDR VALUES (?,?,?,?,?)",
                    [(o[0], o[1], round(totals.get(o[0], 0.0), 2), o[2], o[3][:1].upper()) for o in d["orders"]])
    con.executemany("INSERT INTO TBL_ORD_DTL VALUES (?,?,?,?,?)",
                    [(it[1], it[0], it[2], it[3], it[4]) for it in d["items"]])
    con.executemany("INSERT INTO TBL_EMP_MST VALUES (?,?,?,?,?)", [(e[0], e[1], e[2], e[3], e[4]) for e in d["employees"]])
    rnd = random.Random(3)
    con.executemany("INSERT INTO TBL_MISC_01 VALUES (?,?,?)",
                    [(f"K{rnd.randint(100, 999)}", rnd.randint(0, 5000), round(rnd.uniform(0, 1), 3)) for _ in range(80)])
    con.commit()
    con.close()
    return path


_FILLER_KINDS = ["audit", "cfg", "ref", "log", "map", "tmp", "stg", "hist", "cache", "queue"]
_FILLER_SUBJECTS = ["region", "device", "session", "ticket", "campaign", "asset", "rule", "job", "token_usage", "feature"]


def build_large_db(path: str, n_filler: int = 120) -> str:
    build_shop_db(path)
    rnd = random.Random(11)
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE customers_archive (customer_id INTEGER PRIMARY KEY, first_name TEXT, last_name TEXT, archived_on DATE);
    CREATE TABLE orders_archive (order_id INTEGER PRIMARY KEY, customer_id INTEGER, order_date DATE, status TEXT);
    CREATE TABLE customer_survey (survey_id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(customer_id),
        score INTEGER, comment TEXT);
    CREATE TABLE order_audit (audit_id INTEGER PRIMARY KEY, order_id INTEGER REFERENCES orders(order_id),
        changed_at DATE, changed_by TEXT);
    """)
    con.executemany("INSERT INTO customers_archive VALUES (?,?,?,?)",
                    [(1000 + i, "Old", f"Customer{i}", "2019-01-01") for i in range(15)])
    con.executemany("INSERT INTO orders_archive VALUES (?,?,?,?)",
                    [(9000 + i, 1000 + i % 15, "2019-05-05", "delivered") for i in range(30)])
    con.executemany("INSERT INTO customer_survey VALUES (?,?,?,?)",
                    [(i, rnd.randint(1, 60), rnd.randint(1, 5), "ok") for i in range(1, 41)])
    con.executemany("INSERT INTO order_audit VALUES (?,?,?,?)",
                    [(i, rnd.randint(1, 400), "2025-03-01", "system") for i in range(1, 61)])
    for i in range(n_filler):
        name = f"{rnd.choice(_FILLER_KINDS)}_{rnd.choice(_FILLER_SUBJECTS)}_{i:03d}"
        con.execute(f"CREATE TABLE {name} (id INTEGER PRIMARY KEY, label TEXT, value NUMERIC(10,2), "
                    f"created_at DATE, flag INTEGER, ref_code TEXT)")
        con.executemany(f"INSERT INTO {name} VALUES (?,?,?,?,?,?)",
                        [(j, f"item {j}", round(rnd.uniform(0, 100), 2), _d(date(2024, 1, 1), j), j % 2, f"R{j % 7}")
                         for j in range(1, 11)])
    con.commit()
    con.close()
    return path
