"""Industry Intelligence Packs.

The universal core never mentions an industry. A pack contributes (a) a glossary: word -> business gloss, structural kind and related
concepts, and (b) optionally validation rules. Packs are registered here; adding an industry means adding a module with a GLOSSARY
string and calling `register`. Industry detection is confidence-aware: it needs several distinct pack terms and a margin over the
runner-up, otherwise the schema is reported as 'unknown/mixed' and only the universal glossary is applied at full weight.

Extension contract (see docs/ARCHITECTURE.md): a pack module exposes KEY, TITLE, STATUS ('evaluated' only if it has its
own evaluation evidence, otherwise 'vocabulary-only') and GLOSSARY lines of the form  word|kind|gloss|related words (space separated)."""
from __future__ import annotations

import importlib
from functools import lru_cache
from dataclasses import dataclass

KINDS = {"entity", "reference", "event", "document", "schedule", "snapshot", "log", "link", "config", "staging"}


@dataclass(frozen=True)
class Term:
    word: str
    kind: str
    gloss: str
    related: tuple


@dataclass
class Pack:
    key: str
    title: str
    status: str
    terms: dict
    abbreviations: dict = None


_REGISTRY: dict[str, Pack] = {}


def parse_glossary(text: str) -> dict:
    out = {}
    for line in text.strip().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 3 or parts[1] not in KINDS:
            raise ValueError(f"bad glossary line: {line}")
        out[parts[0].lower()] = Term(parts[0].lower(), parts[1], parts[2], tuple((parts[3] if len(parts) > 3 else "").split()))
    return out


def parse_abbreviations(text: str) -> dict:
    """Conventional abbreviations of an industry (lines `abbr|expansion; other expansion`). They are candidates, never answers:
    the resolver still weighs them against context."""
    out = {}
    for line in (text or "").strip().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        a, _, rest = line.partition("|")
        if not rest:
            raise ValueError(f"bad abbreviation line: {line}")
        out[a.strip().lower()] = tuple(x.strip().lower() for x in rest.split(";") if x.strip())
    return out


def register(module_name: str) -> Pack:
    m = importlib.import_module(f"core.packs.{module_name}")
    pack = Pack(m.KEY, m.TITLE, m.STATUS, parse_glossary(m.GLOSSARY), parse_abbreviations(getattr(m, "ABBREVIATIONS", "")))
    _REGISTRY[pack.key] = pack
    return pack


INDUSTRY_PACKS = ("banking", "insurance", "healthcare", "telecom", "logistics", "retail", "manufacturing", "government", "utilities",
                  "hospitality", "aviation", "education")


def industry_packs_enabled() -> bool:
    """DATAPILOT_DISABLE_INDUSTRY_PACKS=1 runs the universal engine alone (universal glossary only), as required for universal
    generalisation evaluation."""
    import os
    return os.environ.get("DATAPILOT_DISABLE_INDUSTRY_PACKS", "").lower() not in ("1", "true", "yes")


def packs() -> dict[str, Pack]:
    if not _REGISTRY:
        register("universal")
        for name in INDUSTRY_PACKS:
            register(name)
    if industry_packs_enabled():
        return _REGISTRY
    return {"universal": _REGISTRY["universal"]}


def lookup(word: str, industry: str | None = None) -> tuple[Term, str] | None:
    """Term for a word: the detected industry pack first, then the universal glossary, then any other pack (reported as such)."""
    reg = packs()
    order = ([industry] if industry and industry in reg else []) + ["universal"] + [k for k in reg if k not in (industry, "universal")]
    for k in order:
        t = reg[k].terms.get(word)
        if t:
            return t, k
    return None


@lru_cache(maxsize=1)
def _general() -> dict:
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "rag", "data", "general_nouns.tsv")
    out = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                w, gloss, hyper = (line.rstrip("\n").split("\t") + ["", ""])[:3]
                out[w] = Term(w, "entity", gloss, tuple(hyper.split()))
    except OSError:
        pass
    return out


def general_lookup(word: str) -> Term | None:
    """Dictionary definition of an ordinary English noun (WordNet-derived), for words no industry pack defines. Weaker evidence than a
    pack glossary: the first dictionary sense is not necessarily the business sense."""
    return _general().get(word)


def detect_industry(words: set) -> dict:
    """Scores each industry pack by the number of its distinct specific terms present among the schema's words."""
    reg = packs()
    scores = {k: len([w for w in words if w in p.terms and w not in reg["universal"].terms]) for k, p in reg.items() if k != "universal"}
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    if not ranked:
        return {"industry": "unknown", "confidence": "none", "scores": scores}
    top, second = ranked[0], ranked[1] if len(ranked) > 1 else ("", 0)
    if top[1] >= 4 and top[1] >= 1.6 * max(1, second[1]):
        return {"industry": top[0], "confidence": "high" if top[1] >= 8 else "medium", "scores": scores}
    if top[1] >= 3 and top[1] > second[1]:
        return {"industry": top[0], "confidence": "low", "scores": scores}
    return {"industry": "unknown", "confidence": "none", "scores": scores}
