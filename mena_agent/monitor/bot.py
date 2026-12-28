"""Read-only interactive Telegram Bot commands for Shadow Mode portfolio inspection.

Zero external bot frameworks (pure `httpx` over Telegram Bot API `getUpdates` + `sendMessage`
+ `setMyCommands` + inline keyboard `callback_query`). Strictly read-only against local
`paper_journal.sqlite` + `gifts.sqlite` + registry, and strictly restricted to the single
authorized `TELEGRAM_CHAT_ID`.
"""

from __future__ import annotations

import logging
import os
import time
from fractions import Fraction
from pathlib import Path
from typing import Callable

import httpx

_LOG = logging.getLogger("mena_agent.monitor.bot")

from mena_agent.journal import DEFAULT_PATH as DEFAULT_JOURNAL_PATH
from mena_agent.journal import PaperJournal
from mena_agent.registry import Registry, load as load_registry
from mena_agent.ton.address import AddressError, to_friendly
from mena_agent.tools.gifts.store import DEFAULT_PATH as DEFAULT_GIFTS_PATH
from mena_agent.tools.gifts.store import GiftStore

from .dispatcher import DEFAULT_RUNS_LOG_PATH, format_runs_telegram, recent_runs
from .notify import (
    TELEGRAM_MAX_LEN,
    _esc,
    _fmt_msk,
    _short_price,
    fragment_slug,
    marketplace_links,
    send_telegram_alert,
    split_telegram_html,
)

BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("portfolio", "Сводка портфеля и баланса"),
    ("stats", "Рейтинг стратегий (PnL, ROI/день, Time-Stop)"),
    ("buys", "Открытые покупки (buy)"),
    ("auctions", "Открытые аукционы и Watchlist"),
    ("instant", "Instant Sell биды и kill-switch"),
    ("p2p", "P2P-предложения и обмены"),
    ("closed", "Закрытые сделки и PnL"),
    ("runs", "Последние авто-запуски Hermes"),
    ("help", "Список команд и быстрое меню"),
)

_ACTION_LABEL = {
    "buy": "🏷 Покупка",
    "bid": "🔨 Аукцион",
    "watch_auction": "👀 Watchlist",
    "collection_bid": "⚡ Instant Sell",
    "make_offer": "📩 Оффер",
    "swap": "🔄 Обмен",
    "sell_offer": "📤 Предл. продажи",
}

_STRATEGY_RU = {
    "fast_flip": "⚡ Быстрые флипы",
    "rare_hold": "💎 Редкие / комбо",
    "auction_late": "🔨 Аукционы",
    "auction_instant_arb": "🎯 Аукцион → Instant Sell",
    "instant_sell": "🧲 Instant Sell",
    "p2p_arb": "🤝 P2P / обмены",
}

_OUTCOME_RU = {
    "sold": "✅ Продано",
    "bid_won": "🏆 Выигран",
    "filled": "⚡ Исполнен",
    "outbid": "⚠️ Перебили",
    "offer_accepted": "🤝 Принят",
    "offer_rejected": "❌ Отклонён",
    "expired": "⏳ Истёк",
    "cancelled": "🚫 Отменён",
    "mark_to_market": "📊 Оценка",
}


def main_menu_keyboard() -> dict:
    """Compact inline keyboard for 1-tap navigation between Shadow Mode views."""
    return {
        "inline_keyboard": [
            [
                {"text": "💼 Портфель", "callback_data": "cmd:portfolio"},
                {"text": "📊 Стратегии", "callback_data": "cmd:stats"},
                {"text": "🏷 Покупки", "callback_data": "cmd:buys"},
            ],
            [
                {"text": "🔨 Аукционы", "callback_data": "cmd:auctions"},
                {"text": "⚡ Instant Sell", "callback_data": "cmd:instant"},
                {"text": "🤝 P2P", "callback_data": "cmd:p2p"},
                {"text": "📜 Итоги", "callback_data": "cmd:closed"},
            ],
        ]
    }


def _friendly(addr: str | None) -> str:
    if not addr:
        return "—"
    try:
        return to_friendly(addr, bounceable=True)
    except AddressError:
        return addr


def _resolve_slug(collection_name: str | None, asset_addr: str | None, registry: Registry) -> str | None:
    if asset_addr:
        ce = registry.collection(asset_addr)
        if ce and ce.gift:
            return fragment_slug(ce.alias or ce.name)
    if collection_name:
        ce = registry.collection_by_name(collection_name)
        if ce and ce.gift:
            return fragment_slug(ce.alias or ce.name)
    return None


def _gift_meta(store: GiftStore | None, raw_addr: str | None) -> dict | None:
    if store is None or not raw_addr:
        return None
    try:
        return store.get(raw_addr)
    except Exception:
        return None


def _split_html_blocks(header: str, blocks: list[str], *, max_len: int = TELEGRAM_MAX_LEN - 100) -> list[str]:
    """Pack rendered HTML blocks into Telegram-safe messages without breaking HTML tags (H6)."""
    if not blocks:
        return split_telegram_html(header, max_len=max_len)
    msgs: list[str] = []
    cur = header
    for blk in blocks:
        sep = "\n\n" if cur else ""
        if len(cur) + len(sep) + len(blk) <= max_len:
            cur = cur + sep + blk
        else:
            if cur:
                msgs.extend(split_telegram_html(cur, max_len=max_len))
            if len(blk) <= max_len:
                cur = blk
            else:
                parts = split_telegram_html(blk, max_len=max_len)
                msgs.extend(parts[:-1])
                cur = parts[-1] if parts else ""
    if cur:
        msgs.extend(split_telegram_html(cur, max_len=max_len))
    return msgs


def _short_thesis(thesis: str | None, max_len: int = 135) -> str:
    txt = " ".join((thesis or "").split())
    if len(txt) <= max_len:
        return txt
    return txt[: max_len - 1].rstrip() + "…"


def _floor_map(store: GiftStore | None, registry: Registry | None) -> dict[str, int] | None:
    if store is None:
        return None
    try:
        raw_floors = store.fixed_collection_floors()
    except Exception:
        return None
    if not raw_floors:
        return None
    out: dict[str, int] = {}
    for addr, info in raw_floors.items():
        fl = int(info.get("floor_nano") or 0)
        if fl <= 0:
            continue
        out[addr.lower()] = fl
        if registry is not None:
            ce = registry.collection(addr)
            if ce and ce.name:
                out[ce.name.strip().lower()] = fl
            if ce and ce.alias:
                out[ce.alias.strip().lower()] = fl
    return out or None


def _format_portfolio(
    journal: PaperJournal,
    *,
    store: GiftStore | None = None,
    registry: Registry | None = None,
) -> list[str]:
    rep = journal.portfolio_report(floor_by_collection=_floor_map(store, registry))
    opens = journal.list_decisions(status="open", limit=None)
    counts_by_act: dict[str, int] = {}
    for p in opens:
        a = p["action"]
        counts_by_act[a] = counts_by_act.get(a, 0) + 1

    buys_n = counts_by_act.get("buy", 0)
    bids_n = counts_by_act.get("bid", 0)
    watch_n = counts_by_act.get("watch_auction", 0)
    cb_n = counts_by_act.get("collection_bid", 0)
    p2p_n = counts_by_act.get("make_offer", 0) + counts_by_act.get("swap", 0) + counts_by_act.get("sell_offer", 0)

    eq = float(rep["virtual_equity_gram"])
    free = float(rep["available_cash_gram"])
    free_pct = round(free / eq * 100.0, 1) if eq > 0 else 0.0
    c = rep["counts"]
    roi_txt = f" ({_esc(rep['realized_roi_pct'])})" if rep.get("realized_roi_pct") else ""
    wr_txt = f" · винрейт {_esc(rep['win_rate_pct'])}" if rep.get("win_rate_pct") else ""
    mtm_line = ""
    if rep.get("mtm_equity_gram") and rep.get("mtm_priced_count"):
        tot_b = int(rep["mtm_priced_count"]) + int(rep.get("mtm_unpriced_count") or 0)
        mtm_line = (
            f"\n📊 MTM (по флору {rep['mtm_priced_count']}/{tot_b}): "
            f"<b>{_esc(rep['unrealized_mtm_gram'])} GRAM</b> → капитал <b>{_esc(rep['mtm_equity_gram'])} GRAM</b>"
        )
    stale_n = len(rep.get("stale_positions") or [])
    watch_tail = f" + Watchlist: <b>{watch_n}</b>" if watch_n else ""
    stale_line = f"\n⏳ <b>Требуют уценки / Time-Stop:</b> {stale_n} (смотри <code>/stats</code>)" if stale_n else ""

    lines = [
        "💼 <b>МОЙ ПОРТФЕЛЬ · Shadow Mode</b>",
        "",
        "<blockquote>"
        f"🏦 Капитал: <b>{_esc(rep['virtual_equity_gram'])} GRAM</b> (старт {_esc(rep['starting_bankroll_gram'])})\n"
        f"💵 Свободно: <b>{_esc(rep['available_cash_gram'])} GRAM</b> ({free_pct}%)\n"
        f"🔒 В резерве: <b>{_esc(rep['reserved_in_open_gram'])} GRAM</b>\n"
        f"📈 Реализ. PnL: <b>{_esc(rep['realized_pnl_gram'])} GRAM</b>{roi_txt}{wr_txt}{mtm_line}"
        "</blockquote>",
        "",
        "<b>Открыто позиций:</b> " + str(c["open"]),
        f"• 🏷 Покупки (<code>/buys</code>): <b>{buys_n}</b>",
        f"• 🔨 Аукционы (<code>/auctions</code>): <b>{bids_n}</b>{watch_tail}",
        f"• ⚡ Instant Sell (<code>/instant</code>): <b>{cb_n}</b>",
        f"• 🤝 P2P офферы/обмены (<code>/p2p</code>): <b>{p2p_n}</b>",
        f"• 📊 Рейтинг стратегий: <code>/stats</code>{stale_line}",
        "",
        f"<i>Закрыто: {c['closed']} (плюс {c['wins']}, минус {c['losses']}) · пропущено: {c['skipped']} · уроков L2: {c['active_lessons']}</i>",
    ]
    return ["\n".join(lines)]


def _format_stats(
    journal: PaperJournal,
    *,
    store: GiftStore | None,
    registry: Registry,
) -> list[str]:
    by_strat, stale_pos = journal.strategy_analytics()
    title = "📊 <b>РЕЙТИНГ СТРАТЕГИЙ · A/B Shadow Mode</b>"
    if not by_strat:
        return [f"{title}\n\n<i>Сделок пока нет.</i>"]

    rows = [f"{'Стратегия':<13} {'Отк':>3} {'Зак':>3} {'PnL':>6} {'ROI/д':>6}"]
    rows.append("─" * 35)
    _short_strat = {"auction_instant_arb": "auc_inst_arb"}
    cards: list[str] = []
    for st in by_strat:
        s = st["strategy"]
        s_col = _short_strat.get(s, s)[:13]
        pnl_s = _short_price(st["realized_pnl_gram"])
        rpd = f"{st['roi_per_day_pct']:+.1f}%" if st.get("roi_per_day_pct") is not None else "—"
        rows.append(f"{s_col:<13} {st['open_count']:>3} {st['closed_count']:>3} {pnl_s:>6} {rpd:>6}")

        label = _STRATEGY_RU.get(s, s)
        wr = st.get("win_rate_pct") or "—"
        hold = f"{st['avg_hold_days']}д" if st.get("avg_hold_days") is not None else "—"
        roi = f"{st['avg_roi_pct']:+.1f}%" if st.get("avg_roi_pct") is not None else "—"
        watch_s = f" · 👀 watch: {st['watch_count']}" if st.get("watch_count") else ""
        stale_s = f" · ⏳ висяков: <b>{st['stale_open']}</b>" if st.get("stale_open") else ""
        stat_line = f"\n⚠️ <i>{_esc(st['stat_note'])}</i>" if st.get("stat_note") else ""
        cards.append(
            "<blockquote>"
            f"<b>{_esc(label)}</b> (<code>{_esc(s)}</code>)\n"
            f"📂 Откр: <b>{st['open_count']}</b>{watch_s} · Закр: <b>{st['closed_count']}</b> "
            f"(+{st['wins']}/−{st['losses']}) · WR: <b>{_esc(wr)}</b>\n"
            f"💰 Резерв: <b>{_short_price(st['reserved_gram'])} GRAM</b> · PnL: <b>{_esc(st['realized_pnl_gram'])} GRAM</b>\n"
            f"⏱ Сред. ROI: <b>{roi}</b> · срок: <b>{hold}</b> · скорость: <b>{rpd}</b>{stale_s}{stat_line}"
            "</blockquote>"
        )

    header = title + "\n<pre>" + _esc("\n".join(rows)) + "</pre>"
    blocks = list(cards)
    if stale_pos:
        st_lines = [f"⏳ <b>Висяки (уценка / Time-Stop): {len(stale_pos)}</b>"]
        for sp in stale_pos[:8]:
            raw_a = sp.get("asset_address")
            eq = _friendly(raw_a)
            meta = _gift_meta(store, raw_a)
            num = meta.get("number") if meta else None
            slug = _resolve_slug(sp.get("collection"), None, registry)
            badge = "🔴 TIME-STOP" if sp["stage"] == "time_stop" else "🟡 Уценка"
            num_t = f" #{num}" if num is not None else ""
            lnk = marketplace_links(eq, marketplace=sp.get("marketplace"), slug=slug, number=num)
            st_lines.append(
                f"• {badge} <b>#{sp['id']} {_esc(sp.get('collection') or '—')}{_esc(num_t)}</b> "
                f"({sp['age_days']}д · <code>{_esc(sp['strategy'])}</code>): вход <b>{_short_price(sp['entry_gram'])}</b>"
                + (f" → {_short_price(sp['target_exit_gram'])}" if sp.get("target_exit_gram") else "")
                + (f"\n  {lnk}" if lnk else "")
            )
        blocks.append("<blockquote>" + "\n".join(st_lines) + "</blockquote>")
    return _split_html_blocks(header, blocks)


def _format_nft_positions(
    positions: list[dict],
    *,
    title: str,
    empty_text: str,
    store: GiftStore | None,
    registry: Registry,
    show_action_badge: bool = False,
    entry_label: str = "Вход",
) -> list[str]:
    if not positions:
        return [f"{title}\n\n<i>{empty_text}</i>"]
    header = f"{title} (<b>{len(positions)}</b>)"
    blocks: list[str] = []
    for p in positions:
        raw_addr = p.get("asset_address")
        nft_eq = _friendly(raw_addr)
        coll = p.get("collection") or "—"
        mp = p.get("marketplace") or "—"
        meta = _gift_meta(store, raw_addr)
        num = meta.get("number") if meta else None
        slug = _resolve_slug(coll, None, registry)
        num_txt = f" #{num}" if num is not None else ""
        badge = f"{_ACTION_LABEL.get(p['action'], p['action'])} · " if show_action_badge else ""

        card_lines = [
            f"<b>#{p['id']} · {badge}{_esc(coll)}{_esc(num_txt)}</b> · <code>{_esc(mp)}</code>",
        ]
        target = p.get("target_exit_gram")
        target_txt = f" → цель <b>{_short_price(target)} GRAM</b>" if target else ""
        card_lines.append(f"💰 {entry_label}: <b>{_short_price(p['entry_gram'])} GRAM</b>{target_txt}")

        if meta:
            traits = " / ".join(x for x in (meta.get("model"), meta.get("backdrop"), meta.get("symbol")) if x)
            if traits:
                card_lines.append(f"🎨 <i>{_esc(traits)}</i>")
        if p.get("created_at"):
            card_lines.append(f"🕒 {_fmt_msk(p['created_at'])}")
        if p["action"] in ("bid", "watch_auction", "make_offer", "swap", "sell_offer") and p.get("thesis"):
            card_lines.append(f"📝 {_esc(_short_thesis(p['thesis'], 120))}")
        if links := marketplace_links(nft_eq, marketplace=mp, slug=slug, number=num, is_collection=False):
            card_lines.append(links)
        if nft_eq != "—":
            card_lines.append(f"<code>{_esc(nft_eq)}</code>")
        blocks.append("<blockquote>" + "\n".join(card_lines) + "</blockquote>")
    return _split_html_blocks(header, blocks)


def _format_instant_bids(
    positions: list[dict],
    *,
    store: GiftStore | None,
    registry: Registry,
) -> list[str]:
    title = "⚡ <b>ОТКРЫТЫЕ INSTANT SELL БИДЫ</b>"
    if not positions:
        return [f"{title}\n\n<i>Активных collection_bid сейчас нет.</i>"]
    floors = store.fixed_collection_floors() if store is not None else {}
    header = f"{title} (<b>{len(positions)}</b>)"
    blocks: list[str] = []
    for p in positions:
        raw_coll = p.get("asset_address")
        coll_eq = _friendly(raw_coll)
        coll = p.get("collection") or "—"
        mp = p.get("marketplace") or "Getgems"
        slug = _resolve_slug(coll, raw_coll, registry)

        bid_f = Fraction(str(p["entry_gram"]))
        kill_f = bid_f * Fraction(108, 100)
        fl_info = floors.get(raw_coll) if raw_coll else None
        fl_txt = ""
        if fl_info and fl_info.get("floor_nano"):
            fl_gram = float(fl_info["floor_nano"]) / 1e9
            buf_pct = round((fl_gram - float(bid_f)) / fl_gram * 100.0, 1) if fl_gram > 0 else 0.0
            fl_txt = f"\n📊 Текущий фикс-флор: <b>{_short_price(fl_gram)} GRAM</b> (запас {buf_pct:+.1f}%)"

        target = p.get("target_exit_gram")
        target_txt = f" → цель <b>{_short_price(target)} GRAM</b>" if target else ""
        card_lines = [
            f"<b>#{p['id']} · {_esc(coll)}</b> · <code>{_esc(mp)}</code>",
            f"💰 Бид: <b>{_esc(p['entry_gram'])} GRAM</b>{target_txt}",
            f"🛡 Kill-Switch (≤ +8%): <b>{float(kill_f):.2f} GRAM</b>{fl_txt}",
        ]
        if p.get("created_at"):
            card_lines.append(f"🕒 {_fmt_msk(p['created_at'])}")
        if links := marketplace_links(coll_eq, marketplace=mp, slug=slug, is_collection=True):
            card_lines.append(links)
        if coll_eq != "—":
            card_lines.append(f"<code>{_esc(coll_eq)}</code>")
        blocks.append("<blockquote>" + "\n".join(card_lines) + "</blockquote>")
    return _split_html_blocks(header, blocks)


def _format_closed(journal: PaperJournal, registry: Registry, *, limit: int = 12) -> list[str]:
    closed = journal.list_decisions(status="closed", limit=limit)
    title = "📜 <b>ЗАКРЫТЫЕ СДЕЛКИ</b>"
    if not closed:
        return [f"{title}\n\n<i>Закрытых позиций пока нет.</i>"]
    header = f"{title} (последние <b>{len(closed)}</b>)"
    blocks: list[str] = []
    for p in closed:
        out_label = _OUTCOME_RU.get(p.get("outcome") or "", p.get("outcome") or "—")
        coll = p.get("collection") or "—"
        pnl = p.get("pnl_gram") or "0"
        ex = p.get("exit_gram")
        ex_txt = f" → выход <b>{_short_price(ex)} GRAM</b>" if ex else ""
        lines = [
            f"<b>#{p['id']} · {_esc(out_label)} · {_esc(coll)}</b> (<code>{_esc(p['action'])}</code>)",
            f"💰 Вход: <b>{_short_price(p['entry_gram'])} GRAM</b>{ex_txt} · PnL: <b>{_esc(pnl)} GRAM</b>",
        ]
        if p.get("closed_at"):
            lines.append(f"🕒 {_fmt_msk(p['closed_at'])}")
        if p.get("close_notes"):
            lines.append(f"📝 {_esc(_short_thesis(p['close_notes'], 120))}")
        if p.get("asset_address"):
            eq = _friendly(p["asset_address"])
            slug = _resolve_slug(coll, p["asset_address"] if p["action"] == "collection_bid" else None, registry)
            lines.append(
                marketplace_links(
                    eq,
                    marketplace=p.get("marketplace"),
                    slug=slug,
                    is_collection=(p["action"] == "collection_bid"),
                )
            )
        blocks.append("<blockquote>" + "\n".join(lines) + "</blockquote>")
    return _split_html_blocks(header, blocks)


def _format_help() -> list[str]:
    lines = [
        "🤖 <b>Shadow Mode Bot · Команды портфеля</b>",
        "",
        "• <code>/portfolio</code> — сводка баланса, PnL и каналов",
        "• <code>/stats</code> — сравнение стратегий (PnL, ROI/день, Time-Stop)",
        "• <code>/buys</code> — все открытые покупки с ссылками на маркеты",
        "• <code>/auctions</code> — открытые аукционы и Watchlist",
        "• <code>/instant</code> — Instant Sell биды, флор и kill-switch",
        "• <code>/p2p</code> — P2P-офферы, обмены и предложения продажи",
        "• <code>/closed</code> — закрытые сделки и история PnL",
        "• <code>/runs</code> — последние авто-запуски Hermes",
        "",
        "<i>Только чтение (Shadow Mode) · нажимай кнопки ниже для быстрого перехода:</i>",
    ]
    return ["\n".join(lines)]


def handle_bot_command(
    command_text: str,
    *,
    journal: PaperJournal | None = None,
    store: GiftStore | None = None,
    registry: Registry | None = None,
    journal_path: Path | str = DEFAULT_JOURNAL_PATH,
    gifts_path: Path | str = DEFAULT_GIFTS_PATH,
) -> tuple[list[str], dict]:
    """Render `(html_messages, reply_markup)` for a slash command or callback key (pure local read)."""
    raw = (command_text or "").strip()
    if raw.startswith("cmd:"):
        cmd = raw[4:].strip().lower()
    else:
        token = raw.split()[0] if raw else ""
        cmd = token.lstrip("/").split("@")[0].lower()

    reg = registry or load_registry()
    own_j = journal is None
    j = journal or PaperJournal(journal_path)
    own_s = False
    s = store
    if s is None and Path(gifts_path).exists():
        try:
            s = GiftStore(Path(gifts_path))
            own_s = True
        except Exception:
            s = None

    try:
        kb = main_menu_keyboard()
        if cmd in ("", "start", "help", "menu"):
            return _format_help(), kb
        if cmd in ("portfolio", "status", "p", "balance"):
            return _format_portfolio(j, store=s, registry=reg), kb
        if cmd in ("stats", "strategies", "strategy", "ab"):
            return _format_stats(j, store=s, registry=reg), kb

        opens = j.list_decisions(status="open", limit=None)
        if cmd in ("buys", "buy"):
            buys = [p for p in opens if p["action"] == "buy"]
            return _format_nft_positions(
                buys,
                title="🏷 <b>ОТКРЫТЫЕ ПОКУПКИ (BUY)</b>",
                empty_text="Открытых покупок сейчас нет.",
                store=s,
                registry=reg,
                entry_label="Вход",
            ), kb
        if cmd in ("auctions", "auction", "bids", "bid", "watchlist"):
            bids = [p for p in opens if p["action"] in ("bid", "watch_auction")]
            return _format_nft_positions(
                bids,
                title="🔨 <b>АУКЦИОНЫ И WATCHLIST</b>",
                empty_text="Активных ставок и аукционов в Watchlist сейчас нет.",
                store=s,
                registry=reg,
                show_action_badge=True,
                entry_label="Потолок max_bid",
            ), kb
        if cmd in ("instant", "is", "collection_bids", "offers"):
            cbs = [p for p in opens if p["action"] == "collection_bid"]
            return _format_instant_bids(cbs, store=s, registry=reg), kb
        if cmd in ("p2p", "swaps"):
            p2ps = [p for p in opens if p["action"] in ("make_offer", "swap", "sell_offer")]
            return _format_nft_positions(
                p2ps,
                title="🤝 <b>ОТКРЫТЫЕ P2P-ПРЕДЛОЖЕНИЯ</b>",
                empty_text="Открытых P2P-предложений сейчас нет.",
                store=s,
                registry=reg,
                show_action_badge=True,
                entry_label="Цена",
            ), kb
        if cmd in ("closed", "history", "pnl"):
            return _format_closed(j, reg), kb
        if cmd in ("runs", "hermes", "auto"):
            return format_runs_telegram(recent_runs(DEFAULT_RUNS_LOG_PATH, limit=5)), kb

        return [
            f"Неизвестная команда <code>/{_esc(cmd)}</code>.\nДоступно: "
            "<code>/portfolio</code>, <code>/stats</code>, <code>/buys</code>, <code>/auctions</code>, "
            "<code>/instant</code>, <code>/p2p</code>, <code>/closed</code>, <code>/runs</code>, <code>/help</code>."
        ], kb
    finally:
        if own_j:
            j.close()
        if own_s and s is not None:
            s.close()


def register_bot_commands(
    *,
    bot_token: str | None = None,
    client: httpx.Client | None = None,
    timeout: float = 10.0,
) -> tuple[bool, str | None]:
    """Register slash commands in Telegram's native Menu button via `setMyCommands`."""
    tok = (bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if not tok:
        return False, None
    url = f"https://api.telegram.org/bot{tok}/setMyCommands"
    payload = {"commands": [{"command": c, "description": d} for c, d in BOT_COMMANDS]}
    own = client is None
    hc = client or httpx.Client(timeout=timeout)
    try:
        resp = hc.post(url, json=payload)
        if resp.status_code != 200:
            return False, f"Telegram HTTP {resp.status_code}"
        body = resp.json()
        if not body.get("ok"):
            return False, f"Telegram API: {str(body.get('description') or 'unknown')[:100]}"
        return True, None
    except (httpx.HTTPError, ValueError) as exc:
        return False, f"Telegram setMyCommands: {type(exc).__name__}"
    finally:
        if own:
            hc.close()


def _answer_callback(hc: httpx.Client, tok: str, callback_id: str) -> None:
    try:
        hc.post(f"https://api.telegram.org/bot{tok}/answerCallbackQuery", json={"callback_query_id": callback_id})
    except httpx.HTTPError:
        pass


def poll_telegram_commands_once(
    *,
    offset: int | None = None,
    poll_timeout: int = 15,
    bot_token: str | None = None,
    chat_id: str | None = None,
    user_id: str | None = None,
    journal_path: Path | str = DEFAULT_JOURNAL_PATH,
    gifts_path: Path | str = DEFAULT_GIFTS_PATH,
    registry: Registry | None = None,
    client: httpx.Client | None = None,
) -> tuple[int | None, int, str | None]:
    """Execute one `getUpdates` poll, answer authorized commands/buttons, return `(next_offset, handled, error)`."""
    tok = (bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    auth_cid = (chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    auth_uid = (user_id if user_id is not None else os.getenv("TELEGRAM_USER_ID") or "").strip()
    if not tok or not auth_cid:
        return offset, 0, None

    params: dict = {
        "timeout": max(0, int(poll_timeout)),
        "allowed_updates": ["message", "callback_query"],
    }
    if offset is not None:
        params["offset"] = int(offset)

    own = client is None
    hc = client or httpx.Client(timeout=max(10.0, float(poll_timeout) + 10.0))
    handled = 0
    next_offset = offset
    try:
        resp = hc.post(f"https://api.telegram.org/bot{tok}/getUpdates", json=params)
        if resp.status_code != 200:
            return next_offset, 0, f"Telegram getUpdates HTTP {resp.status_code}"
        body = resp.json()
        if not body.get("ok"):
            return next_offset, 0, f"Telegram getUpdates: {str(body.get('description') or 'unknown')[:100]}"
        updates = body.get("result") or []
        for upd in updates:
            uid = upd.get("update_id")
            if isinstance(uid, int):
                next_offset = uid + 1

            cmd_text: str | None = None
            src_chat: str | None = None
            src_chat_type: str | None = None
            src_user: str | None = None
            cb_id: str | None = None

            if msg := upd.get("message"):
                chat_obj = msg.get("chat") or {}
                src_chat = str(chat_obj.get("id") or "")
                src_chat_type = str(chat_obj.get("type") or "")
                from_obj = msg.get("from")
                if isinstance(from_obj, dict) and from_obj.get("id") is not None:
                    src_user = str(from_obj["id"])
                txt = (msg.get("text") or "").strip()
                if txt.startswith("/"):
                    cmd_text = txt
            elif cb := upd.get("callback_query"):
                cb_id = str(cb.get("id") or "")
                chat_obj = (cb.get("message") or {}).get("chat") or {}
                src_chat = str(chat_obj.get("id") or "")
                src_chat_type = str(chat_obj.get("type") or "")
                from_obj = cb.get("from")
                if isinstance(from_obj, dict) and from_obj.get("id") is not None:
                    src_user = str(from_obj["id"])
                data = str(cb.get("data") or "").strip()
                if data.startswith("cmd:"):
                    cmd_text = data

            # Strictly ignore unauthorized chats AND unauthorized senders (fail-closed, L5)
            if src_chat != auth_cid:
                continue
            if auth_uid:
                if src_user != auth_uid:
                    continue
            elif src_chat_type == "private" or auth_cid.isdigit():
                if src_user != auth_cid:
                    continue
            if cb_id:
                _answer_callback(hc, tok, cb_id)
            if not cmd_text:
                continue

            try:
                reply_msgs, kb = handle_bot_command(
                    cmd_text,
                    journal_path=journal_path,
                    gifts_path=gifts_path,
                    registry=registry,
                )
                for idx, rmsg in enumerate(reply_msgs):
                    send_telegram_alert(
                        rmsg,
                        parse_mode="HTML",
                        reply_markup=(kb if idx == len(reply_msgs) - 1 else None),
                        bot_token=tok,
                        chat_id=auth_cid,
                        client=hc,
                    )
                handled += 1
            except Exception:
                # Isolate per-update failures so next_offset still advances past poison-pill commands
                _LOG.exception("Telegram command handler failed for %r", cmd_text)
        return next_offset, handled, None
    except (httpx.HTTPError, ValueError) as exc:
        return next_offset, handled, f"Telegram poll: {type(exc).__name__}"
    finally:
        if own:
            hc.close()


def poll_telegram_until(
    deadline_monotonic: float,
    *,
    offset: int | None = None,
    bot_token: str | None = None,
    chat_id: str | None = None,
    user_id: str | None = None,
    journal_path: Path | str = DEFAULT_JOURNAL_PATH,
    gifts_path: Path | str = DEFAULT_GIFTS_PATH,
    registry: Registry | None = None,
    on_offset: Callable[[int], None] | None = None,
) -> int | None:
    """Block until `deadline_monotonic`, answering Telegram commands interactively in real time."""
    reg = registry or load_registry()
    with httpx.Client(timeout=25.0) as hc:
        while True:
            rem = deadline_monotonic - time.monotonic()
            if rem <= 0:
                return offset
            wait_s = min(15, max(1, int(rem)))
            prev_offset = offset
            offset, _handled, err = poll_telegram_commands_once(
                offset=offset,
                poll_timeout=wait_s,
                bot_token=bot_token,
                chat_id=chat_id,
                user_id=user_id,
                journal_path=journal_path,
                gifts_path=gifts_path,
                registry=reg,
                client=hc,
            )
            if on_offset is not None and offset is not None and offset != prev_offset:
                try:
                    on_offset(offset)
                except Exception:
                    _LOG.exception("Failed to persist Telegram bot_offset=%s", offset)
            if err:
                # Brief backoff on transient network hiccup so we never spin CPU
                time.sleep(min(5.0, max(0.5, deadline_monotonic - time.monotonic())))
