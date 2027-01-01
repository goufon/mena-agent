"""Unit tests for ADR-0092 per-trait 30-day real sales verification (`trait_sales_30d` & `unproven_trait_asking_wall`).
Zero live network calls.
"""

from __future__ import annotations

import base64

import pytest
from pytoniq_core import Address, begin_cell

from mena_agent.agent.labels import Labels
from mena_agent.registry import load as load_registry
from mena_agent.tools.gifts.store import GiftStore
from mena_agent.tools.offer import adapters
from mena_agent.tools.offer.analyze import analyze as analyze_offer
from mena_agent.tools.offer.card import card as offer_card
from mena_agent.tools.offer.fetch import _pick_driver_for_30d, _trait_sales_30d

NOW = 1_797_950_000
COLL = "0:" + "c" * 64
SELLER = "0:" + "1" * 64
BUYER = "0:" + "2" * 64
FEE_ADDR = "0:68f3a076d3451a18fd41e05c71b4c020545d46b2757064e65825ded0c49bf02c"


@pytest.fixture(scope="module")
def reg():
    return load_registry()


def _gift_v1_boc(nft: str, seller_nano: int, *, seller: str = SELLER, fee_bps: int = 0) -> str:
    fee_c = begin_cell().store_address(Address(FEE_ADDR)).store_uint(fee_bps, 16).end_cell()
    info_c = (
        begin_cell()
        .store_address(Address(seller))
        .store_address(Address(nft))
        .store_coins(seller_nano)
        .store_uint(1, 64)
        .store_ref(fee_c)
        .end_cell()
    )
    root = begin_cell().store_coins(seller_nano).store_uint(2, 8).store_ref(info_c).end_cell()
    return base64.b64encode(root.to_boc()).decode()


def _seed_store(tmp_path) -> GiftStore:
    store = GiftStore(tmp_path / "gifts.sqlite")
    gifts = []
    for i in range(1, 31):
        # 15 Purple Lilac (numbers 1..15, including palindrome 11), 15 Common (16..30)
        gifts.append({
            "address": f"0:{i:064x}",
            "number": i,
            "model": "Purple Lilac" if i <= 15 else "Common",
            "backdrop": "Malachite" if i % 2 else "Black",
            "symbol": "Star",
        })
    store._put(COLL, gifts)
    return store


def test_trait_sample_addresses_and_sqlite_cache_ttl(tmp_path):
    store = _seed_store(tmp_path)
    try:
        addrs, tot = store.trait_sample_addresses(COLL, kind="model", value="Purple Lilac", limit=5)
        assert tot == 15 and len(addrs) == 5
        assert addrs[0] == f"0:{1:064x}"  # stratified across range

        p_addrs, p_tot = store.trait_sample_addresses(COLL, kind="pattern", value="single_digit", limit=20)
        assert p_tot == 9 and len(p_addrs) == 9

        sample = {
            "trait": "model",
            "value": "Purple Lilac",
            "total": 15,
            "checked": 15,
            "sampled": False,
            "transfers_30d": 12,
            "sales_count": 3,
            "min_nano": 8 * 10**9,
            "median_nano": 10 * 10**9,
            "max_nano": 14 * 10**9,
            "last_sale_ts": NOW - 86400,
        }
        store.save_trait_sales_30d(COLL, "model", "Purple Lilac", sample, now=lambda: float(NOW))
        hit = store.get_trait_sales_30d(COLL, "model", "Purple Lilac", max_age_s=3600, now=lambda: float(NOW + 1800))
        assert hit is not None and hit["sales_count"] == 3 and hit["max_nano"] == 14 * 10**9 and hit["cached"] is True

        miss = store.get_trait_sales_30d(COLL, "model", "Purple Lilac", max_age_s=3600, now=lambda: float(NOW + 7200))
        assert miss is None
    finally:
        store.close()


def test_trait_sales_30d_collector_filters_cancellations_and_caches(reg, tmp_path):
    store = _seed_store(tmp_path)
    try:
        gift_v1_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "gift_v1")
        nft1 = f"0:{1:064x}"
        nft2 = f"0:{2:064x}"
        nft3 = f"0:{3:064x}"
        c_sale1 = "0:" + "a" * 64
        c_sale2 = "0:" + "b" * 64
        c_cancel = "0:" + "d" * 64

        calls = {"transfers": 0}

        class _FakeTC:
            def get(self, path: str, params=None):
                if path == "/nft/transfers":
                    calls["transfers"] += 1
                    return {
                        "nft_transfers": [
                            # Confirmed sale #1: 14 GRAM (new_owner = BUYER != SELLER)
                            {"nft_address": nft1.upper(), "old_owner": c_sale1.upper(), "new_owner": BUYER.upper(), "transaction_now": NOW - 5 * 86400},
                            # Confirmed sale #2: 10 GRAM
                            {"nft_address": nft2.upper(), "old_owner": c_sale2.upper(), "new_owner": BUYER.upper(), "transaction_now": NOW - 10 * 86400},
                            # Seller cancellation: returned to SELLER -> MUST NOT count as sale!
                            {"nft_address": nft3.upper(), "old_owner": c_cancel.upper(), "new_owner": SELLER.upper(), "transaction_now": NOW - 2 * 86400},
                        ]
                    }
                if path == "/accountStates":
                    inc_boc = any(k == "include_boc" and v == "true" for k, v in (params or []))
                    if not inc_boc:
                        return {
                            "accounts": [
                                {"address": c_sale1.upper(), "code_hash": gift_v1_hash},
                                {"address": c_sale2.upper(), "code_hash": gift_v1_hash},
                                {"address": c_cancel.upper(), "code_hash": gift_v1_hash},
                            ]
                        }
                    return {
                        "accounts": [
                            {"address": c_sale1.upper(), "data_boc": _gift_v1_boc(nft1, 14 * 10**9)},
                            {"address": c_sale2.upper(), "data_boc": _gift_v1_boc(nft2, 10 * 10**9)},
                            {"address": c_cancel.upper(), "data_boc": _gift_v1_boc(nft3, 99 * 10**9)},
                        ]
                    }
                return {}

        res = _trait_sales_30d(_FakeTC(), store, reg, COLL, "model", "Purple Lilac", now_ts=NOW)
        assert res is not None
        assert res["sales_count"] == 2
        assert res["min_nano"] == 10 * 10**9
        assert res["median_nano"] == 12 * 10**9
        assert res["max_nano"] == 14 * 10**9
        assert res["last_sale_ts"] == NOW - 5 * 86400
        assert calls["transfers"] == 1

        # Second call hits SQLite cache (0 extra Toncenter calls!)
        res2 = _trait_sales_30d(_FakeTC(), store, reg, COLL, "model", "Purple Lilac", now_ts=NOW + 60)
        assert res2 is not None and res2["cached"] is True and calls["transfers"] == 1
    finally:
        store.close()


def _make_offer_bundle(nft: str, *, driver_sales_30d: dict | None) -> dict:
    return {
        "fetched_at": NOW,
        "offer": adapters.from_sale(nft, str(15 * 10**9), seller=SELLER, platform="fragment"),
        "wallets": {"wallets": [], "links": [], "paid_cycles": [], "round_trips": {}, "errors": []},
        "nft_order": [nft],
        "nft_batch": {
            nft: {
                "address": nft,
                "owner": SELLER,
                "real_owner": SELLER,
                "on_sale": True,
                "collection_address": COLL,
                "name": "Lush Bouquets #38714",
            }
        },
        "sbt_flags": {nft: False},
        "deep_nfts": {},
        "jetton_order": [],
        "jettons": {},
        "jetton_balances": {},
        "contract_state": None,
        "gift_floors": {
            nft: {
                "nft": nft,
                "collection": "Lush Bouquets",
                "traits": {"model": "Purple Lilac", "backdrop": "Malachite"},
                "checked": 108,
                "total": 108,
                "sampled": False,
                "on_sale_priced": 13,
                "min_nano": 29_900_000_000,
                "median_nano": 45_000_000_000,
                "excludes_self": True,
                "model_floor": {
                    "model": "Purple Lilac",
                    "checked": 108,
                    "total": 108,
                    "sampled": False,
                    "on_sale_priced": 13,
                    "min_nano": 29_900_000_000,
                    "median_nano": 45_000_000_000,
                },
                "collection_floor": {
                    "checked": 8210,
                    "total": 8210,
                    "sampled": False,
                    "on_sale_priced": 320,
                    "min_nano": 10_000_000_000,
                    "source": "listing_index",
                },
                "collection_liquidity": {
                    "liquidity_tier": "high",
                    "sales_per_day": 28.6,
                    "transfers_per_day": 140.0,
                    "confirmed_sales": 8,
                    "cancellations": 2,
                    "new_listings": 15,
                    "buy_to_list_ratio": 0.53,
                    "span_hours": 6.7,
                    # Unrelated 425 GRAM outlier that previously masked asking_above_recent_sales!
                    "recent_sales_count": 8,
                    "recent_sale_min_nano": 10 * 10**9,
                    "recent_sale_median_nano": 11_250_000_000,
                    "recent_sale_max_nano": 425 * 10**9,
                },
                **({"driver_sales_30d": driver_sales_30d} if driver_sales_30d is not None else {}),
            }
        },
        "limits": {"max_deep_nfts": 5, "max_deep_jettons": 5, "gift_floor_sample": 200},
        "errors": [],
    }


def test_unproven_trait_asking_wall_signal_and_card_rendering(reg):
    nft = f"0:{1:064x}"
    # Confirm _pick_driver_for_30d selects model Purple Lilac (29.9) EVEN WHEN a thin symbol (53) & non-rare backdrop (35) sit higher!
    base_guide = _make_offer_bundle(nft, driver_sales_30d=None)["gift_floors"][nft]
    base_guide["backdrop_floor"] = {"backdrop": "Malachite", "checked": 70, "total": 70, "sampled": False, "on_sale_priced": 6, "min_nano": 35_000_000_000}
    base_guide["symbol_floor"] = {"symbol": "French Fries", "checked": 34, "total": 34, "sampled": False, "on_sale_priced": 2, "min_nano": 53_000_000_000}
    assert _pick_driver_for_30d(base_guide) == ("model", "Purple Lilac", 29_900_000_000)

    # Case 1: Real Lush Bouquets #38714 scenario — 30d max 14 GRAM << 29.9 GRAM asking wall (despite 425 GRAM collection outlier!)
    res_wall = analyze_offer(
        _make_offer_bundle(
            nft,
            driver_sales_30d={
                "trait": "model",
                "value": "Purple Lilac",
                "window_days": 30,
                "total": 108,
                "checked": 108,
                "sampled": False,
                "transfers_30d": 71,
                "sales_count": 3,
                "min_nano": 7_890_000_000,
                "median_nano": 9_600_000_000,
                "max_nano": 14_000_000_000,
                "last_sale_ts": NOW - 16 * 86400,
            },
        ),
        reg,
    )
    codes = {s["code"] for s in res_wall["signals"]}
    assert "asking_above_recent_sales" not in codes  # masked by 425 GRAM outlier!
    assert "unproven_trait_asking_wall" in codes  # caught by per-trait 30d check!
    card_wall = "\n".join(offer_card(res_wall, Labels()))
    assert "Продажи драйвера (модель Purple Lilac) за 30д (108/108 шт.): 3 покупок, медиана 9.6 GRAM (диапазон 7.89–14 GRAM" in card_wall

    # Case 2: Zero confirmed sales in 30 days -> unproven_trait_asking_wall fires!
    res_zero = analyze_offer(
        _make_offer_bundle(
            nft,
            driver_sales_30d={
                "trait": "model",
                "value": "Purple Lilac",
                "window_days": 30,
                "total": 108,
                "checked": 108,
                "sampled": False,
                "transfers_30d": 5,
                "sales_count": 0,
            },
        ),
        reg,
    )
    assert "unproven_trait_asking_wall" in {s["code"] for s in res_zero["signals"]}
    assert "0 подтверждённых покупок" in "\n".join(offer_card(res_zero, Labels()))

    # Case 3: Confirmed 30-day sales AT the asking wall (median 26, max 28 vs 29.9 GRAM) -> NO false alarm!
    res_ok = analyze_offer(
        _make_offer_bundle(
            nft,
            driver_sales_30d={
                "trait": "model",
                "value": "Purple Lilac",
                "window_days": 30,
                "total": 108,
                "checked": 108,
                "sampled": False,
                "transfers_30d": 20,
                "sales_count": 4,
                "min_nano": 22_000_000_000,
                "median_nano": 26_000_000_000,
                "max_nano": 28_000_000_000,
                "last_sale_ts": NOW - 3 * 86400,
            },
        ),
        reg,
    )
    assert "unproven_trait_asking_wall" not in {s["code"] for s in res_ok["signals"]}

    # Case 4: Intra-model outlier (Run #9 Hypno Lollipops Hysteria: 6 sales, median 7.375, p75 8.1, max 48, asking 29.9)
    # Ordinary backdrop (Malachite) -> MUST fire median_outlier warning with both median and p75!
    res_outlier = analyze_offer(
        _make_offer_bundle(
            nft,
            driver_sales_30d={
                "trait": "model",
                "value": "Purple Lilac",
                "window_days": 30,
                "total": 108,
                "checked": 108,
                "sampled": False,
                "transfers_30d": 30,
                "sales_count": 6,
                "min_nano": 6_300_000_000,
                "median_nano": 7_375_000_000,
                "p75_nano": 8_100_000_000,
                "max_nano": 48_000_000_000,
                "last_sale_ts": NOW - 4 * 86400,
            },
        ),
        reg,
    )
    out_sigs = [s for s in res_outlier["signals"] if s["code"] == "unproven_trait_asking_wall"]
    assert len(out_sigs) == 1
    assert out_sigs[0]["evidence"]["reason"] == "median_outlier"
    assert out_sigs[0]["evidence"]["sales_30d_p75_gram"] == "8.1"
    assert "7.375" in out_sigs[0]["text"] and "p75 8.1" in out_sigs[0]["text"] and "48" in out_sigs[0]["text"]
    card_out = "\n".join(offer_card(res_outlier, Labels()))
    assert "медиана 7.375 GRAM, p75 8.1 GRAM (диапазон 6.3–48 GRAM" in card_out

    # Case 5: Same intra-model outlier, BUT our NFT itself has rare Black backdrop -> NO false alarm!
    bundle_black = _make_offer_bundle(
        nft,
        driver_sales_30d={
            "trait": "model",
            "value": "Purple Lilac",
            "window_days": 30,
            "total": 108,
            "checked": 108,
            "sampled": False,
            "transfers_30d": 30,
            "sales_count": 6,
            "min_nano": 6_300_000_000,
            "median_nano": 7_375_000_000,
            "max_nano": 48_000_000_000,
            "last_sale_ts": NOW - 4 * 86400,
        },
    )
    bundle_black["gift_floors"][nft]["traits"]["backdrop"] = "Black"
    res_black = analyze_offer(bundle_black, reg)
    assert "unproven_trait_asking_wall" not in {s["code"] for s in res_black["signals"]}


def test_instant_sell_collection_scan_paginates_past_first_100_messages(reg, tmp_path):
    """Regression test for Snoop Doggs bug: active 10+ TON bids at msg_idx 213 must NOT be missed by limit=50."""
    from mena_agent.tools.market.fetch import collect_instant_sell

    sd = reg.collection_by_name("Snoop Doggs")
    assert sd is not None
    offsets_seen: list[int] = []

    class _PagedTC:
        def get(self, path: str, params=None):
            pm = dict(params or [])
            if path == "/messages" and pm.get("body_hash"):
                off = int(pm.get("offset") or 0)
                offsets_seen.append(off)
                if off == 0:
                    return {"messages": [{"destination": f"0:{i:064x}"} for i in range(1, 101)]}
                if off == 100:
                    return {"messages": [{"destination": f"0:{i:064x}"} for i in range(101, 201)]}
                if off == 200:
                    return {"messages": [{"destination": f"0:{i:064x}"} for i in range(201, 225)]}
                return {"messages": []}
            if path in ("/messages", "/transactions"):
                return {"messages": [], "transactions": []}
            if path == "/accountStates":
                return {"accounts": []}
            return {}

    store = GiftStore(tmp_path / "empty_gifts.sqlite")
    try:
        res = collect_instant_sell(_PagedTC(), reg, collection_address=sd.address, marketplace="getgems", store=store)
    finally:
        store.close()
    assert offsets_seen == [0, 100, 200]
    assert res["scanned_contracts"] == 224


def test_two_sample_spread_guard_and_median_outlier_entry_hint(reg):
    """Run #11 regressions:
    1) 2-sale outlier spread (e.g. Record Players palindrome [17.94, 149.99], median=83.965)
       must raise `two_sample_spread` with ordinary model fallback hint.
    2) `median_outlier` text must clarify that entries >= 15% below median remain viable (e.g. #108 Pixel Bloom).
    """
    nft = f"0:{1:064x}"
    bundle_2s = _make_offer_bundle(
        nft,
        driver_sales_30d={
            "trait": "pattern",
            "value": "palindrome",
            "window_days": 30,
            "total": 53,
            "checked": 53,
            "sampled": False,
            "transfers_30d": 12,
            "sales_count": 2,
            "min_nano": 17_940_000_000,
            "median_nano": 83_965_000_000,
            "max_nano": 149_990_000_000,
            "last_sale_ts": NOW - 86400,
        },
    )
    bundle_2s["gift_floors"][nft]["pattern_floor"] = {
        "pattern": "palindrome",
        "checked": 53,
        "total": 53,
        "sampled": False,
        "on_sale_priced": 17,
        "min_nano": 50_000_000_000,
        "median_nano": 119_000_000_000,
    }
    res_2s = analyze_offer(bundle_2s, reg)
    sigs_2s = [s for s in res_2s["signals"] if s["code"] == "unproven_trait_asking_wall"]
    assert len(sigs_2s) == 1
    assert sigs_2s[0]["evidence"]["reason"] == "two_sample_spread"
    assert "17.94" in sigs_2s[0]["text"] and "149.99" in sigs_2s[0]["text"]
    assert "Purple Lilac" in sigs_2s[0]["text"] and "rare_hold" in sigs_2s[0]["text"]

    # Tight 2-sale range ([28, 32] vs asking 29.9) must NOT trigger two_sample_spread
    res_tight = analyze_offer(
        _make_offer_bundle(
            nft,
            driver_sales_30d={
                "trait": "model",
                "value": "Purple Lilac",
                "window_days": 30,
                "total": 108,
                "checked": 108,
                "sampled": False,
                "transfers_30d": 10,
                "sales_count": 2,
                "min_nano": 28_000_000_000,
                "median_nano": 30_000_000_000,
                "max_nano": 32_000_000_000,
                "last_sale_ts": NOW - 86400,
            },
        ),
        reg,
    )
    assert "unproven_trait_asking_wall" not in {s["code"] for s in res_tight["signals"]}

    # median_outlier hint clarifies entries below median remain allowed (Run #11 #108 Pixel Bloom)
    res_med = analyze_offer(
        _make_offer_bundle(
            nft,
            driver_sales_30d={
                "trait": "model",
                "value": "Purple Lilac",
                "window_days": 30,
                "total": 95,
                "checked": 90,
                "sampled": True,
                "transfers_30d": 15,
                "sales_count": 3,
                "min_nano": 14_000_000_000,
                "median_nano": 14_000_000_000,
                "max_nano": 48_000_000_000,
                "last_sale_ts": NOW - 86400,
            },
        ),
        reg,
    )
    med_sigs = [s for s in res_med["signals"] if s["code"] == "unproven_trait_asking_wall"]
    assert len(med_sigs) == 1 and med_sigs[0]["evidence"]["reason"] == "median_outlier"
    assert "вход/Watchlist возможен по медиане" in med_sigs[0]["text"]


def test_auction_instant_sell_floor_enables_arb_even_in_low_liquidity(reg):
    """Owner strategy: an auction priced below a live collection-wide Instant Sell bid (with +2h expiry
    buffer & open slots) has a guaranteed instant exit even in low-liquidity / low-volatility collections."""
    from mena_agent.tools.offer.fetch import _collection_instant_sell_floor

    sd = reg.collection_by_name("Evil Eyes")
    assert sd is not None
    gg_v1_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "collection_offer" and cc.version == "v1")
    gg_mp = "0:584ee61b2dff0837116d0fcb5078d93964bcbe9c05fd6a141b1bfca5d6a43e18"
    fee_gg = "0:bee7a3d7b8c06f9552032c3880a56a74b702ad8b224f42bfb1ac1c33bd719080"

    def _gg_boc(price_nano: int, *, filled: int, total: int, complete: bool, finish_at: int) -> str:
        addrs = begin_cell().store_address(Address(gg_mp)).store_address(Address(BUYER)).store_address(Address(sd.address)).end_cell()
        fees = (
            begin_cell()
            .store_address(Address(fee_gg)).store_uint(2, 32).store_uint(100, 32)
            .store_address(Address(SELLER)).store_uint(0, 32).store_uint(100, 32)
            .end_cell()
        )
        empty = begin_cell().end_cell()
        root = (
            begin_cell()
            .store_uint(1 if complete else 0, 1)
            .store_uint(NOW - 3600, 32)
            .store_uint(finish_at, 32)
            .store_ref(addrs)
            .store_coins(price_nano)
            .store_ref(fees)
            .store_ref(empty)
            .store_uint(1, 256)
            .store_ref(empty)
            .store_coins(price_nano * total)
            .store_uint(filled, 64)
            .store_uint(total, 64)
            .end_cell()
        )
        return base64.b64encode(root.to_boc()).decode()

    c_top = "0:" + "e" * 64
    c_sec = "0:" + "f" * 64
    c_done = "0:" + "9" * 64
    auc_end = NOW + 4 * 3600

    class _FakeTC:
        def get(self, path: str, params=None):
            if path == "/messages":
                return {"messages": [{"destination": c_top.upper()}, {"destination": c_sec.upper()}, {"destination": c_done.upper()}]}
            if path == "/accountStates":
                return {
                    "accounts": [
                        {"address": c_top.upper(), "code_hash": gg_v1_hash, "data_boc": _gg_boc(14 * 10**9, filled=1, total=4, complete=False, finish_at=auc_end + 86400)},
                        {"address": c_sec.upper(), "code_hash": gg_v1_hash, "data_boc": _gg_boc(12 * 10**9, filled=0, total=2, complete=False, finish_at=auc_end + 86400)},
                        {"address": c_done.upper(), "code_hash": gg_v1_hash, "data_boc": _gg_boc(25 * 10**9, filled=1, total=1, complete=True, finish_at=auc_end + 86400)},
                    ]
                }
            return {}

    isf = _collection_instant_sell_floor(_FakeTC(), reg, sd.address, now_ts=NOW)
    assert isf is not None
    assert isf["contract"] == c_top
    assert isf["top_bid_nano"] == 14 * 10**9
    # 14 * 0.98 - 0.35 = 13.37 GRAM
    assert isf["instant_net_nano"] == 13_370_000_000
    assert isf["second_bid_nano"] == 12 * 10**9
    assert isf["remaining_slots"] == 3 and isf["active_bids_count"] == 2

    # Feed into low-liquidity auction at 10 GRAM (< safe_max_bid ~12.70 GRAM)
    nft = f"0:{7:064x}"
    auc_offer = adapters.from_auction(nft, str(10 * 10**9), seller=SELLER, platform="fragment")
    auc_offer["expires_at"] = "2026-12-26T20:00:00Z"
    bundle = _make_offer_bundle(nft, driver_sales_30d=None)
    bundle["offer"] = auc_offer
    bundle["gift_floors"][nft]["collection"] = "Evil Eyes"
    bundle["gift_floors"][nft]["collection_liquidity"] = {
        "sales_per_day": 0.5,
        "transfers_per_day": 5.0,
        "confirmed_sales": 1,
        "cancellations": 0,
        "new_listings": 2,
        "span_hours": 48,
    }
    bundle["gift_floors"][nft]["instant_sell_floor"] = isf
    # Ensure finish_at covers auc_offer expires_at (+2h)
    isf["finish_at"] = 1_800_000_000
    res = analyze_offer(bundle, reg)
    g_isf = res["nfts"][0]["gift_price_guide"]["instant_sell_floor"]
    assert g_isf["covers_auction_end"] is True
    assert g_isf["arb_viable"] is True
    assert g_isf["instant_net_gram"] == "13.37"
    assert c_top in res["roles"].get("коллекционный оффер", [])
    liq_sig = next(s for s in res["signals"] if s["code"] == "low_collection_liquidity")
    assert liq_sig["evidence"]["instant_sell_arb_viable"] is True
    assert "арбитраж аукциона" in liq_sig["text"]
    txt = "\n".join(offer_card(res, Labels()))
    assert "Instant Sell пол Evil Eyes" in txt and "арбитраж аукциона до" in txt

    # If Instant Sell expires BEFORE auction_end + 2h -> NOT arb_viable!
    isf_short = dict(isf, finish_at=1_798_315_200)  # earlier than 2026-12-26T20:00Z + 2h
    bundle["gift_floors"][nft]["instant_sell_floor"] = isf_short
    res_short = analyze_offer(bundle, reg)
    g_short = res_short["nfts"][0]["gift_price_guide"]["instant_sell_floor"]
    assert g_short["covers_auction_end"] is False and g_short["arb_viable"] is False


def test_instant_sell_floor_prefers_covering_bid_over_higher_short_expiry_bid(reg, tmp_path):
    """Regression (#172 Snoop Cigars): a newer short-expiry higher bid (26.9 ending before auction_end + 2h)
    must NOT shadow a valid covering bid beneath it (26.24 ending after auction_end + 2h)."""
    from mena_agent.chain.units import INSTANT_SELL_AUCTION_BUFFER_S
    from mena_agent.sqlite_util import write_tx
    from mena_agent.tools.offer.fetch import (
        _collection_instant_sell_floor,
        _extract_auction_end_ts,
        collect as collect_offer,
    )
    from tests.test_auction_and_offer_data import _auction_v4r1_boc
    from tests.test_fragment_data import make_telemint_boc

    sd = reg.collection_by_name("Snoop Cigars") or reg.collection_by_name("Evil Eyes")
    assert sd is not None
    gg_v1_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "collection_offer" and cc.version == "v1")
    tm_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "telemint" and cc.version == "gifts_v2")
    auc_v4_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "auction" and cc.version == "v4r1")
    gg_mp = "0:584ee61b2dff0837116d0fcb5078d93964bcbe9c05fd6a141b1bfca5d6a43e18"
    fee_gg = "0:bee7a3d7b8c06f9552032c3880a56a74b702ad8b224f42bfb1ac1c33bd719080"

    def _gg_boc(price_nano: int, *, finish_at: int) -> str:
        addrs = begin_cell().store_address(Address(gg_mp)).store_address(Address(BUYER)).store_address(Address(sd.address)).end_cell()
        fees = (
            begin_cell()
            .store_address(Address(fee_gg)).store_uint(2, 32).store_uint(100, 32)
            .store_address(Address(SELLER)).store_uint(0, 32).store_uint(100, 32)
            .end_cell()
        )
        empty = begin_cell().end_cell()
        root = (
            begin_cell()
            .store_uint(0, 1)
            .store_uint(NOW - 3600, 32)
            .store_uint(finish_at, 32)
            .store_ref(addrs)
            .store_coins(price_nano)
            .store_ref(fees)
            .store_ref(empty)
            .store_uint(1, 256)
            .store_ref(empty)
            .store_coins(price_nano)
            .store_uint(0, 64)
            .store_uint(1, 64)
            .end_cell()
        )
        return base64.b64encode(root.to_boc()).decode()

    auc_end = NOW + 5 * 86400
    min_fin = auc_end + INSTANT_SELL_AUCTION_BUFFER_S
    c_short_high = "0:" + "1" * 64   # 26.9 GRAM, expires in 2d (< auc_end + 2h)
    c_cover_best = "0:" + "2" * 64   # 26.24 GRAM, expires in 7d (>= auc_end + 2h)
    c_cover_2nd = "0:" + "3" * 64    # 25.00 GRAM, expires in 8d (>= auc_end + 2h)
    c_perp = "0:" + "4" * 64         # 20.00 GRAM, perpetual (finish_at=0 -> None)
    c_tie_long = "0:" + "5" * 64     # 26.24 GRAM, expires in 9d (same price as c_cover_best, longer expiry)

    class _FakeTC:
        def __init__(self, accounts):
            self._accounts = accounts

        def get(self, path: str, params=None):
            if path == "/messages":
                return {"messages": [{"destination": a["address"]} for a in self._accounts]}
            if path == "/accountStates":
                return {"accounts": self._accounts}
            return {}

    accs_mixed = [
        {"address": c_short_high.upper(), "code_hash": gg_v1_hash, "data_boc": _gg_boc(26_900_000_000, finish_at=NOW + 2 * 86400)},
        {"address": c_cover_best.upper(), "code_hash": gg_v1_hash, "data_boc": _gg_boc(26_240_000_000, finish_at=NOW + 7 * 86400)},
        {"address": c_cover_2nd.upper(), "code_hash": gg_v1_hash, "data_boc": _gg_boc(25_000_000_000, finish_at=NOW + 8 * 86400)},
    ]
    cache: dict = {}
    # 1. With min_finish_ts -> selects covering 26.24 (not short-expiry 26.9!), second_bid is covering 25.00
    isf_cov = _collection_instant_sell_floor(_FakeTC(accs_mixed), reg, sd.address, now_ts=NOW, min_finish_ts=min_fin, cache=cache)
    assert isf_cov is not None
    assert isf_cov["contract"] == c_cover_best
    assert isf_cov["top_bid_nano"] == 26_240_000_000
    assert isf_cov["second_bid_nano"] == 25_000_000_000
    assert isf_cov["active_bids_count"] == 3 and isf_cov["covering_bids_count"] == 2

    # 2. Deterministic tie-breaker: on identical price/net, prefers longer expiry (and perpetual over finite)
    accs_tie = [
        {"address": c_cover_best.upper(), "code_hash": gg_v1_hash, "data_boc": _gg_boc(26_240_000_000, finish_at=NOW + 7 * 86400)},
        {"address": c_tie_long.upper(), "code_hash": gg_v1_hash, "data_boc": _gg_boc(26_240_000_000, finish_at=NOW + 9 * 86400)},
    ]
    isf_tie = _collection_instant_sell_floor(_FakeTC(accs_tie), reg, sd.address, now_ts=NOW, min_finish_ts=min_fin)
    assert isf_tie is not None and isf_tie["contract"] == c_tie_long

    # 3. Only 1 covering bid + 1 higher non-covering bid -> must NOT set second_bid_nano > top_bid_nano!
    isf_one = _collection_instant_sell_floor(_FakeTC(accs_mixed[:2]), reg, sd.address, now_ts=NOW, min_finish_ts=min_fin)
    assert isf_one is not None and isf_one["contract"] == c_cover_best
    assert "second_bid_nano" not in isf_one
    assert isf_one["active_bids_count"] == 2 and isf_one["covering_bids_count"] == 1

    # 4. No covering bid -> falls back to highest active bid (26.9) with covering_bids_count=0
    isf_none = _collection_instant_sell_floor(_FakeTC([accs_mixed[0]]), reg, sd.address, now_ts=NOW, min_finish_ts=min_fin)
    assert isf_none is not None and isf_none["contract"] == c_short_high and isf_none["covering_bids_count"] == 0

    # 5. Unknown auction end (perpetual_only=True) -> prefers perpetual bid (finish_at=None) over finite higher bid
    accs_perp = [
        accs_mixed[0],
        {"address": c_perp.upper(), "code_hash": gg_v1_hash, "data_boc": _gg_boc(20_000_000_000, finish_at=0)},
    ]
    isf_perp = _collection_instant_sell_floor(_FakeTC(accs_perp), reg, sd.address, now_ts=NOW, perpetual_only=True)
    assert isf_perp is not None and isf_perp["contract"] == c_perp and isf_perp["finish_at"] is None
    assert isf_perp["covering_bids_count"] == 1

    # 6. Cache key isolates different min_finish_ts calls on the same collection
    isf_unc = _collection_instant_sell_floor(_FakeTC(accs_mixed), reg, sd.address, now_ts=NOW, cache=cache)
    assert isf_unc is not None and isf_unc["contract"] == c_short_high

    # 7. _extract_auction_end_ts across all Fragment, Getgems, and offer.expires_at branches
    nft = f"0:{8:064x}"
    auc_offer = adapters.from_auction(nft, str(20 * 10**9), seller=SELLER, contract=nft, platform="fragment")
    auc_offer_short_exp = dict(auc_offer, expires_at="2026-12-26T15:00:00Z")
    st_active = {"status": "active", "code_hash": tm_hash, "data_boc": make_telemint_boc(owner=SELLER, max_bid=0, end_time=auc_end)}
    assert _extract_auction_end_ts(auc_offer, st_active, reg, now_ts=NOW) == auc_end
    st_unstarted = {"status": "active", "code_hash": tm_hash, "data_boc": make_telemint_boc(owner=SELLER, max_bid=0, last_bidder=None, last_bid=0, end_time=604800)}
    assert _extract_auction_end_ts(auc_offer_short_exp, st_unstarted, reg, now_ts=NOW) == NOW + 604800
    st_dur_only = {"status": "active", "code_hash": tm_hash, "data_boc": make_telemint_boc(owner=SELLER, max_bid=0, last_bidder=None, last_bid=0, end_time=0, duration=86400)}
    assert _extract_auction_end_ts(auc_offer_short_exp, st_dur_only, reg, now_ts=NOW) == NOW + 86400
    st_bn = {"status": "active", "code_hash": tm_hash, "data_boc": make_telemint_boc(owner=SELLER, initial_min_bid=20 * 10**9, min_bid=20 * 10**9, max_bid=20 * 10**9, last_bidder=None, last_bid=0, end_time=604800)}
    assert _extract_auction_end_ts(auc_offer_short_exp, st_bn, reg, now_ts=NOW) is None
    st_idle = {"status": "active", "code_hash": tm_hash, "data_boc": make_telemint_boc(owner=SELLER, has_auction=False)}
    assert _extract_auction_end_ts(auc_offer_short_exp, st_idle, reg, now_ts=NOW) is None
    st_missing_boc = {"status": "active", "code_hash": tm_hash, "data_boc": None}
    assert _extract_auction_end_ts(auc_offer_short_exp, st_missing_boc, reg, now_ts=NOW) is None
    # Getgems auction branches
    st_gg_act = {"status": "active", "code_hash": auc_v4_hash, "data_boc": _auction_v4r1_boc(end_time=auc_end)}
    assert _extract_auction_end_ts(auc_offer, st_gg_act, reg, now_ts=NOW) == auc_end
    st_gg_rel = {"status": "active", "code_hash": auc_v4_hash, "data_boc": _auction_v4r1_boc(last_bid=0, end_time=604800)}
    assert _extract_auction_end_ts(auc_offer_short_exp, st_gg_rel, reg, now_ts=NOW) == NOW + 604800
    st_gg_zero = {"status": "active", "code_hash": auc_v4_hash, "data_boc": _auction_v4r1_boc(last_bid=0, end_time=0)}
    assert _extract_auction_end_ts(auc_offer_short_exp, st_gg_zero, reg, now_ts=NOW) is None
    st_gg_noboc = {"status": "active", "code_hash": auc_v4_hash, "data_boc": ""}
    assert _extract_auction_end_ts(auc_offer_short_exp, st_gg_noboc, reg, now_ts=NOW) is None
    # offer["expires_at"] fallback (UTC Z, naive UTC, malformed, sub-2001)
    assert _extract_auction_end_ts(dict(auc_offer, expires_at="2027-01-03T18:28:43Z"), None, reg, now_ts=NOW) == 1799000923
    assert _extract_auction_end_ts(dict(auc_offer, expires_at="2027-01-03T18:28:43"), None, reg, now_ts=NOW) == 1799000923
    assert _extract_auction_end_ts(dict(auc_offer, expires_at="not-a-date"), None, reg, now_ts=NOW) is None
    assert _extract_auction_end_ts(dict(auc_offer, expires_at="1970-01-08T00:00:00Z"), None, reg, now_ts=NOW) is None

    # 8. analyze_offer surfaces covering_bids_count (2, 1, 0), enforces on-chain duration precedence over expires_at,
    #    and fails closed on sub-2001 offer["expires_at"]
    for isf_case, expect_cov_n in ((isf_cov, 2), (isf_one, 1), (isf_none, 0)):
        b_c = _make_offer_bundle(nft, driver_sales_30d=None)
        b_c["offer"] = dict(auc_offer, expires_at="2026-12-31T12:00:00Z")
        b_c["fetched_at"] = NOW
        b_c["gift_floors"][nft]["collection"] = sd.name
        b_c["gift_floors"][nft]["instant_sell_floor"] = isf_case
        r_c = analyze_offer(b_c, reg)
        assert r_c["nfts"][0]["gift_price_guide"]["instant_sell_floor"]["covering_bids_count"] == expect_cov_n

    # On-chain unstarted 7d duration must beat a shorter caller-supplied expires_at!
    b_prec = _make_offer_bundle(nft, driver_sales_30d=None)
    b_prec["offer"] = dict(auc_offer, expires_at="2026-12-26T15:00:00Z")
    b_prec["fetched_at"] = NOW
    b_prec["contract_state"] = {"address": nft, **st_unstarted}
    b_prec["gift_floors"][nft]["collection"] = sd.name
    b_prec["gift_floors"][nft]["instant_sell_floor"] = isf_none  # expires in 2d (< 7d duration!)
    r_prec = analyze_offer(b_prec, reg)
    g_prec = r_prec["nfts"][0]["gift_price_guide"]["instant_sell_floor"]
    assert g_prec["covers_auction_end"] is False and g_prec["arb_viable"] is False

    # Sub-2001 offer["expires_at"] must fail closed (covers_auction_end=False)
    b_sub = _make_offer_bundle(nft, driver_sales_30d=None)
    b_sub["offer"] = dict(auc_offer, expires_at="1970-01-08T00:00:00Z")
    b_sub["fetched_at"] = NOW
    b_sub["gift_floors"][nft]["collection"] = sd.name
    b_sub["gift_floors"][nft]["instant_sell_floor"] = isf_none
    r_sub = analyze_offer(b_sub, reg)
    assert r_sub["nfts"][0]["gift_price_guide"]["instant_sell_floor"]["covers_auction_end"] is False

    # 9. End-to-end collect() -> analyze() wiring with real GiftStore and mixed short-expiry + covering bids
    with GiftStore(tmp_path / "e2e_isf.sqlite") as store:
        cid = store._collection_id(sd.address)
        with write_tx(store._db):
            store._db.execute("UPDATE collection SET synced_at=?, full_at=?, gifts=10 WHERE id=?", (float(NOW), float(NOW), cid))
            m_id = store._trait_id("model", "Hot Rod")
            b_id = store._trait_id("backdrop", "Blue")
            s_id = store._trait_id("symbol", "Star")
            nft_blob = bytes.fromhex(nft.split(":")[1])
            store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (nft_blob, cid, 55115, m_id, b_id, s_id))
            for i in range(1, 5):
                rb = bytes.fromhex(f"{100+i:064x}")
                store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (rb, cid, 100 + i, m_id, b_id, s_id))
                store._db.execute(
                    "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) "
                    "VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                    (rb, cid, f"0:{200+i:064x}", (26 + i) * 10**9, float(NOW)),
                )
            store._db.execute("INSERT INTO listing_sync VALUES (?,?,?,?,?,?,?)", (cid, float(NOW), float(NOW), 10, 4, 4, 26 * 10**9))

        auc_boc_live = make_telemint_boc(
            collection=sd.address, owner=SELLER, beneficiary=SELLER,
            initial_min_bid=20 * 10**9, min_bid=21 * 10**9, max_bid=50 * 10**9,
            last_bidder=BUYER, last_bid=20 * 10**9, end_time=auc_end,
        )

        class _E2ETC:
            def get(self, path: str, params=None):
                p = dict(params or [])
                if path == "/nft/items":
                    return {"nft_items": [{
                        "address": nft.upper(), "owner_address": SELLER.upper(),
                        "collection_address": sd.address.upper(),
                        "metadata": {"name": f"{sd.name} #55115"},
                    }]}
                if path == "/accountStates":
                    req_addrs = [v for k, v in (params or []) if k == "address"]
                    out_accs = []
                    for ra in req_addrs:
                        if ra == nft.upper():
                            out_accs.append({"address": nft.upper(), "status": "active", "code_hash": tm_hash, "data_boc": auc_boc_live})
                        else:
                            for a in accs_mixed:
                                if a["address"] == ra:
                                    out_accs.append({"status": "active", "balance": str(30 * 10**9), **a})
                    return {"accounts": out_accs}
                if path == "/messages" and p.get("body_hash"):
                    return {"messages": [{"destination": a["address"]} for a in accs_mixed]}
                return {}

            def post(self, path: str, body=None):
                return {"exit_code": 11, "stack": []}

        bundle_e2e = collect_offer(
            _E2ETC(),
            auc_offer,
            reg,
            store=store,
            now=NOW,
            wallets_fn=lambda *a, **k: {"wallets": [], "links": [], "paid_cycles": [], "round_trips": {}, "errors": []},
            nft_fn=lambda *a, **k: {"totals": {}, "sales": [], "signals": {}, "collection": {}},
        )
        res_e2e = analyze_offer(bundle_e2e, reg)
        g_e2e = res_e2e["nfts"][0]["gift_price_guide"]["instant_sell_floor"]
        assert g_e2e["contract"] == c_cover_best
        assert g_e2e["top_bid_gram"] == "26.24"
        assert g_e2e["covering_bids_count"] == 2
        assert g_e2e["covers_auction_end"] is True
        assert g_e2e["arb_viable"] is True


