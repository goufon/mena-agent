"""Wave 3 regression tests: C4 auctions, H5/§4.1-4.3 daemon/dispatcher, H6 safe HTML,
H7 fail-closed snipes, M2 trait pagination/CollectionOffer, M3 exact SQL deltas,
§1.2 Policy Engine & CaMeL provenance, §3.1-3.3 honest Shadow Mode. Pure: no network.
"""

from __future__ import annotations

import base64
import json
import os
import threading
from html.parser import HTMLParser

import httpx
import pytest
from pytoniq_core import Address, begin_cell

from mena_agent.chain.units import GRAM
from mena_agent.journal import PaperJournal
from mena_agent.mcp import McpServer
from mena_agent.monitor import (
    BackgroundDispatcher,
    DispatcherConfig,
    MonitorConfig,
    MonitorEvent,
    ProcessLock,
    ProcessLockError,
    atomic_write_json,
    evaluate_synthetic_exits,
    format_telegram_messages,
    handle_bot_command,
    load_bot_offset,
    prune_old_files,
    run_watch_cycle,
    save_bot_offset,
    send_telegram_alert,
    split_telegram_html,
)
from mena_agent.registry import load as load_registry
from mena_agent.ton.address import to_friendly
from mena_agent.tools.gifts.store import GiftStore
from mena_agent.tools.offer.fetch import _trait_sales_30d

NOW = 1_798_000_000
W1 = "0:" + "1" * 64
W2 = "0:" + "2" * 64
OTHER = "0:" + "9" * 64
GETGEMS_MP = "0:584ee61b2dff0837116d0fcb5078d93964bcbe9c05fd6a141b1bfca5d6a43e18"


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
    max_bid_nano: int = 100 * 10**9,
    min_step_pct: int = 5,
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
            .store_coins(max_bid_nano)
            .store_uint(min_step_pct, 8)
            .store_uint(3600, 32)
            .store_uint(604800, 32)
            .end_cell()
        )
        auc = begin_cell().store_ref(ast).store_ref(acfg).end_cell()
    st = begin_cell().store_address(Address(owner)).store_ref(content).store_maybe_ref(auc).store_ref(roy).end_cell()
    return base64.b64encode(begin_cell().store_ref(cfg).store_maybe_ref(st).end_cell().to_boc()).decode()


def _getgems_v4r1_auction_boc(
    *,
    nft: str,
    owner: str,
    fee_wallet: str,
    min_bid_nano: int,
    last_bid_nano: int,
    min_step_pct: int,
    end_time: int,
    max_bid_nano: int = 0,
    ended: bool = False,
    canceled: bool = False,
) -> str:
    fees = (
        begin_cell()
        .store_address(Address(fee_wallet))
        .store_address(Address(OTHER))
        .store_uint(5, 32)
        .store_uint(100, 32)
        .store_uint(5, 32)
        .store_uint(100, 32)
        .end_cell()
    )
    const = (
        begin_cell()
        .store_address(Address(GETGEMS_MP))
        .store_coins(min_bid_nano)
        .store_coins(max_bid_nano)
        .store_uint(min_step_pct, 7)
        .store_uint(300, 17)
        .store_address(Address(nft))
        .store_uint(NOW - 3600, 32)
        .end_cell()
    )
    root = (
        begin_cell()
        .store_bit(1 if ended else 0)
        .store_bit(1 if canceled else 0)
        .store_address(Address(W2) if last_bid_nano > 0 else None)
        .store_coins(last_bid_nano)
        .store_uint(NOW - 120 if last_bid_nano > 0 else 0, 32)
        .store_uint(end_time, 32)
        .store_address(Address(owner))
        .store_uint(0, 64)
        .store_bit(0)  # has_jetton_data = False
        .store_ref(fees)
        .store_ref(const)
        .end_cell()
    )
    return base64.b64encode(root.to_boc()).decode()


def _getgems_v2_auction_boc(
    *,
    nft: str,
    owner: str,
    fee_wallet: str,
    min_bid_nano: int,
    last_bid_nano: int,
    min_step_nano: int,
    end_time: int,
) -> str:
    fees = (
        begin_cell()
        .store_address(Address(fee_wallet))
        .store_uint(5, 32)
        .store_uint(100, 32)
        .store_address(Address(OTHER))
        .store_uint(5, 32)
        .store_uint(100, 32)
        .end_cell()
    )
    const = (
        begin_cell()
        .store_int(0, 32)
        .store_address(Address(GETGEMS_MP))
        .store_coins(min_bid_nano)
        .store_coins(0)
        .store_coins(min_step_nano)
        .store_uint(300, 32)
        .store_address(Address(nft))
        .store_uint(NOW - 3600, 32)
        .end_cell()
    )
    root = (
        begin_cell()
        .store_bit(0)  # ended
        .store_bit(1)  # activated
        .store_bit(0)  # canceled
        .store_address(Address(W2) if last_bid_nano > 0 else None)
        .store_coins(last_bid_nano)
        .store_uint(NOW - 120 if last_bid_nano > 0 else 0, 32)
        .store_uint(end_time, 32)
        .store_address(Address(owner))
        .store_ref(fees)
        .store_ref(const)
        .end_cell()
    )
    return base64.b64encode(root.to_boc()).decode()


def _v3r3_sale_boc(price_nano: int, nft: str, seller: str, fee_wallet: str, *, complete: bool = False, created_at: int = NOW - 3600) -> str:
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
    def __init__(
        self,
        states: dict[str, dict] | None = None,
        transfers_pages: dict[int, list[dict]] | None = None,
        nft_items: dict[str, dict] | None = None,
    ):
        self.states = {k.upper(): v for k, v in (states or {}).items()}
        self.transfers_pages = transfers_pages or {}
        self.nft_items = {k.upper(): v for k, v in (nft_items or {}).items()}
        self.transfer_offsets: list[int] = []

    def get(self, path: str, params=None):
        if path == "/accountStates":
            addrs = [v.upper() for k, v in (params or []) if k == "address"]
            return {"accounts": [{"address": a, **self.states[a]} for a in addrs if a in self.states]}
        if path == "/nft/items":
            addrs = [v.upper() for k, v in (params or []) if k == "address"]
            return {"nft_items": [{"address": a, **self.nft_items[a]} for a in addrs if a in self.nft_items]}
        if path == "/nft/transfers":
            off = 0
            for k, v in params or []:
                if k == "offset":
                    off = int(v)
            self.transfer_offsets.append(off)
            return {"nft_transfers": self.transfers_pages.get(off, [])}
        return {}


class _TagBalanceChecker(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        self.stack.append(tag.lower())

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if not self.stack or self.stack[-1] != t:
            self.errors.append(f"mismatch close </{t}> with stack {self.stack}")
        else:
            self.stack.pop()


# --- 1. C4 + §3.2: Auctions ---

def test_c4_unstarted_fragment_getgems_min_next_stale_sale_and_conservative_fill(reg, tmp_path):
    gift_coll = next(c for c in reg.collections.values() if c.gift)
    tm_code = next(h for h, c in reg.contract_codes.items() if c.type == "telemint" and c.version == "gifts_v2")
    v4_code = next(h for h, c in reg.contract_codes.items() if c.type == "auction" and c.version == "v4r1")
    v2_code = next(h for h, c in reg.contract_codes.items() if c.type == "auction" and c.version == "v2")
    gg_fee = next(a for a, f in reg.fee_wallets.items() if f.marketplace == "Getgems" and f.confirmed)

    nft_unstarted = "0:" + "11" * 32
    nft_v4 = "0:" + "22" * 32
    auc_v4 = "0:" + "23" * 32
    nft_v2 = "0:" + "33" * 32
    auc_v2 = "0:" + "34" * 32
    nft_stale = "0:" + "44" * 32
    nft_step = "0:" + "55" * 32

    with PaperJournal(tmp_path / "j.sqlite", starting_bankroll_gram=500) as j:
        # 1) Unstarted Fragment watch_auction (end_time=3600 < 1e9) must stay open!
        d_un = j.record_decision(
            action="watch_auction", entry_gram=15, target_exit_gram=22,
            asset_address=to_friendly(nft_unstarted), contract_address=to_friendly(nft_unstarted),
            collection=gift_coll.name, marketplace="Fragment", offer_checked=True,
            thesis="Unstarted Fragment auction should not expire prematurely", now_ts=NOW - 3600,
        )
        # 2) Getgems v4r1: static min_bid=5 GRAM, last_bid=15 GRAM, step=5% -> min_next=15.75 > max_bid 15.5 -> OUTBID!
        d_v4 = j.record_decision(
            action="bid", entry_gram="15.5", target_exit_gram=22,
            asset_address=to_friendly(nft_v4), contract_address=to_friendly(auc_v4),
            collection=gift_coll.name, marketplace="Getgems", offer_checked=True,
            thesis="Getgems v4r1 auction with percent step", now_ts=NOW - 3600,
        )
        # 3) Getgems v2: static min_bid=5 GRAM, last_bid=14 GRAM, step=2 GRAM -> min_next=16 > max_bid 15 -> OUTBID!
        d_v2 = j.record_decision(
            action="bid", entry_gram=15, target_exit_gram=22,
            asset_address=to_friendly(nft_v2), contract_address=to_friendly(auc_v2),
            collection=gift_coll.name, marketplace="Getgems", offer_checked=True,
            thesis="Getgems v2 auction with coin step", now_ts=NOW - 3600,
        )
        # 4) Ended auction whose ONLY history sale is from BEFORE bid was placed -> AUCTION_ENDED_NO_SALE (not fake win!)
        d_stale = j.record_decision(
            action="bid", entry_gram=20, target_exit_gram=28,
            asset_address=to_friendly(nft_stale), contract_address=to_friendly(nft_stale),
            collection=gift_coll.name, marketplace="Fragment", offer_checked=True,
            thesis="Ended auction with only old pre-entry sale in history", now_ts=NOW - 1800,
        )
        # 5) §3.2 Conservative fill: market closed at 19.5 GRAM, max_bid=20 GRAM, step=5% -> 20.475 > 20 -> OUTBID!
        d_step = j.record_decision(
            action="bid", entry_gram=20, target_exit_gram=28,
            asset_address=to_friendly(nft_step), contract_address=to_friendly(nft_step),
            collection=gift_coll.name, marketplace="Fragment", offer_checked=True,
            thesis="Market closed at 19.5 GRAM right under 20 GRAM ceiling", now_ts=NOW - 7200,
        )

        states = {
            nft_unstarted: {
                "status": "active", "code_hash": tm_code,
                "data_boc": _teleitem_boc(gift_coll.address, W1, has_auction=True, min_bid_nano=10 * 10**9, end_time=3600),
            },
            auc_v4: {
                "status": "active", "code_hash": v4_code,
                "data_boc": _getgems_v4r1_auction_boc(
                    nft=nft_v4, owner=W1, fee_wallet=gg_fee,
                    min_bid_nano=5 * 10**9, last_bid_nano=15 * 10**9, min_step_pct=5, end_time=NOW + 7200,
                ),
            },
            auc_v2: {
                "status": "active", "code_hash": v2_code,
                "data_boc": _getgems_v2_auction_boc(
                    nft=nft_v2, owner=W1, fee_wallet=gg_fee,
                    min_bid_nano=5 * 10**9, last_bid_nano=14 * 10**9, min_step_nano=2 * 10**9, end_time=NOW + 7200,
                ),
            },
            nft_stale: {
                "status": "active", "code_hash": tm_code,
                "data_boc": _teleitem_boc(gift_coll.address, W1, has_auction=False),
            },
            nft_step: {
                "status": "active", "code_hash": tm_code,
                "data_boc": _teleitem_boc(gift_coll.address, W2, has_auction=False),
            },
        }

        def fake_history(addr, **kwargs):
            if addr == nft_stale:
                # Stale sale from 2025 (long before NOW - 1800)
                return {"sales": [{"kind": "sale", "time": "2025-05-01T00:00:00Z", "marketplace": "Fragment", "payment": [{"currency": GRAM, "exact": True, "minimal_units": 10 * 10**9}]}]}
            if addr == nft_step:
                return {"sales": [{"kind": "sale", "time": "2026-12-23T06:00:00Z", "marketplace": "Fragment", "payment": [{"currency": GRAM, "exact": True, "minimal_units": 19_500_000_000}]}]}
            return {"sales": []}

        res = run_watch_cycle(
            client=_FakeToncenter(states), journal=j, registry=reg,
            config=MonitorConfig(auto_settle=True, scan_market=False, conservative_auction_fill=True),
            state_path=tmp_path / "state.json",
            history_fn=fake_history,
            now=lambda: float(NOW),
        )
        by_id = {ev.decision_id: ev for ev in res["events"]}
        assert d_un["id"] not in by_id  # unstarted auction NOT closed or alerted
        assert by_id[d_v4["id"]].kind == "AUCTION_OUTBID"
        assert by_id[d_v2["id"]].kind == "AUCTION_OUTBID"
        assert by_id[d_stale["id"]].kind == "AUCTION_ENDED_NO_SALE"
        assert by_id[d_step["id"]].kind == "AUCTION_OUTBID"

        rows = {r["id"]: r for r in j.list_decisions(limit=None)}
        assert rows[d_un["id"]]["status"] == "open"
        assert rows[d_v4["id"]]["outcome"] == "outbid"
        assert rows[d_v2["id"]]["outcome"] == "outbid"
        assert rows[d_stale["id"]]["status"] == "closed" and rows[d_stale["id"]]["outcome"] == "expired"
        assert rows[d_step["id"]]["outcome"] == "outbid"


# --- 2. H7: Fail-closed live snipe & auction verification ---

def test_h7_fail_closed_sale_and_auction_snipe_verification(reg, tmp_path):
    gift_coll = next(c for c in reg.collections.values() if c.gift)
    v3r3_code = next(h for h, c in reg.contract_codes.items() if c.type == "fixprice_sale" and c.version == "v3r3")
    v4_code = next(h for h, c in reg.contract_codes.items() if c.type == "auction" and c.version == "v4r1")
    gg_fee = next(a for a, f in reg.fee_wallets.items() if f.marketplace == "Getgems" and f.confirmed)

    store = GiftStore(tmp_path / "gifts.sqlite")
    ts = float(NOW)
    try:
        cid = store._collection_id(gift_coll.address)
        m_sale_miss = store._trait_id("model", "FailClosedSaleMiss")
        m_sale_good = store._trait_id("model", "FailClosedSaleGood")
        m_auc_ended = store._trait_id("model", "FailClosedAucEnded")
        m_auc_good = store._trait_id("model", "FailClosedAucGood")
        m_base = store._trait_id("model", "Base")
        sale_missing_sc = f"0:{0xaa00:064x}"
        sale_good_sc = f"0:{0xaa50:064x}"
        sale_good_nft = f"0:{0xab50:064x}"
        auc_ended_sc = f"0:{0xac00:064x}"
        auc_good_sc = f"0:{0xac50:064x}"
        auc_good_nft = f"0:{0xad50:064x}"

        with store._db:
            store._db.execute("UPDATE collection SET synced_at = ?, full_at = ?, gifts = 60 WHERE id = ?", (ts, ts, cid))
            store._db.execute("INSERT INTO listing_sync(collection, full_at, quick_at, on_sale_count, priced_count, floor_nano) VALUES (?, ?, ?, 53, 53, ?)", (cid, ts, ts, 8 * 10**9))
            for i in range(5):
                gb = bytes.fromhex(f"{0xa000 + i:064x}")
                store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid, i + 1, m_base))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, listing_kind) VALUES (?, ?, ?, ?, 'priced', ?, 'fixed_sale')", (gb, cid, f"0:{0xa500 + i:064x}", 8 * 10**9, ts))
            # Model 1: cheapest sale missing from /accountStates (must be dropped fail-closed!)
            for i in range(12):
                gb = bytes.fromhex(f"{0xab00 + i:064x}")
                price = 10 if i == 0 else (28 + i)
                sc = sale_missing_sc if i == 0 else f"0:{0xaa10 + i:064x}"
                store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid, 100 + i, m_sale_miss))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, listing_kind) VALUES (?, ?, ?, ?, 'priced', ?, 'fixed_sale')", (gb, cid, sc, price * 10**9, ts))
            # Model 2: cheapest sale is a valid live v3r3 contract
            for i in range(12):
                gb = bytes.fromhex(f"{0xab50 + i:064x}")
                price = 11 if i == 0 else (28 + i)
                sc = sale_good_sc if i == 0 else f"0:{0xaa60 + i:064x}"
                store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid, 150 + i, m_sale_good))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, listing_kind) VALUES (?, ?, ?, ?, 'priced', ?, 'fixed_sale')", (gb, cid, sc, price * 10**9, ts))
            # Model 3: cheapest auction ended on-chain (must be dropped fail-closed!)
            for i in range(12):
                gb = bytes.fromhex(f"{0xad00 + i:064x}")
                price = 9 if i == 0 else (26 + i)
                sc = auc_ended_sc if i == 0 else f"0:{0xac10 + i:064x}"
                is_auc = i == 0
                store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid, 200 + i, m_auc_ended))
                store._db.execute(
                    "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) VALUES (?, ?, ?, ?, 'priced', ?, ?, ?)",
                    (gb, cid, sc, price * 10**9, ts, (NOW + 3600 * 6 if is_auc else None), ("auction" if is_auc else "fixed_sale")),
                )
            # Model 4: cheapest auction is active live v4r1
            for i in range(12):
                gb = bytes.fromhex(f"{0xad50 + i:064x}")
                price = 10 if i == 0 else (26 + i)
                sc = auc_good_sc if i == 0 else f"0:{0xac60 + i:064x}"
                is_auc = i == 0
                store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid, 250 + i, m_auc_good))
                store._db.execute(
                    "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) VALUES (?, ?, ?, ?, 'priced', ?, ?, ?)",
                    (gb, cid, sc, price * 10**9, ts, (NOW + 3600 * 6 if is_auc else None), ("auction" if is_auc else "fixed_sale")),
                )
        store.save_collection_liquidity(
            gift_coll.address,
            {"sales_per_day": 35.0, "transfers_per_day": 200.0, "confirmed_sales": 12, "liquidity_tier": "high",
             "recent_sale_median_nano": 15 * 10**9, "recent_sale_max_nano": 35 * 10**9},
            now=lambda: ts,
        )

        # Fail closed when /accountStates is completely empty -> 0 alerts!
        with PaperJournal(tmp_path / "j1.sqlite") as j1:
            r_empty = run_watch_cycle(
                client=_FakeToncenter({}), journal=j1, store=store, registry=reg,
                config=MonitorConfig(scan_market=True, refresh_stale=False, verify_live_snipes=True, verify_live_auctions=True, max_price_gram=45, min_sale_score=30.0, min_auction_score=20.0),
                state_path=tmp_path / "st1.json", now=lambda: ts,
            )
            assert r_empty["snipes_found"] == 0

        # When only valid live contracts exist, missing/ended ones are dropped and live ones pass!
        states = {
            sale_good_sc: {"status": "active", "code_hash": v3r3_code, "data_boc": _v3r3_sale_boc(11 * 10**9, sale_good_nft, W1, gg_fee)},
            auc_ended_sc: {"status": "active", "code_hash": v4_code, "data_boc": _getgems_v4r1_auction_boc(nft=f"0:{0xad00:064x}", owner=W1, fee_wallet=gg_fee, min_bid_nano=9 * 10**9, last_bid_nano=0, min_step_pct=5, end_time=NOW + 3600, ended=True)},
            auc_good_sc: {"status": "active", "code_hash": v4_code, "data_boc": _getgems_v4r1_auction_boc(nft=auc_good_nft, owner=W1, fee_wallet=gg_fee, min_bid_nano=10 * 10**9, last_bid_nano=0, min_step_pct=5, end_time=NOW + 3600 * 6)},
        }
        nft_items = {
            sale_good_nft: {"owner_address": sale_good_sc, "real_owner": W1, "on_sale": True},
            auc_good_nft: {"owner_address": auc_good_sc, "real_owner": W1, "on_sale": True},
        }
        with PaperJournal(tmp_path / "j2.sqlite") as j2:
            r_live = run_watch_cycle(
                client=_FakeToncenter(states, nft_items=nft_items), journal=j2, store=store, registry=reg,
                config=MonitorConfig(scan_market=True, refresh_stale=False, verify_live_snipes=True, verify_live_auctions=True, max_price_gram=45, min_sale_score=30.0, min_auction_score=20.0),
                state_path=tmp_path / "st2.json", now=lambda: ts,
            )
            snipe_nfts = {(e.kind, e.nft) for e in r_live["events"] if e.kind.startswith("NEW_SNIPE_")}
            assert snipe_nfts == {
                ("NEW_SNIPE_SALE", to_friendly(sale_good_nft)),
                ("NEW_SNIPE_AUCTION", to_friendly(auc_good_nft)),
            }
    finally:
        store.close()


# --- 3. H6: Safe Telegram HTML splitting & HTTP 400 fallback ---

def test_h6_split_telegram_html_balances_tags_and_http400_falls_back():
    lines = [
        f'<b>Лот #{i}</b> · &lt;rare &amp; clean&gt; · <a href="https://getgems.io/nft/EQ{i:044d}">Getgems</a> · <code>EQ{i:044d}</code>'
        for i in range(40)
    ]
    huge_html = "<blockquote>" + "\n".join(lines) + "</blockquote>"
    assert len(huge_html) > 4500
    chunks = split_telegram_html(huge_html, max_len=1200)
    assert len(chunks) >= 4
    for ch in chunks:
        assert len(ch) <= 1200
        parser = _TagBalanceChecker()
        parser.feed(ch)
        assert not parser.errors and not parser.stack
    # Every lot number preserved across chunks (no silent truncation!)
    joined = "\n".join(chunks)
    assert "Лот #0" in joined and "Лот #39" in joined

    # Edge cases from review (HIGH #3): no empty <blockquote></blockquote>, no sliced entities, strict <= max_len
    bq_big = "<blockquote>" + ("word " * 1550) + "</blockquote>"
    bq_chunks = split_telegram_html(bq_big, max_len=3900)
    assert len(bq_chunks) >= 2
    for ch in bq_chunks:
        assert len(ch) <= 3900
        assert ch != "<blockquote></blockquote>"
        p = _TagBalanceChecker()
        p.feed(ch)
        assert not p.errors and not p.stack

    ent_html = "<blockquote>" + ("&lt;24ч &amp; &quot;rare&quot; " * 20) + "</blockquote>"
    ent_chunks = split_telegram_html(ent_html, max_len=90)
    for ch in ent_chunks:
        assert len(ch) <= 90
        assert "&quo" not in ch or "&quot;" in ch  # entity never sliced mid-token!

    # HTTP 400 on HTML retries once as plain text without parse_mode
    calls: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.read().decode())
        calls.append(body)
        if body.get("parse_mode") == "HTML":
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: can't parse entities"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as hc:
        ok, err = send_telegram_alert("<b>Broken &lt;tag</b>", parse_mode="HTML", bot_token="TOK", chat_id="42", client=hc)
    assert ok is True and err is None and len(calls) == 2
    assert calls[0].get("parse_mode") == "HTML"
    assert "parse_mode" not in calls[1]
    assert calls[1]["text"] == "Broken <tag"


# --- 4. H5 / §4.1 / §4.3 / L2: Runtime & BackgroundDispatcher ---

def test_runtime_lock_atomic_json_offset_prune_and_background_dispatcher(tmp_path):
    # ProcessLock blocks concurrent acquisition
    lock_p = tmp_path / "daemon.lock"
    with ProcessLock(lock_p):
        with pytest.raises(ProcessLockError):
            with ProcessLock(lock_p):
                pass
    # Re-acquirable after release
    with ProcessLock(lock_p):
        pass

    # Atomic JSON + bot offset persistence
    cfg_p = tmp_path / "state.json"
    atomic_write_json(cfg_p, {"a": 1, "b": "ok"})
    assert json.loads(cfg_p.read_text(encoding="utf-8")) == {"a": 1, "b": "ok"}
    assert not list(tmp_path.glob("*.tmp"))

    bot_p = tmp_path / "bot_state.json"
    assert load_bot_offset(bot_p) is None
    save_bot_offset(987654, bot_p)
    assert load_bot_offset(bot_p) == 987654

    # Prune old files by age and max_files
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    old_f = logs_dir / "old.log"
    old_f.write_text("old", encoding="utf-8")
    os.utime(old_f, (NOW - 20 * 86400, NOW - 20 * 86400))
    for i in range(5):
        f = logs_dir / f"fresh_{i}.log"
        f.write_text(f"log {i}", encoding="utf-8")
        os.utime(f, (NOW - (10 - i) * 60, NOW - (10 - i) * 60))
    removed = prune_old_files(logs_dir, max_age_days=14, max_files=3, now_ts=float(NOW))
    assert removed == 3
    assert sorted(p.name for p in logs_dir.iterdir()) == ["fresh_2.log", "fresh_3.log", "fresh_4.log"]

    # BackgroundDispatcher: non-blocking + urgent coalescing
    gate = threading.Event()
    started_first = threading.Event()
    modes_seen: list[str] = []
    done_results: list = []

    def fake_runner(cmd, *, cwd, timeout_s, log_path):
        log_path.write_text("Session: sess-1\n", encoding="utf-8")
        if not modes_seen:
            modes_seen.append("first")
            started_first.set()
            gate.wait(timeout=5.0)
        else:
            modes_seen.append("second")
        return 0, False, "Session: sess-1\n"

    dcfg = DispatcherConfig(
        logs_dir=tmp_path / "hlogs",
        runs_log_path=tmp_path / "runs.jsonl",
        state_path=tmp_path / "dstate.json",
        cooldown_s=900.0,
    )
    bg = BackgroundDispatcher(
        config=dcfg,
        journal_path=tmp_path / "j.sqlite",
        runner=fake_runner,
        on_complete=lambda r: done_results.append(r),
        now=lambda: float(NOW),
    )
    ev_snipe = MonitorEvent("NEW_SNIPE_SALE", "action", "Snipe", nft=to_friendly(W1), data={"rank_score": 80})
    ev_urgent = MonitorEvent("WATCH_AUCTION_WINDOW", "critical", "Urgent window", decision_id=1, nft=to_friendly(W2))

    ok1, _ = bg.submit([ev_snipe])
    assert ok1 is True
    assert started_first.wait(timeout=3.0)
    assert bg.is_running is True

    # While running, non-urgent is dropped as busy, urgent is queued!
    ok2, reason2 = bg.submit([ev_snipe])
    assert ok2 is False and "busy" in (reason2 or "")
    ok3, reason3 = bg.submit([ev_urgent])
    assert ok3 is False and "очередь" in (reason3 or "")

    gate.set()
    assert bg.wait_idle(timeout=5.0) is True
    assert [r.mode for r in done_results] == ["snipes", "urgent_window"]


# --- 5. M2 & M3: Pagination + CollectionOffer exits + >500-row exact SQL deltas ---

def test_m2_trait_sales_30d_paginates_and_decodes_collection_offer_exits(reg, tmp_path):
    from mena_agent.chain import getgems_swap_data

    # Build a valid Getgems CollectionOffer v1 BoC so _trait_sales_30d recognizes Instant Sell fills
    co_code = next(h for h, c in reg.contract_codes.items() if c.type == "collection_offer" and c.version == "v1")
    gg_fee = next(a for a, f in reg.fee_wallets.items() if f.marketplace == "Getgems" and f.confirmed)
    buyer = "0:" + "7" * 64
    seller = "0:" + "8" * 64
    coll = next(c.address for c in reg.collections.values() if c.gift)
    co_addr = "0:" + "6" * 64
    nft_a = "0:" + "a1" * 32
    nft_b = "0:" + "b2" * 32

    addrs_cell = (
        begin_cell()
        .store_address(Address(GETGEMS_MP))
        .store_address(Address(buyer))
        .store_address(Address(coll))
        .end_cell()
    )
    fees_cell = (
        begin_cell()
        .store_address(Address(gg_fee))
        .store_uint(5, 32)
        .store_uint(100, 32)
        .store_address(Address(OTHER))
        .store_uint(5, 32)
        .store_uint(100, 32)
        .end_cell()
    )
    empty_cell = begin_cell().end_cell()
    co_boc = base64.b64encode(
        begin_cell()
        .store_bit(0)  # complete
        .store_uint(NOW - 1000, 32)  # created_at
        .store_uint(NOW + 86400, 32)  # finish_at
        .store_ref(addrs_cell)
        .store_coins(14 * 10**9)  # price_per_item
        .store_ref(fees_cell)
        .store_ref(empty_cell)  # payload
        .store_uint(0, 256)  # salt
        .store_ref(empty_cell)  # extra
        .store_coins(70 * 10**9)  # total_budget
        .store_uint(1, 64)  # filled_count
        .store_uint(5, 64)  # total_count
        .end_cell()
        .to_boc()
    ).decode()
    assert getgems_swap_data.collection_offer_details(co_boc, "v1") is not None

    store = GiftStore(tmp_path / "m2_gifts.sqlite")
    try:
        cid = store._collection_id(coll)
        mid = store._trait_id("model", "InstantTrait")
        with store._db:
            store._db.execute("UPDATE collection SET synced_at = ?, full_at = ?, gifts = 2 WHERE id = ?", (float(NOW), float(NOW), cid))
            store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, 1, ?)", (bytes.fromhex("a1" * 32), cid, mid))
            store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, 2, ?)", (bytes.fromhex("b2" * 32), cid, mid))

        # Page 0 has 100 dummy non-sale transfers; Page 1 (offset=100) has the Instant Sell CollectionOffer fill!
        page0 = [
            {"nft_address": nft_a, "old_owner": W1, "new_owner": W2, "transaction_now": NOW - 500 - i}
            for i in range(100)
        ]
        page1 = [
            {"nft_address": nft_b, "old_owner": seller, "new_owner": co_addr, "transaction_now": NOW - 200},
            {"nft_address": nft_b, "old_owner": co_addr, "new_owner": buyer, "transaction_now": NOW - 199},
        ]
        fake = _FakeToncenter(
            states={co_addr: {"status": "active", "code_hash": co_code, "data_boc": co_boc}},
            transfers_pages={0: page0, 100: page1},
        )
        res = _trait_sales_30d(fake, store, reg, coll, "model", "InstantTrait", now_ts=NOW)
        assert fake.transfer_offsets == [0, 100]  # proved pagination past first 100 transfers!
        assert res is not None and res["sales_count"] == 1
        assert res["median_nano"] == 14 * 10**9
    finally:
        store.close()


def test_m3_journal_exact_sql_deltas_work_beyond_500_rows(tmp_path):
    with PaperJournal(tmp_path / "big.sqlite", starting_bankroll_gram=10000) as j:
        # Insert 520 skip rows so total exceeds the legacy 500-row limit
        for i in range(520):
            j.record_decision(
                action="skip", entry_gram=1, asset_address=f"0:{i + 1:064x}",
                collection="Plush Pepes", thesis=f"Skip row number {i} for M3 pagination test", now_ts=NOW - 1000 + i,
            )
        prev_max = j.max_decision_id()
        prev_closed = j.closed_decision_ids()
        assert prev_max == 520 and not prev_closed

        d_new = j.record_decision(
            action="buy", entry_gram=10, asset_address=f"0:{9999:064x}",
            collection="Plush Pepes", thesis="Row 521 added after snapshot", now_ts=NOW,
        )
        assert j.max_decision_id() == 521
        assert [r["id"] for r in j.decisions_since(prev_max)] == [d_new["id"]]
        j.close_position(d_new["id"], outcome="sold", exit_gram=15, actual_fee_gram=1, now_ts=NOW + 60)
        newly_closed = j.closed_decision_ids() - prev_closed
        assert newly_closed == {d_new["id"]}
        assert j.decisions_by_ids(newly_closed)[0]["pnl_gram"] == "4"
        assert len(j.list_decisions(limit=None)) == 521


# --- 6. §1.2: Deterministic Policy Engine + CaMeL MCP Provenance ---

def test_policy_engine_enforces_position_collection_and_cash_caps(tmp_path):
    with PaperJournal(tmp_path / "pol.sqlite", starting_bankroll_gram=100) as j:
        # 1) Single position > 30% equity (31 > 30) blocked for buy AND watch_auction!
        with pytest.raises(ValueError, match="Policy Engine.*30%"):
            j.record_decision(
                action="buy", entry_gram=30, est_fee_gram=1, asset_address=f"0:{1:064x}",
                collection="Plush Pepes", thesis="Oversized single position above 30% cap",
                enforce_risk_caps=True,
            )
        with pytest.raises(ValueError, match="Policy Engine.*30%"):
            j.record_decision(
                action="watch_auction", entry_gram=31, target_exit_gram=40, asset_address=f"0:{2:064x}",
                collection="Plush Pepes", thesis="Oversized watch_auction above 30% cap",
                enforce_risk_caps=True,
            )

        # 2) Collection exposure > 40% blocked (25 + 20 = 45 > 40)
        j.record_decision(
            action="buy", entry_gram=25, asset_address=f"0:{3:064x}",
            collection="Plush Pepes", thesis="First valid position 25%",
            enforce_risk_caps=True,
        )
        with pytest.raises(ValueError, match="Policy Engine.*40%"):
            j.record_decision(
                action="buy", entry_gram=20, asset_address=f"0:{4:064x}",
                collection="Plush Pepes", thesis="Second position pushes collection to 45%",
                enforce_risk_caps=True,
            )

        # 3) Max 2 open positions in same collection (15 + 15 ok, 3rd blocked!)
        j.record_decision(
            action="buy", entry_gram=10, asset_address=f"0:{5:064x}",
            collection="Plush Pepes", thesis="Second position in Plush Pepes total 35%",
            enforce_risk_caps=True,
        )
        with pytest.raises(ValueError, match="Policy Engine.*лимит 2"):
            j.record_decision(
                action="buy", entry_gram=4, asset_address=f"0:{6:064x}",
                collection="Plush Pepes", thesis="Third position in same collection",
                enforce_risk_caps=True,
            )

        # 4) Free cash < 25% blocked (used 35, +25=60 ok, +20=80 -> free 20 < 25 blocked!)
        j.record_decision(
            action="buy", entry_gram=25, asset_address=f"0:{7:064x}",
            collection="Evil Eyes", thesis="Another collection position 25%",
            enforce_risk_caps=True,
        )
        with pytest.raises(ValueError, match="Policy Engine.*25%"):
            j.record_decision(
                action="buy", entry_gram=20, asset_address=f"0:{8:064x}",
                collection="Hex Pots", thesis="Would drop free cash to 20% < 25%",
                enforce_risk_caps=True,
            )


def _mcp_call(srv: McpServer, name: str, arguments: dict) -> dict:
    res, found = srv.call_tool(name, arguments)
    assert found is True
    return res


def test_camel_mcp_provenance_blocks_unverified_mismatched_and_critical_trades(tmp_path):
    nft_a = "0:" + "a" * 64
    sale_a = "0:" + "b" * 64
    nft_b = "0:" + "c" * 64
    sale_bad = "0:" + "d" * 64
    nft_bad = "0:" + "e" * 64
    nft_p2p = "0:" + "f" * 64
    nft_burned = "0:" + "1a" * 32
    nft_trap = "0:" + "1b" * 32
    coll_is = "0:" + "2c" * 32

    def fake_offer(args: dict) -> dict:
        addr = args["address"]
        # Unknown contract fallback (e.g. calling ton_check_offer on a raw NFT/wallet — CRITICAL #1 bypass test!)
        if addr == to_friendly(nft_bad):
            return {
                "as_of": "2026-12-27T00:00:00Z", "complete": True, "errors": [],
                "offer": {"kind": "sale", "platform": "direct", "status": None, "offer_id": None, "viewer": None, "escrow_variant": None, "expires_at": None},
                "sides": {"side1": {"wallet": None, "gram": "0", "nfts_count": 0, "jettons_count": 0},
                          "side2": {"wallet": None, "gram": "0", "nfts_count": 0, "jettons_count": 0}},
                "valuation": None,
                "contract": {"address": nft_bad, "deployed": True, "status": "active", "kind": "unknown"},
                "wallets": [], "nfts": [], "jettons": [],
                "signals": [{"code": "unknown_contract_code", "severity": "warning", "text": "Unknown code"}],
                "signals_summary": {"critical": 0, "warning": 1, "total": 1},
                "notes": [], "checks_run": ["проверка контракта сделки"], "omitted": {}, "untrusted": {}, "roles": {},
            }
        if addr == to_friendly(sale_bad):
            return {
                "as_of": "2026-12-27T00:00:00Z", "complete": True, "errors": [],
                "offer": {"kind": "sale", "platform": "direct", "status": "ACTIVE", "offer_id": None, "viewer": None, "escrow_variant": None, "expires_at": None},
                "sides": {"side1": {"wallet": W1, "gram": "0", "nfts_count": 1, "jettons_count": 0},
                          "side2": {"wallet": None, "gram": "10", "nfts_count": 0, "jettons_count": 0}},
                "valuation": None,
                "contract": {"address": sale_bad, "deployed": True, "status": "active", "kind": "fixprice_sale"},
                "wallets": [],
                "nfts": [{"address": nft_bad, "side": "side1", "found": True, "burned": False, "is_sbt": False}],
                "jettons": [],
                "signals": [{"code": "nft_auction_locked", "severity": "critical", "text": "Honeypot lock"}],
                "signals_summary": {"critical": 1, "warning": 0, "total": 1},
                "notes": [], "checks_run": ["проверка контракта сделки"], "omitted": {}, "untrusted": {}, "roles": {},
            }
        # Clean auction check (kind="auction"): must NOT unlock action="buy"!
        if addr == to_friendly(nft_b):
            return {
                "as_of": "2026-12-27T00:00:00Z", "complete": True, "errors": [],
                "offer": {"kind": "auction", "platform": "fragment", "status": "ACTIVE", "offer_id": None, "viewer": None, "escrow_variant": None, "expires_at": None},
                "sides": {"side1": {"wallet": W1, "gram": "0", "nfts_count": 1, "jettons_count": 0},
                          "side2": {"wallet": None, "gram": "12", "nfts_count": 0, "jettons_count": 0}},
                "valuation": None,
                "contract": {"address": nft_b, "deployed": True, "status": "active", "kind": "telemint"},
                "wallets": [],
                "nfts": [{"address": nft_b, "side": "side1", "found": True, "burned": False, "is_sbt": False}],
                "jettons": [],
                "signals": [], "signals_summary": {"critical": 0, "warning": 0, "total": 0},
                "notes": [], "checks_run": ["проверка контракта сделки"], "omitted": {}, "untrusted": {}, "roles": {},
            }
        return {
            "as_of": "2026-12-27T00:00:00Z", "complete": True, "errors": [],
            "offer": {"kind": "sale", "platform": "getgems", "status": "ACTIVE", "offer_id": None, "viewer": None, "escrow_variant": None, "expires_at": None},
            "sides": {"side1": {"wallet": W1, "gram": "0", "nfts_count": 1, "jettons_count": 0},
                      "side2": {"wallet": None, "gram": "12", "nfts_count": 0, "jettons_count": 0}},
            "valuation": None,
            "contract": {"address": sale_a, "deployed": True, "status": "active", "kind": "fixprice_sale"},
            "wallets": [],
            "nfts": [{"address": nft_a, "side": "side1", "found": True, "burned": False, "is_sbt": False}],
            "jettons": [],
            "signals": [],
            "signals_summary": {"critical": 0, "warning": 0, "total": 0},
            "notes": [], "checks_run": ["проверка контракта сделки"], "omitted": {}, "untrusted": {}, "roles": {},
        }

    def fake_history(args: dict) -> dict:
        addr = args["address"]
        as_of = {"fetched_at": "2026-12-27T00:00:00Z"}
        base_totals = {
            "transfers": 2, "owners": 2, "sales": 0,
            "sales_with_exact_gram_price": 0, "sales_with_approximate_gram": 0, "sales_paid_in_jettons": 0,
            "owner_changes_via_contract": 0, "listings": 0, "listings_ended_without_sale": 0, "swaps": 0,
        }
        # Real nft_history/present.py concise schema!
        if addr == to_friendly(nft_burned):
            return {
                "address": nft_burned, "as_of": as_of, "complete": True, "errors": [],
                "owner": {"address": "0:" + "0" * 64, "is_wallet": None, "on_sale": False, "real_owner": None},
                "burned": True, "totals": base_totals,
                "signals": {}, "collection": {"issued_by_collection": True, "name_mismatch": False},
                "sales": [], "roles": {},
            }
        if addr == to_friendly(nft_trap):
            return {
                "address": nft_trap, "as_of": as_of, "complete": True, "errors": [],
                "owner": {"address": W1, "is_wallet": True, "on_sale": False, "real_owner": None},
                "burned": False, "totals": base_totals,
                "signals": {"nft_trap": {"detected": True, "meaning": "trap"}},
                "collection": {"issued_by_collection": True, "name_mismatch": False},
                "sales": [], "roles": {},
            }
        # Clean NFT with a benign non-fatal warning in `errors` (must NOT false-block!)
        return {
            "address": nft_p2p, "as_of": as_of, "complete": True,
            "errors": ["1 action(s) not finalized yet; left out"],
            "owner": {"address": W1, "is_wallet": True, "on_sale": False, "real_owner": None},
            "burned": False, "totals": {**base_totals, "sales": 1, "sales_with_exact_gram_price": 1},
            "signals": {}, "collection": {"issued_by_collection": True, "name_mismatch": False},
            "sales": [], "roles": {},
        }

    def fake_market_search(args: dict) -> dict:
        out = {
            "scope": "instant_sell", "as_of": "2026-12-27T00:00:00Z", "complete": True, "errors": [],
            "scan_summary": {"scanned_contracts": 5, "offers_found": 1, "active_offers": 1, "probed_collections": 1, "getgems_api_used": False},
            "items": [{
                "collection_address": coll_is, "collection_name": "Evil Eyes",
                "price_gram": "9.5", "active": True, "marketplace": "Getgems",
                "filled_count": 0, "total_count": 2,
            }],
            "signals": [], "roles": {},
        }
        if args.get("collection"):
            out["collection"] = {"address": coll_is, "name": "Evil Eyes", "in_registry": True}
            out["collection_summary"] = {
                "collection_name": "Evil Eyes",
                "top_active_bid_gram": "9.5",
                "max_safe_bid_gram": "12",
                "recommended_bid_gram": "9.55",
            }
        return out

    with McpServer(
        include_journal=True,
        journal_path=tmp_path / "camel.sqlite",
        ton_calls={
            "ton_check_offer": fake_offer,
            "ton_nft_history": fake_history,
            "ton_market_search": fake_market_search,
        },
    ) as srv:
        # 1) Unverified buy blocked even if LLM sets offer_checked=True!
        r1 = _mcp_call(srv, "paper_record_decision", {
            "action": "buy", "entry_gram": 12, "asset_address": to_friendly(nft_a),
            "contract_address": to_friendly(sale_a), "collection": "Hex Pots",
            "offer_checked": True, "thesis": "LLM lied about offer_checked without calling tool",
        })
        assert r1["isError"] is True and "CaMeL" in r1["content"][0]["text"]

        # 2) Verify sale_a -> cross-lot substitution (nft_b + sale_a) STILL blocked!
        assert _mcp_call(srv, "ton_check_offer", {"address": to_friendly(sale_a)})["isError"] is False
        r_sub = _mcp_call(srv, "paper_record_decision", {
            "action": "buy", "entry_gram": 12, "asset_address": to_friendly(nft_b),
            "contract_address": to_friendly(sale_a), "collection": "Hex Pots",
            "offer_checked": True, "thesis": "Cross-lot substitution attempt with unchecked NFT",
        })
        assert r_sub["isError"] is True and "CaMeL" in r_sub["content"][0]["text"]

        # 3) Action vs offer-kind mismatch: checking Fragment auction does NOT unlock action="buy"!
        assert _mcp_call(srv, "ton_check_offer", {"address": to_friendly(nft_b)})["isError"] is False
        r_kind = _mcp_call(srv, "paper_record_decision", {
            "action": "buy", "entry_gram": 12, "asset_address": to_friendly(nft_b),
            "collection": "Hex Pots", "offer_checked": True,
            "thesis": "Trying to record buy after only checking an auction offer",
        })
        assert r_kind["isError"] is True and "CaMeL" in r_kind["content"][0]["text"]

        # 4) Matching verified lot succeeds!
        r_ok = _mcp_call(srv, "paper_record_decision", {
            "action": "buy", "entry_gram": 12, "asset_address": to_friendly(nft_a),
            "contract_address": to_friendly(sale_a), "collection": "Hex Pots",
            "offer_checked": False, "thesis": "Verified lot via ton_check_offer in same session",
        })
        assert r_ok["isError"] is False and r_ok["structuredContent"]["offer_checked"] is True

        # 5) Critical signal from ton_check_offer blocks buy AND cannot be erased by calling ton_check_offer on unknown contract!
        assert _mcp_call(srv, "ton_check_offer", {"address": to_friendly(sale_bad)})["isError"] is False
        assert _mcp_call(srv, "ton_check_offer", {"address": to_friendly(nft_bad)})["isError"] is False
        r_crit = _mcp_call(srv, "paper_record_decision", {
            "action": "buy", "entry_gram": 10, "asset_address": to_friendly(nft_bad),
            "collection": "Hex Pots", "offer_checked": True, "signals": [],
            "thesis": "Attempting unknown-contract bypass to erase critical lock",
        })
        assert r_crit["isError"] is True and "nft_auction_locked" in r_crit["content"][0]["text"]

        # 6) Skip on critical lot IS allowed!
        r_skip = _mcp_call(srv, "paper_record_decision", {
            "action": "skip", "entry_gram": 10, "asset_address": to_friendly(nft_bad),
            "contract_address": to_friendly(sale_bad), "collection": "Hex Pots",
            "signals": ["nft_auction_locked"], "thesis": "Skipped honeypot contract after ton_check_offer",
        })
        assert r_skip["isError"] is False

        # 7) Real ton_nft_history schema: burned & nft_trap BLOCK make_offer; benign error warning ALLOWS clean make_offer!
        assert _mcp_call(srv, "ton_nft_history", {"address": to_friendly(nft_burned)})["isError"] is False
        r_burn = _mcp_call(srv, "paper_record_decision", {
            "action": "make_offer", "entry_gram": 10, "asset_address": to_friendly(nft_burned),
            "collection": "Hex Pots", "thesis": "Attempting make_offer on a burned NFT",
        })
        assert r_burn["isError"] is True and "nft_burned" in r_burn["content"][0]["text"]

        assert _mcp_call(srv, "ton_nft_history", {"address": to_friendly(nft_trap)})["isError"] is False
        r_trap = _mcp_call(srv, "paper_record_decision", {
            "action": "make_offer", "entry_gram": 10, "asset_address": to_friendly(nft_trap),
            "collection": "Hex Pots", "thesis": "Attempting make_offer on a trap NFT",
        })
        assert r_trap["isError"] is True and "nft_trap" in r_trap["content"][0]["text"]

        r_p2p_pre = _mcp_call(srv, "paper_record_decision", {
            "action": "make_offer", "entry_gram": 10, "asset_address": to_friendly(nft_p2p),
            "collection": "Hex Pots", "thesis": "Unlisted P2P offer without checking history first",
        })
        assert r_p2p_pre["isError"] is True
        assert _mcp_call(srv, "ton_nft_history", {"address": to_friendly(nft_p2p)})["isError"] is False
        r_p2p_ok = _mcp_call(srv, "paper_record_decision", {
            "action": "make_offer", "entry_gram": 10, "asset_address": to_friendly(nft_p2p),
            "collection": "Hex Pots", "thesis": "Unlisted P2P offer after clean ton_nft_history",
        })
        assert r_p2p_ok["isError"] is False and not r_p2p_ok["structuredContent"].get("warnings")

        # 8) collection_bid requires FULL per-collection instant_sell scan provenance & book bounds (#199)
        r_cb_pre = _mcp_call(srv, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 10, "asset_address": to_friendly(coll_is),
            "collection": "Evil Eyes", "thesis": "Instant sell bid before running instant_sell scan",
        })
        assert r_cb_pre["isError"] is True and "CaMeL" in r_cb_pre["content"][0]["text"]
        # Partial market-wide scan (no collection arg) MUST NOT unlock collection_bid!
        assert _mcp_call(srv, "ton_market_search", {"scope": "instant_sell"})["isError"] is False
        r_cb_partial = _mcp_call(srv, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 10, "asset_address": to_friendly(coll_is),
            "collection": "Evil Eyes", "thesis": "Trying collection_bid after market-wide partial scan only",
        })
        assert r_cb_partial["isError"] is True and "полный стакан" in r_cb_partial["content"][0]["text"]
        # Full per-collection scan enforces (top_active_bid + 0.05 <= entry_gram <= max_safe_bid)!
        assert _mcp_call(srv, "ton_market_search", {"scope": "instant_sell", "collection": "Evil Eyes"})["isError"] is False
        # Sub-nanoTON rounding & below minimum 0.05 GRAM step MUST fail closed!
        for bad_entry in (9.5, 9.5000000004, 9.54, 0, -1, "not_a_number"):
            r_cb_low = _mcp_call(srv, "paper_record_decision", {
                "action": "collection_bid", "entry_gram": bad_entry, "asset_address": to_friendly(coll_is),
                "collection": "Evil Eyes", "thesis": f"Trying invalid or under-step bid {bad_entry}",
            })
            assert r_cb_low["isError"] is True and "CaMeL" in r_cb_low["content"][0]["text"]
        r_cb_high = _mcp_call(srv, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 12.5, "asset_address": to_friendly(coll_is),
            "collection": "Evil Eyes", "thesis": "Trying overbid > max_safe_bid 12",
        })
        assert r_cb_high["isError"] is True and "max_safe_bid" in r_cb_high["content"][0]["text"]
        # Exact 0.05 GRAM step boundary (9.5 + 0.05 = 9.55) succeeds!
        r_cb_ok = _mcp_call(srv, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 9.55, "asset_address": to_friendly(coll_is),
            "collection": "Evil Eyes", "thesis": "Instant sell bid at exact +0.05 step after full-book scan",
        })
        assert r_cb_ok["isError"] is False


def test_review_round2_alias_caps_swap_cap_auction_live_price_and_poison_pill(reg, tmp_path, monkeypatch):
    from mena_agent.monitor import poll_telegram_commands_once

    # 1) Canonical collection alias normalization prevents bypassing max_collection_open & MTM!
    with PaperJournal(tmp_path / "canon.sqlite", starting_bankroll_gram=100) as j:
        j.record_decision(
            action="buy", entry_gram=15, asset_address=f"0:{0xaa1:064x}",
            collection="Plush Pepe", thesis="Position 1 using singular alias", enforce_risk_caps=True,
        )
        j.record_decision(
            action="buy", entry_gram=15, asset_address=f"0:{0xaa2:064x}",
            collection="Plush Pepes", thesis="Position 2 using canonical plural name", enforce_risk_caps=True,
        )
        with pytest.raises(ValueError, match="Policy Engine.*лимит 2"):
            j.record_decision(
                action="buy", entry_gram=5, asset_address=f"0:{0xaa3:064x}",
                collection="  plush pepe  ", thesis="Third position trying alias + whitespace bypass", enforce_risk_caps=True,
            )
        # Swap > 30% also blocked by Policy Engine!
        with pytest.raises(ValueError, match="Policy Engine.*30%"):
            j.record_decision(
                action="swap", entry_gram=35, asset_address=f"0:{0xaa4:064x}",
                collection="Evil Eyes", thesis="Oversized swap > 30% equity", enforce_risk_caps=True,
            )
        # MTM hits canonicalized floor even when lookup key is alias!
        rep = j.portfolio_report(floor_by_collection={"Plush Pepe": 20 * 10**9})
        assert rep["mtm_priced_count"] == 2 and rep["mtm_unpriced_count"] == 0

        # close_position(bid_won) enforces cash check on fee increase & computes true net released_gram!
        b = j.record_decision(
            action="bid", entry_gram=20, est_fee_gram=1, asset_address=f"0:{0xaa5:064x}",
            collection="Evil Eyes", thesis="Bid to test net released_gram",
        )
        settled = j.close_position(b["id"], outcome="bid_won", actual_entry_gram=15, actual_fee_gram=2)
        assert settled["released_gram"] == "4"  # (20+1) - (15+2) = 4, not 5!

    # 2) Poison-pill Telegram update still advances next_offset!
    def boom(*_args, **_kwargs):
        raise RuntimeError("poison pill")

    monkeypatch.setattr("mena_agent.monitor.bot.handle_bot_command", boom)

    def tg_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "ok": True,
            "result": [{"update_id": 500, "message": {"chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": "/portfolio"}}],
        })

    with httpx.Client(transport=httpx.MockTransport(tg_handler)) as hc:
        next_off, handled, err = poll_telegram_commands_once(
            offset=499, poll_timeout=0, bot_token="TOK", chat_id="42", client=hc,
        )
    assert next_off == 501 and handled == 0 and err is None

    # 3) Active Getgems auction with last_bid=10, step=10% passes live verify & updates alert price to 11!
    #    Untrusted auction marketplace (marketplace==owner) is dropped (ADR-0009)!
    from mena_agent.monitor.watcher import _verify_live_auction_candidates, _verify_live_sale_candidates

    v4_code = next(h for h, c in reg.contract_codes.items() if c.type == "auction" and c.version == "v4r1")
    v3r3_code = next(h for h, c in reg.contract_codes.items() if c.type == "fixprice_sale" and c.version == "v3r3")
    gg_fee = next(a for a, f in reg.fee_wallets.items() if f.marketplace == "Getgems" and f.confirmed)
    sc_good = "0:" + "71" * 32
    nft_good = "0:" + "72" * 32
    sc_untrusted = "0:" + "73" * 32
    nft_untrusted = "0:" + "74" * 32
    sc_jetton_only = "0:" + "75" * 32
    nft_jetton_only = "0:" + "76" * 32

    # Self-deployed untrusted auction (marketplace == owner, unknown fee_wallet)
    fees_bad = begin_cell().store_address(Address(W1)).store_address(Address(OTHER)).store_uint(5, 32).store_uint(100, 32).store_uint(5, 32).store_uint(100, 32).end_cell()
    const_bad = begin_cell().store_address(Address(W1)).store_coins(10 * 10**9).store_coins(0).store_uint(5, 7).store_uint(300, 17).store_address(Address(nft_untrusted)).store_uint(NOW - 100, 32).end_cell()
    untrusted_auc_boc = base64.b64encode(
        begin_cell().store_bit(0).store_bit(0).store_address(None).store_coins(0).store_uint(0, 32).store_uint(NOW + 3600, 32)
        .store_address(Address(W1)).store_uint(0, 64).store_bit(0).store_ref(fees_bad).store_ref(const_bad).end_cell().to_boc()
    ).decode()

    states = {
        sc_good: {
            "status": "active", "code_hash": v4_code,
            "data_boc": _getgems_v4r1_auction_boc(
                nft=nft_good, owner=W1, fee_wallet=gg_fee,
                min_bid_nano=5 * 10**9, last_bid_nano=10 * 10**9, min_step_pct=10, end_time=NOW + 3600,
            ),
        },
        sc_untrusted: {"status": "active", "code_hash": v4_code, "data_boc": untrusted_auc_boc},
        sc_jetton_only: {"status": "active", "code_hash": v3r3_code, "data_boc": _v3r3_sale_boc(0, nft_jetton_only, W1, gg_fee)},
    }
    errs: list[str] = []
    v_aucs = _verify_live_auction_candidates(
        _FakeToncenter(states, nft_items={nft_good: {"owner_address": sc_good, "real_owner": W1}}),
        [
            {"nft": nft_good, "contract": sc_good, "price_nano": 10 * 10**9},
            {"nft": nft_untrusted, "contract": sc_untrusted, "price_nano": 10 * 10**9},
        ],
        reg, ts=NOW, errors=errs,
    )
    assert len(v_aucs) == 1
    assert v_aucs[0][0]["nft"] == nft_good and v_aucs[0][0]["price_nano"] == 11 * 10**9 and v_aucs[0][2] == "Getgems"

    v_sales = _verify_live_sale_candidates(
        _FakeToncenter(states),
        [{"nft": nft_jetton_only, "contract": sc_jetton_only, "price_nano": 10 * 10**9}],
        reg, ts=NOW, max_age_days=14, stale_snipes={}, errors=errs,
    )
    assert v_sales == []  # jetton-only (sd.nano == 0) dropped fail-closed!

    # 4) Round 2 regression: untrusted ad.marketplace admin even with valid Getgems fee_wallet is rejected!
    attacker_admin = "0:" + "99" * 32
    sc_bad_admin = "0:" + "77" * 32
    nft_bad_admin = "0:" + "78" * 32
    fees_ok = begin_cell().store_address(Address(gg_fee)).store_address(Address(OTHER)).store_uint(5, 32).store_uint(100, 32).store_uint(5, 32).store_uint(100, 32).end_cell()
    const_bad_admin = begin_cell().store_address(Address(attacker_admin)).store_coins(10 * 10**9).store_coins(0).store_uint(5, 7).store_uint(300, 17).store_address(Address(nft_bad_admin)).store_uint(NOW - 100, 32).end_cell()
    bad_admin_boc = base64.b64encode(
        begin_cell().store_bit(0).store_bit(0).store_address(None).store_coins(0).store_uint(0, 32).store_uint(NOW + 3600, 32)
        .store_address(Address(W1)).store_uint(0, 64).store_bit(0).store_ref(fees_ok).store_ref(const_bad_admin).end_cell().to_boc()
    ).decode()
    assert _verify_live_auction_candidates(
        _FakeToncenter({sc_bad_admin: {"status": "active", "code_hash": v4_code, "data_boc": bad_admin_boc}}),
        [{"nft": nft_bad_admin, "contract": sc_bad_admin, "price_nano": 10 * 10**9}],
        reg, ts=NOW, errors=errs,
    ) == []

    # 5) Round 2 regression: split_telegram_html never emits stray unmatched closing tags!
    for sample, limit in [
        ('<blockquote><a href="https://example.com/' + "x" * 50 + '">click</a></blockquote>', 60),
        ("<blockquote><b>hello world</b></blockquote>", 30),
        ("<blockquote>" + "a" * 15 + " " * 15 + "<b>hello</b></blockquote>", 40),
    ]:
        out_chunks = split_telegram_html(sample, max_len=limit)
        assert out_chunks
        for ch in out_chunks:
            assert len(ch) <= limit
            p = _TagBalanceChecker()
            p.feed(ch)
            assert not p.errors and not p.stack

    # 6) Round 2 regression: real CollectionOffer provenance (offer.kind="offer", contract.kind="collection_offer")
    #    works cleanly AND an expired competitor CollectionOffer does NOT poison the entire collection!
    from mena_agent.tools.offer import _offer_from_contract_state, analyze as offer_analyze, concise as offer_concise

    co_code = next(h for h, c in reg.contract_codes.items() if c.type == "collection_offer" and c.version == "v1")
    gift_coll = next(c for c in reg.collections.values() if c.gift)
    co_live = "0:" + "81" * 32
    co_exp = "0:" + "82" * 32

    def _co_boc(finish_ts: int) -> str:
        addrs = begin_cell().store_address(Address(GETGEMS_MP)).store_address(Address(W2)).store_address(Address(gift_coll.address)).end_cell()
        fees = begin_cell().store_address(Address(gg_fee)).store_uint(5, 32).store_uint(100, 32).store_address(Address(OTHER)).store_uint(5, 32).store_uint(100, 32).end_cell()
        empty = begin_cell().end_cell()
        return base64.b64encode(
            begin_cell().store_bit(0).store_uint(NOW - 3600, 32).store_uint(finish_ts, 32)
            .store_ref(addrs).store_coins(12 * 10**9).store_ref(fees).store_ref(empty)
            .store_uint(0, 256).store_ref(empty).store_coins(24 * 10**9).store_uint(0, 64).store_uint(2, 64)
            .end_cell().to_boc()
        ).decode()

    def _real_co_outcome(caddr: str, finish_ts: int) -> dict:
        acc = {"status": "active", "code_hash": co_code, "data_boc": _co_boc(finish_ts), "balance": str(30 * 10**9)}
        offer = _offer_from_contract_state(caddr, acc, reg)
        assert offer is not None
        bundle = {
            "offer": offer, "fetched_at": NOW, "errors": [], "contract_state": acc,
            "nft_batch": {}, "nft_account_states": {}, "nft_sbt": {}, "nft_histories": {},
            "jetton_info": {}, "wallet_profiles": {},
        }
        return offer_concise(offer_analyze(bundle, reg))

    real_live_out = _real_co_outcome(co_live, NOW + 86400)
    real_exp_out = _real_co_outcome(co_exp, NOW - 60)
    assert real_live_out["offer"]["kind"] == "offer" and real_live_out["contract"]["kind"] == "collection_offer"
    assert real_exp_out["signals_summary"]["critical"] >= 1

    with McpServer(
        include_journal=True,
        journal_path=tmp_path / "co_camel.sqlite",
        ton_calls={
            "ton_check_offer": lambda a: real_exp_out if a["address"] == to_friendly(co_exp) else real_live_out,
            "ton_market_search": lambda a: {
                "scope": "instant_sell", "as_of": "2026-12-27T00:00:00Z", "complete": True, "errors": [],
                "scan_summary": {"scanned_contracts": 5, "offers_found": 1, "active_offers": 1, "probed_collections": 1, "getgems_api_used": False},
                "items": [{"collection_address": gift_coll.address, "collection_name": gift_coll.name, "price_gram": "11.5", "active": True, "marketplace": "Getgems", "filled_count": 0, "total_count": 2}],
                **({
                    "collection": {"address": gift_coll.address, "name": gift_coll.name, "in_registry": True},
                    "collection_summary": {
                        "collection_name": gift_coll.name,
                        "top_active_bid_gram": "11.5",
                        "max_safe_bid_gram": "15",
                        "recommended_bid_gram": "11.55",
                    },
                } if a.get("collection") else {}),
                "signals": [], "roles": {},
            },
        },
    ) as srv_co:
        # 1) Inspecting an expired competitor CollectionOffer blocks THAT contract, NOT the whole collection!
        assert _mcp_call(srv_co, "ton_check_offer", {"address": to_friendly(co_exp)})["isError"] is False
        r_exp_blocked = _mcp_call(srv_co, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 12, "asset_address": to_friendly(gift_coll.address),
            "contract_address": to_friendly(co_exp), "collection": gift_coll.name,
            "thesis": "Trying to record expired competitor CollectionOffer contract",
        })
        assert r_exp_blocked["isError"] is True and "CaMeL" in r_exp_blocked["content"][0]["text"]

        # 2) Clean live CollectionOffer WITHOUT prior per-collection full-book scan MUST stay blocked!
        assert _mcp_call(srv_co, "ton_check_offer", {"address": to_friendly(co_live)})["isError"] is False
        r_live_pre = _mcp_call(srv_co, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 12, "asset_address": to_friendly(gift_coll.address),
            "contract_address": to_friendly(co_live), "collection": gift_coll.name,
            "thesis": "Passing contract_address must not bypass full-book collection scan",
        })
        assert r_live_pre["isError"] is True and "полный стакан" in r_live_pre["content"][0]["text"]

        # 3) Partial market-wide scan stays blocked; per-collection scan on SAME collection unlocks valid bids!
        assert _mcp_call(srv_co, "ton_market_search", {"scope": "instant_sell"})["isError"] is False
        assert _mcp_call(srv_co, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 12, "asset_address": to_friendly(gift_coll.address),
            "collection": gift_coll.name, "thesis": "Market-wide slice must not unlock collection_bid",
        })["isError"] is True
        assert _mcp_call(srv_co, "ton_market_search", {"scope": "instant_sell", "collection": gift_coll.name})["isError"] is False
        r_own_ok = _mcp_call(srv_co, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 12, "asset_address": to_friendly(gift_coll.address),
            "collection": gift_coll.name, "thesis": "Own fresh collection_bid after inspecting expired competitor",
        })
        assert r_own_ok["isError"] is False

        # 4) Even with contract_address=co_live verified, book bounds STILL apply (11.0 < 11.55 blocked, 12 allowed)!
        r_live_low = _mcp_call(srv_co, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 11.0, "asset_address": to_friendly(gift_coll.address),
            "contract_address": to_friendly(co_live), "collection": gift_coll.name,
            "thesis": "Passing contract_address must not bypass top_active_bid bound",
        })
        assert r_live_low["isError"] is True and "11.5" in r_live_low["content"][0]["text"]
        r_live_ok = _mcp_call(srv_co, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 12, "asset_address": to_friendly(gift_coll.address),
            "contract_address": to_friendly(co_live), "collection": gift_coll.name,
            "thesis": "Clean live CollectionOffer verified via real ton_check_offer + full book",
        })
        assert r_live_ok["isError"] is False

        # 5) list_decisions(collection=alias) finds canonicalized rows!
        if gift_coll.alias:
            assert len(srv_co._journal.list_decisions(collection=gift_coll.alias)) >= 2


def test_instant_sell_camel_rejects_partial_venue_incomplete_unregistered_and_missing_ceiling(reg, tmp_path):
    """PR #45 hardening: marketplace-filtered, incomplete, errored, unregistered, and missing-ceiling
    instant_sell scans fail closed and never overwrite an earlier valid full-book scan; guard rejects
    fragment/mena for scope='instant_sell'; empty active book allows entry <= max_safe_bid."""
    from mena_agent.agent.guard import check_call

    # 1. Guard rejects non-Instant-Sell marketplaces (fragment, mena) for scope='instant_sell'
    for bad_mp in ("fragment", "mena"):
        checked, reason = check_call(
            "ton_market_search",
            json.dumps({"scope": "instant_sell", "collection": "Evil Eyes", "marketplace": bad_mp}),
            "",
            require_in_question=False,
        )
        assert checked is None and reason and "instant_sell" in reason
    for ok_mp in ("getgems", "marketapp"):
        checked, reason = check_call(
            "ton_market_search",
            json.dumps({"scope": "instant_sell", "collection": "Evil Eyes", "marketplace": ok_mp}),
            "",
            require_in_question=False,
        )
        assert reason is None and checked["marketplace"] == ok_mp

    c_main = reg.collection_by_name("Evil Eyes")
    c_empty = reg.collection_by_name("Hex Pots")
    c_no_ceil = reg.collection_by_name("Xmas Stockings")
    assert c_main and c_empty and c_no_ceil
    unreg_coll = "0:" + "77" * 32
    mode = {"scenario": "filtered"}

    def fake_market(args: dict) -> dict:
        sc = mode["scenario"]
        if sc == "filtered":
            # Simulates marketplace='marketapp' returning an empty/partial book
            return {
                "scope": "instant_sell", "as_of": "2027-01-02T00:00:00Z", "complete": True, "errors": [],
                "items": [], "collection": {"address": c_main.address, "name": c_main.name, "in_registry": True},
                "collection_summary": {"collection_name": c_main.name, "top_active_bid_gram": None, "max_safe_bid_gram": "20"},
                "signals": [], "roles": {},
            }
        if sc == "incomplete":
            return {
                "scope": "instant_sell", "as_of": "2027-01-02T00:00:00Z", "complete": False, "errors": ["toncenter 429"],
                "items": [], "collection": {"address": c_main.address, "name": c_main.name, "in_registry": True},
                "collection_summary": {"collection_name": c_main.name, "top_active_bid_gram": None, "max_safe_bid_gram": "20"},
                "signals": [], "roles": {},
            }
        if sc == "unregistered":
            return {
                "scope": "instant_sell", "as_of": "2027-01-02T00:00:00Z", "complete": True, "errors": [],
                "items": [], "collection": {"address": unreg_coll, "name": None, "in_registry": False},
                "collection_summary": {"collection_name": None, "top_active_bid_gram": None, "max_safe_bid_gram": "20"},
                "signals": [], "roles": {},
            }
        if sc == "unknown":
            return {"unknown_collection": "NoSuchGift", "close_matches": []}
        if sc == "full_main":
            return {
                "scope": "instant_sell", "as_of": "2027-01-02T00:00:00Z", "complete": True, "errors": [],
                "items": [], "collection": {"address": c_main.address, "name": c_main.name, "in_registry": True},
                "collection_summary": {"collection_name": c_main.name, "top_active_bid_gram": "18", "max_safe_bid_gram": "20"},
                "signals": [], "roles": {},
            }
        if sc == "empty_book":
            return {
                "scope": "instant_sell", "as_of": "2027-01-02T00:00:00Z", "complete": True, "errors": [],
                "items": [], "collection": {"address": c_empty.address, "name": c_empty.name, "in_registry": True},
                "collection_summary": {"collection_name": c_empty.name, "top_active_bid_gram": None, "max_safe_bid_gram": "15"},
                "signals": [], "roles": {},
            }
        if sc == "no_ceiling":
            return {
                "scope": "instant_sell", "as_of": "2027-01-02T00:00:00Z", "complete": True, "errors": [],
                "items": [], "collection": {"address": c_no_ceil.address, "name": c_no_ceil.name, "in_registry": True},
                "collection_summary": {"collection_name": c_no_ceil.name, "top_active_bid_gram": None, "max_safe_bid_gram": None},
                "signals": [], "roles": {},
            }
        raise AssertionError(sc)

    with McpServer(
        include_journal=True,
        journal_path=tmp_path / "is_camel_edge.sqlite",
        ton_calls={"ton_market_search": fake_market},
    ) as srv:
        # 2. marketplace='marketapp', incomplete, unregistered, unknown MUST NOT unlock collection_bid!
        assert _mcp_call(srv, "ton_market_search", {"scope": "instant_sell", "collection": c_main.name, "marketplace": "marketapp"})["isError"] is False
        assert _mcp_call(srv, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 10, "asset_address": to_friendly(c_main.address),
            "collection": c_main.name, "thesis": "Marketapp-only scan must not unlock collection_bid",
        })["isError"] is True

        mode["scenario"] = "incomplete"
        assert _mcp_call(srv, "ton_market_search", {"scope": "instant_sell", "collection": c_main.name})["isError"] is False
        assert _mcp_call(srv, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 10, "asset_address": to_friendly(c_main.address),
            "collection": c_main.name, "thesis": "Incomplete scan with errors must not unlock collection_bid",
        })["isError"] is True

        mode["scenario"] = "unregistered"
        assert _mcp_call(srv, "ton_market_search", {"scope": "instant_sell", "collection": to_friendly(unreg_coll)})["isError"] is False
        assert _mcp_call(srv, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 10, "asset_address": to_friendly(unreg_coll),
            "collection": "Unregistered", "thesis": "Unregistered collection must not unlock collection_bid",
        })["isError"] is True

        mode["scenario"] = "unknown"
        assert _mcp_call(srv, "ton_market_search", {"scope": "instant_sell", "collection": "NoSuchGift"})["isError"] is False

        # 3. Valid full-book scan records top=18, max_safe=20; a later marketplace='marketapp' scan MUST NOT overwrite it!
        mode["scenario"] = "full_main"
        assert _mcp_call(srv, "ton_market_search", {"scope": "instant_sell", "collection": c_main.name})["isError"] is False
        mode["scenario"] = "filtered"
        assert _mcp_call(srv, "ton_market_search", {"scope": "instant_sell", "collection": c_main.name, "marketplace": "marketapp"})["isError"] is False
        r_still_enforced = _mcp_call(srv, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 15, "asset_address": to_friendly(c_main.address),
            "collection": c_main.name, "thesis": "Stale filtered scan must not wipe prior top=18 bound",
        })
        assert r_still_enforced["isError"] is True and "18" in r_still_enforced["content"][0]["text"]
        assert _mcp_call(srv, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 18.05, "asset_address": to_friendly(c_main.address),
            "collection": c_main.name, "thesis": "Valid bid above preserved top=18 bound",
        })["isError"] is False

        # 4. Empty active book (top=None, max_safe=15): 15 passes, 15.01 blocked!
        mode["scenario"] = "empty_book"
        assert _mcp_call(srv, "ton_market_search", {"scope": "instant_sell", "collection": c_empty.name})["isError"] is False
        assert _mcp_call(srv, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 15.01, "asset_address": to_friendly(c_empty.address),
            "collection": c_empty.name, "thesis": "Overbid on empty active book > max_safe 15",
        })["isError"] is True
        assert _mcp_call(srv, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 15, "asset_address": to_friendly(c_empty.address),
            "collection": c_empty.name, "thesis": "Valid bid at max_safe=15 on empty active book",
        })["isError"] is False

        # 5. Missing ceiling (max_safe_bid_gram=None): MUST fail closed!
        mode["scenario"] = "no_ceiling"
        assert _mcp_call(srv, "ton_market_search", {"scope": "instant_sell", "collection": c_no_ceil.name})["isError"] is False
        r_no_ceil = _mcp_call(srv, "paper_record_decision", {
            "action": "collection_bid", "entry_gram": 10, "asset_address": to_friendly(c_no_ceil.address),
            "collection": c_no_ceil.name, "thesis": "Collection without max_safe_bid must fail closed",
        })
        assert r_no_ceil["isError"] is True and "max_safe_bid" in r_no_ceil["content"][0]["text"]


# --- 7. §3.1 & §3.3: Synthetic Exits, MTM Equity, and Statistical Significance ---

def test_honest_shadow_mode_synthetic_exits_mtm_and_stat_significance(reg, tmp_path):
    gift_colls = [c for c in reg.collections.values() if c.gift][:2]
    c_liq, c_low = gift_colls[0], gift_colls[1]
    store = GiftStore(tmp_path / "gifts.sqlite")
    ts = float(NOW)
    try:
        for idx, (ce, fl, tier) in enumerate([(c_liq, 20, "high"), (c_low, 25, "low")]):
            cid = store._collection_id(ce.address)
            mid = store._trait_id("model", f"M{idx}")
            with store._db:
                store._db.execute("UPDATE collection SET synced_at = ?, full_at = ?, gifts = 12 WHERE id = ?", (ts, ts, cid))
                store._db.execute("INSERT INTO listing_sync(collection, full_at, quick_at, on_sale_count, priced_count, floor_nano) VALUES (?, ?, ?, 8, 8, ?)", (cid, ts, ts, fl * 10**9))
                for i in range(8):
                    gb = bytes.fromhex(f"{(idx + 1) * 0x1100 + i:064x}")
                    store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?, ?, ?, ?)", (gb, cid, 50 + i, mid))
                    store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, listing_kind) VALUES (?, ?, ?, ?, 'priced', ?, 'fixed_sale')", (gb, cid, f"0:{(idx + 1) * 0x5100 + i:064x}", (fl + i) * 10**9, ts))
            store.save_collection_liquidity(ce.address, {"sales_per_day": (30.0 if tier == "high" else 0.3), "transfers_per_day": 100.0, "confirmed_sales": 10, "liquidity_tier": tier}, now=lambda: ts)

        with PaperJournal(tmp_path / "shadow.sqlite", starting_bankroll_gram=500) as j:
            # Open buy in liquid c_liq (entry 14, target 19 <= live floor 20 -> triggers SYNTHETIC_EXIT_REACHED!)
            d_liq = j.record_decision(
                action="buy", strategy="fast_flip", entry_gram=14, target_exit_gram=19,
                asset_address=f"0:{0x1100:064x}", collection=c_liq.name, marketplace="Getgems",
                thesis="Liquid position reaching synthetic exit target", now_ts=NOW - 3600,
            )
            # Open buy in illiquid c_low (entry 15, target 20 <= floor 25, BUT tier=low -> NO synthetic exit!)
            j.record_decision(
                action="buy", strategy="rare_hold", entry_gram=15, target_exit_gram=20,
                asset_address=f"0:{0x2200:064x}", collection=c_low.name, marketplace="Getgems",
                thesis="Illiquid position should not emit synthetic exit", now_ts=NOW - 3600,
            )

            # Synthetic exit check + cooldown dedup + Telegram portfolio card
            st: dict = {}
            evs1 = evaluate_synthetic_exits(j.list_decisions(status="open", action="buy", limit=None), store, reg, state=st, ts=NOW)
            assert len(evs1) == 1 and evs1[0].kind == "SYNTHETIC_EXIT_REACHED" and evs1[0].decision_id == d_liq["id"]
            assert evs1[0].data["floor_gram"] == "20"
            evs2 = evaluate_synthetic_exits(j.list_decisions(status="open", action="buy", limit=None), store, reg, state=st, ts=NOW + 600)
            assert not evs2  # deduplicated within cooldown!

            tg = format_telegram_messages({"as_of": "2026-12-27T12:00:00Z", "events": evs1})
            assert len(tg) == 1 and "МОЙ ПОРТФЕЛЬ" in tg[0] and "Достигнута цель выхода" in tg[0]

            # MTM equity calculation:
            # c_liq: net_liq = 20 - 1.0 - 0.25 = 18.75 -> unrealized = +4.75
            # c_low: net_liq = 25 - 1.25 - 0.25 = 23.5 -> unrealized = +8.5
            # total unrealized = +13.25 -> mtm_equity = 513.25!
            rep = j.portfolio_report(floor_by_collection={c_liq.name: 20 * 10**9, c_low.name: 25 * 10**9})
            assert rep["unrealized_mtm_gram"] == "13.25"
            assert rep["mtm_equity_gram"] == "513.25"
            assert rep["mtm_priced_count"] == 2 and rep["mtm_unpriced_count"] == 0

            # Telegram /portfolio displays MTM line!
            p_msgs, _ = handle_bot_command("/portfolio", journal=j, store=store, registry=reg)
            assert "MTM" in p_msgs[0] and "513.25" in p_msgs[0]

            # Statistical significance (N >= 15 ranks above high-ROI N=1 fluke!)
            # Give fast_flip 15 settled wins (+1 GRAM each, +5% ROI) and rare_hold 1 huge win (+50% ROI)
            for i in range(15):
                d = j.record_decision(
                    action="buy", strategy="fast_flip", entry_gram=20,
                    asset_address=f"0:{0x8000 + i:064x}", collection=c_liq.name,
                    thesis=f"Settled fast_flip sample #{i}", now_ts=NOW - 10 * 86400,
                )
                j.close_position(d["id"], outcome="sold", exit_gram=22, actual_fee_gram=1, now_ts=NOW - 8 * 86400)
            d_fluke = j.record_decision(
                action="buy", strategy="rare_hold", entry_gram=20,
                asset_address=f"0:{0x9000:064x}", collection=c_low.name,
                thesis="Single lucky rare_hold win", now_ts=NOW - 3 * 86400,
            )
            j.close_position(d_fluke["id"], outcome="sold", exit_gram=31, actual_fee_gram=1, now_ts=NOW - 2 * 86400)

            by_strat, _ = j.strategy_analytics(now_ts=NOW)
            # fast_flip (N=15, sample_sufficient=True) MUST rank #1 ahead of rare_hold (N=1, higher ROI/day fluke)!
            assert by_strat[0]["strategy"] == "fast_flip"
            assert by_strat[0]["sample_sufficient"] is True and by_strat[0]["stat_note"] is None
            assert by_strat[1]["strategy"] == "rare_hold"
            assert by_strat[1]["sample_sufficient"] is False and "N=1<15" in by_strat[1]["stat_note"]

            # Telegram /stats surfaces the small-N warning!
            s_msgs, _ = handle_bot_command("/stats", journal=j, store=store, registry=reg)
            assert "мало данных (N=1&lt;15)" in s_msgs[0] or "мало данных (N=1<15)" in s_msgs[0]
    finally:
        store.close()


def test_synthetic_exits_trait_floor_confirmed_model_rare_backdrop_and_guards(reg, tmp_path):
    """PR #46 Round 2: honest trait-floor synthetic exits require liquid collection, fresh index (<=24h),
    eligible driver (model / RARE_PREMIUM_BACKDROPS / strict pattern — NEVER ordinary backdrop, symbol,
    iconic_number, or non-rare monochrome), >= 2 peers (>= 3 for pattern) excluding our NFT with 2nd-cheapest
    >= target, entry listing NOT still sitting unsold below target, AND causal post-entry clearing demand
    (>= 3 confirmed 30d sales with median >= target AND >= 1 real sale strictly AFTER acquisition at >= target)."""
    gift_colls = [c for c in reg.collections.values() if c.gift][:3]
    c_liq, c_low, c_stale = gift_colls[0], gift_colls[1], gift_colls[2]
    store = GiftStore(tmp_path / "syn_trait.sqlite")
    ts = float(NOW)
    acquired_ts = NOW - 3600  # acquired 1h ago
    post_sale_ts = NOW - 600  # real clearing sale 10m ago (STRICTLY after acquisition!)
    pre_sale_ts = NOW - 5 * 86400  # old sale 5d before acquisition
    try:
        cid_liq = store._collection_id(c_liq.address)
        cid_low = store._collection_id(c_low.address)
        cid_stale = store._collection_id(c_stale.address)

        m_rare = store._trait_id("model", "RareModel")
        m_unsold = store._trait_id("model", "UnsoldModel")
        m_pre_only = store._trait_id("model", "PreEntryOnlyModel")
        m_post_cheap = store._trait_id("model", "PostCheapModel")
        m_two = store._trait_id("model", "TwoSalesModel")
        m_med_low = store._trait_id("model", "LowMedianModel")
        m_one_peer = store._trait_id("model", "OnePeerModel")
        m_base = store._trait_id("model", "BaseModel")
        m_green = store._trait_id("model", "Emerald Leaf")
        b_onyx = store._trait_id("backdrop", "Onyx Black")
        b_sky = store._trait_id("backdrop", "Sky Blue")
        b_mint = store._trait_id("backdrop", "Mint")

        def _add_gift(cid: int, addr_hex: int, num: int, mid: int, bid: int, price_gram: int | None):
            gb = bytes.fromhex(f"{addr_hex:064x}")
            store._db.execute(
                "INSERT INTO gift(address, collection, number, model, backdrop) VALUES (?, ?, ?, ?, ?)",
                (gb, cid, num, mid, bid),
            )
            if price_gram is not None:
                store._db.execute(
                    "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, listing_kind) "
                    "VALUES (?, ?, ?, ?, 'priced', ?, 'fixed_sale')",
                    (gb, cid, f"0:{addr_hex + 0x100000:064x}", price_gram * 10**9, ts),
                )
            return f"0:{addr_hex:064x}"

        with store._db:
            # 1. Liquid collection (general floor 20 < all targets 40..45)
            store._db.execute("UPDATE collection SET synced_at = ?, full_at = ?, gifts = 45 WHERE id = ?", (ts, ts, cid_liq))
            store._db.execute("INSERT INTO listing_sync(collection, full_at, quick_at, on_sale_count, priced_count, floor_nano) VALUES (?, ?, ?, 30, 30, ?)", (cid_liq, ts, ts, 20 * 10**9))
            for i in range(6):
                _add_gift(cid_liq, 0x1000 + i, 1000 + i, m_base, b_mint, 20 + i)

            # (a) Valid model exit: acquired (not sitting unsold on listing!), 2 peers at 48 & 52 >= target 45
            nft_model_ok = _add_gift(cid_liq, 0x2001, 2001, m_rare, b_mint, None)
            _add_gift(cid_liq, 0x2002, 2002, m_rare, b_mint, 48)
            _add_gift(cid_liq, 0x2003, 2003, m_rare, b_mint, 52)

            # (a2) UnsoldModel has 2 peers at 48 & 52 + post-entry sale, BUT our own fixed listing is STILL sitting unsold at 23 < 45 -> MUST NOT trigger!
            nft_unsold_bad = _add_gift(cid_liq, 0x2004, 2004, m_unsold, b_mint, 23)
            _add_gift(cid_liq, 0x2005, 2005, m_unsold, b_mint, 48)
            _add_gift(cid_liq, 0x2006, 2006, m_unsold, b_mint, 52)

            # (b) Ordinary non-rare backdrop (Sky Blue) >= 50 -> MUST NOT trigger!
            nft_sky_bad = _add_gift(cid_liq, 0x2011, 2011, m_base, b_sky, None)
            _add_gift(cid_liq, 0x2012, 2012, m_base, b_sky, 55)
            _add_gift(cid_liq, 0x2013, 2013, m_base, b_sky, 60)

            # (c) Rare premium backdrop (Onyx Black) >= 40 -> triggers with post-entry clearing sale!
            nft_onyx_ok = _add_gift(cid_liq, 0x2021, 2021, m_base, b_onyx, None)
            _add_gift(cid_liq, 0x2022, 2022, m_base, b_onyx, 43)
            _add_gift(cid_liq, 0x2023, 2023, m_base, b_onyx, 46)

            # (d) Pre-entry sales ONLY (all sales before acquired_ts) -> MUST NOT trigger!
            nft_pre_only_bad = _add_gift(cid_liq, 0x2031, 2031, m_pre_only, b_mint, None)
            _add_gift(cid_liq, 0x2032, 2032, m_pre_only, b_mint, 50)
            _add_gift(cid_liq, 0x2033, 2033, m_pre_only, b_mint, 54)

            # (d2) Post-entry sale exists, BUT cleared CHEAPER (30 < target 45) -> MUST NOT trigger!
            nft_post_cheap_bad = _add_gift(cid_liq, 0x2035, 2035, m_post_cheap, b_mint, None)
            _add_gift(cid_liq, 0x2036, 2036, m_post_cheap, b_mint, 50)
            _add_gift(cid_liq, 0x2037, 2037, m_post_cheap, b_mint, 54)

            # (e) Only 2 confirmed sales (two_sample_spread) -> MUST NOT trigger!
            nft_two_bad = _add_gift(cid_liq, 0x2041, 2041, m_two, b_mint, None)
            _add_gift(cid_liq, 0x2042, 2042, m_two, b_mint, 50)
            _add_gift(cid_liq, 0x2043, 2043, m_two, b_mint, 54)

            # (f) Median 38 < target 45 (even with post-entry outlier 90) -> MUST NOT trigger!
            nft_med_bad = _add_gift(cid_liq, 0x2051, 2051, m_med_low, b_mint, None)
            _add_gift(cid_liq, 0x2052, 2052, m_med_low, b_mint, 50)
            _add_gift(cid_liq, 0x2053, 2053, m_med_low, b_mint, 55)

            # (g) Only 1 peer on sale excluding our NFT -> MUST NOT trigger!
            nft_one_bad = _add_gift(cid_liq, 0x2061, 2061, m_one_peer, b_mint, None)
            _add_gift(cid_liq, 0x2062, 2062, m_one_peer, b_mint, 100)

            # (h) Pattern guards:
            # - double_digit (#15) with 3 peers >= 45 and post-entry sale -> triggers!
            nft_pat_ok = _add_gift(cid_liq, 0x2071, 15, m_base, b_mint, None)
            _add_gift(cid_liq, 0x2072, 16, m_base, b_mint, 46)
            _add_gift(cid_liq, 0x2073, 17, m_base, b_mint, 48)
            _add_gift(cid_liq, 0x2074, 18, m_base, b_mint, 50)
            # - iconic_number (#2026) -> excluded from synthetic exit drivers!
            nft_iconic_bad = _add_gift(cid_liq, 0x2081, 2026, m_base, b_mint, None)
            _add_gift(cid_liq, 0x2082, 2025, m_base, b_mint, 60)
            _add_gift(cid_liq, 0x2083, 1337, m_base, b_mint, 65)
            _add_gift(cid_liq, 0x2084, 7777, m_base, b_mint, 70)
            # - non-rare monochrome (Emerald Leaf + Mint): add one cheap Emerald Leaf peer on non-green backdrop
            #   so model floor is 20 (<45), while 3 monochrome peers sit at 55..65 -> monochrome MUST still be excluded!
            nft_mono_bad = _add_gift(cid_liq, 0x2091, 2091, m_green, b_mint, None)
            _add_gift(cid_liq, 0x2090, 2090, m_green, b_sky, 20)
            _add_gift(cid_liq, 0x2092, 2092, m_green, b_mint, 55)
            _add_gift(cid_liq, 0x2093, 2093, m_green, b_mint, 60)
            _add_gift(cid_liq, 0x2094, 2094, m_green, b_mint, 65)
            # - single_digit (#5) with only 2 peers (< 3 pattern minimum!) -> MUST NOT trigger!
            nft_pat2_bad = _add_gift(cid_liq, 0x20a1, 5, m_base, b_mint, None)
            _add_gift(cid_liq, 0x20a2, 6, m_base, b_mint, 80)
            _add_gift(cid_liq, 0x20a3, 7, m_base, b_mint, 90)

            # 2. Low-liquidity collection -> MUST NOT trigger!
            store._db.execute("UPDATE collection SET synced_at = ?, full_at = ?, gifts = 10 WHERE id = ?", (ts, ts, cid_low))
            store._db.execute("INSERT INTO listing_sync(collection, full_at, quick_at, on_sale_count, priced_count, floor_nano) VALUES (?, ?, ?, 8, 8, ?)", (cid_low, ts, ts, 20 * 10**9))
            for i in range(6):
                _add_gift(cid_low, 0x3000 + i, 3000 + i, m_base, b_mint, 20 + i)
            nft_low_bad = _add_gift(cid_low, 0x3011, 3011, m_rare, b_mint, None)
            _add_gift(cid_low, 0x3012, 3012, m_rare, b_mint, 50)
            _add_gift(cid_low, 0x3013, 3013, m_rare, b_mint, 55)

            # 3. Stale index (>24h old) -> MUST NOT trigger (neither collection_floor nor trait_floor_confirmed)!
            stale_ts = ts - 25 * 3600
            store._db.execute("UPDATE collection SET synced_at = ?, full_at = ?, gifts = 10 WHERE id = ?", (stale_ts, stale_ts, cid_stale))
            store._db.execute("INSERT INTO listing_sync(collection, full_at, quick_at, on_sale_count, priced_count, floor_nano) VALUES (?, ?, ?, 8, 8, ?)", (cid_stale, stale_ts, stale_ts, 30 * 10**9))
            for i in range(6):
                _add_gift(cid_stale, 0x4000 + i, 4000 + i, m_base, b_mint, 30 + i)
            nft_stale_coll = _add_gift(cid_stale, 0x4010, 4010, m_base, b_mint, None)
            nft_stale_trait = _add_gift(cid_stale, 0x4011, 4011, m_rare, b_mint, None)
            _add_gift(cid_stale, 0x4012, 4012, m_rare, b_mint, 50)
            _add_gift(cid_stale, 0x4013, 4013, m_rare, b_mint, 55)

        store.save_collection_liquidity(c_liq.address, {"sales_per_day": 40.0, "transfers_per_day": 200.0, "confirmed_sales": 10, "liquidity_tier": "high"}, now=lambda: ts)
        store.save_collection_liquidity(c_low.address, {"sales_per_day": 0.2, "transfers_per_day": 5.0, "confirmed_sales": 2, "liquidity_tier": "low"}, now=lambda: ts)
        store.save_collection_liquidity(c_stale.address, {"sales_per_day": 40.0, "transfers_per_day": 200.0, "confirmed_sales": 10, "liquidity_tier": "high"}, now=lambda: ts)

        def _save_ts(coll_a, k, v, cnt, med_g, recent, last_t, upd_t=ts):
            store.save_trait_sales_30d(
                coll_a, k, v,
                {
                    "total": 20, "checked": 20, "sampled": False, "transfers_30d": 10,
                    "sales_count": cnt, "min_nano": 30 * 10**9, "median_nano": med_g * 10**9,
                    "p75_nano": (med_g + 2) * 10**9, "max_nano": 90 * 10**9,
                    "last_sale_ts": last_t, "recent_sales": recent,
                },
                now=lambda: upd_t,
            )

        # Cached post-entry sales for tested drivers (RareModel tested via live trait_sales_fn callback!)
        _save_ts(c_liq.address, "model", "UnsoldModel", 4, 47, [[post_sale_ts, 46 * 10**9], [pre_sale_ts, 48 * 10**9]], post_sale_ts)
        _save_ts(c_liq.address, "backdrop", "Sky Blue", 5, 55, [[post_sale_ts, 55 * 10**9]], post_sale_ts)
        _save_ts(c_liq.address, "backdrop", "Onyx Black", 3, 42, [[post_sale_ts, 41 * 10**9], [pre_sale_ts, 42 * 10**9]], post_sale_ts)
        _save_ts(c_liq.address, "model", "PreEntryOnlyModel", 4, 50, [[pre_sale_ts, 52 * 10**9]], pre_sale_ts)
        _save_ts(c_liq.address, "model", "PostCheapModel", 4, 50, [[post_sale_ts, 30 * 10**9], [pre_sale_ts, 55 * 10**9]], post_sale_ts)
        _save_ts(c_liq.address, "model", "TwoSalesModel", 2, 60, [[post_sale_ts, 60 * 10**9]], post_sale_ts)
        _save_ts(c_liq.address, "model", "LowMedianModel", 5, 38, [[post_sale_ts, 90 * 10**9]], post_sale_ts)
        _save_ts(c_liq.address, "model", "OnePeerModel", 5, 90, [[post_sale_ts, 90 * 10**9]], post_sale_ts)
        _save_ts(c_liq.address, "pattern", "double_digit", 4, 46, [[post_sale_ts, 47 * 10**9]], post_sale_ts)
        _save_ts(c_liq.address, "pattern", "iconic_number", 4, 65, [[post_sale_ts, 65 * 10**9]], post_sale_ts)
        _save_ts(c_liq.address, "pattern", "monochrome", 4, 60, [[post_sale_ts, 60 * 10**9]], post_sale_ts)
        _save_ts(c_liq.address, "pattern", "single_digit", 4, 85, [[post_sale_ts, 85 * 10**9]], post_sale_ts)
        _save_ts(c_low.address, "model", "RareModel", 5, 50, [[post_sale_ts, 50 * 10**9]], post_sale_ts)
        _save_ts(c_stale.address, "model", "RareModel", 5, 50, [[post_sale_ts, 50 * 10**9]], post_sale_ts)
        # Pre-entry stale cache for RareModel (updated BEFORE acquisition!) MUST be bypassed and refreshed!
        _save_ts(c_liq.address, "model", "RareModel", 4, 47, [[pre_sale_ts, 48 * 10**9]], pre_sale_ts, upd_t=float(acquired_ts - 600))

        fn_calls: list[tuple[str, str]] = []

        def fake_trait_sales(client, st_obj, registry, coll, kind, val, *, now_ts, cache=None):
            fn_calls.append((kind, val))
            if coll == c_liq.address and kind == "model" and val == "RareModel":
                return {
                    "sales_count": 4, "median_nano": 47 * 10**9, "last_sale_ts": post_sale_ts,
                    "recent_sales": [[post_sale_ts, 46 * 10**9], [pre_sale_ts, 48 * 10**9]],
                }
            return None

        with PaperJournal(tmp_path / "syn_trait_j.sqlite", starting_bankroll_gram=1500) as j:
            d_model = j.record_decision(action="buy", strategy="rare_hold", entry_gram=23, target_exit_gram=45, asset_address=nft_model_ok, collection=c_liq.name, marketplace="Getgems", thesis="Rare model target 45", now_ts=acquired_ts)
            j.record_decision(action="buy", strategy="rare_hold", entry_gram=23, target_exit_gram=45, asset_address=nft_unsold_bad, collection=c_liq.name, marketplace="Getgems", thesis="Own fixed listing still unsold at 23", now_ts=acquired_ts)
            j.record_decision(action="buy", strategy="rare_hold", entry_gram=22, target_exit_gram=45, asset_address=nft_sky_bad, collection=c_liq.name, marketplace="Getgems", thesis="Ordinary backdrop Sky Blue must not trigger", now_ts=acquired_ts)
            d_onyx = j.record_decision(action="buy", strategy="rare_hold", entry_gram=24, target_exit_gram=40, asset_address=nft_onyx_ok, collection=c_liq.name, marketplace="Getgems", thesis="Rare Onyx Black target 40", now_ts=acquired_ts)
            j.record_decision(action="buy", strategy="rare_hold", entry_gram=22, target_exit_gram=45, asset_address=nft_pre_only_bad, collection=c_liq.name, marketplace="Getgems", thesis="Pre-entry sales only must not trigger", now_ts=acquired_ts)
            j.record_decision(action="buy", strategy="rare_hold", entry_gram=22, target_exit_gram=45, asset_address=nft_post_cheap_bad, collection=c_liq.name, marketplace="Getgems", thesis="Post-entry cheap sale 30 < 45 must not trigger", now_ts=acquired_ts)
            j.record_decision(action="buy", strategy="rare_hold", entry_gram=22, target_exit_gram=45, asset_address=nft_two_bad, collection=c_liq.name, marketplace="Getgems", thesis="Only 2 sales spread must not trigger", now_ts=acquired_ts)
            j.record_decision(action="buy", strategy="rare_hold", entry_gram=22, target_exit_gram=45, asset_address=nft_med_bad, collection=c_liq.name, marketplace="Getgems", thesis="Median below target must not trigger", now_ts=acquired_ts)
            j.record_decision(action="buy", strategy="rare_hold", entry_gram=22, target_exit_gram=45, asset_address=nft_one_bad, collection=c_liq.name, marketplace="Getgems", thesis="Only 1 peer on sale must not trigger", now_ts=acquired_ts)
            d_pat = j.record_decision(action="buy", strategy="rare_hold", entry_gram=22, target_exit_gram=45, asset_address=nft_pat_ok, collection=c_liq.name, marketplace="Getgems", thesis="Double digit pattern target 45 with 3 peers", now_ts=acquired_ts)
            j.record_decision(action="buy", strategy="rare_hold", entry_gram=22, target_exit_gram=45, asset_address=nft_iconic_bad, collection=c_liq.name, marketplace="Getgems", thesis="Iconic number umbrella must not trigger", now_ts=acquired_ts)
            j.record_decision(action="buy", strategy="rare_hold", entry_gram=22, target_exit_gram=45, asset_address=nft_mono_bad, collection=c_liq.name, marketplace="Getgems", thesis="Non-rare monochrome must not trigger", now_ts=acquired_ts)
            j.record_decision(action="buy", strategy="rare_hold", entry_gram=22, target_exit_gram=45, asset_address=nft_pat2_bad, collection=c_liq.name, marketplace="Getgems", thesis="Pattern with < 3 peers must not trigger", now_ts=acquired_ts)
            j.record_decision(action="buy", strategy="rare_hold", entry_gram=22, target_exit_gram=45, asset_address=nft_low_bad, collection=c_low.name, marketplace="Getgems", thesis="Low liquidity must not trigger", now_ts=acquired_ts)
            j.record_decision(action="buy", strategy="fast_flip", entry_gram=20, target_exit_gram=28, asset_address=nft_stale_coll, collection=c_stale.name, marketplace="Getgems", thesis="Stale collection floor index > 24h must not trigger", now_ts=acquired_ts)
            j.record_decision(action="buy", strategy="rare_hold", entry_gram=22, target_exit_gram=45, asset_address=nft_stale_trait, collection=c_stale.name, marketplace="Getgems", thesis="Stale trait index > 24h must not trigger", now_ts=acquired_ts)

            st_dict: dict = {}
            evs = evaluate_synthetic_exits(
                j.list_decisions(status="open", action="buy", limit=None),
                store, reg, state=st_dict, ts=NOW, trait_sales_fn=fake_trait_sales,
            )
            by_id = {ev.decision_id: ev for ev in evs}
            assert set(by_id) == {d_model["id"], d_onyx["id"], d_pat["id"]}
            assert fn_calls == [("model", "RareModel")]  # Pre-entry cache refreshed once; invalid drivers never hit network!

            ev_m = by_id[d_model["id"]]
            assert ev_m.data["source"] == "trait_floor_confirmed"
            assert ev_m.data["driver_kind"] == "model" and ev_m.data["driver_value"] == "RareModel"
            assert ev_m.data["floor_gram"] == "48" and ev_m.data["exit_gram"] == "45"
            assert ev_m.data["est_fee_gram"] == "2.5" and ev_m.data["est_pnl_gram"] == "19.5"
            assert ev_m.data["driver_sales_30d_count"] == 4 and ev_m.data["driver_sales_30d_median_gram"] == "47"
            assert ev_m.data["post_entry_sale_gram"] == "46" and ev_m.data["post_entry_sale_at"] is not None

            ev_b = by_id[d_onyx["id"]]
            assert ev_b.data["source"] == "trait_floor_confirmed"
            assert ev_b.data["driver_kind"] == "backdrop" and ev_b.data["driver_value"] == "Onyx Black"

            ev_p = by_id[d_pat["id"]]
            assert ev_p.data["source"] == "trait_floor_confirmed"
            assert ev_p.data["driver_kind"] == "pattern" and ev_p.data["driver_value"] == "double_digit"

            # Fail-closed on last_sale_ts=None, malformed last_sale_ts, or active_entry_listing_prices < target!
            for bad_s30 in (
                {"sales_count": 5, "median_nano": 50 * 10**9, "last_sale_ts": None, "recent_sales": [[post_sale_ts, 50 * 10**9]]},
                {"sales_count": 5, "median_nano": 50 * 10**9, "last_sale_ts": "bad", "recent_sales": [[post_sale_ts, 50 * 10**9]]},
                {"sales_count": 5, "median_nano": 50 * 10**9, "last_sale_ts": NOW - 35 * 86400, "recent_sales": [[NOW - 35 * 86400, 50 * 10**9]]},
            ):
                assert evaluate_synthetic_exits(
                    [d_model], store, reg, state={}, ts=NOW,
                    trait_sales_fn=lambda *a, s=bad_s30, **k: s,
                ) == []
            assert evaluate_synthetic_exits(
                [d_model], store, reg, state={}, ts=NOW,
                trait_sales_fn=fake_trait_sales,
                active_entry_listing_prices={d_model["id"]: 23 * 10**9},
            ) == []

            # cooldown_s=0 disables cooldown cleanly (re-alerts immediately instead of infinite suppression!)
            st_no_cd: dict = {}
            e1 = evaluate_synthetic_exits([d_model], store, reg, state=st_no_cd, ts=NOW, cooldown_s=0, trait_check_interval_s=0, trait_sales_fn=fake_trait_sales)
            e2 = evaluate_synthetic_exits([d_model], store, reg, state=st_no_cd, ts=NOW + 10, cooldown_s=0, trait_check_interval_s=0, trait_sales_fn=fake_trait_sales)
            assert len(e1) == 1 and len(e2) == 1

            # Same-cycle acquisition (ts <= acquired_ts) MUST skip trait_sales_fn cleanly without setting throttle!
            same_cycle_calls = {"n": 0}
            st_same: dict = {}
            assert evaluate_synthetic_exits(
                [d_model], store, reg, state=st_same, ts=acquired_ts,
                trait_sales_fn=lambda *a, **k: (same_cycle_calls.__setitem__("n", same_cycle_calls["n"] + 1) or None),
            ) == []
            assert same_cycle_calls["n"] == 0 and not st_same.get("synthetic_trait_checked")

            # trait_check_interval_s throttles repeat live trait_sales_fn lookups across cycles!
            t_calls = {"n": 0}

            def _miss_trait_sales(*a, **k):
                t_calls["n"] += 1
                return None

            st_tthr: dict = {}
            assert evaluate_synthetic_exits([d_model], store, reg, state=st_tthr, ts=NOW, trait_check_interval_s=3600, trait_sales_fn=_miss_trait_sales) == []
            assert t_calls["n"] == 1
            assert evaluate_synthetic_exits([d_model], store, reg, state=st_tthr, ts=NOW + 300, trait_check_interval_s=3600, trait_sales_fn=_miss_trait_sales) == []
            assert t_calls["n"] == 1  # throttled within 1h!
            assert evaluate_synthetic_exits([d_model], store, reg, state=st_tthr, ts=NOW + 3700, trait_check_interval_s=3600, trait_sales_fn=_miss_trait_sales) == []
            assert t_calls["n"] == 2  # allowed after 1h!

            # Telegram HTML card renders balanced HTML for trait_floor_confirmed with post-entry sale
            tg_msgs = format_telegram_messages({"as_of": "2027-01-02T15:00:00Z", "events": evs})
            assert tg_msgs and "RareModel" in tg_msgs[0] and "после входа" in tg_msgs[0]
            for ch in tg_msgs:
                p = _TagBalanceChecker()
                p.feed(ch)
                assert not p.errors and not p.stack
    finally:
        store.close()


def test_synthetic_exits_instant_sell_bid_same_cycle_auction_win_and_rendering(reg, tmp_path):
    """PR #46 Round 2: live funded Instant Sell exit triggers immediately for auction_instant_arb (even
    without GiftStore / in low liquidity and in the SAME watch cycle as AUCTION_WON), respects TTL >= 15m /
    remaining_slots > 0 / strict profitability / throttling, handles COLLECTION_BID_FILLED collection-address
    links cleanly (/collection/ not /nft/), and never contradicts BUY_LISTING_SOLD (across cycles) or
    BUY_LISTING_DELISTED (same cycle)."""
    from mena_agent.monitor.dispatcher import build_focused_prompt

    c_arb = next(c for c in reg.collections.values() if c.gift)
    tm_code = next(h for h, c in reg.contract_codes.items() if c.type == "telemint" and c.version == "gifts_v2")
    v3_sale_code = next(h for h, c in reg.contract_codes.items() if c.type == "fixprice_sale" and c.version == "v3r3")
    gg_fee = next(a for a, f in reg.fee_wallets.items() if f.marketplace == "Getgems" and f.confirmed)

    is_contract = "0:" + "cc" * 32
    nft_arb = "0:" + "71" * 32
    nft_hold = "0:" + "72" * 32
    nft_flip = "0:" + "73" * 32
    nft_sold = "0:" + "74" * 32
    sale_sold = "0:" + "75" * 32
    nft_delist = "0:" + "76" * 32
    sale_delist = "0:" + "77" * 32

    good_bid = {
        "marketplace": "Getgems",
        "contract": is_contract,
        "top_bid_nano": 17_110_000_000,
        "instant_net_nano": 16_420_000_000,
        "remaining_slots": 2,
        "finish_at": NOW + 3600,
    }

    with PaperJournal(tmp_path / "syn_is.sqlite", starting_bankroll_gram=500) as j:
        # 1. Unit checks on evaluate_synthetic_exits with store=None!
        d_arb = j.record_decision(
            action="buy", strategy="auction_instant_arb", entry_gram=13, target_exit_gram="17.11",
            est_fee_gram="0.69", asset_address=nft_arb, collection=c_arb.name,
            marketplace="Fragment", thesis="Won arb auction ready for Instant Sell", now_ts=NOW - 300,
        )
        d_hold = j.record_decision(
            action="buy", strategy="rare_hold", entry_gram=14, target_exit_gram=30,
            est_fee_gram="1.75", asset_address=nft_hold, collection=c_arb.name,
            marketplace="Getgems", thesis="Rare hold target 30 must not exit on 17.11 instant bid", now_ts=NOW - 300,
        )
        d_flip = j.record_decision(
            action="buy", strategy="fast_flip", entry_gram=12, target_exit_gram=17,
            est_fee_gram="1.1", asset_address=nft_flip, collection=c_arb.name,
            marketplace="Getgems", thesis="Fast flip target 17 (net 15.9 <= instant_net 16.42)", now_ts=NOW - 300,
        )
        # Filled collection_bid -> action='buy' with collection address as asset_address & acquired_at set!
        d_cb = j.record_decision(
            action="collection_bid", strategy="instant_sell", entry_gram=12, target_exit_gram=17,
            est_fee_gram="1.1", asset_address=c_arb.address, collection=c_arb.name,
            marketplace="Getgems", thesis="Collection bid filled without specific NFT", now_ts=NOW - 7200,
        )
        d_cb_filled = j.close_position(d_cb["id"], outcome="filled", actual_entry_gram=12, now_ts=NOW - 60)
        assert d_cb_filled["action"] == "buy" and d_cb_filled["acquired_at"] is not None

        # Reject expiring < 15m, zero slots, and unprofitable (net <= entry)
        for bad_bid in (
            {**good_bid, "finish_at": NOW + 600},
            {**good_bid, "remaining_slots": 0},
            {**good_bid, "top_bid_nano": 13_500_000_000, "instant_net_nano": 13_000_000_000},
        ):
            assert evaluate_synthetic_exits([d_arb], None, reg, state={}, ts=NOW, instant_sell_fn=lambda *a, b=bad_bid, **k: b) == []

        # Good bid triggers d_arb, d_flip, AND d_cb_filled (collection asset -> nft=None & /collection/ link!),
        # while NEVER prematurely triggering d_hold!
        evs = evaluate_synthetic_exits(
            [d_arb, d_hold, d_flip, d_cb_filled], None, reg, state={}, ts=NOW,
            instant_sell_fn=lambda *a, **k: good_bid,
        )
        by_id = {ev.decision_id: ev for ev in evs}
        assert set(by_id) == {d_arb["id"], d_flip["id"], d_cb_filled["id"]}
        ev_a = by_id[d_arb["id"]]
        assert ev_a.data["source"] == "instant_sell_bid"
        assert ev_a.data["exit_gram"] == "17.11" and ev_a.data["est_fee_gram"] == "0.69"
        assert ev_a.data["est_net_exit_gram"] == "16.42" and ev_a.data["est_pnl_gram"] == "3.42"
        assert ev_a.data["instant_sell_contract"] == to_friendly(is_contract)

        ev_cb = by_id[d_cb_filled["id"]]
        assert ev_cb.nft is None and ev_cb.data["collection_address"] == to_friendly(c_arb.address)
        tg_cb = format_telegram_messages({"as_of": "2027-01-02T15:00:00Z", "events": [ev_cb]})
        assert f"/collection/{to_friendly(c_arb.address)}" in tg_cb[0]
        assert f"/nft/{to_friendly(c_arb.address)}" not in tg_cb[0]
        p_cb = build_focused_prompt("portfolio_events", (ev_cb,))
        assert f"коллекция={to_friendly(c_arb.address)}" in p_cb and "NFT=—" not in p_cb

        # Throttling check: fast_flip throttled within 900s, while auction_instant_arb STILL checks live immediately!
        calls = {"n": 0}

        def counted_is(*a, **k):
            calls["n"] += 1
            return good_bid

        st_thr: dict = {}
        assert len(evaluate_synthetic_exits([d_flip], None, reg, state=st_thr, ts=NOW, instant_sell_fn=counted_is)) == 1
        assert calls["n"] == 1
        # Within 900s, a second fast_flip check (different id) skips network via throttle:
        d_flip2 = {**d_flip, "id": 999}
        assert evaluate_synthetic_exits([d_flip2], None, reg, state=st_thr, ts=NOW + 300, instant_sell_fn=counted_is) == []
        assert calls["n"] == 1
        # Yet auction_instant_arb in SAME collection bypasses throttle and fires immediately!
        assert len(evaluate_synthetic_exits([d_arb], None, reg, state=st_thr, ts=NOW + 300, instant_sell_fn=counted_is)) == 1
        assert calls["n"] == 2

        # Balanced Telegram card & accurate dispatcher prompt for instant_sell_bid
        tg_msgs = format_telegram_messages({"as_of": "2027-01-02T15:00:00Z", "events": [ev_a, ev_cb]})
        assert tg_msgs and "Мгновенный выход в Instant Sell" in tg_msgs[0] and to_friendly(is_contract) in tg_msgs[0]
        for ch in tg_msgs:
            p = _TagBalanceChecker()
            p.feed(ch)
            assert not p.errors and not p.stack
        prompt = build_focused_prompt("portfolio_events", (ev_a,))
        assert "source=instant_sell_bid" in prompt and "exit=17.11 GRAM" in prompt and "fee=0.69 GRAM" in prompt
        assert to_friendly(is_contract) in prompt

    # 2. End-to-end run_watch_cycle:
    #    - AUCTION_WON on auction_instant_arb updates acquired_at AND triggers instant_sell_bid in SAME cycle
    #    - BUY_LISTING_SOLD is NOT contradicted by SYNTHETIC_EXIT_REACHED in Cycle 1 OR Cycle 2!
    #    - BUY_LISTING_DELISTED is NOT contradicted by SYNTHETIC_EXIT_REACHED in Cycle 1 OR Cycle 2!
    with PaperJournal(tmp_path / "syn_e2e.sqlite", starting_bankroll_gram=500) as j2:
        d_bid = j2.record_decision(
            action="bid", strategy="auction_instant_arb", entry_gram="14.4", target_exit_gram="17.11",
            est_fee_gram="0.69", asset_address=to_friendly(nft_arb), contract_address=to_friendly(nft_arb),
            collection=c_arb.name, marketplace="Fragment", offer_checked=True,
            thesis="Arb auction about to win at 12.5 -> conservative 13.125", now_ts=NOW - 7200,
        )
        d_sold = j2.record_decision(
            action="buy", strategy="fast_flip", entry_gram=12, target_exit_gram=17,
            est_fee_gram="1.1", asset_address=to_friendly(nft_sold), contract_address=to_friendly(sale_sold),
            collection=c_arb.name, marketplace="Getgems", offer_checked=True,
            thesis="Buy whose fixed listing just sold on-chain", now_ts=NOW - 3600,
        )
        d_delist = j2.record_decision(
            action="buy", strategy="fast_flip", entry_gram=12, target_exit_gram=17,
            est_fee_gram="1.1", asset_address=to_friendly(nft_delist), contract_address=to_friendly(sale_delist),
            collection=c_arb.name, marketplace="Getgems", offer_checked=True,
            thesis="Buy whose fixed listing was delisted without sale", now_ts=NOW - 3600,
        )

        def _v3_complete_boc(nft_a: str) -> str:
            return base64.b64encode(
                begin_cell()
                .store_bit(1)  # is_complete = True
                .store_uint(NOW - 3600, 32)
                .store_address(Address(GETGEMS_MP))
                .store_address(Address(nft_a))
                .store_address(Address(W1))
                .store_coins(12 * 10**9)
                .store_ref(
                    begin_cell()
                    .store_address(Address(gg_fee))
                    .store_coins(600_000_000)
                    .store_address(Address(OTHER))
                    .store_coins(0)
                    .end_cell()
                )
                .end_cell()
                .to_boc()
            ).decode()

        states = {
            nft_arb: {"status": "active", "code_hash": tm_code, "data_boc": _teleitem_boc(c_arb.address, W2, has_auction=False)},
            sale_sold: {"status": "active", "code_hash": v3_sale_code, "data_boc": _v3_complete_boc(nft_sold)},
            sale_delist: {"status": "active", "code_hash": v3_sale_code, "data_boc": _v3_complete_boc(nft_delist)},
        }

        def fake_hist(addr, **kwargs):
            if addr == nft_arb:
                return {"sales": [{"kind": "sale", "time": "2026-12-23T06:00:00Z", "marketplace": "Fragment", "payment": [{"currency": GRAM, "exact": True, "minimal_units": 12_500_000_000}]}]}
            if addr == nft_sold:
                return {"sales": [{"kind": "sale", "time": "2026-12-23T07:30:00Z", "marketplace": "Getgems", "payment": [{"currency": GRAM, "exact": True, "minimal_units": 12 * 10**9}]}]}
            return {"sales": []}

        state_file = tmp_path / "syn_e2e_state.json"
        res1 = run_watch_cycle(
            client=_FakeToncenter(states), journal=j2, registry=reg,
            config=MonitorConfig(auto_settle=True, scan_market=False, conservative_auction_fill=True, check_synthetic_exits=True),
            state_path=state_file,
            history_fn=fake_hist,
            instant_sell_fn=lambda *a, **k: good_bid,
            now=lambda: float(NOW),
        )
        ev_pairs1 = [(ev.kind, ev.decision_id) for ev in res1["events"]]
        assert ("AUCTION_WON", d_bid["id"]) in ev_pairs1
        assert ("SYNTHETIC_EXIT_REACHED", d_bid["id"]) in ev_pairs1
        assert ("BUY_LISTING_SOLD", d_sold["id"]) in ev_pairs1
        assert ("BUY_LISTING_DELISTED", d_delist["id"]) in ev_pairs1
        assert ("SYNTHETIC_EXIT_REACHED", d_sold["id"]) not in ev_pairs1
        assert ("SYNTHETIC_EXIT_REACHED", d_delist["id"]) not in ev_pairs1
        # bid_won updated acquired_at to NOW (> original created_at)!
        d_bid_now = j2.decisions_by_ids({d_bid["id"]})[0]
        assert d_bid_now["acquired_at"] is not None and d_bid_now["acquired_at"] != d_bid_now["created_at"]

        syn_ev = next(ev for ev in res1["events"] if ev.kind == "SYNTHETIC_EXIT_REACHED" and ev.decision_id == d_bid["id"])
        assert syn_ev.data["source"] == "instant_sell_bid"
        assert syn_ev.data["entry_gram"] == "13.125"
        assert syn_ev.data["est_pnl_gram"] == "3.295"

        # Cycle 2 (5m later, d_sold & d_delist still status='open' waiting for Hermes):
        # buy_seen_complete MUST keep preventing SYNTHETIC_EXIT_REACHED on both!
        res2 = run_watch_cycle(
            client=_FakeToncenter(states), journal=j2, registry=reg,
            config=MonitorConfig(auto_settle=True, scan_market=False, conservative_auction_fill=True, check_synthetic_exits=True),
            state_path=state_file,
            history_fn=fake_hist,
            instant_sell_fn=lambda *a, **k: good_bid,
            now=lambda: float(NOW + 300),
        )
        ev_pairs2 = [(ev.kind, ev.decision_id) for ev in res2["events"]]
        assert ("SYNTHETIC_EXIT_REACHED", d_sold["id"]) not in ev_pairs2
        assert ("SYNTHETIC_EXIT_REACHED", d_delist["id"]) not in ev_pairs2
