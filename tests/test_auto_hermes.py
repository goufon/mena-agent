"""Pure unit tests for PR #30 event-driven Hermes auto-dispatcher (`mena_agent.monitor.dispatcher`)
and Telegram `/runs` command. Zero live network calls, zero real Hermes subprocesses.
"""

from __future__ import annotations

from mena_agent.journal import PaperJournal
from mena_agent.monitor import (
    BOT_COMMANDS,
    DispatcherConfig,
    MonitorEvent,
    dispatch_if_needed,
    format_dispatch_telegram,
    format_runs_telegram,
    handle_bot_command,
    plan_dispatch,
    recent_runs,
)
from mena_agent.registry import load as load_registry

NOW = 1_798_300_000.0


def _cfg(tmp_path, **overrides) -> DispatcherConfig:
    base = dict(
        cooldown_s=900.0,
        max_runs_per_hour=3,
        max_runs_per_day=18,
        max_snipes_per_run=4,
        runs_log_path=tmp_path / "hermes_runs.jsonl",
        logs_dir=tmp_path / "hermes_logs",
        state_path=tmp_path / "hermes_dispatcher_state.json",
        hermes_bin="/fake/hermes",
    )
    base.update(overrides)
    return DispatcherConfig(**base)


def test_plan_dispatch_priority_cooldown_and_quota_caps(tmp_path):
    cfg = _cfg(tmp_path, periodic_interval_s=4 * 3600.0)
    snipe_ev = MonitorEvent(
        "NEW_SNIPE_SALE", "action", "Snipe A",
        nft="EQAA9_jjS_gOuA46vhHaebv3s1v1rXfhyob9QH2dGR-JFOL4", collection="Record Players",
        data={"rank_score": 45.0, "contract": "EQCzBvZiy_wVi7H2O92jOjBSnEl1hkonaYBe7DtoZAfbqdiJ"},
    )
    urgent_ev = MonitorEvent(
        "WATCH_AUCTION_WINDOW", "critical", "Watchlist window #120",
        decision_id=120, nft="EQCrtZsxnL0BH_hwQN5oEheVoZ-sbFwy50Efoh_r52e9t9Hh", collection="Sakura Flowers",
        data={"strategy": "auction_instant_arb", "minutes_left": 55},
    )

    # 1. During cooldown, normal snipe is skipped, BUT urgent WATCH_AUCTION_WINDOW bypasses cooldown!
    st_cool = {"run_timestamps": [NOW - 120.0], "last_run_ts": NOW - 120.0, "last_periodic_ts": NOW - 120.0}
    plan, reason = plan_dispatch([snipe_ev], config=cfg, state=st_cool, now_ts=NOW)
    assert plan is None and reason and "cooldown" in reason

    plan_u, reason_u = plan_dispatch([snipe_ev, urgent_ev], config=cfg, state=st_cool, now_ts=NOW)
    assert plan_u is not None and reason_u is None
    assert plan_u.mode == "urgent_window" and plan_u.urgent is True
    assert "auction_instant_arb" in plan_u.prompt and "Instant Sell" in plan_u.prompt

    # 2. Hourly cap blocks even urgent runs (protects NVIDIA NIM quota)
    st_hr = {"run_timestamps": [NOW - 600, NOW - 300, NOW - 60], "last_run_ts": NOW - 60, "last_periodic_ts": 0.0}
    plan_h, reason_h = plan_dispatch([urgent_ev], config=cfg, state=st_hr, now_ts=NOW)
    assert plan_h is None and reason_h and "hourly_cap" in reason_h

    # 3. Daily cap blocks all runs
    st_day = {"run_timestamps": [NOW - 4000 - i * 100 for i in range(18)], "last_run_ts": NOW - 4000, "last_periodic_ts": 0.0}
    plan_d, reason_d = plan_dispatch([urgent_ev], config=cfg, state=st_day, now_ts=NOW)
    assert plan_d is None and reason_d and "daily_cap" in reason_d

    # 4. Top-4 snipes selected by highest rank_score
    many_snipes = [
        MonitorEvent("NEW_SNIPE_SALE", "action", f"Snipe {i}", nft=f"0:{i:064x}", data={"rank_score": float(i * 10)})
        for i in range(1, 7)
    ]
    st_empty = {"run_timestamps": [], "last_run_ts": 0.0, "last_periodic_ts": NOW}
    plan_s, _ = plan_dispatch(many_snipes, config=cfg, state=st_empty, now_ts=NOW)
    assert plan_s is not None and plan_s.mode == "snipes" and len(plan_s.events) == 4
    assert [e.data["rank_score"] for e in plan_s.events] == [60.0, 50.0, 40.0, 30.0]

    # 5. Periodic scan triggers when no events and >= periodic_interval_s elapsed
    st_old = {"run_timestamps": [], "last_run_ts": NOW - 5 * 3600, "last_periodic_ts": NOW - 5 * 3600}
    plan_p, _ = plan_dispatch([], config=cfg, state=st_old, now_ts=NOW)
    assert plan_p is not None and plan_p.mode == "periodic_hunt"
    assert "НЕ БОЛЕЕ 3" in plan_p.prompt and "p75" in plan_p.prompt


def test_execute_dispatch_journal_diff_audit_jsonl_and_telegram_runs(tmp_path):
    cfg = _cfg(tmp_path)
    reg = load_registry()

    with PaperJournal(tmp_path / "journal.sqlite", starting_bankroll_gram=200) as j:
        # Seed 1 open position that fake Hermes will close
        d_old = j.record_decision(
            action="buy", strategy="rare_hold", asset_address="0:" + "1" * 64,
            collection="Valentine Boxes", marketplace="Getgems",
            entry_gram=30, target_exit_gram=50, offer_checked=True,
            thesis="Seed open position for auto-dispatch test", now_ts=int(NOW) - 86400,
        )

        ev = MonitorEvent(
            "BUY_LISTING_SOLD", "action", f"Лот по позиции #{d_old['id']} продан за 30 GRAM",
            decision_id=d_old["id"], nft="0:" + "1" * 64, collection="Valentine Boxes",
        )
        captured_cmd: list[str] = []

        def _fake_runner(cmd, *, cwd, timeout_s, log_path):
            captured_cmd.extend(cmd)
            # Simulate Hermes closing d_old + recording 1 risky open watch + 1 skip
            j.close_position(d_old["id"], outcome="cancelled", actual_fee_gram=0, notes="Ушёл в шлюз")
            j.record_decision(
                action="watch_auction", strategy="auction_instant_arb",
                asset_address="0:" + "2" * 64, contract_address="0:" + "2" * 64,
                collection="Evil Eyes", marketplace="Fragment",
                entry_gram=12.5, target_exit_gram=14.1, est_fee_gram=0.63,
                offer_checked=True, signals=["paid_cycles"],
                thesis="Evil Eyes arb into 14.1 Instant Sell floor", now_ts=int(NOW),
            )
            j.record_decision(
                action="skip", strategy="fast_flip",
                asset_address="0:" + "3" * 64, collection="Witch Hats", marketplace="Fragment",
                entry_gram=15, offer_checked=True,
                thesis="0 продаж за 30д по модели Narnia", now_ts=int(NOW),
            )
            txt = "Done!\nSession: local-auto-test-999\n"
            log_path.write_text(txt, encoding="utf-8")
            return 0, False, txt

        res, skip_reason = dispatch_if_needed([ev], config=cfg, journal=j, runner=_fake_runner, now=lambda: NOW)
        assert skip_reason is None and res is not None
        assert res.mode == "portfolio_events"
        assert res.exit_code == 0 and res.timed_out is False
        assert res.session_id == "local-auto-test-999"
        assert len(res.new_decisions) == 2
        assert len(res.closed_decisions) == 1 and res.closed_decisions[0]["id"] == d_old["id"]
        # Automatic audit catches risky `paid_cycles` warning on newly opened position
        assert any("paid_cycles" in w for w in res.audit_warnings)
        # Command includes skills, model, --oneshot, --query-file, --max-turns, AND C1 isolation flags (-t mena_ton, --run-budget, sandbox_cwd)
        assert "--oneshot" in captured_cmd and "--query-file" in captured_cmd and "-s" in captured_cmd
        assert "-t" in captured_cmd and captured_cmd[captured_cmd.index("-t") + 1] == "mena_ton"
        assert "--run-budget" in captured_cmd
        in_dir = captured_cmd[captured_cmd.index("--in") + 1]
        assert in_dir.endswith("sandbox_cwd") and in_dir != str(cfg.repo_dir)
        assert (cfg.logs_dir / res.prompt_file).exists()
        assert (cfg.logs_dir / res.log_file).exists()

        # Telegram summary renders cleanly
        tg_msg = format_dispatch_telegram(res)
        assert "Авто-Hermes · События портфеля" in tg_msg
        assert "Новых записей: <b>2</b>" in tg_msg
        assert "Закрыто позиций: <b>1</b>" in tg_msg
        assert "paid_cycles" in tg_msg
        assert res.log_file in tg_msg

        # JSONL log + `/runs` formatting work end-to-end
        runs = recent_runs(cfg.runs_log_path, limit=5)
        assert len(runs) == 1 and runs[0]["session_id"] == "local-auto-test-999"
        runs_msgs = format_runs_telegram(runs)
        assert "ПОСЛЕДНИЕ АВТО-ЗАПУСКИ HERMES (1)" in runs_msgs[0]
        assert res.log_file in runs_msgs[0]

        # `/runs` is registered in Telegram BOT_COMMANDS and handled cleanly
        assert any(cmd == "runs" for cmd, _ in BOT_COMMANDS)
        cmd_msgs, _ = handle_bot_command("/runs", journal=j, registry=reg)
        assert "АВТО-ЗАПУСКИ HERMES" in cmd_msgs[0]

        # Immediate second non-urgent dispatch is blocked by cooldown
        res2, skip2 = dispatch_if_needed([ev], config=cfg, journal=j, runner=_fake_runner, now=lambda: NOW + 30.0)
        assert res2 is None and skip2 and "cooldown" in skip2


def test_execute_dispatch_timeout_and_empty_audit_warning(tmp_path):
    cfg = _cfg(tmp_path, timeout_s=120)
    ev = MonitorEvent("NEW_SNIPE_SALE", "action", "Snipe timeout test", nft="0:" + "4" * 64, data={"rank_score": 50.0})

    with PaperJournal(tmp_path / "j.sqlite", starting_bankroll_gram=100) as j:
        # 1. Zero-decision exit_code=0 triggers audit warning
        res_empty, _ = dispatch_if_needed(
            [ev], config=cfg, journal=j,
            runner=lambda cmd, *, cwd, timeout_s, log_path: (0, False, "ok"),
            now=lambda: NOW,
        )
        assert res_empty is not None
        assert any("не записал ни одного решения" in w for w in res_empty.audit_warnings)

        # 2. Timeout surfaces clearly in DispatchResult & Telegram card
        res_to, _ = dispatch_if_needed(
            [ev], config=cfg, journal=j,
            runner=lambda cmd, *, cwd, timeout_s, log_path: (124, True, "timeout"),
            now=lambda: NOW + 1200.0,
        )
        assert res_to is not None and res_to.timed_out is True and res_to.error == "таймаут 120с"
        tg_to = format_dispatch_telegram(res_to)
        assert "таймаут 120с" in tg_to


def test_dispatcher_event_kinds_match_watcher_and_secret_scrubbing(tmp_path, monkeypatch):
    """Best-practices §4.4 + §1.1 + §1.4: watcher event kinds trigger portfolio_events,
    subprocess env scrubs bot/wallet/cloud tokens, and MCP/log errors redact secrets (including trailing `-`)."""
    import sys
    from mena_agent.mcp.server import McpServer
    from mena_agent.monitor.dispatcher import _default_runner
    from mena_agent.redact import redact_secrets, scrub_subprocess_env

    cfg = _cfg(tmp_path)
    st_empty = {"run_timestamps": [], "last_run_ts": 0.0, "last_periodic_ts": NOW}

    for kind in ("PORTFOLIO_FLOOR_DROP", "AUCTION_WON", "P2P_OWNER_CHANGED", "P2P_NFT_LISTED"):
        ev = MonitorEvent(kind, "action", f"Event {kind}", collection="Toy Bears")
        plan, reason = plan_dispatch([ev], config=cfg, state=st_empty, now_ts=NOW)
        assert plan is not None and reason is None and plan.mode == "portfolio_events", f"{kind} missed by dispatcher!"

    clean_env = scrub_subprocess_env({
        "PATH": "/usr/bin",
        "TELEGRAM_BOT_TOKEN": "123456789:AA" + "z" * 33,
        "TELEGRAM_EXTRA": "secret",
        "MY_PRIVATE_KEY": "priv_12345678",
        "AWS_ACCESS_KEY_ID": "AKIA1234567890",
        "TON_MNEMONIC": "word1 word2 word3",
        "GH_TOKEN": "ghp_secret123456789",
        "TONCENTER_API_KEY": "tc_allowed_key_1234",
    })
    for forbidden in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_EXTRA", "MY_PRIVATE_KEY", "AWS_ACCESS_KEY_ID", "TON_MNEMONIC", "GH_TOKEN"):
        assert forbidden not in clean_env
    assert clean_env["PATH"] == "/usr/bin"
    assert clean_env["TONCENTER_API_KEY"] == "tc_allowed_key_1234"

    # Both normal token and token ending with `-` in URL must be redacted
    tok_dash = "987654321:BB" + "q" * 32 + "-"
    redacted_url = redact_secrets(f"https://api.telegram.org/bot{tok_dash}/getUpdates")
    assert "[REDACTED]" in redacted_url and tok_dash not in redacted_url

    # Provider format redaction even when secret is not in os.environ
    nv_fake = "nvapi-" + "A" * 24
    assert nv_fake not in redact_secrets(f"failed auth {nv_fake}")

    # MCP redacts both exception strings AND `outcome["errors"]`
    env_secret = "tc_super_secret_key_999999"
    monkeypatch.setenv("TONCENTER_API_KEY", env_secret)

    def _boom(_args):
        raise RuntimeError(f"upstream failed with key {env_secret} and bot {tok_dash}")

    with McpServer(include_journal=False, ton_calls={"ton_nft_history": _boom}) as srv:
        res, found = srv.call_tool("ton_nft_history", {"address": "0:" + "a" * 64})
        assert found and res["isError"] is True
        err_text = res["content"][0]["text"]
        assert tok_dash not in err_text and env_secret not in err_text and "[REDACTED]" in err_text

    def _ok_with_error(_args):
        return {
            "address": "0:" + "a" * 64,
            "owner": None,
            "collection": None,
            "transfers": [],
            "errors": [f"HTTP 429 for key {env_secret} and bot {tok_dash}"],
        }

    with McpServer(include_journal=False, ton_calls={"ton_nft_history": _ok_with_error}) as srv:
        res2, found2 = srv.call_tool("ton_nft_history", {"address": "0:" + "a" * 64})
        assert found2 and res2["isError"] is False
        assert env_secret not in res2["content"][0]["text"] and tok_dash not in res2["content"][0]["text"]
        assert env_secret not in str(res2["structuredContent"]["errors"])

    # _default_runner actually scrubs env and redacts stdout written to log_path
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", tok_dash)
    log_p = tmp_path / "runner.log"
    rc, to, out = _default_runner(
        [sys.executable, "-c", f"import os; print('TG=' + str(os.getenv('TELEGRAM_BOT_TOKEN'))); print('LEAK=' + {nv_fake!r})"],
        cwd=tmp_path,
        timeout_s=15,
        log_path=log_p,
    )
    assert rc == 0 and to is False
    assert "TG=None" in out and nv_fake not in out and "[REDACTED]" in out
    assert nv_fake not in log_p.read_text(encoding="utf-8")
