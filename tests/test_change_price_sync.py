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
        assert len(stats["dropped_items"]) == 2
        assert {d["nft"]: (d["old_nano"], d["new_nano"]) for d in stats["dropped_items"]} == {
            nft_v3: (25_000_000_000, 11_000_000_000),
            nft_v4: (35_000_000_000, 12_000_000_000),
        }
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


def test_price_drop_rechecks_recent_skipped_and_bypasses_stale_age_with_anti_yoyo(reg, tmp_path):
    """PR #47:
    1. recent_skipped re-checks on >=10% price drop (while keeping <10%, intrinsic criticals,
       and same-contract critical skips blocked; allowing different clean contract after drop).
    2. Old (>14d) v3r3 contracts with a verified >=10% price drop bypass the static created_at
       age cap for price_drop_fresh_days=3 while live price stays dropped, with anti-yo-yo
       lowest_nano protection preventing raise->re-drop timer resets.
    3. Telegram snipe cards and dispatcher prompts clearly surface the price drop & prior skip."""
    from html.parser import HTMLParser

    from mena_agent.journal import PaperJournal
    from mena_agent.monitor import MonitorConfig, format_telegram_messages, run_watch_cycle
    from mena_agent.monitor.dispatcher import build_focused_prompt
    from mena_agent.monitor.watcher import _has_fresh_price_drop, _record_price_drop, _verify_live_sale_candidates
    from mena_agent.ton.address import to_friendly

    class _Bal(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.stack: list[str] = []
            self.errs: list[str] = []

        def handle_starttag(self, tag, attrs):
            self.stack.append(tag.lower())

        def handle_endtag(self, tag):
            if not self.stack or self.stack[-1] != tag.lower():
                self.errs.append(tag)
            else:
                self.stack.pop()

    coll = next(c for c in reg.collections.values() if c.gift)
    v3_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "v3r3")

    nft_skip_ok = "0:" + "11" * 32
    sc_skip_ok = "0:" + "12" * 32
    nft_crit_same = "0:" + "21" * 32
    sc_crit_same = "0:" + "22" * 32
    nft_sbt_bad = "0:" + "31" * 32
    sc_sbt_new = "0:" + "32" * 32
    nft_crit_relist = "0:" + "41" * 32
    sc_crit_old = "0:" + "42" * 32
    sc_crit_new = "0:" + "43" * 32
    nft_old_drop = "0:" + "51" * 32
    sc_old_drop = "0:" + "52" * 32

    gg_fee = next(a for a, f in reg.fee_wallets.items() if f.marketplace == "Getgems" and f.confirmed)

    def _v3_boc_age(nft_a: str, price_g: int, age_days: int) -> str:
        fees = (
            begin_cell()
            .store_address(Address(gg_fee))
            .store_coins(price_g * 5 * 10**7)
            .store_address(Address(FEE))
            .store_coins(0)
            .end_cell()
        )
        root = (
            begin_cell()
            .store_uint(0, 1)
            .store_uint(NOW - age_days * 86400, 32)
            .store_address(Address(MP))
            .store_address(Address(nft_a))
            .store_address(Address(OWNER))
            .store_coins(price_g * 10**9)
            .store_ref(fees)
            .end_cell()
        )
        return base64.b64encode(root.to_boc()).decode()

    # 1. Unit test _price_dropped_enough boundaries, exact-contract matching, & anti-yo-yo price-drop tracking
    from mena_agent.monitor.watcher import _price_dropped_enough

    assert _price_dropped_enough(20 * 10**9, 20 * 10**9, drop_pct=0.0) is False
    assert _price_dropped_enough(20 * 10**9, 20 * 10**9, drop_pct=0.001) is False
    assert _price_dropped_enough(21 * 10**9, 20 * 10**9, drop_pct=-5.0) is False
    assert _price_dropped_enough(10 * 10**9, 20 * 10**9, drop_pct=100.0) is False
    assert _price_dropped_enough(10 * 10**9, 20 * 10**9, drop_pct=float("nan")) is False
    assert _price_dropped_enough(10 * 10**9, 20 * 10**9, drop_pct=float("inf")) is False
    assert _price_dropped_enough(19_999_000_000, 20_000_000_000, drop_pct=0.001) is True

    # Fragment Buy-Now (contract=None) MUST NOT wildcard-match an external v3r3 contract!
    frag_drops = {nft_old_drop: {"ts": NOW, "contract": None, "old_nano": 20 * 10**9, "new_nano": 15 * 10**9}}
    assert _has_fresh_price_drop(frag_drops, nft_old_drop, contract=sc_old_drop, live_price_nano=15 * 10**9, ts=NOW + 60, fresh_days=3) is None
    assert _has_fresh_price_drop(frag_drops, nft_old_drop, contract=None, live_price_nano=15 * 10**9, ts=NOW + 60, fresh_days=3) is not None

    drops: dict = {}
    assert _record_price_drop(drops, nft_old_drop, contract=sc_old_drop, old_nano=20 * 10**9, new_nano=19 * 10**9, ts=NOW, drop_pct=10.0) is False
    assert _record_price_drop(drops, nft_old_drop, contract=sc_old_drop, old_nano=20 * 10**9, new_nano=15 * 10**9, ts=NOW, drop_pct=10.0) is True
    assert drops[nft_old_drop]["ts"] == NOW and drops[nft_old_drop]["lowest_nano"] == 15 * 10**9
    # Seller raises price to 22 then drops back to 15 two days later -> MUST NOT extend freshness ts!
    assert _record_price_drop(drops, nft_old_drop, contract=sc_old_drop, old_nano=22 * 10**9, new_nano=15 * 10**9, ts=NOW + 2 * 86400, drop_pct=10.0) is False
    assert drops[nft_old_drop]["ts"] == NOW
    # After 4 days (> fresh_days=3), freshness window expires!
    assert _has_fresh_price_drop(drops, nft_old_drop, contract=sc_old_drop, live_price_nano=15 * 10**9, ts=NOW + 4 * 86400, fresh_days=3) is None
    # True further >=10% cut below lowest_nano (15 -> 13 GRAM) DOES refresh ts & lowest_nano!
    assert _record_price_drop(drops, nft_old_drop, contract=sc_old_drop, old_nano=15 * 10**9, new_nano=13 * 10**9, ts=NOW + 4 * 86400, drop_pct=10.0) is True
    assert drops[nft_old_drop]["ts"] == NOW + 4 * 86400 and drops[nft_old_drop]["lowest_nano"] == 13 * 10**9
    # If live on-chain price jumped back up > +5% above dropped price, bypass is revoked!
    assert _has_fresh_price_drop(drops, nft_old_drop, contract=sc_old_drop, live_price_nano=15 * 10**9, ts=NOW + 4 * 86400 + 60, fresh_days=3) is None

    # 2. End-to-end watch cycles covering recent_skipped & 25d-old stale_snipes -> price drop re-alert!
    store = GiftStore(tmp_path / "pr47_gifts.sqlite")
    ts = float(NOW)
    try:
        cid = store._collection_id(coll.address)
        m_a = store._trait_id("model", "ModelSkipOk")
        m_b = store._trait_id("model", "ModelCritSame")
        m_c = store._trait_id("model", "ModelSbt")
        m_d = store._trait_id("model", "ModelCritRelist")
        m_e = store._trait_id("model", "ModelOldDrop")
        m_base = store._trait_id("model", "Base")

        def _seed_model(mid: int, base_hex: int, cand_nft: str, cand_sc: str, cand_p: int):
            cb = bytes.fromhex(cand_nft.split(":")[1])
            store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?,?,?,?)", (cb, cid, base_hex % 1000, mid))
            store._db.execute(
                "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, listing_kind) "
                "VALUES (?,?,?,?,'priced',?,'fixed_sale')",
                (cb, cid, cand_sc, cand_p * 10**9, ts),
            )
            for i in range(10):
                pb = bytes.fromhex(f"{base_hex + i + 1:064x}")
                store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?,?,?,?)", (pb, cid, 100 + i, mid))
                store._db.execute(
                    "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, listing_kind) "
                    "VALUES (?,?,?,?,'priced',?,'fixed_sale')",
                    (pb, cid, f"0:{base_hex + 0x500 + i:064x}", (42 + i) * 10**9, ts),
                )

        with store._db:
            store._db.execute("UPDATE collection SET synced_at=?, full_at=?, gifts=60 WHERE id=?", (ts, ts, cid))
            store._db.execute("INSERT INTO listing_sync(collection, full_at, quick_at, on_sale_count, priced_count, floor_nano) VALUES (?,?,?,60,60,?)", (cid, ts, ts, 10 * 10**9))
            for i in range(5):
                bb = bytes.fromhex(f"{0x9000 + i:064x}")
                store._db.execute("INSERT INTO gift(address, collection, number, model) VALUES (?,?,?,?)", (bb, cid, 1 + i, m_base))
                store._db.execute("INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, listing_kind) VALUES (?,?,?,?,'priced',?,'fixed_sale')", (bb, cid, f"0:{0x9500 + i:064x}", (10 + i) * 10**9, ts))
            # Start with nft_skip_ok at 19 (only -5% vs skip 20 -> stays ignored!),
            # nft_crit_same at 14 (-30% vs skip 20, same critical contract -> stays ignored!),
            # nft_sbt_bad at 14 (-30% vs skip 20, intrinsic SBT on new contract -> stays ignored!),
            # nft_crit_relist at 14 (-30% vs skip 20, NEW clean contract -> allowed!),
            # nft_old_drop at 20 (25d old v3r3 -> rejected into stale_snipes in Cycle 1!)
            _seed_model(m_a, 0xa100, nft_skip_ok, sc_skip_ok, 19)
            _seed_model(m_b, 0xa200, nft_crit_same, sc_crit_same, 14)
            _seed_model(m_c, 0xa300, nft_sbt_bad, sc_sbt_new, 14)
            _seed_model(m_d, 0xa400, nft_crit_relist, sc_crit_new, 14)
            _seed_model(m_e, 0xa500, nft_old_drop, sc_old_drop, 20)
        store.save_collection_liquidity(coll.address, {"sales_per_day": 50.0, "transfers_per_day": 200.0, "confirmed_sales": 10, "liquidity_tier": "high", "recent_sale_median_nano": 35 * 10**9, "recent_sale_max_nano": 60 * 10**9}, now=lambda: ts)

        live_prices = {
            sc_skip_ok: (nft_skip_ok, 19, 2),
            sc_crit_same: (nft_crit_same, 14, 2),
            sc_sbt_new: (nft_sbt_bad, 14, 2),
            sc_crit_new: (nft_crit_relist, 14, 2),
            sc_old_drop: (nft_old_drop, 20, 25),  # 25 days old!
        }

        class _FakeWatchTC:
            def get(self, path: str, params=None):
                if path == "/accountStates":
                    accs = []
                    for sc, (nf, pg, ad) in live_prices.items():
                        accs.append({"address": sc.upper(), "status": "active", "code_hash": v3_hash, "data_boc": _v3_boc_age(nf, pg, ad)})
                    return {"accounts": accs}
                if path == "/nft/items":
                    return {"nft_items": [
                        {"address": nf.upper(), "owner_address": sc.upper(), "real_owner": OWNER.upper(), "on_sale": True, "sale_contract_address": sc.upper()}
                        for sc, (nf, _, _) in live_prices.items()
                    ]}
                return {}

        with PaperJournal(tmp_path / "pr47_j.sqlite", starting_bankroll_gram=500) as j:
            d_sk_ok = j.record_decision(action="skip", entry_gram=20, asset_address=to_friendly(nft_skip_ok), contract_address=to_friendly(sc_skip_ok), collection=coll.name, thesis="Skipped at 20 GRAM — waiting for deeper drop", now_ts=NOW - 1800)
            j.record_decision(action="skip", entry_gram=20, asset_address=to_friendly(nft_crit_same), contract_address=to_friendly(sc_crit_same), collection=coll.name, signals=["nft_auction_locked"], thesis="Critical honeypot contract skip", now_ts=NOW - 1800)
            j.record_decision(action="skip", entry_gram=20, asset_address=to_friendly(nft_sbt_bad), contract_address=to_friendly("0:" + "33" * 32), collection=coll.name, signals=["nft_is_sbt"], thesis="Intrinsic SBT skip", now_ts=NOW - 1800)
            j.record_decision(action="skip", entry_gram=20, asset_address=to_friendly(nft_crit_relist), contract_address=to_friendly(sc_crit_old), collection=coll.name, signals=["nft_not_in_sale_contract"], thesis="Old phantom contract skip", now_ts=NOW - 1800)

            state_file = tmp_path / "pr47_state.json"
            cfg = MonitorConfig(scan_market=True, refresh_stale=False, verify_live_snipes=True, max_listing_age_days=14, min_sale_score=30.0)

            # Cycle 1: ONLY nft_crit_relist passes (new clean contract, -30%); nft_skip_ok (-5%),
            # nft_crit_same, nft_sbt_bad are ignored; nft_old_drop (25d old) is rejected into stale_snipes!
            r1 = run_watch_cycle(client=_FakeWatchTC(), journal=j, store=store, registry=reg, config=cfg, state_path=state_file, now=lambda: ts)
            snipes1 = [ev for ev in r1["events"] if ev.kind == "NEW_SNIPE_SALE"]
            assert [ev.nft for ev in snipes1] == [to_friendly(nft_crit_relist)]

            # Cycle 2 (5m later): nft_skip_ok drops 19 -> 16 (-20% vs skip 20!), AND 25d-old nft_old_drop drops 20 -> 15 (-25%)!
            with store._db:
                store._db.execute("UPDATE listing SET price_nano = ? WHERE address = ?", (16 * 10**9, bytes.fromhex("11" * 32)))
                store._db.execute("UPDATE listing SET price_nano = ? WHERE address = ?", (15 * 10**9, bytes.fromhex("51" * 32)))
            live_prices[sc_skip_ok] = (nft_skip_ok, 16, 2)
            live_prices[sc_old_drop] = (nft_old_drop, 15, 25)

            r2 = run_watch_cycle(client=_FakeWatchTC(), journal=j, store=store, registry=reg, config=cfg, state_path=state_file, now=lambda: ts + 300)
            snipes2 = {ev.nft: ev for ev in r2["events"] if ev.kind == "NEW_SNIPE_SALE"}
            assert set(snipes2) == {to_friendly(nft_skip_ok), to_friendly(nft_old_drop)}

            ev_sk = snipes2[to_friendly(nft_skip_ok)]
            assert ev_sk.data["price_drop_from_gram"] == "20" and ev_sk.data["price_drop_pct"] == 20.0
            assert ev_sk.data["recheck_after_skip_id"] == d_sk_ok["id"]

            ev_old = snipes2[to_friendly(nft_old_drop)]
            assert ev_old.data["listing_age_days"] == 25
            assert ev_old.data["price_drop_from_gram"] == "20" and ev_old.data["price_drop_pct"] == 25.0

            # Telegram snipe HTML & dispatcher prompt surface the price drop cleanly!
            tg = format_telegram_messages({"as_of": "2027-01-02T19:00:00Z", "events": list(snipes2.values())})
            assert tg and "было 20" in tg[0]
            for ch in tg:
                p = _Bal()
                p.feed(ch)
                assert not p.errs and not p.stack
            pr = build_focused_prompt("snipes", (ev_sk, ev_old))
            assert f"после skip #{d_sk_ok['id']}" in pr and "снижение с 20 GRAM" in pr

            # Sanity: _verify_live_sale_candidates rejects 25d-old contract again once 3d drop window expires!
            stale_out: dict = {}
            old_cand = [{"nft": nft_old_drop, "contract": sc_old_drop, "price_nano": 20 * 10**9}]
            # Even if live price already dropped to 15 while DB still says 20, stale_snipes keeps max(20, 15)=20
            # so the next cycle when DB syncs 20->15 WILL reset stale_snipes instead of swallowing the drop!
            assert _verify_live_sale_candidates(
                _FakeWatchTC(), old_cand, reg,
                ts=NOW + 4 * 86400, max_age_days=14, stale_snipes=stale_out, errors=[],
                recent_price_drops={nft_old_drop: {"ts": NOW + 300, "contract": sc_old_drop, "old_nano": 20 * 10**9, "new_nano": 15 * 10**9}},
                price_drop_fresh_days=3,
            ) == []
            assert stale_out[nft_old_drop]["price_nano"] == 20 * 10**9

            # 3. Older intrinsic-critical skip shadowed by a newer price-only skip MUST stay blocked!
            j.record_decision(action="skip", entry_gram=20, asset_address=to_friendly(nft_sbt_bad), contract_address=to_friendly(sc_sbt_new), collection=coll.name, signals=[], thesis="Newer price-only skip without re-running sbt check", now_ts=NOW - 1000)
            rep_shadow = j.portfolio_report()
            sk_sbt = next(x for x in rep_shadow["recent_skipped"] if x["asset_address"] == nft_sbt_bad)
            assert sk_sbt.get("has_intrinsic_critical") is True and sk_sbt.get("has_critical") is True

            # 4. Live price propagation & post-verify re-check:
            #    (a) DB 18 (-10% vs skip 20), but live price ticked up +4% to 18.72 (-6.4% < 10%) -> MUST NOT alert!
            #    (b) DB 18, live price dropped further to 14 -> alerts live price "14" (-30.0%) and stores 14 in alerted!
            nft_drift_up = "0:" + "61" * 32
            sc_drift_up = "0:" + "62" * 32
            nft_drift_dn = "0:" + "71" * 32
            sc_drift_dn = "0:" + "72" * 32
            m_f = store._trait_id("model", "ModelDriftUp")
            m_g = store._trait_id("model", "ModelDriftDn")
            with store._db:
                _seed_model(m_f, 0xa600, nft_drift_up, sc_drift_up, 18)
                _seed_model(m_g, 0xa700, nft_drift_dn, sc_drift_dn, 18)
            j.record_decision(action="skip", entry_gram=20, asset_address=to_friendly(nft_drift_up), contract_address=to_friendly(sc_drift_up), collection=coll.name, thesis="Skipped at 20 before +4% live drift", now_ts=NOW - 900)
            j.record_decision(action="skip", entry_gram=20, asset_address=to_friendly(nft_drift_dn), contract_address=to_friendly(sc_drift_dn), collection=coll.name, thesis="Skipped at 20 before deeper live drop", now_ts=NOW - 900)
            live_prices[sc_drift_up] = (nft_drift_up, 19, 2)  # +5% -> live 19 is only -5% vs skip 20!
            live_prices[sc_drift_dn] = (nft_drift_dn, 14, 2)  # live dropped further to 14!
            r3 = run_watch_cycle(client=_FakeWatchTC(), journal=j, store=store, registry=reg, config=cfg, state_path=state_file, now=lambda: ts + 600)
            snipes3 = {ev.nft: ev for ev in r3["events"] if ev.kind == "NEW_SNIPE_SALE"}
            assert to_friendly(nft_drift_up) not in snipes3
            assert to_friendly(nft_drift_dn) in snipes3
            ev_dn = snipes3[to_friendly(nft_drift_dn)]
            assert ev_dn.data["price_gram"] == "14" and ev_dn.data["price_drop_pct"] == 30.0
            st_saved = __import__("json").loads(state_file.read_text(encoding="utf-8"))
            assert st_saved["alerted_snipes"][nft_drift_dn]["price_nano"] == 14 * 10**9

            # 5. sync_price_changes: auction -> fixed_sale replacement MUST NOT emit false fixed-sale dropped_items!
            nft_auc_rep = "0:" + "81" * 32
            sc_auc_rep = "0:" + "82" * 32
            with store._db:
                b_ar = bytes.fromhex("81" * 32)
                store._db.execute("INSERT INTO gift(address, collection, number) VALUES (?,?,?)", (b_ar, cid, 888))
                store._db.execute(
                    "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) "
                    "VALUES (?,?,?,?,'priced',?,?, 'auction')",
                    (b_ar, cid, None, 40 * 10**9, ts, NOW + 7200),
                )
            boc_ar = _v3_boc_age(nft_auc_rep, 25, 20)

            class _AucToFixedTC:
                def get(self, path: str, params=None):
                    p = dict(params or [])
                    if path == "/messages" and p.get("opcode") == "0x6c6c2080":
                        return {"messages": [{"destination": sc_auc_rep.upper(), "created_at": NOW + 700}]}
                    if path == "/accountStates":
                        return {"accounts": [{"address": sc_auc_rep.upper(), "code_hash": v3_hash, "data_boc": boc_ar}]}
                    if path == "/nft/items":
                        return {"nft_items": [{"address": nft_auc_rep.upper(), "owner_address": sc_auc_rep.upper(), "real_owner": OWNER.upper(), "on_sale": True, "sale_contract_address": sc_auc_rep.upper()}]}
                    return {}

            sp_stats = store.sync_price_changes(_AucToFixedTC(), reg, now=lambda: ts + 700)
            assert sp_stats["updated"] == 1 and sp_stats["dropped"] == 0 and sp_stats["dropped_items"] == []

            # 6. update_listings empty early return includes dropped_items=[] consistently!
            class _EmptyUpdTC:
                def get(self, path: str, params=None):
                    return {"nft_items": []}

            upd_empty = store.update_listings(_EmptyUpdTC(), coll.address, reg, now=lambda: ts + 750)
            assert upd_empty is not None and upd_empty["dropped_items"] == []

            # 7. Anti-yo-yo against stale_snipes: a 25 -> 20 bounce in auto_refresh while stale_snipes holds 20
            #    MUST NOT record a fresh recent_price_drops entry!
            from unittest.mock import patch

            nft_yoyo = "0:" + "91" * 32
            st_yoyo_path = tmp_path / "yoyo_state.json"
            st_yoyo_path.write_text(__import__("json").dumps({
                "stale_snipes": {nft_yoyo: {"ts": NOW, "price_nano": 20 * 10**9}},
                "recent_price_drops": {},
            }), encoding="utf-8")
            with patch.object(
                store, "refresh_stale_listings",
                return_value={"stale_before": 0, "updated": 0, "failed": 0, "elapsed_s": 0.1,
                              "dropped_items": [{"nft": nft_yoyo, "contract": "0:" + "92" * 32, "old_nano": 25 * 10**9, "new_nano": 20 * 10**9, "ts": NOW + 6 * 86400}]},
            ):
                run_watch_cycle(
                    client=_FakeWatchTC(), journal=j, store=store, registry=reg,
                    config=MonitorConfig(scan_market=True, refresh_stale=True, verify_live_snipes=False),
                    state_path=st_yoyo_path, now=lambda: float(NOW + 6 * 86400),
                )
            yoyo_after = __import__("json").loads(st_yoyo_path.read_text(encoding="utf-8"))
            assert nft_yoyo not in (yoyo_after.get("recent_price_drops") or {})
    finally:
        store.close()
