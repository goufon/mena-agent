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
