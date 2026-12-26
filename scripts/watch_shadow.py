"""Deterministic Shadow Mode background monitor CLI (zero LLM tokens when idle).

Usage:
    .venv/bin/python scripts/watch_shadow.py --once --scan-market
    .venv/bin/python scripts/watch_shadow.py --once --auto-settle --scan-market
    .venv/bin/python scripts/watch_shadow.py --loop --interval 300 --market-interval 900 --auto-settle
    .venv/bin/python scripts/watch_shadow.py --loop --interval 300 --market-interval 900 --auto-settle --auto-hermes
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

from dotenv import load_dotenv

from mena_agent.monitor import (
    DEFAULT_EVENTS_PATH,
    DEFAULT_HERMES_MODEL,
    DispatcherConfig,
    MonitorConfig,
    append_events,
    dispatch_if_needed,
    format_dispatch_telegram,
    format_report,
    format_telegram_messages,
    poll_telegram_until,
    register_bot_commands,
    run_watch_cycle,
    send_telegram_alert,
    telegram_configured,
)

_ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    load_dotenv(_ROOT / ".env")
    ap = argparse.ArgumentParser(description="Read-only Shadow Mode portfolio & market watcher (zero LLM tokens when idle)")
    ap.add_argument("--once", action="store_true", help="Run a single check pass and exit")
    ap.add_argument("--loop", action="store_true", help="Run continuously in a lightweight loop")
    ap.add_argument("--interval", type=int, default=300, help="Portfolio check interval in seconds (default 300 = 5m)")
    ap.add_argument("--market-interval", type=int, default=900, help="Whole-market 122-collection scan interval in seconds (default 900 = 15m)")
    ap.add_argument("--scan-market", action="store_true", help="Include whole-market 122-collection snipe scan on --once")
    ap.add_argument("--no-refresh", action="store_true", help="Skip live incremental refresh before market scan")
    ap.add_argument("--auto-settle", action="store_true", help="Automatically settle finished/outbid auctions in paper_journal.sqlite")
    ap.add_argument("--budget", type=float, default=45.0, help="Max price in GRAM for new snipe alerts (default 45)")
    ap.add_argument("--ending-soon-min", type=int, default=30, help="Alert threshold in minutes before auction end (default 30)")
    ap.add_argument(
        "--auto-hermes", "--wake-hermes", dest="auto_hermes", action="store_true",
        help="Event-driven auto-dispatch of focused short Hermes sessions with quotas, logs & Telegram summaries",
    )
    ap.add_argument("--hermes-model", default=DEFAULT_HERMES_MODEL, help=f"Hermes model for --auto-hermes (default {DEFAULT_HERMES_MODEL})")
    ap.add_argument("--hermes-cooldown", type=int, default=900, help="Minimum seconds between non-urgent auto-Hermes runs (default 900 = 15m)")
    ap.add_argument("--hermes-max-hour", type=int, default=3, help="Max auto-Hermes runs per rolling hour (default 3)")
    ap.add_argument("--hermes-max-day", type=int, default=18, help="Max auto-Hermes runs per 24h (default 18)")
    ap.add_argument("--hermes-max-turns", type=int, default=16, help="Max turns per auto-Hermes session (default 16)")
    ap.add_argument("--hermes-timeout", type=int, default=600, help="Hard timeout in seconds per auto-Hermes session (default 600 = 10m)")
    ap.add_argument(
        "--hermes-periodic-hours", type=float, default=0.0,
        help="Optional periodic auction/Instant Sell scan every N hours when no events fired (default 0 = disabled)",
    )
    ap.add_argument("--no-telegram", action="store_true", help="Disable Telegram notifications even if TELEGRAM_BOT_TOKEN/CHAT_ID are set")
    ap.add_argument("--no-bot", action="store_true", help="Disable interactive Telegram slash commands (/portfolio, /buys, ...) during --loop")
    ap.add_argument("--bot-only", action="store_true", help="Run ONLY interactive Telegram bot commands (no market scanning)")
    ap.add_argument("--telegram-test", action="store_true", help="Send a test ping to Telegram using TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID and exit")
    a = ap.parse_args()

    if a.telegram_test:
        if not telegram_configured():
            raise SystemExit("TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID не заданы в .env")
        ok, err = send_telegram_alert("✅ Shadow Mode монитор подключён — уведомления в Telegram работают!")
        if not ok:
            raise SystemExit(f"Не удалось отправить тест в Telegram: {err}")
        print("OK: тестовое сообщение отправлено в Telegram.", flush=True)
        return

    bot_active = (not a.no_telegram) and (not a.no_bot) and telegram_configured()
    if bot_active and (a.loop or a.bot_only):
        reg_ok, reg_err = register_bot_commands()
        if reg_ok:
            print("🤖 Команды Telegram-бота зарегистрированы (/portfolio, /stats, /buys, /auctions, /instant, /p2p, /closed, /runs).", flush=True)
        elif reg_err:
            print(f"⚠ Не удалось зарегистрировать команды бота: {reg_err}", flush=True)

    bot_offset: int | None = None
    if a.bot_only:
        if not telegram_configured():
            raise SystemExit("TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID не заданы в .env")
        print("🤖 Запущен интерактивный режим команд Telegram-бота (только чтение)...", flush=True)
        while True:
            bot_offset = poll_telegram_until(time.monotonic() + 3600.0, offset=bot_offset)

    if not a.once and not a.loop:
        a.once = True

    disp_cfg = DispatcherConfig(
        model=a.hermes_model,
        max_turns=max(4, a.hermes_max_turns),
        timeout_s=max(60, a.hermes_timeout),
        cooldown_s=max(0.0, float(a.hermes_cooldown)),
        max_runs_per_hour=max(1, a.hermes_max_hour),
        max_runs_per_day=max(1, a.hermes_max_day),
        periodic_interval_s=max(0.0, float(a.hermes_periodic_hours) * 3600.0),
    )
    if a.auto_hermes:
        per_s = f", плановый скан каждые {a.hermes_periodic_hours:g}ч" if a.hermes_periodic_hours > 0 else ""
        print(
            f"⚡ Авто-диспетчер Hermes включён ({disp_cfg.model}; cooldown {int(disp_cfg.cooldown_s)}с, "
            f"лимит {disp_cfg.max_runs_per_hour}/ч, {disp_cfg.max_runs_per_day}/д{per_s}).",
            flush=True,
        )

    last_market_ts = 0.0
    while True:
        now_ts = time.time()
        do_market = a.scan_market or (a.loop and (now_ts - last_market_ts) >= a.market_interval)
        cfg = MonitorConfig(
            ending_soon_minutes=a.ending_soon_min,
            auto_settle=a.auto_settle,
            scan_market=do_market,
            refresh_stale=not a.no_refresh,
            max_price_gram=a.budget,
        )
        res = run_watch_cycle(config=cfg)
        if do_market:
            last_market_ts = time.time()
        report = format_report(res)
        print(report, flush=True)
        append_events(res["events"], ts_iso=res["as_of"], path=DEFAULT_EVENTS_PATH)

        actionable = [ev for ev in res["events"] if ev.severity in ("action", "critical")]
        if not a.no_telegram and actionable:
            tg_msgs = format_telegram_messages(res, only_actionable=True)
            for idx, tg_msg in enumerate(tg_msgs, 1):
                sent, tg_err = send_telegram_alert(tg_msg, parse_mode="HTML")
                if sent:
                    print(f"→ Уведомление {idx}/{len(tg_msgs)} отправлено в Telegram.", flush=True)
                elif tg_err:
                    print(f"⚠ Telegram не доставил ({idx}/{len(tg_msgs)}): {tg_err}", flush=True)

        if a.auto_hermes:
            disp_res, skip_reason = dispatch_if_needed(res["events"], config=disp_cfg)
            if disp_res is not None:
                print(
                    f"→ Авто-Hermes [{disp_res.mode}] завершён за {disp_res.duration_s:.1f}с "
                    f"(exit={disp_res.exit_code}, новых={len(disp_res.new_decisions)}, "
                    f"закрыто={len(disp_res.closed_decisions)}, лог={disp_res.log_file}).",
                    flush=True,
                )
                if not a.no_telegram and telegram_configured():
                    sent, tg_err = send_telegram_alert(format_dispatch_telegram(disp_res), parse_mode="HTML")
                    if sent:
                        print("→ Сводка авто-Hermes отправлена в Telegram.", flush=True)
                    elif tg_err:
                        print(f"⚠ Telegram не доставил сводку авто-Hermes: {tg_err}", flush=True)
            elif skip_reason and skip_reason != "no_events":
                print(f"→ Авто-Hermes пропущен: {skip_reason}.", flush=True)

        if a.once:
            break
        sleep_s = max(30, a.interval)
        if bot_active:
            bot_offset = poll_telegram_until(time.monotonic() + sleep_s, offset=bot_offset)
        else:
            time.sleep(sleep_s)


if __name__ == "__main__":
    main()
