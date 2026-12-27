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
    DEFAULT_BOT_STATE_PATH,
    DEFAULT_EVENTS_PATH,
    DEFAULT_HERMES_MODEL,
    DEFAULT_LOCK_PATH,
    DEFAULT_LOG_PATH,
    BackgroundDispatcher,
    DispatcherConfig,
    DispatchResult,
    MonitorConfig,
    ProcessLock,
    ProcessLockError,
    append_events,
    configure_daemon_logging,
    dispatch_if_needed,
    format_dispatch_telegram,
    format_report,
    format_telegram_messages,
    load_bot_offset,
    poll_telegram_until,
    register_bot_commands,
    run_watch_cycle,
    save_bot_offset,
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
    ap.add_argument("--market-interval", type=int, default=900, help="Whole-market scan interval in seconds (default 900 = 15m)")
    ap.add_argument("--scan-market", action="store_true", help="Include whole-market snipe scan on --once")
    ap.add_argument("--no-refresh", action="store_true", help="Skip live incremental refresh before market scan")
    ap.add_argument("--auto-settle", action="store_true", help="Automatically settle finished/outbid auctions in paper_journal.sqlite")
    ap.add_argument("--budget", type=float, default=45.0, help="Max price in GRAM for new snipe alerts (default 45)")
    ap.add_argument("--ending-soon-min", type=int, default=30, help="Alert threshold in minutes before auction end (default 30)")
    ap.add_argument(
        "--auto-hermes", "--wake-hermes", dest="auto_hermes", action="store_true",
        help="Event-driven non-blocking auto-dispatch of focused short Hermes sessions with quotas, logs & Telegram summaries",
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

    logger = configure_daemon_logging(DEFAULT_LOG_PATH if (a.loop or a.bot_only) else None)

    if a.telegram_test:
        if not telegram_configured():
            raise SystemExit("TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID не заданы в .env")
        ok, err = send_telegram_alert("✅ Shadow Mode монитор подключён — уведомления в Telegram работают!")
        if not ok:
            raise SystemExit(f"Не удалось отправить тест в Telegram: {err}")
        logger.info("OK: тестовое сообщение отправлено в Telegram.")
        return

    bot_active = (not a.no_telegram) and (not a.no_bot) and telegram_configured()
    if bot_active and (a.loop or a.bot_only):
        reg_ok, reg_err = register_bot_commands()
        if reg_ok:
            logger.info("Команды Telegram-бота зарегистрированы (/portfolio, /stats, /buys, /auctions, /instant, /p2p, /closed, /runs).")
        elif reg_err:
            logger.warning("Не удалось зарегистрировать команды бота: %s", reg_err)

    bot_offset = load_bot_offset(DEFAULT_BOT_STATE_PATH)

    def _persist_offset(off: int) -> None:
        save_bot_offset(off, DEFAULT_BOT_STATE_PATH)

    if a.bot_only:
        if not telegram_configured():
            raise SystemExit("TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID не заданы в .env")
        lock_path = _ROOT / ".cache" / "watch_shadow_bot.lock"
        try:
            with ProcessLock(lock_path):
                logger.info("Запущен интерактивный режим команд Telegram-бота (только чтение)...")
                while True:
                    try:
                        bot_offset = poll_telegram_until(
                            time.monotonic() + 300.0,
                            offset=bot_offset,
                            on_offset=_persist_offset,
                        )
                    except KeyboardInterrupt:
                        raise
                    except Exception:
                        logger.exception("Ошибка в цикле Telegram-бота — повтор через 10с")
                        time.sleep(10)
        except ProcessLockError as exc:
            raise SystemExit(str(exc)) from exc
        return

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

    def _on_hermes_done(disp_res: DispatchResult) -> None:
        logger.info(
            "Авто-Hermes [%s] завершён за %.1fс (exit=%s, новых=%d, закрыто=%d, лог=%s).",
            disp_res.mode, disp_res.duration_s, disp_res.exit_code,
            len(disp_res.new_decisions), len(disp_res.closed_decisions), disp_res.log_file,
        )
        if not a.no_telegram and telegram_configured():
            sent, tg_err = send_telegram_alert(format_dispatch_telegram(disp_res), parse_mode="HTML")
            if sent:
                logger.info("Сводка авто-Hermes отправлена в Telegram.")
            elif tg_err:
                logger.warning("Telegram не доставил сводку авто-Hermes: %s", tg_err)

    bg_dispatcher = BackgroundDispatcher(config=disp_cfg, on_complete=_on_hermes_done) if (a.auto_hermes and a.loop) else None

    if a.auto_hermes:
        per_s = f", плановый скан каждые {a.hermes_periodic_hours:g}ч" if a.hermes_periodic_hours > 0 else ""
        logger.info(
            "Авто-диспетчер Hermes включён (%s; cooldown %dс, лимит %d/ч, %d/д%s; режим=%s).",
            disp_cfg.model, int(disp_cfg.cooldown_s), disp_cfg.max_runs_per_hour, disp_cfg.max_runs_per_day,
            per_s, "фон/неблокирующий" if bg_dispatcher else "синхронный --once",
        )

    def _run_iterations() -> None:
        nonlocal bot_offset
        last_market_ts = 0.0
        err_backoff_s = 10.0
        while True:
            try:
                now_ts = time.time()
                do_market = a.scan_market or (a.loop and (now_ts - last_market_ts) >= a.market_interval)
                # Avoid mutating paper_journal.sqlite via auto_settle while background Hermes is computing its diff
                allow_settle = a.auto_settle and not (bg_dispatcher is not None and bg_dispatcher.is_running)
                cfg = MonitorConfig(
                    ending_soon_minutes=a.ending_soon_min,
                    auto_settle=allow_settle,
                    scan_market=do_market,
                    refresh_stale=not a.no_refresh,
                    max_price_gram=a.budget,
                )
                res = run_watch_cycle(config=cfg)
                err_backoff_s = 10.0  # reset backoff after healthy cycle
                if do_market:
                    last_market_ts = time.time()
                logger.info("\n%s", format_report(res))
                append_events(res["events"], ts_iso=res["as_of"], path=DEFAULT_EVENTS_PATH)

                actionable = [ev for ev in res["events"] if ev.severity in ("action", "critical")]
                if not a.no_telegram and actionable:
                    tg_msgs = format_telegram_messages(res, only_actionable=True)
                    for idx, tg_msg in enumerate(tg_msgs, 1):
                        sent, tg_err = send_telegram_alert(tg_msg, parse_mode="HTML")
                        if sent:
                            logger.info("Уведомление %d/%d отправлено в Telegram.", idx, len(tg_msgs))
                        elif tg_err:
                            logger.warning("Telegram не доставил (%d/%d): %s", idx, len(tg_msgs), tg_err)

                if a.auto_hermes:
                    if bg_dispatcher is not None:
                        started, reason = bg_dispatcher.submit(res["events"])
                        if started:
                            logger.info("Авто-Hermes: %s", reason)
                        elif reason and reason != "no_events":
                            logger.info("Авто-Hermes пропущен: %s", reason)
                    else:
                        disp_res, skip_reason = dispatch_if_needed(res["events"], config=disp_cfg)
                        if disp_res is not None:
                            _on_hermes_done(disp_res)
                        elif skip_reason and skip_reason != "no_events":
                            logger.info("Авто-Hermes пропущен: %s", skip_reason)

                if a.once:
                    break
                sleep_s = max(30, a.interval)
                if bot_active:
                    bot_offset = poll_telegram_until(
                        time.monotonic() + sleep_s,
                        offset=bot_offset,
                        on_offset=_persist_offset,
                    )
                else:
                    time.sleep(sleep_s)
            except KeyboardInterrupt:
                raise
            except Exception:
                logger.exception("Сбой цикла монитора — самовосстановление через %.0fс", err_backoff_s)
                if a.once:
                    raise
                time.sleep(err_backoff_s)
                err_backoff_s = min(err_backoff_s * 2.0, 120.0)
                continue

    if a.loop:
        try:
            with ProcessLock(DEFAULT_LOCK_PATH):
                try:
                    _run_iterations()
                finally:
                    if bg_dispatcher is not None:
                        bg_dispatcher.shutdown()
        except ProcessLockError as exc:
            raise SystemExit(str(exc)) from exc
    else:
        _run_iterations()


if __name__ == "__main__":
    main()
