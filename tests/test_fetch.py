"""Fetching settlement traces in batches: fewer requests, nothing lost."""

import httpx

from mena_agent.ton.toncenter import ToncenterClient
from mena_agent.chain import bundle_fetch
from mena_agent.tools.nft_history import fetch

NFT = "0:" + "a" * 64
ESCROW = "0:" + "e" * 64


def bundle_with_releases(n):
    """n transfers where a contract (escrow) released the NFT, one trace each."""
    actions = [
        {
            "action_id": f"a{i}",
            "trace_id": f"t{i}",
            "type": "nft_transfer",
            "success": True,
            "details": {"nft_item": NFT, "old_owner": ESCROW, "new_owner": "0:" + "b" * 64},
        }
        for i in range(n)
    ]
    return {"actions": actions, "wallet_states": {ESCROW.upper(): {"is_wallet": False}}, "errors": []}


def run(n, per_trace=3, page_limit=fetch.PAGE_LIMIT, drop=()):
    requests = []

    def handler(request):
        ids = request.url.params.get_list("trace_id")
        requests.append(ids)
        actions = [
            {"action_id": f"{t}-{k}", "trace_id": t} for t in ids if t not in drop for k in range(per_trace)
        ]
        return httpx.Response(200, json={"actions": actions[:page_limit]})

    client = ToncenterClient("k", transport=httpx.MockTransport(handler), sleep=lambda _: None)
    bundle = bundle_with_releases(n)
    traces = fetch._settlement_traces(client, NFT, bundle)
    return traces, requests, bundle["errors"]


def test_traces_are_batched():
    traces, requests, errors = run(45)
    assert len(requests) == 3  # 20 + 20 + 5 instead of 45 requests
    assert len(traces) == 45 and all(len(a) == 3 for a in traces.values())
    assert errors == []


def test_full_page_is_split_so_nothing_is_cut(monkeypatch):
    monkeypatch.setattr(fetch, "PAGE_LIMIT", 10)
    monkeypatch.setattr(bundle_fetch, "PAGE_LIMIT", 10)
    traces, requests, errors = run(8, per_trace=3, page_limit=10)
    assert len(traces) == 8 and all(len(a) == 3 for a in traces.values())
    assert len(requests) > 1
    assert errors == []


def test_trace_without_answer_is_reported():
    traces, _, errors = run(5, drop={"t2"})
    assert "t2" not in traces
    assert any("no answer for 1 trace" in e for e in errors)


def test_deleted_accounts_are_looked_up_in_batches():
    # 45 accounts with no state: 3 requests of up to 20, not 45 single ones
    keys = [("0:%064x" % i).upper() for i in range(45)]
    requests = []

    def handler(request):
        accs = request.url.params.get_list("account")
        requests.append(accs)
        txs = [{"account": a, "lt": "5", "account_state_before": {"code_hash": "box="}} for a in accs]
        return httpx.Response(200, json={"transactions": txs})

    client = ToncenterClient("k", transport=httpx.MockTransport(handler), sleep=lambda _: None)
    bundle = {"wallet_states": {}, "account_states": {}, "errors": [], "complete": {}}
    fetch.deleted_contracts(client, keys, bundle)
    assert [len(r) for r in requests] == [20, 20, 5]
    assert all(bundle["account_states"][k]["code_hash"] == "box=" for k in keys)
    assert bundle["complete"]["wallet_states"] is True


def test_account_that_never_had_code_is_not_deployed_not_a_gap():
    key = ("0:" + "7" * 64).upper()

    def handler(request):
        return httpx.Response(200, json={"transactions": [{"account": key, "lt": "9", "account_state_before": {}}]})

    client = ToncenterClient("k", transport=httpx.MockTransport(handler), sleep=lambda _: None)
    bundle = {"wallet_states": {}, "account_states": {}, "errors": [], "complete": {}}
    fetch.deleted_contracts(client, [key], bundle)
    assert bundle["wallet_states"][key]["status"] == "nonexist"


def test_burn_address_is_not_asked_about():
    zero = "0:" + "0" * 64
    actions = [{"type": "nft_transfer", "details": {"nft_item": NFT, "old_owner": ESCROW, "new_owner": zero}}]
    assert fetch._participants(actions, NFT) == [ESCROW.upper()]  # in Toncenter's key form, as its answers are keyed


def test_code_at_deal_reads_only_deal_transactions_of_possible_deals():
    wallet, sale, box1, box2 = ("0:" + c * 64 for c in "1234")
    states = {wallet.upper(): {"is_wallet": True}}
    acts = [
        {"type": "nft_transfer", "success": True, "start_lt": "1", "transactions": ["h1"],
         "details": {"nft_item": NFT, "old_owner": wallet, "new_owner": sale}},
        {"type": "nft_transfer", "success": True, "start_lt": "2", "transactions": ["h2", "h3"],
         "details": {"nft_item": NFT, "old_owner": sale, "new_owner": box1, "is_purchase": True}},
        # disposable chain: box1 -> box2 -> wallet (box2 got it from a contract): not read
        {"type": "nft_transfer", "success": True, "start_lt": "3", "transactions": ["h4"],
         "details": {"nft_item": NFT, "old_owner": box1, "new_owner": box2}},
        {"type": "nft_transfer", "success": True, "start_lt": "4", "transactions": ["h5"],
         "details": {"nft_item": NFT, "old_owner": box2, "new_owner": wallet}},
    ]
    asked = []

    def handler(request):
        hs = request.url.params.get_list("hash")
        asked.append(hs)
        return httpx.Response(200, json={"transactions": [
            {"account": sale.upper(), "lt": "2", "account_state_before": {"code_hash": "sale="}, "account_state_after": {}}
        ]})

    client = ToncenterClient("k", transport=httpx.MockTransport(handler), sleep=lambda _: None)
    bundle = {"actions": acts, "wallet_states": states, "errors": []}
    got = fetch._contract_txs(client, NFT, bundle)
    assert asked == [["h2", "h3"]]  # one batched request, only the purchase's transactions
    assert got == {sale.upper(): [[2, "sale=", None]]}
