"""Questions that ask for several separate results ("the top 5 X by A and the top 5 X by B", "customers per country and tracks per
genre", "X who never did Y, X with more than N Y, and the X with the most Z") cannot be answered by one result table: forced into one
SELECT, the model joins unrelated tables (counts become counts of combinations), sorts two rankings by one key, limits a list to one
row, or glues differently shaped results together with UNION ALL - or returns several statements, which are refused.

Such a question is split into self-contained parts, and each part is answered by the normal pipeline on its own (retrieval,
generation, validation, checks, execution, narration). A question whose figures all fit one table (several totals over the same rows,
several attributes of the same records) stays one question.

`may_be_multi()` is a cheap gate (no model call for ordinary questions). `split()` first tries two deterministic forms that are
certain to be separate results - separate breakdowns ("customers by country and tracks by genre") and opposite rankings ("the 10
most expensive and the 10 cheapest tracks") - and otherwise asks the local model for the parts as JSON. Parts are accepted only if
every part is a question built from the question's own words: a part that brings new subject matter is a hallucination, and a part
written as SQL is not a question (the model sometimes answers the split request with queries naming tables that do not exist)."""
from __future__ import annotations

import json
import logging
import re

log = logging.getLogger(__name__)

# a request head: a ranking, an aggregate, a set condition or a breakdown - one per separately requested result
_NUM = r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|fifty|hundred)"
# superlatives ending in -est that are not superlatives
_NOT_SUPERLATIVE = {"interest", "rest", "test", "west", "request", "guest", "forest", "harvest", "contest", "protest", "digest", "nest",
                    "chest", "quest", "pest", "vest", "zest", "crest", "priest", "honest", "modest", "suggest", "invest", "manifest",
                    "arrest", "conquest", "inquest", "latest", "everest", "southwest", "northwest", "midwest", "attest", "detest",
                    "unrest", "behest", "bequest", "earnest", "tempest", "lest", "best", "est"}
_SUPERLATIVE = re.compile(r"(?i)\b([a-z]{2,}(?:iest|est))\b")
_HEAD = re.compile(r"(?i)\b(top\s+" + _NUM + r"|bottom\s+" + _NUM + r"|first\s+" + _NUM + r"|last\s+" + _NUM + r"|" + _NUM
                   + r"\s+(most|least|cheapest|highest|lowest|best|worst|[a-z]+iest)|most|least|highest|lowest|"
                   r"cheapest|best[- ]selling|best|worst|largest|smallest|biggest|number of|count of|how many|total|average|"
                   r"percentage|share|never|not included|not in any|without|appearing in|more than|at least|fewer than|"
                   r"in each|for each|per|by (country|month|year|genre|region|category|type|customer|product|day|week|quarter)|"
                   r"monthly|yearly|annual|daily|weekly)\b")
_VERB = re.compile(r"(?i)(?:^|[,;.]\s*|\band\s+)(show|find|list|identify|calculate|compute|compare|count|determine|display|give|get|"
                   r"rank|which|what|who)\b")
_SEP = re.compile(r"(?i)\s*(?:;|\.\s|,\s*and\s+|,\s+|\s+and\s+(?:the\s+|also\s+)?(?=\S))")
_STOP = set("""a an the and or of in on at to for by with from as is are was were be been it its this that these those their them they
each every all any some per both also than then there here which who whom whose what when where how many much do does did not no
show list find identify calculate compute compare count determine display give get rank sort sorted order ordered results result
highest lowest most least top bottom from to into each separately respectively first""".split())

SPLIT_PROMPT = """You split a database question into the separate results it asks for.
A question needs SEVERAL parts only when its results cannot be one table with one set of rows: different things are counted or
listed (customers per country AND products per category), or the same things are ranked by different measures (top 5 stores by
revenue AND top 5 stores by visits), or different groups of records are asked for (suppliers with no orders, suppliers with more than
10 orders, and the largest supplier).
A question needs ONE part when every requested figure can be a column of the same rows: several totals over the same records (total,
average, minimum and maximum order value), or several attributes of the same records (each order with its customer, date and amount).

Each part must be a complete question on its own, using the user's words, and keep conditions that apply to it (sorting, limits,
time periods). Never add subject matter the question does not ask about.

Respond with ONLY JSON: {{"parts": ["<question 1>", "<question 2>", ...]}} (one element when it is one question; at most {max_parts}).

Question: {question}
"""


def may_be_multi(question: str) -> bool:
    """True when the question has at least two clauses that each carry a request head (cheap; decides whether the model is asked)."""
    q = " ".join((question or "").split())
    if len(q) < 25 or len(q) > 800:
        return False
    if not re.search(r"(?i)\band\b|[,;]", q):
        return False
    clauses = [c for c in _SEP.split(q) if c and len(c.split()) >= 2]
    heads = sum(1 for c in clauses if _head(c))
    verbs = len(_VERB.findall(q))
    return heads >= 2 or (verbs >= 2 and heads >= 1)


def _superlatives(text: str) -> list:
    return [w for w in _SUPERLATIVE.findall(text or "") if w.lower() not in _NOT_SUPERLATIVE]


def _head(clause: str) -> bool:
    return bool(_HEAD.search(clause)) or bool(_superlatives(clause))


# ------------------------------------------------------------------ deterministic forms (certain to be separate results)
_LEAD = set("""show list give me find count display get tell what is are how many number of the a an total all please and also""".split())
_HIGH = re.compile(r"(?i)\b(most|highest|largest|biggest|top|greatest|longest|heaviest|priciest|newest|best)\b")
_LOW = re.compile(r"(?i)\b(least|lowest|smallest|bottom|cheapest|shortest|lightest|oldest|worst|fewest)\b")
_BREAKDOWN = re.compile(r"(?i)^(?P<subj>.*?\b[a-z]{3,}.*?)\s+(?:by|per|in each|for each|of each)\s+(?P<dim>[a-z][\w ]*)$")
_RANK = re.compile(r"(?i)^(?P<pre>.*?)\b(?:the\s+)?(?P<n>" + _NUM + r")\s+(?P<adj>(?:most|least)\s+[a-z]+|[a-z]+est|[a-z]+iest|highest|"
                   r"lowest|top|bottom)(?P<noun>(?:\s+[a-z]+)*)\s*$")


def _lead(clause: str) -> str:
    """The request words a clause starts with ('Count', 'How many', 'Show the number of')."""
    out = []
    for w in clause.split():
        if w.lower().strip(",.?") in _LEAD:
            out.append(w)
        else:
            break
    return " ".join(out)


_VERB_WORDS = {"show", "list", "give", "me", "find", "count", "display", "get", "tell", "how", "many", "what", "which", "is", "are",
               "calculate", "compute", "identify", "rank"}


def _with_verb(clause: str, first: str) -> str:
    """A clause that does not start with a request verb takes the first clause's ('the number of items per maker' -> 'Show the
    number of items per maker')."""
    words = clause.split()
    if words and words[0].lower() in _VERB_WORDS:
        return clause
    verbs = []
    for w in first.split():
        if w.lower() in _VERB_WORDS:
            verbs.append(w)
        else:
            break
    return " ".join(verbs + words) if verbs else clause


def rule_split(question: str) -> list | None:
    """Two forms that cannot be one result table, recognised without a model:
    * separate breakdowns: 'count customers by country and tracks by genre' - two clauses, each '<things> by|per|in each <dimension>',
      about different things or different dimensions;
    * opposite rankings: 'the 10 most expensive and the 10 cheapest tracks' - two top-N clauses ranked in opposite directions.
    The second clause borrows the first one's request words (and, for rankings, the shared noun at the end)."""
    q = " ".join((question or "").split()).rstrip(" ?.!")
    parts = [c.strip(" ,") for c in re.split(r"(?i)\s*(?:;|,?\s+and\s+(?:also\s+)?)", q) if c.strip(" ,")]
    if len(parts) != 2:
        return None
    a, b = parts
    lead = _lead(a)
    # opposite rankings
    ra, rb = _RANK.match(a), _RANK.match(b)
    if ra and rb and ((_HIGH.search(ra["adj"]) and _LOW.search(rb["adj"])) or (_LOW.search(ra["adj"]) and _HIGH.search(rb["adj"]))
                      or (_superlatives(ra["adj"]) and _superlatives(rb["adj"]) and ra["adj"].lower() != rb["adj"].lower())):
        noun = (rb["noun"] or ra["noun"]).strip()
        if not noun:
            return None
        pre = ra["pre"].strip() or "Show"
        first = f"{pre} the {ra['n']} {ra['adj']} {(ra['noun'] or ' ' + noun).strip()}"
        second = _with_verb(f"{rb['pre'].strip()} the {rb['n']} {rb['adj']} {noun}".strip(), pre)
        return [" ".join(first.split()), " ".join(second.split())]
    # separate breakdowns
    ba, bb = _BREAKDOWN.match(a), _BREAKDOWN.match(b)
    if ba and bb:
        sa = {w for w in _content(ba["subj"])}
        sb = {w for w in _content(bb["subj"])}
        if not sb or (sa == sb and ba["dim"].strip().lower() == bb["dim"].strip().lower()):
            return None
        return [a, _with_verb(b, a)]
    return None


_SQL_PART = re.compile(r"(?is)\bselect\b.+\bfrom\b|\bgroup\s+by\b|\border\s+by\b|\bjoin\b.+\bon\b|\bcount\s*\(|\bsum\s*\(|"
                       r"\bavg\s*\(|\bwhere\b.+[=<>]|[a-z]+_[a-z_]+\s*(?:,|=)")


def _rules_on() -> bool:
    try:
        from config import Config
        return bool(getattr(Config, "MULTI_PART_RULES", True))
    except Exception:  # noqa: BLE001
        return True


def looks_like_sql(part: str) -> bool:
    return bool(_SQL_PART.search(part or ""))


def _content(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if w not in _STOP and len(w) > 2}


def _stem(w: str) -> str:
    for suf in ("ing", "ies", "es", "s", "ed"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def accept(question: str, parts: list, max_parts: int) -> list | None:
    """The parts if they are a usable split of the question, else None."""
    if not isinstance(parts, list):
        return None
    parts = [" ".join(str(p).split()) for p in parts if isinstance(p, str) and str(p).strip()]
    parts = list(dict.fromkeys(parts))
    if len(parts) < 2 or len(parts) > max_parts:
        return None
    qwords = {_stem(w) for w in _content(question)}
    if _rules_on() and any(looks_like_sql(p) for p in parts) and not looks_like_sql(question):
        return None       # SQL is not a question: the model answered instead of splitting
    for p in parts:
        words = {_stem(w) for w in _content(p)}
        if len(p.split()) < 3 or not words:
            return None
        new = words - qwords
        if len(new) > 2 or len(new) > len(words) / 2:
            return None   # a part about something the question does not mention
    return parts


def split(question: str, llm, max_parts: int = 4) -> list | None:
    """Self-contained parts of a multi-result question, or None (answer it as one question)."""
    ruled = rule_split(question) if _rules_on() else None
    if ruled:
        ok = accept(question, ruled, max_parts)
        if ok:
            return ok
    try:
        data = llm.generate_json(SPLIT_PROMPT.format(question=question, max_parts=max_parts))
    except Exception as exc:  # noqa: BLE001 - the question is still answered as one
        log.info("Question split skipped: %s", getattr(exc, "kind", type(exc).__name__))
        return None
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return None
    return accept(question, (data or {}).get("parts") if isinstance(data, dict) else None, max_parts)
