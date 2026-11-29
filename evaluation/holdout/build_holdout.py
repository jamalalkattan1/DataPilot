"""Builds the frozen holdout family: three structurally different synthetic banking databases plus their ground truth.

    python evaluation/holdout/build_holdout.py --out evaluation/holdout/frozen

Authored by the same engineer as the engine, so it is NOT an independent third-party benchmark; it is frozen (SHA-256
manifest) and must be evaluated once, never tuned on."""
import argparse
import hashlib
import json
import os
import random
import sqlite3
from datetime import date, timedelta

BASE = date(2025, 1, 1)


def d(k):
    return (BASE + timedelta(days=k)).isoformat()


def _db(path, ddl, fill, seed):
    if os.path.exists(path):
        os.remove(path)
    con = sqlite3.connect(path)
    for s in ddl:
        con.execute(s)
    fill(con, random.Random(seed))
    con.commit()
    con.close()


def _ins(con, t, rows):
    if rows:
        con.executemany(f"INSERT INTO {t} VALUES ({','.join('?' * len(rows[0]))})", rows)


# ---------------------------------------------------------------- DB1: mainframe-style core banking
CORE_DDL = [
    "CREATE TABLE CIFMAST (CIF_NO INTEGER PRIMARY KEY, CIF_TYP TEXT, CIF_NM TEXT, BRN_CD INTEGER, CIF_STAT TEXT, OPN_DT TEXT)",
    "CREATE TABLE BRNTBL (BRN_CD INTEGER PRIMARY KEY, BRN_NM TEXT, REGION_CD TEXT)",
    "CREATE TABLE CCYTBL (CCY_ISO TEXT PRIMARY KEY, CCY_DESC TEXT, MINOR_UNITS INTEGER)",
    "CREATE TABLE DDAMAST (DDA_NO INTEGER PRIMARY KEY, CIF_NO INTEGER, BRN_CD INTEGER, CCY_ISO TEXT, LEDGER_BAL REAL, AVAIL_BAL REAL, DDA_STAT TEXT, OPN_DT TEXT)",
    "CREATE TABLE TXNJRNL (JRN_SEQ INTEGER PRIMARY KEY, DDA_NO INTEGER, TXN_CD TEXT, DRCR_IND TEXT, TXN_AMT REAL, CCY_ISO TEXT, POST_DT TEXT, VALUE_DT TEXT, TXN_STAT TEXT, ORIG_JRN_SEQ INTEGER)",
    "CREATE TABLE LNMAST (LN_NO INTEGER PRIMARY KEY, CIF_NO INTEGER, CCY_ISO TEXT, PRINCIPAL_AMT REAL, OUTSTANDING_BAL REAL, INT_PCT REAL, LN_STAT TEXT, MAT_DT TEXT)",
    "CREATE TABLE LNSCHED (SCHED_ID INTEGER PRIMARY KEY, LN_NO INTEGER, DUE_DT TEXT, DUE_AMT REAL, PAID_AMT REAL)",
    "CREATE TABLE GLMAST (GL_NO INTEGER PRIMARY KEY, GL_DESC TEXT, GL_CLASS TEXT)",
    "CREATE TABLE GLPOST (POST_ID INTEGER PRIMARY KEY, GL_NO INTEGER, JRN_SEQ INTEGER, DR_AMT REAL, CR_AMT REAL, POST_DT TEXT)",
    "CREATE TABLE EODWRK01 (REC_ID INTEGER PRIMARY KEY, RAW_LINE TEXT, LOAD_FLG TEXT)",
]


def _core(con, r):
    ccy = [("JOD", "Jordanian dinar", 3), ("USD", "US dollar", 2), ("EUR", "Euro", 2)]
    _ins(con, "CCYTBL", ccy)
    _ins(con, "BRNTBL", [(i, f"Branch {i}", r.choice(["N", "S", "C"])) for i in range(1, 9)])
    _ins(con, "CIFMAST", [(i, r.choice(["IND", "COR"]), f"Name {i}", r.randint(1, 8), r.choice(["A", "A", "A", "D", "C"]), d(-r.randint(10, 2000))) for i in range(1, 301)])
    accts = []
    for i in range(1, 501):
        led = round(r.uniform(-300, 60000), 2)
        accts.append((i, r.randint(1, 300), r.randint(1, 8), r.choice(ccy)[0], led, round(led - r.choice([0, 0, 40, 900]), 2), r.choice(["A", "A", "F", "C"]), d(-r.randint(10, 1500))))
    _ins(con, "DDAMAST", accts)
    tx = []
    for j in range(1, 3001):
        a = r.choice(accts)
        k = r.randint(0, 300)
        tx.append((j, a[0], r.choice(["TRF", "DEP", "WDL", "FEE", "PMT"]), r.choice(["D", "C"]), round(r.uniform(5, 9000), 2), a[3], d(k), d(k + r.choice([0, 1, 2])), r.choice(["P", "P", "P", "P", "R", "X", "W"]), None))
    _ins(con, "TXNJRNL", tx)
    ln = [(i, r.randint(1, 300), r.choice(ccy)[0], round(r.uniform(2000, 90000), 2), 0, round(r.uniform(2, 12), 2), r.choice(["A", "A", "C", "D"]), d(r.randint(100, 1500))) for i in range(1, 151)]
    ln = [(a, b, c, p, round(p * r.uniform(.2, 1), 2), i, s, m) for a, b, c, p, _, i, s, m in ln]
    _ins(con, "LNMAST", ln)
    sch, sid = [], 0
    for l in ln:
        for m in range(r.randint(3, 8)):
            sid += 1
            sch.append((sid, l[0], d(r.randint(-200, 200)), round(l[3] / 10, 2), r.choice([0, round(l[3] / 10, 2)])))
    _ins(con, "LNSCHED", sch)
    gl = [(1100 + i, nm, cl) for i, (nm, cl) in enumerate([("Cash and balances", "A"), ("Customer loans", "A"), ("Customer deposits", "L"), ("Interest income", "R"), ("Fee income", "R"), ("Operating cost", "E")])]
    _ins(con, "GLMAST", gl)
    _ins(con, "GLPOST", [(i, r.choice(gl)[0], r.randint(1, 3000), round(r.uniform(0, 4000), 2), round(r.uniform(0, 4000), 2), d(r.randint(0, 300))) for i in range(1, 801)])
    _ins(con, "EODWRK01", [(i, f"{r.randint(1, 500)}|{r.randint(1, 999)}", r.choice(["0", "1"])) for i in range(1, 121)])


CORE_TRUTH = {
    "tables": {"CIFMAST": ["customer"], "BRNTBL": ["branch"], "CCYTBL": ["currenc"], "DDAMAST": ["account", "deposit"], "TXNJRNL": ["transaction"],
               "LNMAST": ["loan"], "LNSCHED": ["installment", "repayment", "schedule"], "GLMAST": ["chart of accounts", "ledger account"],
               "GLPOST": ["journal", "ledger entr", "general-ledger", "posting"], "EODWRK01": ["staging", "temporary", "working"]},
    "columns": {"DDAMAST.LEDGER_BAL": "ledger_balance", "DDAMAST.AVAIL_BAL": "available_balance", "TXNJRNL.POST_DT": "posting_date",
                "TXNJRNL.VALUE_DT": "value_date", "TXNJRNL.TXN_AMT": "monetary_amount", "TXNJRNL.CCY_ISO": "currency_code", "LNMAST.OUTSTANDING_BAL": "outstanding_balance",
                "TXNJRNL.DRCR_IND": "debit_credit_indicator"},
    "relationships": [["DDAMAST", "CIF_NO", "CIFMAST", "CIF_NO"], ["DDAMAST", "BRN_CD", "BRNTBL", "BRN_CD"], ["DDAMAST", "CCY_ISO", "CCYTBL", "CCY_ISO"],
                      ["TXNJRNL", "DDA_NO", "DDAMAST", "DDA_NO"], ["TXNJRNL", "CCY_ISO", "CCYTBL", "CCY_ISO"], ["LNMAST", "CIF_NO", "CIFMAST", "CIF_NO"],
                      ["LNSCHED", "LN_NO", "LNMAST", "LN_NO"], ["GLPOST", "GL_NO", "GLMAST", "GL_NO"], ["GLPOST", "JRN_SEQ", "TXNJRNL", "JRN_SEQ"],
                      ["CIFMAST", "BRN_CD", "BRNTBL", "BRN_CD"]],
    "questions": [
        ["What is the total ledger balance of all deposit accounts by currency?", ["DDAMAST"], "hard"],
        ["How many posted transactions were there per branch last month?", ["TXNJRNL", "DDAMAST", "BRNTBL"], "medium"],
        ["Which loans have overdue instalments?", ["LNMAST", "LNSCHED"], "medium"],
        ["Total outstanding loans by customer name", ["LNMAST", "CIFMAST"], "easy"],
        ["Show the general ledger debit total by GL description", ["GLPOST", "GLMAST"], "medium"],
        ["List reversed transactions with their account holder", ["TXNJRNL", "DDAMAST", "CIFMAST"], "hard"]],
}

# ---------------------------------------------------------------- DB2: normalised payments platform
PAY_DDL = [
    "CREATE TABLE parties (party_id INTEGER PRIMARY KEY, legal_name TEXT, party_kind TEXT, onboarded_on TEXT, risk_rating TEXT)",
    "CREATE TABLE party_accounts (account_ref INTEGER PRIMARY KEY, party_id INTEGER REFERENCES parties(party_id), iban TEXT, account_currency TEXT, booked_balance REAL, cleared_balance REAL, account_state TEXT)",
    "CREATE TABLE counterparties (counterparty_id INTEGER PRIMARY KEY, display_name TEXT, bic TEXT, country TEXT)",
    "CREATE TABLE payment_instructions (instruction_id INTEGER PRIMARY KEY, debtor_account INTEGER REFERENCES party_accounts(account_ref), counterparty_id INTEGER REFERENCES counterparties(counterparty_id), instructed_amount REAL, instructed_currency TEXT, requested_execution_date TEXT, instruction_state TEXT)",
    "CREATE TABLE payment_events (event_id INTEGER PRIMARY KEY, instruction_id INTEGER REFERENCES payment_instructions(instruction_id), event_type TEXT, event_time TEXT, settled_amount REAL, settlement_date TEXT)",
    "CREATE TABLE settlement_batches (batch_id INTEGER PRIMARY KEY, scheme TEXT, cutoff_time TEXT, total_amount REAL, batch_state TEXT)",
    "CREATE TABLE batch_items (batch_id INTEGER REFERENCES settlement_batches(batch_id), event_id INTEGER REFERENCES payment_events(event_id))",
    "CREATE TABLE fee_schedule (fee_code TEXT PRIMARY KEY, fee_description TEXT, flat_fee REAL, fee_percent REAL)",
    "CREATE TABLE fx_quotes (quote_id INTEGER PRIMARY KEY, sell_currency TEXT, buy_currency TEXT, quoted_rate REAL, quoted_at TEXT)",
    "CREATE TABLE sanctions_hits (hit_id INTEGER PRIMARY KEY, instruction_id INTEGER REFERENCES payment_instructions(instruction_id), list_name TEXT, match_score REAL, review_state TEXT)",
]


def _pay(con, r):
    cur = ["JOD", "USD", "EUR", "GBP"]
    _ins(con, "parties", [(i, f"Party {i}", r.choice(["person", "company"]), d(-r.randint(5, 1500)), r.choice(["low", "medium", "high"])) for i in range(1, 251)])
    accts = [(i, r.randint(1, 250), f"JO{r.randint(10**9, 10**10 - 1)}", r.choice(cur), round(r.uniform(0, 80000), 2), 0, r.choice(["open", "open", "blocked", "closed"])) for i in range(1, 401)]
    accts = [(a, p, ib, c, bk, round(bk - r.choice([0, 0, 120, 2000]), 2), s) for a, p, ib, c, bk, _, s in accts]
    _ins(con, "party_accounts", accts)
    _ins(con, "counterparties", [(i, f"Counterparty {i}", f"BIC{r.randint(1000, 9999)}", r.choice(["JO", "AE", "DE", "US"])) for i in range(1, 121)])
    ins_rows = [(i, r.choice(accts)[0], r.randint(1, 120), round(r.uniform(10, 25000), 2), r.choice(cur), d(r.randint(0, 300)), r.choice(["accepted", "executed", "executed", "rejected", "cancelled"])) for i in range(1, 2001)]
    _ins(con, "payment_instructions", ins_rows)
    ev = [(i, r.randint(1, 2000), r.choice(["submitted", "cleared", "settled", "returned"]), d(r.randint(0, 300)) + " 09:00:00", round(r.uniform(10, 25000), 2), d(r.randint(0, 300))) for i in range(1, 3001)]
    _ins(con, "payment_events", ev)
    _ins(con, "settlement_batches", [(i, r.choice(["RTGS", "ACH", "CARD"]), d(r.randint(0, 300)) + " 16:00:00", round(r.uniform(1e5, 5e6), 2), r.choice(["open", "closed"])) for i in range(1, 61)])
    _ins(con, "batch_items", [(r.randint(1, 60), r.randint(1, 3000)) for _ in range(1500)])
    _ins(con, "fee_schedule", [("WIRE", "Outgoing wire fee", 15.0, 0.0), ("ACH", "ACH fee", 1.0, 0.0), ("FX", "FX margin", 0.0, 0.75), ("CARD", "Card scheme fee", 0.0, 1.2)])
    _ins(con, "fx_quotes", [(i, r.choice(cur), r.choice(cur), round(r.uniform(.2, 4), 5), d(r.randint(0, 300)) + " 10:00:00") for i in range(1, 401)])
    _ins(con, "sanctions_hits", [(i, r.randint(1, 2000), r.choice(["OFAC", "EU", "UN"]), round(r.uniform(.5, 1), 2), r.choice(["open", "cleared", "escalated"])) for i in range(1, 151)])


PAY_TRUTH = {
    "tables": {"parties": ["customer", "part"], "party_accounts": ["account"], "counterparties": ["counterpart", "beneficiar", "supplier", "vendor"],
               "payment_instructions": ["payment"], "payment_events": ["payment", "event", "settlement", "transaction"], "settlement_batches": ["settlement", "batch"],
               "batch_items": ["batch", "settlement", "link"], "fee_schedule": ["fee", "price"], "fx_quotes": ["exchange rate", "rate"], "sanctions_hits": ["alert", "compliance", "sanction", "risk"]},
    "columns": {"party_accounts.booked_balance": "ledger_balance", "party_accounts.cleared_balance": "cleared_balance", "payment_instructions.instructed_amount": "monetary_amount",
                "payment_instructions.instructed_currency": "currency_code", "payment_events.settlement_date": "settlement_date",
                "payment_events.settled_amount": "monetary_amount", "party_accounts.account_currency": "currency_code"},
    "relationships": [["party_accounts", "party_id", "parties", "party_id"], ["payment_instructions", "debtor_account", "party_accounts", "account_ref"],
                      ["payment_instructions", "counterparty_id", "counterparties", "counterparty_id"], ["payment_events", "instruction_id", "payment_instructions", "instruction_id"],
                      ["batch_items", "batch_id", "settlement_batches", "batch_id"], ["batch_items", "event_id", "payment_events", "event_id"],
                      ["sanctions_hits", "instruction_id", "payment_instructions", "instruction_id"]],
    "questions": [
        ["Total settled amount per settlement batch scheme", ["payment_events", "batch_items", "settlement_batches"], "hard"],
        ["How many payment instructions were rejected by currency?", ["payment_instructions"], "easy"],
        ["Which parties have open sanctions hits?", ["sanctions_hits", "payment_instructions", "party_accounts", "parties"], "hard"],
        ["What is the sum of cleared balances per account currency?", ["party_accounts"], "medium"],
        ["List counterparties with executed payments over 10000", ["payment_instructions", "counterparties"], "medium"]],
}

# ---------------------------------------------------------------- DB3: denormalised reporting mart
MART_DDL = [
    "CREATE TABLE dim_branch (branch_key INTEGER PRIMARY KEY, branch_name TEXT, region_name TEXT)",
    "CREATE TABLE dim_product (product_key INTEGER PRIMARY KEY, product_name TEXT, product_family TEXT)",
    "CREATE TABLE rpt_account_position_daily (snapshot_date TEXT, account_number INTEGER, customer_number INTEGER, customer_name TEXT, branch_key INTEGER, product_key INTEGER, currency TEXT, closing_ledger_balance REAL, closing_available_balance REAL, account_status TEXT)",
    "CREATE TABLE rpt_txn_monthly (month_start TEXT, branch_key INTEGER, product_key INTEGER, currency TEXT, txn_count INTEGER, total_debits REAL, total_credits REAL)",
    "CREATE TABLE fact_loan_snapshot (as_of_date TEXT, loan_number INTEGER, customer_number INTEGER, branch_key INTEGER, product_key INTEGER, currency TEXT, sanctioned_amount REAL, outstanding_principal REAL, days_past_due INTEGER, stage TEXT)",
    "CREATE TABLE rpt_customer_360 (customer_number INTEGER PRIMARY KEY, customer_name TEXT, segment TEXT, total_deposits_jod REAL, total_loans_jod REAL, last_activity_date TEXT)",
    "CREATE TABLE etl_run_log (run_id INTEGER PRIMARY KEY, job_name TEXT, started_at TEXT, finished_at TEXT, rows_loaded INTEGER, run_status TEXT)",
    "CREATE TABLE tmp_branch_remap (old_branch INTEGER, new_branch INTEGER)",
]


def _mart(con, r):
    _ins(con, "dim_branch", [(i, f"Branch {i}", r.choice(["North", "South", "Central"])) for i in range(1, 11)])
    _ins(con, "dim_product", [(i, nm, fam) for i, (nm, fam) in enumerate([("Current account", "deposits"), ("Savings account", "deposits"), ("Personal loan", "lending"), ("Mortgage", "lending"), ("Credit card", "cards")], 1)])
    cur = ["JOD", "USD", "EUR"]
    pos = []
    for acct in range(1, 301):
        cust = r.randint(1, 200)
        for m in range(4):
            led = round(r.uniform(0, 70000), 2)
            pos.append((d(m * 30), acct, cust, f"Customer {cust}", r.randint(1, 10), r.randint(1, 2), r.choice(cur), led, round(led - r.choice([0, 0, 75]), 2), r.choice(["active", "active", "dormant"])))
    _ins(con, "rpt_account_position_daily", pos)
    _ins(con, "rpt_txn_monthly", [(d(m * 30), b, p, c, r.randint(10, 900), round(r.uniform(1e4, 9e5), 2), round(r.uniform(1e4, 9e5), 2)) for m in range(10) for b in range(1, 11) for p in (1, 2) for c in cur][:600])
    _ins(con, "fact_loan_snapshot", [(d(m * 30), ln, r.randint(1, 200), r.randint(1, 10), r.choice([3, 4]), r.choice(cur), round(r.uniform(5000, 300000), 2), round(r.uniform(1000, 250000), 2), r.choice([0, 0, 0, 15, 45, 95]), r.choice(["stage1", "stage1", "stage2", "stage3"])) for m in range(3) for ln in range(1, 121)])
    _ins(con, "rpt_customer_360", [(i, f"Customer {i}", r.choice(["retail", "sme", "corporate"]), round(r.uniform(0, 1e5), 2), round(r.uniform(0, 3e5), 2), d(r.randint(0, 300))) for i in range(1, 201)])
    _ins(con, "etl_run_log", [(i, r.choice(["load_positions", "load_loans", "build_360"]), d(i) + " 01:00:00", d(i) + " 01:20:00", r.randint(1000, 90000), r.choice(["ok", "ok", "failed"])) for i in range(1, 101)])
    _ins(con, "tmp_branch_remap", [(i, i + 100) for i in range(1, 6)])


MART_TRUTH = {
    "tables": {"dim_branch": ["branch"], "dim_product": ["product"], "rpt_account_position_daily": ["account", "balance", "snapshot", "position"],
               "rpt_txn_monthly": ["transaction", "monthly", "summary", "volume"], "fact_loan_snapshot": ["loan"], "rpt_customer_360": ["customer"],
               "etl_run_log": ["log", "job", "etl", "audit", "load"], "tmp_branch_remap": ["temporary", "staging", "working", "branch", "mapping"]},
    "columns": {"rpt_account_position_daily.closing_ledger_balance": "ledger_balance", "rpt_account_position_daily.closing_available_balance": "available_balance",
                "rpt_account_position_daily.currency": "currency_code", "fact_loan_snapshot.outstanding_principal": "outstanding_balance",
                "rpt_txn_monthly.total_debits": "monetary_amount", "rpt_txn_monthly.total_credits": "monetary_amount"},
    "relationships": [["rpt_account_position_daily", "branch_key", "dim_branch", "branch_key"], ["rpt_account_position_daily", "product_key", "dim_product", "product_key"],
                      ["rpt_account_position_daily", "customer_number", "rpt_customer_360", "customer_number"], ["rpt_txn_monthly", "branch_key", "dim_branch", "branch_key"],
                      ["rpt_txn_monthly", "product_key", "dim_product", "product_key"], ["fact_loan_snapshot", "customer_number", "rpt_customer_360", "customer_number"],
                      ["fact_loan_snapshot", "branch_key", "dim_branch", "branch_key"], ["fact_loan_snapshot", "product_key", "dim_product", "product_key"]],
    "questions": [
        ["Total closing ledger balance by branch region", ["rpt_account_position_daily", "dim_branch"], "medium"],
        ["Which customers have loans more than 90 days past due?", ["fact_loan_snapshot", "rpt_customer_360"], "medium"],
        ["Monthly transaction count by product family", ["rpt_txn_monthly", "dim_product"], "medium"],
        ["Which ETL jobs failed?", ["etl_run_log"], "easy"],
        ["Outstanding principal of mortgages by branch", ["fact_loan_snapshot", "dim_product", "dim_branch"], "hard"]],
}

FAMILY = {"core_mainframe": (CORE_DDL, _core, CORE_TRUTH, 9101), "payments_normalised": (PAY_DDL, _pay, PAY_TRUTH, 9102), "reporting_mart": (MART_DDL, _mart, MART_TRUTH, 9103)}


def _sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def build(out):
    os.makedirs(out, exist_ok=True)
    manifest = {}
    for name, (ddl, fill, truth, seed) in FAMILY.items():
        db = os.path.join(out, f"{name}.db")
        _db(db, ddl, fill, seed)
        tp = os.path.join(out, f"{name}.truth.json")
        json.dump(truth, open(tp, "w"), indent=1, sort_keys=True)
        manifest[name] = {"db_sha256": _sha(db), "truth_sha256": _sha(tp)}
    json.dump(manifest, open(os.path.join(out, "MANIFEST.json"), "w"), indent=1)
    return manifest


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "frozen"))
    print(json.dumps(build(ap.parse_args().out), indent=1))
