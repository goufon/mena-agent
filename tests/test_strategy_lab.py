"""Unit tests for ADR-0091 Multi-Strategy A/B Lab: strategy tagging, ROI/day comparison,
two-phase `watch_auction` (zero cash lock + anti-snipe entry window), Time-Stop alerts, and `/stats`.
Zero live network calls.
"""

from __future__ import annotations

import base64

import pytest
from pytoniq_core import Address, begin_cell

from mena_agent.journal import PaperJournal, infer_strategy
from mena_agent.monitor import MonitorConfig, format_telegram_messages, handle_bot_command, run_watch_cycle
from mena_agent.registry import load as load_registry

NOW = 1_797_900_000
BENEFICIARY = "0:" + "1" * 64
BIDDER = "0:" + "2" * 64
ROYALTY = "0:408da3b28b6c065a593e10391269baaa9c5f8caebc0c69d9f0aabbab2a99256b"


@pytest.fixture(scope="module")
def reg():
    return load_registry()


def _make_fragment_auction_boc(
    *,
    last_bid_nano: int = 10 * 10**9,
    min_bid_nano: int = 11 * 10**9,
    max_bid_nano: int = 50 * 10**9,
    end_time: int = NOW + 3900,  # 65 min left!
    min_extend_time: int = 3600,
) -> str:
    last_bid_cell = (
        begin_cell()
        .store_address(Address(BIDDER))
        .store_coins(last_bid_nano)
        .store_uint(NOW - 300, 32)
        .end_cell()
    )
    astate = (
        begin_cell()
        .store_maybe_ref(last_bid_cell)
        .store_coins(min_bid_nano)
        .store_uint(end_time, 32)
        .end_cell()
    )
    acfg = (
        begin_cell()
        .store_address(Address(BENEFICIARY))
        .store_coins(10 * 10**9)
        .store_coins(max_bid_nano)
        .store_uint(5, 8)
        .store_uint(min_extend_time, 32)
        .store_uint(7 * 86400, 32)
        .end_cell()
    )
    auction = begin_cell().store_ref(astate).store_ref(acfg).end_cell()
    content = begin_cell().store_uint(0, 8).end_cell()
    roy = begin_cell().store_uint(5, 16).store_uint(100, 16).store_address(Address(ROYALTY)).end_cell()
    st = (
        begin_cell()
        .store_address(Address(BENEFICIARY))
        .store_ref(content)
        .store_maybe_ref(auction)
        .store_ref(roy)
        .end_cell()
    )
    cfg = begin_cell().store_uint(1, 256).store_address(Address(BENEFICIARY)).end_cell()
    root = begin_cell().store_ref(cfg).store_maybe_ref(st).end_cell()
    return base64.b64encode(root.to_boc()).decode()


def test_strategy_inference_and_ab_roi_per_day_comparison(reg, tmp_path):
    assert infer_strategy("collection_bid") == "instant_sell"
    assert infer_strategy("watch_auction") == "auction_late"
    assert infer_strategy("swap") == "p2p_arb"
    assert infer_strategy("buy", thesis="Witch Hats #979 palindrome") == "rare_hold"
    assert infer_strategy("buy", thesis="Cheap floor snipe +18%", entry_nano=10 * 10**9, target_exit_nano=12 * 10**9) == "fast_flip"

    with PaperJournal(tmp_path / "j.sqlite", starting_bankroll_gram=100) as j:
        # 1. fast_flip: +15% net in 2 days -> +7.5%/day
        d_fast = j.record_decision(
            action="buy", strategy="fast_flip", asset_address="0:" + "a" * 64, collection="Pet Snakes",
            marketplace="Getgems", entry_gram=10, target_exit_gram=12, offer_checked=True,
            thesis="Fast flip below floor", now_ts=NOW - 2 * 86400,
        )
        j.close_position(d_fast["id"], outcome="sold", exit_gram=12, actual_fee_gram=0.5, now_ts=NOW)

        # 2. rare_hold: +50% net in 15 days -> +3.33%/day
        d_rare = j.record_decision(
            action="buy", strategy="rare_hold", asset_address="0:" + "b" * 64, collection="Money Pots",
            marketplace="Fragment", entry_gram=20, target_exit_gram=32, offer_checked=True,
            thesis="Black backdrop rare hold", now_ts=NOW - 15 * 86400,
        )
        j.close_position(d_rare["id"], outcome="sold", exit_gram=31, actual_fee_gram=1, now_ts=NOW)

        # 3. watch_auction MUST NOT reserve cash!
        cash_before = j.portfolio_report(now_ts=NOW)["available_cash_gram"]
        d_watch = j.record_decision(
            action="watch_auction", strategy="auction_late", asset_address="0:" + "c" * 64,
            collection="Joyful Bundles", marketplace="Fragment", entry_gram=25, target_exit_gram=30,
            offer_checked=True, thesis="Watchlist Fragment auction", now_ts=NOW - 3600,
        )
        assert d_watch["action"] == "watch_auction" and d_watch["strategy"] == "auction_late"
        assert j.portfolio_report(now_ts=NOW)["available_cash_gram"] == cash_before

        # 4. Stale fast_flip open buy (8 days old >= 7d hard Time-Stop!)
        d_stale = j.record_decision(
            action="buy", strategy="fast_flip", asset_address="0:" + "d" * 64, collection="Swag Bags",
            marketplace="Getgems", entry_gram=10, target_exit_gram=13, offer_checked=True,
            thesis="Old fast flip bag", now_ts=NOW - 8 * 86400,
        )

        by_strat, stale = j.strategy_analytics(now_ts=NOW)
        by_name = {s["strategy"]: s for s in by_strat}
        assert by_strat[0]["strategy"] == "fast_flip"  # higher ROI/day (7.5%/d > 3.33%/d)
        assert by_name["fast_flip"]["roi_per_day_pct"] == 7.5
        assert by_name["rare_hold"]["roi_per_day_pct"] == 3.33
        assert by_name["auction_late"]["watch_count"] == 1
        assert by_name["fast_flip"]["timestop_open"] == 1
        assert len(stale) == 1 and stale[0]["id"] == d_stale["id"] and stale[0]["stage"] == "time_stop"

        # Telegram /stats renders both strategy comparison and Time-Stop warning
        msgs, kb = handle_bot_command("/stats", journal=j, registry=reg)
        assert "РЕЙТИНГ СТРАТЕГИЙ" in msgs[0]
        assert "fast_flip" in msgs[0] and "rare_hold" in msgs[0]
        assert "TIME-STOP" in msgs[0] and "Swag Bags" in msgs[0]
        assert any(btn["callback_data"] == "cmd:stats" for row in kb["inline_keyboard"] for btn in row)


def test_monitor_watch_auction_window_and_timestop_alerts(reg, tmp_path):
    telemint_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "telemint")
    nft_win = "0:" + "5" * 64
    nft_outbid = "0:" + "6" * 64
    boc_win = _make_fragment_auction_boc(last_bid_nano=10 * 10**9, min_bid_nano=11 * 10**9, end_time=NOW + 3900, min_extend_time=3600)
    boc_high = _make_fragment_auction_boc(last_bid_nano=29 * 10**9, min_bid_nano=31 * 10**9, end_time=NOW + 3900, min_extend_time=3600)

    class _FakeTC:
        def get(self, path: str, params=None):
            if path == "/accountStates":
                return {
                    "accounts": [
                        {"address": nft_win.upper(), "code_hash": telemint_hash, "data_boc": boc_win},
                        {"address": nft_outbid.upper(), "code_hash": telemint_hash, "data_boc": boc_high},
                    ]
                }
            return {}

    with PaperJournal(tmp_path / "j.sqlite", starting_bankroll_gram=100) as j:
        d_win = j.record_decision(
            action="watch_auction", asset_address=nft_win, contract_address=nft_win,
            collection="Witch Hats", marketplace="Fragment", entry_gram=18, target_exit_gram=23,
            offer_checked=True, thesis="Fragment watchlist candidate", now_ts=NOW - 7200,
        )
        d_out = j.record_decision(
            action="watch_auction", asset_address=nft_outbid, contract_address=nft_outbid,
            collection="Witch Hats", marketplace="Fragment", entry_gram=18, target_exit_gram=23,
            offer_checked=True, thesis="Fragment watchlist outbid test", now_ts=NOW - 7200,
        )
        d_bag = j.record_decision(
            action="buy", strategy="fast_flip", asset_address="0:" + "7" * 64,
            collection="Pet Snakes", marketplace="Getgems", entry_gram=10, target_exit_gram=12,
            offer_checked=True, thesis="Stuck 8d fast_flip", now_ts=NOW - 8 * 86400,
        )

        res = run_watch_cycle(
            client=_FakeTC(), journal=j, registry=reg,
            config=MonitorConfig(auto_settle=True, scan_market=False),
            state_path=tmp_path / "state.json",
            now=lambda: float(NOW),
        )
        by_kind = {e.kind: e for e in res["events"]}
        assert "WATCH_AUCTION_WINDOW" in by_kind and by_kind["WATCH_AUCTION_WINDOW"].decision_id == d_win["id"]
        assert by_kind["WATCH_AUCTION_WINDOW"].data["anti_snipe_min"] == 60
        assert "POSITION_TIME_STOP" in by_kind and by_kind["POSITION_TIME_STOP"].decision_id == d_bag["id"]

        # d_out auto-settled as outbid without touching cash
        rows = {r["id"]: r for r in j.list_decisions(limit=10)}
        assert rows[d_out["id"]]["status"] == "closed" and rows[d_out["id"]]["outcome"] == "outbid"
        assert rows[d_win["id"]]["status"] == "open"

        # Telegram formatter renders both cards cleanly
        msgs = format_telegram_messages(res)
        assert len(msgs) == 1
        assert "Окно входа (Watchlist)" in msgs[0]
        assert "Time-Stop висяка" in msgs[0]

        # Console report includes Watchlist count
        from mena_agent.monitor import format_report
        rep_txt = format_report(res)
        assert "Watchlist 2" in rep_txt


def test_compact_portfolio_report_shows_all_open_and_paper_list_decisions_filters(tmp_path):
    from mena_agent.journal import build_journal_tools

    with PaperJournal(tmp_path / "j.sqlite", starting_bankroll_gram=500) as j:
        tools = build_journal_tools(j)
        # Create 20 open positions (> old 15 truncation cap!) with long theses
        for i in range(1, 21):
            j.record_decision(
                action="watch_auction" if i <= 5 else "buy",
                strategy="auction_late" if i <= 5 else ("fast_flip" if i <= 12 else "rare_hold"),
                asset_address=f"0:{i:064x}",
                collection="Pet Snakes" if i % 2 == 0 else "Witch Hats",
                marketplace="Fragment",
                entry_gram=5,
                target_exit_gram=7,
                offer_checked=True,
                thesis=f"Decision #{i} " + ("long detailed analysis text " * 25),
                now_ts=NOW - i * 3600,
            )

        summary, rep = tools["paper_portfolio_report"].handler({})
        assert len(rep["open_positions"]) == 20
        assert "[WATCH #1 · auction_late]" in summary
        assert "[OPEN #20 · rare_hold]" in summary
        assert all("thesis_short" in p and len(p["thesis_short"]) <= 120 and "thesis" not in p for p in rep["open_positions"])

        # Filter via paper_list_decisions (compact vs full thesis)
        lst_txt, lst_data = tools["paper_list_decisions"].handler({"strategy": "fast_flip", "limit": 50})
        assert lst_data["count"] == 7
        assert all(d["strategy"] == "fast_flip" for d in lst_data["decisions"])
        assert "Записи журнала L1 (найдено 7)" in lst_txt

        _, full_one = tools["paper_list_decisions"].handler({"decision_id": 1, "include_full_thesis": True})
        assert full_one["count"] == 1
        assert len(full_one["decisions"][0]["thesis"]) > 400


def test_auction_instant_arb_strategy_and_mcp_record_guards(reg, tmp_path):
    """Run #11 regressions:
    1) `auction_instant_arb` strategy works in journal, `/stats`, and `WATCH_AUCTION_WINDOW` alerts.
    2) MCP guards block broken `watch_auction` ceilings (`target <= entry`) and mislabeled `+115% fast_flip`.
    """
    from mena_agent.journal import build_journal_tools

    telemint_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "telemint")
    nft_arb = "0:" + "8" * 64
    boc_arb = _make_fragment_auction_boc(last_bid_nano=10 * 10**9, min_bid_nano=11 * 10**9, end_time=NOW + 3900, min_extend_time=3600)

    class _FakeTC:
        def get(self, path: str, params=None):
            if path == "/accountStates":
                return {"accounts": [{"address": nft_arb.upper(), "code_hash": telemint_hash, "data_boc": boc_arb}]}
            return {}

    with PaperJournal(tmp_path / "j.sqlite", starting_bankroll_gram=200) as j:
        tools = build_journal_tools(j)
        rec = tools["paper_record_decision"].handler

        # Guard 1: watch_auction without target_exit or target <= entry must fail
        with pytest.raises(ValueError, match="target_exit_gram"):
            rec({
                "action": "watch_auction", "strategy": "auction_late",
                "asset_address": nft_arb, "collection": "Evil Eyes",
                "entry_gram": 20, "target_exit_gram": 18,
                "thesis": "Bad watch_auction ceiling above target",
            })

        # Guard 2: fast_flip with +115% target (Run #11 #111 regression!) must fail
        with pytest.raises(ValueError, match="rare_hold"):
            rec({
                "action": "buy", "strategy": "fast_flip",
                "asset_address": nft_arb, "collection": "Record Players",
                "entry_gram": 23, "target_exit_gram": 49.5,
                "thesis": "Record Players #878 palindrome mislabeled as fast_flip",
            })

        # Valid rare_hold with same numbers passes cleanly
        _, d_rare = rec({
            "action": "buy", "strategy": "rare_hold",
            "asset_address": "0:" + "9" * 64, "collection": "Record Players",
            "entry_gram": 23, "target_exit_gram": 49.5, "est_fee_gram": 2.725, "offer_checked": True,
            "thesis": "Record Players #878 palindrome properly tagged as rare_hold",
        })
        assert d_rare["strategy"] == "rare_hold"

        # Valid auction_instant_arb Watchlist (+8% instant margin — no thin-margin warning!)
        _, d_arb = rec({
            "action": "watch_auction", "strategy": "auction_instant_arb",
            "asset_address": nft_arb, "contract_address": nft_arb,
            "collection": "Evil Eyes", "marketplace": "Fragment",
            "entry_gram": 12.5, "target_exit_gram": 14.1, "est_fee_gram": 0.63, "offer_checked": True,
            "thesis": "Evil Eyes auction arb into live 14.1 GRAM Instant Sell floor (net 13.47)",
        })
        assert d_arb["strategy"] == "auction_instant_arb"
        assert not d_arb.get("warnings")

        # Telegram /stats renders the new strategy label
        stats_msgs, _ = handle_bot_command("/stats", journal=j, registry=reg)
        assert "Аукцион → Instant Sell" in stats_msgs[0]

        # Watchlist alert in final window reminds to re-verify live Instant Sell bid!
        res = run_watch_cycle(
            client=_FakeTC(), journal=j, registry=reg,
            config=MonitorConfig(auto_settle=True, scan_market=False),
            state_path=tmp_path / "state.json",
            now=lambda: float(NOW),
        )
        ev = next(e for e in res["events"] if e.kind == "WATCH_AUCTION_WINDOW")
        assert ev.data["strategy"] == "auction_instant_arb"
        assert "Instant Sell" in ev.message
        tg_msgs = format_telegram_messages(res)
        assert "Окно арбитража (Аукцион → Instant Sell)" in tg_msgs[0]
        assert "перепроверь живой Instant Sell бид" in tg_msgs[0]
