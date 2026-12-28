"""Pure unit tests for mena_agent.monitor (Shadow Mode portfolio & market watcher). No network."""

from __future__ import annotations

import base64

import pytest
from pytoniq_core import Address, begin_cell

from mena_agent.chain.units import GRAM
from mena_agent.journal import PaperJournal
from mena_agent.monitor import MonitorConfig, format_report, run_watch_cycle
from mena_agent.registry import load as load_registry
from mena_agent.ton.address import to_friendly
from mena_agent.tools.gifts.store import GiftStore

NOW = 1_797_700_000
W1 = "0:" + "1" * 64
W2 = "0:" + "2" * 64
W3 = "0:" + "3" * 64
OTHER = "0:" + "9" * 64
NFT_SOON = "0:" + "a" * 64
NFT_OUTBID = "0:" + "b" * 64
NFT_WON = "0:" + "c" * 64
NFT_BUY = "0:" + "d" * 64
SALE_BUY = "0:" + "e" * 64
NFT_P2P = "0:" + "f" * 64


@pytest.fixture(scope="module")
def reg():
    return load_registry()


def _teleitem_boc(
    coll: str,
    owner: str,
    *,
    has_auction: bool,
    last_bid_nano: int = 0,
    min_bid_nano: int = 0,
    end_time: int = 0,
    bidder: str | None = None,
) -> str:
    cfg = begin_cell().store_uint(1, 256).store_address(Address(coll)).end_cell()
    content = begin_cell().store_uint(0, 8).end_cell()
    roy = begin_cell().store_uint(5, 16).store_uint(100, 16).store_address(Address(OTHER)).end_cell()
    auc = None
    if has_auction:
        lb = None
        if bidder and last_bid_nano > 0:
            lb = begin_cell().store_address(Address(bidder)).store_coins(last_bid_nano).store_uint(NOW - 60, 32).end_cell()
        ast = begin_cell().store_maybe_ref(lb).store_coins(min_bid_nano).store_uint(end_time, 32).end_cell()
        acfg = (
            begin_cell()
            .store_address(Address(owner))
            .store_coins(min_bid_nano)
            .store_coins(100 * 10**9)
            .store_uint(5, 8)
            .store_uint(3600, 32)
            .store_uint(604800, 32)
            .end_cell()
        )
        auc = begin_cell().store_ref(ast).store_ref(acfg).end_cell()
    st = begin_cell().store_address(Address(owner)).store_ref(content).store_maybe_ref(auc).store_ref(roy).end_cell()
    return base64.b64encode(begin_cell().store_ref(cfg).store_maybe_ref(st).end_cell().to_boc()).decode()


GETGEMS_MP = "0:584ee61b2dff0837116d0fcb5078d93964bcbe9c05fd6a141b1bfca5d6a43e18"


def _v3r3_sale_boc(
    price_nano: int,
    nft: str,
    seller: str,
    fee_wallet: str,
    *,
    complete: bool,
    created_at: int = NOW - 3600,
) -> str:
    fees = begin_cell().store_address(Address(fee_wallet)).store_coins(price_nano // 20).store_address(Address(OTHER)).store_coins(0).end_cell()
    c = (
        begin_cell()
        .store_bit(1 if complete else 0)
        .store_uint(created_at, 32)
        .store_address(Address(GETGEMS_MP))
        .store_address(Address(nft))
        .store_address(Address(seller))
        .store_coins(price_nano)
        .store_ref(fees)
        .end_cell()
    )
    return base64.b64encode(c.to_boc()).decode()


class _FakeToncenter:
    def __init__(self, states: dict[str, dict], nft_items: dict[str, dict]):
        self.states = {k.upper(): v for k, v in states.items()}
        self.nft_items = {k.upper(): v for k, v in nft_items.items()}

    def get(self, path: str, params=None):
        if path == "/accountStates":
            addrs = [v.upper() for k, v in (params or []) if k == "address"]
            return {"accounts": [{"address": a, **self.states[a]} for a in addrs if a in self.states]}
        if path == "/nft/items":
            addrs = [v.upper() for k, v in (params or []) if k == "address"]
            return {"nft_items": [{"address": a, **self.nft_items[a]} for a in addrs if a in self.nft_items]}
        return {}


def test_monitor_detects_ending_soon_outbid_won_buy_sold_and_p2p_change(reg, tmp_path):
    gift_coll = next(c for c in reg.collections.values() if c.gift)
    tm_code = next(h for h, c in reg.contract_codes.items() if c.type == "telemint" and c.version == "gifts_v2")
    v3r3_code = next(h for h, c in reg.contract_codes.items() if c.type == "fixprice_sale" and c.version == "v3r3")
    gg_fee = next(a for a, f in reg.fee_wallets.items() if f.marketplace == "Getgems" and f.confirmed)

    with PaperJournal(tmp_path / "journal.sqlite", starting_bankroll_gram=200) as j:
        j.record_decision(
            action="bid", entry_gram=15, asset_address=to_friendly(NFT_SOON),
            contract_address=to_friendly(NFT_SOON), collection=gift_coll.name, marketplace="Fragment",
            offer_checked=True, thesis="Auction ending in 15 min below max_bid", now_ts=NOW - 3600,
        )
        b_outbid = j.record_decision(
            action="bid", entry_gram=10, asset_address=to_friendly(NFT_OUTBID),
            contract_address=to_friendly(NFT_OUTBID), collection=gift_coll.name, marketplace="Fragment",
            offer_checked=True, thesis="Auction outbid live above ceiling", now_ts=NOW - 3600,
        )
        b_won = j.record_decision(
            action="bid", entry_gram=20, est_fee_gram=1, target_exit_gram=28,
            asset_address=to_friendly(NFT_WON), contract_address=to_friendly(NFT_WON),
            collection=gift_coll.name, marketplace="Fragment",
            offer_checked=True, thesis="Auction finished at 14 GRAM <= 20 GRAM", now_ts=NOW - 7200,
        )
        j.record_decision(
            action="buy", entry_gram=12, asset_address=to_friendly(NFT_BUY),
            contract_address=to_friendly(SALE_BUY), collection=gift_coll.name, marketplace="Getgems",
            offer_checked=True, thesis="Fixed buy listing sold on mainnet", now_ts=NOW - 7200,
        )
        j.record_decision(
            action="make_offer", entry_gram=9, asset_address=to_friendly(NFT_P2P),
            contract_address=None, collection=gift_coll.name, marketplace="Getgems",
            offer_checked=True, thesis="Unlisted P2P offer", now_ts=NOW - 3600,
        )

        states = {
            NFT_SOON: {
                "status": "active", "code_hash": tm_code,
                "data_boc": _teleitem_boc(gift_coll.address, W1, has_auction=True, last_bid_nano=10 * 10**9, min_bid_nano=11 * 10**9, end_time=NOW + 15 * 60, bidder=W2),
            },
            NFT_OUTBID: {
                "status": "active", "code_hash": tm_code,
                "data_boc": _teleitem_boc(gift_coll.address, W1, has_auction=True, last_bid_nano=11 * 10**9, min_bid_nano=12 * 10**9, end_time=NOW + 7200, bidder=W2),
            },
            NFT_WON: {
                "status": "active", "code_hash": tm_code,
                "data_boc": _teleitem_boc(gift_coll.address, W2, has_auction=False),
            },
            SALE_BUY: {
                "status": "active", "code_hash": v3r3_code,
                "data_boc": _v3r3_sale_boc(12 * 10**9, NFT_BUY, W1, gg_fee, complete=True),
            },
        }
        nft_items = {NFT_P2P: {"owner_address": W1, "on_sale": False}}
        fake_client = _FakeToncenter(states, nft_items)

        def fake_history(addr, **kwargs):
            if addr == NFT_WON:
                return {"sales": [{"kind": "sale", "time": "2026-12-20T00:00:00Z", "marketplace": "Fragment", "payment": [{"currency": GRAM, "exact": True, "minimal_units": 14 * 10**9}]}]}
            if addr == NFT_BUY:
                return {"sales": [{"kind": "sale", "time": "2026-12-20T00:10:00Z", "marketplace": "Getgems", "payment": [{"currency": GRAM, "exact": True, "minimal_units": 12 * 10**9}]}]}
            return {"sales": []}

        state_file = tmp_path / "monitor_state.json"
        res = run_watch_cycle(
            client=fake_client, journal=j, registry=reg,
            config=MonitorConfig(ending_soon_minutes=30, auto_settle=True, scan_market=False),
            state_path=state_file, history_fn=fake_history, now=lambda: float(NOW),
        )
        kinds = {ev.kind for ev in res["events"]}
        assert kinds == {"AUCTION_ENDING_SOON", "AUCTION_OUTBID", "AUCTION_WON", "BUY_LISTING_SOLD"}
        assert res["settled_count"] == 2  # b_outbid closed + b_won converted to open buy

        # Verify journal accounting: b_outbid closed as outbid, b_won converted to open buy at conservative +5% step (14 -> 14.7 GRAM)!
        all_rows = {d["id"]: d for d in j.list_decisions(limit=20)}
        assert all_rows[b_outbid["id"]]["status"] == "closed" and all_rows[b_outbid["id"]]["outcome"] == "outbid"
        assert all_rows[b_won["id"]]["status"] == "open" and all_rows[b_won["id"]]["action"] == "buy"
        assert all_rows[b_won["id"]]["entry_gram"] == "14.7"
        ev_won = next(ev for ev in res["events"] if ev.kind == "AUCTION_WON")
        assert ev_won.data["market_close_gram"] == "14" and ev_won.data["win_gram"] == "14.7"
        assert j.portfolio_report()["realized_pnl_gram"] == "0"  # zero fake loss!

        # Pass 2: P2P owner changes W1 -> W3 and BUY_LISTING_SOLD is NOT duplicated
        fake_client.nft_items[NFT_P2P.upper()] = {"owner_address": W3, "on_sale": False}
        res2 = run_watch_cycle(
            client=fake_client, journal=j, registry=reg,
            config=MonitorConfig(ending_soon_minutes=30, auto_settle=True, scan_market=False),
            state_path=state_file, history_fn=fake_history, now=lambda: float(NOW + 60),
        )
        kinds2 = {ev.kind for ev in res2["events"]}
        assert "P2P_OWNER_CHANGED" in kinds2
        assert "BUY_LISTING_SOLD" not in kinds2
        assert "Монитор Shadow Mode" in format_report(res)


def test_monitor_market_snipe_deduplicates_open_skipped_and_cooldown(reg, tmp_path):
    gift_coll = next(c for c in reg.collections.values() if c.gift)
    store = GiftStore(tmp_path / "gifts.sqlite")
    try:
        cid = store._collection_id(gift_coll.address)
        mid_rare = store._trait_id("model", "RareModel")
        mid_base = store._trait_id("model", "BaseModel")
        ts = float(NOW)
        with store._db:
            store._db.execute("UPDATE collection SET synced_at = ?, full_at = ?, gifts = 30 WHERE id = ?", (ts, ts, cid))
            store._db.execute("INSERT INTO listing_sync(collection, full_at, quick_at, on_sale_count, priced_count, floor_nano) VALUES (?, ?, ?, 20, 20, ?)", (cid, ts, ts, 8 * 10**9))
            for i in range(5):
                gb = bytes.fromhex(f"{0x100 + i:064x}")
                store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid, 10 + i, mid_base))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at) VALUES (?, ?, ?, ?, 'priced', ?)", (gb, cid, f"0:{0x500 + i:064x}", 8 * 10**9, ts))
            for i in range(12):
                gb = bytes.fromhex(f"{0x200 + i:064x}")
                price = 10 if i == 0 else (25 + (i - 1) * 2)  # 60% discount!
                store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid, 100 + i, mid_rare))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at) VALUES (?, ?, ?, ?, 'priced', ?)", (gb, cid, f"0:{0x600 + i:064x}", price * 10**9, ts))
        store.save_collection_liquidity(gift_coll.address, {"sales_per_day": 40.0, "transfers_per_day": 250.0, "confirmed_sales": 15, "liquidity_tier": "high", "recent_sale_median_nano": 15 * 10**9, "recent_sale_max_nano": 24 * 10**9}, now=lambda: ts)

        with PaperJournal(tmp_path / "journal.sqlite", starting_bankroll_gram=200) as j:
            state_file = tmp_path / "state.json"
            fake = _FakeToncenter({}, {})
            cfg = MonitorConfig(
                scan_market=True, refresh_stale=False, verify_live_snipes=False,
                max_price_gram=40, min_sale_score=40.0,
            )
            r1 = run_watch_cycle(client=fake, journal=j, store=store, registry=reg, config=cfg, state_path=state_file, now=lambda: ts)
            assert r1["snipes_found"] == 1 and r1["events"][0].kind == "NEW_SNIPE_SALE"

            # Second pass within cooldown -> 0 duplicate alerts!
            r2 = run_watch_cycle(client=fake, journal=j, store=store, registry=reg, config=cfg, state_path=state_file, now=lambda: ts + 300)
            assert r2["snipes_found"] == 0 and not r2["events"]
    finally:
        store.close()


def test_telegram_notify_formatting_chunking_and_opt_in(monkeypatch):
    import httpx
    from mena_agent.monitor import (
        MonitorEvent,
        format_telegram_messages,
        send_telegram_alert,
        telegram_configured,
    )

    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert telegram_configured() is False
    assert send_telegram_alert("hello") == (False, None)

    nft_eq = to_friendly(NFT_BUY)
    res = {
        "as_of": "2026-12-20T14:41:11Z",
        "settled_count": 1,
        "events": [
            MonitorEvent("INFO_ONLY", "info", "ignored"),
            MonitorEvent(
                "BUY_LISTING_SOLD", "action", "Продан #26",
                decision_id=26, nft=nft_eq, collection="Jolly Chimps",
                data={"entry_gram": "15", "last_sale_gram": "14.5", "marketplace": "Getgems", "sale_time": "2026-12-20T14:34:05Z"},
            ),
            MonitorEvent(
                "NEW_SNIPE_SALE", "action", "Снайп 1",
                nft=to_friendly(NFT_SOON), collection="Skull Flowers",
                data={"number": 11812, "price_gram": "20", "next_lowest_gram": "45", "discount_pct": 55.6, "liquidity_tier": "high", "sales_per_day": 48.8, "driver": "backdrop=Electric Purple"},
            ),
            MonitorEvent(
                "NEW_SNIPE_AUCTION", "action", "Аукцион 1",
                nft=to_friendly(NFT_WON), collection="Voodoo Dolls",
                data={"number": 1341, "price_gram": "31.500000009", "next_lowest_gram": "85", "discount_pct": 62.9, "liquidity_tier": "high", "sales_per_day": 17.1, "driver": "model=Rare", "auction_ends_in_hours": 64.2},
            ),
        ],
    }
    msgs = format_telegram_messages(res, only_actionable=True)
    # Portfolio and new market candidates MUST be separated into distinct HTML messages!
    assert len(msgs) == 2
    assert "МОЙ ПОРТФЕЛЬ" in msgs[0] and "Купили лот из портфеля" in msgs[0] and "<blockquote>" in msgs[0]
    assert "INFO_ONLY" not in msgs[0] and f"https://tonviewer.com/{nft_eq}" in msgs[0]
    assert "НОВЫЕ КАНДИДАТЫ" in msgs[1] and "<pre>" in msgs[1] and "Фикс-продажи" in msgs[1] and "Аукционы" in msgs[1]
    assert "31.5" in msgs[1] and "31.500000009" not in msgs[1]

    posted: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        posted.append({"url": str(req.url), "json": req.read().decode()})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as hc:
        ok, err = send_telegram_alert(msgs[0], parse_mode="HTML", bot_token="FAKE_TOK", chat_id="12345", client=hc)
    assert ok is True and err is None and len(posted) == 1
    assert "/botFAKE_TOK/sendMessage" in posted[0]["url"]
    assert '"parse_mode": "HTML"' in posted[0]["json"] or '"parse_mode":"HTML"' in posted[0]["json"]


def test_monitor_rejects_stale_listing_illusory_wall_and_plain_backdrop(reg, tmp_path):
    from mena_agent.chain import sale_data
    from mena_agent.monitor import format_telegram_messages

    v3r3_code = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "v3r3")
    gift_colls = [c for c in reg.collections.values() if c.gift][:3]
    c_age, c_wall, c_bg = gift_colls[0].address, gift_colls[1].address, gift_colls[2].address
    ts = float(NOW)
    store = GiftStore(tmp_path / "gifts.sqlite")
    try:
        # 1. c_age: two candidates (one stale 334d old, one fresh 2d old) -> only fresh passes!
        cid_age = store._collection_id(c_age)
        m_old = store._trait_id("model", "OldModel")
        m_fresh = store._trait_id("model", "FreshModel")
        m_base = store._trait_id("model", "Base")
        stale_sale = f"0:{0x7100:064x}"
        fresh_sale = f"0:{0x7200:064x}"
        stale_nft = f"0:{0x2100:064x}"
        fresh_nft = f"0:{0x2200:064x}"
        with store._db:
            store._db.execute("UPDATE collection SET synced_at = ?, full_at = ?, gifts = 40 WHERE id = ?", (ts, ts, cid_age))
            store._db.execute("INSERT INTO listing_sync(collection, full_at, quick_at, on_sale_count, priced_count, floor_nano) VALUES (?, ?, ?, 30, 30, ?)", (cid_age, ts, ts, 8 * 10**9))
            for i in range(5):
                gb = bytes.fromhex(f"{0x2000 + i:064x}")
                store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid_age, 10 + i, m_base))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at) VALUES (?, ?, ?, ?, 'priced', ?)", (gb, cid_age, f"0:{0x7000 + i:064x}", 8 * 10**9, ts))
            for i in range(12):
                gb = bytes.fromhex(f"{0x2100 + i:064x}")
                price = 10 if i == 0 else (30 + (i - 1) * 2)  # 66.7% discount but 334d stale!
                sc = stale_sale if i == 0 else f"0:{0x7100 + i:064x}"
                store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid_age, 10100 + i, m_old))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at) VALUES (?, ?, ?, ?, 'priced', ?)", (gb, cid_age, sc, price * 10**9, ts))
            for i in range(12):
                gb = bytes.fromhex(f"{0x2200 + i:064x}")
                price = 12 if i == 0 else (26 + (i - 1) * 2)  # 53.8% discount and 2d fresh!
                sc = fresh_sale if i == 0 else f"0:{0x7200 + i:064x}"
                store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid_age, 10200 + i, m_fresh))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at) VALUES (?, ?, ?, ?, 'priced', ?)", (gb, cid_age, sc, price * 10**9, ts))
        store.save_collection_liquidity(c_age, {"sales_per_day": 40.0, "transfers_per_day": 300.0, "confirmed_sales": 15, "liquidity_tier": "high", "recent_sale_median_nano": 15 * 10**9, "recent_sale_max_nano": 35 * 10**9}, now=lambda: ts)

        # 2. c_wall: illusory asking wall (p0=10, p1=30 vs real sales med=9, max=16) -> blocked!
        cid_wall = store._collection_id(c_wall)
        m_wall = store._trait_id("model", "Squid")
        with store._db:
            store._db.execute("UPDATE collection SET synced_at = ?, full_at = ?, gifts = 30 WHERE id = ?", (ts, ts, cid_wall))
            store._db.execute("INSERT INTO listing_sync(collection, full_at, quick_at, on_sale_count, priced_count, floor_nano) VALUES (?, ?, ?, 17, 17, ?)", (cid_wall, ts, ts, 8 * 10**9))
            for i in range(5):
                gb = bytes.fromhex(f"{0x3000 + i:064x}")
                store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid_wall, 10 + i, m_base))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at) VALUES (?, ?, ?, ?, 'priced', ?)", (gb, cid_wall, f"0:{0x8000 + i:064x}", 8 * 10**9, ts))
            for i in range(12):
                gb = bytes.fromhex(f"{0x3100 + i:064x}")
                price = 10 if i == 0 else (30 + (i - 1) * 2)
                store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid_wall, 10300 + i, m_wall))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at) VALUES (?, ?, ?, ?, 'priced', ?)", (gb, cid_wall, f"0:{0x8100 + i:064x}", price * 10**9, ts))
        store.save_collection_liquidity(c_wall, {"sales_per_day": 30.0, "transfers_per_day": 500.0, "confirmed_sales": 5, "liquidity_tier": "high", "recent_sale_median_nano": 9 * 10**9, "recent_sale_max_nano": 16 * 10**9}, now=lambda: ts)

        # 3. c_bg: plain backdrop=Light Olive priced ABOVE its own model floor (10 >= 8.5) -> blocked!
        cid_bg = store._collection_id(c_bg)
        b_olive = store._trait_id("backdrop", "Light Olive")
        b_other = store._trait_id("backdrop", "Mint")
        m_acdc = store._trait_id("model", "AC/DC")
        with store._db:
            store._db.execute("UPDATE collection SET synced_at = ?, full_at = ?, gifts = 30 WHERE id = ?", (ts, ts, cid_bg))
            store._db.execute("INSERT INTO listing_sync(collection, full_at, quick_at, on_sale_count, priced_count, floor_nano) VALUES (?, ?, ?, 17, 17, ?)", (cid_bg, ts, ts, 8 * 10**9))
            for i in range(5):
                gb = bytes.fromhex(f"{0x4000 + i:064x}")
                store._db.execute("INSERT INTO gift(address, collection, number, model, backdrop) VALUES (?, ?, ?, ?, ?)", (gb, cid_bg, 10 + i, m_acdc, b_other))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at) VALUES (?, ?, ?, ?, 'priced', ?)", (gb, cid_bg, f"0:{0x9000 + i:064x}", 8_500_000_000, ts))
            for i in range(12):
                gb = bytes.fromhex(f"{0x4100 + i:064x}")
                price = 10 if i == 0 else (20 + (i - 1) * 2)
                store._db.execute("INSERT INTO gift(address, collection, number, model, backdrop) VALUES (?, ?, ?, ?, ?)", (gb, cid_bg, 10400 + i, m_acdc, b_olive))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at) VALUES (?, ?, ?, ?, 'priced', ?)", (gb, cid_bg, f"0:{0x9100 + i:064x}", price * 10**9, ts))
        store.save_collection_liquidity(c_bg, {"sales_per_day": 25.0, "transfers_per_day": 400.0, "confirmed_sales": 5, "liquidity_tier": "high", "recent_sale_median_nano": 12 * 10**9, "recent_sale_max_nano": 25 * 10**9}, now=lambda: ts)

        stale_boc = _v3r3_sale_boc(10 * 10**9, stale_nft, W1, OTHER, complete=False, created_at=NOW - 334 * 86400)
        fresh_boc = _v3r3_sale_boc(12 * 10**9, fresh_nft, W1, OTHER, complete=False, created_at=NOW - 2 * 86400)
        assert sale_data.details(stale_boc, "v3r3").created_at == NOW - 334 * 86400
        fake = _FakeToncenter(
            {
                stale_sale: {"code_hash": v3r3_code, "data_boc": stale_boc},
                fresh_sale: {"code_hash": v3r3_code, "data_boc": fresh_boc},
            },
            {
                stale_nft: {"owner_address": stale_sale, "real_owner": W1, "on_sale": True},
                fresh_nft: {"owner_address": fresh_sale, "real_owner": W1, "on_sale": True},
            },
        )
        with PaperJournal(tmp_path / "journal.sqlite", starting_bankroll_gram=200) as j:
            state_file = tmp_path / "state.json"
            cfg = MonitorConfig(scan_market=True, refresh_stale=False, max_price_gram=45, min_sale_score=40.0, max_listing_age_days=14)
            res = run_watch_cycle(client=fake, journal=j, store=store, registry=reg, config=cfg, state_path=state_file, now=lambda: ts)
            assert res["snipes_found"] == 1
            ev = res["events"][0]
            assert ev.kind == "NEW_SNIPE_SALE" and ev.nft == to_friendly(fresh_nft)
            assert ev.data["listing_age_days"] == 2
            msgs = format_telegram_messages(res)
            assert len(msgs) == 1 and "🆕 2д" in msgs[0]
    finally:
        store.close()


def test_monitor_tracks_fixed_sale_floor_drops_ignoring_auctions(reg, tmp_path):
    from mena_agent.monitor import format_telegram_messages

    gift_colls = [c for c in reg.collections.values() if c.gift][:3]
    c_port, c_mkt, c_auc = gift_colls[0], gift_colls[1], gift_colls[2]
    ts = float(NOW)
    store = GiftStore(tmp_path / "gifts.sqlite")
    try:
        for idx, (ce, base_price) in enumerate([(c_port, 20), (c_mkt, 25), (c_auc, 20)]):
            cid = store._collection_id(ce.address)
            mid = store._trait_id("model", f"M{idx}")
            with store._db:
                store._db.execute("UPDATE collection SET synced_at = ?, full_at = ?, gifts = 15 WHERE id = ?", (ts, ts, cid))
                store._db.execute("INSERT INTO listing_sync(collection, full_at, quick_at, on_sale_count, priced_count, floor_nano) VALUES (?, ?, ?, 12, 12, ?)", (cid, ts, ts, base_price * 10**9))
                for i in range(12):
                    gb = bytes.fromhex(f"{(idx + 1) * 0x1000 + i:064x}")
                    store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid, 100 + i, mid))
                    store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?, ?, ?, ?, 'priced', ?, NULL)", (gb, cid, f"0:{(idx + 1) * 0x5000 + i:064x}", (base_price + i) * 10**9, ts))
            store.save_collection_liquidity(ce.address, {"sales_per_day": 30.0, "transfers_per_day": 200.0, "confirmed_sales": 10, "liquidity_tier": "high"}, now=lambda: ts)

        with PaperJournal(tmp_path / "journal.sqlite", starting_bankroll_gram=200) as j:
            j.record_decision(
                action="buy", asset_address=NFT_BUY, collection=c_port.name, marketplace="Getgems",
                entry_gram=20, target_exit_gram=28, thesis="hold", now_ts=NOW,
            )
            state_file = tmp_path / "state.json"
            fake = _FakeToncenter({}, {})
            cfg = MonitorConfig(scan_market=True, refresh_stale=False, min_sale_score=99.0, min_auction_score=99.0)

            # Pass 1 initializes baselines -> 0 floor-drop alerts
            r1 = run_watch_cycle(client=fake, journal=j, store=store, registry=reg, config=cfg, state_path=state_file, now=lambda: ts)
            assert not [e for e in r1["events"] if "FLOOR_DROP" in e.kind]

            # Drop c_port fixed floor 20 -> 17 (-15% >= 10%), c_mkt 25 -> 19 (-24% >= 18%),
            # and add a cheap timed auction on c_auc (20 -> 8 auction ONLY, fixed floor still 20!)
            with store._db:
                store._db.execute("UPDATE listing SET price_nano = ? WHERE address = ?", (17 * 10**9, bytes.fromhex(f"{0x1000:064x}")))
                store._db.execute("UPDATE listing SET price_nano = ? WHERE address = ?", (19 * 10**9, bytes.fromhex(f"{0x2000:064x}")))
                gb_auc = bytes.fromhex(f"{0x3999:064x}")
                cid_auc = store._collection_id(c_auc.address)
                store._db.execute("INSERT INTO gift(address, collection, number) VALUES (?, ?, ?)", (gb_auc, cid_auc, 999))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?, ?, NULL, ?, 'priced', ?, ?)", (gb_auc, cid_auc, 8 * 10**9, ts + 900, NOW + 86400))

            r2 = run_watch_cycle(client=fake, journal=j, store=store, registry=reg, config=cfg, state_path=state_file, now=lambda: ts + 900)
            by_kind = {e.kind: e for e in r2["events"]}
            assert "PORTFOLIO_FLOOR_DROP" in by_kind and by_kind["PORTFOLIO_FLOOR_DROP"].collection == c_port.name
            assert "MARKET_FLOOR_DROP" in by_kind and by_kind["MARKET_FLOOR_DROP"].collection == c_mkt.name
            assert all(e.collection != c_auc.name for e in r2["events"])  # auction did NOT fake a floor drop!

            msgs = format_telegram_messages(r2)
            assert len(msgs) == 2
            assert "МОЙ ПОРТФЕЛЬ" in msgs[0] and "Просел флор коллекции в портфеле" in msgs[0]
            assert "ПРОСАДКА ФЛОРА" in msgs[1] and c_mkt.name in msgs[1]

            # Pass 3 within cooldown -> 0 duplicate floor-drop alerts
            r3 = run_watch_cycle(client=fake, journal=j, store=store, registry=reg, config=cfg, state_path=state_file, now=lambda: ts + 1800)
            assert not [e for e in r3["events"] if "FLOOR_DROP" in e.kind]
    finally:
        store.close()

