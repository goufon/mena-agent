"""Cross-check comparison: disagreements are found, missing sources never count as agreement."""

import copy

import httpx

from mena_agent.ton.tonapi import tonapi_client
from mena_agent.verify import summary
from mena_agent.verify.compare import compare

OWNER = "0:" + "c" * 64


def tx(lt, ok=True):
    return {"lt": lt, "hash": f"h{lt}", "transfer_ok": ok}


def facts():
    history = [tx(1), tx(2, ok=False), tx(3), tx(4)]
    return {
        "ours": {"complete": True, "errors": [], "cap_lt": 4, "transfers": 3, "owner": OWNER, "real_owner": None},
        "tonapi_events": 3,
        "toncenter_nft_transfers": 3,
        "toncenter_tx": copy.deepcopy(history),
        "tonapi_tx": copy.deepcopy(history),
        "tonapi_owner": {"owner": OWNER, "sale_contract": None},
        "liteserver": {"owner": OWNER, "transactions": [tx(3), tx(4)], "window_edge": "cannot locate"},
    }


def by_name(checks):
    return {c["check"]: c for c in checks}


def test_all_sources_agree():
    assert all(c["status"] == "ok" for c in compare(facts()))


def test_count_mismatch_is_reported_with_every_value():
    f = facts()
    f["tonapi_tx"].append(tx(5))  # beyond our as_of: must be ignored
    f["tonapi_events"] = 2
    c = by_name(compare(f))["transfers_count"]
    assert c["status"] == "mismatch"
    assert c["values"] == {"ours": 3, "tonapi_events": 2}
    assert c["reference"]["transfer_ops_tonapi"] == 3


def test_transfer_ops_are_reference_not_judge():
    # Fragment: owner changes without the transfer op, raw count is lower.
    f = facts()
    f["toncenter_nft_transfers"] = 1
    f["toncenter_tx"] = [tx(1)]
    c = by_name(compare(f))["transfers_count"]
    assert c["status"] == "ok" and c["reference"]["transfer_ops_toncenter"] == 1


def test_new_transaction_during_the_check_is_not_a_mismatch():
    f = facts()
    f["liteserver"]["transactions"].append(tx(9))
    f["toncenter_tx"].append(tx(9))
    assert by_name(compare(f))["recent_window"]["status"] == "ok"


def test_window_compares_hashes_not_counts():
    f = facts()
    f["toncenter_tx"][-1] = {"lt": 4, "hash": "other", "transfer_ok": True}  # same count, different tx
    c = by_name(compare(f))["recent_window"]
    assert c["status"] == "mismatch"
    assert c["values"]["toncenter_tx"]["missing"] == ["h4"] and c["values"]["toncenter_tx"]["extra"] == ["other"]


def test_unavailable_source_is_not_agreement():
    f = facts()
    f["liteserver"] = {"unavailable": "timeout"}
    checks = by_name(compare(f))
    assert checks["owner"]["status"] == "unavailable"
    assert checks["recent_window"]["status"] == "unavailable"


def test_owner_on_sale_compares_sale_contract():
    f = facts()
    sale = "0:" + "5" * 64
    f["ours"]["owner"], f["liteserver"]["owner"] = sale, sale
    f["tonapi_owner"] = {"owner": OWNER, "sale_contract": sale}
    assert by_name(compare(f))["owner"]["status"] == "ok"


def test_incomplete_answer_of_our_tool_needs_review():
    f = facts()
    f["ours"]["complete"] = False
    assert by_name(compare(f))["our_tool_complete"]["status"] == "mismatch"


def test_summary_shows_only_problems():
    good = {"nft": "A", "checks": compare(facts())}
    f = facts()
    f["tonapi_events"] = 7
    bad = {"nft": "B", "checks": compare(f)}
    text = summary([good, bad])
    assert "требуют разбора: 1" in text and "\nB" in text and "\nA" not in text


def test_tonapi_never_gets_the_toncenter_key(monkeypatch):
    monkeypatch.setenv("TONCENTER_API_KEY", "secret")
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return httpx.Response(200, json={})

    tonapi_client(transport=httpx.MockTransport(handler), sleep=lambda _: None).get("/x")
    assert "x-api-key" not in {k.lower() for k in seen}
