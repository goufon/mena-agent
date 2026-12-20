"""Pure unit tests for Instant Sell / CollectionOffer (Marketapp decoder, Getgems read API,
ton_market_search scope='instant_sell', PaperJournal collection_bid & monitor kill-switch/fill).
No live network calls.
"""

from __future__ import annotations

import base64

import httpx
import pytest
from pytoniq_core import Address, begin_cell

from mena_agent.agent import guard
from mena_agent.agent.labels import Labels
from mena_agent.agent.tools import MARKET
from mena_agent.chain import getgems_swap_data, marketapp_data
from mena_agent.chain.getgems_api import GetgemsReadClient
from mena_agent.journal import PaperJournal
from mena_agent.monitor import MonitorConfig, format_telegram_messages, run_watch_cycle
from mena_agent.registry import load as load_registry
from mena_agent.tools.gifts.store import GiftStore
from mena_agent.tools.market import analyze_instant_sell, card as market_card

NOW = 1_797_800_000
BUYER = "0:" + "1" * 64
MP_ADDR = "0:9a9cb80adfbd1662f5108766d73355ac2c03304fda1d25a479670e34efcd72b3"
FEE_MA = "0:3718704898d8c4e29f609426864626f43a07f014a2b25a91b8732caf6c0165b0"
FEE_GG = "0:bee7a3d7b8c06f9552032c3880a56a74b702ad8b224f42bfb1ac1c33bd719080"
GG_MP = "0:584ee61b2dff0837116d0fcb5078d93964bcbe9c05fd6a141b1bfca5d6a43e18"
OTHER = "0:" + "9" * 64


@pytest.fixture(scope="module")
def reg():
    return load_registry()


def _make_marketapp_co_boc(
    *,
    collection: str,
    price_nano: int = 7 * 10**9,
    fee_per_item_nano: int = 70_000_000,
    filled_count: int = 1,
    state: int = 1,
    created_at: int = NOW - 600,
    finish_at: int = NOW + 86_400,
    whitelist_url: str | None = "https://fra1.digitaloceanspaces.com/marketapp/orders/test",
) -> str:
    r0 = (
        begin_cell()
        .store_uint(state, 3)
        .store_uint(created_at, 32)
        .store_uint(finish_at, 32)
        .store_coins(price_nano)
        .store_coins(fee_per_item_nano * filled_count)
        .store_coins(0)
        .end_cell()
    )
    r1 = (
        begin_cell()
        .store_address(Address(FEE_MA))
        .store_coins(fee_per_item_nano)
        .store_address(Address(FEE_MA))
        .store_coins(0)
        .end_cell()
    )
    r2_b = begin_cell().store_address(Address(collection))
    if whitelist_url:
        u_cell = begin_cell().store_bytes(b"\x01" + whitelist_url.encode("utf-8")).end_cell()
        r2_b = r2_b.store_ref(u_cell)
    r2 = r2_b.end_cell()
    root = (
        begin_cell()
        .store_address(Address(BUYER))
        .store_address(Address(MP_ADDR))
        .store_uint(0x123456, 256)
        .store_ref(r0)
        .store_ref(r1)
        .store_ref(r2)
        .end_cell()
    )
    return base64.b64encode(root.to_boc()).decode()


def _make_getgems_co_boc(
    *,
    collection: str,
    price_nano: int = 8 * 10**9,
    filled_count: int = 1,
    total_count: int = 3,
    complete: bool = False,
    created_at: int = NOW - 600,
    finish_at: int = NOW + 86_400,
) -> str:
    addrs = (
        begin_cell()
        .store_address(Address(GG_MP))
        .store_address(Address(BUYER))
        .store_address(Address(collection))
        .end_cell()
    )
    fees = (
        begin_cell()
        .store_address(Address(FEE_GG))
        .store_uint(1, 32)
        .store_uint(100, 32)
        .store_address(Address(OTHER))
        .store_uint(0, 32)
        .store_uint(100, 32)
        .end_cell()
    )
    empty = begin_cell().end_cell()
    root = (
        begin_cell()
        .store_uint(1 if complete else 0, 1)
        .store_uint(created_at, 32)
        .store_uint(finish_at, 32)
        .store_ref(addrs)
        .store_coins(price_nano)
        .store_ref(fees)
        .store_ref(empty)
        .store_uint(42, 256)
        .store_ref(empty)
        .store_coins(price_nano * total_count)
        .store_uint(filled_count, 64)
        .store_uint(total_count, 64)
        .end_cell()
    )
    return base64.b64encode(root.to_boc()).decode()


def test_marketapp_collection_offer_decoder_and_registry(reg):
    gift_coll = next(c for c in reg.collections.values() if c.gift)
    boc_active = _make_marketapp_co_boc(collection=gift_coll.address, price_nano=7 * 10**9, filled_count=2, state=1)
    co = marketapp_data.collection_offer_details(boc_active)
    assert co is not None
    assert co.state_name == "ACTIVE" and co.complete is False
    assert co.price_per_item_nano == 7 * 10**9 and co.filled_count == 2
    assert co.fee_percent == 1 and co.collection == gift_coll.address
    assert co.whitelist_url and "marketapp/orders/test" in co.whitelist_url

    boc_cancel = _make_marketapp_co_boc(collection=gift_coll.address, state=2, whitelist_url=None)
    co2 = marketapp_data.collection_offer_details(boc_cancel)
    assert co2 is not None and co2.state_name == "CANCELLED" and co2.complete is True and co2.whitelist_url is None

    assert marketapp_data.collection_offer_details(None) is None
    assert marketapp_data.collection_offer_details("not-a-boc") is None

    # Verified in registry
    ma_code = reg.contract_codes.get("1A1uzNc+JX4/tU6wJgPyiEWCQBM7rELqXvpfCc0QDmQ=")
    assert ma_code is not None and ma_code.type == "collection_offer" and ma_code.version == "marketapp_v1" and ma_code.confirmed


def test_getgems_read_client_opt_in_and_mock_orderbook(monkeypatch, reg):
    monkeypatch.delenv("GETGEMS_API_KEY", raising=False)
    gg_off = GetgemsReadClient()
    assert gg_off.configured is False
    assert gg_off.collection_offers("0:" + "a" * 64) == ([], None)
    assert gg_off.offchain_floor("0:" + "a" * 64) == (None, None)

    gift_coll = next(c for c in reg.collections.values() if c.gift)
    secret_key = "SUPER_SECRET_GETGEMS_KEY_123"

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("Authorization") == secret_key
        if "/v1/offers/collection/" in req.url.path:
            return httpx.Response(200, json={
                "success": True,
                "response": {
                    "cursor": None,
                    "items": [
                        {
                            "isCollectionOffer": True,
                            "currency": "TON",
                            "fullPrice": str(8_000_000_000),
                            "profitPrice": str(7_920_000_000),
                            "offerAddress": "0:" + "b" * 64,
                            "collectionAddress": gift_coll.address,
                            "purchasedQuantity": 0,
                            "maxQuantity": 5,
                            "finishAt": NOW + 3600,
                            "isOffchain": False,
                            "isAutoBuy": False,
                            "attributes": [{"trait": "Backdrop", "values": ["Black"]}],
                        }
                    ],
                },
            })
        if "/v1/nfts/offchain/on-sale/" in req.url.path:
            return httpx.Response(200, json={
                "success": True,
                "response": {
                    "items": [
                        {"sale": {"currency": "TON", "fullPrice": str(9_500_000_000)}},
                        {"sale": {"currency": "TON", "fullPrice": str(11_000_000_000)}},
                    ]
                },
            })
        return httpx.Response(401, json={"success": False})

    with httpx.Client(transport=httpx.MockTransport(handler)) as hc:
        gg = GetgemsReadClient(api_key=secret_key, client=hc)
        offers, err = gg.collection_offers(gift_coll.address)
        assert err is None and len(offers) == 1
        assert offers[0]["filled_count"] == 0 and offers[0]["total_count"] == 5
        assert offers[0]["attributes"] == [{"trait": "Backdrop", "values": ["Black"]}]

        off, err2 = gg.offchain_floor(gift_coll.address)
        assert err2 is None and off["min_nano"] == 9_500_000_000

        # Error messages must NEVER leak the secret key
        _, err3 = gg._get("/v1/unauthorized")
        assert err3 is not None and secret_key not in err3


def test_analyze_instant_sell_merges_getgems_marketapp_and_api_spreads(reg):
    gift_coll = next(c for c in reg.collections.values() if c.gift)
    gg_code = next(h for h, cc in reg.contract_codes.items() if cc.type == "collection_offer" and cc.version == "v1")
    ma_code = next(h for h, cc in reg.contract_codes.items() if cc.type == "collection_offer" and cc.version == "marketapp_v1")

    c_gg = "0:" + "c" * 64
    c_ma = "0:" + "d" * 64
    c_api = "0:" + "e" * 64
    bundle = {
        "scope": "instant_sell",
        "fetched_at": NOW,
        "collection_address": gift_coll.address,
        "scanned_contracts": 2,
        "account_states": {
            c_gg: {"code_hash": gg_code, "data_boc": _make_getgems_co_boc(collection=gift_coll.address, price_nano=7_500_000_000)},
            c_ma: {"code_hash": ma_code, "data_boc": _make_marketapp_co_boc(collection=gift_coll.address, price_nano=7_000_000_000)},
        },
        "api_used": True,
        "api_offers": [
            {
                "contract": c_api,
                "collection": gift_coll.address,
                "price_nano": 8_000_000_000,
                "filled_count": 0,
                "total_count": 4,
                "finish_at": NOW + 3600,
                "active": True,
                "is_offchain": False,
                "attributes": [{"trait": "Model", "values": ["Rare"]}],
            }
        ],
        "offchain_floor": {"count_sampled": 10, "min_nano": 9_500_000_000},
        "fixed_floors": {gift_coll.address: {"floor_nano": 10 * 10**9, "priced_count": 20}},
        "liquidity_by_collection": {
            gift_coll.address: {"liquidity_tier": "high", "sales_per_day": 30.0, "recent_sale_median_nano": 10 * 10**9}
        },
        "errors": [],
    }
    res = analyze_instant_sell(bundle, reg, collection_address=gift_coll.address, limit=10)
    assert res["complete"] is True and len(res["items"]) == 3
    assert res["collection_summary"]["fixed_floor_gram"] == "10"
    assert res["collection_summary"]["offchain_floor_gram"] == "9.5"
    assert res["collection_summary"]["max_safe_bid_gram"] == "8.5"
    assert res["collection_summary"]["top_active_bid_gram"] == "7.5"
    assert res["collection_summary"]["recommended_bid_gram"] == "7.55"
    assert all(it["outbid_viable"] is True for it in res["items"])

    text = "\n".join(market_card(res, Labels()))
    assert "Instant Sell" in text and "потолок безоп. бида 8.5 GRAM" in text and "реком. бид 7.55 GRAM" in text

    # Guard accepts scope="instant_sell"
    args, err = guard.check_call(MARKET, '{"scope": "instant_sell"}', "Проверь instant sell офферы")
    assert err is None and args["scope"] == "instant_sell"


def test_paper_collection_bid_kill_switch_and_live_fill(reg, tmp_path):
    gift_colls = [c for c in reg.collections.values() if c.gift][:2]
    c_kill, c_fill = gift_colls[0], gift_colls[1]
    gg_code = next(h for h, cc in reg.contract_codes.items() if cc.type == "collection_offer" and cc.version == "v1")
    matched_offer = "0:" + "f" * 64
    ts = float(NOW)

    store = GiftStore(tmp_path / "gifts.sqlite")
    try:
        for idx, (ce, fl) in enumerate([(c_kill, 8_200_000_000), (c_fill, 10_000_000_000)]):
            cid = store._collection_id(ce.address)
            mid = store._trait_id("model", f"M{idx}")
            with store._db:
                store._db.execute("UPDATE collection SET synced_at = ?, full_at = ?, gifts = 10 WHERE id = ?", (ts, ts, cid))
                store._db.execute("INSERT INTO listing_sync(collection, full_at, quick_at, on_sale_count, priced_count, floor_nano) VALUES (?, ?, ?, 10, 10, ?)", (cid, ts, ts, fl))
                gb = bytes.fromhex(f"{0x5000 + idx:064x}")
                store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid, 100 + idx, mid))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?, ?, ?, ?, 'priced', ?, NULL)", (gb, cid, f"0:{0x6000 + idx:064x}", fl, ts))

        class _FakeTC:
            def get(self, path: str, params=None):
                if path == "/transactions":
                    return {"transactions": [{"in_msg": {"source": matched_offer.upper()}}]}
                if path == "/accountStates":
                    return {
                        "accounts": [
                            {
                                "address": matched_offer.upper(),
                                "code_hash": gg_code,
                                "data_boc": _make_getgems_co_boc(
                                    collection=c_fill.address,
                                    price_nano=7_800_000_000,
                                    filled_count=1,
                                    total_count=2,
                                    created_at=NOW - 300,
                                ),
                            }
                        ]
                    }
                return {}

        with PaperJournal(tmp_path / "journal.sqlite", starting_bankroll_gram=100) as j:
            # 1. c_kill: bid 8.0 GRAM while fixed floor fell to 8.2 GRAM (<= 8.0 * 1.08 = 8.64) -> KILL SWITCH!
            d_kill = j.record_decision(
                action="collection_bid", asset_address=c_kill.address, collection=c_kill.name,
                marketplace="Getgems", entry_gram=8, target_exit_gram=10,
                thesis="Instant Sell бид 8 GRAM при флоре 10", now_ts=NOW - 1000,
            )
            # 2. c_fill: bid 8.0 GRAM while fixed floor is 10.0 GRAM and a real offer filled at 7.8 GRAM -> FILLED!
            d_fill = j.record_decision(
                action="collection_bid", asset_address=c_fill.address, collection=c_fill.name,
                marketplace="Getgems", entry_gram=8, target_exit_gram=10,
                thesis="Instant Sell бид 8 GRAM при флоре 10", now_ts=NOW - 1000,
            )
            assert j.portfolio_report()["available_cash_gram"] == "84"

            res = run_watch_cycle(
                client=_FakeTC(), journal=j, store=store, registry=reg,
                config=MonitorConfig(auto_settle=True, scan_market=False),
                state_path=tmp_path / "state.json",
                now=lambda: ts,
            )
            by_kind = {e.kind: e for e in res["events"]}
            assert "COLLECTION_BID_KILL_SWITCH" in by_kind and by_kind["COLLECTION_BID_KILL_SWITCH"].decision_id == d_kill["id"]
            assert "COLLECTION_BID_FILLED" in by_kind and by_kind["COLLECTION_BID_FILLED"].decision_id == d_fill["id"]
            assert res["settled_count"] == 2

            # Verify journal state: d_kill cancelled (-0.1 cancel gas), d_fill converted to open `buy` at 8 GRAM!
            rows = {r["id"]: r for r in j.list_decisions(limit=10)}
            assert rows[d_kill["id"]]["status"] == "closed" and rows[d_kill["id"]]["outcome"] == "cancelled"
            assert rows[d_fill["id"]]["status"] == "open" and rows[d_fill["id"]]["action"] == "buy"
            assert rows[d_fill["id"]]["entry_gram"] == "8"

            msgs = format_telegram_messages(res)
            assert len(msgs) == 1
            assert "МОЙ ПОРТФЕЛЬ" in msgs[0] and "Kill-Switch Instant Sell" in msgs[0] and "Исполнен Instant Sell бид" in msgs[0]
    finally:
        store.close()
