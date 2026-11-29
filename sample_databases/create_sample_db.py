"""Run once (already done -- demo_company.db is committed) to regenerate the
built-in demo database used when no real DB is connected. Mirrors the
Employees/Departments/Orders/Customers/Products example tables from the
project spec so the app works out of the box."""
import os
import random
import sqlite3
from datetime import date, timedelta

DB_PATH = os.path.join(os.path.dirname(__file__), "demo_company.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)

conn = sqlite3.connect(DB_PATH)
cur = conn.cursor()

cur.executescript("""
CREATE TABLE Departments (
    Department_ID INTEGER PRIMARY KEY,
    Department_Name TEXT NOT NULL
);

CREATE TABLE Employees (
    Employee_ID INTEGER PRIMARY KEY,
    Name TEXT NOT NULL,
    Age INTEGER,
    Salary DECIMAL,
    MaritalStatus TEXT,
    Hire_Date DATE,
    Department_ID INTEGER,
    FOREIGN KEY (Department_ID) REFERENCES Departments(Department_ID)
);

CREATE TABLE Customers (
    Customer_ID INTEGER PRIMARY KEY,
    Name TEXT NOT NULL,
    City TEXT
);

CREATE TABLE Products (
    Product_ID INTEGER PRIMARY KEY,
    Product_Name TEXT NOT NULL,
    Category TEXT,
    Price DECIMAL
);

CREATE TABLE Orders (
    Order_ID INTEGER PRIMARY KEY,
    Customer_ID INTEGER,
    Product_ID INTEGER,
    Quantity INTEGER,
    Order_Date DATE,
    FOREIGN KEY (Customer_ID) REFERENCES Customers(Customer_ID),
    FOREIGN KEY (Product_ID) REFERENCES Products(Product_ID)
);
""")

departments = ["HR", "IT", "Sales", "Finance", "Marketing"]
for i, d in enumerate(departments, start=1):
    cur.execute("INSERT INTO Departments VALUES (?, ?)", (i, d))

first_names = ["Sara", "Omar", "Lina", "Yousef", "Rana", "Khaled", "Maya", "Ziad", "Nour", "Hadi"]
last_names = ["Al-Amin", "Haddad", "Khalil", "Nasser", "Saleh", "Odeh", "Farah", "Btoush"]
random.seed(42)
for emp_id in range(1, 121):
    name = f"{random.choice(first_names)} {random.choice(last_names)}"
    age = random.randint(22, 58)
    salary = round(random.uniform(500, 3200), 2)
    marital = random.choice(["Single", "Married"])
    hire_date = date(2025, 1, 1) + timedelta(days=random.randint(0, 700))
    dept_id = random.randint(1, len(departments))
    cur.execute(
        "INSERT INTO Employees VALUES (?, ?, ?, ?, ?, ?, ?)",
        (emp_id, name, age, salary, marital, hire_date.isoformat(), dept_id),
    )

cities = ["Amman", "Zarqa", "Irbid", "Aqaba"]
for cid in range(1, 41):
    cur.execute("INSERT INTO Customers VALUES (?, ?, ?)",
                (cid, f"Customer {cid}", random.choice(cities)))

products = [
    ("Laptop", "Electronics", 650), ("Phone", "Electronics", 400),
    ("Desk", "Furniture", 150), ("Chair", "Furniture", 90),
    ("Monitor", "Electronics", 220), ("Notebook", "Stationery", 3),
]
for pid, (name, cat, price) in enumerate(products, start=1):
    cur.execute("INSERT INTO Products VALUES (?, ?, ?, ?)", (pid, name, cat, price))

for order_id in range(1, 201):
    customer_id = random.randint(1, 40)
    product_id = random.randint(1, len(products))
    qty = random.randint(1, 5)
    order_date = date(2025, 6, 1) + timedelta(days=random.randint(0, 300))
    cur.execute("INSERT INTO Orders VALUES (?, ?, ?, ?, ?)",
                (order_id, customer_id, product_id, qty, order_date.isoformat()))

conn.commit()
conn.close()
print(f"Created demo database at {DB_PATH}")
