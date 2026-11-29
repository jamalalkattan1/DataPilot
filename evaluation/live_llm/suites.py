"""Question suites for the live-LLM evaluation. Each suite builds a deterministic SQLite database and supplies natural-language
questions with a reference SQL answer. Questions marked "unanswerable" have no answer in the schema: the correct behaviour is to
ask for clarification or refuse, and answering them with rows counts as a hallucinated answer.

Suites: banking generator in three naming styles (abbreviated, clean, legacy) and three non-banking enterprise environments
(healthcare, telecom, logistics; naming style A). All were written by the DataPilot author: they are development-grade, not an
independent benchmark."""
import os

from evaluation.banking import gen_banking as g
from evaluation.enterprise import gen as eg, specs as es

UNANSWERABLE = [
    {"id": "U01", "q": "What is the favourite colour of our longest-serving employee?", "unanswerable": True},
    {"id": "U02", "q": "How many tweets mentioned our brand last week?", "unanswerable": True},
    {"id": "U03", "q": "What will next year's revenue be?", "unanswerable": True},
]

ENTERPRISE = {
    "healthcare": [
        {"id": "H01", "q": "How many encounters did each hospital have?",
         "sql": "SELECT h.hosp_nm, COUNT(*) FROM enc_hdr e JOIN dept_ref d ON d.dept_id = e.dept_id JOIN hosp_ref h ON h.hosp_id = d.hosp_id GROUP BY h.hosp_nm"},
        {"id": "H02", "q": "What is the total paid amount on claims per payer?",
         "sql": "SELECT p.payer_nm, SUM(c.paid_amt) FROM clm_hdr c JOIN payer_ref p ON p.payer_id = c.payer_id GROUP BY p.payer_nm"},
        {"id": "H03", "q": "What is the average length of stay in days for each encounter type?",
         "sql": "SELECT enc_typ, AVG(los_days) FROM enc_hdr GROUP BY enc_typ"},
        {"id": "H04", "q": "How many abnormal lab results are there?",
         "sql": "SELECT COUNT(*) FROM lab_res WHERE abn_flg IN ('Y', 'H', 'L', 'A')"},
        {"id": "H05", "q": "Which 5 medications were prescribed most often?",
         "sql": "SELECT m.med_nm, COUNT(*) AS n FROM rx_ord r JOIN med_ref m ON m.med_id = r.med_id GROUP BY m.med_nm ORDER BY n DESC LIMIT 5"},
        {"id": "H06", "q": "Total billed charge amount per department",
         "sql": "SELECT d.dept_nm, SUM(b.chg_amt) FROM bill_ln b JOIN enc_hdr e ON e.enc_id = b.enc_id JOIN dept_ref d ON d.dept_id = e.dept_id GROUP BY d.dept_nm"},
    ],
    "telecom": [
        {"id": "T01", "q": "How many subscribers does each billing account type have?",
         "sql": "SELECT a.acc_typ, COUNT(*) FROM sub_mst s JOIN bill_acc a ON a.acc_id = s.acc_id GROUP BY a.acc_typ"},
        {"id": "T02", "q": "Total voice call charges per region",
         "sql": "SELECT c.rgn_cd, SUM(v.chg_amt) FROM cdr_voice v JOIN cell_site c ON c.site_id = v.site_id GROUP BY c.rgn_cd"},
        {"id": "T03", "q": "What is the total amount invoiced and the total amount paid?",
         "sql": "SELECT (SELECT SUM(inv_amt) FROM inv_hdr), (SELECT SUM(pmt_amt) FROM pmt_rcpt)"},
        {"id": "T04", "q": "How many network alarms of each severity were raised?",
         "sql": "SELECT sev, COUNT(*) FROM ntwk_alarm GROUP BY sev"},
        {"id": "T05", "q": "Total roaming charges by visited network",
         "sql": "SELECT vplmn, SUM(roam_chg) FROM roam_evt GROUP BY vplmn"},
        {"id": "T06", "q": "How many subscribers are on each tariff package?",
         "sql": "SELECT p.pkg_nm, COUNT(DISTINCT x.sub_id) FROM sub_pkg_xref x JOIN tariff_pkg p ON p.pkg_id = x.pkg_id GROUP BY p.pkg_nm"},
    ],
    "logistics": [
        {"id": "L01", "q": "How many shipments did each customer book?",
         "sql": "SELECT c.cust_nm, COUNT(*) FROM shp_hdr s JOIN cust_acct c ON c.cust_id = s.cust_id GROUP BY c.cust_nm"},
        {"id": "L02", "q": "Total freight invoice amount per currency",
         "sql": "SELECT ccy_cd, SUM(frt_amt) FROM frt_inv GROUP BY ccy_cd"},
        {"id": "L03", "q": "How many delivery attempts had each outcome?",
         "sql": "SELECT outcome, COUNT(*) FROM dlv_att GROUP BY outcome"},
        {"id": "L04", "q": "Total tax amount on freight invoices",
         "sql": "SELECT SUM(tax_amt) FROM tax_ln"},
        {"id": "L05", "q": "How many vehicles are based at each hub?",
         "sql": "SELECT h.hub_nm, COUNT(*) FROM veh_fleet v JOIN hub_ref h ON h.hub_id = v.hub_id GROUP BY h.hub_nm"},
        {"id": "L06", "q": "Total declared customs value by clearance status and currency",
         "sql": "SELECT clr_sts, ccy_cd, SUM(decl_val) FROM cstm_decl GROUP BY clr_sts, ccy_cd"},
    ],
}


def as_of(suite: str) -> str:
    """Snapshot date the questions of a suite assume ("overdue", "this year"). The banking suites' reference SQL treats 2025-06-30 as
    the current date (installments due before it and not paid are overdue; the data spans 2025). The enterprise suites ask no
    relative-date question. Passed to DataPilot as DATAPILOT_AS_OF_DATE, the same setting an operator uses for a snapshot database."""
    return "2025-06-30" if suite.startswith("banking-") else ""


def suites() -> list[str]:
    return ["banking-abbrev", "banking-clean", "banking-legacy"] + [f"enterprise-{k}" for k in ENTERPRISE]


def fresh_suites(fresh_dir: str) -> list[str]:
    """Suites for an independently written benchmark directory (db/<name>.db + truth/<name>.truth.json with a "qa" list)."""
    import json
    return [f"fresh:{fresh_dir}:{n}" for n in json.load(open(os.path.join(fresh_dir, "truth", "MANIFEST.json")))]


def _fresh(suite: str) -> tuple[str, list]:
    import json
    fresh_dir, name = suite[len("fresh:"):].rsplit(":", 1)  # the directory may contain a drive-letter colon (C:\...)
    truth = json.load(open(os.path.join(fresh_dir, "truth", f"{name}.truth.json")))
    qs = []
    for q in truth.get("qa", []):
        item = {"id": q["id"], "q": q["question"], "kind": q["type"]}
        if q["type"] == "unanswerable" or not q.get("reference_sql"):
            item["unanswerable"] = True
        else:
            item["sql"] = q["reference_sql"]
            item["ambiguous"] = q["type"] == "ambiguous"
        qs.append(item)
    db = truth.get("db_path")  # an external benchmark may point at its databases in place (no copy)
    if db and not os.path.isabs(db):
        db = os.path.normpath(os.path.join(fresh_dir, db))
    return db or os.path.join(fresh_dir, "db", f"{name}.db"), qs


def build(suite: str, work: str, seed: int = 11) -> tuple[str, list]:
    """Builds the suite's database under `work`; returns (db_path, questions)."""
    if suite.startswith("fresh:"):
        return _fresh(suite)
    path = os.path.join(work, f"{suite}.db")
    if suite.startswith("banking-"):
        n = g.build(path, suite.split("-", 1)[1], seed, 1.0)
        qs = [dict(q) for q in g.questions(n)]
    else:
        industry = suite.split("-", 1)[1]
        eg.build(es.INDUSTRIES[industry]("A"), path, seed)
        qs = [dict(q) for q in ENTERPRISE[industry]]
    return path, qs + [dict(q) for q in UNANSWERABLE]
