"""Wallet NFT deals (spec 04, § 5) on three recorded wallets (2026-11-12, 500 actions each).

The expected deals are independent of the wallet collector: the NFT history of every NFT in
the window (the tool checked on the 101-NFT dataset), filtered to deals of this wallet.
"""

import json
from pathlib import Path

import pytest

from mena_agent.registry import load
from mena_agent.tools.wallet import deals as wd

FIX = Path(__file__).parent / "fixtures" / "wallet"
WALLETS = {
    "0:f8bdc7139cb159f79efb437a40e3d74d1a6200db3624fd483a91608769406359": 104,  # owner; Mena swaps both ways
    "0:d6c4827edb67a0960ceb1843ff7b7b15f526ed02156747b3c8b5e8643e9fd4b1": 3,
    "0:f5a55bcd9711692fdadbc8cfa0c41cb6a5573cca70530d3dccfd209e3057989b": 15,  # sales through the Getgems factory
}


def recorded(wallet):
    name = wallet.replace(":", "_")
    return (json.loads((FIX / f"deals_{name}.json").read_text()),
            json.loads((FIX / f"deals_{name}.expected.json").read_text())["deals"])


def keys(result):
    return sorted([d["nft"], d["kind"], d["seller"], d["buyer"], d["time"],
                   [p["minimal_units"] for p in d.get("payment") or []], d.get("marketplace")]
                  for k in ("sales", "owner_changes", "swaps") for d in result[k])


@pytest.fixture(scope="module")
def reg():
    return load()


@pytest.mark.parametrize("wallet", WALLETS)
def test_deals_equal_the_nft_histories(wallet, reg):
    bundle, expected = recorded(wallet)
    got = keys(wd.deals(bundle, reg))
    assert len(expected) == WALLETS[wallet]
    assert got == expected


@pytest.mark.parametrize("wallet", WALLETS)
def test_every_deal_is_the_wallets_own_and_counted_once(wallet, reg):
    r = wd.deals(recorded(wallet)[0], reg)
    rows = [d for k in ("sales", "owner_changes", "swaps") for d in r[k]]
    assert all(wallet in (d["seller"], d["buyer"]) and d["seller"] != d["buyer"] for d in rows)
    assert len({(d["nft"], d["lt"]) for d in rows}) == len(rows)
    assert r["window"]["actions"] == 500 and r["window"]["from"]


def test_the_wallets_own_window_alone_misses_the_other_half(reg):
    # without the missing halves: the escrow deposit is the seller's action, not the buyer's
    bundle, expected = recorded("0:f8bdc7139cb159f79efb437a40e3d74d1a6200db3624fd483a91608769406359")
    own_traces = {a["trace_id"] for a in bundle["actions"] if "0:F8BD" in json.dumps(a["details"]).upper()}
    window_only = dict(bundle, actions=[a for a in bundle["actions"] if a["trace_id"] in own_traces])
    assert len(keys(wd.deals(window_only, reg))) < len(expected)


# --- links «A sold B» between the offer's wallets (spec 04, § 6 А) ---------------------

PRIMARY = "0:f8bdc7139cb159f79efb437a40e3d74d1a6200db3624fd483a91608769406359"
SECOND = "0:c3024bd6e12d940d4a63f50f7e7373ce85908c74e5ac74c127861703b77a4438"
LIDO = "0:74aaf6919f1157e68f4eade5d966cd1012be29b59701c02e34c1f81ddc6a759f"
OLD = "0:86f82f6a00d595bad3d479a03a40f58bfacae6ec36c1430cbf6feff54488310e"


def test_links_between_related_wallets(reg):
    # three related wallets with Mena escrow swaps and sales
    r = wd.deals(recorded(PRIMARY)[0], reg)
    got = {(x["from"], x["to"], x["kind"]): (x["times"], x["nfts"], x["marketplaces"], x.get("paid_with"))
           for x in wd.links([r], {PRIMARY, SECOND, OLD})}
    assert got == {
        (SECOND, PRIMARY, "обмен"): (29, 10, ["Mena", "не определена"], None),
        (OLD, PRIMARY, "обмен"): (5, 13, ["Mena", "не определена"], None),
        # NFT for the Liberty Dog (LIDO) jetton; the ~0.05-0.09 GRAM beside it is fees, not the price
        (SECOND, PRIMARY, "NFT за жетоны"): (2, 2, ["Mena"], [LIDO]),
        (PRIMARY, SECOND, "NFT за жетоны"): (1, 1, ["Mena"], [LIDO]),
    }
    # one deal = one trace: 101 swap rows (one per NFT moved) are 34 swaps
    assert len(r["swaps"]) == 101


def test_links_count_a_deal_once_and_only_between_the_offers_wallets(reg):
    r = wd.deals(recorded(PRIMARY)[0], reg)
    once = wd.links([r], {PRIMARY, SECOND, OLD})
    assert wd.links([r, r], {PRIMARY, SECOND, OLD}) == once  # the same deal seen from both wallets
    assert {(x["from"], x["to"]) for x in wd.links([r], {PRIMARY, SECOND})} == {(SECOND, PRIMARY), (PRIMARY, SECOND)}
    for wallet in WALLETS:  # a deal with someone outside the offer is not a link
        assert wd.links([wd.deals(recorded(wallet)[0], reg)], {wallet}) == []


# --- paid deals that come back (spec 04, § 6 Б) --------------------------------------------

from mena_agent.detectors import signals  # noqa: E402

RING = "0:4fd3e88baafc814f6dc0d66c0fab9b2b5d5e7bee2107309825fe87e9d4a875b1"
RING_START = "0:11145eead67575dc4e7743a48f30fbb955a436ed86147cb8dd602258942db7d5"
REBUY = "0:35dc2a4ed370df785b8f708410a1d59add29cac5d29ad2630b397dfe55f3cad6"
TRADER = "0:05600397a5606491fc8c46c90734639c318d0c2eaa770a60807a26291a2a9ead"


def nft_sales(nft):
    rows = json.loads((FIX / "round_trips_nft_sales.json").read_text())["sales"][nft]
    return [dict(d, nft=nft) for d in rows]


def test_the_ring_of_five_sales_is_bought_back(reg):
    # 17.09.2024: sold for 60 GRAM, back through four wallets for 60 in 22 minutes (spec 04, § 4)
    own = [d for d in nft_sales(RING) if RING_START in (d["seller"], d["buyer"])]
    r = signals.paid_round_trips(own, RING_START)
    back = r["bought_back"]
    assert r["detected"] and len(back) == 1 and back[0]["nft"] == RING
    assert back[0]["sold"]["payment"][0]["value"] == back[0]["bought"]["payment"][0]["value"] == "60"
    assert back[0]["hours_between"] == 0.4 and not back[0]["from_the_same_wallet"]
    assert r["both_ways"] == []  # sold to one wallet, bought from another


def test_a_rebuy_years_later_is_reported_with_its_time_and_prices(reg):
    # a trader sold in 2023 for 37 GRAM and bought the same NFT in 2026 for 2.9: a fact, not judged
    own = [d for d in nft_sales(REBUY) if TRADER in (d["seller"], d["buyer"])]
    back = signals.paid_round_trips(own, TRADER)["bought_back"]
    assert [(b["sold"]["payment"][0]["value"], b["bought"]["payment"][0]["value"]) for b in back] == [("37", "2.9")]
    assert back[0]["hours_between"] > 24 * 365 * 2


def test_round_trips_on_the_recorded_wallets(reg):
    r = wd.deals(recorded(PRIMARY)[0], reg)["round_trips"]
    assert r["bought_back"] == []
    assert r["both_ways"] == [{"counterparty": SECOND, "sold_to": 1, "bought_from": 2}]  # NFT for LIDO both ways
    for wallet in WALLETS:
        if wallet != PRIMARY:
            assert not wd.deals(recorded(wallet)[0], reg)["round_trips"]["detected"]


def test_paid_cycles_between_the_offers_wallets(reg):
    found = wd.links([wd.deals(recorded(PRIMARY)[0], reg)], {PRIMARY, SECOND, OLD})
    assert wd.paid_cycles(found) == [[SECOND, PRIMARY]]
    assert wd.paid_cycles([x for x in found if x["kind"] == "обмен"]) == []  # swaps are not paid circles
    a, b, c = "0:a", "0:b", "0:c"
    three = [{"from": a, "to": b, "paid_with": ["GRAM"]}, {"from": b, "to": c, "paid_with": ["GRAM"]},
             {"from": c, "to": a, "paid_with": ["GRAM"]}, {"from": b, "to": a}]  # the last one unpaid
    assert wd.paid_cycles(three) == [[a, b, c]]


def test_round_trips_card_names_jettons_by_address_and_says_signal():
    from mena_agent.tools.wallet.card import round_trips_card

    class Labels:
        def tag(self, a):
            return f"[{a[:6]}]"

    own = [d for d in nft_sales(RING) if RING_START in (d["seller"], d["buyer"])]
    lines = round_trips_card({"paid_cycles": [[SECOND, PRIMARY]],
                              "round_trips": {RING_START: signals.paid_round_trips(own, RING_START)}}, Labels())
    assert lines[0] == "Сделки с оплатой по кругу между кошельками оффера: [0:c302] → [0:f8bd] → [0:c302]"
    assert "за 60 GRAM и выкупил у [0:31f7] 2024-09-17 за 60 GRAM" in lines[1]
    assert lines[-1].startswith("Сигнал, не вердикт")
    assert round_trips_card({}, Labels()) == []


def test_an_unknown_other_side_is_not_the_same_wallet():
    # live run 2026-11-13: a sale with no known buyer crashed the sort and would count None as a counterparty
    w, x = "0:" + "1" * 64, "0:" + "2" * 64
    sales = [{"nft": "n1", "time": "2024-01-01T00:00:00Z", "seller": w, "buyer": None, "payment": []},
             {"nft": "n1", "time": "2024-01-02T00:00:00Z", "seller": None, "buyer": w, "payment": []},
             {"nft": "n2", "time": "2024-01-03T00:00:00Z", "seller": w, "buyer": x, "payment": []}]
    r = signals.paid_round_trips(sales, w)
    assert r["both_ways"] == []
    assert [b["from_the_same_wallet"] for b in r["bought_back"]] == [False]


def test_a_purchase_from_the_collection_gets_its_marketplace_only_if_the_collection_issued_the_nft(reg):
    # 2026-11-13: a Telegram username bought on a Fragment auction from the collection itself (no seller);
    # the wallet's deals said «не определена» while the NFT history said Fragment. The collection is taken
    # only after it named this NFT by its index: a fake NFT can claim any collection.
    nft = "0:80f1d675d62661b783c9e163c9837d23ba01757f12a201735735ccc509324132"
    checks = json.loads((FIX / "primary_collection_check.json").read_text())["checks"]
    entry = wd._issued_entry({"collection_checks": checks}, nft, reg)
    assert entry is not None and entry.name == "Telegram Usernames" and entry.primary_market == "Fragment"
    fake = "0:" + "f" * 64  # claims the same collection, but the collection names another NFT at that index
    assert wd._issued_entry({"collection_checks": {fake: checks[nft]}}, fake, reg) is None
    assert wd._issued_entry({}, nft, reg) is None  # old bundles: no check, no marketplace guess
