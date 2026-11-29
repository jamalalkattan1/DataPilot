"""Single quality gate. Runs every verification stage and classifies each result as PASSED, FAILED, SKIPPED_EXTERNAL (a required
external dependency is unavailable; never counted as passing) or NOT_APPLICABLE (with a reason).
    python scripts/verify_all.py [--quick] [--out docs/evidence/quality_gate.json]
--quick skips the long stages (scale benchmark, clean install). Database servers are used when DATAPILOT_TEST_PG /
DATAPILOT_TEST_MYSQL / DATAPILOT_TEST_MYSQL8 are set (scripts/dbservers.sh env)."""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
THRESH = {"table_accuracy_pct": 95.0, "column_accuracy_pct": 95.0, "relationship_precision_pct": 95.0, "relationship_recall_pct": 95.0,
          "retrieval_all_required_pct": 95.0}
STAGES = []


def stage(name, status, detail, seconds=None, evidence=None):
    STAGES.append({"stage": name, "status": status, "detail": detail, **({"seconds": round(seconds, 1)} if seconds is not None else {}),
                   **({"evidence": evidence} if evidence else {})})
    print(f"[{status:16s}] {name}: {detail}", flush=True)


def run(cmd, timeout=7200, env=None):
    t = time.time()
    p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout, env={**os.environ, **(env or {})})
    return p, time.time() - t


def pytest_stage():
    xml = os.path.join(tempfile.mkdtemp(), "junit.xml")
    p, sec = run([PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests", f"--junitxml={xml}", "-rs"])
    root = ET.parse(xml).getroot()
    suite = root if root.tag == "testsuite" else root.find("testsuite")
    tests, failures, errors, skipped = (int(suite.get(k, 0)) for k in ("tests", "failures", "errors", "skipped"))
    skip_reasons = sorted({(c.find("skipped").get("message") or "")[:80] for c in suite.iter("testcase") if c.find("skipped") is not None})
    passed = tests - failures - errors - skipped
    stage("unit, integration, API, security and regression tests", "PASSED" if failures + errors == 0 else "FAILED",
          f"{passed} passed, {failures + errors} failed, {skipped} skipped", sec, "pytest junit")
    if skipped:
        stage("tests skipped for unavailable external services", "SKIPPED_EXTERNAL", f"{skipped} tests: " + "; ".join(skip_reasons))
    return failures + errors == 0


def dev_bench_stage():
    out = os.path.join(tempfile.mkdtemp(), "devbench.json")
    p, sec = run([PY, "evaluation/dev_bench.py", "--out", out])
    if p.returncode != 0:
        stage("semantic / relationship / retrieval evaluation (development sets)", "FAILED", p.stderr[-300:], sec)
        return
    data = json.load(open(out))
    for name, v in data.items():
        s = v["summary"]
        bad = [f"{k}={s[k]}" for k, th in THRESH.items() if s.get(k) is None or s[k] < th]
        if s["table_confidently_wrong"]:
            bad.append(f"confidently_wrong={s['table_confidently_wrong']}")
        stage(f"evaluation: {name}", "PASSED" if not bad else "FAILED",
              " ".join(f"{k}={s[k]}" for k in list(THRESH) + ["table_confidently_wrong"]) + (f" | below target: {', '.join(bad)}" if bad else ""), None)


def messy_stage():
    bench = os.environ.get("DATAPILOT_MESSY_BENCHMARK", "")
    script = os.path.join(bench, "evaluation", "run_benchmark.py") if bench else ""
    if not script or not os.path.exists(script):
        stage("Messy benchmark", "SKIPPED_EXTERNAL", "set DATAPILOT_MESSY_BENCHMARK to an external benchmark folder (it holds its own answer key and is not shipped)")
        return
    t = time.time()
    p = subprocess.run([PY, script, "--datapilot", ROOT], cwd=os.path.dirname(script), capture_output=True, text=True, timeout=3600)
    lines = [l for l in p.stdout.splitlines() if re.match(r"^\[[1-7]\]", l)]
    stage("Messy benchmark (independent adversarial benchmark)", "PASSED" if p.returncode == 0 else "FAILED", " | ".join(lines)[:600], time.time() - t)


def script_stage(name, cmd, ok_pattern=None, timeout=3600):
    p, sec = run(cmd, timeout=timeout)
    ok = p.returncode == 0 and (ok_pattern is None or re.search(ok_pattern, p.stdout))
    tail = (p.stdout.strip().splitlines() or [""])[-1][:300]
    stage(name, "PASSED" if ok else "FAILED", tail if ok else (p.stderr or p.stdout)[-300:], sec)


def local_llm_stage():
    p, sec = run([PY, "scripts/check_llm.py"], timeout=600)
    if p.returncode == 0:
        script_stage("live local-LLM evaluation", [PY, "evaluation/live_llm/run_live_eval.py"], r"MEASURED")
    else:
        stage("live local-LLM evaluation", "SKIPPED_LOCAL_MODEL", "local model server not ready: " + (p.stdout.strip().splitlines() or [""])[-1][:160], sec)


def db_stage():
    for var, label in (("DATAPILOT_TEST_PG", "PostgreSQL 16"), ("DATAPILOT_TEST_MYSQL", "MariaDB 10.11"), ("DATAPILOT_TEST_MYSQL8", "Oracle MySQL 8")):
        if not os.environ.get(var):
            stage(f"database compatibility: {label}", "SKIPPED_EXTERNAL", f"{var} not set")
            continue
        kind = {"DATAPILOT_TEST_PG": "postgresql", "DATAPILOT_TEST_MYSQL": "mysql", "DATAPILOT_TEST_MYSQL8": "mysql8"}[var]
        p, sec = run([PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_multi_engine.py", "tests/test_multi_engine_extended.py",
                      "-k", f"[{kind}]", "-rs"])
        tail = (p.stdout.strip().splitlines() or [""])[-1]
        ok = p.returncode == 0 and "skipped" not in tail and "passed" in tail
        stage(f"database compatibility: {label}", "PASSED" if ok else "FAILED", tail, sec)
    if os.name != "nt":
        stage("database compatibility: Windows SQLite lifecycle", "SKIPPED_EXTERNAL",
              "requires a Windows host; run .github/workflows/ci.yml (windows-sqlite job) or scripts/verify_windows_sqlite_lifecycle.py on Windows")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--out", default=os.path.join(ROOT, "docs", "evidence", "quality_gate.json"))
    a = ap.parse_args()
    t0 = time.time()
    pytest_stage()
    db_stage()
    dev_bench_stage()
    messy_stage()
    script_stage("human-in-the-loop approval lifecycle over HTTP", [PY, "scripts/hitl_demo.py", os.path.join(tempfile.mkdtemp(), "h.json")], r"steps passed")
    script_stage("disaster recovery drill", [PY, "scripts/dr_drill.py", os.path.join(tempfile.mkdtemp(), "dr.json")])
    script_stage("protection-layer performance", [PY, "evaluation/scale/bench_protection.py", "--tables", "300", "--rows", "100",
                                                  "--out", tempfile.mkdtemp()])
    local_llm_stage()
    if a.quick:
        stage("scale benchmark and clean install", "NOT_APPLICABLE", "--quick run; use the full gate")
    else:
        script_stage("scale benchmark (1,000 tables)", [PY, "evaluation/scale/run_scale.py", "--tables", "1000", "--rows", "200",
                                                         "--out", tempfile.mkdtemp()], timeout=7200)
        z = os.path.join(tempfile.mkdtemp(), "DataPilot_release.zip")
        script_stage("release packaging", [PY, "scripts/build_release.py", z])
        fj = os.path.join(tempfile.mkdtemp(), "f.json")
        p, sec = run([PY, "scripts/clean_install_flow.py", z, fj], timeout=3600)
        try:
            steps = json.load(open(fj))["steps"]
        except (OSError, ValueError, KeyError):
            steps = []
        bad = [s["step"] for s in steps if not s["pass"] and not s.get("blocked")]
        blocked = [s["step"] for s in steps if s.get("blocked")]
        stage("clean install + whole-application flow", "PASSED" if steps and not bad else "FAILED",
              f"{sum(s['pass'] for s in steps)}/{len(steps)} steps passed; failed: {bad or 'none'}; external/blocked: {blocked or 'none'}", sec, fj)
        if blocked:
            stage("clean install: live-LLM SQL step", "SKIPPED_EXTERNAL", "requires a running local model server")
    p, _ = run([PY, "-m", "pip_audit", "-r", "requirements.txt", "--progress-spinner", "off"], timeout=600)
    if "No known vulnerabilities" in p.stdout + p.stderr:
        stage("dependency vulnerability scan", "PASSED", "pip-audit: no known vulnerabilities")
    elif p.returncode != 0 and "No module named" in p.stderr:
        stage("dependency vulnerability scan", "SKIPPED_EXTERNAL", "pip-audit not installed")
    else:
        stage("dependency vulnerability scan", "FAILED", (p.stdout + p.stderr)[-300:])
    stage("independent penetration test", "SKIPPED_EXTERNAL", "requires an independent security professional; not performed")
    summary = {s: sum(1 for x in STAGES if x["status"] == s) for s in ("PASSED", "FAILED", "SKIPPED_EXTERNAL", "NOT_APPLICABLE")}
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    json.dump({"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "seconds": round(time.time() - t0), "summary": summary,
               "stages": STAGES}, open(a.out, "w"), indent=1)
    print(json.dumps(summary))
    sys.exit(0 if summary["FAILED"] == 0 else 1)


if __name__ == "__main__":
    main()
