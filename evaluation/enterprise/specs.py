"""Enterprise development/validation environments: banking, healthcare, telecom, logistics, retail.

Each industry is written once with two naming styles: "A" (snake_case with short abbreviations, used for development) and
"B" (UPPER legacy mainframe-style with different abbreviations, used for validation only). The answer key (meaning keywords,
relationships, important columns, questions with required tables and reference SQL, unanswerable questions, ambiguities) is
written here from the design, independently of DataPilot's discovery code, and is written to a separate ground-truth folder."""
CCY = ["JOD", "USD", "EUR", "GBP", "AED"]


def _n(style, a, b):
    return a if style == "A" else b


def banking(s):
    T = lambda a, b: _n(s, a, b)  # noqa: E731
    cust, acct, ln, card, txn, brn, ccy, fx, emp = (T("cust_mst", "CIFMAST"), T("acct_mst", "DDAMAST"), T("ln_acct", "LNMSTR"), T("crd_mst", "CRDMAST"),
                                                  T("txn_hist", "TRNHIST"), T("brn_ref", "BRCHTBL"), T("ccy_ref", "CURRTBL"), T("fx_rt_dly", "XRATDLY"),
                                                  T("emp_mst", "STFMAST"))
    k = lambda a, b: _n(s, a, b)  # noqa: E731
    tables = [
        {"t": brn, "n": 40, "m": ["branch", "office", "outlet"], "c": [(k("brn_id", "BRCH_NO"), "pk"), (k("brn_nm", "BRCH_NAME"), "name"), (k("rgn_cd", "REGN"), "cat", ["N", "C", "S"])]},
        {"t": ccy, "n": 5, "m": ["currenc"], "c": [(k("ccy_cd", "CURR_CD"), "pk_code", CCY), (k("ccy_nm", "CURR_DESC"), "name"), (k("dec_plc", "DEC_PLC"), "int", 2, 3)]},
        {"t": emp, "n": 300, "m": ["employee", "staff", "officer", "personnel"], "c": [(k("emp_id", "STF_NO"), "pk"), (k("brn_id", "BRCH_NO"), "fk", brn), (k("emp_nm", "STF_NAME"), "name"), (k("job_cd", "JOB_TTL"), "cat", ["TELLER", "RM", "MGR"])]},
        {"t": cust, "n": 2000, "m": ["customer", "client", "party"], "c": [(k("cust_id", "CIF_NO"), "pk"), (k("cust_nm", "CUST_NAME"), "name"), (k("cust_typ", "CUST_TYP"), "cat", ["IND", "CORP"]), (k("rm_emp_id", "RM_STF_NO"), "fk", emp), (k("onbrd_dt", "OPEN_DT"), "date", 2000)]},
        {"t": acct, "n": 3500, "m": ["account", "deposit", "current", "saving"], "c": [(k("acct_id", "ACCT_NO"), "pk"), (k("cust_id", "CIF_NO"), "fk", cust), (k("brn_id", "BRCH_NO"), "fk", brn), (k("acct_typ", "PROD_CD"), "cat", ["CA", "SA", "TD"]), (k("ccy_cd", "CURR_CD"), "fkc", ccy, CCY), (k("ldgr_bal", "LEDG_BAL"), "bal", -5e3, 2e5), (k("avl_bal", "AVAL_BAL"), "bal", -5e3, 2e5), (k("acct_sts", "STAT"), "cat", ["A", "C", "D"])]},
        {"t": T("acct_hldr_xref", "JNTHLDR"), "n": 4200, "m": ["holder", "owner", "joint", "link", "association"], "c": [(k("acct_id", "ACCT_NO"), "fk", acct), (k("cust_id", "CIF_NO"), "fk", cust), (k("hldr_role", "HLDR_TYP"), "cat", ["PRI", "JNT"])]},
        {"t": ln, "n": 900, "m": ["loan", "lending", "credit facilit", "borrow"], "c": [(k("ln_id", "LOAN_NO"), "pk"), (k("cust_id", "CIF_NO"), "fk", cust), (k("prin_amt", "ORIG_PRIN"), "amt", 1e3, 5e5), (k("os_bal", "CUR_PRIN_BAL"), "bal", 0, 5e5), (k("int_rt", "INT_RATE"), "pct"), (k("ccy_cd", "CURR_CD"), "fkc", ccy, CCY), (k("mat_dt", "MATR_DT"), "date", 1500)]},
        {"t": T("ln_instl_sch", "LNPYSCH"), "n": 9000, "m": ["installment", "repayment", "schedule", "instalment"], "c": [(k("sch_id", "SCHD_ID"), "pk"), (k("ln_id", "LOAN_NO"), "fk", ln), (k("due_dt", "DUE_DT"), "date", 600), (k("due_amt", "INST_AMT"), "amt", 50, 5e3), (k("pd_flg", "PAID_IND"), "cat", ["Y", "N"])]},
        {"t": card, "n": 2500, "m": ["card", "credit card", "debit card", "plastic"], "c": [(k("crd_id", "CARD_SEQ"), "pk"), (k("acct_id", "ACCT_NO"), "fk", acct), (k("crd_typ", "CARD_TYP"), "cat", ["DEBIT", "CREDIT"]), (k("crd_lmt", "CR_LIMIT"), "amt", 500, 2e4), (k("exp_dt", "EXPR_DT"), "date", 900)]},
        {"t": txn, "n": 30000, "m": ["transaction", "posting", "movement", "entr"], "c": [(k("txn_id", "TRN_REF"), "pk"), (k("acct_id", "ACCT_NO"), "fk", acct), (k("txn_amt", "TRN_AMT"), "amt", 1, 2e4), (k("ccy_cd", "CURR_CD"), "fkc", ccy, CCY), (k("dr_cr", "DRCR_IND"), "cat", ["D", "C"]), (k("txn_sts", "TRN_STAT"), "cat", ["POSTED", "PENDING", "REVERSED"]), (k("txn_dt", "TRN_DT"), "date", 300), (k("val_dt", "VAL_DT"), "date", 300), (k("rvsl_of", "ORIG_TRN_REF"), "fk", "SELF", 0.95)]},
        {"t": T("xfer_ord", "TRFINST"), "n": 6000, "m": ["transfer", "remittance", "payment order", "wire"], "c": [(k("xfer_id", "TRF_ID"), "pk"), (k("from_acct", "DR_ACCT_NO"), "fk", acct), (k("to_acct", "CR_ACCT_NO"), "fk", acct), (k("xfer_amt", "TRF_AMT"), "amt", 10, 5e4), (k("ccy_cd", "CURR_CD"), "fkc", ccy, CCY), (k("exec_dt", "EXEC_DT"), "date", 300), (k("xfer_sts", "TRF_STAT"), "cat", ["SETTLED", "PENDING", "REJECTED"])]},
        {"t": fx, "n": 1200, "m": ["exchange rate", "fx", "rate", "conversion"], "c": [(k("rt_id", "RATE_SEQ"), "pk"), (k("from_ccy", "FROM_CURR"), "fkc", ccy, CCY), (k("to_ccy", "TO_CURR"), "fkc", ccy, CCY), (k("rt_dt", "RATE_DT"), "date", 300), (k("mid_rt", "MID_RATE"), "pct")]},
        {"t": T("recon_brk", "RCNEXCP"), "n": 300, "m": ["reconciliation", "break", "exception", "mismatch"], "c": [(k("brk_id", "EXCP_ID"), "pk"), (k("acct_id", "ACCT_NO"), "fk", acct), (k("brk_amt", "DIFF_AMT"), "amt", 0.01, 900), (k("brk_dt", "EXCP_DT"), "date", 200), (k("brk_sts", "EXCP_STAT"), "cat", ["OPEN", "RESOLVED"])]},
        {"t": T("aml_alrt", "AMLCASE"), "n": 500, "m": ["alert", "aml", "compliance", "suspicious", "case", "monitoring"], "c": [(k("alrt_id", "CASE_NO"), "pk"), (k("cust_id", "CIF_NO"), "fk", cust), (k("sev", "RISK_LVL"), "cat", ["LOW", "MED", "HIGH"]), (k("alrt_dt", "CASE_DT"), "date", 300), (k("alrt_sts", "CASE_STAT"), "cat", ["OPEN", "CLOSED"])]},
        {"t": T("gl_stmt_mthly", "FINSTMT"), "n": 600, "m": ["financial statement", "ledger", "statement", "monthly", "general ledger", "snapshot", "balance"], "c": [(k("stmt_id", "STMT_ID"), "pk"), (k("brn_id", "BRCH_NO"), "fk", brn), (k("gl_cd", "GL_ACCT"), "cat", ["1000", "2000", "4000", "5000"]), (k("prd_end_dt", "PRD_END"), "date", 400), (k("cls_bal", "CLOS_BAL"), "bal", -1e6, 1e6)]},
        {"t": T("tmp_eod_ld", "WRKEOD1"), "n": 50, "m": ["temporary", "staging", "working", "load", "batch"], "c": [(k("ld_id", "WRK_ID"), "pk"), (k("raw_rec", "REC_TXT"), "txt"), (k("ld_flg", "PROC_FLG"), "cat", ["0", "1"])]},
    ]
    key = {t["t"]: t["c"][0][0] for t in tables}
    q = [
        ["Total ledger balance by branch and currency", [acct, brn], "medium", f"SELECT b.{k('brn_nm','BRCH_NAME')}, a.{k('ccy_cd','CURR_CD')}, SUM(a.{k('ldgr_bal','LEDG_BAL')}) FROM {acct} a JOIN {brn} b ON b.{k('brn_id','BRCH_NO')} = a.{k('brn_id','BRCH_NO')} GROUP BY 1, 2"],
        ["Posted transaction amount per customer type", [txn, acct, cust], "hard", None],
        ["Outstanding loan principal per relationship manager", [ln, cust, emp], "hard", None],
        ["How many open AML alerts per severity", [T("aml_alrt", "AMLCASE")], "easy", None],
        ["Unpaid loan installments due by currency", [T("ln_instl_sch", "LNPYSCH"), ln], "medium", None],
        ["Settled transfers per source branch", [T("xfer_ord", "TRFINST"), acct, brn], "hard", None],
        ["Credit card limits per customer", [card, acct, cust], "hard", None],
        ["Open reconciliation breaks per account currency", [T("recon_brk", "RCNEXCP"), acct], "medium", None],
    ]
    return {"industry": "banking", "declare": [], "tables": tables, "questions": q,
            "important": {f"{acct}.{k('ldgr_bal','LEDG_BAL')}": "ledger_balance", f"{acct}.{k('ccy_cd','CURR_CD')}": "currency_code", f"{txn}.{k('txn_amt','TRN_AMT')}": "monetary_amount",
                          f"{txn}.{k('val_dt','VAL_DT')}": "value_date", f"{txn}.{k('dr_cr','DRCR_IND')}": "debit_credit_indicator", f"{T('xfer_ord','TRFINST')}.{k('xfer_amt','TRF_AMT')}": "monetary_amount"},
            "unanswerable": ["What is the customer's credit score?", "Which ATM dispensed the most cash?"],
            "ambiguities": [f"{k('os_bal','CUR_PRIN_BAL')}: outstanding principal, not total exposure"]}


def healthcare(s):
    k = lambda a, b: _n(s, a, b)  # noqa: E731
    hosp, dept, prov, pt, enc, dx, px, rx, med, clm, payer, appt, lab, bill, adm = (
        k("hosp_ref", "FACMSTR"), k("dept_ref", "WARDTBL"), k("prov_dir", "PRVMSTR"), k("pt_reg", "PATMAST"), k("enc_hdr", "ENCTRHDR"),
        k("enc_dx", "ENCDIAG"), k("enc_px", "ENCPROC"), k("rx_ord", "PRSCORD"), k("med_ref", "DRUGMST"), k("clm_hdr", "CLMHDR"),
        k("payer_ref", "PYRMSTR"), k("appt_sch", "APPTBOOK"), k("lab_res", "LABRSLT"), k("bill_ln", "CHGDTL"), k("adm_dsch", "ADTEVNT"))
    tables = [
        {"t": hosp, "n": 8, "m": ["hospital", "facility", "site", "clinic"], "c": [(k("hosp_id", "FAC_ID"), "pk"), (k("hosp_nm", "FAC_NAME"), "name"), (k("bed_cnt", "BED_CNT"), "int", 50, 900)]},
        {"t": dept, "n": 60, "m": ["department", "ward", "unit", "specialt"], "c": [(k("dept_id", "WARD_ID"), "pk"), (k("hosp_id", "FAC_ID"), "fk", hosp), (k("dept_nm", "WARD_NAME"), "name"), (k("spec_cd", "SPCL_CD"), "cat", ["CARD", "ONC", "PED", "ER"])]},
        {"t": prov, "n": 400, "m": ["provider", "physician", "doctor", "clinician", "practitioner"], "c": [(k("prov_id", "PRV_ID"), "pk"), (k("dept_id", "WARD_ID"), "fk", dept), (k("prov_nm", "PRV_NAME"), "name"), (k("npi_no", "LIC_NO"), "code", "NP"), (k("prov_typ", "PRV_TYP"), "cat", ["MD", "RN", "NP"])]},
        {"t": pt, "n": 5000, "m": ["patient", "person", "registry"], "c": [(k("pt_id", "PAT_ID"), "pk"), (k("mrn", "MED_REC_NO"), "code", "MR"), (k("pt_nm", "PAT_NAME"), "name"), (k("dob", "BIRTH_DT"), "date", 15000), (k("sex_cd", "GNDR"), "cat", ["F", "M", "U"])]},
        {"t": payer, "n": 15, "m": ["payer", "insur", "plan", "carrier"], "c": [(k("payer_id", "PYR_ID"), "pk"), (k("payer_nm", "PYR_NAME"), "name"), (k("payer_typ", "PYR_CLS"), "cat", ["PUBLIC", "PRIVATE", "SELF"])]},
        {"t": enc, "n": 12000, "m": ["encounter", "visit", "episode"], "c": [(k("enc_id", "ENC_ID"), "pk"), (k("pt_id", "PAT_ID"), "fk", pt), (k("prov_id", "ATTND_PRV_ID"), "fk", prov), (k("dept_id", "WARD_ID"), "fk", dept), (k("enc_typ", "ENC_CLS"), "cat", ["IP", "OP", "ER"]), (k("enc_dt", "ENC_DT"), "date", 400), (k("los_days", "LOS"), "int", 0, 20)]},
        {"t": adm, "n": 4000, "m": ["admission", "discharge", "transfer", "adt", "movement", "event"], "c": [(k("adt_id", "ADT_ID"), "pk"), (k("enc_id", "ENC_ID"), "fk", enc), (k("evt_typ", "EVT_CD"), "cat", ["ADMIT", "DISCH", "XFER"]), (k("evt_ts", "EVT_TS"), "ts")]},
        {"t": dx, "n": 20000, "m": ["diagnos", "condition", "icd"], "c": [(k("enc_dx_id", "DIAG_SEQ"), "pk"), (k("enc_id", "ENC_ID"), "fk", enc), (k("icd10_cd", "ICD_CD"), "code", "I"), (k("dx_rank", "DIAG_PRTY"), "int", 1, 5)]},
        {"t": px, "n": 8000, "m": ["procedure", "surgery", "operation", "intervention"], "c": [(k("enc_px_id", "PROC_SEQ"), "pk"), (k("enc_id", "ENC_ID"), "fk", enc), (k("cpt_cd", "CPT_CD"), "code", "C"), (k("px_dt", "PROC_DT"), "date", 400), (k("surg_prov_id", "SURG_PRV_ID"), "fk", prov)]},
        {"t": med, "n": 300, "m": ["medication", "drug", "medicine", "formulary", "pharmac"], "c": [(k("med_id", "DRUG_ID"), "pk"), (k("med_nm", "DRUG_NAME"), "name"), (k("atc_cd", "ATC_CD"), "code", "A"), (k("unit_cost", "UNIT_CST"), "amt", 0.1, 400)]},
        {"t": rx, "n": 15000, "m": ["prescription", "medication order", "order", "prescrib"], "c": [(k("rx_id", "PRSC_ID"), "pk"), (k("enc_id", "ENC_ID"), "fk", enc), (k("med_id", "DRUG_ID"), "fk", med), (k("prov_id", "ORD_PRV_ID"), "fk", prov), (k("qty", "DISP_QTY"), "int", 1, 90), (k("rx_dt", "ORD_DT"), "date", 400)]},
        {"t": lab, "n": 25000, "m": ["laborator", "lab", "result", "test"], "c": [(k("lab_id", "RSLT_ID"), "pk"), (k("enc_id", "ENC_ID"), "fk", enc), (k("loinc_cd", "TEST_CD"), "code", "L"), (k("res_val", "RSLT_VAL"), "pct"), (k("abn_flg", "ABNL_IND"), "cat", ["N", "H", "L"])]},
        {"t": appt, "n": 9000, "m": ["appointment", "booking", "schedul", "slot"], "c": [(k("appt_id", "APPT_ID"), "pk"), (k("pt_id", "PAT_ID"), "fk", pt), (k("prov_id", "PRV_ID"), "fk", prov), (k("appt_ts", "SLOT_TS"), "ts"), (k("appt_sts", "APPT_STAT"), "cat", ["BOOKED", "DONE", "NOSHOW", "CXL"])]},
        {"t": clm, "n": 10000, "m": ["claim", "insurance claim", "reimburse"], "c": [(k("clm_id", "CLM_ID"), "pk"), (k("enc_id", "ENC_ID"), "fk", enc), (k("payer_id", "PYR_ID"), "fk", payer), (k("billed_amt", "CHG_AMT"), "amt", 50, 9e4), (k("paid_amt", "PAID_AMT"), "amt", 0, 6e4), (k("clm_sts", "CLM_STAT"), "cat", ["PAID", "DENIED", "PEND"]), (k("subm_dt", "SUBM_DT"), "date", 300)]},
        {"t": bill, "n": 30000, "m": ["charge", "billing", "bill", "line", "invoice"], "c": [(k("bill_ln_id", "CHG_SEQ"), "pk"), (k("enc_id", "ENC_ID"), "fk", enc), (k("chg_cd", "REV_CD"), "code", "R"), (k("chg_amt", "CHG_AMT"), "amt", 5, 9000), (k("post_dt", "POST_DT"), "date", 300)]},
    ]
    q = [
        ["Average length of stay per department", [enc, dept], "medium", None],
        ["Most prescribed drugs for cardiology providers", [rx, med, prov, dept], "hard", None],
        ["Total charges per patient", [bill, enc, pt], "hard", None],
        ["Denied claim amount per payer", [clm, payer], "medium", None],
        ["No-show appointments per provider", [appt, prov], "medium", None],
        ["Abnormal lab results per hospital", [lab, enc, dept, hosp], "hard", None],
        ["How many patients were admitted", [adm, enc], "medium", None],
        ["Most common diagnosis codes", [dx], "easy", None],
    ]
    return {"industry": "healthcare", "declare": [], "tables": tables, "questions": q,
            "important": {f"{clm}.{k('billed_amt','CHG_AMT')}": "monetary_amount", f"{clm}.{k('paid_amt','PAID_AMT')}": "monetary_amount", f"{bill}.{k('chg_amt','CHG_AMT')}": "monetary_amount", f"{bill}.{k('post_dt','POST_DT')}": "posting_date"},
            "unanswerable": ["Which nurse administered each dose?", "What is each patient's blood type?"],
            "ambiguities": ["provider may be a person or an organisation"]}


def telecom(s):
    k = lambda a, b: _n(s, a, b)  # noqa: E731
    sub, acc, sim, dev, twr, cdr, sms, data, pkg, subpkg, inv, pay, roam, tkt, nev, inc = (
        k("sub_mst", "SUBSCRBR"), k("bill_acc", "BILLACCT"), k("sim_inv", "ICCIDTBL"), k("dev_reg", "IMEIREG"), k("cell_site", "BTSSITE"),
        k("cdr_voice", "VOICECDR"), k("cdr_sms", "SMSCDR"), k("usg_data_dly", "GPRSUSG"), k("tariff_pkg", "RATEPLAN"), k("sub_pkg_xref", "SUBPLAN"),
        k("inv_hdr", "BILLHDR"), k("pmt_rcpt", "PYMTRCV"), k("roam_evt", "TAPRECS"), k("cs_tkt", "TRBLTKT"), k("ntwk_alarm", "NMSALRM"), k("svc_inc", "OUTGINC"))
    tables = [
        {"t": acc, "n": 3000, "m": ["billing account", "account", "customer"], "c": [(k("acc_id", "BAN"), "pk"), (k("acc_nm", "BILL_NAME"), "name"), (k("acc_typ", "ACCT_CLS"), "cat", ["CONS", "BUS"]), (k("ccy_cd", "CURR"), "ccy", CCY[:3])]},
        {"t": pkg, "n": 25, "m": ["tariff", "plan", "package", "bundle", "rate plan"], "c": [(k("pkg_id", "PLAN_CD"), "pk"), (k("pkg_nm", "PLAN_NAME"), "name"), (k("mthly_fee", "MRC_AMT"), "amt", 3, 80), (k("data_gb", "DATA_ALLOW"), "int", 1, 100)]},
        {"t": sub, "n": 6000, "m": ["subscriber", "subscription", "line", "customer", "msisdn"], "c": [(k("sub_id", "SUB_ID"), "pk"), (k("acc_id", "BAN"), "fk", acc), (k("msisdn", "MSISDN"), "code", "9627"), (k("act_dt", "ACTV_DT"), "date", 2000), (k("sub_sts", "SUB_STAT"), "cat", ["ACT", "SUSP", "TERM"])]},
        {"t": subpkg, "n": 7000, "m": ["plan", "subscription", "assignment", "link", "association", "package"], "c": [(k("sub_id", "SUB_ID"), "fk", sub), (k("pkg_id", "PLAN_CD"), "fk", pkg), (k("eff_dt", "EFF_DT"), "date", 600)]},
        {"t": sim, "n": 7000, "m": ["sim", "iccid", "card"], "c": [(k("sim_id", "ICCID"), "pk"), (k("sub_id", "SUB_ID"), "fk", sub, 0.1), (k("imsi", "IMSI"), "code", "416"), (k("sim_sts", "SIM_STAT"), "cat", ["ACTIVE", "SPARE", "LOST"])]},
        {"t": dev, "n": 6500, "m": ["device", "handset", "imei", "equipment", "phone"], "c": [(k("dev_id", "IMEI"), "pk"), (k("sub_id", "SUB_ID"), "fk", sub), (k("dev_mdl", "HANDSET_MDL"), "cat", ["X1", "Z9", "P30"]), (k("first_seen", "FRST_SEEN_DT"), "date", 900)]},
        {"t": twr, "n": 500, "m": ["cell", "site", "tower", "base station", "bts"], "c": [(k("site_id", "BTS_ID"), "pk"), (k("site_nm", "BTS_NAME"), "name"), (k("rgn_cd", "REGN"), "cat", ["AMM", "IRB", "AQB"]), (k("tech", "RAT"), "cat", ["4G", "5G"])]},
        {"t": cdr, "n": 40000, "m": ["call", "voice", "cdr", "record", "usage"], "c": [(k("cdr_id", "CDR_SEQ"), "pk"), (k("sub_id", "SUB_ID"), "fk", sub), (k("site_id", "BTS_ID"), "fk", twr), (k("call_ts", "CALL_START"), "ts"), (k("dur_sec", "DUR_SEC"), "int", 1, 3600), (k("chg_amt", "RATED_AMT"), "amt", 0, 9)]},
        {"t": sms, "n": 30000, "m": ["sms", "message", "text", "cdr", "record"], "c": [(k("sms_id", "SMS_SEQ"), "pk"), (k("sub_id", "SUB_ID"), "fk", sub), (k("sent_ts", "SENT_TS"), "ts"), (k("dest_typ", "DEST_CLS"), "cat", ["ONNET", "OFFNET", "INTL"])]},
        {"t": data, "n": 25000, "m": ["data", "usage", "internet", "gprs", "daily"], "c": [(k("usg_id", "USG_SEQ"), "pk"), (k("sub_id", "SUB_ID"), "fk", sub), (k("usg_dt", "USG_DT"), "date", 200), (k("mb_used", "VOL_MB"), "int", 0, 9000)]},
        {"t": roam, "n": 5000, "m": ["roaming", "partner", "visited", "tap", "abroad"], "c": [(k("roam_id", "TAP_SEQ"), "pk"), (k("sub_id", "SUB_ID"), "fk", sub), (k("vplmn", "PLMN_CD"), "cat", ["DEUD1", "AREET", "GBRVF"]), (k("roam_chg", "TAP_CHG"), "amt", 0, 50), (k("evt_dt", "EVT_DT"), "date", 300)]},
        {"t": inv, "n": 12000, "m": ["invoice", "bill", "statement"], "c": [(k("inv_id", "BILL_SEQ"), "pk"), (k("acc_id", "BAN"), "fk", acc), (k("bill_prd", "BILL_CYCLE"), "date", 300), (k("inv_amt", "BILL_AMT"), "amt", 1, 400), (k("due_dt", "DUE_DT"), "date", 300)]},
        {"t": pay, "n": 11000, "m": ["payment", "receipt", "collection"], "c": [(k("pmt_id", "PYMT_ID"), "pk"), (k("inv_id", "BILL_SEQ"), "fk", inv), (k("pmt_amt", "PYMT_AMT"), "amt", 1, 400), (k("pmt_dt", "PYMT_DT"), "date", 300), (k("chnl", "PYMT_CHNL"), "cat", ["APP", "SHOP", "BANK"])]},
        {"t": tkt, "n": 4000, "m": ["ticket", "support", "complaint", "case", "trouble"], "c": [(k("tkt_id", "TT_ID"), "pk"), (k("sub_id", "SUB_ID"), "fk", sub), (k("cat_cd", "TT_CAT"), "cat", ["BILL", "NETWORK", "DEVICE"]), (k("opn_ts", "OPEN_TS"), "ts"), (k("tkt_sts", "TT_STAT"), "cat", ["OPEN", "CLOSED"])]},
        {"t": nev, "n": 8000, "m": ["alarm", "network event", "event", "fault"], "c": [(k("alm_id", "ALRM_ID"), "pk"), (k("site_id", "BTS_ID"), "fk", twr), (k("sev", "SEVRTY"), "cat", ["MINOR", "MAJOR", "CRIT"]), (k("raised_ts", "RAISE_TS"), "ts")]},
        {"t": inc, "n": 600, "m": ["incident", "outage", "service"], "c": [(k("inc_id", "INC_ID"), "pk"), (k("site_id", "BTS_ID"), "fk", twr), (k("start_ts", "OUT_START"), "ts"), (k("dur_min", "OUT_MIN"), "int", 5, 900), (k("subs_aff", "SUBS_AFFCTD"), "int", 0, 9000)]},
    ]
    q = [
        ["Total call minutes per cell site region", [cdr, twr], "medium", None],
        ["Data usage per tariff plan", [data, sub, subpkg, pkg], "hard", None],
        ["Unpaid invoice amount per billing account type", [inv, acc, pay], "hard", None],
        ["Roaming charges per visited network", [roam], "easy", None],
        ["Open support tickets per subscriber status", [tkt, sub], "medium", None],
        ["Outage minutes per tower technology", [inc, twr], "medium", None],
        ["How many active SIM cards per billing account", [sim, sub, acc], "hard", None],
    ]
    return {"industry": "telecom", "declare": [], "tables": tables, "questions": q,
            "important": {f"{inv}.{k('inv_amt','BILL_AMT')}": "monetary_amount", f"{pay}.{k('pmt_amt','PYMT_AMT')}": "monetary_amount", f"{pay}.{k('pmt_dt','PYMT_DT')}": "transaction_date"},
            "unanswerable": ["What is each subscriber's age?", "Which competitor did churned subscribers move to?"],
            "ambiguities": ["sub = subscriber (not subscription) in this schema"]}


def logistics(s):
    k = lambda a, b: _n(s, a, b)  # noqa: E731
    shp, wbl, cust, addr, hub, wh, rte, att, cus, inv, tax, trk, drv, veh, sl = (
        k("shp_hdr", "SHPMNT"), k("wbl_pcs", "AWBPCS"), k("cust_acct", "SHPRMST"), k("addr_bk", "ADRBOOK"), k("hub_ref", "SRTCNTR"),
        k("wh_loc", "WHSLOC"), k("rte_plan", "RTEMSTR"), k("dlv_att", "PODATTM"), k("cstm_decl", "CUSDECL"), k("frt_inv", "FRTBILL"),
        k("tax_ln", "TAXDTL"), k("trk_scan", "SCANEVT"), k("drv_mst", "CRRDRVR"), k("veh_fleet", "FLTVHCL"), k("svc_lvl", "SVCCLS"))
    tables = [
        {"t": sl, "n": 6, "m": ["service level", "service", "class", "product"], "c": [(k("svc_cd", "SVC_CD"), "pk_code", ["EXP", "STD", "ECO", "SDD", "NDD", "INT"]), (k("svc_nm", "SVC_DESC"), "name"), (k("sla_hrs", "SLA_HRS"), "int", 4, 120)]},
        {"t": cust, "n": 1500, "m": ["customer", "shipper", "sender", "client", "account"], "c": [(k("cust_id", "SHPR_ACCT"), "pk"), (k("cust_nm", "SHPR_NAME"), "name"), (k("ctry_cd", "CTRY"), "cat", ["JO", "AE", "SA", "DE"])]},
        {"t": addr, "n": 8000, "m": ["address", "recipient", "consignee", "contact", "location"], "c": [(k("addr_id", "ADR_ID"), "pk"), (k("cust_id", "SHPR_ACCT"), "fk", cust), (k("city", "CITY_NM"), "cat", ["Amman", "Dubai", "Riyadh", "Berlin"]), (k("zip", "POST_CD"), "code", "Z")]},
        {"t": hub, "n": 30, "m": ["hub", "sorting", "depot", "facility", "center", "centre"], "c": [(k("hub_id", "SRT_ID"), "pk"), (k("hub_nm", "SRT_NAME"), "name"), (k("ctry_cd", "CTRY"), "cat", ["JO", "AE", "SA", "DE"])]},
        {"t": wh, "n": 300, "m": ["warehouse", "storage", "bin", "location"], "c": [(k("loc_id", "LOC_ID"), "pk"), (k("hub_id", "SRT_ID"), "fk", hub), (k("zone_cd", "ZONE"), "cat", ["A", "B", "C"]), (k("cap_m3", "CAP_CBM"), "int", 10, 900)]},
        {"t": drv, "n": 400, "m": ["driver", "courier", "staff", "carrier"], "c": [(k("drv_id", "DRVR_ID"), "pk"), (k("hub_id", "HOME_SRT_ID"), "fk", hub), (k("drv_nm", "DRVR_NAME"), "name"), (k("lic_exp", "LIC_EXP_DT"), "date", 900)]},
        {"t": veh, "n": 350, "m": ["vehicle", "truck", "van", "fleet"], "c": [(k("veh_id", "VHCL_ID"), "pk"), (k("hub_id", "BASE_SRT_ID"), "fk", hub), (k("plate_no", "REG_PLT"), "code", "JO"), (k("cap_kg", "PAYLD_KG"), "int", 500, 20000)]},
        {"t": rte, "n": 900, "m": ["route", "run", "trip", "plan"], "c": [(k("rte_id", "RTE_ID"), "pk"), (k("drv_id", "DRVR_ID"), "fk", drv), (k("veh_id", "VHCL_ID"), "fk", veh), (k("orig_hub", "FROM_SRT"), "fk", hub), (k("rte_dt", "RUN_DT"), "date", 300)]},
        {"t": shp, "n": 15000, "m": ["shipment", "consignment", "waybill", "parcel", "order"], "c": [(k("shp_id", "AWB_NO"), "pk"), (k("cust_id", "SHPR_ACCT"), "fk", cust), (k("rcpt_addr_id", "CNSG_ADR_ID"), "fk", addr), (k("svc_cd", "SVC_CD"), "fkc", sl, ["EXP", "STD", "ECO", "SDD", "NDD", "INT"]), (k("orig_hub", "ORIG_SRT"), "fk", hub), (k("dest_hub", "DEST_SRT"), "fk", hub), (k("bk_dt", "BOOK_DT"), "date", 300), (k("wt_kg", "WGT_KG"), "pct")]},
        {"t": wbl, "n": 22000, "m": ["piece", "package", "parcel", "waybill", "item", "line"], "c": [(k("pc_id", "PCS_ID"), "pk"), (k("shp_id", "AWB_NO"), "fk", shp), (k("pc_seq", "PCS_SEQ"), "int", 1, 5), (k("wt_kg", "PCS_WGT"), "pct")]},
        {"t": trk, "n": 60000, "m": ["tracking", "scan", "event", "status", "checkpoint"], "c": [(k("scan_id", "SCAN_SEQ"), "pk"), (k("shp_id", "AWB_NO"), "fk", shp), (k("hub_id", "SCAN_SRT"), "fk", hub), (k("scan_cd", "EVT_CD"), "cat", ["PU", "AR", "DP", "OD", "DL"]), (k("scan_ts", "EVT_TS"), "ts")]},
        {"t": att, "n": 17000, "m": ["delivery attempt", "attempt", "delivery", "proof of delivery", "pod"], "c": [(k("att_id", "POD_ID"), "pk"), (k("shp_id", "AWB_NO"), "fk", shp), (k("rte_id", "RTE_ID"), "fk", rte), (k("att_ts", "ATTM_TS"), "ts"), (k("outcome", "RSLT_CD"), "cat", ["DELIVERED", "NOT_HOME", "REFUSED"])]},
        {"t": cus, "n": 3000, "m": ["customs", "declaration", "clearance", "import", "export"], "c": [(k("decl_id", "DECL_NO"), "pk"), (k("shp_id", "AWB_NO"), "fk", shp), (k("decl_val", "DECL_VAL"), "amt", 10, 9e4), (k("ccy_cd", "CURR"), "ccy", CCY), (k("clr_sts", "CLR_STAT"), "cat", ["HELD", "CLEARED"])]},
        {"t": inv, "n": 12000, "m": ["invoice", "freight", "bill", "charge"], "c": [(k("inv_id", "BILL_NO"), "pk"), (k("shp_id", "AWB_NO"), "fk", shp), (k("frt_amt", "FRT_CHG"), "amt", 3, 900), (k("ccy_cd", "CURR"), "ccy", CCY), (k("inv_dt", "BILL_DT"), "date", 300)]},
        {"t": tax, "n": 12000, "m": ["tax", "vat", "duty", "levy"], "c": [(k("tax_id", "TAX_SEQ"), "pk"), (k("inv_id", "BILL_NO"), "fk", inv), (k("tax_cd", "TAX_TYP"), "cat", ["VAT", "DUTY"]), (k("tax_amt", "TAX_AMT"), "amt", 0, 200)]},
    ]
    q = [
        ["Freight revenue per customer and currency", [inv, shp, cust], "hard", None],
        ["Failed delivery attempts per driver", [att, rte, drv], "hard", None],
        ["Shipments held in customs per origin hub", [cus, shp, hub], "hard", None],
        ["Average shipment weight per service level", [shp, sl], "medium", None],
        ["Tracking scans per hub", [trk, hub], "medium", None],
        ["VAT collected per month", [tax, inv], "medium", None],
        ["Vehicle payload capacity per base hub", [veh, hub], "medium", None],
    ]
    return {"industry": "logistics", "declare": [], "tables": tables, "questions": q,
            "important": {f"{inv}.{k('frt_amt','FRT_CHG')}": "monetary_amount", f"{inv}.{k('ccy_cd','CURR')}": "currency_code", f"{cus}.{k('decl_val','DECL_VAL')}": "monetary_amount", f"{tax}.{k('tax_amt','TAX_AMT')}": "monetary_amount"},
            "unanswerable": ["What was the driver's fuel consumption per route?", "Which shipments contain dangerous goods?"],
            "ambiguities": ["hub vs warehouse location"]}


INDUSTRIES = {"banking": banking, "healthcare": healthcare, "telecom": telecom, "logistics": logistics}
