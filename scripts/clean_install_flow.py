"""Clean-install and whole-application flow check of a release ZIP: extract into an empty directory, create a fresh virtualenv,
install, configure, initialise, start the real server, and drive provisioning, login, connection, indexing, feedback, approvals,
audit, export, logout and shutdown over HTTP; then run the test suite, the approval demo and the recovery drill inside the extract.
    python scripts/clean_install_flow.py <release.zip> <result.json>"""
import json, os, shutil, socket, subprocess, sys, tempfile, time, zipfile
ZIP = sys.argv[1]
OUT = sys.argv[2]
W = tempfile.mkdtemp(prefix="zipcheck_")
R = {"steps": [], "zip": os.path.basename(ZIP), "sha256": None}
import hashlib
R["sha256"] = hashlib.sha256(open(ZIP, "rb").read()).hexdigest()

def step(name, ok, detail="", t=None):
    R["steps"].append({"step": name, "pass": bool(ok), "detail": str(detail)[:300], **({"seconds": round(t, 1)} if t is not None else {})})
    print(("PASS" if ok else "FAIL"), name, str(detail)[:160], flush=True)

t = time.time()
zipfile.ZipFile(ZIP).extractall(W)
APP = os.path.join(W, "DataPilot")
step("extract clean", os.path.isfile(os.path.join(APP, "app.py")) and not os.path.exists(os.path.join(APP, ".env")), APP, time.time() - t)
step("no secrets/DB/caches shipped", not any(os.path.exists(os.path.join(APP, p)) for p in (".env", "app_data.db", "audit_chain.db", "feedback_memory.db", "vector_index.db")))
t = time.time()
subprocess.run([sys.executable, "-m", "venv", os.path.join(W, "venv")], check=True)
PY = os.path.join(W, "venv", "bin", "python")
r = subprocess.run([PY, "-m", "pip", "install", "-q", "-r", os.path.join(APP, "requirements-dev.txt")], capture_output=True, text=True)
step("install dependencies (fresh venv)", r.returncode == 0, r.stderr[-200:], time.time() - t)
shutil.copy(os.path.join(APP, ".env.example"), os.path.join(APP, ".env"))
step("config from .env.example", os.path.isfile(os.path.join(APP, ".env")))
port = socket.socket(); port.bind(("127.0.0.1", 0)); P = port.getsockname()[1]; port.close()
env = dict(os.environ, PORT=str(P), FLASK_SECRET_KEY="zipcheck-" + os.urandom(8).hex(), LLM_PROVIDER="none", EMBEDDING_PROVIDER="local",
           DATAPILOT_ADMIN_PASSWORD="AdminPass-12345", DATAPILOT_ENV="development", SEMANTIC_LLM_ENABLED="false")
for k in ("DATAPILOT_APP_DB", "AUDIT_DB_PATH", "FEEDBACK_DB_PATH", "VECTOR_STORE_PATH", "AUDIT_LOG_PATH"):
    env.pop(k, None)
r = subprocess.run([PY, "scripts/create_platform_admin.py"], cwd=APP, env=env, input="root\nroot@example.com\n", capture_output=True, text=True)
step("DB init + platform admin creation", r.returncode == 0 and "created" in r.stdout, (r.stdout + r.stderr)[-200:])
srv = subprocess.Popen([PY, "app.py"], cwd=APP, env=env, stdout=open(os.path.join(W, "server.log"), "w"), stderr=subprocess.STDOUT)
import urllib.request
base = f"http://127.0.0.1:{P}"
up = False
for _ in range(60):
    try:
        urllib.request.urlopen(base + "/login", timeout=2); up = True; break
    except Exception:
        time.sleep(0.5)
step("startup", up, base)
import requests
def sess(user, pw):
    s = requests.Session()
    r = s.post(base + "/api/auth/login", json={"identifier": user, "password": pw})
    return s, r
root, r = sess("root", "AdminPass-12345"); step("login (platform admin)", r.json().get("ok"), r.text)
r = root.post(base + "/api/admin/tenants", json={"slug": "demo", "name": "Demo Bank", "admin_username": "bankadmin", "admin_email": "ba@example.com", "admin_password": "BankAdmin-1234"})
step("tenant creation", r.status_code == 201, r.text)
ba, r = sess("bankadmin", "BankAdmin-1234"); step("login (bank admin)", r.json().get("ok"), r.text)
tid = r and root.get(base + "/api/admin/tenants").json()["tenants"][0]["id"]
r = ba.post(base + "/api/admin/users", json={"username": "x1", "email": "x1@example.com", "password": "Analyst-12345", "roles": ["data_analyst"]})
step("bank admin cannot grant data roles (by design)", r.status_code == 403, r.status_code)
def prov(u, roles):
    return root.post(base + f"/api/admin/tenants/{tid}/users", json={"username": u, "email": u + "@example.com", "password": "Password-12345", "roles": roles})
r = prov("analyst1", ["data_analyst", "data_engineer"]); step("user/role admin: platform provisions analyst", r.status_code == 201, r.text)
r = prov("auditor1", ["auditor"]); step("user/role admin: platform provisions auditor", r.status_code == 201, r.text)
r = ba.get(base + "/api/admin/users"); step("bank admin lists users", {"analyst1", "auditor1"} <= {u["username"] for u in r.json().get("users", [])}, "")
r = ba.post(base + "/api/admin/settings", json={"mfa_required": True}); step("bank enforces MFA", r.status_code == 200 and r.json()["settings"].get("mfa_required"), r.text[:120])
an, r = sess("analyst1", "Password-12345"); step("password login leaves the session pending MFA", r.json().get("mfa_enrollment_required"), r.text[:120])
step("protected API refused before second factor", an.get(base + "/api/connections").status_code in (401, 403), "")


def _totp(secret, at=None):
    import base64, hashlib, hmac, struct
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    mac = hmac.new(key, struct.pack(">Q", int((time.time() if at is None else at) // 30)), hashlib.sha1).digest()
    o = mac[-1] & 15
    return str((struct.unpack(">I", mac[o:o + 4])[0] & 0x7FFFFFFF) % 1000000).zfill(6)


st = an.post(base + "/api/auth/mfa/enroll/start").json()
r = an.post(base + "/api/auth/mfa/enroll/confirm", json={"code": _totp(st.get("secret", "AAAA"))})
step("MFA enrolment (QR + TOTP) completes login", r.json().get("ok") and len(r.json().get("recovery_codes", [])) == 10, "")
with open(os.path.join(APP, "sample_databases", "demo_company.db"), "rb") as fh:
    r = an.post(base + "/api/connect", data={"db_type": "sqlite"}, files={"sqlite_file": ("demo_company.db", fh)})
step("connect database", r.json().get("ok"), r.text[:200])
ready = False
for _ in range(60):
    st = an.get(base + "/api/index/status").json().get("index", {})
    if st.get("state") == "ready": ready = True; break
    time.sleep(1)
step("index", ready, st)
sm = an.get(base + "/api/index/summary").json()
step("semantic summary / retrieval inputs", sm.get("ok") and len(sm.get("tables", {})) >= 5, f"{len(sm.get('tables', {}))} tables")
r = an.post(base + "/api/chat", json={"message": "What is the average salary per department?"})
step("SQL generation/execution (live LLM)", False, "NOT EXECUTED: LLM_PROVIDER=none in this flow; verified only with a scripted LLM (hitl_demo, pytest) — response: " + r.text[:100])
R["steps"][-1]["blocked"] = True
r = an.post(base + "/api/feedback", json={"question": "average salary per department", "sql": "SELECT AVG(Salary) FROM Employees", "rating": "correct"})
step("feedback", r.json().get("ok"), r.text[:120])
r = an.get(base + "/api/approvals"); step("approval listing", r.json().get("ok"), "")
au, r = sess("auditor1", "Password-12345")
step("auditor password login also pending MFA", r.json().get("mfa_enrollment_required"), r.text[:120])
st = au.post(base + "/api/auth/mfa/enroll/start").json()
r = au.post(base + "/api/auth/mfa/enroll/confirm", json={"code": _totp(st.get("secret", "AAAA"))})
codes = r.json().get("recovery_codes", [])
step("auditor MFA enrolment", r.json().get("ok") and len(codes) == 10, "")
au2, r = sess("auditor1", "Password-12345")
r = au2.post(base + "/api/auth/mfa/verify", json={"code": codes[0] if codes else ""})
step("second login with a one-time recovery code", r.json().get("ok"), r.text[:120])
au3, r = sess("auditor1", "Password-12345")
r = au3.post(base + "/api/auth/mfa/verify", json={"code": codes[0] if codes else ""})
step("recovery code cannot be reused", not r.json().get("ok"), r.text[:120])
r = au.get(base + "/api/audit"); step("audit read", r.status_code == 200, f"HTTP {r.status_code}")
r = au.get(base + "/api/audit/verify"); step("audit verify", r.status_code == 200 and r.json().get("ok"), r.text[:120])
r = au.get(base + "/api/audit/export"); step("audit export", r.status_code == 200, f"{len(r.content)} bytes")
r = an.post(base + "/api/auth/logout"); step("logout", r.json().get("ok"), "")
r = an.get(base + "/api/connections"); step("session closed after logout", r.status_code in (401, 403, 302), f"HTTP {r.status_code}")
srv.terminate(); srv.wait(15)
try:
    urllib.request.urlopen(base + "/login", timeout=2); down = False
except Exception:
    down = True
step("shutdown", down, "")
log = open(os.path.join(W, "server.log")).read()
step("no secrets in server log", "AdminPass" not in log and "BankAdmin" not in log and "Analyst-12345" not in log, "")
t = time.time()
r = subprocess.run([PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"], cwd=APP, env=dict(env, PORT="5999"), capture_output=True, text=True)
step("pytest in extracted tree (no DB servers)", r.returncode == 0, r.stdout.strip().splitlines()[-1], time.time() - t)
r = subprocess.run([PY, "scripts/hitl_demo.py", os.path.join(W, "hitl.json")], cwd=APP, env=env, capture_output=True, text=True)
step("HITL demo in extracted tree", r.returncode == 0, [l for l in r.stdout.splitlines() if "steps passed" in l][-1:] or r.stderr[-150:])
r = subprocess.run([PY, "scripts/dr_drill.py", os.path.join(W, "dr.json")], cwd=APP, env=env, capture_output=True, text=True)
step("DR drill in extracted tree", r.returncode == 0, "passed" if r.returncode == 0 else r.stderr[-150:])
R["extracted_at"] = W
json.dump(R, open(OUT, "w"), indent=1)
print(sum(s["pass"] for s in R["steps"]), "/", len(R["steps"]), "passed")
