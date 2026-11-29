"""Embeddings, computed in-process: a deterministic local hashing embedder for the vector index (meaning-level matching uses the
bundled MiniLM sentence model, core/rag/sentence_encoder.py). No external embedding service is used. A vector index is only ever
searched with the provider that built it (identified by `provider.id`)."""
from __future__ import annotations

import hashlib
import logging
import math
from functools import lru_cache

import numpy as np

from config import Config
from core.rag import lexicon

log = logging.getLogger("datapilot.rag")

MAX_TEXT_CHARS = 6000


class EmbeddingError(Exception):
    pass


def _normalize(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return (matrix / norms).astype(np.float32)


class EmbeddingProvider:
    kind = "base"
    id = "base"
    dim = 0

    def embed_documents(self, texts: list[str], progress=None) -> np.ndarray:
        raise NotImplementedError

    def embed_query(self, text: str) -> np.ndarray:
        raise NotImplementedError


@lru_cache(maxsize=50000)
def _hash_feature(feature: str, dim: int) -> tuple[int, float]:
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    value = int.from_bytes(digest, "big")
    return value % dim, 1.0 if (value >> 63) & 1 else -1.0


class LocalHashEmbeddings(EmbeddingProvider):
    """Feature-hashing embedder: word, abbreviation-expansion and character
    trigram features hashed into a fixed-size signed vector. Captures lexical
    overlap (including expanded abbreviations), not deep semantics."""

    kind = "local"

    def __init__(self, dim: int | None = None):
        self.dim = int(dim or Config.LOCAL_EMBEDDING_DIM)
        self.id = f"local-hash-v1:{self.dim}"

    def _vector(self, text: str) -> np.ndarray:
        vec = np.zeros(self.dim, dtype=np.float32)
        counts: dict[str, float] = {}

        def add(feature: str, weight: float):
            counts[feature] = counts.get(feature, 0.0) + weight

        for raw in lexicon.split_words(text[:MAX_TEXT_CHARS]):
            if raw in lexicon.FUNCTION_WORDS or raw.isdigit() or len(raw) < 2:
                continue
            tok = lexicon.singularize(raw)
            add("w:" + tok, 1.0)
            for full in lexicon.ABBREVIATIONS.get(tok, ()):
                add("w:" + full, 0.8)
            if len(tok) >= 4:
                padded = f"#{tok}#"
                for i in range(len(padded) - 2):
                    add("c:" + padded[i:i + 3], 0.2)
        for feature, weight in counts.items():
            idx, sign = _hash_feature(feature, self.dim)
            vec[idx] += sign * (1.0 + math.log(weight)) if weight >= 1 else sign * weight
        return vec

    def embed_documents(self, texts: list[str], progress=None) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        matrix = np.vstack([self._vector(t) for t in texts])
        if progress:
            progress(len(texts), len(texts))
        return _normalize(matrix)

    def embed_query(self, text: str) -> np.ndarray:
        return _normalize(self._vector(text)[None, :])[0]


def local_provider() -> LocalHashEmbeddings:
    return LocalHashEmbeddings()


def get_provider() -> EmbeddingProvider:
    """Always the in-process embedder. A non-local EMBEDDING_PROVIDER value (from an older .env) is ignored with a warning."""
    if Config.EMBEDDING_PROVIDER not in ("local", "auto", ""):
        log.warning("EMBEDDING_PROVIDER=%s is not supported (external embedding services are not used); using local embeddings.",
                    Config.EMBEDDING_PROVIDER)
    return local_provider()


def provider_from_id(embedder_id: str) -> EmbeddingProvider:
    if embedder_id.startswith("local-hash"):
        return LocalHashEmbeddings(int(embedder_id.rsplit(":", 1)[1]))
    # An index built by an earlier release with an external embedding service: it is re-embedded locally at the next indexing.
    raise EmbeddingError(f"This index was built with '{embedder_id.split(':', 1)[0]}' embeddings, which are no longer used; "
                         "it is rebuilt with local embeddings at the next indexing.")
