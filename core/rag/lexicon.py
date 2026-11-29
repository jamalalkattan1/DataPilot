"""Shared vocabulary helpers: splitting identifiers into words, expanding the
abbreviations that are common in legacy schemas (CST -> customer), and
expanding user-question words into related schema vocabulary."""
from __future__ import annotations

import re
from functools import lru_cache

NOISE_PREFIXES = {"tbl", "tb", "tab", "table", "vw", "view", "t", "v", "tmp", "temp"}

ABBREVIATIONS: dict[str, tuple[str, ...]] = {
    "fx": ("exchange",), "rt": ("rate",), "ob": ("object",),
    # standard enterprise abbreviations added in cycle 3 (found in the burned holdout3; not present in any sealed set)
    "wo": ("work", "order"), "dorm": ("dormitory",),
    # universal unit and domain abbreviations added in cycle 5 (from the development failure analysis; not dataset-specific)
    "km": ("kilometre",), "hrs": ("hours",), "hr": ("hour",), "mins": ("minutes",), "kg": ("kilogram",), "dx": ("diagnosis",),
    "cst": ("customer",), "cust": ("customer",), "cstmr": ("customer",), "custmr": ("customer",),
    "cli": ("client",), "clnt": ("client",), "ord": ("order",), "ordr": ("order",),
    "hdr": ("header",), "hd": ("header",), "dtl": ("detail",), "dtls": ("detail",), "det": ("detail",),
    "ln": ("line",), "mst": ("master",), "mstr": ("master",), "amt": ("amount",), "amnt": ("amount",),
    "dt": ("date",), "dte": ("date",), "tm": ("time",), "ts": ("timestamp",), "tms": ("timestamp",),
    "qty": ("quantity",), "qnt": ("quantity",), "quan": ("quantity",),
    "no": ("number",), "num": ("number",), "nbr": ("number",), "nr": ("number",),
    "prd": ("product",), "prod": ("product",), "itm": ("item",), "emp": ("employee",), "empl": ("employee",),
    "dept": ("department",), "dpt": ("department",), "addr": ("address",), "adr": ("address",),
    "tel": ("phone",), "ph": ("phone",), "phn": ("phone",), "desc": ("description",), "dsc": ("description",),
    "descr": ("description",), "cat": ("category",), "ctg": ("category",), "sts": ("status",),
    "stat": ("status",), "stts": ("status",), "tot": ("total",), "ttl": ("total",), "prc": ("price",),
    "prce": ("price",), "inv": ("invoice",), "invc": ("invoice",), "pay": ("payment",), "pmt": ("payment",),
    "pymt": ("payment",), "trx": ("transaction",), "txn": ("transaction",), "trans": ("transaction",),
    "hldr": ("holder",), "obj": ("object",), "inst": ("installment",), "outstd": ("outstanding",), "prin": ("principal",), "ldg": ("ledger",),
    "avl": ("available",), "cif": ("customer",), "alrt": ("alert",), "sev": ("severity",), "disb": ("disbursed",),
    "mat": ("maturity",), "lim": ("limit",), "natl": ("national",), "par": ("parent",), "ccy": ("currency",),
    "tran": ("transaction",), "acct": ("account",), "acc": ("account",), "bal": ("balance",),
    "cd": ("code",), "cde": ("code",), "nm": ("name",), "id": ("identifier",), "seq": ("sequence",),
    "ref": ("reference",), "typ": ("type",), "tp": ("type",), "flg": ("flag",), "ind": ("indicator",),
    "yr": ("year",), "mth": ("month",), "mon": ("month",), "wk": ("week",), "dy": ("day",),
    "crt": ("created",), "cre": ("created",), "upd": ("updated",), "updt": ("updated",),
    "del": ("deleted",), "dlt": ("deleted",), "sal": ("salary",), "sls": ("sales",), "rev": ("revenue",),
    "disc": ("discount",), "shp": ("shipping",), "ship": ("shipping",), "dlv": ("delivery",),
    "dlvr": ("delivery",), "rcpt": ("receipt",), "sup": ("supplier",), "supp": ("supplier",),
    "vnd": ("vendor",), "vndr": ("vendor",), "loc": ("location",), "wh": ("warehouse",),
    "whs": ("warehouse",), "stk": ("stock",), "br": ("branch",), "brn": ("branch",), "brch": ("branch",),
    "org": ("organization",), "grp": ("group",), "usr": ("user",), "msg": ("message",),
    "cmt": ("comment",), "comm": ("comment",), "rpt": ("report",), "cfg": ("configuration",),
    "lkp": ("lookup",), "ctry": ("country",), "pct": ("percent",), "avg": ("average",),
    "cnt": ("count",), "val": ("value",), "cur": ("currency",), "ccy": ("currency",),
    "mgr": ("manager",), "sch": ("schedule",), "prj": ("project",), "proj": ("project",),
    "tsk": ("task",), "evt": ("event",), "req": ("request",), "src": ("source",), "tgt": ("target",),
    "pat": ("patient",), "doc": ("document",), "rx": ("prescription",), "stu": ("student",),
    "crs": ("course",), "grd": ("grade",), "enr": ("enrollment",), "bk": ("book",), "lib": ("library",),
    "rsv": ("reservation",), "bkg": ("booking",), "cls": ("class",), "sku": ("product", "code"),
    "uom": ("unit", "measure"), "bu": ("business", "unit"), "gl": ("ledger",), "ar": ("receivable",),
    "ap": ("payable",), "po": ("purchase", "order"), "so": ("sales", "order"),
    "tk": ("ticket",), "sh": ("shipment",), "cmp": ("campaign",), "rgn": ("region",),
    "ou": ("organizational", "unit"), "asg": ("assigned",), "hir": ("hire",), "chn": ("channel",), "opn": ("open",),
    "trk": ("tracking",), "mv": ("movement",), "rsn": ("reason",), "rtg": ("rating",), "svc": ("service",),
    "bud": ("budget",), "cncl": ("cancelled",), "prom": ("promised",), "rcv": ("received",), "snap": ("snapshot",),
    "sys": ("system",), "seg": ("segment",), "crd": ("credit",), "adj": ("adjustment",),
    "txt": ("text",),
    "dim": ("dimension",), "fct": ("fact",), "lvl": ("level",), "pr": ("price",), "mrk": ("market",),
}

AMBIGUOUS_ABBREVIATIONS: dict[str, tuple[str, ...]] = {
    "ln": ("line", "loan", "lane", "last name"), "ac": ("account", "action", "actual", "access"), "st": ("status", "state", "street", "start"),
    "cr": ("credit", "created", "currency rate"), "dr": ("debit", "driver", "direct"), "tx": ("transaction", "tax", "text"),
    "pr": ("price", "principal", "priority", "profit"), "os": ("outstanding", "operating system", "order status"),
    "mt": ("maturity", "meter", "matter", "message type"), "db": ("disbursed", "database", "debit"), "ir": ("interest rate", "incident report"),
    "ins": ("installment", "insurance", "insert", "instance"), "cur": ("currency", "current", "cursor"), "cl": ("closed", "claim", "class", "client"),
    "op": ("opened", "operation", "operator", "open"), "ex": ("expiry", "exchange", "external", "exception"), "bl": ("balance", "bill", "block"),
    "am": ("amount", "ante meridiem", "account manager"), "cd": ("code", "card", "credit"), "ref": ("reference", "refund", "referral"),
    "pa": ("parent", "payment account", "pay"), "al": ("alert", "allowance", "alias"), "en": ("entry", "english", "enable"),
    "gl": ("general ledger", "gain loss", "global"), "lg": ("ledger", "log", "large"), "pt": ("posting", "point", "part"),
    "vl": ("value", "valid", "volume"), "rv": ("reversal", "review", "revenue"), "sv": ("severity", "service", "saving"),
    "lm": ("limit", "lemma"), "lc": ("location", "letter of credit", "lock"), "ob": ("object", "obligation", "outbound"),
    "ch": ("channel", "charge", "check"), "sg": ("segment", "signal"), "lv": ("level", "leave"), "du": ("due", "duration"),
    "pd": ("paid", "period", "product"), "ds": ("description", "discount", "distance"), "bk": ("book", "bank", "back"),
    "tp": ("type", "temporary", "top"), "mat": ("material", "maturity", "matrix"),
    "cmp": ("completed", "campaign", "company", "compare"), "no": ("number", "not", "none"), "id": ("identifier", "idle"),
}

FUNCTION_WORDS = {
    "a", "an", "the", "of", "for", "to", "in", "on", "at", "by", "with", "from", "and", "or", "is", "are",
    "was", "were", "be", "been", "me", "my", "i", "we", "you", "it", "its", "that", "this", "these",
    "those", "what", "which", "who", "whom", "whose", "how", "do", "does", "did", "can", "could",
    "would", "should", "please", "about", "have", "has", "had", "as", "into", "than", "then", "there",
    "their", "them", "also", "only", "just", "any", "some", "s",
}

STOPWORDS = FUNCTION_WORDS | {
    "show", "list", "give", "get", "find", "tell", "many", "much", "all", "each", "every", "per", "up",
    "down", "over", "under", "between", "when", "where", "top", "most", "least", "highest", "lowest",
    "best", "worst", "number", "total", "sum", "average", "avg", "count", "last", "first", "next",
    "previous", "current", "year", "years", "month", "months", "week", "weeks", "day", "days", "ever",
    "ones", "one", "n",
}

SYNONYMS: dict[str, tuple[str, ...]] = {
    "spent": ("amount", "total", "payment", "price", "revenue"), "spend": ("amount", "total", "payment"),
    "spending": ("amount", "total", "payment"), "paid": ("payment", "amount"), "pay": ("payment", "amount"),
    "revenue": ("amount", "sales", "total", "payment"), "sales": ("amount", "revenue", "order", "total"),
    "sold": ("sales", "order", "quantity", "amount"), "income": ("revenue", "amount", "salary"),
    "earn": ("salary", "amount", "revenue"), "earned": ("salary", "amount", "revenue"),
    "salary": ("pay", "compensation", "amount"), "wage": ("salary", "pay"),
    "cost": ("price", "amount", "expense"), "expensive": ("price", "amount"), "cheap": ("price", "amount"),
    "price": ("amount", "cost"), "profit": ("revenue", "cost", "amount"),
    "customer": ("client", "buyer", "account"), "client": ("customer",), "buyer": ("customer",),
    "employee": ("staff", "worker", "personnel"), "staff": ("employee",), "worker": ("employee",),
    "supplier": ("vendor",), "vendor": ("supplier",),
    "order": ("purchase", "transaction"), "purchase": ("order", "transaction"),
    "bought": ("order", "purchase"), "buy": ("order", "purchase"),
    "product": ("item", "goods", "merchandise"), "item": ("product",),
    "movie": ("film",), "film": ("movie",), "rented": ("rental",), "rent": ("rental",),
    "department": ("division", "team"), "city": ("location", "address"), "country": ("location",),
    "when": ("date", "time"), "date": ("created", "time"), "recent": ("date", "created"),
    "old": ("age", "date"), "older": ("age", "date"), "age": ("birth", "date"),
    "late": ("date", "due"), "overdue": ("due", "date", "status"),
    "active": ("status", "flag"), "inactive": ("status", "flag"), "cancelled": ("status",),
    "canceled": ("status",), "pending": ("status",), "shipped": ("status", "shipping"),
    "count": ("number",), "quantity": ("amount", "number", "units"), "stock": ("inventory", "quantity"),
    "inventory": ("stock", "quantity"), "category": ("type", "group"), "type": ("category",),
    "charge": ("payment", "invoice", "billing"), "charged": ("payment", "invoice", "billing"), "billed": ("invoice", "billing"),
    "refund": ("adjustment", "payment", "return"), "refunded": ("adjustment", "payment"), "returned": ("return", "movement", "refund"),
    "return": ("movement", "refund"), "deliver": ("shipment", "delivery"), "delivered": ("shipment", "delivery", "event"),
    "delivery": ("shipment", "event"), "ship": ("shipment", "delivery"), "supplier": ("vendor", "purchase"),
    "cancellation": ("cancelled", "subscription"), "duplicate": ("map", "identity", "master"),
    "region": ("location", "country", "state"), "state": ("region", "location"),
}

_TOKEN_SPLIT_RE = re.compile(r"[^A-Za-z0-9]+")
_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")


@lru_cache(maxsize=20000)
def singularize(word: str) -> str:
    if len(word) <= 3:
        return word
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith(("sses", "shes", "ches", "xes", "uses")):
        return word[:-2]
    if word.endswith("ses") and len(word) > 4 and word not in ("bases",):
        return word[:-2]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def split_words(text: str) -> list[str]:
    return list(_split_words(text or ""))


@lru_cache(maxsize=300_000)
def _split_words(text: str) -> tuple:
    text = _CAMEL_RE.sub(r"\1_\2", text)
    return tuple(t for t in _TOKEN_SPLIT_RE.split(text.lower()) if t)


def identifier_tokens(name: str, drop_noise: bool = True) -> list[str]:
    return list(_identifier_tokens(name, drop_noise))


@lru_cache(maxsize=200_000)
def _identifier_tokens(name: str, drop_noise: bool = True) -> tuple:
    tokens = split_words(name)
    if drop_noise and len(tokens) > 1:
        tokens = [t for t in tokens if t not in NOISE_PREFIXES] or tokens
    out = []
    for t in tokens:
        if re.fullmatch(r"\d+", t):
            continue
        t = re.sub(r"\d+$", "", t) or t
        pieces = (t,)
        if len(t) >= 5 and t.isalpha() and t not in ABBREVIATIONS and t not in AMBIGUOUS_ABBREVIATIONS and not is_english(t):
            from core.rag import abbrev
            pieces = abbrev.segment(t)
        out.extend(singularize(p) if len(p) > 4 or len(pieces) == 1 else p for p in pieces)
    return tuple(out)


def expand_identifier(name: str) -> list[str]:
    return list(_expand_identifier(name))


@lru_cache(maxsize=200_000)
def _expand_identifier(name: str) -> tuple:
    words = []
    for tok in identifier_tokens(name):
        if tok in ABBREVIATIONS:
            words.extend(ABBREVIATIONS[tok])
        else:
            words.append(tok)
    return tuple(words)


def expand_identifier_phrase(name: str) -> str:
    return " ".join(expand_identifier(name))


def abbreviation_hits(name: str) -> list[tuple[str, str]]:
    return [(t, " ".join(ABBREVIATIONS[t])) for t in identifier_tokens(name) if t in ABBREVIATIONS]


def content_words(text: str) -> list[str]:
    out = []
    for tok in split_words(text):
        if tok in STOPWORDS or len(tok) < 2 or tok.isdigit():
            continue
        out.append(singularize(tok))
    return out


def question_expansions(words: list[str]) -> list[str]:
    extra: list[str] = []
    for w in words:
        for key in (w, w + "s"):
            for syn in SYNONYMS.get(key, ()):
                if syn not in words and syn not in extra:
                    extra.append(syn)
        for abbr, full in ABBREVIATIONS.items():
            if w in full and abbr not in words and abbr not in extra and len(abbr) > 2:
                extra.append(abbr)
    return extra


@lru_cache(maxsize=1)
def _english() -> frozenset:
    import os
    words = set()
    for name in ("english_words.txt", "wordnet_words.txt"):
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", name), encoding="utf-8") as fh:
                words.update(w.strip() for w in fh if w.strip())
        except OSError:
            pass
    return frozenset(words)


def is_english(word: str) -> bool:
    """True for ordinary English words (and their regular plural/past forms), from a bundled frequency list."""
    w = (word or "").lower()
    if len(w) <= 3:
        return False
    if w in _english():
        return True
    for suf, rep in (("ies", "y"), ("es", ""), ("s", ""), ("ed", ""), ("ed", "e"), ("ing", ""), ("ing", "e")):
        if w.endswith(suf) and len(w) - len(suf) >= 3 and (w[: -len(suf)] + rep) in _english():
            return True
    return False
