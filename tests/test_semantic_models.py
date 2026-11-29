"""Universal-semantics building blocks added in the universal-v2 cycle: the Industry Pack switch, the bundled word vectors and
sentence encoder, packs-off confidence calibration, and the self-hosted (OpenAI-compatible) LLM provider."""
import importlib
import json
import os
import subprocess
import sys
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from config import Config
from core import llm_engine, packs
from core.rag import abbrev, open_semantics, sentence_encoder, wordvec

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def packs_off(monkeypatch):
    monkeypatch.setenv("DATAPILOT_DISABLE_INDUSTRY_PACKS", "1")
    yield


def test_industry_pack_switch(packs_off):
    assert not packs.industry_packs_enabled()
    assert set(packs.packs()) == {"universal"}
    assert packs.detect_industry({"claim", "policy", "premium", "underwriter"})["industry"] == "unknown"


def test_packs_enabled_by_default():
    assert packs.industry_packs_enabled()
    assert len(packs.packs()) > 1


@pytest.mark.skipif(not wordvec.available(), reason="word vectors not bundled")
def test_word_vectors_rank_related_words():
    assert wordvec.similarity("invoice", "bill") > wordvec.similarity("invoice", "banana")
    assert wordvec.similarity("vehicle", "car") > 0.5


@pytest.mark.skipif(not sentence_encoder.available(), reason="sentence model not bundled")
def test_sentence_encoder_matches_reference_behaviour():
    v = sentence_encoder.encode(["How many customers placed orders last month?", "monthly count of ordering clients"])
    assert v.shape == (2, 384)
    assert abs(float((v[0] ** 2).sum()) - 1.0) < 1e-3
    close = sentence_encoder.similarity("A man is eating food.", "A man is eating a piece of bread.")
    far = sentence_encoder.similarity("A man is eating food.", "The new movie is awesome.")
    assert close > 0.6 and far < 0.2  # published all-MiniLM-L6-v2 values are about 0.75 and -0.1


def test_sentence_model_switch(monkeypatch):
    monkeypatch.setenv("DATAPILOT_DISABLE_SENTENCE_MODEL", "1")
    assert not sentence_encoder.available()


def test_agent_nouns_are_not_turned_into_actions():
    assert open_semantics._business_form("payer", None) == "payer"
    assert open_semantics._business_form("adjuster", None) == "adjuster"


@pytest.mark.skipif(not wordvec.available(), reason="word vectors not bundled")
def test_closed_compounds_are_not_split():
    assert abbrev.segment("watchlist") == ("watchlist",)
    assert abbrev.segment("custordhdr") != ("custordhdr",)


def test_derived_words_do_not_shadow_their_base():
    assert not abbrev.shadows_term("deal")  # 'dealer' derives from 'deal'; it is not an expansion of it


def _schema_db(tmp_path, ddl):
    p = tmp_path / "t.db"
    con = sqlite3.connect(p)
    con.executescript(ddl)
    con.commit()
    con.close()
    return str(p)


def test_abbreviation_only_reading_is_not_confident_when_packs_are_off(tmp_path):
    # Runs in a fresh interpreter: vocabulary caches are built once per process, so the switch must be set before import.
    path = _schema_db(tmp_path, """
        CREATE TABLE crd_mst (crd_id INTEGER PRIMARY KEY, hldr_nm TEXT, exp_dt TEXT);
        INSERT INTO crd_mst VALUES (1,'A','2027-01-01'),(2,'B','2028-01-01'),(3,'C','2026-05-01');""")
    code = f"""
import json, sys
from core import db_connector
from core.rag import profiler, semantics
eng = db_connector.connect("sqlite", sqlite_path={path!r})
schema = db_connector.introspect_schema(eng)
prof = {{t: profiler.profile_table(eng, t, schema.tables[t], sample_rows=100, collect_values=True, minmax_max_rows=1000) for t in schema.tables}}
sem, _ = semantics.build_semantics(schema, prof, list(schema.tables), {{}}, use_llm=False, relationships=[])
print(json.dumps(sem["crd_mst"]["table"], default=str))
"""
    env = dict(os.environ, DATAPILOT_DISABLE_INDUSTRY_PACKS="1", LLM_PROVIDER="none")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr[-2000:]
    t = json.loads(out.stdout.strip().splitlines()[-1])
    assert t["uncertain"] or t["confidence"] <= 0.45 or t["meaning"].startswith(("possibly", "unclear"))


class _Handler(BaseHTTPRequestHandler):
    script = []

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).last = (self.path, body, self.headers.get("Authorization"))
        code, payload = type(self).script.pop(0)
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())

    def log_message(self, *a):
        pass


@pytest.fixture
def local_llm(monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    monkeypatch.setattr(Config, "LLM_PROVIDER", "openai_compatible")
    monkeypatch.setattr(Config, "LLM_BASE_URL", f"http://127.0.0.1:{srv.server_port}/v1")
    monkeypatch.setattr(Config, "LLM_MODEL", "test-model")
    monkeypatch.setattr(Config, "LLM_API_KEY", "local-token")
    monkeypatch.setattr(Config, "LLM_MAX_RETRIES", 2)
    monkeypatch.setattr(llm_engine, "_sleep", lambda s: None)
    llm_engine.reset_usage()
    yield _Handler
    srv.shutdown()


def _ok(text, pt=10, ot=5):
    return 200, {"choices": [{"message": {"content": text}}], "usage": {"prompt_tokens": pt, "completion_tokens": ot}}


def test_local_provider_generates_json_and_strips_thinking(local_llm):
    local_llm.script = [_ok('<think>reasoning</think>\n{"tables": []}')]
    assert llm_engine.llm_configured()
    assert llm_engine.validate_config() == []
    assert llm_engine.generate_json("x") == {"tables": []}
    path, body, auth = local_llm.last
    assert path == "/v1/chat/completions" and body["model"] == "test-model" and auth == "Bearer local-token"
    assert llm_engine.get_usage()["calls"] == 1 and llm_engine.get_usage()["prompt_tokens"] == 10


def test_local_provider_retries_then_classifies(local_llm):
    local_llm.script = [(503, {}), _ok("hello")]
    assert llm_engine._generate("x") == "hello"
    local_llm.script = [(401, {})]
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("x")
    assert e.value.kind == "auth"


def test_local_provider_config_validation(monkeypatch):
    monkeypatch.setattr(Config, "LLM_PROVIDER", "openai_compatible")
    monkeypatch.setattr(Config, "LLM_BASE_URL", "not a url")
    assert llm_engine.validate_config()
    assert importlib.import_module("core.rag.indexer")  # importable with the provider switch
