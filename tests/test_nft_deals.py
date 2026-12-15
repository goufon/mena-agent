"""Shared deal module (ADR-0073): the wallet will call it per NFT with one context for many NFTs.

The 101-NFT dataset pins that NFT history gives the same result after the move; here — that
one context built from several NFTs' data gives each NFT the same deals as its own context.
"""

import json
from pathlib import Path

from mena_agent.chain import toncenter as tc
from mena_agent.detectors import accounts, deals, nft_deals
from mena_agent.registry import load
from mena_agent.tools.nft_history.analyze import analyze

FIXTURES = Path(__file__).parent / "fixtures"
NAMES = ("mena_test_nft", "getgems_sale", "mena_deleted_escrow", "fragment_mixed")


def bundle(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def context(bundles, registry):
    wallet_states, account_states, contract_txs, escrow, traces, jettons = {}, {}, {}, {}, {}, {}
    for b in bundles:
        wallet_states |= b.get("wallet_states") or {}
        account_states |= b.get("account_states") or {}
        contract_txs |= b.get("contract_txs") or {}
        escrow |= b.get("escrow_data") or {}
        traces |= b.get("settlement_traces") or {}
        jettons |= b.get("jetton_metadata") or {}
    states = tc.accounts(wallet_states, account_states)
    return nft_deals.Context(
        registry=registry, account_states=states,
        kinds={a: k.is_wallet for a, k in accounts.classify(states, registry).items()},
        contract_txs=contract_txs, escrow_data=escrow,
        trace_flows={t: tc.flows(x) for t, x in traces.items()}, jetton_meta=jettons,
    )


def deals_of(b, ctx):
    nft = b["nft"]
    done = sorted((a for a in b["actions"] if tc.concerns(a, nft) and a.get("success")
                   and a.get("finality") in (None, "finalized")), key=lambda a: (int(a["start_lt"]), a["action_id"]))
    raw = [a for a in (b.get("listings") or []) if tc.concerns(a, nft) and a.get("success")]
    transfers = [tc.ownership_change(a) for a in done if a["type"] == "nft_transfer"]
    mint = next((tc.mint(a) for a in done if a["type"] == "nft_mint"), None)
    auctions = [s for s in map(tc.auction_start, done + raw) if s]
    bids = [x for x in map(tc.winning_bid, raw) if x]
    transfers = sorted(transfers + deals.auction_wins(transfers, auctions, bids, (mint or {}).get("first_owner"),
                                                     tc.raw(b["item"].get("owner_address"))),
                       key=lambda t: (t["lt"], t["action_id"]))
    listings = [tc.listing(a, nft) for a in raw if a["type"] in tc.LISTING_TYPES]
    entry = ctx.registry.collection(tc.raw(b["item"].get("collection_address")))
    return nft_deals.of_nft(nft, transfers, listings, auctions, entry, ctx)


def test_one_context_for_many_nfts_gives_each_nft_its_own_deals():
    registry = load()
    bundles = [bundle(n) for n in NAMES]
    shared = context(bundles, registry)
    for b in bundles:
        alone, together = deals_of(b, context([b], registry)), deals_of(b, shared)
        assert together == alone, b["nft"]


def test_same_deals_as_nft_history():
    registry = load()
    for name in NAMES:
        b = bundle(name)
        found = deals_of(b, context([b], registry))
        r = analyze(b, registry)
        assert [(s["seller"], s["buyer"], s["time"]) for s in found.sales] == \
               [(s["seller"], s["buyer"], s["time"]) for s in r["sales"]], name
        assert len(found.swaps) == len(r["swaps"]) and len(found.returned) == r["returned_from_escrow"], name
