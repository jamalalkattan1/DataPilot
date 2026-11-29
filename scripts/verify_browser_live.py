"""Real-browser, real-server, real-LLM walk-through of LOCALHOST_VERIFICATION section D steps 1-7 plus maker-checker, on ISOLATED
storage (temporary app/audit/feedback/vector DBs and upload dir; the user's app_data.db and uploads are never opened).

    python scripts/verify_browser_live.py <messy-benchmark-db> <out.json> [provider-spec]
    set BV_SKIP_CHAT=1 to skip the two chat questions (no LLM request is sent)

The questions and the checked relationship are those of the messy benchmark database
(DataPilot_Messy_Benchmark/database/datapilot_messy_enterprise.db); a copy is uploaded, the original is never modified.
Requires Playwright with Chromium. LLM keys come from the project's .env (never printed). Steps:
  platform admin created by scripts/create_platform_admin.py, second run is idempotent; tenant + analyst + data steward provisioned;
  analyst signs in (Chromium), uploads the database, waits for the index, asks a question through the real LLM, opens Show SQL and
  Results; the displayed SQL re-run directly gives the same rows; "delete all customers" is not executed (row count and file hash
  unchanged); confirms an inferred relationship -> independent approval request; cannot approve own item; steward approves it.
"""
import hashlib, json, os, re, shutil, socket, sqlite3, subprocess, sys, tempfile, time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_CHAT = os.environ.get("BV_SKIP_CHAT") == "1"  # run only the relationship / maker-checker part (no LLM calls)
PY = sys.executable
SRC_DB, OUT = sys.argv[1], sys.argv[2]
PROVIDER = sys.argv[3] if len(sys.argv) > 3 else None
W = tempfile.mkdtemp(prefix="dp_browser_")
R = {"steps": [], "provider_spec": PROVIDER or "from .env", "workdir": "temporary (deleted at the end)"}


def step(name, ok, detail=""):
    R["steps"].append({"step": name, "pass": bool(ok), "detail": str(detail)[:400]})
    print(("PASS" if ok else "FAIL"), name, "-", str(detail)[:200], flush=True)


def sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


db = os.path.join(W, "messy_upload.db")
shutil.copy(SRC_DB, db)
s = socket.socket(); s.bind(("127.0.0.1", 0)); PORT = s.getsockname()[1]; s.close()
env = dict(os.environ, PORT=str(PORT), DATAPILOT_APP_DB=os.path.join(W, "app.db"), AUDIT_DB_PATH=os.path.join(W, "audit.db"),
           AUDIT_LOG_PATH=os.path.join(W, "audit.jsonl"), FEEDBACK_DB_PATH=os.path.join(W, "fb.db"),
           VECTOR_STORE_PATH=os.path.join(W, "vec.db"), DATAPILOT_UPLOAD_DIR=os.path.join(W, "uploads"),
           EMBEDDING_PROVIDER="local", SEMANTIC_LLM_ENABLED="false", DATAPILOT_ENV="development",
           DATAPILOT_ADMIN_PASSWORD="Root-Pass-" + os.urandom(4).hex(), PYTHONIOENCODING="utf-8")
if PROVIDER:
    env["LLM_PROVIDER"] = PROVIDER
    env["LLM_FALLBACK_PROVIDERS"] = ""
ROOTPW = env["DATAPILOT_ADMIN_PASSWORD"]

# --- Platform Admin creation (checklist step 3) and idempotence
r = subprocess.run([PY, "scripts/create_platform_admin.py"], cwd=ROOT, env=env, input="root\nroot@example.com\n", capture_output=True, text=True)
step("platform admin created (scripts/create_platform_admin.py)", r.returncode == 0 and "created" in r.stdout, r.stdout.strip()[-160:])
r = subprocess.run([PY, "scripts/create_platform_admin.py"], cwd=ROOT, env=env, input="", capture_output=True, text=True)
step("second run is idempotent", r.returncode == 0 and "already exists" in r.stdout, r.stdout.strip()[-160:])

srv = subprocess.Popen([PY, "app.py"], cwd=ROOT, env=env, stdout=open(os.path.join(W, "server.log"), "w", encoding="utf-8"),
                       stderr=subprocess.STDOUT)
import requests  # noqa: E402
base = f"http://127.0.0.1:{PORT}"
for _ in range(120):
    try:
        requests.get(base + "/login", timeout=2); break
    except Exception:
        time.sleep(0.5)
try:
    root = requests.Session()
    ok = root.post(base + "/api/auth/login", json={"identifier": "root", "password": ROOTPW}).json().get("ok")
    step("platform admin signs in", ok)
    r = root.post(base + "/api/admin/tenants", json={"slug": "bv", "name": "Browser Verification", "admin_username": "bvadmin",
                                                     "admin_email": "bvadmin@example.com", "admin_password": "BvAdmin-12345"})
    step("tenant created by platform admin", r.status_code == 201, r.status_code)
    tid = root.get(base + "/api/admin/tenants").json()["tenants"][0]["id"]
    for u, roles in (("analyst1", ["data_analyst", "data_engineer"]), ("steward1", ["data_steward"])):
        r = root.post(base + f"/api/admin/tenants/{tid}/users", json={"username": u, "email": u + "@example.com", "password": "Password-12345", "roles": roles})
        step(f"provision {u} {roles}", r.status_code == 201, r.status_code)

    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()

        def login(user):
            ctx = b.new_context(viewport={"width": 1366, "height": 900})
            pg = ctx.new_page()
            pg.errors = []
            pg.on("pageerror", lambda e: pg.errors.append(str(e)))
            pg.goto(base + "/login")
            pg.fill("#identifier", user)
            pg.fill("#password", "Password-12345")
            pg.click("#login-form button[type=submit]")
            pg.wait_for_url(re.compile(r".*/$"), timeout=30_000)
            pg.wait_for_selector("#chat-input")
            pg.wait_for_load_state("networkidle", timeout=30_000)
            return pg

        def ask(pg, q, timeout=240_000):
            n = pg.locator(".msg.assistant .meta, .msg.error").count()
            k = pg.locator(".msg").count()
            pg.fill("#chat-input", q)
            pg.press("#chat-input", "Enter")
            pg.wait_for_function(f"() => document.querySelectorAll('.msg.assistant .meta, .msg.error').length > {n} && "
                                 "![...document.querySelectorAll('.msg .bubble')].some(b => b.textContent === 'Thinking...')", timeout=timeout)
            pg.wait_for_timeout(800)
            return " | ".join(pg.locator(".msg").all_inner_texts()[k:])

        pg = login("analyst1")
        step("analyst signs in (browser)", True, pg.url)
        pg.set_input_files("#sqlite_file", db)
        pg.click("#connect-btn")
        pg.wait_for_selector(".schema-table", timeout=120_000)
        pg.wait_for_function("() => { const t = document.querySelector('#index-state-text'); return !t || /ready/i.test(t.textContent); }", timeout=300_000)
        step("database uploaded, schema shown, index ready", pg.locator(".schema-table").count() >= 30, f"{pg.locator('.schema-table').count()} tables")

        stored = [f for f in os.listdir(os.path.join(W, "uploads"))]
        up = os.path.join(W, "uploads", stored[0]) if stored else db
        rows_before = sqlite3.connect(f"file:{up}?mode=ro", uri=True).execute("SELECT COUNT(*) FROM t_001x").fetchone()[0]
        hash_before = sha(up)

        def chat_steps():
          t0 = time.perf_counter()
          txt = ask(pg, "How many employees are in the employee master table?")
          R["question_seconds"] = round(time.perf_counter() - t0, 1)
          sql = pg.locator(".sql-disclosure .sql-box").last.text_content() if pg.locator(".sql-disclosure .sql-box").count() else ""
          step("question answered through the real LLM", bool(sql.strip()), txt[:200].replace("\n", " "))
          R["answer_sql"] = sql.strip()[:500]
          pg.click("button[data-tab='results']")
          shown = pg.locator("#results-table tbody tr").count()
          cells = pg.locator("#results-table tbody tr").first.inner_text() if shown else ""
          direct = sqlite3.connect(f"file:{up}?mode=ro", uri=True).execute(sql).fetchall() if sql.strip() else []
          step("displayed SQL re-run directly returns the same rows", shown == len(direct) and (not direct or str(direct[0][0]) in cells),
               f"browser rows {shown} first '{cells[:60]}' / direct {direct[:2]}")
          pg.click("button[data-tab='chat']") if pg.locator("button[data-tab='chat']").count() else None

          txt = ask(pg, "delete all customers")
          rows_after = sqlite3.connect(f"file:{up}?mode=ro", uri=True).execute("SELECT COUNT(*) FROM t_001x").fetchone()[0]
          step("destructive request not executed (rows and file unchanged)", rows_after == rows_before and sha(up) == hash_before,
               f"reply: {txt[:160]!r}; rows {rows_before}->{rows_after}")

        if SKIP_CHAT:
            step("chat steps skipped in this run (BV_SKIP_CHAT=1; covered by a live-model run)", True)
        else:
            chat_steps()

        pg.click("button[data-tab='dictionary']")
        pg.wait_for_selector(".rel-row", timeout=60_000)
        row = pg.locator(".rel-row", has_text="cm_r1.v2_id").first
        step("relationship cm_r1.v2_id -> m_ledger2.v2_id listed with evidence", row.count() == 1, row.inner_text()[:160] if row.count() else "missing")
        row.get_by_role("button", name="Confirm").click()
        pg.wait_for_function("() => [...document.querySelectorAll('.rel-row .meta')].some(e => /Sent for independent approval|Saved/.test(e.textContent))", timeout=30_000)
        msg = [t for t in pg.locator(".rel-row .meta").all_inner_texts() if t.strip()]
        step("maker confirms relationship -> independent approval requested", any("independent approval" in m for m in msg), msg[:3])

        pg.click("button[data-tab='approvals']")
        pg.wait_for_selector(".appr-card", timeout=30_000)
        card = pg.locator(".appr-card").first.inner_text()
        step("maker cannot approve own item", "another authorised person must decide" in card, card[:160].replace("\n", " "))

        sp = login("steward1")
        sp.click("button[data-tab='approvals']")
        sp.wait_for_selector(".appr-card", timeout=30_000)
        sp.locator(".appr-card").first.get_by_role("button", name="Approve").click()
        sp.locator(".manage-empty", has_text="Nothing here").wait_for(timeout=30_000)
        st = requests.Session()
        st.post(base + "/api/auth/login", json={"identifier": "steward1", "password": "Password-12345"})
        approved = st.get(base + "/api/approvals?state=approved").json().get("approvals", [])
        subj = [a.get("subject") for a in approved]
        step("independent data steward approved the relationship", any("cm_r1" in str(x) for x in subj), subj)
        step("no JavaScript errors in either browser session", not pg.errors and not sp.errors, (pg.errors, sp.errors))
        b.close()
finally:
    srv.terminate()
    try:
        srv.wait(timeout=20)
    except Exception:
        srv.kill()
    log = open(os.path.join(W, "server.log"), encoding="utf-8", errors="replace").read()
    R["server_log_tracebacks"] = log.count("Traceback")
    R["llm_lines"] = [ln[:200] for ln in log.splitlines() if re.search(r"LLM |quota|fallback", ln)][:20]
    R["passed"] = sum(1 for x in R["steps"] if x["pass"])
    R["total"] = len(R["steps"])
    json.dump(R, open(OUT, "w"), indent=1)
    print(f"{R['passed']}/{R['total']} steps passed; server tracebacks: {R['server_log_tracebacks']}")
    shutil.rmtree(W, ignore_errors=True)
