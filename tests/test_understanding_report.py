"""Understanding report (core/rag/understanding_report.py): every relationship, column role and table kind carries evidence and an
explicit tier; nothing is classified without a reason."""
from core.rag import understanding_report as U
from tests.conftest import build_index


def test_tiers():
    assert U.tier(0.9) == "strong" and U.tier(0.6) == "supported" and U.tier(0.3) == "weak"
    assert U.tier(0.95, ambiguous=True) == "ambiguous" and U.tier(0.9, weak=True) == "weak"
    assert U.tier(None, observed=True) == "observed" and U.tier(0.9, unknown=True) == "unknown"


def test_report_lists_evidence_and_tiers_for_everything(manager, shop_path):
    build_index(manager, shop_path)
    rep = U.build(manager.store, 1, "k")
    assert rep["relationships"] and rep["tables"]
    assert all(r["tier"] in U.TIERS and r["evidence"] for r in rep["relationships"])
    for t in rep["tables"].values():
        assert t["tier"] in U.TIERS and t["kind"]
        for c in t["columns"].values():
            assert c["tier"] in U.TIERS
            assert c["evidence"] or c["tier"] in ("unknown", "weak"), c
    assert sum(rep["tier_counts"]["columns"].values()) == sum(len(t["columns"]) for t in rep["tables"].values())
    assert U.build(manager.store, 1, "no-such-connection") == {"error": "no index for this connection"}
