"""HTTP client: retries, honest failure, the key never leaks."""

import httpx
import pytest

from mena_agent.ton.toncenter import ToncenterClient, ToncenterError

KEY = "secret-key-for-tests"


def client_with(handler):
    return ToncenterClient(KEY, transport=httpx.MockTransport(handler), sleep=lambda _: None)


def test_retries_after_429_and_then_succeeds():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429) if len(calls) < 3 else httpx.Response(200, json={"ok": True})

    assert client_with(handler).get("/x") == {"ok": True}
    assert len(calls) == 3


def test_sends_key_and_user_agent():
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return httpx.Response(200, json={})

    client_with(handler).get("/x")
    assert seen["x-api-key"] == KEY
    assert seen["user-agent"].startswith("mena-agent/")


def test_gives_up_with_error_not_partial_answer_and_hides_key():
    client = client_with(lambda request: httpx.Response(503))
    with pytest.raises(ToncenterError) as info:
        client.get("/x")
    assert KEY not in str(info.value)


def test_client_error_is_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(400, json={"error": "limit is not allowed"})

    with pytest.raises(ToncenterError, match="limit is not allowed"):
        client_with(handler).get("/x")
    assert len(calls) == 1


def test_repeated_parameters_are_sent_as_repeats():
    seen = {}

    def handler(request):
        seen["query"] = request.url.query.decode()
        return httpx.Response(200, json={})

    client_with(handler).get("/walletStates", [("address", "a"), ("address", "b")])
    assert seen["query"] == "address=a&address=b"


def test_only_the_translator_reads_action_fields():
    """ADR-0013: Toncenter's action fields are read in one place. The independent
    verifier (verify/) reads TonAPI and Toncenter on purpose and is exempt."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "mena_agent"
    offenders = [
        str(p.relative_to(root)) for p in root.rglob("*.py")
        if p != root / "chain" / "toncenter.py" and "verify" not in p.parts and '"details"' in p.read_text()
    ]
    assert offenders == []


def test_field_accessors_give_our_address_form():
    from mena_agent.chain import toncenter as tc

    upper, lower = "0:" + "AB" * 32, "0:" + "ab" * 32
    action = {"type": "nft_transfer", "details": {"nft_item": upper, "old_owner": upper, "new_owner": None,
                                                  "is_purchase": True}}
    assert tc.nft_of(action) == lower
    assert tc.transfer_ends(action) == (lower, None)
    assert tc.is_purchase(action) and not tc.is_purchase({"type": "nft_transfer"})
    assert tc.holders(action, lower) == [lower] and tc.holders(action, "0:" + "cd" * 32) == []
    bid = {"type": "auction_bid", "success": False, "details": {"nft_item": upper, "bidder": upper}}
    assert tc.holders(bid, lower) == []  # a failed bid did not win the NFT
    assert tc.value_transfer({"details": {"source": upper, "value": "5"}}) == {"from": lower, "to": None, "nano": 5}

def _gift_page():
    import json
    from pathlib import Path

    return json.loads((Path(__file__).parent / "fixtures" / "gifts" / "durovs_cap_page.json").read_text())


def test_gift_item_takes_traits_and_owner_not_the_recipient():
    from mena_agent.chain import toncenter as tc

    page = _gift_page()
    items = {i["address"]: tc.gift_item(i, page["metadata"]) for i in page["nft_items"]}
    cap = next(g for g in items.values() if g["name"] == "Durov’s Cap #2639")
    assert (cap["model"], cap["backdrop"], cap["symbol"]) == ("Aurora", "Lavender", "Crusader")
    assert cap["number"] == 2639
    assert cap["on_sale"] and cap["sale_contract"] == cap["owner"] != cap["real_owner"]
    assert cap["address"] == cap["address"].lower() and cap["real_owner"].startswith("0:781495")
    for g in items.values():
        assert not {"description", "original_details", "content"} & set(g)
        assert "TEST RECIPIENT" not in str(g) and "recipient_id" not in str(g)


def test_gift_item_without_metadata_has_no_traits():
    from mena_agent.chain import toncenter as tc

    item = _gift_page()["nft_items"][0]
    g = tc.gift_item(item, {})
    assert (g["model"], g["backdrop"], g["symbol"], g["name"], g["number"]) == (None, None, None, None, None)
