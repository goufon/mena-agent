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
