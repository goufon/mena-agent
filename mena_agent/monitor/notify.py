"""Optional Telegram Bot API notifications for the Shadow Mode monitor.

Opt-in via environment variables `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env`.
Never logs or echoes the bot token in errors, and never blocks or crashes the monitor loop.
"""

from __future__ import annotations

import os

import httpx

TELEGRAM_MAX_LEN = 3900


def _split_chunks(text: str, limit: int = TELEGRAM_MAX_LEN) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for line in text.splitlines():
        add = len(line) + (1 if cur else 0)
        if cur and cur_len + add > limit:
            chunks.append("\n".join(cur))
            cur = [line]
            cur_len = len(line)
        else:
            cur.append(line)
            cur_len += add
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def format_telegram_message(res: dict, *, only_actionable: bool = True) -> str | None:
    """Format watch cycle events into a compact plain-text Telegram message, or None if nothing to send."""
    events = res.get("events") or []
    if only_actionable:
        events = [ev for ev in events if ev.severity in ("action", "critical")]
    if not events:
        return None
    header = (
        f"📡 Shadow Mode ({res['as_of'][:16].replace('T', ' ')} UTC) · "
        f"событий: {len(events)}"
        + (f", авто-закрытий: {res['settled_count']}" if res.get("settled_count") else "")
    )
    lines = [header]
    for ev in events:
        icon = {"critical": "🔴", "action": "🟡", "info": "ℹ️"}.get(ev.severity, "•")
        lines.append(f"{icon} [{ev.kind}] {ev.message}")
    return "\n".join(lines)


def telegram_configured(*, bot_token: str | None = None, chat_id: str | None = None) -> bool:
    tok = (bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    cid = (chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    return bool(tok and cid)


def send_telegram_alert(
    text: str,
    *,
    bot_token: str | None = None,
    chat_id: str | None = None,
    client: httpx.Client | None = None,
    timeout: float = 10.0,
) -> tuple[bool, str | None]:
    """Send a plain-text message via Telegram Bot API.

    Returns `(sent, error_message)`. When credentials are unset, returns `(False, None)` silently.
    """
    tok = (bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    cid = (chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not tok or not cid:
        return False, None

    url = f"https://api.telegram.org/bot{tok}/sendMessage"
    chunks = _split_chunks(text)
    own_client = client is None
    hc = client or httpx.Client(timeout=timeout)
    try:
        for chunk in chunks:
            resp = hc.post(
                url,
                json={"chat_id": cid, "text": chunk, "disable_web_page_preview": True},
            )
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
