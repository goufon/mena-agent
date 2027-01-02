"""Regression tests for Wave 2 (PR #34):
- C3: explicit `listing_kind` restores Fragment Buy-Now (`sale_contract IS NULL, listing_kind='fixed_sale'`)
  to `scan_underpriced(deal_kind="sale")` while keeping unstarted Fragment auctions classified as `auction`.
- C5: `sync_price_changes` rejects unowned decoy contracts, blocks stale-contract deletion of active listings,
  protects against same-batch decoy shadowing, uses `sort=asc` with `start_utime`, and never skips past truncated/errored pages.
- H2: expired auctions & auction starting bids are excluded from fixed floors (`collection_floor`, `fixed_collection_floors`,
  `trait_floor`, `pattern_floor`, `model_price_map`, `floor_snapshot`, and `scan_underpriced` baseline `collection_floor_nano`).
- M1: `_record_snapshots` writes collection-level rows only (`model IS NULL`), and `prune_floor_snapshots` deletes legacy
  per-model & >14d rows and checkpoints WAL.
- H3 / §4.2: SQLite WAL helper enforces `busy_timeout`, `foreign_keys=ON`, `BEGIN IMMEDIATE`, `PRAGMA user_version` fast path,
  and atomic check-then-write in `PaperJournal` without upgrade deadlocks under concurrent threads.
- §2.3: `ToncenterClient` adds backoff jitter; `GetgemsReadClient` reuses its persistent `httpx.Client` across requests
  and retries once on transient 5xx.
"""

from __future__ import annotations

import base64
import sqlite3
import threading

import httpx
import pytest
from pytoniq_core import Address, begin_cell

from mena_agent.chain.getgems_api import GetgemsReadClient
from mena_agent.journal import PaperJournal
from mena_agent.monitor.watcher import _verify_live_sale_candidates
from mena_agent.registry import load as load_registry
from mena_agent.sqlite_util import write_tx
from mena_agent.ton.toncenter import ToncenterClient, ToncenterError
from mena_agent.tools.gifts.fetch import recent_price_change_events, sale_prices
from mena_agent.tools.gifts.store import GiftStore

NOW = 1_798_400_000
MP = "0:584ee61b2dff0837116d0fcb5078d93964bcbe9c05fd6a141b1bfca5d6a43e18"
FEE = "0:408da3b28b6c065a593e10391269baaa9c5f8caebc0c69d9f0aabbab2a99256b"
FRAG_ROY = "0:68f3a076d3451a18fd41e05c71b4c020545d46b2757064e65825ded0c49bf02c"
OWNER = "0:" + "1" * 64
DECOY_OWNER = "0:" + "9" * 64


@pytest.fixture(scope="module")
def reg():
    return load_registry()


def _make_v4r1_boc(*, nft: str, full_price: int, owner: str = OWNER, complete: bool = False) -> str:
    static = (
        begin_cell()
        .store_address(Address(FEE))
        .store_address(Address(FEE))
        .store_uint(5000, 17)
        .store_uint(0, 17)
        .store_address(Address(nft))
        .store_uint(NOW - 3600, 32)
        .end_cell()
    )
    root = (
        begin_cell()
        .store_uint(1 if complete else 0, 1)
        .store_address(Address(MP))
        .store_address(Address(owner))
        .store_coins(full_price)
        .store_uint(0, 32)
        .store_uint(0, 64)
        .store_ref(static)
        .store_uint(0, 1)
        .end_cell()
    )
    return base64.b64encode(root.to_boc()).decode()


def _make_telemint_boc(
    *,
    coll: str,
    owner: str,
    initial_min_bid: int,
    max_bid: int,
    end_time: int,
    min_bid: int | None = None,
) -> str:
    cfg = begin_cell().store_uint(1, 256).store_address(Address(coll)).end_cell()
    content = begin_cell().end_cell()
    roy = begin_cell().store_uint(50, 16).store_uint(1000, 16).store_address(Address(FRAG_ROY)).end_cell()
    auc_state = (
        begin_cell()
        .store_bit(0)  # maybe last_bid = None
        .store_coins(min_bid if min_bid is not None else initial_min_bid)
        .store_uint(end_time, 32)
        .end_cell()
    )
    auc_cfg = (
        begin_cell()
        .store_address(Address(owner))
        .store_coins(initial_min_bid)
        .store_coins(max_bid)
        .store_uint(5, 8)
        .store_uint(300, 32)
        .store_uint(604800, 32)
        .end_cell()
    )
    auction = begin_cell().store_ref(auc_state).store_ref(auc_cfg).end_cell()
    state = (
        begin_cell()
        .store_address(Address(owner))
        .store_ref(content)
        .store_bit(1)
        .store_ref(auction)
        .store_ref(roy)
        .end_cell()
    )
    root = begin_cell().store_ref(cfg).store_bit(1).store_ref(state).end_cell()
    return base64.b64encode(root.to_boc()).decode()


def test_c3_fragment_buy_now_vs_unstarted_auction_classification_and_underpriced_scan(reg, tmp_path):
    """C3: Fragment Buy-Now (`sale_contract=None, is_buy_now=True`) gets `listing_kind='fixed_sale'` and surfaces in
    `scan_underpriced(deal_kind='sale')`, while an unstarted Fragment auction (`is_buy_now=False, end_time<1e9`)
    gets `listing_kind='auction'` and is excluded from fixed floors and `deal_kind='sale'`."""
    coll = next(c for c in reg.collections.values() if c.gift)
    tm_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "telemint" and cc.version == "gifts_v2")
    nft_buy_now = "0:" + "a" * 64
    nft_unstarted = "0:" + "b" * 64
    nft_expired = "0:" + "c" * 64

    buy_now_boc = _make_telemint_boc(
        coll=coll.address, owner=OWNER,
        initial_min_bid=18 * 10**9, max_bid=18 * 10**9, end_time=604800,
    )
    unstarted_boc = _make_telemint_boc(
        coll=coll.address, owner=OWNER,
        initial_min_bid=5 * 10**9, max_bid=0, end_time=604800,
    )
    expired_boc = _make_telemint_boc(
        coll=coll.address, owner=OWNER,
        initial_min_bid=4 * 10**9, max_bid=0, end_time=NOW - 100,
    )

    class _TC:
        def get(self, path, params=None):
            assert path == "/accountStates"
            return {
                "accounts": [
                    {"address": nft_buy_now.upper(), "code_hash": tm_hash, "data_boc": buy_now_boc},
                    {"address": nft_unstarted.upper(), "code_hash": tm_hash, "data_boc": unstarted_boc},
                    {"address": nft_expired.upper(), "code_hash": tm_hash, "data_boc": expired_boc},
                ]
            }

    prices, errs = sale_prices(
        _TC(),
        [
            {"address": nft_buy_now, "on_sale": True, "sale_contract": None},
            {"address": nft_unstarted, "on_sale": True, "sale_contract": None},
            {"address": nft_expired, "on_sale": True, "sale_contract": None},
        ],
        reg,
        now_ts=NOW,
    )
    assert errs == []
    assert prices[nft_buy_now].listing_kind == "fixed_sale" and prices[nft_buy_now].auction_end_ts is None
    assert prices[nft_unstarted].listing_kind == "auction" and prices[nft_unstarted].auction_end_ts is None
    assert prices[nft_expired].complete is True and prices[nft_expired].listing_kind == "auction"

    # Now seed a GiftStore containing:
    # - 15 baseline fixed sales at 10..14 GRAM
    # - 1 Fragment Buy-Now candidate (sale_contract=None, listing_kind='fixed_sale') at 18 GRAM for Model="Crown"
    # - 11 fixed peers for Model="Crown" at 40..90 GRAM
    # - 1 unstarted Fragment auction (sale_contract=None, listing_kind='auction', auction_end_ts=None) at 5 GRAM!
    # - 1 expired auction (auction_end_ts = NOW - 100) at 3 GRAM!
    with GiftStore(tmp_path / "c3.sqlite") as store:
        cid = store._collection_id(coll.address)
        ts = float(NOW)
        with write_tx(store._db):
            store._db.execute("UPDATE collection SET synced_at=?, full_at=?, gifts=30 WHERE id=?", (ts, ts, cid))
            m_plain = store._trait_id("model", "Plain")
            m_crown = store._trait_id("model", "Crown")
            b_blue = store._trait_id("backdrop", "Blue")
            s_star = store._trait_id("symbol", "Star")
            for i in range(1, 16):
                raw = bytes.fromhex(f"{i:064x}")
                store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (raw, cid, i, m_plain, b_blue, s_star))
                store._db.execute(
                    "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) "
                    "VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                    (raw, cid, f"0:{1000+i:064x}", (10 + (i % 5)) * 10**9, ts),
                )
            # Fragment Buy-Now candidate (sale_contract IS NULL, listing_kind='fixed_sale')
            bn_raw = bytes.fromhex("a" * 64)
            store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (bn_raw, cid, 501, m_crown, b_blue, s_star))
            store._db.execute(
                "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) "
                "VALUES (?,?, NULL, ?, 'priced', ?, NULL, 'fixed_sale')",
                (bn_raw, cid, 18 * 10**9, ts),
            )
            for j in range(1, 12):
                raw = bytes.fromhex(f"{200+j:064x}")
                store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (raw, cid, 600 + j, m_crown, b_blue, s_star))
                store._db.execute(
                    "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) "
                    "VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                    (raw, cid, f"0:{2000+j:064x}", (40 + j * 5) * 10**9, ts),
                )
            # Unstarted Fragment auction at 5 GRAM + expired auction at 3 GRAM
            un_raw = bytes.fromhex("b" * 64)
            ex_raw = bytes.fromhex("c" * 64)
            store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (un_raw, cid, 701, m_plain, b_blue, s_star))
            store._db.execute(
                "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) "
                "VALUES (?,?, NULL, ?, 'priced', ?, NULL, 'auction')",
                (un_raw, cid, 5 * 10**9, ts),
            )
            store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (ex_raw, cid, 702, m_plain, b_blue, s_star))
            store._db.execute(
                "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) "
                "VALUES (?,?, NULL, ?, 'priced', ?, ?, 'auction')",
                (ex_raw, cid, 3 * 10**9, ts, NOW - 100),
            )
            store._db.execute(
                "INSERT INTO listing_sync VALUES (?,?,?,?,?,?,?)",
                (cid, ts, ts, 100, 29, 27, 10 * 10**9),
            )

        # H2: All fixed-price floor APIs MUST return 10 GRAM (ignoring 5 GRAM unstarted & 3 GRAM expired auctions!)
        cf = store.collection_floor(coll.address, now=lambda: ts)
        assert cf is not None and cf["min_nano"] == 10 * 10**9
        ff = store.fixed_collection_floors()
        assert ff[coll.address]["floor_nano"] == 10 * 10**9
        tf = store.trait_floor(coll.address, model="Plain", now=lambda: ts)
        assert tf is not None and tf["min_nano"] == 10 * 10**9
        mmap = {m["model"]: m for m in store.model_price_map(coll.address, now=lambda: ts)}
        assert mmap["Plain"]["floor_nano"] == 10 * 10**9
        assert mmap["Crown"]["floor_nano"] == 18 * 10**9

        # C3: scan_underpriced(deal_kind="sale") MUST find the Fragment Buy-Now candidate!
        scan = store.scan_underpriced(deal_kind="sale", driver="model", max_price_nano=100 * 10**9, now=lambda: ts)
        assert len(scan["items"]) == 1
        it = scan["items"][0]
        assert it["nft"] == nft_buy_now and it["contract"] is None and it["listing_kind"] == "fixed_sale"
        assert it["collection_floor_nano"] == 10 * 10**9  # NOT distorted to 3 or 5 GRAM by auctions!

        # MEDIUM #3: cheap unstarted auction (5 GRAM) must NOT suppress a real fixed-sale collection snipe (8 GRAM vs 10 GRAM peers)!
        cheap_fix_raw = bytes.fromhex("d" * 64)
        with write_tx(store._db):
            store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (cheap_fix_raw, cid, 801, m_plain, b_blue, s_star))
            store._db.execute(
                "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) "
                "VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                (cheap_fix_raw, cid, "0:" + "8" * 64, 8 * 10**9, ts),
            )
        scan_coll = store.scan_underpriced(deal_kind="sale", driver="collection", max_price_nano=100 * 10**9, now=lambda: ts)
        assert any(x["nft"] == "0:" + "d" * 64 for x in scan_coll["items"])

        # CRITICAL #2: backfill_auction_ends MUST NOT delete live rows when /accountStates errors!
        class _FailTC:
            def get(self, path, params=None):
                raise ToncenterError("HTTP 429 rate limited")

        bf_err = store.backfill_auction_ends(_FailTC(), reg, collection=coll.address, now=lambda: ts)
        assert bf_err["expired_removed"] == 0 and bf_err["skipped_unfetched"] == 3 and bf_err["errors"]
        assert store._db.execute("SELECT COUNT(*) FROM listing WHERE sale_contract IS NULL").fetchone()[0] == 3

        # Clean backfill updates listing_kind on unstarted auction, removes expired auction, AND updates listing_sync!
        bf = store.backfill_auction_ends(_TC(), reg, collection=coll.address, now=lambda: ts)
        assert bf["expired_removed"] == 1 and bf["updated"] == 2 and bf["skipped_unfetched"] == 0
        row_bn = store._db.execute("SELECT listing_kind FROM listing WHERE address=?", (bn_raw,)).fetchone()
        row_un = store._db.execute("SELECT listing_kind FROM listing WHERE address=?", (un_raw,)).fetchone()
        row_ex = store._db.execute("SELECT listing_kind FROM listing WHERE address=?", (ex_raw,)).fetchone()
        assert row_bn == ("fixed_sale",) and row_un == ("auction",) and row_ex is None
        ls_row = store._db.execute("SELECT on_sale_count, priced_count, floor_nano FROM listing_sync WHERE collection=?", (cid,)).fetchone()
        assert ls_row == (29, 28, 8 * 10**9)

    # HIGH #3: watcher._verify_live_sale_candidates live-verifies Fragment Buy-Now (`contract=None`)!
    stale_snipes: dict = {}
    errs_v: list[str] = []
    cands = [
        {"nft": nft_buy_now, "contract": None, "price_nano": 18 * 10**9},
        {"nft": nft_unstarted, "contract": None, "price_nano": 5 * 10**9},
        {"nft": nft_expired, "contract": None, "price_nano": 4 * 10**9},
        {"nft": "0:" + "e" * 64, "contract": None, "price_nano": 10 * 10**9},  # missing state
    ]
    verified = _verify_live_sale_candidates(_TC(), cands, reg, ts=NOW, max_age_days=30, stale_snipes=stale_snipes, errors=errs_v)
    assert len(verified) == 1 and verified[0][0]["nft"] == nft_buy_now and verified[0][2] == "Fragment"
    # Repriced >5% Fragment Buy-Now (index says 15 GRAM, chain says 18 GRAM -> +20%) MUST be dropped
    verified_hi = _verify_live_sale_candidates(
        _TC(), [{"nft": nft_buy_now, "contract": None, "price_nano": 15 * 10**9}], reg,
        ts=NOW, max_age_days=30, stale_snipes=stale_snipes, errors=errs_v,
    )
    assert verified_hi == []


def test_c5_sync_price_changes_blocks_decoy_injection_stale_delete_and_asc_truncation(reg, tmp_path):
    """C5:
    1) Decoy `v4r1` contract not owning the NFT cannot inject fake cheap price or shadow a real contract in the same batch;
    2) Completed old sale contract cannot delete a newer active sale contract's listing;
    3) With `since_utime` set, queries use `sort=asc` and cursor never skips past a truncated/errored opcode."""
    coll = next(c for c in reg.collections.values() if c.gift)
    v4_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "v4r1")
    nft1 = "0:" + "a" * 64
    nft2 = "0:" + "b" * 64
    sc_real = "0:" + "2" * 64
    sc_fake = "0:" + "3" * 64
    sc_old_done = "0:" + "4" * 64
    sc_active2 = "0:" + "5" * 64

    boc_real = _make_v4r1_boc(nft=nft1, full_price=24 * 10**9)
    boc_fake = _make_v4r1_boc(nft=nft1, full_price=2 * 10**9, owner=DECOY_OWNER)  # fake 2 GRAM spoof!
    boc_old_done = _make_v4r1_boc(nft=nft2, full_price=20 * 10**9, complete=True)  # stale completed contract!

    seen_sorts: list[str] = []

    class _FakeTC:
        def get(self, path, params=None):
            p = dict(params or [])
            if path == "/messages":
                seen_sorts.append(str(p.get("sort")))
                if p.get("opcode") == "0xfd135f7b":
                    return {
                        "messages": [
                            {"destination": sc_real.upper(), "created_at": NOW - 20},
                            {"destination": sc_fake.upper(), "created_at": NOW - 15},
                            {"destination": sc_old_done.upper(), "created_at": NOW - 10},
                        ]
                    }
                return {"messages": []}
            if path == "/accountStates":
                return {
                    "accounts": [
                        {"address": sc_real.upper(), "code_hash": v4_hash, "data_boc": boc_real},
                        {"address": sc_fake.upper(), "code_hash": v4_hash, "data_boc": boc_fake},
                        {"address": sc_old_done.upper(), "code_hash": v4_hash, "data_boc": boc_old_done},
                    ]
                }
            if path == "/nft/items":
                # Live chain confirms nft1 is owned by sc_real (NOT sc_fake!)
                return {
                    "nft_items": [
                        {
                            "address": nft1.upper(),
                            "owner_address": sc_real.upper(),
                            "real_owner": OWNER.upper(),
                            "on_sale": True,
                            "sale_contract_address": sc_real.upper(),
                        }
                    ]
                }
            raise AssertionError(f"unexpected {path} {params}")

    with GiftStore(tmp_path / "c5.sqlite") as store:
        cid = store._collection_id(coll.address)
        ts = float(NOW)
        with write_tx(store._db):
            store._db.execute("UPDATE collection SET synced_at=?, full_at=?, gifts=2 WHERE id=?", (ts, ts, cid))
            store._db.execute("INSERT INTO listing_sync VALUES (?,?,?,?,2,2,?)", (cid, ts, ts, 100, 30 * 10**9))
            store._db.execute("INSERT INTO sync_meta VALUES ('change_price_utime', ?)", (str(NOW - 100),))
            store._db.execute("INSERT INTO gift VALUES (?,?,1,NULL,NULL,NULL)", (bytes.fromhex("a" * 64), cid))
            store._db.execute("INSERT INTO gift VALUES (?,?,2,NULL,NULL,NULL)", (bytes.fromhex("b" * 64), cid))
            store._db.execute(
                "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) "
                "VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                (bytes.fromhex("a" * 64), cid, sc_real, 30 * 10**9, ts - 1000),
            )
            store._db.execute(
                "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) "
                "VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                (bytes.fromhex("b" * 64), cid, sc_active2, 35 * 10**9, ts - 1000),
            )

        stats = store.sync_price_changes(_FakeTC(), reg, now=lambda: ts)
        assert all(s == "asc" for s in seen_sorts)
        assert stats["rejected_unowned"] == 1
        assert stats["updated"] == 1 and stats["dropped"] == 1
        assert stats["removed"] == 0  # sc_old_done MUST NOT delete sc_active2!

        r1 = store._db.execute("SELECT sale_contract, price_nano FROM listing WHERE address=?", (bytes.fromhex("a" * 64),)).fetchone()
        r2 = store._db.execute("SELECT sale_contract, price_nano FROM listing WHERE address=?", (bytes.fromhex("b" * 64),)).fetchone()
        assert r1 == (sc_real, 24 * 10**9)
        assert r2 == (sc_active2, 35 * 10**9)

    # Cursor truncation check: when v3r3 hits page cap at utime=1050 while v4r1 reaches 1500,
    # cursor MUST stay at 1050 (never skipping unread v3r3 messages!)
    class _TruncatedTC:
        def get(self, path, params=None):
            p = dict(params or [])
            if path == "/messages":
                if p.get("opcode") == "0x6c6c2080":
                    return {"messages": [{"destination": sc_real.upper(), "created_at": 1000 + i} for i in range(5)]}
                return {"messages": [{"destination": sc_real.upper(), "created_at": 1500}]}
            if path == "/accountStates":
                return {"accounts": [{"address": sc_real.upper(), "status": "uninit"}]}
            return {}

    _, cursor_ut, _ = recent_price_change_events(_TruncatedTC(), reg, since_utime=900, pages_per_opcode=1, page_size=5)
    assert cursor_ut == 1004

    # HIGH #1 + HIGH #2 + MEDIUM #2:
    # - Error in /accountStates MUST prevent cursor advancement;
    # - Burst >=200 msgs inside 60s overlap (<= old_cursor) retries at old_cursor+1 and moves forward without rolling back;
    # - Jetton-only v4r1 change_price (nano=0) clears stale TON price (`price_kind='hidden'/'jettons'`, `price_nano=NULL`).
    boc_jetton_only = _make_v4r1_boc(nft=nft1, full_price=0)
    with GiftStore(tmp_path / "c5_edge.sqlite") as store2:
        cid2 = store2._collection_id(coll.address)
        ts2 = float(NOW)
        with write_tx(store2._db):
            store2._db.execute("UPDATE collection SET synced_at=?, full_at=?, gifts=1 WHERE id=?", (ts2, ts2, cid2))
            store2._db.execute("INSERT INTO listing_sync VALUES (?,?,?,?,1,1,?)", (cid2, ts2, ts2, 100, 30 * 10**9))
            store2._db.execute("INSERT INTO sync_meta VALUES ('change_price_utime', ?)", (str(NOW - 50),))
            store2._db.execute("INSERT INTO gift VALUES (?,?,1,NULL,NULL,NULL)", (bytes.fromhex("a" * 64), cid2))
            store2._db.execute(
                "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) "
                "VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                (bytes.fromhex("a" * 64), cid2, sc_real, 30 * 10**9, ts2 - 100),
            )

        # 1) Error in /accountStates -> cursor MUST stay at NOW - 50
        class _ErrStatesTC:
            def get(self, path, params=None):
                if path == "/messages":
                    return {"messages": [{"destination": sc_real.upper(), "created_at": NOW - 5}]}
                raise ToncenterError("HTTP 503 accountStates down")

        st_err = store2.sync_price_changes(_ErrStatesTC(), reg, now=lambda: ts2)
        assert st_err["errors"]
        assert store2._db.execute("SELECT value FROM sync_meta WHERE key='change_price_utime'").fetchone()[0] == str(NOW - 50)

        # 2) Burst filling 60s overlap at <= old_cursor triggers retry at old_cursor + 1 & clears stale TON price on nano=0
        seen_starts: list[int] = []

        class _BurstTC:
            def get(self, path, params=None):
                p = dict(params or [])
                if path == "/messages":
                    st_u = int(p.get("start_utime") or 0)
                    seen_starts.append(st_u)
                    if st_u <= NOW - 50:
                        # 100 messages per page * 2 pages all at old_cursor - 5 (truncated inside overlap!)
                        return {"messages": [{"destination": sc_real.upper(), "created_at": NOW - 55}] * 100}
                    if p.get("opcode") == "0xfd135f7b":
                        return {"messages": [{"destination": sc_real.upper(), "created_at": NOW - 10}]}
                    return {"messages": []}
                if path == "/accountStates":
                    return {"accounts": [{"address": sc_real.upper(), "code_hash": v4_hash, "data_boc": boc_jetton_only}]}
                return {}

        st_burst = store2.sync_price_changes(_BurstTC(), reg, pages_per_opcode=1, now=lambda: ts2)
        assert not st_burst["errors"]
        assert (NOW - 50 + 1) in seen_starts  # retried past overlap!
        assert store2._db.execute("SELECT value FROM sync_meta WHERE key='change_price_utime'").fetchone()[0] == str(NOW - 10)
        row_j = store2._db.execute("SELECT price_nano, price_kind FROM listing WHERE address=?", (bytes.fromhex("a" * 64),)).fetchone()
        assert row_j == (None, "hidden")


def test_m1_floor_snapshot_collection_only_and_pruning(reg, tmp_path):
    """M1: `_record_snapshots` writes only collection-level (`model IS NULL`) rows; `prune_floor_snapshots`
    deletes legacy per-model rows and rows older than `max_age_days`."""
    coll = next(c for c in reg.collections.values() if c.gift)
    with GiftStore(tmp_path / "m1.sqlite") as store:
        cid = store._collection_id(coll.address)
        ts = float(NOW)
        with write_tx(store._db):
            m1 = store._trait_id("model", "Crown")
            raw = bytes.fromhex("a" * 64)
            store._db.execute("INSERT INTO gift VALUES (?,?,1,?,NULL,NULL)", (raw, cid, m1))
            store._db.execute(
                "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) "
                "VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                (raw, cid, "0:" + "2" * 64, 15 * 10**9, ts),
            )
            # Seed legacy per-model row and 20-day-old collection row
            store._db.execute("INSERT INTO floor_snapshot VALUES (?, ?, ?, ?, ?, 1, 1)", (cid, m1, ts - 100, 15 * 10**9, 15 * 10**9))
            store._db.execute("INSERT INTO floor_snapshot VALUES (?, NULL, ?, ?, ?, 1, 1)", (cid, ts - 20 * 86_400, 12 * 10**9, 12 * 10**9))
            store._record_snapshots(cid, ts)

        # Only 1 new row inserted (model IS NULL), total 3 before prune
        assert store._db.execute("SELECT COUNT(*) FROM floor_snapshot WHERE model IS NULL AND ts = ?", (ts,)).fetchone()[0] == 1
        assert store._db.execute("SELECT COUNT(*) FROM floor_snapshot WHERE model IS NOT NULL").fetchone()[0] == 1

        pruned = store.prune_floor_snapshots(max_age_days=14, now=lambda: ts)
        assert pruned["deleted_model_rows"] == 1 and pruned["deleted_old_rows"] == 1
        remaining = store._db.execute("SELECT model, ts FROM floor_snapshot").fetchall()
        assert remaining == [(None, ts)]


def test_h3_sqlite_wal_pragmas_user_version_migration_and_concurrent_journal_writes(tmp_path):
    """H3 / §4.2: Both stores configure WAL + busy_timeout + foreign_keys + user_version=2,
    migrate legacy v0 schemas cleanly, and survive concurrent multi-thread writes with zero SQLITE_BUSY."""
    # 1. Legacy v0 GiftStore migrates fail-safely to user_version=3:
    #    sale_contract NOT NULL & auction_end_ts NULL -> fixed_sale,
    #    sale_contract NULL & auction_end_ts NULL (unverified Teleitem!) -> auction (fail-safe!),
    #    auction_end_ts NOT NULL -> auction.
    legacy_path = tmp_path / "legacy_gifts.sqlite"
    raw_con = sqlite3.connect(legacy_path)
    raw_con.executescript(
        """
        CREATE TABLE collection(id INTEGER PRIMARY KEY, address TEXT NOT NULL UNIQUE, synced_at REAL, gifts INTEGER);
        CREATE TABLE listing(address BLOB PRIMARY KEY, collection INTEGER NOT NULL, sale_contract TEXT, price_nano INTEGER, price_kind TEXT NOT NULL, updated_at REAL NOT NULL, auction_end_ts INTEGER) WITHOUT ROWID;
        CREATE TABLE trait_sales_30d(collection INTEGER NOT NULL, trait_kind TEXT NOT NULL, trait_value TEXT NOT NULL, trait_total INTEGER NOT NULL, checked INTEGER NOT NULL, sampled INTEGER NOT NULL DEFAULT 0, transfers_30d INTEGER NOT NULL DEFAULT 0, sales_count INTEGER NOT NULL DEFAULT 0, min_nano INTEGER, median_nano INTEGER, max_nano INTEGER, last_sale_ts INTEGER, updated_at REAL NOT NULL, PRIMARY KEY (collection, trait_kind, trait_value));
        INSERT INTO listing VALUES (X'01', 1, '0:aaa', 10000000000, 'priced', 100.0, NULL);
        INSERT INTO listing VALUES (X'02', 1, NULL, 12000000000, 'priced', 100.0, 9999999999);
        INSERT INTO listing VALUES (X'03', 1, NULL, 5000000000, 'priced', 100.0, NULL);
        """
    )
    raw_con.commit()
    raw_con.close()

    with GiftStore(legacy_path) as gs:
        assert gs._db.execute("PRAGMA user_version").fetchone()[0] == GiftStore.SCHEMA_VERSION
        ts30_cols = {r[1] for r in gs._db.execute("PRAGMA table_info(trait_sales_30d)")}
        assert "recent_sales_json" in ts30_cols
        assert gs._db.execute("PRAGMA busy_timeout").fetchone()[0] >= 30_000
        assert gs._db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert str(gs._db.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        kinds = dict(gs._db.execute("SELECT address, listing_kind FROM listing").fetchall())
        assert kinds == {b"\x01": "fixed_sale", b"\x02": "auction", b"\x03": "auction"}

        # Nested write_tx SAVEPOINT rolls back inner failure while preserving outer write
        with write_tx(gs._db):
            gs._db.execute("INSERT INTO sync_meta VALUES ('outer_ok', '1')")
            try:
                with write_tx(gs._db):
                    gs._db.execute("INSERT INTO sync_meta VALUES ('inner_rolled_back', '1')")
                    raise RuntimeError("boom")
            except RuntimeError:
                pass
        assert gs._db.execute("SELECT value FROM sync_meta WHERE key='outer_ok'").fetchone() == ("1",)
        assert gs._db.execute("SELECT value FROM sync_meta WHERE key='inner_rolled_back'").fetchone() is None

    # 1b. Upgrading an existing v3 GiftStore to v4 MUST preserve verified Fragment Buy-Now fixed_sale rows!
    v3_path = tmp_path / "v3_gifts.sqlite"
    c3 = sqlite3.connect(v3_path)
    c3.executescript(
        """
        CREATE TABLE collection(id INTEGER PRIMARY KEY, address TEXT NOT NULL UNIQUE, synced_at REAL, gifts INTEGER, full_at REAL, max_lt INTEGER);
        CREATE TABLE listing(address BLOB PRIMARY KEY, collection INTEGER NOT NULL, sale_contract TEXT, price_nano INTEGER, price_kind TEXT NOT NULL, updated_at REAL NOT NULL, auction_end_ts INTEGER, listing_kind TEXT NOT NULL DEFAULT 'fixed_sale') WITHOUT ROWID;
        CREATE TABLE trait_sales_30d(collection INTEGER NOT NULL, trait_kind TEXT NOT NULL, trait_value TEXT NOT NULL, trait_total INTEGER NOT NULL, checked INTEGER NOT NULL, sampled INTEGER NOT NULL DEFAULT 0, transfers_30d INTEGER NOT NULL DEFAULT 0, sales_count INTEGER NOT NULL DEFAULT 0, min_nano INTEGER, median_nano INTEGER, p75_nano INTEGER, max_nano INTEGER, last_sale_ts INTEGER, updated_at REAL NOT NULL, PRIMARY KEY (collection, trait_kind, trait_value));
        INSERT INTO listing VALUES (X'01', 1, NULL, 15000000000, 'priced', 100.0, NULL, 'fixed_sale');
        INSERT INTO listing VALUES (X'02', 1, NULL, 8000000000, 'priced', 100.0, 9999999999, 'auction');
        PRAGMA user_version = 3;
        """
    )
    c3.commit()
    c3.close()
    with GiftStore(v3_path) as gs3:
        assert gs3._db.execute("PRAGMA user_version").fetchone()[0] == GiftStore.SCHEMA_VERSION
        ts30_cols3 = {r[1] for r in gs3._db.execute("PRAGMA table_info(trait_sales_30d)")}
        assert "recent_sales_json" in ts30_cols3
        kinds3 = dict(gs3._db.execute("SELECT address, listing_kind FROM listing").fetchall())
        assert kinds3 == {b"\x01": "fixed_sale", b"\x02": "auction"}

    # 2. Concurrent PaperJournal writers (simulating watch_shadow + MCP) never exceed starting bankroll or throw SQLITE_BUSY
    jpath = tmp_path / "concurrent_journal.sqlite"
    with PaperJournal(jpath, starting_bankroll_gram=100) as j_init:
        assert j_init._db.execute("PRAGMA user_version").fetchone()[0] == PaperJournal.SCHEMA_VERSION
        dec_cols = {r["name"] for r in j_init._db.execute("PRAGMA table_info(decisions)")}
        assert "acquired_at" in dec_cols
        assert j_init._db.execute("PRAGMA busy_timeout").fetchone()[0] >= 30_000
        assert j_init._db.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    successes: list[int] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def _worker(idx: int) -> None:
        with PaperJournal(jpath, starting_bankroll_gram=100) as jw:
            try:
                rec = jw.record_decision(
                    action="buy",
                    entry_gram=60,
                    asset_address=f"0:{idx:064x}",
                    collection="Toy Bears",
                    offer_checked=True,
                    thesis=f"Concurrent buy attempt {idx}",
                    now_ts=NOW + idx,
                )
                with lock:
                    successes.append(rec["id"])
            except ValueError:
                pass  # expected insufficient cash for the losing racer
            except Exception as exc:
                with lock:
                    errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(1, 5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    # Only ONE 60-GRAM buy can fit in a 100-GRAM bankroll (atomic BEGIN IMMEDIATE cash check!)
    assert len(successes) == 1


def test_network_toncenter_backoff_jitter_and_getgems_client_pooling():
    """§2.3: Toncenter backoff uses randomized jitter (in [0.5*base, base]); GetgemsReadClient
    reuses one internal httpx.Client across requests and retries once on transient 5xx."""
    sleeps: list[float] = []
    attempts = 0

    def _tc_handler(request):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(429)
        return httpx.Response(200, json={"ok": True})

    with ToncenterClient("test-key", transport=httpx.MockTransport(_tc_handler), sleep=sleeps.append) as tc:
        assert tc.get("/ping") == {"ok": True}
    # Expect backoff pauses on attempt 1 (base=2 -> [1.0, 2.0]) and attempt 2 (base=4 -> [2.0, 4.0])
    backoff_sleeps = [s for s in sleeps if s >= 0.9]
    assert len(backoff_sleeps) == 2
    assert 1.0 <= backoff_sleeps[0] <= 2.0
    assert 2.0 <= backoff_sleeps[1] <= 4.0

    # GetgemsReadClient reuses internal httpx.Client and retries once on HTTP 503
    gg_calls = 0

    def _gg_handler(request):
        nonlocal gg_calls
        gg_calls += 1
        if gg_calls == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"success": True, "response": {"items": []}})

    gg_sleeps: list[float] = []
    with httpx.Client(transport=httpx.MockTransport(_gg_handler)) as ext_hc:
        with GetgemsReadClient(api_key="gg-test-key", client=ext_hc, sleep=gg_sleeps.append) as gg:
            items1, err1 = gg.collection_offers("0:" + "4" * 64)
            items2, err2 = gg.collection_offers("0:" + "4" * 64)
            assert err1 is None and items1 == []
            assert err2 is None and items2 == []
            assert gg_calls == 3  # 1st failed 503 + retry OK + 2nd call OK
            assert len(gg_sleeps) == 1 and 0.15 <= gg_sleeps[0] <= 0.35

    # Internal lazy client is created once and reused across calls, then closed cleanly
    with GetgemsReadClient(api_key="gg-test-key") as gg_own:
        c1 = gg_own._client()
        c2 = gg_own._client()
        assert c1 is c2
    assert gg_own._http is None


def test_non_rare_backdrop_trap_flags_near_model_floor_entries_and_relative_auc_end(reg, tmp_path):
    """Regression (#157 Pet Snakes): ordinary backdrop with p1 > model_floor and entry p0 >= 85% of model_floor
    must be flagged `backdrop_above_model_floor=True` (while genuine < 85% model discounts and rare backdrops are not).
    Also ensures analyze_underpriced omits legacy relative auction_end_ts <= 1e9 instead of rendering 1970-01-08."""
    from mena_agent.tools.market.analyze import analyze_underpriced

    coll = next(c for c in reg.collections.values() if c.gift)
    ts = float(NOW)
    with GiftStore(tmp_path / "bg_trap.sqlite") as store:
        cid = store._collection_id(coll.address)
        with write_tx(store._db):
            store._db.execute("UPDATE collection SET synced_at=?, full_at=?, gifts=60 WHERE id=?", (ts, ts, cid))
            m_santa = store._trait_id("model", "Santa's Helper")
            m_plain = store._trait_id("model", "Plain")
            b_fand = store._trait_id("backdrop", "Fandango")
            b_grape = store._trait_id("backdrop", "Grape")
            b_onyx = store._trait_id("backdrop", "Onyx Black")
            b_blue = store._trait_id("backdrop", "Blue")
            s_star = store._trait_id("symbol", "Star")

            # Collection baseline at 5 GRAM
            for i in range(1, 12):
                raw = bytes.fromhex(f"{10+i:064x}")
                store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (raw, cid, 10 + i, m_plain, b_blue, s_star))
                store._db.execute(
                    "INSERT INTO listing VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                    (raw, cid, f"0:{100+i:064x}", (5 + (i % 3)) * 10**9, ts),
                )

            # Model "Santa's Helper" floor peer at 8.99 GRAM (distinct backdrop Blue)
            for i in range(1, 10):
                raw = bytes.fromhex(f"{30+i:064x}")
                store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (raw, cid, 30 + i, m_santa, b_blue, s_star))
                store._db.execute(
                    "INSERT INTO listing VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                    (raw, cid, f"0:{200+i:064x}", 8_990_000_000 + (i - 1) * 500_000_000, ts),
                )

            # Candidate A (#157): Santa's Helper + Fandango at 8.95 GRAM (99.6% of model floor 8.99!), next Fandango peer 22.33 GRAM
            cand_a = bytes.fromhex("a1" * 32)
            store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (cand_a, cid, 107715, m_santa, b_fand, s_star))
            store._db.execute(
                "INSERT INTO listing VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                (cand_a, cid, "0:" + "a2" * 32, 8_950_000_000, ts),
            )
            for j in range(1, 10):
                raw = bytes.fromhex(f"{50+j:064x}")
                store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (raw, cid, 50 + j, m_plain, b_fand, s_star))
                store._db.execute(
                    "INSERT INTO listing VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                    (raw, cid, f"0:{300+j:064x}", 22_330_000_000 + (j - 1) * 1_000_000_000, ts),
                )

            # Candidate B: Santa's Helper + Grape at 6.00 GRAM (< 85% of model floor 8.99!) -> genuinely cheap, NOT trapped
            cand_b = bytes.fromhex("b1" * 32)
            store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (cand_b, cid, 107716, m_santa, b_grape, s_star))
            store._db.execute(
                "INSERT INTO listing VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                (cand_b, cid, "0:" + "b2" * 32, 6_000_000_000, ts),
            )
            for j in range(1, 10):
                raw = bytes.fromhex(f"{70+j:064x}")
                store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (raw, cid, 70 + j, m_plain, b_grape, s_star))
                store._db.execute(
                    "INSERT INTO listing VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                    (raw, cid, f"0:{400+j:064x}", 20_000_000_000 + (j - 1) * 1_000_000_000, ts),
                )

            # Candidate C: Santa's Helper + Onyx Black (rare backdrop) at 8.95 GRAM -> NOT trapped
            cand_c = bytes.fromhex("c1" * 32)
            store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (cand_c, cid, 107717, m_santa, b_onyx, s_star))
            store._db.execute(
                "INSERT INTO listing VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                (cand_c, cid, "0:" + "c2" * 32, 8_950_000_000, ts),
            )
            for j in range(1, 10):
                raw = bytes.fromhex(f"{90+j:064x}")
                store._db.execute("INSERT INTO gift VALUES (?,?,?,?,?,?)", (raw, cid, 90 + j, m_plain, b_onyx, s_star))
                store._db.execute(
                    "INSERT INTO listing VALUES (?,?,?,?, 'priced', ?, NULL, 'fixed_sale')",
                    (raw, cid, f"0:{500+j:064x}", 25_000_000_000 + (j - 1) * 1_000_000_000, ts),
                )

            store._db.execute("INSERT INTO listing_sync VALUES (?,?,?,?,?,?,?)", (cid, ts, ts, 60, 50, 50, 5 * 10**9))

        scan = store.scan_underpriced(
            deal_kind="sale", driver="backdrop", max_price_nano=50 * 10**9, min_peers=5, now=lambda: ts,
        )
        by_nft = {it["nft"]: it for it in scan["items"]}
        nft_a = "0:" + cand_a.hex()
        nft_b = "0:" + cand_b.hex()
        nft_c = "0:" + cand_c.hex()
        assert nft_a in by_nft and by_nft[nft_a]["driver"].get("backdrop_above_model_floor") is True
        assert nft_b in by_nft and not by_nft[nft_b]["driver"].get("backdrop_above_model_floor")
        assert nft_c in by_nft and not by_nft[nft_c]["driver"].get("backdrop_above_model_floor")

        # Also verify analyze_underpriced ignores legacy relative auction_end_ts <= 1e9 (never emits 1970-01-08)
        fake_scan = dict(scan, items=[dict(by_nft[nft_a], listing_kind="auction", auction_end_ts=604800)])
        out_u = analyze_underpriced(fake_scan, reg, now_ts=NOW)
        assert "auction_end_time" not in out_u["items"][0]
        assert "auction_ends_in_hours" not in out_u["items"][0]

