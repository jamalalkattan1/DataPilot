"""Synthetic, banking-inspired database generator (no real data).

One logical schema is rendered under different naming conventions so that the
same business structure can be evaluated under clean, abbreviated and legacy
names. Generated data includes the awkward cases banks have: joint accounts,
multi-currency balances, reversed / cancelled / duplicated transactions,
posting vs transaction dates, parent-child customers, branch hierarchies,
archive / staging / temp tables and a polymorphic audit log."""
import random
import re
import sqlite3
from datetime import date, timedelta

LOGICAL = {
    "customer": ["customer_id", "customer_type", "segment", "full_name", "national_id", "parent_customer_id", "branch_id", "status", "opened_date", "kyc_status"],
    "branch": ["branch_id", "branch_name", "parent_branch_id", "branch_level"],
    "currency": ["currency_code", "currency_name", "decimals"],
    "fx_rate": ["rate_id", "currency_code", "rate_date", "rate_to_base"],
    "account": ["account_id", "customer_id", "branch_id", "account_type", "currency_code", "ledger_balance", "available_balance", "status", "opened_date", "closed_date"],
    "account_holder": ["account_id", "customer_id", "holder_role"],
    "bank_transaction": ["txn_id", "account_id", "txn_type", "debit_credit", "amount", "currency_code", "txn_date", "posting_date", "value_date", "status", "reversal_of_txn_id", "channel", "branch_id"],
    "loan": ["loan_id", "customer_id", "branch_id", "principal", "outstanding_amount", "currency_code", "interest_rate", "status", "maturity_date", "disbursed_date"],
    "installment": ["installment_id", "loan_id", "due_date", "due_amount", "paid_amount", "status"],
    "card": ["card_id", "account_id", "customer_id", "card_type", "status", "expiry_date", "credit_limit"],
    "atm": ["atm_id", "branch_id", "location"],
    "gl_account": ["gl_code", "gl_name", "gl_type"],
    "gl_entry": ["entry_id", "gl_code", "txn_id", "entry_date", "debit_amount", "credit_amount"],
    "aml_alert": ["alert_id", "account_id", "txn_id", "alert_type", "severity", "status", "raised_date"],
    "audit_log": ["log_id", "user_name", "action", "object_type", "object_id", "logged_at"],
    "txn_archive": ["txn_id", "account_id", "txn_type", "amount", "currency_code", "txn_date", "status"],
    "stg_txn_load": ["load_id", "raw_account", "raw_amount", "raw_date", "load_status"],
    "tmp_recon": ["recon_id", "account_id", "expected_amount", "actual_amount"],
}

TYPES = {"id": "INTEGER", "amount": "REAL", "balance": "REAL", "date": "TEXT", "rate": "REAL"}

STYLES = {
    "clean": {"words": {}, "table_fmt": "{}", "keep": True},
    "abbrev": {"words": {"customer": "cust", "account": "acct", "transaction": "txn", "branch": "br", "currency": "ccy", "amount": "amt",
                         "balance": "bal", "status": "sts", "date": "dt", "number": "no", "installment": "inst", "holder": "hldr",
                         "outstanding": "outstd", "principal": "prin", "interest": "int", "rate": "rt", "type": "typ", "parent": "par",
                         "bank": "", "alert": "alrt", "severity": "sev", "channel": "chn", "posting": "post", "value": "val",
                         "ledger": "ldg", "available": "avl", "loan": "ln", "segment": "seg", "national": "natl", "level": "lvl",
                         "reversal": "rev", "expiry": "exp", "limit": "lim", "location": "loc", "object": "obj", "action": "act",
                         "disbursed": "disb", "maturity": "mat", "opened": "opn", "closed": "cls", "load": "ld", "raw": "rw"},
               "table_fmt": "{}_mst", "keep": True},
    "legacy": {"words": {"customer": "cif", "account": "ac", "transaction": "tx", "branch": "brn", "currency": "cur", "amount": "am",
                         "balance": "bl", "status": "st", "date": "d", "installment": "ins", "holder": "hd", "outstanding": "os",
                         "principal": "pr", "interest": "ir", "type": "tp", "parent": "pa", "bank": "", "alert": "al", "severity": "sv",
                         "channel": "ch", "posting": "pt", "value": "vl", "ledger": "lg", "available": "av", "loan": "ln",
                         "segment": "sg", "national": "nt", "level": "lv", "reversal": "rv", "expiry": "ex", "limit": "lm",
                         "location": "lc", "object": "ob", "action": "ac2", "disbursed": "db", "maturity": "mt", "opened": "op",
                         "closed": "cl", "load": "ld", "raw": "rw", "name": "nm", "code": "cd", "id": "k", "full": "fl",
                         "credit": "cr", "debit": "dr", "due": "du", "paid": "pd", "entry": "en", "expected": "xp", "actual": "ac3"},
               "table_fmt": "{}_t", "keep": False},
}

REL = [("customer", "parent_customer_id", "customer", "customer_id"), ("customer", "branch_id", "branch", "branch_id"),
       ("branch", "parent_branch_id", "branch", "branch_id"), ("fx_rate", "currency_code", "currency", "currency_code"),
       ("account", "customer_id", "customer", "customer_id"), ("account", "branch_id", "branch", "branch_id"),
       ("account", "currency_code", "currency", "currency_code"), ("account_holder", "account_id", "account", "account_id"),
       ("account_holder", "customer_id", "customer", "customer_id"), ("bank_transaction", "account_id", "account", "account_id"),
       ("bank_transaction", "currency_code", "currency", "currency_code"), ("bank_transaction", "reversal_of_txn_id", "bank_transaction", "txn_id"),
       ("bank_transaction", "branch_id", "branch", "branch_id"), ("loan", "customer_id", "customer", "customer_id"),
       ("loan", "branch_id", "branch", "branch_id"), ("loan", "currency_code", "currency", "currency_code"),
       ("installment", "loan_id", "loan", "loan_id"), ("card", "account_id", "account", "account_id"),
       ("card", "customer_id", "customer", "customer_id"), ("atm", "branch_id", "branch", "branch_id"),
       ("gl_entry", "gl_code", "gl_account", "gl_code"), ("gl_entry", "txn_id", "bank_transaction", "txn_id"),
       ("aml_alert", "account_id", "account", "account_id"), ("aml_alert", "txn_id", "bank_transaction", "txn_id"),
       ("txn_archive", "account_id", "account", "account_id"), ("txn_archive", "currency_code", "currency", "currency_code"),
       ("tmp_recon", "account_id", "account", "account_id")]

MEANING = {"customer": (["customer"], []), "branch": (["branch"], []), "currency": (["currenc"], ["exchange", "rate"]),
           "fx_rate": (["exchange rate", "rates"], []), "account": (["customer account", "bank account", "financial account", "deposit account"], ["chart"]),
           "account_holder": (["holder", "joint", "customer accounts", "account-customer", "ownership"], ["chart"]),
           "bank_transaction": (["transaction"], ["ledger", "journal"]), "loan": (["loan"], ["installment"]),
           "installment": (["installment", "repayment"], []), "card": (["card"], []), "atm": (["atm", "terminal"], []),
           "gl_account": (["chart of accounts", "ledger account", "general ledger account"], []),
           "gl_entry": (["journal", "ledger entr", "general-ledger"], []), "aml_alert": (["alert", "compliance"], []),
           "audit_log": (["audit"], []), "txn_archive": (["transaction"], []),
           "stg_txn_load": (["staging", "temporary", "working"], []), "tmp_recon": (["reconcil"], [])}


def _phys_word(style, w):
    return STYLES[style]["words"].get(w, w)


def phys_col(style, col):
    parts = [_phys_word(style, w) for w in col.split("_")]
    return "_".join(p for p in parts if p) or col


def phys_table(style, name):
    base = "_".join(p for p in (_phys_word(style, w) for w in name.split("_")) if p) or name
    if name in ("txn_archive", "stg_txn_load", "tmp_recon", "audit_log"):
        return base if style != "legacy" else base + "_t"
    return STYLES[style]["table_fmt"].format(base)


class Names:
    def __init__(self, style):
        self.style = style

    def T(self, t):
        return phys_table(self.style, t)

    def C(self, t, c):
        return phys_col(self.style, c)


def build(path, style="clean", seed=7, scale=1.0, declare_fks=None):
    rnd = random.Random(seed)
    declare_fks = (style == "clean") if declare_fks is None else declare_fks
    n = Names(style)
    import os
    if os.path.exists(path):
        os.remove(path)
    conn = sqlite3.connect(path)
    pk = {t: (c[0],) for t, c in LOGICAL.items()}
    pk["account_holder"] = ("account_id", "customer_id")
    pk["fx_rate"] = ("rate_id",)
    no_pk = {"txn_archive", "stg_txn_load", "tmp_recon", "audit_log"} if style != "clean" else set()
    fks = {}
    for ct, cc, pt, pc in REL:
        fks.setdefault(ct, []).append((cc, pt, pc))
    for t, cols in LOGICAL.items():
        defs = []
        for c in cols:
            typ = "INTEGER" if c.endswith("_id") or c in ("decimals", "branch_level") else "REAL" if any(k in c for k in ("amount", "balance", "principal", "rate", "limit", "outstanding")) and c != "rate_date" else "TEXT"
            defs.append(f"{n.C(t, c)} {typ}")
        if t not in no_pk:
            defs.append("PRIMARY KEY (" + ", ".join(n.C(t, c) for c in pk[t]) + ")")
        if declare_fks:
            for cc, pt, pc in fks.get(t, []):
                defs.append(f"FOREIGN KEY ({n.C(t, cc)}) REFERENCES {n.T(pt)} ({n.C(pt, pc)})")
        conn.execute(f"CREATE TABLE {n.T(t)} ({', '.join(defs)})")

    def ins(t, rows):
        conn.executemany(f"INSERT INTO {n.T(t)} VALUES ({','.join('?' * len(LOGICAL[t]))})", rows)

    base = date(2025, 1, 1)
    d = lambda k: (base + timedelta(days=k)).isoformat()
    ccys = [("USD", "US Dollar", 2), ("EUR", "Euro", 2), ("JOD", "Jordanian Dinar", 3), ("GBP", "Pound Sterling", 2), ("AED", "UAE Dirham", 2)]
    ins("currency", ccys)
    ins("fx_rate", [(i * 10 + j, c[0], d(i * 30), round(rnd.uniform(0.2, 1.4), 4)) for i in range(6) for j, c in enumerate(ccys)])
    nb = max(12, int(24 * scale))
    regions = 4
    branches = [(i + 1, f"Region {i + 1}", None, 1) for i in range(regions)]
    branches += [(regions + i + 1, f"Branch {i + 1}", rnd.randint(1, regions), 2) for i in range(nb)]
    ins("branch", branches)
    branch_ids = [b[0] for b in branches if b[3] == 2]
    ncust = int(1500 * scale)
    custs = []
    for i in range(1, ncust + 1):
        corp = rnd.random() < 0.12
        parent = rnd.randint(1, i - 1) if corp and i > 20 and rnd.random() < 0.3 else None
        custs.append((i, "CORP" if corp else "RETAIL", rnd.choice(["MASS", "AFFLUENT", "PRIVATE"]) if not corp else rnd.choice(["SME", "LARGE"]),
                      f"Customer {i}", f"NID{rnd.randint(10**8, 10**9):09d}" if rnd.random() > 0.03 else None, parent,
                      rnd.choice(branch_ids), rnd.choice(["ACTIVE", "ACTIVE", "ACTIVE", "DORMANT", "CLOSED"]), d(-rnd.randint(30, 3000)),
                      rnd.choice(["VERIFIED", "VERIFIED", "PENDING", "EXPIRED"])))
    ins("customer", custs)
    accts, holders = [], []
    for i in range(1, int(3200 * scale) + 1):
        c = rnd.randint(1, ncust)
        ledger = round(rnd.uniform(-500, 90000), 2)
        accts.append((i, c, rnd.choice(branch_ids), rnd.choice(["SAVINGS", "CURRENT", "DEPOSIT"]), rnd.choice(ccys)[0], ledger,
                      round(ledger - rnd.choice([0, 0, 25, 100, 1500]), 2), rnd.choice(["ACTIVE", "ACTIVE", "ACTIVE", "FROZEN", "CLOSED"]),
                      d(-rnd.randint(10, 2500)), None))
        holders.append((i, c, "PRIMARY"))
        if rnd.random() < 0.15:
            other = rnd.randint(1, ncust)
            if other != c:
                holders.append((i, other, "JOINT"))
    ins("account", accts)
    ins("account_holder", holders)
    txns, tid = [], 0
    for _ in range(int(32000 * scale)):
        tid += 1
        a = rnd.choice(accts)
        k = rnd.randint(0, 330)
        status = rnd.choices(["COMPLETED", "PENDING", "REVERSED", "CANCELLED"], [86, 6, 5, 3])[0]
        typ = rnd.choice(["TRANSFER", "TRANSFER", "DEPOSIT", "WITHDRAWAL", "PAYMENT", "INTL_TRANSFER", "FEE"])
        txns.append([tid, a[0], typ, rnd.choice(["D", "C"]), round(rnd.uniform(5, 20000), 2), a[4], d(k),
                     d(k + rnd.choice([0, 0, 1, 2])), d(k + rnd.choice([0, 1])), status, None,
                     "SWIFT" if typ == "INTL_TRANSFER" else rnd.choice(["ONLINE", "BRANCH", "ATM", "POS"]), a[2]])
    for t in rnd.sample(txns, int(len(txns) * 0.03)):
        tid += 1
        txns.append([tid] + t[1:])
    revs = [t for t in txns if t[9] == "REVERSED"]
    for t in revs[: len(revs) // 2]:
        tid += 1
        txns.append([tid, t[1], t[2], "C" if t[3] == "D" else "D", t[4], t[5], t[6], t[7], t[8], "COMPLETED", t[0], t[11], t[12]])
    ins("bank_transaction", [tuple(t) for t in txns])
    loans, insts = [], []
    iid = 0
    for i in range(1, int(900 * scale) + 1):
        c = rnd.choice([x for x in custs[:400]]) if rnd.random() < 0.5 else rnd.choice(custs)
        pr = round(rnd.uniform(2000, 400000), 2)
        loans.append((i, c[0], rnd.choice(branch_ids), pr, round(pr * rnd.uniform(0.2, 1.0), 2), rnd.choice(ccys)[0], round(rnd.uniform(0.02, 0.14), 4),
                      rnd.choice(["ACTIVE", "ACTIVE", "CLOSED", "DEFAULT"]), d(rnd.randint(200, 2000)), d(-rnd.randint(30, 900))))
        for m in range(rnd.randint(4, 12)):
            iid += 1
            due = rnd.randint(-240, 200)
            paid = round(pr / 10, 2) if due < -30 and rnd.random() < 0.8 else 0
            insts.append((iid, i, d(due), round(pr / 10, 2), paid, "PAID" if paid else "PENDING"))
    ins("loan", loans)
    ins("installment", insts)
    ins("card", [(i, a[0], a[1], rnd.choice(["DEBIT", "CREDIT"]), rnd.choice(["ACTIVE", "ACTIVE", "BLOCKED", "EXPIRED"]), d(rnd.randint(-100, 1500)),
                  round(rnd.uniform(500, 20000), 2)) for i, a in enumerate(rnd.sample(accts, int(len(accts) * 0.5)), 1)])
    ins("atm", [(i, rnd.choice(branch_ids), f"Location {i}") for i in range(1, int(60 * scale) + 1)])
    gl = [(1000 + i, nm, tp) for i, (nm, tp) in enumerate([("Cash", "ASSET"), ("Loans", "ASSET"), ("Deposits", "LIABILITY"), ("Interest Income", "REVENUE"), ("Fees", "REVENUE"), ("Operating Expense", "EXPENSE")])]
    ins("gl_account", gl)
    ins("gl_entry", [(i, rnd.choice(gl)[0], rnd.randint(1, tid), d(rnd.randint(0, 330)), round(rnd.uniform(0, 5000), 2), round(rnd.uniform(0, 5000), 2)) for i in range(1, int(9000 * scale) + 1)])
    ins("aml_alert", [(i, rnd.choice(accts)[0], rnd.randint(1, tid), rnd.choice(["STRUCTURING", "HIGH_VALUE", "VELOCITY", "SANCTIONS"]),
                       rnd.choice(["LOW", "MEDIUM", "HIGH"]), rnd.choice(["OPEN", "OPEN", "CLOSED", "ESCALATED"]), d(rnd.randint(0, 330))) for i in range(1, int(500 * scale) + 1)])
    ins("audit_log", [(i, f"user{rnd.randint(1, 30)}", rnd.choice(["VIEW", "UPDATE", "EXPORT"]), rnd.choice(["ACCOUNT", "CUSTOMER", "LOAN"]),
                       rnd.randint(1, 900), d(rnd.randint(0, 330)) + " 10:00:00") for i in range(1, int(3000 * scale) + 1)])
    ins("txn_archive", [(i, rnd.choice(accts)[0], rnd.choice(["TRANSFER", "DEPOSIT"]), round(rnd.uniform(5, 5000), 2), rnd.choice(ccys)[0],
                         d(-rnd.randint(400, 1500)), "COMPLETED") for i in range(900001, 900001 + int(4000 * scale))])
    ins("stg_txn_load", [(i, f"{rnd.randint(1, 3000)}", str(round(rnd.uniform(1, 999), 2)), d(rnd.randint(0, 100)), rnd.choice(["NEW", "REJECTED"])) for i in range(1, int(800 * scale) + 1)])
    ins("tmp_recon", [(i, rnd.choice(accts)[0], round(rnd.uniform(1, 1000), 2), round(rnd.uniform(1, 1000), 2)) for i in range(1, int(300 * scale) + 1)])
    conn.commit()
    conn.close()
    return n


def questions(n):
    T, C = n.T, n.C
    t = T("bank_transaction")
    return [
        {"id": "B01", "q": "What is the total outstanding loan amount by branch and currency?", "gold": ["loan", "branch"],
         "sql": f"SELECT b.{C('branch','branch_name')}, l.{C('loan','currency_code')}, SUM(l.{C('loan','outstanding_amount')}) AS total FROM {T('loan')} l JOIN {T('branch')} b ON b.{C('branch','branch_id')} = l.{C('loan','branch_id')} GROUP BY b.{C('branch','branch_name')}, l.{C('loan','currency_code')}"},
        {"id": "B02", "q": "Which customers have multiple active accounts?", "gold": ["customer", "account"],
         "sql": f"SELECT c.{C('customer','customer_id')}, COUNT(*) AS n FROM {T('customer')} c JOIN {T('account')} a ON a.{C('account','customer_id')} = c.{C('customer','customer_id')} WHERE a.{C('account','status')} = 'ACTIVE' GROUP BY c.{C('customer','customer_id')} HAVING COUNT(*) > 1"},
        {"id": "B03", "q": "What were the total completed transfers in March 2025 by currency?", "gold": ["bank_transaction"],
         "sql": f"SELECT {C('bank_transaction','currency_code')}, SUM({C('bank_transaction','amount')}) FROM {t} WHERE {C('bank_transaction','txn_type')} = 'TRANSFER' AND {C('bank_transaction','status')} = 'COMPLETED' AND {C('bank_transaction','posting_date')} >= '2025-03-01' AND {C('bank_transaction','posting_date')} < '2025-04-01' GROUP BY {C('bank_transaction','currency_code')}"},
        {"id": "B04", "q": "What is the total ledger balance by currency?", "gold": ["account", "currency"],
         "sql": f"SELECT a.{C('account','currency_code')}, SUM(a.{C('account','ledger_balance')}) FROM {T('account')} a GROUP BY a.{C('account','currency_code')}"},
        {"id": "B05", "q": "Which loans have overdue installments?", "gold": ["loan", "installment"],
         "sql": f"SELECT DISTINCT l.{C('loan','loan_id')} FROM {T('loan')} l JOIN {T('installment')} i ON i.{C('installment','loan_id')} = l.{C('loan','loan_id')} WHERE i.{C('installment','due_date')} < '2025-06-30' AND i.{C('installment','status')} <> 'PAID'"},
        {"id": "B06", "q": "How many customers have active credit cards?", "gold": ["card", "customer"],
         "sql": f"SELECT COUNT(DISTINCT cd.{C('card','customer_id')}) FROM {T('card')} cd WHERE cd.{C('card','card_type')} = 'CREDIT' AND cd.{C('card','status')} = 'ACTIVE'"},
        {"id": "B07", "q": "What is the monthly transaction volume by branch?", "gold": ["bank_transaction", "branch"],
         "sql": f"SELECT b.{C('branch','branch_name')}, substr(x.{C('bank_transaction','txn_date')},1,7) AS month, COUNT(*) FROM {t} x JOIN {T('branch')} b ON b.{C('branch','branch_id')} = x.{C('bank_transaction','branch_id')} GROUP BY b.{C('branch','branch_name')}, month"},
        {"id": "B08", "q": "Which transactions were reversed?", "gold": ["bank_transaction"],
         "sql": f"SELECT {C('bank_transaction','txn_id')} FROM {t} WHERE {C('bank_transaction','status')} = 'REVERSED'"},
        {"id": "B09", "q": "What is the difference between ledger balance and available balance for each account?", "gold": ["account"],
         "sql": f"SELECT {C('account','account_id')}, {C('account','ledger_balance')} - {C('account','available_balance')} AS diff FROM {T('account')}"},
        {"id": "B10", "q": "Which corporate customers have the highest total loan exposure?", "gold": ["customer", "loan"],
         "sql": f"SELECT c.{C('customer','customer_id')}, l.{C('loan','currency_code')}, SUM(l.{C('loan','outstanding_amount')}) AS exposure FROM {T('customer')} c JOIN {T('loan')} l ON l.{C('loan','customer_id')} = c.{C('customer','customer_id')} WHERE c.{C('customer','customer_type')} = 'CORP' GROUP BY c.{C('customer','customer_id')}, l.{C('loan','currency_code')} ORDER BY exposure DESC"},
        {"id": "B11", "q": "How many international transfers were settled in April 2025?", "gold": ["bank_transaction"],
         "sql": f"SELECT COUNT(*) FROM {t} WHERE {C('bank_transaction','txn_type')} = 'INTL_TRANSFER' AND {C('bank_transaction','status')} = 'COMPLETED' AND {C('bank_transaction','value_date')} >= '2025-04-01' AND {C('bank_transaction','value_date')} < '2025-05-01'"},
        {"id": "B12", "q": "What is the distribution of deposit accounts by customer segment?", "gold": ["account", "customer"],
         "sql": f"SELECT c.{C('customer','segment')}, a.{C('account','currency_code')}, COUNT(*), SUM(a.{C('account','ledger_balance')}) FROM {T('account')} a JOIN {T('customer')} c ON c.{C('customer','customer_id')} = a.{C('account','customer_id')} WHERE a.{C('account','account_type')} = 'DEPOSIT' GROUP BY c.{C('customer','segment')}, a.{C('account','currency_code')}"},
        {"id": "B13", "q": "How many accounts does each region have?", "gold": ["account", "branch"],
         "sql": f"SELECT r.{C('branch','branch_name')}, COUNT(*) FROM {T('account')} a JOIN {T('branch')} b ON b.{C('branch','branch_id')} = a.{C('account','branch_id')} JOIN {T('branch')} r ON r.{C('branch','branch_id')} = b.{C('branch','parent_branch_id')} GROUP BY r.{C('branch','branch_name')}"},
        {"id": "B14", "q": "How many open AML alerts are there by severity?", "gold": ["aml_alert"],
         "sql": f"SELECT {C('aml_alert','severity')}, COUNT(*) FROM {T('aml_alert')} WHERE {C('aml_alert','status')} = 'OPEN' GROUP BY {C('aml_alert','severity')}"},
        {"id": "B15", "q": "Which accounts are joint accounts with more than one holder?", "gold": ["account_holder"],
         "sql": f"SELECT {C('account_holder','account_id')} FROM {T('account_holder')} GROUP BY {C('account_holder','account_id')} HAVING COUNT(*) > 1"},
        {"id": "B16", "q": "What is the total debit amount in the general ledger by GL account type?", "gold": ["gl_entry", "gl_account"],
         "sql": f"SELECT g.{C('gl_account','gl_type')}, SUM(e.{C('gl_entry','debit_amount')}) FROM {T('gl_entry')} e JOIN {T('gl_account')} g ON g.{C('gl_account','gl_code')} = e.{C('gl_entry','gl_code')} GROUP BY g.{C('gl_account','gl_type')}"},
    ]
