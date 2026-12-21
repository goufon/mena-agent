"""Deterministic Shadow Mode background monitor CLI (zero LLM tokens when idle).

Usage:
    .venv/bin/python scripts/watch_shadow.py --once --scan-market
    .venv/bin/python scripts/watch_shadow.py --once --auto-settle --scan-market
    .venv/bin/python scripts/watch_shadow.py --loop --interval 300 --market-interval 900 --auto-settle
    .venv/bin/python scripts/watch_shadow.py --loop --interval 300 --auto-settle --wake-hermes
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import time
from pathlib import Path

from dotenv import load_dotenv

from mena_agent.monitor import (
    DEFAULT_EVENTS_PATH,
    MonitorConfig,
    append_events,
    format_report,
    format_telegram_messages,
    poll_telegram_until,
    register_bot_commands,
    run_watch_cycle,
    send_telegram_alert,
    telegram_configured,
)

_ROOT = Path(__file__).resolve().parents[1]


def _wake_hermes(events_text: str, model: str | None) -> int:
    hermes_bin = shutil.which("hermes") or str(Path.home() / ".local" / "bin" / "hermes")
    prompt = (
        "Фоновый монитор Shadow Mode зафиксировал события по портфелю и/или рынку (реальные средства НЕ тратятся).\n"
        "Проверь ТОЛЬКО перечисленные ниже события через ton_check_offer / ton_nft_history, прими решения и запиши их в журнал.\n\n"
        + events_text
    )
    cmd = [hermes_bin, "chat", "--query", prompt, "--oneshot"]
    if model:
        cmd += ["--model", model]
    done = subprocess.run(cmd, check=False)
    return done.returncode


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
    ap.add_argument("--wake-hermes", action="store_true", help="Invoke a lean one-shot Hermes session ONLY when actionable events occur")
    ap.add_argument("--hermes-model", default=None, help="Optional Hermes model override for --wake-hermes")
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
            print("🤖 Команды Telegram-бота зарегистрированы (/portfolio, /stats, /buys, /auctions, /instant, /p2p, /closed).", flush=True)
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
        if a.wake_hermes and actionable:
            print(f"→ Бужу Hermes по {len(actionable)} событиям...", flush=True)
            _wake_hermes(report, a.hermes_model)

        if a.once:
            break
        sleep_s = max(30, a.interval)
        if bot_active:
            bot_offset = poll_telegram_until(time.monotonic() + sleep_s, offset=bot_offset)
        else:
            time.sleep(sleep_s)


if __name__ == "__main__":
    main()
