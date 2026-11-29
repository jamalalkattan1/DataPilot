"""Dependency-free sentence embeddings: all-MiniLM-L6-v2 (6-layer BERT, 384 dimensions, mean pooling) implemented in numpy, with
a WordPiece tokenizer. Used to compare the *meaning* of a question with the meaning of table and column descriptions, and to compare
a table's evidence with candidate interpretations. Weights live in core/rag/data/minilm (scripts/build_sentence_model.py).

Only metadata text is encoded (names, inferred meanings, question text); source rows are never embedded. When the weights are absent
or DATAPILOT_DISABLE_SENTENCE_MODEL=1, `available()` is False and callers fall back to their previous behaviour."""
from __future__ import annotations

import os
import threading
import unicodedata
from functools import lru_cache

import numpy as np

_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "minilm")
_LOCK = threading.Lock()
_M: dict = {}
MAX_TOKENS = 64


def available() -> bool:
    if os.environ.get("DATAPILOT_DISABLE_SENTENCE_MODEL", "").lower() in ("1", "true", "yes"):
        return False
    return os.path.exists(os.path.join(_DIR, "weights.npz")) and os.path.exists(os.path.join(_DIR, "vocab.txt"))


def _load():
    if _M:
        return _M
    with _LOCK:
        if _M:
            return _M
        d = np.load(os.path.join(_DIR, "weights.npz"))
        w = {k.replace("__", "."): (d[k].astype(np.float32) if d[k].dtype.kind == "f" else d[k]) for k in d.files}
        vocab = {}
        with open(os.path.join(_DIR, "vocab.txt"), encoding="utf-8") as fh:
            for i, line in enumerate(fh):
                vocab[line.rstrip("\n")] = i
        _M.update(w=w, vocab=vocab)
    return _M


# ------------------------------------------------------------------ tokenizer (BERT uncased basic + WordPiece)
def _is_punct(ch: str) -> bool:
    cp = ord(ch)
    if 33 <= cp <= 47 or 58 <= cp <= 64 or 91 <= cp <= 96 or 123 <= cp <= 126:
        return True
    return unicodedata.category(ch).startswith("P")


def _basic(text: str) -> list:
    text = unicodedata.normalize("NFD", text.lower())
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    out, cur = [], []
    for ch in text:
        if ch.isspace():
            if cur:
                out.append("".join(cur))
                cur = []
        elif _is_punct(ch):
            if cur:
                out.append("".join(cur))
                cur = []
            out.append(ch)
        else:
            cur.append(ch)
    if cur:
        out.append("".join(cur))
    return out


def _wordpiece(word: str, vocab: dict) -> list:
    if len(word) > 100:
        return ["[UNK]"]
    pieces, start = [], 0
    while start < len(word):
        end, cur = len(word), None
        while start < end:
            sub = word[start:end] if start == 0 else "##" + word[start:end]
            if sub in vocab:
                cur = sub
                break
            end -= 1
        if cur is None:
            return ["[UNK]"]
        pieces.append(cur)
        start = end
    return pieces


def tokenize(text: str) -> list:
    vocab = _load()["vocab"]
    toks = ["[CLS]"]
    for w in _basic(text):
        toks.extend(_wordpiece(w, vocab))
        if len(toks) >= MAX_TOKENS - 1:
            toks = toks[:MAX_TOKENS - 1]
            break
    toks.append("[SEP]")
    return [vocab.get(t, vocab["[UNK]"]) for t in toks]


# ------------------------------------------------------------------ model
def _ln(x, g, b, eps=1e-12):
    mu = x.mean(-1, keepdims=True)
    var = ((x - mu) ** 2).mean(-1, keepdims=True)
    return (x - mu) / np.sqrt(var + eps) * g + b


def _gelu(x):
    return 0.5 * x * (1.0 + np.tanh(0.7978845608028654 * (x + 0.044715 * x ** 3)))


def _encode_batch(ids_list: list) -> np.ndarray:
    w = _load()["w"]
    n = max(len(i) for i in ids_list)
    ids = np.zeros((len(ids_list), n), dtype=np.int64)
    mask = np.zeros((len(ids_list), n), dtype=np.float32)
    for r, seq in enumerate(ids_list):
        ids[r, :len(seq)] = seq
        mask[r, :len(seq)] = 1.0
    x = w["embeddings.word_embeddings.weight"][ids] + w["embeddings.position_embeddings.weight"][:n][None] \
        + w["embeddings.token_type_embeddings.weight"][0][None, None]
    x = _ln(x, w["embeddings.LayerNorm.weight"], w["embeddings.LayerNorm.bias"])
    heads, dh = 12, 32
    att_bias = (1.0 - mask)[:, None, None, :] * -1e9
    for L in range(6):
        p = f"encoder.layer.{L}."
        q = x @ w[p + "attention.self.query.weight"].T + w[p + "attention.self.query.bias"]
        k = x @ w[p + "attention.self.key.weight"].T + w[p + "attention.self.key.bias"]
        v = x @ w[p + "attention.self.value.weight"].T + w[p + "attention.self.value.bias"]
        B = x.shape[0]
        q = q.reshape(B, n, heads, dh).transpose(0, 2, 1, 3)
        k = k.reshape(B, n, heads, dh).transpose(0, 2, 3, 1)
        v = v.reshape(B, n, heads, dh).transpose(0, 2, 1, 3)
        s = (q @ k) / np.sqrt(dh) + att_bias
        s = np.exp(s - s.max(-1, keepdims=True))
        s /= s.sum(-1, keepdims=True)
        ctx = (s @ v).transpose(0, 2, 1, 3).reshape(B, n, heads * dh)
        a = ctx @ w[p + "attention.output.dense.weight"].T + w[p + "attention.output.dense.bias"]
        x = _ln(x + a, w[p + "attention.output.LayerNorm.weight"], w[p + "attention.output.LayerNorm.bias"])
        h = _gelu(x @ w[p + "intermediate.dense.weight"].T + w[p + "intermediate.dense.bias"])
        o = h @ w[p + "output.dense.weight"].T + w[p + "output.dense.bias"]
        x = _ln(x + o, w[p + "output.LayerNorm.weight"], w[p + "output.LayerNorm.bias"])
    pooled = (x * mask[:, :, None]).sum(1) / np.maximum(mask.sum(1, keepdims=True), 1e-9)
    return pooled / np.maximum(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-9)


@lru_cache(maxsize=20_000)
def _encode_one(text: str) -> bytes:
    return _encode_batch([tokenize(text)])[0].astype(np.float32).tobytes()


def encode(texts: list, batch_size: int = 32) -> np.ndarray:
    """Unit-length 384-dimensional embeddings, one row per text (batched by length)."""
    if not texts:
        return np.zeros((0, 384), dtype=np.float32)
    out = [None] * len(texts)
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    for s in range(0, len(order), batch_size):
        chunk = order[s:s + batch_size]
        for i, v in zip(chunk, _encode_batch([tokenize(texts[i]) for i in chunk])):
            out[i] = v
    return np.vstack(out).astype(np.float32)


def encode_one(text: str) -> np.ndarray:
    return np.frombuffer(_encode_one(text), dtype=np.float32)


def similarity(a: str, b: str) -> float:
    return float(np.dot(encode_one(a), encode_one(b)))
