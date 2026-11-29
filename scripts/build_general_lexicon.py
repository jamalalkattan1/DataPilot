"""Builds core/rag/data/general_nouns.tsv from Princeton WordNet 3.0 (via NLTK): one line per single-word noun lemma with the
gloss of its most frequent sense and up to four hypernym words. Used only as a fallback definition source for ordinary English
words that no industry pack defines. Requires `nltk` and the WordNet corpus (python -m nltk.downloader wordnet)."""
import os
import re

from nltk.corpus import wordnet as wn

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core", "rag", "data", "general_nouns.tsv")


def main():
    rows = {}
    for syn in wn.all_synsets("n"):
        for lem in syn.lemmas():
            w = lem.name().lower()
            if not re.fullmatch(r"[a-z]{3,}", w) or w in rows:
                continue
            first = wn.synsets(w, pos="n")
            if not first:
                continue
            s = first[0]
            hyper = []
            for h in s.closure(lambda x: x.hypernyms(), depth=3):
                for hl in h.lemmas()[:1]:
                    name = hl.name().lower()
                    if re.fullmatch(r"[a-z]{3,}", name) and name not in hyper:
                        hyper.append(name)
            rows[w] = (s.definition().replace("\t", " "), " ".join(hyper[:4]))
    with open(OUT, "w", encoding="utf-8") as fh:
        for w in sorted(rows):
            fh.write(f"{w}\t{rows[w][0]}\t{rows[w][1]}\n")
    print(len(rows), "nouns ->", OUT)


if __name__ == "__main__":
    main()
