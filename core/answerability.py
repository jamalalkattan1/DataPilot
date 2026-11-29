"""Answerability: a question that asks FOR something the database does not record is declined with an explanation instead of being
answered from a loosely related column.

Words of the question that no table name, column, reading, abbreviation or data value of this database explains are usually
harmless business words around an answerable question ("settled", "exposure"): the answer uses the most likely reading and says
which term the data does not define. A question is only declined when the unexplained word is the question's TARGET - the attribute
or entity it asks for:
    "Which doctor has the best patient REVIEWS?"           target 'patient reviews', head 'reviews' unexplained -> decline
    "What is the CREDIT SCORE of each corporate customer?"  head 'score' unexplained -> decline
    "How SATISFIED are customers with delivery speed?"      'satisfied' unexplained -> decline
    "Which LOAN OFFICER approved the most loans?"           subject 'officer' unexplained -> decline
    "Which customers have the highest EXPOSURE?"            a quantity noun: answered from the likely column and disclosed
Precision first: only a few explicit question shapes define a target; quantity nouns, terms the organisation has defined and
values stored in the data never cause a decline."""
from __future__ import annotations

import re

_SUPER = (r"(?:best|worst|most|least|highest|lowest|greatest|biggest|largest|smallest|strongest|weakest|fastest|slowest|"
          r"friendliest|safest|cheapest|newest|oldest|longest|shortest|top)")
_PATTERNS = [
    # which X has the best Y / which X serves the highest Y
    re.compile(rf"(?i)^\s*(?:which|what)\s+[\w\s'-]+?\s+(?:has|have|had|is|are|was|were|gets|got|serves|served|offers|gives|shows|"
               rf"receives|received)\s+the\s+(?P<sup>{_SUPER})\s+(?P<t>[\w\s'-]+?)\s*(?:\?|$|\s(?:in|at|among|for|of|with|from)\s)"),
    # which X is the most Y (adjective target)
    re.compile(r"(?i)^\s*(?:which|what|who)\s+[\w\s'-]*?\s*(?:is|are|was|were)\s+(?:the\s+)?(?:most|least)\s+(?P<t>[\w'-]+)\s*(?:\?|$|\s)"),
    # which X is the friendliest / the noisiest neighbour (only explicitly qualitative superlatives; see _QUALITATIVE_SUPERLATIVES)
    re.compile(r"(?i)^\s*(?:which|who)\s+[\w\s'-]*?\s*(?:is|are|was|were)\s+the\s+(?P<sup2>[a-z]{2,}(?:iest|est))\b"),
    # what is the (average) Y of / per / for X
    re.compile(r"(?i)^\s*what\s+(?:is|are|was|were)\s+(?:the\s+)?(?P<t>[\w\s'-]+?)\s+(?:of|per|for|by|in|across|among)\s"),
    # how satisfied / happy / likely ... are X
    re.compile(r"(?i)^\s*how\s+(?P<t>satisfied|happy|unhappy|likely|loyal|popular|safe|reliable|experienced|healthy|engaged|"
               r"motivated|friendly|clean|comfortable)\b"),
    # how long do X wait / queue / stay
    re.compile(r"(?i)^\s*how\s+long\s+(?:do|does|did)\s+[\w\s]+?\s+(?P<t>wait|queue|stay)\b"),
    # how many X are allergic to Y (an adjective predicate) / own a Y / complained about Y
    re.compile(r"(?i)^\s*how\s+many\s+[\w-]+\s+(?:are|were)\s+(?P<t>[a-z]+(?:ic|ous|ful|able|ible|ant|ent)\b[\w\s'-]*?)\s*(?:\?|$)"),
    re.compile(r"(?i)^\s*how\s+many\s+[\w-]+\s+(?:own|owns|complained|like|liked|prefer|preferred)\s+(?P<t>[\w\s'-]+?)\s*(?:\?|$)"),
    # last: the subject of a which-question ("Which loan officer approved ...") - the entity asked about must exist
    re.compile(r"(?i)^\s*(?:which|what)\s+(?!(?:is|are|was|were|do|does|did|kind|type|types|percentage|share|proportion|ratio)\b)"
               r"(?:\d+\s+)?(?P<t>(?:[a-z]+\s+){0,2}?[a-z]+)\s+(?:has|have|had|is|are|was|were|did|does|do|[a-z]{3,}ed)\b"),
]
# words that never carry the target (aggregations, articles, generic nouns)
_FILLER = {"the", "a", "an", "our", "their", "its", "of", "total", "overall", "average", "avg", "mean", "sum", "number", "count", "amount",
           "value", "values", "per", "each", "every", "all", "most", "least", "about", "with", "to", "for", "in", "on", "at", "and", "or",
           "net", "gross", "current", "latest", "recent", "monthly", "yearly", "annual", "daily", "weekly"}
# heads whose meaning is carried by the word before them ('safety record', 'satisfaction rating')
_GENERIC_HEADS = {"record", "records", "rate", "rates", "level", "levels", "rating", "ratings", "index", "ratio", "status", "type",
                  "types", "distribution", "breakdown", "trend", "data", "information", "details", "figure", "figures",
                  # measurement heads: an "odometer reading" is read from the odometer column (2026-11-20)
                  "reading", "readings", "measurement", "measurements"}
# quantity nouns: attached to a known entity ('loan exposure', 'account balance') a numeric column is the likely reading
_QUANTITY_NOUNS = {"exposure", "balance", "balances", "debt", "liability", "liabilities", "volume", "usage", "consumption", "margin",
                   "profit", "profits", "loss", "losses", "worth", "size", "length", "weight", "duration", "capacity", "load",
                   "throughput", "revenue", "income", "spend", "spending", "outstanding", "arrears", "turnover", "yield", "utilisation",
                   "utilization", "occupancy", "headcount", "mileage", "distance", "quantity", "total", "amount", "spent", "cost",
                   "costs", "price", "prices", "sales", "count", "number",
                   # generic money words: a monetary column of the named entity is their reading (2026-11-18)
                   "money", "funds", "value", "earnings", "takings",
                   # units of measure: a measured quantity, read from a numeric column (2026-11-19)
                   "tonnage", "tonne", "tonnes", "ton", "tons", "kilogram", "kilograms", "kg", "gram", "grams", "pound", "pounds",
                   "litre", "litres", "liter", "liters", "gallon", "gallons", "barrel", "barrels", "hectare", "hectares", "acre",
                   "acres", "acreage", "area", "metre", "metres", "meter", "meters", "kilometre", "kilometres", "kilometer",
                   "kilometers", "mile", "miles", "hour", "hours", "minute", "minutes", "kwh", "units", "volume"}
# a trailing past participle ('score GIVEN by', 'amount PAID to') describes the head noun before it; it is never the target
_IRREGULAR_PARTICIPLES = {"given", "taken", "made", "paid", "sold", "spent", "held", "kept", "won", "done", "seen", "shown", "written",
                          "driven", "grown", "known", "drawn", "built", "bought", "brought", "sent", "lent", "lost", "met", "put",
                          "set", "run", "begun", "chosen", "frozen", "stolen", "spoken", "broken", "worn", "torn", "born", "borne"}
_NOT_PARTICIPLES = {"shed", "sled", "hundred", "kindred", "sacred", "naked", "wicked", "rugged", "ragged", "jagged"}
# a counting threshold ('more than 2 parcels', 'at least 3 visits') counts records; it does not ask for a stored attribute
_THRESHOLD = re.compile(r"(?i)\b(?:(?:more|fewer|less)\s+than|at\s+(?:least|most)|over|under|exactly)\s+\d+\b|\b\d+\s+or\s+(?:more|fewer)\b")


def _participle(w: str) -> bool:
    # RC-12 (banking full run, 2026-11-22): 'balance owed' was declined because 'owed' (4 letters) was not read as a participle
    return w in _IRREGULAR_PARTICIPLES or (len(w) >= 4 and w.endswith("ed") and not w.endswith("eed") and w not in _NOT_PARTICIPLES)


# RC-12: a trailing adverb is never the recorded thing ('highest mid exchange rate ever recorded' was declined on 'ever')
_TRAILING_ADVERBS = {"ever", "already", "now", "currently", "still", "yet", "overall", "recently", "previously", "today", "so", "far",
                     "altogether", "together", "ago", "before", "anymore", "presently", "lately", "historically"}
# computed from the data, never stored as such: a target made of these is answered (percentage, ratio, difference, growth ...)
_COMPUTED = {"percentage", "percent", "proportion", "share", "ratio", "rate", "rates", "difference", "differences", "change",
             "changes", "growth", "increase", "decrease", "decline", "distribution", "composition", "breakdown", "numerous",
             "frequency", "frequent", "common", "popular", "year", "years", "month", "months", "week", "weeks", "day", "days",
             "quarter", "quarters", "date", "time", "period", "peak", "trend", "median", "maximum", "minimum", "max", "min",
             "majority", "rank", "ranking", "top", "highest", "lowest", "most", "least", "average", "mean", "sum", "total"}
# superlatives that ask for an opinion rather than a measured attribute ("the dumbest superhero" may well be the lowest
# intelligence value, so open-ended -est words are NOT treated as qualitative)
_QUALITATIVE_SUPERLATIVES = {"friendliest", "noisiest", "nicest", "happiest", "unhappiest", "prettiest", "loveliest", "ugliest",
                             "kindest", "rudest", "funniest", "cutest", "politest", "bravest", "coolest", "trendiest", "tastiest",
                             "cosiest", "coziest", "cleverest", "wisest", "laziest", "proudest", "fanciest", "messiest", "tidiest"}
# subjective concepts: a database records them only in an explicitly named column (a survey score, a review table), so a weak
# related reading (~0.3 evidence, e.g. 'satisfaction' near a status column) does not count as recording them
_SUBJECTIVE = {"satisfaction", "satisfied", "dissatisfied", "happy", "happiness", "unhappy", "reputation", "review", "reviews",
               "opinion", "opinions", "sentiment", "feeling", "feelings", "mood", "enjoy", "enjoyed", "liked", "love", "loved",
               "favourite", "favorite", "beautiful", "pretty", "friendly", "friendliness", "noisy", "polite", "rude", "manner",
               "manners", "attitude", "morale", "loyalty", "loyal", "trust", "trusted", "comfort", "comfortable", "cleanliness",
               "taste", "tasty", "popularity", "impression", "experience", "experienced", "fun", "boring"} | _QUALITATIVE_SUPERLATIVES
STRONG = 0.8  # a table or column NAME, or a confident reading


def _words(phrase: str) -> list[str]:
    return [w for w in re.findall(r"[a-z][a-z'-]+", (phrase or "").lower()) if w not in _FILLER and len(w) >= 3]


def target_of(question: str) -> str:
    q = " ".join((question or "").split())
    for pat in _PATTERNS:
        m = pat.search(q)
        if m:
            sup2 = m.groupdict().get("sup2")
            if sup2 is not None:
                if sup2.lower() not in _QUALITATIVE_SUPERLATIVES:
                    continue
                return sup2.lower()
            t = m.group("t").strip()
            if m.groupdict().get("sup") and not _words(t):
                return ""
            return t
    return ""


EXPLAINED = 0.3  # = retriever.VALUE_LEVEL_EVIDENCE: a table, column, reading, abbreviation or stored value names the word
                 # (cryptic schemas explain real words at this level: 'loan' -> ln_mst, 'transfer' -> a TRANSFER value)


def target_words(question: str) -> list[str]:
    return _words(target_of(question))


def subject_target(question: str) -> bool:
    """True when the target is the subject entity of 'Which <things> have/did ...' (only the last pattern matched), not an attribute."""
    q = " ".join((question or "").split())
    for pat in _PATTERNS[:-1]:
        m = pat.search(q)
        if m and (m.groupdict().get("sup2") is None or m.group("sup2").lower() in _QUALITATIVE_SUPERLATIVES):
            return False
    m = _PATTERNS[-1].search(q)
    if not m or not re.match(r"(?i)\s*which\b", q):
        return False
    verb = q[m.end("t"):].split()[:1]
    return bool(verb) and verb[0].lower() not in {"do", "does", "did"}   # 'What wage does each member earn': the wage is the target


def assess(question: str, evidence: dict, defined_terms: set | None = None, value_words: set | None = None,
           unexplained_entities: list | None = None) -> dict | None:
    """None when the question can be attempted; otherwise {'target', 'missing': [...], 'reason'}.
    evidence: {word: best evidence score in this database} for target_words(question) (retriever.term_evidence).
    unexplained_entities: entity tables whose meaning is not established; while there are any, a subject entity ('Which customers
    ...') that no name or reading explains is attempted, not declined, because one of them may record it under an opaque name."""
    target = target_of(question)
    if unexplained_entities and subject_target(question):
        return None
    if _THRESHOLD.search(target):
        return None  # 'more than 2 parcels': a count of records with a threshold, attempted
    raw = re.findall(r"[a-z][a-z'-]+", target.lower())
    if len(raw) >= 2 and (_participle(raw[-1]) or raw[-1] in _TRAILING_ADVERBS):  # 'average inspection score given' -> 'score'
        while len(raw) >= 2 and (_participle(raw[-1]) or raw[-1] in _TRAILING_ADVERBS):
            raw.pop()
        target = " ".join(raw)
    head = list(raw)
    while len(head) >= 2 and head[-1] in _GENERIC_HEADS:   # 'blood type distribution': the meaning is carried by 'blood'
        head.pop()
    if head and (head[-1] in _QUANTITY_NOUNS or head[-1] in _COMPUTED):
        return None  # the head is a measure ('total settled VALUE', 'net TONNAGE'), even when the word is also filler
    words = _words(target)
    if not words:
        return None
    # the head of a noun phrase comes before a post-modifier: 'quantity on HAND' is a quantity, 'number of COMPLAINTS' (nothing but
    # filler before 'of') keeps its last word
    pre = _words(re.split(r"(?i)\s+(?:on|of|in|at|under|with|from|by)\s+", target, maxsplit=1)[0])
    if pre and len(pre) < len(words):
        words = pre
    defined = {d.lower() for d in (defined_terms or ())}
    values = {v.lower() for v in (value_words or ())}

    def missing(w):
        forms = {w, w[:-1]} if w.endswith("s") else {w, w + "s"}
        if any(f in d or d in f for d in defined for f in forms) or forms & values:   # defined by the organisation / a stored value
            return False
        return float(evidence.get(w, 0.0)) < (STRONG if w in _SUBJECTIVE else EXPLAINED)
    core = list(words)
    while len(core) >= 2 and core[-1] in _GENERIC_HEADS:   # 'blood type distribution' -> 'blood'; 'safety record' -> 'safety'
        core.pop()
    key = core[-1]
    if key in _QUANTITY_NOUNS or key in _COMPUTED or key in _GENERIC_HEADS:
        return None  # a measure or a computation ('loan exposure', 'percentage', 'growth'): answered, undefined terms disclosed
    if not missing(key):
        return None
    gaps = [key]
    return {"target": target, "missing": gaps,
            "reason": f"This database does not appear to record {target!r}: no table, column or stored value corresponds to "
                      f"{', '.join(repr(g) for g in gaps)}."}
