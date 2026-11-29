"""Semantic word similarity from a compact pre-trained English word-vector table (core/rag/data/wordvec.npz, built by
scripts/build_word_vectors.py). Optional: when the file is absent every function degrades to 'no evidence' (similarity 0), so the
engine behaves exactly as without it. No database content is ever embedded here; only words from names, glossaries and questions."""
from __future__ import annotations

import os
import threading
from functools import lru_cache

import numpy as np

_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "wordvec.npz")
_LOCK = threading.Lock()
_STATE: dict = {}


def _load():
    if "index" in _STATE:
        return _STATE
    with _LOCK:
        if "index" in _STATE:
            return _STATE
        if os.environ.get("DATAPILOT_DISABLE_WORD_VECTORS", "").lower() in ("1", "true", "yes") or not os.path.exists(_PATH):
            _STATE.update(index={}, matrix=None)
            return _STATE
        data = np.load(_PATH)
        words = [str(w) for w in data["words"]]
        _STATE.update(matrix=data["vectors"].astype(np.float32), index={w: i for i, w in enumerate(words)})
    return _STATE


def available() -> bool:
    return bool(_load()["index"])


def vector(word: str):
    st = _load()
    i = st["index"].get(word.lower())
    if i is None and word.lower().endswith("s"):
        i = st["index"].get(word.lower()[:-1])
    return None if i is None else st["matrix"][i]


@lru_cache(maxsize=500_000)
def similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    va, vb = vector(a), vector(b)
    if va is None or vb is None:
        return 0.0
    return float(np.dot(va, vb))


def phrase_vector(words) -> np.ndarray | None:
    vs = [v for v in (vector(w) for w in words) if v is not None]
    if not vs:
        return None
    m = np.mean(vs, axis=0)
    n = np.linalg.norm(m)
    return m / n if n else None


def context_similarity(word: str, context_words) -> float:
    """Similarity of a candidate word (or space-separated phrase) to the centroid of context words."""
    pv = phrase_vector(word.split())
    cv = phrase_vector([w for w in context_words if w not in word.split()])
    if pv is None or cv is None:
        return 0.0
    return float(np.dot(pv, cv))


def best_match(words, candidates, threshold: float = 0.5) -> tuple[str | None, float]:
    """The candidate most similar to any of `words` (max pairwise similarity), if above threshold."""
    best, score = None, threshold
    for c in candidates:
        s = max((similarity(w, x) for w in words for x in c.split()), default=0.0)
        if s > score:
            best, score = c, s
    return best, (score if best else 0.0)
