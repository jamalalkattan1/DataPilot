"""Name-based sensitivity: categorical descriptors of a sensitive thing (card_type, phone_type) are not themselves sensitive, so their
values reach the model and questions like "active credit cards" can be filtered. Real identifiers stay withheld."""
from core.rag import profiler
from core.safety import column_sensitivity_from_name


def test_category_descriptors_are_not_withheld():
    for name in ("card_typ", "card_type", "CardStatus", "phone_type", "addr_type", "email_verified_flag"):
        assert column_sensitivity_from_name(name, "card_mst") is None, name


def test_sensitive_names_still_flagged():
    assert column_sensitivity_from_name("email", "customers") == "pii"
    assert column_sensitivity_from_name("zip_code", "customers") == "pii"
    assert column_sensitivity_from_name("home_address", "customers") == "pii"
    assert column_sensitivity_from_name("cvv", "card_mst") == "credential"
    assert column_sensitivity_from_name("card_cvv_flag", "card_mst") == "credential"
    assert column_sensitivity_from_name("first_name", "customers") == "pii"


def test_descriptor_named_column_holding_card_numbers_is_caught_by_values():
    values = ["4111111111111111", "5500005555555559", "4012888888881881"] * 10
    p = profiler._profile_column("card_type", "TEXT", "cards", values, True, 30)
    assert p["sensitive"] == "pii" and "top_values" not in p


def test_card_type_values_are_profiled():
    p = profiler._profile_column("card_typ", "TEXT", "card_mst", ["CREDIT", "DEBIT", "CREDIT", "PREPAID"] * 10, True, 40)
    assert not p["sensitive"] and {v[0] for v in p["top_values"]} == {"CREDIT", "DEBIT", "PREPAID"}
