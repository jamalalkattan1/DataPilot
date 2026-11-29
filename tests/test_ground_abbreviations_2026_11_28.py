"""E10 (2026-11-28): a stored code that abbreviates words of the question counts as asked for by the ungrounded-filter check.

Measured before the change: the check rejected the reference (correct) SQL of 32 of 241 banking benchmark questions (EML for 'email',
DCL for 'declined', ECM for 'e-commerce'); the repair then removed the filter. The examples below are generic English abbreviations,
not taken from any one database's mapping."""
from config import Config
from core import sql_semantics_check as C


def _flags(sql, q):
    return [f for f in C.ungrounded_findings(sql, q, "sqlite") if "is not asked for" in f]


def test_abbreviation_of_one_word_is_grounded():
    assert not _flags("SELECT COUNT(*) FROM c WHERE typ = 'EML'", "How many email contacts are there?")
    assert not _flags("SELECT COUNT(*) FROM a WHERE sts = 'DCL'", "How many applications were declined?")
    assert not _flags("SELECT COUNT(*) FROM a WHERE sts = 'FRZN'", "How many frozen accounts?")


def test_abbreviation_of_adjacent_words_is_grounded():
    assert not _flags("SELECT COUNT(*) FROM t WHERE ch = 'ECM'", "How many e-commerce transactions?")
    assert not _flags("SELECT COUNT(*) FROM t WHERE ch = 'CCN'", "How many changes came through the call center?")
    assert not _flags("SELECT COUNT(*) FROM a WHERE d = 'CF'", "How many alerts were confirmed as fraud?")


def test_unrelated_code_is_still_flagged():
    assert _flags("SELECT COUNT(*) FROM t WHERE tknSts = 'ACT'", "How many tokens were provisioned?")
    assert _flags("SELECT COUNT(*) FROM v WHERE vrfdFlag = 'YES'", "How many visits by members?")
    assert _flags("SELECT COUNT(*) FROM a WHERE d = 'CF'", "How many alerts were raised for cards?")


def test_switch_off_restores_previous_behaviour():
    old = Config.SQL_GROUND_ABBREVIATIONS
    try:
        Config.SQL_GROUND_ABBREVIATIONS = False
        assert _flags("SELECT COUNT(*) FROM c WHERE typ = 'EML'", "How many email contacts are there?")
    finally:
        Config.SQL_GROUND_ABBREVIATIONS = old
