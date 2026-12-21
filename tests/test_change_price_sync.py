"""Pure unit tests for live Getgems v3r3/v4r1 `change_price` sync (`0x6c6c2080` + `0xfd135f7b`).
Zero live network calls.
"""

from __future__ import annotations

import base64

import pytest
from pytoniq_core import Address, begin_cell

from mena_agent.registry import load as load_registry
from mena_agent.tools.gifts.store import GiftStore

NOW = 1_797_860_000
MP = "0:584ee61b2dff0837116d0fcb5078d93964bcbe9c05fd6a141b1bfca5d6a43e18"
OWNER = "0:" + "1" * 64
FEE = "0:408da3b28b6c065a593e10391269baaa9c5f8caebc0c69d9f0aabbab2a99256b"


@pytest.fixture(scope="module")
def reg():
    return load_registry()


def _make_v3r3_boc(*, nft: str, full_price: int, complete: bool = False, created_at: int = NOW - 3600) -> str:
    fees = (
        begin_cell()
        .store_address(Address(FEE))
        .store_coins(full_price * 5 // 100)
        .store_address(Address(FEE))
        .store_coins(0)
        .end_cell()
    )
    root = (
        begin_cell()
        .store_uint(1 if complete else 0, 1)
        .store_uint(created_at, 32)
        .store_address(Address(MP))
        .store_address(Address(nft))
        .store_address(Address(OWNER))
        .store_coins(full_price)
        .store_ref(fees)
        .end_cell()
    )
    return base64.b64encode(root.to_boc()).decode()


def _make_v4r1_boc(*, nft: str, full_price: int, complete: bool = False, created_at: int = NOW - 3600) -> str:
    static = (
        begin_cell()
        .store_address(Address(FEE))
        .store_address(Address(FEE))
        .store_uint(5000, 17)
        .store_uint(0, 17)
        .store_address(Address(nft))
        .store_uint(created_at, 32)
        .end_cell()
    )
    root = (
        begin_cell()
        .store_uint(1 if complete else 0, 1)
        .store_address(Address(MP))
        .store_address(Address(OWNER))
        .store_coins(full_price)
        .store_uint(0, 32)
        .store_uint(0, 64)
        .store_ref(static)
        .store_uint(0, 1)
        .end_cell()
    )
    return base64.b64encode(root.to_boc()).decode()


def test_sync_price_changes_updates_v3r3_and_v4r1_and_persists_cursor(reg, tmp_path):
    coll = next(c for c in reg.collections.values() if c.gift)
    nft_v3 = "0:" + "a" * 64
    nft_v4 = "0:" + "b" * 64
    nft_done = "0:" + "c" * 64
    sc_v3 = "0:" + "2" * 64
    sc_v4 = "0:" + "3" * 64
    sc_done = "0:" + "4" * 64
    v3_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "v3r3")
    v4_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "v4r1")

    boc_v3 = _make_v3r3_boc(nft=nft_v3, full_price=11_000_000_000)  # dropped 25 -> 11
    boc_v4 = _make_v4r1_boc(nft=nft_v4, full_price=12_000_000_000)  # dropped 35 -> 12
    boc_done = _make_v4r1_boc(nft=nft_done, full_price=10_000_000_000, complete=True)  # sold/cancelled

    seen_start_utimes: list[int | None] = []

    class _FakeTC:
        def get(self, path: str, params=None):
            p = dict(params or [])
            if path == "/messages":
                seen_start_utimes.append(p.get("start_utime"))
                if p.get("opcode") == "0x6c6c2080":
                    return {"messages": [{"destination": sc_v3.upper(), "created_at": NOW - 10}]}
                if p.get("opcode") == "0xfd135f7b":
                    return {"messages": [
                        {"destination": sc_v4.upper(), "created_at": NOW - 5},
                        {"destination": sc_done.upper(), "created_at": NOW - 3},
                    ]}
                return {"messages": []}
            if path == "/accountStates":
                return {
                    "accounts": [
                        {"address": sc_v3.upper(), "code_hash": v3_hash, "data_boc": boc_v3},
                        {"address": sc_v4.upper(), "code_hash": v4_hash, "data_boc": boc_v4},
                        {"address": sc_done.upper(), "code_hash": v4_hash, "data_boc": boc_done},
                    ]
                }
            return {}

    store = GiftStore(tmp_path / "gifts.sqlite")
    try:
        cid = store._collection_id(coll.address)
        ts = float(NOW)
        with store._db:
            store._db.execute("UPDATE collection SET synced_at=?, full_at=?, gifts=3 WHERE id=?", (ts, ts, cid))
            store._db.execute("INSERT INTO listing_sync(collection, full_at, quick_at, on_sale_count, priced_count, floor_nano) VALUES (?,?,?,3,3,?)", (cid, ts, ts, 25_000_000_000))
            for idx, (hx, sc, old_p) in enumerate([("a" * 64, sc_v3, 25_000_000_000), ("b" * 64, sc_v4, 35_000_000_000), ("c" * 64, sc_done, 20_000_000_000)]):
                b = bytes.fromhex(hx)
                store._db.execute("INSERT INTO gift(address, collection, number) VALUES (?,?,?)", (b, cid, 100 + idx))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?,?,?,?,'priced',?,NULL)", (b, cid, sc, old_p, ts - 1000))

        stats = store.sync_price_changes(_FakeTC(), reg, now=lambda: ts)
        assert stats["gifts_matched"] == 3
        assert stats["updated"] == 2
        assert stats["dropped"] == 2
        assert stats["removed"] == 1
        assert stats["collections_touched"] == 1

        # Verify updated prices and recomputed collection floor (11 GRAM!)
        p_v3 = store._db.execute("SELECT price_nano FROM listing WHERE address=?", (bytes.fromhex("a" * 64),)).fetchone()[0]
        p_v4 = store._db.execute("SELECT price_nano FROM listing WHERE address=?", (bytes.fromhex("b" * 64),)).fetchone()[0]
        p_done = store._db.execute("SELECT price_nano FROM listing WHERE address=?", (bytes.fromhex("c" * 64),)).fetchone()
        fl = store._db.execute("SELECT floor_nano, on_sale_count FROM listing_sync WHERE collection=?", (cid,)).fetchone()
        assert p_v3 == 11_000_000_000
        assert p_v4 == 12_000_000_000
        assert p_done is None
        assert fl == (11_000_000_000, 2)

        # Second pass MUST use persisted cursor (newest_utime - 60s overlap)!
        seen_start_utimes.clear()
        store.sync_price_changes(_FakeTC(), reg, now=lambda: ts + 60)
        assert seen_start_utimes and all(u == NOW - 3 - 60 for u in seen_start_utimes)
    finally:
        store.close()
