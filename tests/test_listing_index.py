"""Unit tests for the local SQLite active-listings & true-floor index (Stage 2.3). Pure: no network."""

from __future__ import annotations

import base64
import time

import pytest
from pytoniq_core import Address, begin_cell

from mena_agent.registry import load as load_registry
from mena_agent.tools.gifts.store import GiftStore
from mena_agent.tools.offer.fetch import _gift_floor_sample

W1 = "0:" + "1" * 64
W2 = "0:" + "2" * 64
NFT1 = "0:" + "a" * 64
NFT2 = "0:" + "b" * 64
NFT3 = "0:" + "c" * 64
NFT4 = "0:" + "d" * 64
SALE1 = "0:" + "11" * 32
SALE2 = "0:" + "22" * 32
SALE3 = "0:" + "33" * 32


@pytest.fixture(scope="module")
def reg():
    return load_registry()


GETGEMS_MP = "0:584ee61b2dff0837116d0fcb5078d93964bcbe9c05fd6a141b1bfca5d6a43e18"


def _v3r3_sale_boc(price_nano: int, nft: str) -> str:
    fees = begin_cell().store_address(Address(W2)).store_coins(price_nano // 20).store_address(Address(W2)).store_coins(0).end_cell()
    c = (
        begin_cell()
        .store_bit(0)
        .store_uint(1_796_900_000, 32)
        .store_address(Address(GETGEMS_MP))
        .store_address(Address(nft))
        .store_address(Address(W1))
        .store_coins(price_nano)
        .store_ref(fees)
        .end_cell()
    )
    return base64.b64encode(c.to_boc()).decode()


def _meta(addr: str, name: str, model: str, backdrop: str, symbol: str = "Star") -> dict:
    return {
        "token_info": [{
            "name": name,
            "extra": {
                "attributes": [
                    {"trait_type": "Model", "value": model},
                    {"trait_type": "Backdrop", "value": backdrop},
                    {"trait_type": "Symbol", "value": symbol},
                ]
            },
        }]
    }


def test_sync_update_listings_true_floor_model_map_and_zero_network_lookup(tmp_path, reg):
    gift_coll = next(c.address for c in reg.collections.values() if c.gift)
    v3r3_code = next(h for h, c in reg.contract_codes.items() if c.type == "fixprice_sale" and c.version == "v3r3")
    now_ts = time.time()

    class SyncClient:
        def __init__(self, phase: str = "full"):
            self.phase = phase
            self.calls = 0

        def get(self, path, params=None):
            self.calls += 1
            if path == "/nft/items" and self.phase == "full":
                return {
                    "nft_items": [
                        {"address": NFT1.upper(), "owner_address": SALE1.upper(), "real_owner": W1.upper(),
                         "on_sale": True, "sale_contract_address": SALE1.upper(), "last_transaction_lt": "100"},
                        {"address": NFT2.upper(), "owner_address": W1.upper(),
                         "on_sale": False, "last_transaction_lt": "101"},
                        {"address": NFT3.upper(), "owner_address": SALE2.upper(), "real_owner": W2.upper(),
                         "on_sale": True, "sale_contract_address": SALE2.upper(), "last_transaction_lt": "102"},
                        {"address": NFT4.upper(), "owner_address": SALE3.upper(), "real_owner": W2.upper(),
                         "on_sale": True, "sale_contract_address": SALE3.upper(), "last_transaction_lt": "103"},
                    ],
                    "metadata": {
                        NFT1.upper(): _meta(NFT1, "Money Pot #1", "Fishing Net", "Lavender"),
                        NFT2.upper(): _meta(NFT2, "Money Pot #2", "Fishing Net", "Lavender"),
                        NFT3.upper(): _meta(NFT3, "Money Pot #3", "Fishing Net", "Black"),
                        NFT4.upper(): _meta(NFT4, "Money Pot #4", "Plain", "Blue"),
                    },
                }
            if path == "/nft/items" and self.phase == "quick":
                # NFT4 was sold (on_sale=False); NFT2 got listed at 15 GRAM!
                return {
                    "nft_items": [
                        {"address": NFT4.upper(), "owner_address": W1.upper(),
                         "on_sale": False, "last_transaction_lt": "205"},
                        {"address": NFT2.upper(), "owner_address": SALE3.upper(), "real_owner": W1.upper(),
                         "on_sale": True, "sale_contract_address": SALE3.upper(), "last_transaction_lt": "204"},
                    ],
                    "metadata": {
                        NFT4.upper(): _meta(NFT4, "Money Pot #4", "Plain", "Blue"),
                        NFT2.upper(): _meta(NFT2, "Money Pot #2", "Fishing Net", "Lavender"),
                    },
                }
            if path == "/accountStates":
                addrs = [v.lower() for k, v in (params or []) if k == "address"]
                accs = []
                if SALE1 in addrs:
                    accs.append({"address": SALE1.upper(), "status": "active", "code_hash": v3r3_code, "data_boc": _v3r3_sale_boc(25 * 10**9, NFT1)})
                if SALE2 in addrs:
                    accs.append({"address": SALE2.upper(), "status": "active", "code_hash": v3r3_code, "data_boc": _v3r3_sale_boc(9 * 10**9, NFT3)})
                if SALE3 in addrs:
                    price = 3 * 10**9 if self.phase == "full" else 15 * 10**9
                    accs.append({"address": SALE3.upper(), "status": "active", "code_hash": v3r3_code, "data_boc": _v3r3_sale_boc(price, NFT4 if self.phase == "full" else NFT2)})
                return {"accounts": accs}
            raise AssertionError(f"unexpected {path} {params}")

    store = GiftStore(tmp_path / "gifts.sqlite")
    try:
        # 1. Full listing sync
        full = store.sync_listings(SyncClient("full"), gift_coll, reg, now=lambda: now_ts)
        assert full is not None
        assert full["total_gifts"] == 4 and full["on_sale"] == 3 and full["priced"] == 3
        assert full["floor_nano"] == 3 * 10**9  # NFT4 at 3 GRAM!

        # 2. Model price map shows Plain=3 GRAM, Fishing Net=9 GRAM
        mmap = store.model_price_map(gift_coll)
        assert [(m["model"], m["floor_nano"]) for m in mmap] == [
            ("Plain", 3 * 10**9),
            ("Fishing Net", 9 * 10**9),
        ]

        # 3. _gift_floor_sample for NFT1 (listed at 25 GRAM) runs with ZERO network calls & excludes self!
        class NoNet:
            def get(self, *a, **k):
                raise AssertionError("network must not be called when listing index is fresh")

        errors: list[str] = []
        guide = _gift_floor_sample(NoNet(), store, reg, NFT1, gift_coll, sample_limit=50, errors=errors)
        assert errors == [] and guide is not None
        assert guide["source"] == "listing_index" and guide["sampled"] is False
        assert guide["min_nano"] == 9 * 10**9  # model floor (NFT3), NOT self's 25 GRAM!
        assert guide["combo_peers"]["total"] == 1 and guide["combo_peers"]["on_sale_priced"] == 0
        assert guide["collection_floor"]["min_nano"] == 3 * 10**9 and guide["collection_floor"]["sampled"] is False

        # 4. Incremental quick update removes sold NFT4 and adds NFT2 at 15 GRAM
        upd = store.update_listings(SyncClient("quick"), gift_coll, reg, now=lambda: now_ts + 60)
        assert upd is not None and upd["on_sale"] == 3 and upd["priced"] == 3
        assert upd["floor_nano"] == 9 * 10**9  # NFT4 sold, new collection floor is NFT3 at 9 GRAM!

        # Now NFT1 has a combo peer on sale (NFT2 at 15 GRAM) + model floor (9 GRAM) + collection floor (9 GRAM)
        guide2 = _gift_floor_sample(NoNet(), store, reg, NFT1, gift_coll, sample_limit=50, errors=errors)
        assert guide2["traits"] == {"model": "Fishing Net", "backdrop": "Lavender"}
        assert guide2["min_nano"] == 15 * 10**9
        assert guide2["model_floor"]["min_nano"] == 9 * 10**9
        assert guide2["collection_floor"]["min_nano"] == 9 * 10**9
    finally:
        store.close()


def _gift_v1_sale_boc(seller_nano: int, nft: str, seller: str, fee_addr: str, state: int = 1, fee_bps: int = 200) -> str:
    fee_c = begin_cell().store_address(Address(fee_addr)).store_uint(fee_bps, 16).end_cell()
    info_c = (
        begin_cell()
        .store_address(Address(seller))
        .store_address(Address(nft))
        .store_coins(seller_nano)
        .store_uint(42, 64)
        .store_ref(fee_c)
        .end_cell()
    )
    root = begin_cell().store_coins(seller_nano).store_uint(state, 8).store_ref(info_c).end_cell()
    return base64.b64encode(root.to_boc()).decode()


def test_sync_listings_detects_unflagged_gift_v1_sales_and_nft_history_purchase(tmp_path, reg):
    from mena_agent.tools.nft_history.analyze import analyze as analyze_history

    gift_coll = next(c.address for c in reg.collections.values() if c.gift)
    gift_v1_code = next(h for h, c in reg.contract_codes.items() if c.type == "fixprice_sale" and c.version == "gift_v1")
    frag_fee = "0:68f3a076d3451a18fd41e05c71b4c020545d46b2757064e65825ded0c49bf02c"
    sale_addr = "0:" + "44" * 32
    now_ts = time.time()

    # Toncenter /nft/items reports on_sale=False for NFT1 held by gift_v1 contract sale_addr!
    class UnflaggedClient:
        def get(self, path, params=None):
            if path == "/nft/items":
                return {
                    "nft_items": [
                        {"address": NFT1.upper(), "owner_address": sale_addr.upper(), "real_owner": sale_addr.upper(),
                         "on_sale": False, "last_transaction_lt": "500"},
                        {"address": NFT2.upper(), "owner_address": W1.upper(), "real_owner": W1.upper(),
                         "on_sale": False, "last_transaction_lt": "501"},
                    ],
                    "metadata": {
                        NFT1.upper(): _meta(NFT1, "Money Pot #1", "Plain", "Blue"),
                        NFT2.upper(): _meta(NFT2, "Money Pot #2", "Plain", "Blue"),
                    },
                }
            if path == "/accountStates":
                addrs = [v.lower() for k, v in (params or []) if k == "address"]
                inc_boc = any(k == "include_boc" and v == "true" for k, v in (params or []))
                accs = []
                if sale_addr in addrs:
                    acc = {"address": sale_addr.upper(), "status": "active", "code_hash": gift_v1_code}
                    if inc_boc:
                        acc["data_boc"] = _gift_v1_sale_boc(8_127_450_981, NFT1, W1, frag_fee, state=1)
                    accs.append(acc)
                if W1 in addrs:
                    accs.append({"address": W1.upper(), "status": "active", "code_hash": "wallet_code"})
                return {"accounts": accs}
            raise AssertionError(f"unexpected {path} {params}")

    store = GiftStore(tmp_path / "gifts.sqlite")
    try:
        res = store.sync_listings(UnflaggedClient(), gift_coll, reg, now=lambda: now_ts)
        assert res is not None
        assert res["on_sale"] == 1 and res["priced"] == 1
        assert res["floor_nano"] == 8_290_000_000
    finally:
        store.close()

    # Verify nft_history recognizes nft_fixed_sale_create + nft_fixed_sale_purchase (with updated final price 7.99 GRAM!)
    bundle = {
        "nft": NFT1,
        "fetched_at": int(now_ts),
        "errors": [],
        "complete": {"actions": True, "listings": True, "wallet_states": True, "account_states": True},
        "item": {
            "address": NFT1.upper(),
            "collection_address": gift_coll.upper(),
            "owner_address": W2.upper(),
            "index": "1",
        },
        "item_metadata": {},
        "actions": [
            {
                "action_id": "a1", "trace_id": "t1", "type": "nft_transfer", "success": True,
                "start_lt": "100", "end_lt": "100", "end_utime": 1_797_146_556,
                "details": {"nft_item": NFT1.upper(), "old_owner": W1.upper(), "new_owner": sale_addr.upper(), "is_purchase": False},
            },
            {
                "action_id": "a2", "trace_id": "t2", "type": "nft_transfer", "success": True,
                "start_lt": "200", "end_lt": "200", "end_utime": 1_797_236_617,
                "details": {"nft_item": NFT1.upper(), "old_owner": sale_addr.upper(), "new_owner": W2.upper(), "is_purchase": False},
            },
        ],
        "listings": [
            {
                "action_id": "l1", "trace_id": "t1", "type": "nft_fixed_sale_create", "success": True,
                "start_lt": "100", "end_utime": 1_797_146_556,
                "details": {
                    "nft_item": NFT1.upper(), "seller": W1.upper(), "sale": sale_addr.upper(),
                    "price": "8323529412", "fee_amount": "166470588", "fee_address": frag_fee.upper(),
                },
            },
            {
                "action_id": "p1", "trace_id": "t2", "type": "nft_fixed_sale_purchase", "success": True,
                "start_lt": "200", "end_utime": 1_797_236_617,
                "details": {
                    "nft_item": NFT1.upper(), "seller": W1.upper(), "buyer": W2.upper(), "recipient": W2.upper(),
                    "sale": sale_addr.upper(), "price": "7833333334", "fee_amount": "156666666", "fee_address": frag_fee.upper(),
                },
            },
        ],
        "wallet_states": {
            W1.upper(): {"is_wallet": True, "status": "active"},
            W2.upper(): {"is_wallet": True, "status": "active"},
            sale_addr.upper(): {"is_wallet": False, "status": "active"},
        },
        "account_states": {
            sale_addr.upper(): {"status": "active", "code_hash": gift_v1_code},
        },
    }
    hist = analyze_history(bundle, reg)
    assert len(hist["sales"]) == 1
    sale = hist["sales"][0]
    assert sale["seller"] == W1 and sale["buyer"] == W2
    assert sale["marketplace"] == "Fragment"
    assert sale["payment"][0]["minimal_units"] == "7990000000"  # updated final price, NOT initial 8.49!
    assert sale["payment"][0]["exact"] is True
    assert sale["contract"]["known"] is True and sale["contract"]["version"] == "gift_v1"
    assert hist["signals"]["no_royalty_purchases"]["count"] == 0


def test_backdrop_and_symbol_price_drivers_beat_common_model_when_combo_unlisted(tmp_path, reg):
    """Reproduces Money Pot #46682 (Elf Cup / Black / Dagger): combo not on sale, common model (8.9 GRAM),
    rare symbol (16 GRAM), expensive Black backdrop (55 GRAM) -> must pick Black backdrop (55 GRAM, 6.9x)
    as dominant driver and base floor instead of falling back to Elf Cup (8.9 GRAM)."""
    from mena_agent.tools.offer.analyze import analyze as analyze_offer
    from mena_agent.tools.offer.schema import build_offer

    gift_coll = next(c.address for c in reg.collections.values() if c.gift)
    v3r3_code = next(h for h, c in reg.contract_codes.items() if c.type == "fixprice_sale" and c.version == "v3r3")
    now_ts = time.time()

    # 5 gifts:
    # - NFT1: target (Elf Cup / Black / Dagger), unlisted
    # - NFT2: Elf Cup / Blue / Star -> 8.9 GRAM (common model)
    # - NFT3: Plain / Black / Star -> 55 GRAM (expensive Black backdrop!)
    # - NFT4: Plain / Blue / Dagger -> 16 GRAM (rare symbol Dagger)
    # - NFT5: Plain / Blue / Star -> 8 GRAM (collection floor)
    nft5 = "0:" + "e" * 64
    s2 = "0:" + "22" * 32
    s3 = "0:" + "33" * 32
    s4 = "0:" + "44" * 32
    s5 = "0:" + "55" * 32

    class DriverClient:
        def get(self, path, params=None):
            if path == "/nft/items":
                return {
                    "nft_items": [
                        {"address": NFT1.upper(), "owner_address": W1.upper(), "on_sale": False, "last_transaction_lt": "1"},
                        {"address": NFT2.upper(), "owner_address": s2.upper(), "real_owner": W1.upper(), "on_sale": True, "sale_contract_address": s2.upper(), "last_transaction_lt": "2"},
                        {"address": NFT3.upper(), "owner_address": s3.upper(), "real_owner": W1.upper(), "on_sale": True, "sale_contract_address": s3.upper(), "last_transaction_lt": "3"},
                        {"address": NFT4.upper(), "owner_address": s4.upper(), "real_owner": W1.upper(), "on_sale": True, "sale_contract_address": s4.upper(), "last_transaction_lt": "4"},
                        {"address": nft5.upper(), "owner_address": s5.upper(), "real_owner": W1.upper(), "on_sale": True, "sale_contract_address": s5.upper(), "last_transaction_lt": "5"},
                    ],
                    "metadata": {
                        NFT1.upper(): _meta(NFT1, "Money Pot #46682", "Elf Cup", "Black", "Dagger"),
                        NFT2.upper(): _meta(NFT2, "Money Pot #2", "Elf Cup", "Blue", "Star"),
                        NFT3.upper(): _meta(NFT3, "Money Pot #3", "Plain", "Black", "Star"),
                        NFT4.upper(): _meta(NFT4, "Money Pot #4", "Plain", "Blue", "Dagger"),
                        nft5.upper(): _meta(nft5, "Money Pot #5", "Plain", "Blue", "Star"),
                    },
                }
            if path == "/accountStates":
                addrs = [v.lower() for k, v in (params or []) if k == "address"]
                accs = []
                for sa, p_nano, target_nft in (
                    (s2, 8_900_000_000, NFT2),
                    (s3, 55_000_000_000, NFT3),
                    (s4, 16_000_000_000, NFT4),
                    (s5, 8_000_000_000, nft5),
                ):
                    if sa in addrs:
                        accs.append({"address": sa.upper(), "status": "active", "code_hash": v3r3_code, "data_boc": _v3r3_sale_boc(p_nano, target_nft)})
                return {"accounts": accs}
            raise AssertionError(f"unexpected {path} {params}")

    store = GiftStore(tmp_path / "gifts.sqlite")
    try:
        res = store.sync_listings(DriverClient(), gift_coll, reg, now=lambda: now_ts)
        assert res is not None and res["floor_nano"] == 8_000_000_000

        class NoNet:
            def get(self, *a, **k):
                raise AssertionError("must use local listing index")

        errors: list[str] = []
        raw_guide = _gift_floor_sample(NoNet(), store, reg, NFT1, gift_coll, sample_limit=50, errors=errors)
        assert errors == [] and raw_guide is not None
        assert raw_guide["min_nano"] == 55_000_000_000
        assert raw_guide["traits"] == {"backdrop": "Black"}
        assert raw_guide["combo_peers"]["total"] == 0
        assert raw_guide["model_floor"]["min_nano"] == 8_900_000_000
        assert raw_guide["backdrop_floor"]["min_nano"] == 55_000_000_000
        assert raw_guide["symbol_floor"]["min_nano"] == 16_000_000_000

        offer = build_offer(
            kind="sale", platform="direct",
            side1={"wallet": W1, "gram_nano": 0, "nfts": [NFT1], "jettons": []},
            side2={"wallet": W2, "gram_nano": 60_000_000_000, "nfts": [], "jettons": []},
        )
        bundle = {
            "offer": offer, "fetched_at": int(now_ts), "errors": [], "complete": True,
            "contract": None, "wallets": {}, "jetton_balances": {}, "jettons": {}, "jetton_order": [],
            "nft_batch": {NFT1: {"address": NFT1, "owner": W1, "collection_address": gift_coll, "name": "Money Pot #46682"}},
            "sbt_flags": {NFT1: False}, "deep_nfts": {}, "nft_order": [NFT1],
            "gift_floors": {NFT1: raw_guide}, "traders": {}, "contract_txs": {},
        }
        analyzed = analyze_offer(bundle, reg)
        g_out = analyzed["nfts"][0]["gift_price_guide"]
        assert g_out["min_gram"] == "55"
        assert g_out["model_floor"]["vs_collection"] == "1.1x"
        assert g_out["symbol_floor"]["vs_collection"] == "2x"
        assert g_out["backdrop_floor"]["vs_collection"] == "6.9x"
        assert g_out["dominant_driver"] == {
            "trait": "backdrop", "value": "Black", "min_gram": "55", "median_gram": "55", "vs_collection": "6.9x",
        }
    finally:
        store.close()


def test_nft_history_same_second_gift_v1_purchase_and_active_listing_price(reg):
    """Reproduces Money Pot #46682 bugs:
    1) Same-second deploy+buy on gift_v1 with empty contract_txs code must still land in `sales` (not owner_changes_via_contract)
       and fall back to account_states code_hash;
    2) Current owner being an active gift_v1 contract must populate owner.on_sale=True, sale_price_gram, real_owner, sale_marketplace."""
    from mena_agent.tools.nft_history.analyze import analyze as analyze_history

    gift_coll = next(c.address for c in reg.collections.values() if c.gift)
    gift_v1_code = next(h for h, c in reg.contract_codes.items() if c.type == "fixprice_sale" and c.version == "gift_v1")
    frag_fee = "0:68f3a076d3451a18fd41e05c71b4c020545d46b2757064e65825ded0c49bf02c"
    sold_sale = "0:" + "66" * 32
    cur_sale = "0:" + "77" * 32

    # Active listing: 54 GRAM (52.941176471 seller + 2% fee = 54.000000000)
    active_boc = _gift_v1_sale_boc(52_941_176_471, NFT1, W2, frag_fee, state=1)

    bundle = {
        "nft": NFT1,
        "fetched_at": 1_797_250_000,
        "errors": [],
        "complete": {"actions": True, "listings": True, "wallet_states": True, "account_states": True},
        "item": {
            "address": NFT1.upper(),
            "collection_address": gift_coll.upper(),
            "owner_address": cur_sale.upper(),
            "real_owner": cur_sale.upper(),
            "on_sale": False,  # Toncenter reports False for gift_v1!
            "index": "46682",
        },
        "item_metadata": {},
        "owner_sale_boc": active_boc,
        "actions": [
            {
                "action_id": "a1", "trace_id": "t1", "type": "nft_transfer", "success": True,
                "start_lt": "100", "end_lt": "100", "end_utime": 1_797_206_948,
                "details": {"nft_item": NFT1.upper(), "old_owner": W1.upper(), "new_owner": sold_sale.upper(), "is_purchase": False},
            },
            {
                "action_id": "a2", "trace_id": "t1", "type": "nft_transfer", "success": True,
                "start_lt": "101", "end_lt": "101", "end_utime": 1_797_206_948,
                "details": {"nft_item": NFT1.upper(), "old_owner": sold_sale.upper(), "new_owner": W2.upper(), "is_purchase": False},
            },
            {
                "action_id": "a3", "trace_id": "t2", "type": "nft_transfer", "success": True,
                "start_lt": "200", "end_lt": "200", "end_utime": 1_797_208_876,
                "details": {"nft_item": NFT1.upper(), "old_owner": W2.upper(), "new_owner": cur_sale.upper(), "is_purchase": False},
            },
        ],
        "listings": [
            {
                "action_id": "l1", "trace_id": "t1", "type": "nft_fixed_sale_create", "success": True,
                "start_lt": "100", "end_utime": 1_797_206_948,
                "details": {
                    "nft_item": NFT1.upper(), "seller": W1.upper(), "sale": sold_sale.upper(),
                    "price": "38235294118", "fee_amount": "764705882", "fee_address": frag_fee.upper(),
                },
            },
            {
                "action_id": "p1", "trace_id": "t1", "type": "nft_fixed_sale_purchase", "success": True,
                "start_lt": "101", "end_utime": 1_797_206_948,
                "details": {
                    "nft_item": NFT1.upper(), "seller": W1.upper(), "buyer": W2.upper(), "recipient": W2.upper(),
                    "sale": sold_sale.upper(), "price": "38235294118", "fee_amount": "764705882", "fee_address": frag_fee.upper(),
                },
            },
        ],
        "wallet_states": {
            W1.upper(): {"is_wallet": True, "status": "active"},
            W2.upper(): {"is_wallet": True, "status": "active"},
            sold_sale.upper(): {"is_wallet": False, "status": "active"},
            cur_sale.upper(): {"is_wallet": False, "status": "active"},
        },
        "account_states": {
            sold_sale.upper(): {"status": "active", "code_hash": gift_v1_code},
            cur_sale.upper(): {"status": "active", "code_hash": gift_v1_code},
        },
        # Simulate empty code_hash in contract_txs (same-second deploy+buy edge case)
        "contract_txs": {sold_sale.upper(): [[101, None, None]]},
    }

    res = analyze_history(bundle, reg)
    assert len(res["sales"]) == 1
    assert len(res["owner_changes_via_contract"]) == 0
    s = res["sales"][0]
    assert s["marketplace"] == "Fragment"
    assert s["payment"][0]["value"] == "39" and s["payment"][0]["exact"] is True

    assert res["owner"]["on_sale"] is True
    assert res["owner"]["sale_price_gram"] == "54"
    assert res["owner"]["sale_marketplace"] == "Fragment"
    assert res["owner"]["real_owner"] == W2


def test_offer_from_telemint_delegates_to_external_gift_v1_sale_contract(reg):
    """Passing a Teleitem NFT address whose built-in auction is empty, while its owner is an active
    gift_v1 fixed-sale contract, must delegate to that sale contract instead of returning NOT_ON_SALE."""
    from mena_agent.tools.offer import _offer_from_contract_state

    telemint_code = next(h for h, c in reg.contract_codes.items() if c.type == "telemint" and c.version == "gifts_v2")
    gift_v1_code = next(h for h, c in reg.contract_codes.items() if c.type == "fixprice_sale" and c.version == "gift_v1")
    frag_fee = "0:68f3a076d3451a18fd41e05c71b4c020545d46b2757064e65825ded0c49bf02c"
    coll = next(c.address for c in reg.collections.values() if c.gift)
    cur_sale = "0:" + "77" * 32

    # Build a minimal Teleitem data_boc (owner = cur_sale, no auction)
    cfg = begin_cell().store_uint(1, 256).store_address(Address(coll)).end_cell()
    content = begin_cell().end_cell()
    roy = begin_cell().store_uint(50, 16).store_uint(1000, 16).store_address(Address(frag_fee)).end_cell()
    state = (
        begin_cell()
        .store_address(Address(cur_sale))
        .store_ref(content)
        .store_bit(0)  # maybe auction = None
        .store_ref(roy)
        .end_cell()
    )
    telemint_boc = base64.b64encode(begin_cell().store_ref(cfg).store_bit(1).store_ref(state).end_cell().to_boc()).decode()
    sale_boc = _gift_v1_sale_boc(52_941_176_471, NFT1, W2, frag_fee, state=1)

    class OwnerSaleClient:
        def get(self, path, params=None):
            assert path == "/accountStates"
            return {"accounts": [{"address": cur_sale.upper(), "status": "active", "code_hash": gift_v1_code, "data_boc": sale_boc}]}

    offer = _offer_from_contract_state(
        NFT1,
        {"address": NFT1.upper(), "status": "active", "code_hash": telemint_code, "data_boc": telemint_boc},
        reg,
        client=OwnerSaleClient(),
    )
    assert offer is not None
    assert offer["kind"] == "sale"
    assert offer["platform"] == "fragment"
    assert offer["status"] == "ACTIVE"
    assert offer["contract"]["address"] == cur_sale
    assert offer["sides"]["side1"]["wallet"] == W2
    assert offer["sides"]["side1"]["nfts"] == [NFT1]
    assert offer["sides"]["side2"]["gram_nano"] == 54_000_000_000


def test_sync_listings_falls_back_to_address_batches_when_collection_paging_fails(tmp_path, reg):
    """When /nft/items?collection_address=... fails (e.g. Toncenter 500 on deep offset for 60k+ collections),
    sync_listings falls back to offset-free /nft/items?address=... batching over the local gift catalog."""
    from mena_agent.ton.toncenter import ToncenterError

    gift_coll = next(c.address for c in reg.collections.values() if c.gift)
    v3r3_code = next(h for h, c in reg.contract_codes.items() if c.type == "fixprice_sale" and c.version == "v3r3")
    now_ts = time.time()
    sale_addr = "0:" + "88" * 32

    store = GiftStore(tmp_path / "gifts.sqlite")
    try:
        # Pre-populate local catalog (as sync_gifts already did for Chill Flames / Lol Pops / Snoop Doggs / Vice Creams)
        with store._db:
            cid = store._put(gift_coll, [
                {"address": NFT1, "number": 1, "model": "Plain", "backdrop": "Blue", "symbol": "Star"},
                {"address": NFT2, "number": 2, "model": "Plain", "backdrop": "Blue", "symbol": "Star"},
            ])
            store._db.execute(
                "UPDATE collection SET synced_at = ?, full_at = ?, gifts = 2, max_lt = 100 WHERE id = ?",
                (now_ts, now_ts, cid),
            )

        class OffsetFailingClient:
            def get(self, path, params=None):
                p = dict(params or [])
                if path == "/nft/items" and "collection_address" in p:
                    if p.get("sort_by_last_transaction_lt") == "true":
                        return {"nft_items": [], "metadata": {}}
                    raise ToncenterError("HTTP 500 on deep offset")
                if path == "/nft/items" and any(k == "address" for k, _ in (params or [])):
                    return {
                        "nft_items": [
                            {"address": NFT1.upper(), "owner_address": sale_addr.upper(), "real_owner": W1.upper(),
                             "on_sale": True, "sale_contract_address": sale_addr.upper(), "last_transaction_lt": "150"},
                            {"address": NFT2.upper(), "owner_address": W2.upper(), "real_owner": W2.upper(),
                             "on_sale": False, "last_transaction_lt": "140"},
                        ],
                        "metadata": {},
                    }
                if path == "/accountStates":
                    addrs = [v.lower() for k, v in (params or []) if k == "address"]
                    accs = []
                    if sale_addr in addrs:
                        accs.append({"address": sale_addr.upper(), "status": "active", "code_hash": v3r3_code, "data_boc": _v3r3_sale_boc(12 * 10**9, NFT1)})
                    return {"accounts": accs}
                raise AssertionError(f"unexpected {path} {params}")

        res = store.sync_listings(OffsetFailingClient(), gift_coll, reg, now=lambda: now_ts)
        assert res is not None
        assert res["on_sale"] == 1 and res["priced"] == 1
        assert res["floor_nano"] == 12 * 10**9
    finally:
        store.close()


def test_ensure_fresh_listings_skips_within_ttl_and_catches_new_cheap_listing_after_ttl(tmp_path, reg):
    """On-demand incremental refresh (TTL=60s):
    1) Within 60s -> 0 network calls;
    2) After 60s -> asks only limit=100, processes ONLY gifts with lt > since_lt, catches a brand-new 4 GRAM listing;
    3) When 0 gifts changed after next 60s -> 1 HTTP call and 0 /accountStates calls."""
    gift_coll = next(c.address for c in reg.collections.values() if c.gift)
    v3r3_code = next(h for h, c in reg.contract_codes.items() if c.type == "fixprice_sale" and c.version == "v3r3")
    t0 = 1_797_300_000.0
    sale_old = "0:" + "88" * 32
    sale_new = "0:" + "99" * 32

    class LiveClient:
        def __init__(self):
            self.stage = "init"
            self.calls: list[tuple[str, int | None]] = []

        def get(self, path, params=None):
            p = dict(params or [])
            self.calls.append((path, int(p["limit"]) if "limit" in p else None))
            if path == "/nft/items" and self.stage == "init":
                return {
                    "nft_items": [
                        {"address": NFT1.upper(), "owner_address": sale_old.upper(), "real_owner": W1.upper(),
                         "on_sale": True, "sale_contract_address": sale_old.upper(), "last_transaction_lt": "100"},
                        {"address": NFT2.upper(), "owner_address": W2.upper(), "real_owner": W2.upper(),
                         "on_sale": False, "last_transaction_lt": "90"},
                    ],
                    "metadata": {
                        NFT1.upper(): _meta(NFT1, "Money Pot #1", "Plain", "Blue"),
                        NFT2.upper(): _meta(NFT2, "Money Pot #2", "Plain", "Blue"),
                    },
                }
            if path == "/nft/items" and self.stage == "new_cheap":
                # NFT2 just listed at 4 GRAM (lt=200 > 100); NFT1 unchanged (lt=100 <= 100)
                return {
                    "nft_items": [
                        {"address": NFT2.upper(), "owner_address": sale_new.upper(), "real_owner": W2.upper(),
                         "on_sale": True, "sale_contract_address": sale_new.upper(), "last_transaction_lt": "200"},
                        {"address": NFT1.upper(), "owner_address": sale_old.upper(), "real_owner": W1.upper(),
                         "on_sale": True, "sale_contract_address": sale_old.upper(), "last_transaction_lt": "100"},
                    ],
                    "metadata": {NFT2.upper(): _meta(NFT2, "Money Pot #2", "Plain", "Blue")},
                }
            if path == "/nft/items" and self.stage == "no_change":
                return {
                    "nft_items": [
                        {"address": NFT2.upper(), "owner_address": sale_new.upper(), "real_owner": W2.upper(),
                         "on_sale": True, "sale_contract_address": sale_new.upper(), "last_transaction_lt": "200"},
                    ],
                    "metadata": {},
                }
            if path == "/accountStates":
                addrs = [v.lower() for k, v in (params or []) if k == "address"]
                accs = []
                if sale_old in addrs:
                    accs.append({"address": sale_old.upper(), "status": "active", "code_hash": v3r3_code, "data_boc": _v3r3_sale_boc(10 * 10**9, NFT1)})
                if sale_new in addrs:
                    accs.append({"address": sale_new.upper(), "status": "active", "code_hash": v3r3_code, "data_boc": _v3r3_sale_boc(4 * 10**9, NFT2)})
                return {"accounts": accs}
            raise AssertionError(f"unexpected {path} {params}")

    store = GiftStore(tmp_path / "gifts.sqlite")
    cli = LiveClient()
    try:
        res = store.sync_listings(cli, gift_coll, reg, now=lambda: t0)
        assert res is not None and res["floor_nano"] == 10 * 10**9

        # 1) 30s later (within 60s TTL): ZERO network calls!
        cli.calls.clear()
        store.ensure_fresh_listings(cli, gift_coll, reg, ttl_s=60.0, now=lambda: t0 + 30)
        assert cli.calls == []

        # 2) 75s later (past 60s TTL): fetches limit=100, catches brand-new 4 GRAM listing!
        cli.stage = "new_cheap"
        store.ensure_fresh_listings(cli, gift_coll, reg, ttl_s=60.0, now=lambda: t0 + 75)
        assert cli.calls[0] == ("/nft/items", 100)
        fl = store.collection_floor(gift_coll)
        assert fl is not None and fl["min_nano"] == 4 * 10**9

        # 3) 200s later with 0 changed gifts: 1 /nft/items call and ZERO /accountStates calls!
        cli.calls.clear()
        cli.stage = "no_change"
        store.ensure_fresh_listings(cli, gift_coll, reg, ttl_s=60.0, now=lambda: t0 + 200)
        assert cli.calls == [("/nft/items", 100)]
    finally:
        store.close()






