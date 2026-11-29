"""Validation sets: structurally and lexically different from dev; consulted to check, not to tune per-case."""
CORE = {"industry": "banking", "declare": ["acct_xref"], "tables": [
    {"t": "cust_profile", "n": 400, "m": ["customer", "client", "party", "profile"], "c": [("cust_no", "pk"), ("cust_nm", "name"), ("seg_cd", "cat", ["R", "S", "C"]), ("onboard_dt", "date", 2000)]},
    {"t": "agency_dir", "n": 12, "m": ["branch", "agency", "office", "location"], "c": [("agy_no", "pk"), ("agy_nm", "name"), ("zone_cd", "cat", ["N", "S", "C"])]},
    {"t": "casa_acct", "n": 700, "m": ["account", "current", "savings", "deposit"], "c": [("acct_no", "pk"), ("cust_no", "fk", "cust_profile"), ("agy_no", "fk", "agency_dir"), ("curr_cd", "ccy"), ("ledger_bal", "bal", 0, 1e5), ("avail_bal", "bal", 0, 1e5), ("opened_dt", "date", 1500)]},
    {"t": "acct_xref", "n": 200, "m": ["account", "holder", "joint", "relationship", "link", "xref"], "c": [("acct_no", "fk", "casa_acct"), ("cust_no", "fk", "cust_profile"), ("role_cd", "cat", ["JOINT", "AUTH"])]},
    {"t": "posting_entries", "n": 5000, "m": ["posting", "entry", "transaction", "journal", "ledger"], "c": [("post_id", "pk"), ("acct_no", "fk", "casa_acct"), ("post_dt", "date", 300), ("val_dt", "date", 300), ("post_amt", "amt", 1, 20000), ("curr_cd", "ccy"), ("dc_flag", "cat", ["D", "C"]), ("post_sts", "cat", ["POSTED", "PEND", "REV"])]},
    {"t": "term_loans", "n": 250, "m": ["loan", "credit", "facility", "lending"], "c": [("loan_no", "pk"), ("cust_no", "fk", "cust_profile"), ("sanction_amt", "amt", 1e3, 5e5), ("os_amt", "amt", 0, 5e5), ("curr_cd", "ccy"), ("roi_pct", "pct")]},
    {"t": "emi_calendar", "n": 2000, "m": ["installment", "instalment", "schedule", "repayment", "emi", "amortization"], "c": [("emi_id", "pk"), ("loan_no", "fk", "term_loans"), ("due_dt", "date", 300), ("emi_amt", "amt", 50, 5000), ("paid_dt", "date", 300)]},
    {"t": "cheque_book", "n": 600, "m": ["cheque", "check", "chequebook"], "c": [("chq_id", "pk"), ("acct_no", "fk", "casa_acct"), ("leaves_cnt", "int", 10, 50), ("issued_dt", "date", 500)]},
    {"t": "kyc_review", "n": 350, "m": ["kyc", "review", "compliance", "due diligence", "verification"], "c": [("rev_id", "pk"), ("cust_no", "fk", "cust_profile"), ("rev_dt", "date", 400), ("outcome", "cat", ["OK", "REFER", "EXPIRED"])]},
], "important": {"casa_acct.ledger_bal": "ledger_balance", "posting_entries.post_amt": "monetary_amount", "posting_entries.val_dt": "value_date", "posting_entries.dc_flag": "debit_credit_indicator"},
 "questions": [["Total posted amount per agency", ["posting_entries", "casa_acct", "agency_dir"], "hard"], ["Overdue instalments per loan", ["emi_calendar", "term_loans"], "easy"],
               ["Customers with joint accounts", ["acct_xref", "cust_profile"], "medium"], ["Ledger balance per customer segment", ["casa_acct", "cust_profile"], "medium"]]}

TELCO = {"industry": "telecom", "declare": [], "tables": [
    {"t": "acct_holders", "n": 500, "m": ["customer", "account", "holder", "subscriber"], "c": [("holder_id", "pk"), ("holder_nm", "name"), ("kind", "cat", ["CONSUMER", "ENTERPRISE"])]},
    {"t": "service_lines", "n": 800, "m": ["service", "line", "subscription", "number"], "c": [("line_id", "pk"), ("holder_id", "fk", "acct_holders"), ("msisdn", "code", "7"), ("activated_on", "date", 900)]},
    {"t": "rate_cards", "n": 18, "m": ["rate", "tariff", "plan", "price"], "c": [("card_id", "pk"), ("card_name", "name"), ("per_min", "amt", 0.01, 0.5)]},
    {"t": "usage_events", "n": 8000, "m": ["usage", "event", "call", "record", "session"], "c": [("evt_id", "pk"), ("line_id", "fk", "service_lines"), ("card_id", "fk", "rate_cards"), ("started_ts", "ts"), ("secs", "int", 1, 7200), ("charge_amt", "amt", 0.01, 40)]},
    {"t": "invoices_t", "n": 2500, "m": ["invoice", "bill"], "c": [("inv_id", "pk"), ("holder_id", "fk", "acct_holders"), ("issued_on", "date", 300), ("inv_total", "amt", 5, 900), ("inv_ccy", "ccy"), ("settled_flag", "cat", ["Y", "N"])]},
    {"t": "payments_in", "n": 2000, "m": ["payment", "receipt", "collection"], "c": [("rcpt_id", "pk"), ("inv_id", "fk", "invoices_t"), ("rcpt_amt", "amt", 5, 900), ("rcpt_dt", "date", 300)]},
    {"t": "tower_sites", "n": 90, "m": ["tower", "site", "cell", "base station", "network"], "c": [("tower_id", "pk"), ("tower_name", "name"), ("zone", "cat", ["N", "S", "C"])]},
    {"t": "fault_tickets", "n": 300, "m": ["fault", "ticket", "incident", "outage"], "c": [("flt_id", "pk"), ("tower_id", "fk", "tower_sites"), ("raised_ts", "ts"), ("prio", "cat", ["P1", "P2", "P3"])]},
], "important": {"invoices_t.inv_total": "monetary_amount", "invoices_t.inv_ccy": "currency_code", "payments_in.rcpt_amt": "monetary_amount"},
 "questions": [["Revenue per rate card", ["usage_events", "rate_cards"], "easy"], ["Unsettled invoices per holder kind", ["invoices_t", "acct_holders"], "medium"],
               ["P1 faults per zone", ["fault_tickets", "tower_sites"], "medium"], ["Payments received per customer", ["payments_in", "invoices_t", "acct_holders"], "hard"]]}

HEALTH = {"industry": "healthcare", "declare": [], "tables": [
    {"t": "persons", "n": 450, "m": ["patient", "person"], "c": [("person_id", "pk"), ("pname", "name"), ("dob", "date", 20000)]},
    {"t": "clinicians", "n": 35, "m": ["clinician", "doctor", "physician", "provider", "staff"], "c": [("clin_id", "pk"), ("clin_name", "name"), ("dept", "cat", ["ICU", "ER", "OPD"])]},
    {"t": "stays", "n": 1800, "m": ["stay", "admission", "encounter", "visit", "episode"], "c": [("stay_id", "pk"), ("person_id", "fk", "persons"), ("clin_id", "fk", "clinicians"), ("in_ts", "ts"), ("out_ts", "ts")]},
    {"t": "procedures_done", "n": 2500, "m": ["procedure", "surgery", "treatment", "intervention"], "c": [("proc_id", "pk"), ("stay_id", "fk", "stays"), ("proc_cd", "code", "P"), ("proc_ts", "ts")]},
    {"t": "med_admin", "n": 4000, "m": ["medication", "administration", "drug", "dose"], "c": [("adm_id", "pk"), ("stay_id", "fk", "stays"), ("drug", "name"), ("dose_mg", "int", 1, 800)]},
    {"t": "insurance_claims", "n": 1500, "m": ["claim", "insurance", "billing"], "c": [("clm_id", "pk"), ("stay_id", "fk", "stays"), ("claimed_amt", "amt", 50, 50000), ("clm_ccy", "ccy"), ("clm_state", "cat", ["SUBMITTED", "PAID", "REJECTED"])]},
], "important": {"insurance_claims.claimed_amt": "monetary_amount", "insurance_claims.clm_ccy": "currency_code"},
 "questions": [["Claimed amount per department", ["insurance_claims", "stays", "clinicians"], "hard"], ["Procedures per patient", ["procedures_done", "stays", "persons"], "medium"],
               ["Rejected claims by clinician", ["insurance_claims", "stays", "clinicians"], "hard"]]}

SPECS = {"val_core": CORE, "val_telco": TELCO, "val_health": HEALTH}
