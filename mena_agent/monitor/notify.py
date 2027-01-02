"""Optional Telegram Bot API rich HTML notifications for the Shadow Mode monitor.

Uses Telegram Bot API HTML formatting (`parse_mode="HTML"`):
- Separate messages for **MY PORTFOLIO** events vs **NEW MARKET CANDIDATES** (never mixed!).
- Compact mobile-friendly `<pre>` summary tables (~42 chars wide) for instant scanning.
- Native `<blockquote>` cards for portfolio items and `<blockquote expandable>` collapsible
  cards for detailed market candidates with clickable Tonviewer/Getgems links and tap-to-copy
  full `<code>EQ…</code>` TON addresses.

Opt-in via `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env`.
Never logs or echoes the bot token in errors, and never crashes the monitor loop.
"""

from __future__ import annotations

import html
import os
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import httpx

from mena_agent.registry import load as load_registry

TELEGRAM_MAX_LEN = 3900
_MSK = timezone(timedelta(hours=3))
_SLUG_RE = re.compile(r"[^a-z0-9]")


@lru_cache(maxsize=1)
def _gift_collections_count() -> int:
    try:
        return sum(1 for c in load_registry().collections.values() if c.gift)
    except Exception:
        return 126

PORTFOLIO_EVENT_KINDS = frozenset({
    "AUCTION_ENDING_SOON",
    "AUCTION_WON",
    "AUCTION_OUTBID",
    "AUCTION_CANCELED",
    "AUCTION_ENDED_NO_SALE",
    "BUY_LISTING_SOLD",
    "BUY_LISTING_DELISTED",
    "SYNTHETIC_EXIT_REACHED",
    "P2P_OWNER_CHANGED",
    "P2P_NFT_LISTED",
    "PORTFOLIO_FLOOR_DROP",
    "COLLECTION_BID_KILL_SWITCH",
    "COLLECTION_BID_FILLED",
    "WATCH_AUCTION_WINDOW",
    "POSITION_TIME_STOP",
})

_HTML_TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)([^>]*)>")
_HTML_ENTITY_RE = re.compile(r"&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);")


def _strip_html(text: str) -> str:
    """Strip Telegram HTML tags and unescape entities for safe plain-text fallback."""
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _safe_text_split_pos(seg: str, budget: int) -> int:
    """Choose a clean split index <= budget in a plain text segment without cutting HTML entities.

    Returns 0 if an entity at index 0 does not fit inside `budget` so the caller can flush first.
    """
    if len(seg) <= budget:
        return len(seg)
    if budget <= 0:
        return 0
    # Avoid cutting inside an HTML entity like &lt; or &#123;
    cut = budget
    amp = seg.rfind("&", max(0, cut - 12), cut)
    if amp != -1:
        semi = seg.find(";", amp, min(len(seg), amp + 14))
        if semi == -1 or semi >= cut:
            cut = amp
    if cut <= 0:
        return 0
    # Prefer natural line or word boundaries when reasonably close to budget
    min_pref = max(1, cut // 2)
    for sep in ("\n\n", "\n", " "):
        idx = seg.rfind(sep, min_pref, cut)
        if idx > 0:
            return idx + len(sep)
    return cut


def split_telegram_html(text: str, *, max_len: int = TELEGRAM_MAX_LEN) -> list[str]:
    """Split a Telegram HTML message into balanced non-empty chunks <= `max_len` without cutting mid-tag."""
    if not text:
        return [""]
    if len(text) <= max_len:
        return [text]

    # Tokenize into alternating plain-text and HTML-tag pieces
    tokens: list[tuple[bool, str, str, bool]] = []  # (is_tag, raw, tag_name, is_closing)
    pos = 0
    for m in _HTML_TAG_RE.finditer(text):
        if m.start() > pos:
            tokens.append((False, text[pos : m.start()], "", False))
        tokens.append((True, m.group(0), m.group(2).lower(), bool(m.group(1))))
        pos = m.end()
    if pos < len(text):
        tokens.append((False, text[pos:], "", False))

    chunks: list[str] = []
    stack: list[tuple[str, str]] = []  # (tag_name, open_tag_raw)
    buf: list[str] = []
    buf_len = 0
    has_text = False

    def _close_str(st: list[tuple[str, str]]) -> str:
        return "".join(f"</{name}>" for name, _ in reversed(st))

    def _open_str(st: list[tuple[str, str]]) -> str:
        return "".join(raw for _, raw in st)

    def _flush() -> None:
        nonlocal buf, buf_len, has_text
        if has_text and buf:
            body = "".join(buf) + _close_str(stack)
            if _strip_html(body).strip():
                chunks.append(body)
        reopen = _open_str(stack)
        buf = [reopen] if reopen else []
        buf_len = len(reopen)
        has_text = False

    for is_tag, raw, tag_name, is_closing in tokens:
        if is_tag:
            if is_closing:
                # Closing an open stacked tag replaces its planned closer in _close_str(stack),
                # so total chunk length NEVER grows — never flush prematurely before a closing tag!
                matched_idx = None
                for idx in range(len(stack) - 1, -1, -1):
                    if stack[idx][0] == tag_name:
                        matched_idx = idx
                        break
                if matched_idx is not None:
                    buf.append(raw)
                    buf_len += len(raw)
                    del stack[matched_idx]
                # Never emit stray unmatched closing tags (e.g. if an oversized opener was skipped)
            else:
                next_close_len = len(_close_str(stack)) + len(tag_name) + 3
                if buf_len + len(raw) + next_close_len > max_len and (has_text or buf_len > len(_open_str(stack))):
                    _flush()
                # Guard: if tag wrapper alone would exceed max_len, drop the tag rather than overflowing
                if buf_len + len(raw) + len(_close_str(stack)) + len(tag_name) + 3 >= max_len:
                    continue
                buf.append(raw)
                buf_len += len(raw)
                stack.append((tag_name, raw))
        else:
            rem = raw
            while rem:
                close_len = len(_close_str(stack))
                avail = max_len - buf_len - close_len
                if avail <= 0:
                    if has_text or buf_len > len(_open_str(stack)):
                        _flush()
                        avail = max_len - buf_len - len(_close_str(stack))
                    if avail <= 0:
                        # Degenerate tag overhead >= max_len: reset stack and emit plain escaped text cleanly
                        stack.clear()
                        buf = []
                        buf_len = 0
                        has_text = False
                        avail = max_len
                if len(rem) <= avail:
                    buf.append(rem)
                    buf_len += len(rem)
                    if rem.strip():
                        has_text = True
                    rem = ""
                else:
                    cut = _safe_text_split_pos(rem, avail)
                    if cut <= 0:
                        if has_text:
                            _flush()
                            continue
                        # Already at chunk start and a single entity still exceeds avail -> hard cut safely
                        cut = min(len(rem), max(1, avail))
                    part = rem[:cut]
                    rem = rem[cut:]
                    buf.append(part)
                    buf_len += len(part)
                    if part.strip():
                        has_text = True
                    _flush()

    if has_text and buf:
        body = "".join(buf) + _close_str(stack)
        if _strip_html(body).strip():
            chunks.append(body)
    if chunks:
        return chunks
    plain = _strip_html(text)
    return [plain[i : i + max_len] for i in range(0, len(plain), max_len)] or [""]


def _esc(val: object) -> str:
    return html.escape(str(val) if val is not None else "", quote=False)


def _esc_attr(val: object) -> str:
    return html.escape(str(val) if val is not None else "", quote=True)


def _fmt_msk(ts_iso: str | None) -> str:
    if not ts_iso:
        return "—"
    try:
        dt = datetime.fromisoformat(ts_iso.replace("Z", "+00:00")).astimezone(_MSK)
        return dt.strftime("%d.%m %H:%M MSK")
    except ValueError:
        return ts_iso[:16].replace("T", " ")


def _short_price(val: object) -> str:
    """Format GRAM numbers cleanly for compact mobile tables (avoid 31.500000009)."""
    if val is None:
        return "—"
    try:
        f = float(str(val))
    except ValueError:
        return str(val)[:6]
    if f >= 100:
        return f"{f:.0f}"
    if abs(f - round(f)) < 0.05:
        return f"{round(f):.0f}"
    return f"{f:.1f}"


def _short_lot(collection: str | None, number: object, max_len: int = 16) -> str:
    num_txt = f" #{number}" if number is not None else ""
    base = (collection or "NFT").strip()
    avail = max(4, max_len - len(num_txt))
    if len(base) > avail:
        base = base[: avail - 1].rstrip() + "…"
    return f"{base}{num_txt}"


def fragment_slug(name_or_alias: str | None) -> str | None:
    """Convert a Telegram Gift singular alias (e.g. 'Witch Hat', 'B-Day Candle') into a Fragment URL slug."""
    if not name_or_alias:
        return None
    slug = _SLUG_RE.sub("", name_or_alias.strip().lower())
    return slug or None


def marketplace_links(
    addr_eq: str | None,
    *,
    marketplace: str | None = None,
    slug: str | None = None,
    number: object = None,
    is_collection: bool = False,
) -> str:
    """Build clickable HTML links prioritizing the actual marketplace where the lot/collection trades."""
    if not addr_eq or addr_eq == "—":
        return ""
    e = _esc_attr(addr_eq)
    mp = (marketplace or "").strip().lower()

    if is_collection:
        gg = f'<a href="https://getgems.io/collection/{e}">Getgems</a>'
        ma = f'<a href="https://marketapp.org/collection/{e}">Marketapp</a>'
        fr = f'<a href="https://fragment.com/gifts/{_esc_attr(slug)}">Fragment</a>' if slug else None
        tv = f'<a href="https://tonviewer.com/{e}">Tonviewer</a>'
        if mp == "marketapp":
            order = [ma, gg, fr, tv]
        elif mp == "fragment":
            order = [fr, gg, ma, tv]
        else:
            order = [gg, fr, ma, tv]
        return "🔗 " + " · ".join(x for x in order if x)

    gg = f'<a href="https://getgems.io/nft/{e}">Getgems</a>'
    ma = f'<a href="https://marketapp.org/nft/{e}">Marketapp</a>'
    fr = (
        f'<a href="https://fragment.com/gift/{_esc_attr(slug)}-{_esc_attr(number)}">Fragment</a>'
        if slug and number is not None
        else None
    )
    tv = f'<a href="https://tonviewer.com/{e}">Tonviewer</a>'
    if mp == "fragment":
        order = [fr, gg, ma, tv]
    elif mp == "marketapp":
        order = [ma, fr, gg, tv]
    elif mp == "getgems":
        order = [gg, fr, ma, tv]
    else:
        order = [fr, gg, ma, tv] if fr else [gg, ma, tv]
    return "🔗 " + " · ".join(x for x in order if x)


def _links_line(
    nft: str | None,
    *,
    marketplace: str | None = None,
    slug: str | None = None,
    number: object = None,
) -> str:
    return marketplace_links(nft, marketplace=marketplace, slug=slug, number=number, is_collection=False)


def _render_portfolio_card(ev) -> str:
    d = ev.data or {}
    did = f"#{ev.decision_id}" if ev.decision_id is not None else ""
    coll = _esc(ev.collection or "—")
    nft = ev.nft
    links = _links_line(
        nft,
        marketplace=d.get("marketplace"),
        slug=d.get("fragment_slug"),
        number=d.get("number"),
    )
    addr_line = f"<code>{_esc(nft)}</code>" if nft else ""

    if ev.kind == "AUCTION_ENDING_SOON":
        head = f"⏰ <b>Скоро финал аукциона · {did} {coll}</b>"
        body = [
            f"⏳ Осталось: <b>~{_esc(d.get('minutes_left', '?'))} мин</b>",
            f"💰 Текущая: <b>{_short_price(d.get('last_bid_gram'))}</b> · мин. след.: <b>{_short_price(d.get('min_next_gram'))} GRAM</b>",
            f"🎯 Наш потолок: <b>{_short_price(d.get('max_bid_gram'))} GRAM</b>",
        ]
    elif ev.kind == "AUCTION_WON":
        head = f"🏆 <b>Выигран аукцион · {did} {coll}</b>"
        settled = (
            f" · переведён в покупку (в кэш +{_short_price(d.get('released_gram'))})"
            if d.get("auto_settled") else ""
        )
        body = [
            f"✅ Цена победы: <b>{_short_price(d.get('win_gram'))} GRAM</b> (потолок {_short_price(d.get('max_bid_gram'))}){_esc(settled)}",
        ]
        if d.get("time"):
            body.append(f"🕒 {_fmt_msk(d.get('time'))}")
    elif ev.kind == "AUCTION_OUTBID":
        head = f"⚠️ <b>Перебили ставку (outbid) · {did} {coll}</b>"
        cur = d.get("final_gram") or d.get("min_next_gram")
        settled = " · кэш возвращён" if d.get("auto_settled") else ""
        body = [
            f"📈 Ставка: <b>{_short_price(cur)} GRAM</b> &gt; наш потолок <b>{_short_price(d.get('max_bid_gram'))} GRAM</b>{_esc(settled)}",
        ]
    elif ev.kind == "BUY_LISTING_SOLD":
        head = f"💸 <b>Купили лот из портфеля · {did} {coll}</b>"
        mp = _esc(d.get("marketplace") or "—")
        body = [
            f"📥 Наш вход: <b>{_short_price(d.get('entry_gram'))} GRAM</b> → продан за <b>{_short_price(d.get('last_sale_gram'))} GRAM</b> ({mp})",
        ]
        if d.get("sale_time"):
            body.append(f"🕒 {_fmt_msk(d.get('sale_time'))}")
    elif ev.kind == "SYNTHETIC_EXIT_REACHED":
        src = str(d.get("source") or "collection_floor")
        tier = _esc(str(d.get("liquidity_tier") or "—").upper())
        if src == "instant_sell_bid":
            mp_is = _esc(d.get("instant_sell_marketplace") or "Getgems")
            pnl_s = str(d.get("est_pnl_gram") or "—")
            pnl_pref = "+" if pnl_s[:1].isdigit() else ""
            head = f"⚡ <b>Мгновенный выход в Instant Sell · {did} {coll}</b>"
            body = [
                f"💎 Живой бид ({mp_is}): <b>{_short_price(d.get('exit_gram') or d.get('floor_gram'))} GRAM</b> "
                f"(нетто <b>{_short_price(d.get('est_net_exit_gram'))}</b>, комиссия <b>{_esc(d.get('est_fee_gram') or '—')} GRAM</b>)",
                f"💰 Вход: <b>{_short_price(d.get('entry_gram'))}</b> → оценка нетто PnL: <b>{pnl_pref}{_esc(pnl_s)} GRAM</b>",
            ]
            if is_c := d.get("instant_sell_contract"):
                body.append(f"📄 Контракт бида: <code>{_esc(is_c)}</code>")
            body.append("💡 Бид пополнен и открыт прямо сейчас — можно честно зафиксировать выход по цене бида.")
        elif src == "trait_floor_confirmed":
            dk = _esc(d.get("driver_kind") or "trait")
            dv = _esc(d.get("driver_value") or "—")
            head = f"🎯 <b>Достигнута цель по драйверу (подтверждено после входа) · {did} {coll}</b>"
            post_txt = (
                f" · после входа: <b>{_short_price(d.get('post_entry_sale_gram'))} GRAM</b>"
                if d.get("post_entry_sale_gram") else ""
            )
            body = [
                f"📈 2-й лот <code>{dk}={dv}</code> ({_esc(d.get('driver_peers_on_sale', '—'))} шт.): "
                f"<b>{_short_price(d.get('floor_gram'))} GRAM</b> ≥ цель <b>{_short_price(d.get('target_exit_gram'))} GRAM</b>",
                f"✅ 30д ончейн-продажи: <b>{_esc(d.get('driver_sales_30d_count', '—'))}</b> сд., "
                f"медиана <b>{_short_price(d.get('driver_sales_30d_median_gram'))} GRAM</b>{post_txt}",
                f"💰 Вход: <b>{_short_price(d.get('entry_gram'))}</b> → оценка нетто PnL: "
                f"<b>{_esc(d.get('est_pnl_gram') or '—')} GRAM</b> (ликв. <code>{tier}</code>)",
                "💡 После нашего входа прошла реальная сделка ≥ цели и 2-й лот ≥ цели — можно честно зафиксировать выход.",
            ]
        else:
            head = f"🎯 <b>Достигнута цель выхода (синтетический сигнал) · {did} {coll}</b>"
            body = [
                f"📈 Фикс-флор коллекции: <b>{_short_price(d.get('floor_gram'))} GRAM</b> ≥ наша цель <b>{_short_price(d.get('target_exit_gram'))} GRAM</b>",
                f"💰 Вход: <b>{_short_price(d.get('entry_gram'))}</b> → оценка нетто PnL: <b>{_esc(d.get('est_pnl_gram') or '—')} GRAM</b> (ликв. <code>{tier}</code>)",
                "💡 По реальному флору листинг на цели уже ушёл бы первым — можно зафиксировать выход.",
            ]
        if not nft and (caddr := d.get("collection_address")):
            ec = _esc(caddr)
            body.append(marketplace_links(caddr, marketplace=d.get("marketplace"), slug=d.get("fragment_slug"), is_collection=True))
            body.append(f"<code>{ec}</code>")
    elif ev.kind == "P2P_OWNER_CHANGED":
        head = f"🤝 <b>Сменился владелец (P2P) · {did} {coll}</b>"
        body = [
            f"👤 Новый владелец: <code>{_esc(d.get('new_owner') or '—')}</code>",
        ]
    elif ev.kind == "P2P_NFT_LISTED":
        head = f"🏷 <b>P2P-подарок выставлен на продажу · {did} {coll}</b>"
        body = [
            f"📄 Контракт: <code>{_esc(d.get('sale_contract') or '—')}</code>",
        ]
    elif ev.kind == "PORTFOLIO_FLOOR_DROP":
        head = f"📉 <b>Просел флор коллекции в портфеле · {coll}</b>"
        body = [
            f"💰 Фикс-флор: <b>{_short_price(d.get('prev_floor_gram'))} → {_short_price(d.get('floor_gram'))} GRAM</b> (<b>−{_esc(d.get('drop_pct'))}%</b> за ≤24ч)",
            f"🏷 На продаже: <b>{_esc(d.get('priced_count', '—'))}</b> шт.",
        ]
        if caddr := d.get("collection_address"):
            ec = _esc(caddr)
            body.append(marketplace_links(caddr, slug=d.get("fragment_slug"), is_collection=True))
            body.append(f"<code>{ec}</code>")
    elif ev.kind == "COLLECTION_BID_KILL_SWITCH":
        head = f"🚨 <b>Kill-Switch Instant Sell · {did} {coll}</b>"
        settled = " · авто-отмена, кэш спасён" if d.get("auto_settled") else ""
        body = [
            f"📉 Фикс-флор упал до <b>{_short_price(d.get('floor_gram'))} GRAM</b> (порог {_short_price(d.get('kill_floor_gram'))}){_esc(settled)}",
            f"🛡 Наш бид был: <b>{_short_price(d.get('bid_gram'))} GRAM</b>",
        ]
        if caddr := d.get("collection_address"):
            ec = _esc(caddr)
            body.append(marketplace_links(caddr, marketplace=d.get("marketplace"), slug=d.get("fragment_slug"), is_collection=True))
            body.append(f"<code>{ec}</code>")
    elif ev.kind == "COLLECTION_BID_FILLED":
        head = f"⚡ <b>Исполнен Instant Sell бид · {did} {coll}</b>"
        settled = " · переведён в покупку (buy)" if d.get("auto_settled") else ""
        mp = _esc(d.get("marketplace") or "—")
        body = [
            f"✅ Наш бид <b>{_short_price(d.get('bid_gram'))} GRAM</b> (мейннет {mp}: {_short_price(d.get('matched_offer_gram'))} GRAM){_esc(settled)}",
        ]
        if caddr := d.get("collection_address"):
            ec = _esc(caddr)
            body.append(marketplace_links(caddr, marketplace=d.get("marketplace"), slug=d.get("fragment_slug"), is_collection=True))
            body.append(f"<code>{ec}</code>")
    elif ev.kind == "WATCH_AUCTION_WINDOW":
        is_arb = d.get("strategy") == "auction_instant_arb"
        head = (
            f"🎯 <b>Окно арбитража (Аукцион → Instant Sell) · {did} {coll}</b>"
            if is_arb
            else f"👀 <b>Окно входа (Watchlist) · {did} {coll}</b>"
        )
        anti = f" · антиснайп {d['anti_snipe_min']} мин" if d.get("anti_snipe_min") else ""
        hint = (
            "перепроверь живой Instant Sell бид (активен/слоты/срок) прямо перед ставкой!"
            if is_arb
            else "пересчитай по свежему флору!"
        )
        body = [
            f"⏳ Осталось: <b>~{_esc(d.get('minutes_left', '?'))} мин</b>{_esc(anti)}",
            f"💰 Текущая: <b>{_short_price(d.get('last_bid_gram'))}</b> · мин. след.: <b>{_short_price(d.get('min_next_gram'))} GRAM</b>",
            f"🎯 Плановый потолок: <b>{_short_price(d.get('max_bid_gram'))} GRAM</b> — <i>{hint}</i>",
        ]
    elif ev.kind == "POSITION_TIME_STOP":
        head = f"⏳ <b>Time-Stop висяка · {did} {coll}</b>"
        body = [
            f"📅 Держим: <b>{_esc(d.get('age_days'))}д</b> (лимит {_esc(d.get('time_stop_days'))}д · <code>{_esc(d.get('strategy'))}</code>)",
            f"💰 Вход: <b>{_short_price(d.get('entry_gram'))}</b> → цель: <b>{_short_price(d.get('target_exit_gram'))} GRAM</b>",
            "💡 Пора уценить к флору или выйти в кэш, чтобы не морозить оборот.",
        ]
    else:
        head = f"ℹ️ <b>{_esc(ev.kind)} · {did} {coll}</b>"
        body = [_esc(ev.message)]

    if links:
        body.append(links)
    if addr_line:
        body.append(addr_line)
    return f"{head}\n<blockquote>" + "\n".join(body) + "</blockquote>"


def _render_snipe_table(events: list, *, is_auction: bool) -> str:
    last_col = "До  " if is_auction else "Ликв"
    rows = [f"{'Лот':<16} {'Цена':>5} {'2-й':>5} {'Скид':>4} {last_col}"]
    rows.append("─" * 38)
    for ev in events:
        d = ev.data or {}
        lot = _short_lot(ev.collection, d.get("number"), max_len=16)
        p0 = _short_price(d.get("price_gram"))
        p1 = _short_price(d.get("next_lowest_gram"))
        disc = f"-{round(float(d.get('discount_pct') or 0)):d}%"
        if is_auction:
            hrs = d.get("auction_ends_in_hours")
            tail = f"{round(float(hrs)):d}ч" if hrs is not None else "—"
        else:
            tier = (d.get("liquidity_tier") or "—").upper()[:4]
            tail = tier
        rows.append(f"{lot:<16} {p0:>5} {p1:>5} {disc:>4} {tail:<4}")
    return "<pre>" + _esc("\n".join(rows)) + "</pre>"


def _render_snipe_cards(events: list, *, is_auction: bool) -> str:
    blocks: list[str] = []
    for idx, ev in enumerate(events, 1):
        d = ev.data or {}
        num = f" #{d['number']}" if d.get("number") is not None else ""
        mp_badge = f" · <code>{_esc(d['marketplace'])}</code>" if d.get("marketplace") else ""
        title = f"<b>{idx}. {_esc(ev.collection or 'NFT')}{_esc(num)}</b>{mp_badge}"
        p0 = _short_price(d.get("price_gram"))
        p1 = _short_price(d.get("next_lowest_gram"))
        disc = d.get("discount_pct")
        tier = (d.get("liquidity_tier") or "—").upper()
        spd = d.get("sales_per_day")
        spd_txt = f" ~{spd}/дн" if spd is not None else ""
        line2 = f"💵 <b>{p0} GRAM</b> → 2-й: <b>{p1}</b> (<b>−{_esc(disc)}%</b>)"
        extra = [f"📊 <code>{_esc(tier)}</code>{_esc(spd_txt)}"]
        if is_auction and d.get("auction_ends_in_hours") is not None:
            extra.append(f"⏳ ~{_esc(d['auction_ends_in_hours'])}ч")
        elif not is_auction and d.get("listing_age_days") is not None:
            age_d = int(d["listing_age_days"])
            extra.append("🆕 &lt;24ч" if age_d == 0 else f"🆕 {age_d}д")
        if d.get("price_drop_from_gram") is not None:
            pct_s = f" (−{_esc(d['price_drop_pct'])}%)" if d.get("price_drop_pct") is not None else ""
            extra.append(f"📉 было {_esc(_short_price(d['price_drop_from_gram']))}{pct_s}")
        if d.get("driver"):
            extra.append(f"<i>{_esc(d['driver'])}</i>")
        lines = [title, line2, " · ".join(extra)]
        if links := _links_line(
            ev.nft,
            marketplace=d.get("marketplace"),
            slug=d.get("fragment_slug"),
            number=d.get("number"),
        ):
            lines.append(links)
        if ev.nft:
            lines.append(f"<code>{_esc(ev.nft)}</code>")
        blocks.append("\n".join(lines))
    tag = "blockquote expandable" if len(events) >= 2 else "blockquote"
    return f"<{tag}>" + "\n\n".join(blocks) + "</blockquote>"


def _render_floor_drop_block(events: list) -> str:
    rows = [f"{'Коллекция':<16} {'Было':>5} {'Стало':>5} {'Пад':>5}"]
    rows.append("─" * 35)
    cards: list[str] = []
    for ev in events:
        d = ev.data or {}
        cname = _short_lot(ev.collection, None, max_len=16)
        prev_p = _short_price(d.get("prev_floor_gram"))
        cur_p = _short_price(d.get("floor_gram"))
        drop = f"-{round(float(d.get('drop_pct') or 0)):d}%"
        rows.append(f"{cname:<16} {prev_p:>5} {cur_p:>5} {drop:>5}")
        caddr = d.get("collection_address")
        line = f"<b>{_esc(ev.collection or '—')}</b>: {prev_p} → <b>{cur_p} GRAM</b> (<b>−{_esc(d.get('drop_pct'))}%</b>)"
        if caddr:
            ec = _esc(caddr)
            line += "\n" + marketplace_links(caddr, slug=d.get("fragment_slug"), is_collection=True) + f"\n<code>{ec}</code>"
        cards.append(line)
    table = "<pre>" + _esc("\n".join(rows)) + "</pre>"
    tag = "blockquote expandable" if len(events) >= 2 else "blockquote"
    return "\n".join([
        f"📉 <b>Просадка флора за ≤24ч ({len(events)})</b>",
        table,
        f"<{tag}>" + "\n\n".join(cards) + "</blockquote>",
    ])


def format_telegram_messages(res: dict, *, only_actionable: bool = True) -> list[str]:
    """Build clean HTML Telegram messages separating MY PORTFOLIO from NEW CANDIDATES / MARKET DROPS."""
    events = res.get("events") or []
    if only_actionable:
        events = [ev for ev in events if ev.severity in ("action", "critical")]
    if not events:
        return []

    ts_msk = _fmt_msk(res.get("as_of"))
    portfolio_evs = [ev for ev in events if ev.kind in PORTFOLIO_EVENT_KINDS]
    sale_snipes = [ev for ev in events if ev.kind == "NEW_SNIPE_SALE"]
    auc_snipes = [ev for ev in events if ev.kind == "NEW_SNIPE_AUCTION"]
    floor_drops = [ev for ev in events if ev.kind == "MARKET_FLOOR_DROP"]
    other_evs = [
        ev for ev in events
        if ev.kind not in PORTFOLIO_EVENT_KINDS
        and ev.kind not in ("NEW_SNIPE_SALE", "NEW_SNIPE_AUCTION", "MARKET_FLOOR_DROP")
    ]

    messages: list[str] = []

    if portfolio_evs or other_evs:
        parts = [
            "💼 <b>МОЙ ПОРТФЕЛЬ · Shadow Mode</b>",
            f"<i>{_esc(ts_msk)} · событий: {len(portfolio_evs) + len(other_evs)}</i>",
            "",
        ]
        for ev in portfolio_evs + other_evs:
            parts.append(_render_portfolio_card(ev))
        messages.append("\n".join(parts))

    if sale_snipes or auc_snipes:
        sale_block = ""
        if sale_snipes:
            sale_block = "\n".join([
                f"🏷 <b>Фикс-продажи ({len(sale_snipes)})</b> — <i>кандидаты на покупку</i>",
                _render_snipe_table(sale_snipes, is_auction=False),
                _render_snipe_cards(sale_snipes, is_auction=False),
            ])
        auc_block = ""
        if auc_snipes:
            auc_block = "\n".join([
                f"🔨 <b>Аукционы ≤ 72ч ({len(auc_snipes)})</b> — <i>кандидаты на ставку</i>",
                _render_snipe_table(auc_snipes, is_auction=True),
                _render_snipe_cards(auc_snipes, is_auction=True),
            ])

        def _snipe_msg(subtitle: str, *blocks: str) -> str:
            return "\n".join([
                f"🎯 <b>НОВЫЕ КАНДИДАТЫ · Рынок {_gift_collections_count()} коллекций</b>",
                f"<i>{_esc(ts_msk)} · {subtitle}</i>",
                "",
                "\n\n".join(b for b in blocks if b),
            ])

        if sale_block and auc_block:
            combined = _snipe_msg(f"фикс: {len(sale_snipes)} · аукционы: {len(auc_snipes)}", sale_block, auc_block)
            if len(combined) <= TELEGRAM_MAX_LEN:
                messages.append(combined)
            else:
                messages.append(_snipe_msg(f"фикс-продажи: {len(sale_snipes)}", sale_block))
                messages.append(_snipe_msg(f"аукционы ≤ 72ч: {len(auc_snipes)}", auc_block))
        elif sale_block:
            messages.append(_snipe_msg(f"фикс-продажи: {len(sale_snipes)}", sale_block))
        elif auc_block:
            messages.append(_snipe_msg(f"аукционы ≤ 72ч: {len(auc_snipes)}", auc_block))

    if floor_drops:
        messages.append("\n".join([
            f"📉 <b>ПРОСАДКА ФЛОРА · Рынок {_gift_collections_count()} коллекций</b>",
            f"<i>{_esc(ts_msk)} · коллекций: {len(floor_drops)}</i>",
            "",
            _render_floor_drop_block(floor_drops),
        ]))

    return messages


def format_telegram_message(res: dict, *, only_actionable: bool = True) -> str | None:
    """Single combined HTML message (backwards-compatible wrapper over `format_telegram_messages`)."""
    msgs = format_telegram_messages(res, only_actionable=only_actionable)
    return "\n\n".join(msgs) if msgs else None


def telegram_configured(*, bot_token: str | None = None, chat_id: str | None = None) -> bool:
    tok = (bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    cid = (chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    return bool(tok and cid)


def send_telegram_alert(
    text: str,
    *,
    parse_mode: str | None = "HTML",
    reply_markup: dict | None = None,
    bot_token: str | None = None,
    chat_id: str | None = None,
    client: httpx.Client | None = None,
    timeout: float = 10.0,
) -> tuple[bool, str | None]:
    """Send an HTML (or plain-text) message via Telegram Bot API.

    Returns `(sent, error_message)`. When credentials are unset, returns `(False, None)` silently.
    """
    tok = (bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    cid = (chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not tok or not cid:
        return False, None

    url = f"https://api.telegram.org/bot{tok}/sendMessage"
    if parse_mode == "HTML":
        payloads = [c for c in split_telegram_html(text, max_len=TELEGRAM_MAX_LEN) if _strip_html(c).strip()]
    elif len(text) <= TELEGRAM_MAX_LEN:
        payloads = [text] if text.strip() else []
    else:
        payloads = [text[i : i + TELEGRAM_MAX_LEN] for i in range(0, len(text), TELEGRAM_MAX_LEN) if text[i : i + TELEGRAM_MAX_LEN].strip()]
    if not payloads:
        return False, None

    own_client = client is None
    hc = client or httpx.Client(timeout=timeout)
    try:
        for idx, chunk in enumerate(payloads):
            body_json: dict = {
                "chat_id": cid,
                "text": chunk,
                "disable_web_page_preview": True,
            }
            if parse_mode:
                body_json["parse_mode"] = parse_mode
            if reply_markup and idx == len(payloads) - 1:
                body_json["reply_markup"] = reply_markup
            resp = hc.post(url, json=body_json)
            # Safe plain-text fallback on Telegram HTML entity parse error (HTTP 400)
            if resp.status_code == 400 and parse_mode == "HTML":
                plain_body: dict = {
                    "chat_id": cid,
                    "text": _strip_html(chunk)[:TELEGRAM_MAX_LEN],
                    "disable_web_page_preview": True,
                }
                if reply_markup and idx == len(payloads) - 1:
                    plain_body["reply_markup"] = reply_markup
                resp = hc.post(url, json=plain_body)
            if resp.status_code != 200:
                return False, f"Telegram HTTP {resp.status_code}"
            try:
                body = resp.json()
            except ValueError:
                return False, "Telegram вернул невалидный JSON"
            if not body.get("ok"):
                desc = str(body.get("description") or "unknown error")[:120]
                return False, f"Telegram API: {desc}"
        return True, None
    except httpx.HTTPError as exc:
        # Never leak bot token from request URL into error text
        return False, f"Telegram сетевая ошибка: {type(exc).__name__}"
    finally:
        if own_client:
            hc.close()
