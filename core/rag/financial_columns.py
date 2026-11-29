"""Conservative typing of financial fields (balances, amounts, dates, currency, debit/credit, rates).

A field type is stated with confidence only when independent signals agree (an unambiguous name word AND a compatible
value profile, or a full-word qualifier). A name that depends on an ambiguous abbreviation, or a qualifier that is
absent (a balance with no ledger/available marker, a date with no transaction/posting/value marker), is reported as
an unresolved interpretation with the alternatives and a requirement for human approval - never as a trusted fact."""
from __future__ import annotations

from core.rag import lexicon

BALANCE_QUAL = {"ledger": "ledger", "book": "ledger", "available": "available", "pending": "pending", "cleared": "cleared",
                "current": "current", "outstanding": "outstanding", "reserved": "reserved", "hold": "reserved",
                "overdraft": "overdraft", "principal": "principal", "due": "outstanding", "owed": "outstanding", "unpaid": "outstanding"}
DATE_QUAL = {"transaction": "transaction", "posting": "posting", "post": "posting", "value": "value", "valuation": "value",
             "settlement": "settlement", "settle": "settlement", "accounting": "accounting", "booking": "booking", "created": "created",
             "maturity": "maturity", "opened": "created", "open": "created", "opening": "created", "closed": "closing",
             "registration": "created", "registered": "created", "onboarding": "created", "onboarded": "created", "onboard": "created",
             "enrolment": "created", "enrollment": "created", "enrolled": "created", "signup": "created", "joined": "created", "creation": "created", "create": "created", "due": "due", "paid": "payment",
             "disbursed": "disbursement", "effective": "effective", "expiry": "expiry", "processing": "processing", "booked": "booking", "issued": "issue", "issue": "issue", "sold": "sale", "trade": "transaction", "traded": "transaction", "payment": "transaction"}
ISO_CCY = {"usd", "eur", "gbp", "jpy", "chf", "cny", "aud", "cad", "inr", "aed", "sar", "jod", "egp", "try", "sek", "nok", "dkk", "pln", "mxn", "brl", "zar", "hkd", "sgd"}
FLOW_VALUES = {"pay", "recv", "rcv", "receive", "received", "paid", "in", "out", "inflow", "outflow"}
FLOW_NAME_WORDS = {"direction", "dir", "side", "flow"}
DC_VALUES = {"d", "c", "dr", "cr", "debit", "credit", "+", "-", "1", "2", "deb", "cre"}
MONEY_SYNONYMS = {"charge", "total", "value", "cost", "price", "premium", "notional", "payout", "salary", "revenue", "payment", "claimed", "fee", "tax", "discount", "sanctioned"}
DC_NAME = __import__("re").compile(r"(^|_)(dc|drcr|crdr|dr_cr|cr_dr|debitcredit|creditdebit)(_|$)")
RATE_WORDS = {"rate", "percent", "ratio"}
NON_MONEY = {"count", "number", "quantity", "qty", "percentage", "score", "days", "day", "age", "identifier", "id", "sequence", "year", "month",
             "hour", "minute", "second", "duration", "weight", "length", "size", "volume", "flag", "code", "level", "rank", "version"}


def _tokens(name: str, expand=None) -> tuple[set, list]:
    resolved, ambiguous = set(), []
    for tok in lexicon.identifier_tokens(name):
        if tok in lexicon.AMBIGUOUS_ABBREVIATIONS and tok not in ("no", "id"):
            ambiguous.append(tok)
        elif tok in lexicon.ABBREVIATIONS:
            resolved.update(lexicon.ABBREVIATIONS[tok])
        else:
            word = expand(tok) if expand else None
            resolved.update(word.split() if word else (tok,))
    return resolved, ambiguous


def _sense_words(tokens: list[str]) -> set:
    return {w for t in tokens for sense in lexicon.AMBIGUOUS_ABBREVIATIONS.get(t, ()) for w in sense.split()}


def _vals(prof: dict) -> list[str]:
    return [str((v[0] if isinstance(v, (list, tuple)) else v)).strip().lower() for v in (prof.get("top_values") or [])]


def _yyyymmdd(prof: dict) -> bool:
    lo, hi = prof.get("min"), prof.get("max")
    try:
        lo, hi = float(lo), float(hi)
    except (TypeError, ValueError):
        return False
    return 19000101 <= lo <= hi <= 21001231 and (prof.get("avg") is None or 19000101 <= float(prof["avg"]) <= 21001231)


def _qualifier_words(name: str, resolved: set) -> set:
    """Abbreviated date/balance qualifiers (pst -> posting, onb -> onboarding): a name token that orthographically abbreviates
    qualifier words which all map to the same business meaning."""
    from core.rag import abbrev
    out = set()
    for tok in lexicon.identifier_tokens(name):
        if len(tok) < 3 or tok in lexicon.ABBREVIATIONS or lexicon.is_english(tok) or tok in DATE_QUAL or tok in BALANCE_QUAL or not tok.isalpha():
            continue
        for table in (DATE_QUAL, BALANCE_QUAL):
            hits = [q for q in table if len(q) > len(tok) and abbrev.ortho(tok, q) >= 0.6]
            meanings = {table[q] for q in hits}
            if len(meanings) == 1:
                out.add(hits[0])
    return out


def _result(ftype, state, evidence, alts=None, approval=False):
    return {"fin_type": ftype, "fin_state": state, "fin_evidence": evidence, "fin_alternatives": alts or [], "fin_requires_approval": approval}


IDENTIFIER_HEADS = {"id", "key", "ref", "fk", "uuid", "guid", "idx"}


def infer(name: str, prof: dict | None = None, expand=None) -> dict | None:
    res = _infer(name, prof, expand)
    inferred = _qualifier_words(name, set())
    if res and inferred and res["fin_state"] == "high" and any(q in res["fin_type"] or DATE_QUAL.get(q, BALANCE_QUAL.get(q, "")) in res["fin_type"]
                                                                for q in inferred):
        res["fin_state"] = "medium"
        res["fin_evidence"] = res["fin_evidence"] + [f"qualifier read from an abbreviation: {', '.join(sorted(inferred))}"]
    return res


def _infer(name: str, prof: dict | None = None, expand=None) -> dict | None:
    """`expand(token)` may supply a context-resolved expansion for tokens the core lexicon does not know (or None)."""
    prof = prof or {}
    resolved, amb = _tokens(name, expand)
    senses = _sense_words(amb)
    kind, family = prof.get("value_kind"), prof.get("family") or ""
    numeric = kind in ("numeric", "amount_text") or family in ("numeric", "int")
    is_date = kind in ("date", "datetime", "date_text", "datetime_text") or family in ("date", "datetime")
    if numeric and prof.get("all_integers", kind == "numeric") and _yyyymmdd(prof):
        is_date, numeric = True, False
    resolved |= _qualifier_words(name, resolved)
    vals = _vals(prof)

    if is_date or resolved & {"date", "timestamp", "time"}:
        quals = {DATE_QUAL[w] for w in resolved if w in DATE_QUAL}
        if len(quals) == 1 and not amb:
            return _result(f"{next(iter(quals))}_date", "high", ["date-typed values", f"unambiguous qualifier in name: {sorted(quals)[0]}"])
        if len(quals) == 1:
            return _result(f"{next(iter(quals))}_date", "medium", ["date-typed values", "qualifier found; other name part ambiguous"])
        alts = sorted({DATE_QUAL[w] for w in senses if w in DATE_QUAL})
        if alts and is_date:
            return _result("date (kind unresolved)", "low", [f"qualifier abbreviation ambiguous: {', '.join(amb)}"], [f"{a}_date" for a in alts], True)
        # the name already says which event the date records in plain English (ord_dt -> "order date", start_dt): the general
        # description stands; replacing it with banking date kinds would hide the stated event (2026-11-20, fresh database)
        if is_date and not amb and any(len(w) >= 4 and w not in {"date", "timestamp", "time", "datetime"} and lexicon.is_english(w)
                                       for w in resolved):
            return None
        if is_date:
            return _result("date (kind unresolved)", "low", ["date-typed values; nothing says which business event it records"],
                           ["transaction_date", "posting_date", "value_date", "created_date"], True)
        return None

    words = lexicon.split_words(name)
    if words and words[-1] in IDENTIFIER_HEADS and len(words) > 1:
        # The head word decides: rev_of_txn_id is an identifier of a transaction, not a revenue amount (the money word is a modifier).
        return None
    if vals and 1 < len(vals) <= 3 and set(vals) <= FLOW_VALUES and set(lexicon.split_words(name)) & FLOW_NAME_WORDS:
        return _result("debit_credit_indicator", "medium", ["two/three distinct values marking money paid vs received",
                                                            "the name says direction / side"])
    if vals and 1 < len(vals) <= 3 and set(vals) <= DC_VALUES and (resolved & {"debit", "credit"} or senses & {"credit", "debit", "direct"} or "dr" in amb or "cr" in amb
                                                                    or DC_NAME.search(name.lower())):
        return _result("debit_credit_indicator", "medium", ["two/three distinct values that look like debit/credit markers",
                                                             "name suggests debit/credit"], ["sign convention not established"], True)

    three_letter = bool(vals) and len(vals) <= 40 and all(len(v) == 3 and v.isalpha() for v in vals)
    if three_letter and any(len(t) >= 3 and "currency".startswith(t) for t in lexicon.identifier_tokens(name)):
        return _result("currency_code", "high", ["values are 3-letter codes", "name token is a prefix of 'currency'"])
    if "currency" in resolved and not resolved & {"rate", "exchange"}:
        return _result("currency_code", "high" if (vals and all(len(v) == 3 for v in vals)) else "medium", ["name says currency"])
    if ("cur" in amb or "ccy" in amb) and not ("balance" in resolved or "bal" in resolved or "bl" in amb):
        if vals and len(vals) <= 40 and all(len(v) == 3 and v.isalpha() for v in vals):
            return _result("currency_code", "high", ["values are 3-letter codes", "name token abbreviates currency"])
        return _result("currency_code", "low", ["ambiguous abbreviation"], ["current", "currency"], True)

    balance_like = "balance" in resolved or "bl" in amb or "bal" in resolved
    if balance_like and (numeric or not prof):
        quals = {BALANCE_QUAL[w] for w in resolved if w in BALANCE_QUAL}
        if len(quals) == 1 and "balance" in resolved:
            return _result(f"{next(iter(quals))}_balance", "high", ["full-word qualifier on a balance"])
        alts = sorted({BALANCE_QUAL[w] for w in senses if w in BALANCE_QUAL})
        if len(quals) == 1 and not alts:
            return _result(f"{next(iter(quals))}_balance", "medium", ["qualifier found; balance word abbreviated"])
        if not quals and len(alts) == 1:
            return _result(f"{alts[0]}_balance", "medium", [f"the qualifier abbreviation has one reading only ({alts[0]})"])
        return _result("balance (type unresolved)", "low", ["a balance with no unambiguous ledger/available/pending marker"],
                       [f"{a}_balance" for a in (alts or ["ledger", "available", "current"])], True)

    if numeric and (resolved & {"amount"} or "am" in amb):
        if "amount" in resolved:
            q = resolved & {"outstanding", "principal", "interest", "fee", "tax", "total", "net", "gross"}
            if "outstanding" in q:
                return _result("outstanding_balance", "high" if prof else "medium", ["name says outstanding amount: the unpaid balance", "numeric values"])
            return _result("monetary_amount" if not q else f"{sorted(q)[0]}_amount", "high" if prof else "medium",
                           ["name says amount", "numeric values"])
        return _result("monetary_amount (unresolved)", "low", ["amount abbreviation is ambiguous"], ["amount", "account manager"], True)

    if numeric and not (resolved & (MONEY_SYNONYMS | RATE_WORDS | {"amount"} | NON_MONEY)) and not amb:
        from core.rag import abbrev
        guesses = {w for tok in lexicon.identifier_tokens(name) if len(tok) >= 3 and tok.isalpha() and tok not in lexicon.ABBREVIATIONS
                   and not lexicon.is_english(tok) for w in MONEY_SYNONYMS | {"amount"} if abbrev.ortho(tok, w) >= 0.7}
        if len(guesses) == 1:
            return _result("monetary_amount", "medium", [f"numeric values and an abbreviation of the money word '{next(iter(guesses))}'",
                                                         "currency not established by this column alone"])
    if numeric and (resolved & MONEY_SYNONYMS) and not (resolved & RATE_WORDS) and not amb:
        word = sorted(resolved & MONEY_SYNONYMS)[0]
        return _result("monetary_amount", "medium", [f"numeric values and the money word '{word}' in the name", "currency not established by this column alone"])

    toks = set(lexicon.split_words(name))
    if numeric and "exchange" in resolved and not resolved & {"amount"} and (toks & ISO_CCY or toks & {"to", "conv", "conversion"}):
        return _result("exchange_rate", "medium", ["name says foreign exchange into a currency", "numeric values"])
    if numeric and (resolved & {"percent"}) and not resolved & {"interest", "exchange", "tax"}:
        return _result("percentage", "medium", ["name says percent", "numeric values"])
    if numeric and (resolved & RATE_WORDS):
        q = resolved & {"interest", "exchange", "fee", "tax", "discount"}
        return _result(f"{sorted(q)[0]}_rate" if q else "rate", "high" if q else "medium", ["name says rate/ratio"])
    return None
