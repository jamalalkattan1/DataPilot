"""Evidence-based table-purpose inference for databases whose names say little.

A table's purpose is scored against a vocabulary of common business concepts using several independent kinds of
evidence: the (abbreviation-expanded) column names, the values stored in the columns, how other tables refer to the
table (the names of the columns that point at it), which entities the table itself refers to, and its structure
(pairs of from/to dates, debit/credit columns, self references, ...). The table name is only a weak extra cue.

A purpose is reported as confident only when the evidence is strong, clearly ahead of the runner-up and comes from at
least two independent kinds of evidence. Otherwise it is reported as a hypothesis ("possibly ...") flagged uncertain,
or as unclear. The vocabulary is generic ERP / commerce terminology; nothing here depends on one particular database."""
from __future__ import annotations

import re
from collections import Counter

from core.rag import lexicon

ALT_ABBREVIATIONS: dict[str, tuple[str, ...]] = {
    "cst": ("cost",), "mth": ("method",), "cls": ("close",), "pr": ("priority",), "st": ("status", "start"),
    "sub": ("subscription",), "car": ("carrier",), "sp": ("supplier",), "em": ("email",), "ac": ("account",),
    "q": ("quantity",), "inv": ("inventory",), "ch": ("channel",), "ev": ("event",), "u": ("unit",), "fr": ("from",),
    "cap": ("capacity",), "mo": ("month",), "dr": ("debit",), "cr": ("credit",), "tch": ("touch",), "w": ("weight",),
    "mk": ("made",), "ar": ("receivable",), "bill": ("billing",), "fx": ("exchange",), "ln": ("line",), "ret": ("return",),
    "hist": ("history",), "rt": ("rate",), "cur": ("current",), "arc": ("archive",), "stat": ("status",), "pmt": ("payment",), "tot": ("total",),
}
ID_WORDS = {"identifier", "key", "reference", "code", "number", "id", "k", "c", "n", "x", "ref", "sequence"}
ENTITY_KEYS: dict[str, set] = {}

MAX_VALUE_CUE = 3.5
CONFIDENT_SCORE = 4.2
CONFIDENT_MARGIN = 1.6
HYPOTHESIS_SCORE = 2.0


def _c(label, kind, names=None, values=None, incoming=None, refs=None, key=(), **extra):
    return {"label": label, "kind": kind, "names": names or {}, "values": values or {}, "incoming": incoming or {},
            "refs": refs or {}, "key": set(key), "primary": key[0] if key else None, **extra}


CONCEPTS: dict[str, dict] = {
    "customer": _c("Customers", "entity",
                   names={"customer": 3, "client": 3, "segment": 1.6, "country": 0.7, "email": 1.4, "phone": 1.0, "address": 1.0,
                          "loyalty": 2, "tier": 1},
                   values={"consumer": 1.2, "smb": 1.2, "enterprise": 1.0, "retail": 0.6, "vip": 0.8},
                   incoming={"customer": 4, "client": 4}, key=("customer", "client")),
    "supplier": _c("Suppliers / vendors", "entity",
                   names={"supplier": 3, "vendor": 3, "rating": 1.5, "tax": 1.2, "country": 0.5},
                   incoming={"supplier": 4, "vendor": 4}, key=("supplier", "vendor")),
    "employee": _c("Employees", "entity",
                   names={"employee": 3, "hire": 3, "manager": 2.2, "salary": 2.5, "department": 1.8, "staff": 2, "job": 1.5},
                   incoming={"employee": 4, "manager": 2, "assigned": 1.5, "staff": 4}, key=("employee", "staff")),
    "org_unit": _c("Organizational units (departments)", "lookup",
                   names={"unit": 2, "division": 2.5, "team": 2, "department": 2, "parent": 2, "organizational": 2.5},
                   values={"operations": 1.0, "sales": 0.8, "finance": 1.0, "support": 0.8, "marketing": 0.8, "engineering": 1.0},
                   incoming={"unit": 4, "organizational": 4, "department": 3, "division": 4, "team": 3}, key=("unit", "organizational", "department")),
    "assignment_history": _c("Employee-to-unit assignment history", "log",
                             names={"from": 1.0, "history": 1.5, "current": 1.0}, refs={"employee": 1.0, "unit": 1.0, "organizational": 1.0},
                             key=("assignment",)),
    "sales_order": _c("Sales orders", "transaction",
                      names={"order": 3, "channel": 1.8, "delivered": 1.0, "shipped": 0.8, "cancelled": 0.8, "amount": 0.6, "total": 0.5,
                             "currency": 0.5, "region": 0.8, "warehouse": 0.8, "customer": 1.0},
                      values={"delivered": 1.8, "shipped": 1.2, "cancelled": 1.2, "processing": 1.0, "dlv": 1.5, "web": 0.6, "b2b": 0.8},
                      incoming={"order": 4}, refs={"customer": 1.0, "warehouse": 0.8}, key=("order", "sales")),
    "order_line": _c("Sales order line items", "transaction",
                     names={"line": 2.5, "quantity": 1.5, "unit": 1.5, "discount": 2.2, "price": 1.0, "amount": 0.5, "product": 1.5, "item": 1.5},
                     refs={"product": 1.5, "order": 1.0}, key=("line",)),
    "invoice": _c("Invoices", "transaction",
                  names={"invoice": 3, "due": 3, "tax": 2, "total": 1.2, "paid": 1.5, "overdue": 2, "amount": 0.6, "customer": 0.8,
                         "subscription": 1.0},
                  values={"paid": 2.2, "overdue": 2.0, "ovd": 2.0, "unpaid": 2.0, "void": 1.0},
                  incoming={"invoice": 4}, key=("invoice", "bill")),
    "payment": _c("Payments", "transaction",
                  names={"payment": 3, "method": 2.5, "settle": 3, "settlement": 3, "settled": 3, "currency": 0.5, "amount": 0.8},
                  values={"wire": 2.5, "ach": 2.5, "card": 1.5, "paypal": 2.0, "pp": 1.0, "settled": 2.0, "failed": 1.0, "fail": 1.0},
                  incoming={"payment": 4}, refs={"invoice": 1.5}, key=("payment", "receipt")),
    "adjustment": _c("Refunds, chargebacks and adjustments", "transaction",
                     names={"refund": 3, "chargeback": 3, "adjustment": 3, "reason": 2, "reversal": 2, "write": 1.0},
                     values={"rf": 2.5, "refund": 2.5, "cb": 2.5, "chargeback": 2.5, "rv": 1.5, "wo": 1.5, "dmg": 1.0, "cxl": 1.0, "qlt": 1.0, "wrg": 1.0},
                     incoming={"adjustment": 4, "refund": 4}, refs={"payment": 1.0, "invoice": 1.0}, key=("adjustment", "refund")),
    "fx_rates": _c("Currency exchange rates", "lookup",
                   names={"rate": 2, "currency": 2, "exchange": 3, "month": 0.8}, key=("rate", "exchange")),
    "product": _c("Products", "entity",
                  names={"product": 3, "item": 2, "sku": 3, "price": 1.8, "cost": 1.6, "category": 1.5, "brand": 1.5, "group": 1.0},
                  incoming={"product": 4, "item": 3}, key=("product", "item", "sku")),
    "category": _c("Category / group hierarchy", "lookup",
                   names={"category": 3, "group": 2.5, "parent": 2, "hierarchy": 3},
                   values={"electronics": 1.2, "kitchen": 1.0, "office": 0.8, "clothing": 1.0, "furniture": 1.0, "apparel": 1.0},
                   incoming={"category": 4, "group": 4}, key=("category", "group")),
    "warehouse": _c("Warehouses / storage locations", "lookup",
                    names={"warehouse": 3, "capacity": 2.2, "location": 1.2, "region": 0.8},
                    values={"warehouse": 2.0, "wh": 1.5, "dc": 1.5, "depot": 1.5},
                    incoming={"warehouse": 4.5, "location": 2}, key=("warehouse", "location")),
    "inventory_snapshot": _c("Inventory / stock level snapshots", "log",
                             names={"snapshot": 2.5, "count": 1.5, "quantity": 1.2, "stock": 2, "inventory": 2.5, "system": 0.8},
                             refs={"warehouse": 1.5, "product": 1.5}, key=("inventory", "stock")),
    "stock_movement": _c("Stock movements", "transaction",
                         names={"movement": 3, "quantity": 1.5, "transfer": 1.5, "stock": 1.5},
                         values={"out": 1.2, "in": 0.6, "ship": 1.2, "ret": 1.4, "return": 1.5, "transfer": 2.0, "receipt": 1.2},
                         refs={"warehouse": 1.5, "product": 1.5}, key=("movement",)),
    "shipment": _c("Shipments", "transaction",
                   names={"shipment": 3, "carrier": 2.5, "tracking": 3, "delivery": 0.8, "warehouse": 0.8},
                   values={"dhl": 1.0, "ups": 1.0, "fdx": 1.0, "fedex": 1.0, "arx": 1.0, "aramex": 1.0},
                   incoming={"shipment": 4}, refs={"order": 1.2, "warehouse": 1.0}, key=("shipment",)),
    "shipment_event": _c("Shipment tracking events", "log",
                         names={"event": 3, "tracking": 0.8, "location": 1.0, "timestamp": 1.0},
                         values={"dlv": 1.5, "delivered": 1.5, "pu": 1.2, "pickup": 1.5, "exc": 1.2, "exception": 1.5, "ofd": 1.5, "it": 0.5},
                         refs={"shipment": 2.0}, key=("event",)),
    "carrier": _c("Carriers / couriers", "lookup",
                  names={"carrier": 3, "service": 2, "courier": 2},
                  values={"dhl": 1.2, "ups": 1.2, "fedex": 1.2, "aramex": 1.2, "express": 0.8, "courier": 1.5, "usps": 1.2},
                  incoming={"carrier": 4}, key=("carrier", "courier")),
    "ticket": _c("Customer support tickets", "transaction",
                 names={"ticket": 3, "priority": 2.2, "assigned": 2, "resolved": 2, "channel": 1.0, "customer": 0.8, "order": 0.5, "subject": 1.5},
                 values={"urgent": 1.5, "high": 1.0, "low": 0.8, "resolved": 1.8, "closed": 1.0, "escalated": 1.5},
                 incoming={"ticket": 4}, refs={"customer": 1.0, "employee": 1.0}, key=("ticket",)),
    "ticket_message": _c("Support ticket messages", "log",
                         names={"message": 3, "text": 2, "sequence": 1.5, "timestamp": 0.8},
                         values={"thanks": 1.2, "hello": 1.2, "please": 1.2, "refund": 0.8, "request": 1.0, "resolved": 0.8},
                         refs={"ticket": 2.5}, key=("message",)),
    "subscription": _c("Subscriptions", "transaction",
                       names={"subscription": 3, "plan": 2.5, "cancelled": 2.5, "billing": 2, "start": 0.8, "end": 0.8},
                       values={"active": 0.8, "paused": 2.0, "cancelled": 1.5, "canc": 1.5},
                       incoming={"subscription": 4.5}, refs={"customer": 1.0, "plan": 1.5}, key=("subscription",)),
    "plan": _c("Subscription plans and price list", "lookup",
               names={"plan": 3, "price": 2, "currency": 0.8},
               values={"basic": 1.2, "professional": 1.5, "enterprise": 1.2, "pro": 0.8, "premium": 1.0},
               incoming={"plan": 4}, key=("plan",)),
    "purchase_order": _c("Purchase orders", "transaction",
                         names={"purchase": 3, "promised": 3, "received": 1.0, "supplier": 2.5, "warehouse": 1.0, "currency": 0.4},
                         values={"rcvd": 1.2, "open": 0.4, "closed": 0.4},
                         incoming={"purchase": 4}, refs={"supplier": 2.0, "warehouse": 1.0}, key=("purchase",)),
    "purchase_line": _c("Purchase order line items", "transaction",
                        names={"purchase": 2.5, "line": 2.5, "quantity": 1.5, "cost": 1.5, "received": 2.5},
                        refs={"purchase": 2.0, "product": 1.5}, key=("line",)),
    "campaign": _c("Marketing campaigns", "entity",
                   names={"campaign": 3, "budget": 2.5, "channel": 1.5, "start": 0.8, "end": 0.8},
                   values={"black friday": 1.0, "retarget": 1.2, "summer": 0.6, "spring": 0.6, "promo": 1.0, "launch": 0.8},
                   incoming={"campaign": 4}, key=("campaign",)),
    "attribution": _c("Order-to-campaign attribution", "log",
                      names={"campaign": 2.5, "touch": 3, "weight": 2, "attribution": 3},
                      refs={"campaign": 2.0}, key=("attribution",)),
    "journal": _c("General-ledger journal entries", "transaction",
                  names={"debit": 3, "credit": 3, "journal": 3, "period": 2, "ledger": 1.0, "account": 1.5},
                  values={"inv": 0.6, "pay": 0.6, "adj": 0.6}, refs={"account": 1.5}, key=("journal", "ledger")),
    "chart_of_accounts": _c("Chart of accounts", "lookup",
                            names={"account": 3, "type": 0.6, "name": 0.4},
                            values={"cash": 1.5, "revenue": 1.5, "receivable": 1.5, "expense": 1.0, "liability": 1.0, "equity": 1.0, "payable": 1.0},
                            incoming={"account": 4}, key=("account",)),
    "region": _c("Sales regions", "lookup",
                 names={"region": 3, "group": 0.8},
                 values={"na": 0.8, "eu": 0.8, "mena": 1.2, "apac": 1.2, "latam": 1.2, "emea": 1.2, "north america": 1.5, "europe": 1.0,
                         "asia pacific": 1.5, "latin america": 1.5, "middle east": 1.5},
                 incoming={"region": 4}, key=("region",)),
    "branch": _c("Branches and regions", "lookup",
                 names={"branch": 3, "office": 2, "parent": 1.2, "level": 1.0, "city": 0.8, "region": 1.0, "sort": 1.0},
                 values={"branch": 1.5, "region": 1.2, "office": 1.0},
                 incoming={"branch": 4.5, "office": 3}, key=("branch", "office")),
    "currency": _c("Currencies", "lookup",
                   names={"currency": 3, "decimals": 2, "symbol": 2, "iso": 2},
                   values={"usd": 1.5, "eur": 1.5, "gbp": 1.2, "jod": 1.5, "aed": 1.2, "sar": 1.2, "jpy": 1.2, "chf": 1.2, "dollar": 1.5, "euro": 1.5,
                           "dinar": 1.5, "dirham": 1.5, "pound": 1.2},
                   incoming={"currency": 4.5}, key=("currency",)),
    "staging": _c("Staging / temporary working data", "log",
                  names={"staging": 3, "temporary": 3, "load": 1.5, "raw": 2.5, "batch": 1.5, "import": 2, "rejected": 1.5},
                  values={"rejected": 1.0, "new": 0.4, "processed": 0.8}, key=("staging",)),
    "denormalized_orders": _c("Denormalised order history snapshot", "log",
                              names={"snapshot": 1.5, "legacy": 1.5, "order": 1.0}, key=("snapshot",)),
    "crossref": _c("Cross-system record mapping (identity resolution)", "bridge",
                   names={"map": 2, "match": 2, "cross": 2, "system": 1.0}, key=("map",)),
}
from core.packs import banking_concepts  # noqa: E402

CONCEPTS.update({k: dict(v, pack="banking") for k, v in banking_concepts.build(_c).items()})
for _name, _spec in CONCEPTS.items():
    ENTITY_KEYS[_name] = _spec["key"]
ALL_ENTITY_WORDS = {w for keys in ENTITY_KEYS.values() for w in keys} | {w for sp in CONCEPTS.values() for w in sp["incoming"]}
SHORT = {"employee": "Employee", "org_unit": "Organizational unit", "customer": "Customer", "product": "Product", "supplier": "Supplier",
         "warehouse": "Warehouse", "sales_order": "Order", "invoice": "Invoice", "payment": "Payment", "shipment": "Shipment",
         "ticket": "Ticket", "subscription": "Subscription", "plan": "Plan", "campaign": "Campaign", "region": "Region",
         "carrier": "Carrier", "chart_of_accounts": "Account", "category": "Category", "purchase_order": "Purchase order"}
WORD_TO_CONCEPT = {w: c for c, keys in ENTITY_KEYS.items() for w in keys}

_PERSON_RE = re.compile(r"^[A-Z][a-z]+ [A-Z][a-z]+$")
_ORG_RE = re.compile(r"\b(llc|ltd|inc|gmbh|sa|co|corp|group|systems|foods|textiles|packaging|chemicals|logistics|trading)\b", re.I)


def _abbr_match(word: str, cue: str) -> bool:
    if len(word) < 3 or len(cue) <= len(word) or word[0] != cue[0] or len(word) / len(cue) < 0.5:
        return False
    it = iter(cue)
    return all(ch in it for ch in word)


def column_words(name: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for tok in lexicon.identifier_tokens(name):
        cands = [(w, 1.0) for w in lexicon.ABBREVIATIONS.get(tok, (tok,))]
        cands += [(w, 0.75) for w in ALT_ABBREVIATIONS.get(tok, ())]
        cands += [(w, 0.5) for sense in lexicon.AMBIGUOUS_ABBREVIATIONS.get(tok, ()) for w in sense.split() if len(w) > 3]
        for w, f in cands:
            if w in ID_WORDS:
                continue
            out[w] = max(out.get(w, 0), f)
    return out


def _cue(table: dict, word: str, factor: float) -> float:
    if word in table:
        return table[word] * factor
    best = 0.0
    for cue, w in table.items():
        if " " not in cue and _abbr_match(word, cue):
            best = max(best, w * factor * 0.7)
    return best


def _value_tokens(p: dict) -> list[str]:
    vals = [v[0] if isinstance(v, (list, tuple)) else v for v in (p.get("top_values") or p.get("examples") or [])]
    toks = []
    for v in vals:
        s = str(v).strip().lower()
        if not s:
            continue
        toks.append(s)
        toks.extend(t for t in re.split(r"[^a-z0-9&]+", s) if t)
    return toks


STAGING_WORDS = {"stg", "stage", "staging", "tmp", "temp", "temporary", "wrk", "work", "bak", "backup"}


def build_facts(table: str, info: dict, profile: dict | None, columns_sem: dict, incoming_words: Counter, out_entities: Counter) -> dict:
    prof = (profile or {}).get("columns", {})
    words: dict[str, float] = {}
    col_words: list[dict] = []
    keyrefs: Counter = Counter()
    value_tokens: Counter = Counter()
    persons = orgs = text_cols = 0
    sens = set()
    dates = amounts = quantities = 0
    pairs = Counter()
    text_samples = []
    for c in info["columns"]:
        name = c["name"]
        cw = column_words(name)
        p = prof.get(name, {})
        is_ref_col = bool(set(lexicon.split_words(name)) & {"id", "k", "ref", "no", "num", "cd", "code", "key"}) \
            and not (name in (info.get("primary_key") or []) or p.get("uniqueness", 0) >= 0.99)
        col_words.append({} if is_ref_col else cw)
        sem = columns_sem.get(name, {})
        role = sem.get("role")
        keylike = bool(set(lexicon.split_words(name)) & {"id", "k", "ref", "no", "num", "cd", "code", "key"})
        for w, f in cw.items():
            words[w] = max(words.get(w, 0), f)
            if keylike and w in ALL_ENTITY_WORDS:
                keyrefs[w] += 1
        if role in ("date", "datetime") or p.get("value_kind") in ("date_text", "datetime_text", "date", "datetime"):
            dates += 1
        if p.get("value_kind") == "amount_text" or role == "monetary_amount":
            amounts += 1
        if role == "quantity":
            quantities += 1
        if p.get("sensitive"):
            sens.add(p["sensitive"])
        if p.get("value_kind") in ("text", None) and not p.get("sensitive"):
            vt = [t for t in _value_tokens(p)]
            for t in vt:
                value_tokens[t] += 1
            sample = [str(v[0] if isinstance(v, (list, tuple)) else v).strip() for v in (p.get("top_values") or p.get("examples") or [])]
            sample = [s for s in sample if s]
            if len(sample) >= 3:
                text_cols += 1
                persons += sum(bool(_PERSON_RE.match(s)) for s in sample) / len(sample) >= 0.6
                orgs += sum(bool(_ORG_RE.search(s)) for s in sample) / len(sample) >= 0.5
        low = name.lower()
        m = re.match(r"^([a-z])_(.+)$", low)
        if m:
            pairs[(m.group(1), m.group(2))] += 1
    prefix_groups: dict[str, set] = {}
    for (pre, rest), _n in pairs.items():
        prefix_groups.setdefault(pre, set()).add(rest)
    mapped = [pre for pre, rests in prefix_groups.items() if len(rests) >= 2]
    crossref = len(mapped) >= 2 and len(set.intersection(*[prefix_groups[m] for m in mapped])) >= 2
    return {"words": words, "col_words": col_words, "keyrefs": keyrefs, "values": value_tokens, "persons": persons, "orgs": orgs,
            "text_cols": text_cols, "sens": sens, "dates": dates, "amounts": amounts, "quantities": quantities,
            "name_tokens": set(lexicon.split_words(table)), "ncols": len(info["columns"]), "rows": info.get("row_count") or 0, "incoming": incoming_words, "out": out_entities,
            "crossref": crossref, "denorm": 0,
            "split_debit_credit": any("debit" in cw for cw in col_words) and any("credit" in cw for cw in col_words)
            and not any("debit" in cw and "credit" in cw for cw in col_words)}


def _structural(concept: str, f: dict, w: dict) -> tuple[float, str]:
    refs = set(f["keyrefs"]) | set(f["out"])
    has = lambda *ws: all(x in w for x in ws)  # noqa: E731
    n = f["ncols"]
    if concept == "customer":
        if (f["persons"] or f["orgs"]) and (f["sens"] or has("country") or has("segment") or has("address")):
            return 2.5, "named parties with contact/country/segment attributes"
    elif concept == "supplier":
        if f["orgs"] and (has("tax") or has("rating")):
            return 2.0, "organisation names with tax/rating attributes"
    elif concept == "employee":
        if f["persons"] and (has("manager") or has("department") or has("hire")):
            return 2.5, "person names with manager/department/hire attributes"
    elif concept == "org_unit":
        if "self" in refs or f["out"].get("org_unit") or has("parent"):
            return 2.0, "hierarchical (parent reference) and small"
    elif concept == "assignment_history":
        pairs = has("from") and has("to")
        if pairs and len(refs) >= 2:
            return 3.5, "from/to validity dates and references to two entities"
    elif concept == "sales_order":
        if "customer" in refs and f["dates"] >= 2 and f["amounts"] >= 1 and ("warehouse" in refs or has("channel")):
            return 2.5, "customer, amount, currency, status, warehouse/channel and two timestamps in one row"
    elif concept == "order_line":
        if has("line") and (has("quantity") or f["quantities"]) and f["dates"] == 0:
            return 3.0, "line number with quantity and unit amount, no date of its own"
    elif concept == "invoice":
        if has("due") and has("tax"):
            return 2.5, "due date with tax and total"
    elif concept == "payment":
        if f["values"].get("wire") or f["values"].get("ach") or has("method"):
            return 1.0, "payment-method style codes"
    elif concept == "adjustment":
        if "payment" in refs and "invoice" in refs and has("reason"):
            return 2.5, "references payments and invoices with a reason code"
    elif concept == "fx_rates":
        if has("currency") and has("rate") and f["dates"] >= 1 and n <= 6:
            return 3.5, "currency + rate + period and nothing else"
    elif concept == "product":
        if has("price") and has("cost"):
            return 2.5, "both a cost and a price column"
    elif concept == "category":
        if n <= 4 and f["rows"] and f["rows"] <= 200 and ("group" in f["incoming"] or "category" in f["incoming"]):
            return 1.5, "small lookup referred to as a group/category"
    elif concept == "warehouse":
        if has("capacity") and n <= 8:
            return 1.5, "small table with a capacity column"
    elif concept == "inventory_snapshot":
        if "warehouse" in refs and "product" in refs and f["quantities"] + sum(1 for x in ("count", "quantity") if x in w) >= 2 and f["dates"] >= 1:
            return 3.0, "stock levels (two quantity columns) per warehouse and product at a date"
    elif concept == "stock_movement":
        if "warehouse" in refs and "product" in refs and (has("movement") or f["values"].get("out") or f["values"].get("ret")):
            return 3.0, "signed quantities per warehouse and product with a movement-type code"
    elif concept == "shipment":
        if has("tracking") and (has("carrier") or f["values"].get("dhl") or f["values"].get("ups")):
            return 2.0, "tracking numbers and carrier codes"
    elif concept == "shipment_event":
        if "shipment" in refs and f["dates"] >= 1 and (has("event") or f["rows"] > 1000):
            return 3.0, "many timestamped events per shipment"
    elif concept == "ticket":
        if f["dates"] >= 2 and (has("priority") or has("assigned")):
            return 2.0, "opened/closed timestamps with priority/assignee"
    elif concept == "ticket_message":
        if "ticket" in refs and (has("text") or has("message")):
            return 3.0, "messages belonging to a ticket"
    elif concept == "subscription":
        if has("plan") and (has("cancelled") or has("billing")):
            return 2.5, "plan with cancellation date and billing cycle"
    elif concept == "plan":
        if has("plan") and has("price") and n <= 8:
            return 2.5, "small plan list with prices"
    elif concept == "purchase_order":
        if has("promised") and ("supplier" in refs or has("supplier")):
            return 2.5, "promised date and a supplier reference"
    elif concept == "purchase_line":
        if (has("line") or has("received")) and ("purchase" in refs or has("purchase")) and "product" in refs:
            return 3.0, "lines of a purchase order with received quantity"
    elif concept == "campaign":
        if has("budget") and f["dates"] >= 2:
            return 2.5, "budget with start and end dates"
    elif concept == "attribution":
        if "campaign" in refs and has("touch"):
            return 3.0, "campaign reference with a touch date and weight"
    elif concept == "journal":
        if has("debit") and has("credit") and f["split_debit_credit"]:
            return 4.0, "separate debit and credit amount columns"
    elif concept == "chart_of_accounts":
        if f["rows"] and f["rows"] <= 100 and "account" in f["incoming"]:
            return 1.5, "small list referred to as an account"
        if f["rows"] > 1500:
            return -4.0, "too many rows for a chart of accounts"
    elif concept == "staging":
        if f["name_tokens"] & STAGING_WORDS:
            return 3.5, "staging / temporary naming convention"
    elif concept == "region":
        if f["rows"] and f["rows"] <= 30 and "region" in f["incoming"]:
            return 1.0, "small list referred to as a region"
    elif concept == "billing_account":
        if has("balance") and "customer" in refs and (has("currency") or has("ledger") or has("available")):
            return 3.0, "balances in a currency per customer account"
        if has("account") and (has("open") or has("close")) and f["dates"] >= 2 and ("customer" in refs or f["amounts"] or has("credit")):
            return 2.0, "account type with opened/closed dates"
    elif concept == "denormalized_orders":
        if f["text_cols"] >= 4 and f["amounts"] >= 1 and not (f["keyrefs"] or f["out"]) and has("customer") and has("product"):
            return 5.5, "customer and product names repeated on each order row with no keys"
    elif concept == "crossref":
        if f["crossref"]:
            return 4.0, "two parallel (system, id) column groups"
    return 0.0, ""


def score_concepts(table: str, f: dict, active: frozenset = frozenset()) -> dict[str, dict]:
    name_words = {w: 1.0 for w in column_words(table)}
    results = {}
    w_all = f["words"]
    for cname, spec in CONCEPTS.items():
        if spec.get("pack") and spec["pack"] not in active:
            continue
        detail: dict[str, float] = {}
        notes = []
        total_names = 0.0
        for cw in f["col_words"]:
            best = max([_cue(spec["names"], w, fac) for w, fac in cw.items() if w not in name_words] or [0])
            total_names += best
        if total_names:
            detail["columns"] = min(total_names, 6.0)
        vals = 0.0
        for tok, n in f["values"].items():
            if tok in spec["values"]:
                vals += spec["values"][tok]
        if vals:
            detail["values"] = min(vals, MAX_VALUE_CUE)
        inc = sum(spec["incoming"].get(w, 0) * (1 + 0.25 * min(4, n - 1)) for w, n in f["incoming"].items() if w not in name_words)
        if inc:
            detail["referenced-as"] = min(inc, 6.0)
        out = sum(spec["refs"].get(w, 0) for w in set(f["keyrefs"]) | set(f["out"]))
        if out:
            detail["references"] = min(out, 4.0)
        s_val, s_note = _structural(cname, f, w_all)
        if s_val > 0 and spec["refs"] and spec["kind"] == "log" and not out:
            s_val, s_note = round(s_val / 2, 2), s_note + " (but none of the entities this pattern relates are referenced)"
        if s_val:
            detail["structure"] = s_val
            notes.append(s_note)
        name_cue = max([_cue(spec["names"], w, 1.0) for w in name_words] or [0]) * 0.45
        if name_cue:
            detail["table name (weak)"] = round(name_cue, 2)
        results[cname] = {"score": round(sum(detail.values()), 2), "detail": detail, "notes": notes}
    return results


def _incoming_words(schema, relationships) -> dict[str, Counter]:
    out: dict[str, Counter] = {t: Counter() for t in schema.tables}
    seen = set()
    for r in relationships or []:
        key = (r["child_table"], r["child_column"], r["parent_table"])
        if key in seen or r["parent_table"] not in out or (r.get("confidence", 1) < 0.5 and r.get("kind") != "verified"):
            continue
        seen.add(key)
        for w in column_words(r["child_column"]):
            if w in ALL_ENTITY_WORDS:
                out[r["parent_table"]][w] += 1
        if r["child_table"] == r["parent_table"]:
            out[r["parent_table"]]["parent"] += 1
    return out


def classify(schema, profiles: dict, columns_sem: dict, relationships: list | None = None, targets: list | None = None,
             industry: str | None = None) -> dict[str, dict]:
    active = frozenset({industry}) if industry else frozenset()
    incoming = _incoming_words(schema, relationships)
    self_ref = {r["child_table"] for r in (relationships or []) if r["child_table"] == r["parent_table"]}
    out_ent: dict[str, Counter] = {t: Counter() for t in schema.tables}
    facts = {t: build_facts(t, info, profiles.get(t), columns_sem.get(t, {}), incoming[t], out_ent[t])
             for t, info in schema.tables.items() if info.get("kind") == "table"}
    for t in self_ref & set(facts):
        facts[t]["out"]["self"] += 1
        facts[t]["words"]["parent"] = 1.0

    def run():
        res = {t: score_concepts(t, f, active) for t, f in facts.items()}
        return res

    first = run()
    top1 = {}
    for t, sc in first.items():
        ranked = sorted(sc.items(), key=lambda kv: -kv[1]["score"])
        if ranked and ranked[0][1]["score"] - ranked[0][1]["detail"].get("table name (weak)", 0) >= CONFIDENT_SCORE:
            top1[t] = ranked[0][0]
    for r in relationships or []:
        c, p = r["child_table"], r["parent_table"]
        if c in facts and p in top1 and c != p and (r.get("confidence", 1) >= 0.5 or r.get("kind") == "verified"):
            facts[c]["out"][_entity_word(top1[p])] += 1
    second = run()
    result = {}
    for t in (targets or list(facts)):
        if t not in second:
            continue
        ranked = sorted(second[t].items(), key=lambda kv: -kv[1]["score"])
        (c1, s1), (c2, s2) = ranked[0], ranked[1]
        cats = {k for k, v in s1["detail"].items() if v >= 0.8 and not k.startswith("table name")}
        result[t] = {"concept": c1, "score": s1["score"], "evidence_score": round(s1["score"] - s1["detail"].get("table name (weak)", 0), 2),
                      "runner_up": c2, "runner_up_score": s2["score"], "categories": sorted(cats),
                     "detail": s1["detail"], "notes": s1["notes"], "ranked": [(c, round(v["score"], 2)) for c, v in ranked[:3]]}
    return result


def _entity_word(concept: str) -> str:
    return CONCEPTS[concept]["primary"] or concept


def _lower(label: str) -> str:
    return label[0].lower() + label[1:] if label[:2] != label[:2].upper() else label


def interpret(c: dict) -> dict:
    """Turns a scored classification into a labelled, calibrated table meaning."""
    spec = CONCEPTS[c["concept"]]
    margin = c["score"] - c["runner_up_score"]
    independent = len(c["categories"])
    ev = [f"{k}: {round(v, 1)}" for k, v in sorted(c["detail"].items(), key=lambda kv: -kv[1])[:5]] + c["notes"]
    alt = CONCEPTS[c["runner_up"]]["label"]
    if c["evidence_score"] >= CONFIDENT_SCORE and margin >= CONFIDENT_MARGIN and independent >= 2:
        conf = round(min(0.8, 0.5 + 0.02 * margin + 0.03 * (independent - 2) + 0.01 * min(c["score"] - CONFIDENT_SCORE, 4)), 2)
        return {"meaning": _lower(spec["label"]), "kind": spec["kind"], "confidence": conf, "uncertain": False, "evidence": ev,
                "description": f"{spec['label']} - inferred from {', '.join(c['categories'])}; not a documented fact."}
    if c["evidence_score"] >= HYPOTHESIS_SCORE and independent >= 1:
        conf = round(min(0.45, 0.2 + 0.05 * c["evidence_score"]), 2)
        why = "close to " + alt.lower() if margin < CONFIDENT_MARGIN else "only one kind of evidence" if independent < 2 else "weak evidence"
        return {"meaning": f"possibly {_lower(spec['label'])} (unconfirmed)", "kind": spec["kind"], "confidence": conf,
                "uncertain": True, "evidence": ev, "description": f"Hypothesis only: may hold {_lower(spec['label'])}; {why}."}
    return {}
