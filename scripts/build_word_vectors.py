"""Builds core/rag/data/wordvec.npz: a compact English word-vector table for semantic similarity (abbreviation disambiguation,
question-to-schema matching, describing unreadable tables). Source: spaCy en_core_web_lg 3.8.0 vectors (MIT-licensed package;
vectors trained on web text). Words are restricted to the engine's English word lists and the universal glossary (no industry-pack vocabulary), reduced to 128 dimensions by PCA and stored
as unit-length float16.
    pip install spacy==3.8.* <en_core_web_lg-3.8.0 wheel from github.com/explosion/spacy-models/releases>
    python scripts/build_word_vectors.py"""
import os
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DIM = 128


def main():
    import spacy
    from core.rag import lexicon
    from core import packs
    nlp = spacy.load("en_core_web_lg", exclude=["parser", "ner", "tagger", "lemmatizer", "attribute_ruler", "senter", "tok2vec"])
    vocab = set(lexicon._english()) | set(packs._general())
    for p in [packs.packs()["universal"]]:  # never industry packs: the universal engine must not inherit their vocabulary
        for w, t in p.terms.items():
            vocab.add(w)
            vocab.update(t.related)
    words, rows = [], []
    for w in sorted(vocab):
        if not (w.isalpha() and 2 <= len(w) <= 24 and w.islower()):
            continue
        lex = nlp.vocab[w]
        if lex.has_vector:
            words.append(w)
            rows.append(lex.vector)
    m = np.asarray(rows, dtype=np.float32)
    m -= m.mean(axis=0)
    _u, _s, vt = np.linalg.svd(m[np.random.default_rng(0).choice(len(m), min(60000, len(m)), replace=False)], full_matrices=False)
    red = m @ vt[:DIM].T
    red /= np.linalg.norm(red, axis=1, keepdims=True) + 1e-9
    out = os.path.join(ROOT, "core", "rag", "data", "wordvec.npz")
    np.savez_compressed(out, words=np.array(words), vectors=red.astype(np.float16))
    print(len(words), "words ->", out, round(os.path.getsize(out) / 1e6, 1), "MB")


if __name__ == "__main__":
    main()
