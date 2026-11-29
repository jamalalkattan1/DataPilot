"""Company documents (core/rag/company_docs.py): parsing per format, chunking, update/replace and delete, retrieval of the relevant
passage with its source, no context for an unrelated question, tenant isolation, and the full path into SQL generation."""
import io
import zipfile

import pytest

from config import Config
from core import text_to_sql
from core.rag import company_docs as cd
from tests.conftest import FakeLLM, SessionStub, build_index

POLICY = """Revenue recognition policy

Net revenue is the payment amount minus refunds. Payments with status 'failed' are never counted as revenue.

Customer segments

A key account is a customer with more than 5 orders in a calendar year. Key accounts are reviewed every quarter.

Office information

The cafeteria opens at 8 am and closes at 4 pm."""


@pytest.fixture()
def docs(monkeypatch):
    monkeypatch.setattr(Config, "COMPANY_DOCS", True)
    return cd.get_store()


def _docx(paragraphs):
    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", f'<?xml version="1.0"?><w:document {ns}><w:body>{body}</w:body></w:document>')
    return buf.getvalue()


def test_formats_are_parsed():
    assert "Net revenue" in cd.extract_text("p.md", POLICY.encode())
    assert "key account" in cd.extract_text("p.docx", _docx(["A key account has more than 5 orders."]))
    assert "Net revenue" in cd.extract_text("p.html", b"<html><script>x()</script><p>Net revenue &amp; refunds</p></html>")
    assert "x()" not in cd.extract_text("p.html", b"<html><script>x()</script><p>Net revenue</p></html>")
    assert "segment: key account" in cd.extract_text("p.json", b'{"segment": "key account", "rule": {"orders": 5}}')
    assert "term | definition" in cd.extract_text("g.csv", b"term,definition\nkey account,more than 5 orders\n")
    with pytest.raises(cd.UnsupportedDocument):
        cd.extract_text("tool.exe", b"MZ")
    with pytest.raises(cd.UnsupportedDocument):
        cd.extract_text("broken.docx", b"not a zip")


def test_chunks_keep_paragraph_context_and_bound_size():
    long_text = "\n\n".join(f"Paragraph {i}. " + "word " * 120 for i in range(12))
    parts = cd.chunk(long_text)
    assert len(parts) > 3 and all(len(p) <= cd.CHUNK_CHARS + 2 for p in parts)
    assert len(cd.chunk(POLICY)) == 1          # a short document stays one passage


def test_relevant_passage_with_source_and_nothing_for_unrelated_questions(docs):
    res = docs.ingest(1, "finance_policy.md", POLICY.encode(), connection_key="k")
    assert res["chunks"] >= 1 and res["version"] == 1
    hits = docs.search(1, "k", "What is our net revenue after refunds?")
    assert hits and hits[0]["filename"] == "finance_policy.md" and "minus refunds" in hits[0]["text"]
    assert docs.search(1, "k", "How many shipments went to Norway?") == []
    section = cd.render_section(hits)
    assert "[finance_policy.md v1, passage" in section


def test_update_replaces_the_old_version_and_identical_upload_is_a_no_op(docs):
    docs.ingest(1, "glossary.md", b"A key account is a customer with more than 5 orders.", connection_key="k")
    assert docs.ingest(1, "glossary.md", b"A key account is a customer with more than 5 orders.", connection_key="k")["unchanged"]
    r = docs.ingest(1, "glossary.md", b"A key account is a customer with more than 10 orders.", connection_key="k")
    assert r["version"] == 2 and r["replaced"]
    hits = docs.search(1, "k", "what is a key account")
    assert hits and all("10 orders" in h["text"] for h in hits) and not any("5 orders" in h["text"] for h in hits)
    assert len(docs.list(1, "k")) == 1


def test_delete_and_isolation(docs):
    a = docs.ingest(1, "policy.md", POLICY.encode(), connection_key="k")
    docs.ingest(2, "other.md", b"Net revenue at the other bank is gross sales.", connection_key="k")
    assert all(h["filename"] == "policy.md" for h in docs.search(1, "k", "net revenue definition"))
    assert all(h["filename"] == "other.md" for h in docs.search(2, "k", "net revenue definition"))
    assert docs.search(1, "another-db", "net revenue definition") == []       # connection-scoped document
    t = docs.ingest(1, "tenant_wide.md", b"Net revenue excludes taxes.", connection_key=None)
    assert any(h["doc_id"] == t["id"] for h in docs.search(1, "another-db", "net revenue taxes"))   # tenant-wide document
    assert not docs.delete(2, a["id"])                                       # another tenant cannot delete it
    assert docs.delete(1, a["id"]) and all(h["doc_id"] != a["id"] for h in docs.search(1, "k", "net revenue refunds"))
    assert docs.purge(tenants=[2]) == 1 and docs.search(2, "k", "net revenue") == []


def test_end_to_end_a_document_passage_reaches_sql_generation(docs, manager, shop_path):
    engine, schema = build_index(manager, shop_path)
    docs.ingest("user:1", "finance_policy.md", POLICY.encode(), connection_key="k")
    llm = FakeLLM(lambda q, c: "SELECT SUM(amount) FROM payments")
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="What is the net revenue after refunds?",
                                   history=[], manager=manager, llm=llm)
    assert out.status == "ok" and out.rag.get("documents")
    assert out.rag["documents"][0]["filename"] == "finance_policy.md"
    assert "COMPANY DOCUMENTS" in llm.contexts[-1] and "minus refunds" in llm.contexts[-1]
    llm2 = FakeLLM(lambda q, c: "SELECT COUNT(*) FROM customers")
    out2 = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="How many customers are there?",
                                    history=[], manager=manager, llm=llm2)
    assert not out2.rag.get("documents") and "COMPANY DOCUMENTS" not in llm2.contexts[-1]
