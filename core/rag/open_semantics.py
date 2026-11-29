"""Open-vocabulary table description: meaning from several independent kinds of evidence instead of a closed concept list.

Evidence kinds for an interpretation (each counted once): (1) the table's own words, when every word is a real word or a
resolvable abbreviation; (2) a pack glossary entry for a content word (universal glossary first, then the detected industry pack);
(3) a structural role (lookup / entity / event / bridge / snapshot / log / staging) consistent with the glossary kind;
(4) column vocabulary that matches the noun or its related concepts. Ambiguous abbreviations are resolved only from sibling
column words, otherwise no interpretation is produced. The result is a labelled hypothesis with its evidence, never a fact."""
from __future__ import annotations

from core import packs
from core.rag import lexicon

SUFFIX_WORDS = {"master", "mst", "mstr", "table", "tbl", "dir", "directory", "registry", "reg", "book", "file", "data", "list", "ref", "dim",
                "t", "tb", "tab", "vw", "view", "rpt", "fct", "fact", "v"}
GLUE = {"of", "by", "per", "and", "for", "with", "to", "in", "the"}
STAGING_TOKENS = {"tmp", "temp", "temporary", "stg", "staging", "scratch", "wrk", "wrk01", "backup", "bak"}
ROLE_KINDS = {
    "lookup": {"reference", "config", "entity", "link"}, "entity": {"entity", "reference", "config"},
    "transaction": {"document", "log", "schedule", "entity"}, "bridge": {"link", "schedule", "document"},
    "log": {"log", "document", "staging"}, "snapshot": {"snapshot", "schedule"}, "staging": {"staging", "log"},
}
ROLE_WORDS = {"lookup": "reference list", "entity": "master records", "transaction": "transaction records", "bridge": "link / association records",
              "log": "event log", "snapshot": "periodic snapshot", "staging": "staging / temporary working data"}


def _wordlike(tok: str) -> bool:
    return len(tok) >= 4 and any(v in tok for v in "aeiou") and not tok.isdigit()


def column_words(info: dict) -> set:
    out = set()
    for c in info["columns"]:
        out.update(lexicon.expand_identifier(c["name"]))
        out.update(lexicon.identifier_tokens(c["name"]))
    return out


def structural_role(table: str, info: dict, profile: dict | None, columns_sem: dict, referenced_by: int, tokens: set,
                    inferred_refs: int = 0) -> tuple[str, list]:
    cols = info["columns"]
    roles = [c.get("role") for c in columns_sem.values()]
    n_fk = max(len(info.get("foreign_keys", [])), sum(1 for r in roles if r == "foreign_key"), inferred_refs)
    rows = (profile or {}).get("row_count") or info.get("row_count")
    has_time = any(r in ("date", "datetime") for r in roles)
    measures = sum(1 for r in roles if r in ("monetary_amount", "quantity", "measure", "percentage", "count"))
    if tokens & STAGING_TOKENS:
        return "staging", ["name marks it as temporary/staging data"]
    if n_fk >= 2 and len(cols) <= n_fk + 2:
        return "bridge", [f"{n_fk} key columns and almost nothing else"]
    if tokens & {"snapshot", "daily", "monthly", "summary", "position", "rollup"} and measures >= 1:
        return "snapshot", ["name and measure columns indicate periodic aggregates"]
    if tokens & {"log", "history", "audit", "event", "ping", "trail"} and has_time:
        return "log", ["timestamp columns with an event/log name"]
    if rows is not None and rows <= 200 and len(cols) <= 6 and (referenced_by or n_fk == 0):
        return "lookup", [f"small table ({rows} rows) with few columns" + (", referenced by other tables" if referenced_by else "")]
    if referenced_by and (n_fk <= 2 or referenced_by >= 2) and not (tokens & {"transaction", "txn", "trx", "history", "hist", "event", "log"}):
        return "entity", [f"referenced by {referenced_by} other table(s)"]
    if has_time and (n_fk >= 1 or measures >= 1):
        return "transaction", ["date columns together with keys/measures"]
    if has_time and rows and rows > 1000 and measures == 0:
        return "log", ["many rows with timestamps and no measures"]
    return "entity", ["descriptive attributes" + (f", referenced by {referenced_by} table(s)" if referenced_by else "")]


def resolve_sense(token: str, col_words: set, industry: str | None) -> tuple[str | None, list]:
    senses = list(lexicon.AMBIGUOUS_ABBREVIATIONS.get(token, ()))
    extra = [w for w in lexicon.ABBREVIATIONS.get(token, ()) if w not in senses]
    best = []
    for s in senses + extra:
        score = 0
        hits = []
        for w in s.split():
            hit = packs.lookup(w, industry)
            if not hit:
                continue
            ctx = set(hit[0].related) | set(hit[0].gloss.split())
            matched = (ctx & col_words) - {token, "the", "a", "of", "and", "or", "to", "in"}
            score += len(matched)
            hits += sorted(matched)
        best.append((score, s, hits))
    best.sort(reverse=True)
    if best and best[0][0] >= 1 and (len(best) == 1 or best[0][0] - best[1][0] >= 1):
        return best[0][1], [f"'{token}' read as '{best[0][1]}' because sibling columns mention {', '.join(best[0][2][:3])}"]
    return None, []


def describe(table: str, info: dict, profile: dict | None, columns_sem: dict, referenced_by: int, industry: str | None = None,
             resolver=None) -> dict | None:
    if resolver is not None:
        return _describe_resolved(table, info, profile, columns_sem, referenced_by, resolver)
    toks = [t for t in lexicon.identifier_tokens(table) if t not in GLUE]
    if not toks:
        return None
    tokset = set(toks) | set(__import__("re").split(r"[^a-z0-9]+", table.lower()))
    cw = column_words(info)
    words, evidence, hits = [], [], []
    for t in toks:
        if t in SUFFIX_WORDS and len(toks) > 1:
            continue
        if t in STAGING_TOKENS:
            continue
        sing = lexicon.singularize(t)
        g = packs.lookup(sing, industry) or packs.lookup(t, industry)
        if g:
            words.append(sing if packs.lookup(sing, industry) else t)
            continue
        if t in lexicon.AMBIGUOUS_ABBREVIATIONS and t not in lexicon.ABBREVIATIONS:
            sense, ev = resolve_sense(t, cw, industry)
            if not sense:
                return None
            words.append(sense)
            evidence += ev
        elif t in lexicon.AMBIGUOUS_ABBREVIATIONS:
            sense, ev = resolve_sense(t, cw, industry)
            if not sense:
                return None
            words.append(sense)
            evidence += ev
        elif t in lexicon.ABBREVIATIONS:
            words.extend(lexicon.ABBREVIATIONS[t])
        elif _wordlike(sing) or _wordlike(t):
            words.append(sing)
        else:
            return None
    role, role_ev = structural_role(table, info, profile, columns_sem, referenced_by, tokset)
    if not words:
        if role != "staging":
            return None
        words = ["working"]
    phrase = " ".join(words)
    support = 1
    evidence.append(f"table name words: '{phrase}'")
    term = None
    for w in reversed(words):
        got = packs.lookup(w, industry)
        if got:
            term, pack_key = got
            break
    content_terms = [w for w in words if packs.lookup(w, industry)]
    kinds_ok = ROLE_KINDS.get(role, set())
    if term:
        support += 1
        evidence.append(f"glossary ({pack_key}): '{term.word}' = {term.gloss}")
        if term.kind in kinds_ok or (role == "staging" and term.kind == "staging"):
            support += 1
            evidence.append(f"structure ({role}) is consistent with a '{term.kind}' concept: " + "; ".join(role_ev))
        vocab = {term.word} | set(term.related) | set(lexicon.singularize(x) for x in term.related)
        matched = sorted((vocab & cw) - {term.word} | ({term.word} & cw if len(words) > 1 else set()))
        if matched:
            support += 1
            evidence.append("column vocabulary agrees: " + ", ".join(matched[:4]))
    else:
        head = words[-1]
        own = sorted({head} & cw)
        if any(head in c["name"].lower() for c in info["columns"]):
            support += 1
            evidence.append(f"column names also use '{head}'")
        evidence.append("no glossary entry for the table's noun")
        if role in ("staging",):
            support += 1
    conf = round(min(0.78, 0.25 + 0.14 * support), 2)
    if len(words) > 1 and not term:
        conf = min(conf, 0.42)
    label_core = f"{phrase} — {term.gloss}" if term else f"{phrase} records"
    label = f"{label_core} ({ROLE_WORDS[role]})"
    return {"label": label, "phrase": phrase, "role": role, "confidence": conf, "support": support, "evidence": evidence,
            "glossary_kind": term.kind if term else None, "content_terms": content_terms, "term_context": {w: ({w} | set(packs.lookup(w, industry)[0].related) | set(packs.lookup(w, industry)[0].gloss.split())) for w in content_terms}, "related": list(term.related) if term else [], "gloss": term.gloss if term else ""}


QUALIFIER_WORDS = {"daily", "monthly", "weekly", "yearly", "annual", "quarterly", "hourly", "history", "historical", "archive", "archived",
                   "current", "old", "new", "temporary", "working", "staging", "summary", "detail", "header", "inbound", "outbound", "raw", "copy"}
STRUCTURAL_SUFFIXES = {"master", "table", "reference", "directory", "register", "header", "detail", "cross reference", "lookup"}
TYPE_HEADS = {"code", "type", "category", "status", "class"}
SKIP_PIECES = (SUFFIX_WORDS | {"mast", "xref", "lkp", "reg", "dir"}) - {"book"}


def _business_form(w: str, industry: str | None) -> str:
    """A name word with no glossary entry whose derived form is a business term ('settle' -> 'settlement')."""
    from core.rag import abbrev
    if len(w) < 4 or packs.lookup(w, industry) or w in QUALIFIER_WORDS:
        return w
    own = packs.general_lookup(w)
    if own and set(own.related) & AGENT_HYPERNYMS:
        return w  # an agent noun ('payer', 'sender') names the actor, not the act ('payment')
    if w.endswith(("er", "or")) and lexicon.is_english(w):
        return w  # same for agent nouns missing from the dictionary ('adjuster')
    forms = [v for v in abbrev._by_initial().get(w[0], []) if v.startswith(w[:3]) and len(v) > len(w) and " " not in v
             and v.endswith(_ACTION_NOUN) and abbrev._same_stem(w, v) and packs.lookup(v, industry)]
    if not forms:
        return w
    forms.sort(key=lambda v: (next(i for i, suf in enumerate(_ACTION_NOUN) if v.endswith(suf)), len(v)))
    return forms[0]


_ACTION_NOUN = ("ment", "ation", "ion", "ance", "ence", "al", "ing")
AGENT_HYPERNYMS = {"person", "organism", "organization", "organisation", "causal_agent", "agent", "worker", "individual"}


def _describe_resolved(table, info, profile, columns_sem, referenced_by, resolver) -> dict | None:
    from core.rag import abbrev
    industry = resolver.industry
    toks = [t for t in resolver.table_tokens(table) if t not in GLUE]
    if not toks:
        return None
    tokset = set(toks) | set(lexicon.identifier_tokens(table)) | set(lexicon.split_words(table))
    for t in list(tokset):
        if t in abbrev.SUFFIX_PIECES:
            tokset.update(abbrev.SUFFIX_PIECES[t].split())
    cw = column_words(info) | resolver._words_of(table)
    words, evidence, confs = [], [], []
    role, role_ev = structural_role(table, info, profile, columns_sem, referenced_by, tokset, resolver.out_refs.get(table, 0))
    content = [t for t in toks if t not in STAGING_TOKENS and not (t in SKIP_PIECES and len(toks) > 1)]
    if len(content) > 1 and abbrev.SUFFIX_PIECES.get(content[-1]) in STRUCTURAL_SUFFIXES:
        content = content[:-1]
    dropped, used_weak, expanded = [], [], []
    for i, t in enumerate(content):
        is_head = i == len(content) - 1
        sing = lexicon.singularize(t)
        if (packs.lookup(sing, industry) and len(sing) >= 4) or (len(sing) >= 3 and packs.lookup(sing, industry) and sing not in abbrev.listed()):
            words.append(sing)
            continue
        if len(sing) >= 4 and (packs.general_lookup(sing) or packs.general_lookup(t)) and not abbrev.shadows_term(t):
            words.append(sing if packs.general_lookup(sing) else t)
            continue
        conv = (lexicon.ABBREVIATIONS.get(t) or ("",))[0]
        if is_head and words and len(t) <= 3 and conv in TYPE_HEADS and conv != t:
            words.append(conv)
            evidence.append(f"final '{t}' read as '{conv}': the conventional suffix of a code/type list")
            continue
        res = resolver.resolve(t, table, role if is_head else None)
        if res.word is None and abbrev.SUFFIX_PIECES.get(t) in QUALIFIER_WORDS | {"event", "log", "cross reference"}:
            words.append(abbrev.SUFFIX_PIECES[t])
            evidence.append(f"'{t}' is the conventional abbreviation of '{abbrev.SUFFIX_PIECES[t]}'")
            continue
        if res.word is None and len(res.candidates) == 1 and res.candidates[0][1] >= 1.0 and len(t) >= 4:
            words.extend(res.candidates[0][0].split())
            evidence.append(f"'{t}' tentatively read as '{res.candidates[0][0]}' (the only interpretation, weakly supported)")
            confs.append(0.38)
            continue
        if res.word is None and is_head and words and (lexicon.ABBREVIATIONS.get(t) or ("",))[0] in TYPE_HEADS:
            words.append(lexicon.ABBREVIATIONS[t][0])
            evidence.append(f"final '{t}' read as '{lexicon.ABBREVIATIONS[t][0]}': a name ending in a code/type suffix lists coded values")
            confs.append(0.45)
            continue
        if res.word is None and is_head and len(t) >= 5 and t.isalpha() and lexicon.is_english(t) and not abbrev.shadows_term(t):
            words.append(t)
            evidence.append(f"head word '{t}' kept as written: an ordinary English word with no glossary or dictionary sense on file")
            confs.append(0.38)
            continue
        if res.word is None and len(t) >= 3 and t in lexicon._english() and not is_head:
            words.append(t)
            evidence.append(f"modifier '{t}' kept as written (an ordinary word whose business sense is not resolved)")
            confs.append(0.38)
            continue
        if res.word is None:
            if role == "staging":
                dropped.append(t)
                continue
            if not is_head:
                dropped.append(t)
                evidence.append(f"modifier '{t}' left uninterpreted: " + "; ".join(res.evidence[:1]))
                confs.append(0.4)
                continue
            if words:
                dropped.append(t)
                evidence.append(f"head word '{t}' unresolved: " + "; ".join(res.evidence[:1]) + "; meaning taken from the other name words only")
                confs.append(0.35)
                continue
            return {"ambiguous": True, "token": t, "alternatives": res.alternatives, "evidence": res.evidence}
        words.extend(res.word.split())
        evidence += res.evidence[:2]
        confs.append(res.confidence)
        if res.word != t:
            expanded.append(t)
        if res.confidence < 0.5:
            used_weak.append(res.confidence)
    if not words:
        if role != "staging":
            return None
        words = ["working"]
    words = [_business_form(w, industry) for w in words]
    phrase = " ".join(dict.fromkeys(words))
    if role == "staging" and not set(words) & {"staging", "temporary", "working", "scratch"}:
        phrase = f"staging copy of {phrase}"
    support = 1
    evidence.append(f"table name read as: '{phrase}'")
    term, pack_key = None, None
    ordered = [w for w in reversed(words) if w not in QUALIFIER_WORDS] + [w for w in reversed(words) if w in QUALIFIER_WORDS]
    for w in ordered:
        if w in QUALIFIER_WORDS and any(x not in QUALIFIER_WORDS for x in words):
            break
        got = packs.lookup(w, industry)
        if got:
            term, pack_key = got
            break
    content_terms = [w for w in dict.fromkeys(words) if packs.lookup(w, industry)]
    kinds_ok = ROLE_KINDS.get(role, set())
    corroborated = False
    if term:
        support += 1
        evidence.append(f"glossary ({pack_key}): '{term.word}' = {term.gloss}")
        if term.kind in kinds_ok or (role == "staging" and term.kind == "staging"):
            support += 1
            evidence.append(f"structure ({role}) is consistent with a '{term.kind}' concept: " + "; ".join(role_ev))
        vocab = {term.word} | set(term.related) | set(lexicon.singularize(x) for x in term.related)
        matched = sorted((vocab & cw) - {term.word})
        if matched:
            support += 1
            evidence.append("column vocabulary agrees: " + ", ".join(matched[:4]))
        corroborated = bool(matched)
    else:
        general = next((packs.general_lookup(w) for w in reversed(words) if w not in QUALIFIER_WORDS and packs.general_lookup(w)), None)
        if general:
            support += 1
            evidence.append(f"dictionary: '{general.word}' = {general.gloss} (general English sense; the business sense may differ)")
        else:
            evidence.append("no glossary entry for the table's noun")
        if role == "staging":
            support += 1
    conf = round(min(0.78, 0.25 + 0.14 * support), 2)
    if not term:
        conf = min(conf, 0.6)
    if confs:
        conf = round(min(conf, min(confs) + 0.05, min(used_weak, default=1.0)), 2)
    if all(w in QUALIFIER_WORDS for w in words) and role != "staging":
        conf = min(conf, 0.42)
        evidence.append("the name carries only qualifiers (archive / history / daily ...), no business noun")
    if len(words) > 1 and not term:
        conf = min(conf, 0.42)
    raw_pieces = [w for w in lexicon.split_words(table) if w not in lexicon.NOISE_PREFIXES and not w.isdigit()]
    raw_set = {lexicon.singularize(w) for w in raw_pieces} | set(raw_pieces)
    if len(toks) > len(raw_pieces) and any(t in SKIP_PIECES and t not in raw_set for t in toks):
        conf = min(conf, 0.45)
        evidence.append("part of a run-together word was set aside as a structural suffix; the split is a guess")
    if role == "staging" and referenced_by:
        conf = min(conf, 0.45)
        evidence.append(f"named like staging data, yet {referenced_by} other table(s) refer to it, which staging copies rarely are")
    if role == "staging" and words == ["working"]:
        conf = min(conf, 0.45)
        evidence.append("only the staging marker was read; what the rows describe is not known")
    if expanded and not (term and corroborated) and not packs.industry_packs_enabled():
        conf = min(conf, 0.45)
        evidence.append("the reading rests on expanding the abbreviation(s) " + ", ".join(f"'{x}'" for x in expanded)
                        + " and nothing else in the table corroborates it")
    label_core = f"{phrase} — {term.gloss}" if term else f"{phrase} records"
    label = f"{label_core} ({ROLE_WORDS[role]})"
    return {"label": label, "phrase": phrase, "role": role, "confidence": conf, "support": support, "evidence": evidence,
            "glossary_kind": term.kind if term else None, "content_terms": content_terms,
            "term_context": {w: ({w} | set(packs.lookup(w, industry)[0].related) | set(packs.lookup(w, industry)[0].gloss.split())) for w in content_terms},
            "related": list(term.related) if term else [], "gloss": term.gloss if term else ""}


def schema_industry(schema) -> dict:
    words = set()
    for t, info in schema.tables.items():
        for tok in lexicon.identifier_tokens(t):
            words.add(lexicon.singularize(tok))
            words.add(tok)
        for c in info["columns"]:
            for tok in lexicon.identifier_tokens(c["name"]):
                words.add(lexicon.singularize(tok))
                words.add(tok)
    return packs.detect_industry(words)
