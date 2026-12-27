"""Unit tests for ton_market_search (Stage 2, Step 2.2). Pure: no network."""

from __future__ import annotations

import base64
import json

import pytest
from pytoniq_core import Address, begin_cell

from mena_agent.agent import guard
from mena_agent.agent.labels import Labels
from mena_agent.agent.tools import MARKET, TOOLS
from mena_agent.registry import load as load_registry
from mena_agent.ton.address import to_friendly
from mena_agent.tools.gifts.store import GiftStore
from mena_agent.tools.market import (
    analyze_deals,
    analyze_holders,
    analyze_listings,
    card,
    concise,
    get_market_search,
)

W1 = "0:" + "1" * 64
W2 = "0:" + "2" * 64
OTHER = "0:" + "9" * 64
NFT1 = "0:" + "a" * 64
NFT2 = "0:" + "b" * 64
NFT3 = "0:" + "d" * 64
SALE1 = "0:" + "c" * 64
SWAP1 = "0:" + "e" * 64
USERNAMES_COL = "0:80d78a35f955a14b679faa887ff4cd5bfc0f43b4a4eea2a7e6927f3701b273c2"
FRAG_ROY = "0:408da3b28b6c065a593e10391269baaa9c5f8caebc0c69d9f0aabbab2a99256b"
NOW = 1_797_000_000


@pytest.fixture(scope="module")
def reg():
    return load_registry()


GETGEMS_MP = "0:584ee61b2dff0837116d0fcb5078d93964bcbe9c05fd6a141b1bfca5d6a43e18"


def _v3r3_sale_boc(price_nano: int, nft: str, seller: str, fee_wallet: str, *, complete: bool = False) -> str:
    fees = begin_cell().store_address(Address(fee_wallet)).store_coins(price_nano // 20).store_address(Address(OTHER)).store_coins(0).end_cell()
    c = (
        begin_cell()
        .store_bit(1 if complete else 0)
        .store_uint(NOW - 3600, 32)
        .store_address(Address(GETGEMS_MP))
        .store_address(Address(nft))
        .store_address(Address(seller))
        .store_coins(price_nano)
        .store_ref(fees)
        .end_cell()
    )
    return base64.b64encode(c.to_boc()).decode()


def _teleitem_buy_now_boc(price_nano: int, owner: str) -> str:
    cfg = begin_cell().store_uint(42, 256).store_address(Address(USERNAMES_COL)).end_cell()
    content = begin_cell().store_uint(0, 8).end_cell()
    roy = begin_cell().store_uint(5, 16).store_uint(100, 16).store_address(Address(FRAG_ROY)).end_cell()
    ast = begin_cell().store_maybe_ref(None).store_coins(price_nano).store_uint(NOW + 86400, 32).end_cell()
    acfg = (
        begin_cell()
        .store_address(Address(owner))
        .store_coins(price_nano)
        .store_coins(price_nano)  # min_bid == max_bid -> Buy Now
        .store_uint(5, 8).store_uint(3600, 32).store_uint(604800, 32)
        .end_cell()
    )
    auc = begin_cell().store_ref(ast).store_ref(acfg).end_cell()
    st = begin_cell().store_address(Address(owner)).store_ref(content).store_maybe_ref(auc).store_ref(roy).end_cell()
    return base64.b64encode(begin_cell().store_ref(cfg).store_maybe_ref(st).end_cell().to_boc()).decode()


def test_listings_decodes_getgems_fragment_and_mena_with_price_and_mp_filters(reg):
    v3r3_code = next(h for h, c in reg.contract_codes.items() if c.type == "fixprice_sale" and c.version == "v3r3")
    tm_code = next(h for h, c in reg.contract_codes.items() if c.type == "telemint" and c.version == "usernames")
    gg_fee = next(a for a, f in reg.fee_wallets.items() if f.marketplace == "Getgems" and f.confirmed)

    bundle = {
        "scope": "listings",
        "fetched_at": NOW,
        "collection_address": USERNAMES_COL,
        "nfts": [
            {"address": NFT1, "owner": SALE1, "real_owner": W1, "on_sale": True, "sale_contract": SALE1, "name": "@alpha"},
            {"address": NFT2, "owner": W2, "real_owner": None, "on_sale": False, "sale_contract": None, "name": "@beta"},
        ],
        "account_states": {
            SALE1: {"status": "active", "code_hash": v3r3_code, "data_boc": _v3r3_sale_boc(50 * 10**9, NFT1, W1, gg_fee)},
            NFT2: {"status": "active", "code_hash": tm_code, "data_boc": _teleitem_buy_now_boc(25 * 10**9, W2)},
        },
        "mena_listings": [
            {"id": "mena-1", "status": "ACTIVE", "ownerAddress": W1, "tonAmount": str(35 * 10**9), "nfts": [NFT3]},
        ],
        "errors": [],
    }
    res = analyze_listings(bundle, reg)
    assert res["total_matched"] == 3
    # Sorted cheapest first: Fragment 25, Mena 35, Getgems 50
    assert [(x["marketplace"], x["price_gram"]) for x in res["items"]] == [
        ("Fragment", "25"), ("Mena", "35"), ("Getgems", "50"),
    ]
    assert res["market_stats"]["slice_min_price_gram"] == "25" and res["market_stats"]["median_gram"] == "35"

    # Filter by marketplace=fragment and max_price=30
    only_frag = analyze_listings(bundle, reg, marketplace="fragment", max_price_nano=30 * 10**9)
    assert len(only_frag["items"]) == 1 and only_frag["items"][0]["marketplace"] == "Fragment"

    text = "\n".join(card(concise(res), Labels()))
    assert "Листинги и аукционы" in text and "мин. цена в срезе 25 GRAM" in text and "Fragment" in text and "Mena" in text


def test_deals_decodes_live_marketapp_swap_and_filters_by_collection(reg):
    from tests.test_marketapp_data import make_swap_boc

    ma_v2_code = next(h for h, e in reg.escrow_codes.items() if e.data_layout == "marketapp_v2")
    swap_boc = make_swap_boc(status=0, expires_at=NOW + 3600)
    bundle = {
        "scope": "deals",
        "fetched_at": NOW,
        "collection_address": None,
        "deployed_order": [SWAP1],
        "account_states": {
            SWAP1: {"status": "active", "code_hash": ma_v2_code, "data_boc": swap_boc},
        },
        "nft_snapshots": {
            "0:" + "a" * 64: {"address": "0:" + "a" * 64, "collection_address": USERNAMES_COL},
        },
        "mena_listings": [],
        "errors": [],
    }
    res = analyze_deals(bundle, reg, deal_kind="swap")
    assert res["total_matched"] == 1
    assert res["items"][0]["deal_kind"] == "swap" and res["items"][0]["marketplace"] == "Marketapp"
    assert res["items"][0]["collections"] == ["Telegram Usernames"]

    # Collection filter matching USERNAMES_COL keeps it; another collection filters it out
    assert analyze_deals(bundle, reg, collection_address=USERNAMES_COL)["total_matched"] == 1
    assert analyze_deals(bundle, reg, collection_address="0:" + "7" * 64)["total_matched"] == 0

    text = "\n".join(card(concise(res), Labels()))
    assert "Свежие активные сделки" in text and "обмен" in text and "Marketapp" in text


def test_holders_filters_unlisted_active_wallets_and_attaches_gift_patterns(reg):
    gift_coll = next(c for c in reg.collections.values() if c.gift)
    gateway = next(iter(reg.gift_gateways))
    bundle = {
        "scope": "holders",
        "fetched_at": NOW,
        "collection_address": gift_coll.address,
        "scanned_nfts": 5,
        "nfts": [
            {"address": NFT1, "owner": W1, "real_owner": None, "on_sale": False},
            {"address": NFT2, "owner": W1, "real_owner": None, "on_sale": False},
            {"address": NFT3, "owner": W2, "real_owner": None, "on_sale": False},
            {"address": "0:" + "4" * 64, "owner": SALE1, "real_owner": OTHER, "on_sale": True},
            {"address": "0:" + "5" * 64, "owner": gateway, "real_owner": None, "on_sale": False},
        ],
        "candidate_owners": [W1, W2],
        "wallet_states": {
            W1: {"address": W1.upper(), "is_wallet": True, "balance": str(80 * 10**9)},
            W2: {"address": W2.upper(), "is_wallet": True, "balance": str(5 * 10**9)},
        },
        "owner_activity": {
            W1: NOW - 2 * 86_400,    # active 2d ago -> kept
            W2: NOW - 120 * 86_400,  # stale 120d ago -> filtered out by 30d cap
        },
        "gift_traits": {
            NFT1: {"number": 777, "model": "Gold Crown", "backdrop": "Amber", "symbol": "Star"},
            NFT2: {"number": 1200, "model": "Classic", "backdrop": "Black", "symbol": "Moon"},
        },
        "errors": [],
    }
    res = analyze_holders(bundle, reg, owner_active_days=30, exclude_on_sale=True, min_nfts_in_collection=1)
    assert res["total_matched"] == 1
    assert res["scan_summary"]["skipped_on_sale"] == 1
    assert res["scan_summary"]["skipped_in_telegram"] == 1
    h = res["items"][0]
    assert h["wallet"] == W1 and h["nfts_count"] == 2 and h["balance_gram"] == "80" and h["active_days_ago"] == 2
    assert "repdigit" in h["nfts"][0]["patterns"] and "monochrome" in h["nfts"][0]["patterns"]

    text = "\n".join(card(concise(res), Labels()))
    assert "Активные держатели" in text and "активен 2 дн. назад" in text and "повтор цифр" in text


def test_market_search_validation_and_guard():
    assert MARKET in TOOLS
    bad_scope = get_market_search(scope="unknown")
    assert bad_scope["complete"] is False and bad_scope["errors"]
    missing_coll = get_market_search(scope="listings")
    assert missing_coll["complete"] is False and "коллекцию" in missing_coll["errors"][0]
    unknown_coll = get_market_search(scope="listings", collection="NoSuchCollectionXYZ")
    assert unknown_coll["unknown_collection"] == "NoSuchCollectionXYZ"

    args, err = guard.check_call(MARKET, json.dumps({"scope": "deals", "deal_kind": "swap"}), "Покажи активные обмены")
    assert err is None and args["scope"] == "deals" and args["deal_kind"] == "swap" and args["limit"] == 10

    # Invented collection address not present in user question must be rejected by guard!
    fake_addr = to_friendly(USERNAMES_COL)
    _, err_addr = guard.check_call(MARKET, json.dumps({"scope": "listings", "collection": fake_addr}), "Покажи листинги")
    assert err_addr is not None

    # Same collection address verbatim in user question passes cleanly
    args_ok, err_ok = guard.check_call(MARKET, json.dumps({"scope": "listings", "collection": fake_addr}), f"Листинги {fake_addr}")
    assert err_ok is None and args_ok["collection"] == fake_addr


def test_listings_emits_omitted_not_shown_when_truncated(reg):
    v3r3_code = next(h for h, c in reg.contract_codes.items() if c.type == "fixprice_sale" and c.version == "v3r3")
    gg_fee = next(a for a, f in reg.fee_wallets.items() if f.marketplace == "Getgems" and f.confirmed)
    bundle = {
        "scope": "listings",
        "fetched_at": NOW,
        "collection_address": USERNAMES_COL,
        "nfts": [
            {"address": NFT1, "owner": SALE1, "real_owner": W1, "on_sale": True, "sale_contract": SALE1, "name": "@a"},
            {"address": NFT2, "owner": SWAP1, "real_owner": W2, "on_sale": True, "sale_contract": SWAP1, "name": "@b"},
        ],
        "account_states": {
            SALE1: {"status": "active", "code_hash": v3r3_code, "data_boc": _v3r3_sale_boc(20 * 10**9, NFT1, W1, gg_fee)},
            SWAP1: {"status": "active", "code_hash": v3r3_code, "data_boc": _v3r3_sale_boc(30 * 10**9, NFT2, W2, gg_fee)},
        },
        "mena_listings": [],
        "errors": [],
    }
    res = analyze_listings(bundle, reg, limit=1)
    assert res["total_matched"] == 2 and res["shown_count"] == 1 and len(res["items"]) == 1
    assert res["omitted"]["not_shown"] == 1


def _seed_underpriced_store(tmp_path, reg):
    from mena_agent.tools.gifts.store import GiftStore

    store = GiftStore(tmp_path / "gifts.sqlite")
    coll_addr = next(iter(reg.collections))
    cid = store._collection_id(coll_addr)
    ts = float(NOW)
    with store._db:
        store._db.execute(
            "UPDATE collection SET synced_at = ?, full_at = ?, gifts = 60 WHERE id = ?",
            (ts, ts, cid),
        )
        m_rare = store._trait_id("model", "Golden")
        m_common = store._trait_id("model", "Plain")
        m_whale = store._trait_id("model", "WhaleWall")
        b_black = store._trait_id("backdrop", "Black")
        b_plain = store._trait_id("backdrop", "Blue")
        s_star = store._trait_id("symbol", "Star")

        # 1. Baseline collection floor items at 10 GRAM (common model/backdrop)
        for i in range(1, 16):
            raw = bytes.fromhex(f"{i:064x}")
            sale = f"0:{(1000 + i):064x}"
            store._db.execute(
                "INSERT INTO gift VALUES (?, ?, ?, ?, ?, ?)",
                (raw, cid, i, m_common, b_plain, s_star),
            )
            store._db.execute(
                "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (raw, cid, sale, (10 + (i % 5)) * 10**9, "priced", ts - 120, None),
            )

        # 2. Genuine underpriced candidate: model=Golden + backdrop=Black at 20 GRAM,
        #    while 11 other Golden peers are 50, 55, 60, 65, ... (many distinct prices!)
        target_raw = bytes.fromhex(f"{100:064x}")
        target_sale = f"0:{2000:064x}"
        store._db.execute(
            "INSERT INTO gift VALUES (?, ?, ?, ?, ?, ?)",
            (target_raw, cid, 777, m_rare, b_black, s_star),
        )
        store._db.execute(
            "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (target_raw, cid, target_sale, 20 * 10**9, "priced", ts - 120, None),
        )
        for j in range(1, 12):
            raw = bytes.fromhex(f"{(100 + j):064x}")
            sale = f"0:{(2000 + j):064x}"
            store._db.execute(
                "INSERT INTO gift VALUES (?, ?, ?, ?, ?, ?)",
                (raw, cid, 800 + j, m_rare, b_black, s_star),
            )
            store._db.execute(
                "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (raw, cid, sale, (50 + j * 5) * 10**9, "priced", ts - 120, None),
            )

        # 3. Auction peer (sale_contract=NULL) at 40 GRAM for model=Golden (long 120d auction):
        #    must count as a real peer for model=Golden (so fixed-sale 20 GRAM sees next=40, NOT 55!),
        #    while backdrop=Black (which has no auction) still sees next=55 -> strongest driver = backdrop=Black (-63.6%)!
        auc_raw = bytes.fromhex(f"{200:064x}")
        store._db.execute(
            "INSERT INTO gift VALUES (?, ?, ?, ?, ?, ?)",
            (auc_raw, cid, 999, m_rare, b_plain, s_star),
        )
        store._db.execute(
            "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (auc_raw, cid, None, 40 * 10**9, "priced", ts - 120, NOW + 120 * 86_400),
        )

        # 3b. Genuine underpriced auction (sale_contract=NULL) at 12 GRAM for backdrop=Purple ending in 24h
        b_purple = store._trait_id("backdrop", "Purple")
        auc_deal = bytes.fromhex(f"{250:064x}")
        store._db.execute(
            "INSERT INTO gift VALUES (?, ?, ?, ?, ?, ?)",
            (auc_deal, cid, 250, m_common, b_purple, s_star),
        )
        store._db.execute(
            "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (auc_deal, cid, None, 12 * 10**9, "priced", ts - 120, NOW + 24 * 3600),
        )
        for p in range(1, 12):
            raw = bytes.fromhex(f"{(250 + p):064x}")
            store._db.execute(
                "INSERT INTO gift VALUES (?, ?, ?, ?, ?, ?)",
                (raw, cid, 250 + p, m_common, b_purple, s_star),
            )
            store._db.execute(
                "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (raw, cid, f"0:{(2500 + p):064x}", (45 + p * 5) * 10**9, "priced", ts - 120, None),
            )

        # 4. Whale-wall trap: 1 item at 15 GRAM, 12 peers ALL at identical 500 GRAM -> 1 distinct price!
        ww_raw = bytes.fromhex(f"{300:064x}")
        store._db.execute(
            "INSERT INTO gift VALUES (?, ?, ?, ?, ?, ?)",
            (ww_raw, cid, 300, m_whale, b_plain, s_star),
        )
        store._db.execute(
            "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ww_raw, cid, f"0:{3000:064x}", 15 * 10**9, "priced", ts - 120, None),
        )
        for k in range(1, 13):
            raw = bytes.fromhex(f"{(300 + k):064x}")
            store._db.execute(
                "INSERT INTO gift VALUES (?, ?, ?, ?, ?, ?)",
                (raw, cid, 300 + k, m_whale, b_plain, s_star),
            )
            store._db.execute(
                "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (raw, cid, f"0:{(3000 + k):064x}", 500 * 10**9, "priced", ts - 120, None),
            )

        store._db.execute(
            "INSERT INTO listing_sync VALUES (?, ?, ?, ?, ?, ?, ?)",
            (cid, ts - 120, ts - 120, 1000, 41, 41, 10 * 10**9),
        )
    return store, coll_addr, f"0:{100:064x}", target_sale


def test_underpriced_scanner_filters_auctions_and_whale_walls(tmp_path, reg):
    store, _, target_nft, target_sale = _seed_underpriced_store(tmp_path, reg)
    try:
        # 1. Fixed sales only (deal_kind="sale"):
        #    auction deal (12 GRAM Purple) excluded, whale-wall (15 vs 12x500) excluded!
        res = get_market_search(scope="underpriced", deal_kind="sale", max_price_gram=100, store=store, now=NOW)
        # 2. Model-only fixed sale must see the 40 GRAM Teleitem auction as its 2nd peer (NOT 55 GRAM!)
        res_model = get_market_search(
            scope="underpriced", deal_kind="sale", driver="model", max_price_gram=100, store=store, now=NOW,
        )
        # 3. Auctions mode (deal_kind="auction") surfaces the 12 GRAM Purple auction (ends in 24h)
        res_auc = get_market_search(
            scope="underpriced", deal_kind="auction", max_auction_hours=72, max_price_gram=100, store=store, now=NOW,
        )
        # 4. Strict 12h window filters out the 24h auction
        res_auc_too_soon = get_market_search(
            scope="underpriced", deal_kind="auction", max_auction_hours=12, max_price_gram=100, store=store, now=NOW,
        )
    finally:
        store.close()

    assert res["complete"] is True and res["scope"] == "underpriced"
    assert res["scan_summary"]["indexed_collections"] == 1
    assert len(res["items"]) == 1
    it = res["items"][0]
    assert it["nft"] == target_nft and it["contract"] == target_sale and it["listing_kind"] == "fixed_sale"
    assert it["price_gram"] == "20" and it["collection_floor_gram"] == "10"
    assert it["driver"]["kind"] == "backdrop" and it["driver"]["next_lowest_gram"] == "55"
    assert it["driver"]["third_lowest_gram"] == "60"
    assert it["driver"]["peers_count"] == 11
    assert it["driver"]["discount_vs_next_pct"] == 63.6
    assert "repdigit" in it["patterns"]

    # Prove Teleitem auction (40 GRAM) was NOT hidden from model=Golden peer floor!
    assert len(res_model["items"]) == 1
    assert res_model["items"][0]["driver"]["next_lowest_gram"] == "40"
    assert res_model["items"][0]["driver"]["discount_vs_next_pct"] == 50.0

    # Prove deal_kind="auction" discovers genuine soon-ending auction bargains and filters by max_auction_hours
    assert len(res_auc["items"]) == 1
    auc_it = res_auc["items"][0]
    assert auc_it["listing_kind"] == "auction" and auc_it["contract"] is None
    assert auc_it["price_gram"] == "12" and auc_it["driver"]["next_lowest_gram"] == "50"
    assert auc_it["driver"]["discount_vs_next_pct"] == 76.0
    assert auc_it["auction_ends_in_hours"] == 24.0
    assert res_auc_too_soon["items"] == []

    labels = Labels()
    labels.add(res)
    lines = card(res, labels)
    joined = "\n".join(lines)
    assert "Недооценённые подарки" in joined and "[фикс. продажа]" in joined and "−63.6%" in joined
    legend = labels.legend(*lines)
    assert any(to_friendly(target_nft) in line for line in legend)
    assert any(to_friendly(target_sale) in line for line in legend)

    auc_labels = Labels()
    auc_labels.add(res_auc)
    auc_card = "\n".join(card(res_auc, auc_labels))
    assert "[аукцион]" in auc_card and "~24.0ч" in auc_card


def test_offer_guide_supply_pressure_and_listing_age():
    from mena_agent.tools.offer.analyze import format_gift_price_guide

    guide = format_gift_price_guide({
        "collection": "Valentine Boxes",
        "traits": {"model": "Kitten"},
        "checked": 104,
        "total": 104,
        "sampled": False,
        "on_sale_priced": 18,
        "min_nano": 100 * 10**9,
        "median_nano": 300 * 10**9,
        "excludes_self": True,
        "source": "listing_index",
        "model_floor": {
            "model": "Kitten", "checked": 104, "total": 104, "sampled": False,
            "on_sale_priced": 18, "min_nano": 100 * 10**9, "median_nano": 300 * 10**9,
        },
        "collection_floor": {
            "checked": 4608, "total": 4608, "sampled": False,
            "on_sale_priced": 557, "min_nano": 8 * 10**9, "median_nano": 79 * 10**9, "source": "listing_index",
        },
    })
    assert guide["model_floor"]["supply_pressure_pct"] == 17.3
    assert guide["collection_floor"]["supply_pressure_pct"] == 12.1


def test_underpriced_scanner_price_bounds_empty_store_and_guard(tmp_path, reg):
    from mena_agent.tools.gifts.store import GiftStore

    empty = GiftStore(tmp_path / "empty.sqlite")
    try:
        r_empty = get_market_search(scope="underpriced", store=empty, now=NOW)
    finally:
        empty.close()
    assert r_empty["complete"] is False and r_empty["errors"]

    store, _, _, _ = _seed_underpriced_store(tmp_path, reg)
    try:
        too_cheap = get_market_search(scope="underpriced", max_price_gram=10, store=store, now=NOW)
        assert too_cheap["complete"] is True and too_cheap["items"] == []
        sym_only = get_market_search(scope="underpriced", driver="symbol", store=store, now=NOW)
        assert sym_only["complete"] is True and sym_only["items"] == []
    finally:
        store.close()

    args, err = guard.check_call(
        MARKET,
        json.dumps({"scope": "underpriced", "driver": "backdrop", "max_price_gram": 150, "max_auction_hours": 72, "limit": 5}),
        "Найди недооценённые подарки",
    )
    assert err is None and args["scope"] == "underpriced" and args["driver"] == "backdrop" and args["max_price_gram"] == 150
    assert args["max_auction_hours"] == 72.0

    _, bad_hrs = guard.check_call(
        MARKET,
        json.dumps({"scope": "underpriced", "max_auction_hours": 0}),
        "Найди недооценённые подарки",
    )
    assert bad_hrs is not None

    _, bad_drv = guard.check_call(
        MARKET,
        json.dumps({"scope": "underpriced", "driver": "invalid"}),
        "Найди недооценённые подарки",
    )
    assert bad_drv is not None


def test_pattern_floor_dynamics_and_underpriced_number_driver(tmp_path, reg):
    from mena_agent.tools.gifts.store import GiftStore

    store = GiftStore(tmp_path / "num.sqlite")
    coll_addr = next(iter(reg.collections))
    cid = store._collection_id(coll_addr)
    ts = float(NOW)
    try:
        with store._db:
            store._db.execute("UPDATE collection SET synced_at = ?, full_at = ?, gifts = 30 WHERE id = ?", (ts, ts, cid))
            m_plain = store._trait_id("model", "Plain")
            b_plain = store._trait_id("backdrop", "Blue")
            s_star = store._trait_id("symbol", "Star")

            # 12 ordinary high-number gifts around 10 GRAM (collection floor = 10)
            for i in range(1, 13):
                raw = bytes.fromhex(f"{(5000 + i):064x}")
                store._db.execute("INSERT INTO gift VALUES (?, ?, ?, ?, ?, ?)", (raw, cid, 5000 + i, m_plain, b_plain, s_star))
                store._db.execute(
                    "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (raw, cid, f"0:{(6000 + i):064x}", (10 + (i % 4)) * 10**9, "priced", ts - 60, None),
                )

            # 1 underpriced double-digit gift (#42) at 15 GRAM vs 7 other double-digit peers at 40..70 GRAM
            cheap_42 = bytes.fromhex(f"{42:064x}")
            store._db.execute("INSERT INTO gift VALUES (?, ?, ?, ?, ?, ?)", (cheap_42, cid, 42, m_plain, b_plain, s_star))
            store._db.execute(
                "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cheap_42, cid, f"0:{7042:064x}", 15 * 10**9, "priced", ts - 60, None),
            )
            for j in range(1, 8):
                num = 10 + j * 5
                raw = bytes.fromhex(f"{num:064x}")
                store._db.execute("INSERT INTO gift VALUES (?, ?, ?, ?, ?, ?)", (raw, cid, num, m_plain, b_plain, s_star))
                store._db.execute(
                    "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (raw, cid, f"0:{(7000 + num):064x}", (40 + j * 5) * 10**9, "priced", ts - 60, None),
                )

            store._db.execute(
                "INSERT INTO listing_sync VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cid, ts - 60, ts - 60, 1000, 20, 20, 10 * 10**9),
            )
            # Floor snapshots over 3 days for floor_dynamics()
            store._db.executemany(
                "INSERT INTO floor_snapshot VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (cid, None, ts - 72 * 3600, 8 * 10**9, 15 * 10**9, 18, 18),
                    (cid, None, ts - 24 * 3600, 12 * 10**9, 18 * 10**9, 19, 19),
                    (cid, None, ts, 10 * 10**9, 16 * 10**9, 20, 20),
                ],
            )

        pf = store.pattern_floor(coll_addr, "double_digit", exclude_address=f"0:{42:064x}")
        assert pf is not None and pf["min_nano"] == 45 * 10**9 and pf["on_sale_priced"] == 7

        fd = store.floor_dynamics(coll_addr, now=lambda: ts)
        assert fd is not None
        assert fd["floor_change_24h_pct"] == -16.7
        assert fd["floor_change_7d_pct"] == 25.0
        assert fd["floor_volatility_7d_pct"] == 50.0  # (12 - 8) / 8

        res = get_market_search(scope="underpriced", deal_kind="sale", driver="pattern", max_price_gram=100, store=store, now=NOW)
        assert res["complete"] is True and len(res["items"]) == 1
        it = res["items"][0]
        assert it["number"] == 42 and it["driver"]["kind"] == "pattern" and it["driver"]["value"] == "double_digit"
        assert it["driver"]["next_lowest_gram"] == "45" and it["driver"]["discount_vs_next_pct"] == 66.7

        labels = Labels()
        labels.add(res)
        assert "драйвер: паттерн номер #10–#99" in "\n".join(card(res, labels))
    finally:
        store.close()


def test_holders_min_balance_gram_filters_and_ranks_collectors(reg):
    gift_coll = next(c for c in reg.collections.values() if c.gift)
    bundle = {
        "scope": "holders",
        "fetched_at": NOW,
        "collection_address": gift_coll.address,
        "scanned_nfts": 3,
        "nfts": [
            {"address": NFT1, "owner": W1, "real_owner": None, "on_sale": False},
            {"address": NFT2, "owner": W2, "real_owner": None, "on_sale": False},
            {"address": NFT3, "owner": OTHER, "real_owner": None, "on_sale": False},
        ],
        "candidate_owners": [W1, W2, OTHER],
        "wallet_states": {
            W1: {"address": W1.upper(), "is_wallet": True, "balance": str(12 * 10**9)},
            W2: {"address": W2.upper(), "is_wallet": True, "balance": str(85 * 10**9)},
            OTHER: {"address": OTHER.upper(), "is_wallet": True, "balance": str(40 * 10**9)},
        },
        "owner_activity": {
            W1: NOW - 1 * 86_400,
            W2: NOW - 3 * 86_400,
            OTHER: NOW - 2 * 86_400,
        },
        "gift_traits": {},
        "errors": [],
    }
    res = analyze_holders(
        bundle, reg,
        owner_active_days=14, exclude_on_sale=True,
        min_nfts_in_collection=1, min_balance_nano=30 * 10**9,
    )
    assert res["filters"]["min_balance_gram"] == "30"
    assert [h["wallet"] for h in res["items"]] == [W2, OTHER]

    # Guard accepts valid min_balance_gram and rejects negative
    args, err = guard.check_call(
        MARKET,
        json.dumps({"scope": "holders", "collection": gift_coll.name, "min_balance_gram": 25, "owner_active_days": 14}),
        f"Найди покупателей {gift_coll.name}",
    )
    assert err is None and args["min_balance_gram"] == 25
    _, err_neg = guard.check_call(
        MARKET,
        json.dumps({"scope": "holders", "collection": gift_coll.name, "min_balance_gram": -5}),
        f"Найди покупателей {gift_coll.name}",
    )
    assert err_neg is not None


def test_holders_excludes_tg_wallet_and_highload_and_profile_flags_service_wallet(reg):
    from mena_agent.tools.wallet.card import profile_card
    from mena_agent.tools.wallet.profile import profile

    gift_coll = next(c for c in reg.collections.values() if c.gift)
    bundle = {
        "scope": "holders",
        "fetched_at": NOW,
        "collection_address": gift_coll.address,
        "scanned_nfts": 3,
        "nfts": [
            {"address": NFT1, "owner": W1, "real_owner": None, "on_sale": False},
            {"address": NFT2, "owner": W2, "real_owner": None, "on_sale": False},
            {"address": NFT3, "owner": OTHER, "real_owner": None, "on_sale": False},
        ],
        "candidate_owners": [W1, W2, OTHER],
        "wallet_states": {
            W1: {"address": W1.upper(), "is_wallet": True, "wallet_type": "tg-wallet", "balance": str(960 * 10**9)},
            W2: {"address": W2.upper(), "is_wallet": True, "wallet_type": "highload v3", "balance": str(500 * 10**9)},
            OTHER: {"address": OTHER.upper(), "is_wallet": True, "wallet_type": "wallet v5 r1", "balance": str(55 * 10**9)},
        },
        "owner_activity": {W1: NOW - 100, W2: NOW - 100, OTHER: NOW - 3600},
        "gift_traits": {},
        "errors": [],
    }
    res = analyze_holders(bundle, reg, owner_active_days=14, min_balance_nano=30 * 10**9)
    assert [h["wallet"] for h in res["items"]] == [OTHER]
    assert res["items"][0]["wallet_type"] == "wallet v5 r1"
    assert res["scan_summary"]["skipped_service_wallets"] == 2
    assert "сервисных кошельков 2" in "\n".join(card(res, Labels()))

    # High-frequency wallet with 500 actions in 24h and 0 marketplace deals is flagged as service/bot
    prof = profile({
        "wallet": W1,
        "window": {"actions": 500, "from": "2026-12-17T14:00:00Z", "to": "2026-12-18T14:00:00Z"},
        "sales": [],
        "swaps": [],
        "owner_changes": [],
    })
    assert prof["likely_service_wallet"] is True
    assert "сервисный/кастодиальный кошелёк" in "\n".join(profile_card(prof, Labels()))


def test_underpriced_liquidity_aware_ranking_and_asking_vs_recent_sales_warning(reg, tmp_path):
    from mena_agent.tools.offer.analyze import analyze as analyze_offer
    from mena_agent.tools.offer.card import card as offer_card

    gift_colls = [c for c in reg.collections.values() if c.gift][:3]
    c_high, c_med, c_low = gift_colls[0].address, gift_colls[1].address, gift_colls[2].address
    store = GiftStore(tmp_path / "gifts.sqlite")
    try:
        ts = float(NOW)
        # Seed 3 indexed collections, each with 16 priced gifts where item #1 has a discount:
        # - c_low: 70% discount -> MUST be excluded by exclude_illiquid=True
        # - c_med: 55% discount, medium liquidity + illusory asking wall (p1=40 vs max_sale=12 -> 0.85 * 0.75 = 0.6375)
        # - c_high: 45% discount, high liquidity + realistic sales (p1=20 vs max_sale=18 -> 1.0 * 1.0 = 1.0) -> ranks #1!
        specs = [
            (c_low, 0x1000, 10, 35),   # 71.4% disc, LOW liquidity -> filtered out
            (c_med, 0x2000, 18, 40),   # 55.0% disc, MEDIUM + illusory wall -> rank ~35.1
            (c_high, 0x3000, 11, 20),  # 45.0% disc, HIGH + realistic sales -> rank 45.0 -> #1!
        ]
        for caddr, base, p0, p1 in specs:
            cid = store._collection_id(caddr)
            mid_rare = store._trait_id("model", "RareModel")
            mid_base = store._trait_id("model", "CommonModel")
            with store._db:
                store._db.execute("UPDATE collection SET synced_at = ?, full_at = ?, gifts = 30 WHERE id = ?", (ts, ts, cid))
                store._db.execute(
                    "INSERT INTO listing_sync(collection, full_at, quick_at, on_sale_count, priced_count, floor_nano) VALUES (?, ?, ?, 20, 20, ?)",
                    (cid, ts, ts, 8 * 10**9),
                )
                # 5 cheap base gifts at 8 GRAM so collection floor is 8 GRAM
                for i in range(5):
                    g = f"0:{base + i:064x}"
                    gb = bytes.fromhex(g.split(":")[1])
                    store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid, 500 + i, mid_base))
                    store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at) VALUES (?, ?, ?, ?, 'priced', ?)", (gb, cid, f"0:{base + 500 + i:064x}", 8 * 10**9, ts))
                # 12 RareModel gifts: cheapest at p0, peers starting at p1 with distinct prices
                for i in range(12):
                    g = f"0:{base + 100 + i:064x}"
                    gb = bytes.fromhex(g.split(":")[1])
                    price = p0 if i == 0 else (p1 + (i - 1) * 2)
                    store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid, 1000 + i, mid_rare))
                    store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at) VALUES (?, ?, ?, ?, 'priced', ?)", (gb, cid, f"0:{base + 600 + i:064x}", price * 10**9, ts))

        store.save_collection_liquidity(c_low, {"sales_per_day": 0.5, "transfers_per_day": 5.0, "confirmed_sales": 1, "liquidity_tier": "low"}, now=lambda: ts)
        store.save_collection_liquidity(c_med, {"sales_per_day": 6.0, "transfers_per_day": 60.0, "confirmed_sales": 8, "liquidity_tier": "medium", "recent_sale_min_nano": 8 * 10**9, "recent_sale_median_nano": 10 * 10**9, "recent_sale_max_nano": 12 * 10**9}, now=lambda: ts)
        store.save_collection_liquidity(c_high, {"sales_per_day": 45.0, "transfers_per_day": 300.0, "confirmed_sales": 25, "liquidity_tier": "high", "recent_sale_min_nano": 8 * 10**9, "recent_sale_median_nano": 14 * 10**9, "recent_sale_max_nano": 18 * 10**9}, now=lambda: ts)

        res = get_market_search(scope="underpriced", deal_kind="sale", driver="auto", max_price_gram=50, store=store, now=NOW)
        assert res["scan_summary"]["filtered_illiquid_collections"] == 1
        assert [it["collection_address"] for it in res["items"]] == [c_high, c_med]
        assert res["items"][0]["collection_liquidity"]["liquidity_tier"] == "high"
        assert res["items"][0]["collection_liquidity"]["recent_sale_median_gram"] == "14"

        text = "\n".join(card(res, Labels()))
        assert "отсеяно неликвидных коллекций 1" in text
        assert "ликв. HIGH ~45.0/дн (мед. прод. 14 GRAM)" in text
    finally:
        store.close()

    # Offer analyzer: asking_above_recent_sales fires when driver asking floor >> real recent sales
    offer_bundle = {
        "fetched_at": NOW,
        "offer": {
            "platform": "getgems",
            "kind": "sale",
            "offer_id": None,
            "status": "ACTIVE",
            "viewer": None,
            "escrow_variant": None,
            "expires_at": None,
            "untrusted": {},
            "contract": None,
            "sides": {
                "side1": {"wallet": W1, "nfts": [NFT1], "gram_nano": 0, "jettons": []},
                "side2": {"wallet": None, "nfts": [], "gram_nano": 15 * 10**9, "jettons": []},
            },
        },
        "wallets": {"wallets": [], "links": [], "paid_cycles": [], "round_trips": {}, "errors": []},
        "nft_order": [NFT1],
        "nft_batch": {NFT1: {"address": NFT1, "owner": W1, "real_owner": W1, "collection_address": c_high, "name": "Test #1", "burned": False}},
        "sbt_flags": {NFT1: False},
        "deep_nfts": {},
        "jetton_order": [],
        "jettons": {},
        "jetton_balances": {},
        "contract_state": None,
        "gift_floors": {
            NFT1: {
                "nft": NFT1,
                "collection": "Lush Bouquets",
                "traits": {"backdrop": "French Blue"},
                "checked": 100,
                "total": 100,
                "sampled": False,
                "on_sale_priced": 12,
                "min_nano": 30 * 10**9,
                "median_nano": 50 * 10**9,
                "backdrop_floor": {"backdrop": "French Blue", "checked": 100, "total": 100, "sampled": False, "on_sale_priced": 12, "min_nano": 30 * 10**9, "median_nano": 50 * 10**9},
                "collection_floor": {"checked": 1000, "total": 1000, "sampled": False, "on_sale_priced": 100, "min_nano": 10 * 10**9, "source": "listing_index"},
                "collection_liquidity": {
                    "liquidity_tier": "high",
                    "sales_per_day": 25.0,
                    "transfers_per_day": 150.0,
                    "confirmed_sales": 10,
                    "cancellations": 2,
                    "new_listings": 20,
                    "buy_to_list_ratio": 0.5,
                    "span_hours": 10.0,
                    "recent_sales_count": 10,
                    "recent_sale_min_nano": 9 * 10**9,
                    "recent_sale_median_nano": 10 * 10**9,
                    "recent_sale_max_nano": 14 * 10**9,
                    "sold_traits": [{"price_nano": 11 * 10**9, "model": "X", "backdrop": "French Blue", "symbol": "Y"}],
                },
            }
        },
        "limits": {"max_deep_nfts": 5, "max_deep_jettons": 5, "gift_floor_sample": 30},
        "errors": [],
    }
    ores = analyze_offer(offer_bundle, reg)
    sig_codes = {s["code"] for s in ores["signals"]}
    assert "asking_above_recent_sales" in sig_codes
    cliq = ores["nfts"][0]["gift_price_guide"]["collection_liquidity"]
    assert cliq["recent_sale_median_gram"] == "10" and cliq["trait_recent_sales"][0]["median_gram"] == "11"
    ocard = "\n".join(offer_card(ores, Labels()))
    assert "реальные продажи: от 9 до 14 GRAM (медиана 10, 10 шт.)" in ocard
    assert "продажи фон French Blue: медиана 11 GRAM (1 шт.)" in ocard




