"""Unit tests for read-only interactive Telegram bot commands, multi-marketplace links,
and price-drop cooldown invalidation. Zero live network calls.
"""

from __future__ import annotations

import json

import httpx
import pytest

from mena_agent.journal import PaperJournal
from mena_agent.monitor import (
    BOT_COMMANDS,
    MonitorEvent,
    format_telegram_messages,
    fragment_slug,
    handle_bot_command,
    marketplace_links,
    poll_telegram_commands_once,
    register_bot_commands,
)
from mena_agent.monitor.watcher import _is_cooled_down
from mena_agent.registry import load as load_registry
from mena_agent.ton.address import to_friendly
from mena_agent.tools.gifts.store import GiftStore

NOW = 1_797_850_000


@pytest.fixture(scope="module")
def reg():
    return load_registry()


def test_fragment_slug_and_marketplace_links_order():
    assert fragment_slug("Witch Hat") == "witchhat"
    assert fragment_slug("B-Day Candle") == "bdaycandle"
    assert fragment_slug("Durov's Cap") == "durovscap"
    assert fragment_slug("") is None

    eq = "EQCtNUKj2waaiL2NrDmKKZKC-KfkkJW4yUCr09BuKjCWa3P1"
    fr = marketplace_links(eq, marketplace="Fragment", slug="witchhat", number=979)
    assert "https://fragment.com/gift/witchhat-979" in fr
    assert "https://getgems.io/nft/" in fr
    assert "https://marketapp.org/nft/" in fr
    assert fr.index("Fragment") < fr.index("Getgems")

    ma = marketplace_links(eq, marketplace="Marketapp", slug="witchhat", number=979)
    assert ma.index("Marketapp") < ma.index("Fragment")

    gg = marketplace_links(eq, marketplace="Getgems", slug="witchhat", number=979)
    assert gg.index("Getgems") < gg.index("Fragment")

    coll_eq = "EQAwzubeoJwnqmmBuTPpnUSurRzWPB8ERzcfzx55Z2YjE0jx"
    cl = marketplace_links(coll_eq, marketplace="Getgems", slug="jellybunny", is_collection=True)
    assert "https://getgems.io/collection/" in cl
    assert "https://fragment.com/gifts/jellybunny" in cl
    assert "https://marketapp.org/collection/" in cl


def test_snipe_alert_renders_marketplace_badge_and_fragment_link():
    ev = MonitorEvent(
        "NEW_SNIPE_SALE",
        "action",
        "Новый снайп",
        nft="EQCtNUKj2waaiL2NrDmKKZKC-KfkkJW4yUCr09BuKjCWa3P1",
        collection="Witch Hats",
        data={
            "number": 979,
            "price_gram": "12",
            "next_lowest_gram": "26",
            "discount_pct": 53.8,
            "liquidity_tier": "high",
            "sales_per_day": 95.9,
            "listing_age_days": 0,
            "driver": "pattern=palindrome",
            "marketplace": "Fragment",
            "fragment_slug": "witchhat",
        },
    )
    msgs = format_telegram_messages({"as_of": "2026-12-21T16:00:00Z", "events": [ev]})
    assert len(msgs) == 1
    assert "<code>Fragment</code>" in msgs[0]
    assert "https://fragment.com/gift/witchhat-979" in msgs[0]
    assert msgs[0].index("Fragment") < msgs[0].index("Getgems")


def test_handle_all_bot_commands_and_gift_enrichment(reg, tmp_path):
    wh = next(c for c in reg.collections.values() if c.gift and c.name == "Witch Hats")
    jb = next(c for c in reg.collections.values() if c.gift and c.name == "Jelly Bunnies")
    nft_buy = "0:" + "a" * 64
    nft_bid = "0:" + "b" * 64
    nft_p2p = "0:" + "c" * 64
    nft_closed = "0:" + "d" * 64

    store = GiftStore(tmp_path / "gifts.sqlite")
    try:
        cid_wh = store._collection_id(wh.address)
        cid_jb = store._collection_id(jb.address)
        mid = store._trait_id("model", "Wizard")
        bid_t = store._trait_id("backdrop", "Black")
        sid = store._trait_id("symbol", "Star")
        ts = float(NOW)
        with store._db:
            store._db.execute("UPDATE collection SET synced_at=?, full_at=?, gifts=10 WHERE id IN (?,?)", (ts, ts, cid_wh, cid_jb))
            store._db.execute(
                "INSERT INTO gift(address, collection, number, model, backdrop, symbol) VALUES (?,?,?,?,?,?)",
                (bytes.fromhex("a" * 64), cid_wh, 979, mid, bid_t, sid),
            )
            store._db.execute(
                "INSERT INTO gift(address, collection, number) VALUES (?,?,?)",
                (bytes.fromhex("e" * 64), cid_jb, 123),
            )
            store._db.execute(
                "INSERT INTO listing_sync(collection, full_at, quick_at, on_sale_count, priced_count, floor_nano) VALUES (?,?,?,10,10,?)",
                (cid_jb, ts, ts, 15_500_000_000),
            )
            store._db.execute(
                "INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts) VALUES (?,?,NULL,?,'priced',?,NULL)",
                (bytes.fromhex("e" * 64), cid_jb, 15_500_000_000, ts),
            )

        with PaperJournal(tmp_path / "journal.sqlite", starting_bankroll_gram=500) as j:
            j.record_decision(
                action="buy", asset_address=nft_buy, collection="Witch Hats", marketplace="Fragment",
                entry_gram=12, target_exit_gram=21, offer_checked=True, thesis="Witch Hats #979 palindrome",
            )
            j.record_decision(
                action="bid", asset_address=nft_bid, collection="Witch Hats", marketplace="Fragment",
                entry_gram=16.5, target_exit_gram=22, offer_checked=True, thesis="Аукцион Fragment до 24.12",
            )
            j.record_decision(
                action="collection_bid", asset_address=jb.address, collection="Jelly Bunnies", marketplace="Getgems",
                entry_gram=12.11, target_exit_gram=15, offer_checked=True, thesis="Instant Sell бид 12.11",
            )
            j.record_decision(
                action="swap", asset_address=nft_p2p, collection="Witch Hats", marketplace="Marketapp",
                entry_gram=15, target_exit_gram=24, offer_checked=True, thesis="Marketapp barter swap",
            )
            d_cl = j.record_decision(
                action="buy", asset_address=nft_closed, collection="Witch Hats", marketplace="Getgems",
                entry_gram=10, target_exit_gram=15, offer_checked=True, thesis="Closed test buy",
            )
            j.close_position(d_cl["id"], outcome="sold", exit_gram=14, actual_fee_gram=0.5, notes="Sold cleanly")

            # /portfolio
            msgs, kb = handle_bot_command("/portfolio", journal=j, store=store, registry=reg)
            assert len(msgs) == 1 and "МОЙ ПОРТФЕЛЬ" in msgs[0]
            assert "Покупки" in msgs[0] and "Instant Sell" in msgs[0] and "+3.5" in msgs[0] or "3.5" in msgs[0]
            assert len(kb["inline_keyboard"]) == 2

            # /buys enriches #979 + traits + Fragment link first
            msgs, _ = handle_bot_command("/buys", journal=j, store=store, registry=reg)
            assert "Witch Hats #979" in msgs[0]
            assert "Wizard / Black / Star" in msgs[0]
            assert "https://fragment.com/gift/witchhat-979" in msgs[0]
            assert to_friendly(nft_buy, bounceable=True) in msgs[0]

            # /auctions and alias /bids
            msgs, _ = handle_bot_command("/bids", journal=j, store=store, registry=reg)
            assert "АУКЦИОНЫ И WATCHLIST" in msgs[0] and "16.5 GRAM" in msgs[0]

            # /instant shows live fixed floor + kill switch + collection links
            msgs, _ = handle_bot_command("/instant", journal=j, store=store, registry=reg)
            assert "Jelly Bunnies" in msgs[0] and "12.11 GRAM" in msgs[0]
            assert "13.08 GRAM" in msgs[0] and "15.5 GRAM" in msgs[0]
            assert "https://fragment.com/gifts/jellybunny" in msgs[0]

            # /p2p shows Marketapp link first
            msgs, _ = handle_bot_command("cmd:p2p", journal=j, store=store, registry=reg)
            assert "ОТКРЫТЫЕ P2P-ПРЕДЛОЖЕНИЯ" in msgs[0]
            assert msgs[0].index("Marketapp") < msgs[0].index("Getgems")

            # /closed shows sold trade
            msgs, _ = handle_bot_command("/closed", journal=j, store=store, registry=reg)
            assert "ЗАКРЫТЫЕ СДЕЛКИ" in msgs[0] and "Sold cleanly" in msgs[0]

            # /help and unknown command
            msgs, _ = handle_bot_command("/start", journal=j, store=store, registry=reg)
            assert "/portfolio" in msgs[0]
            msgs, _ = handle_bot_command("/foobar", journal=j, store=store, registry=reg)
            assert "Неизвестная команда" in msgs[0]
    finally:
        store.close()


def test_bot_polling_security_callbacks_and_command_registration(reg, tmp_path):
    jpath = tmp_path / "journal.sqlite"
    with PaperJournal(jpath, starting_bankroll_gram=500):
        pass

    secret_token = "999999:SUPER_SECRET_BOT_TOKEN_XYZ"
    sent_messages: list[dict] = []
    answered_cbs: list[str] = []
    registered_cmds: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else {}
        if req.url.path.endswith("/setMyCommands"):
            registered_cmds.extend(body.get("commands") or [])
            return httpx.Response(200, json={"ok": True, "result": True})
        if req.url.path.endswith("/getUpdates"):
            return httpx.Response(200, json={
                "ok": True,
                "result": [
                    # Unauthorized chat — MUST be ignored!
                    {"update_id": 100, "message": {"chat": {"id": 999999, "type": "private"}, "from": {"id": 999999}, "text": "/portfolio"}},
                    # Authorized slash command
                    {"update_id": 101, "message": {"chat": {"id": 752740624, "type": "private"}, "from": {"id": 752740624}, "text": "/portfolio@mybot"}},
                    # Authorized inline button press
                    {
                        "update_id": 102,
                        "callback_query": {
                            "id": "cb_42",
                            "from": {"id": 752740624},
                            "data": "cmd:instant",
                            "message": {"chat": {"id": 752740624, "type": "private"}},
                        },
                    },
                ],
            })
        if req.url.path.endswith("/sendMessage"):
            sent_messages.append(body)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent_messages)}})
        if req.url.path.endswith("/answerCallbackQuery"):
            answered_cbs.append(body.get("callback_query_id"))
            return httpx.Response(200, json={"ok": True, "result": True})
        return httpx.Response(404, json={"ok": False})

    with httpx.Client(transport=httpx.MockTransport(handler)) as hc:
        ok, err = register_bot_commands(bot_token=secret_token, client=hc)
        assert ok is True and err is None
        assert len(registered_cmds) == len(BOT_COMMANDS)

        next_off, handled, err = poll_telegram_commands_once(
            offset=None,
            poll_timeout=0,
            bot_token=secret_token,
            chat_id="752740624",
            journal_path=jpath,
            gifts_path=tmp_path / "missing_gifts.sqlite",
            registry=reg,
            client=hc,
        )
        assert err is None
        assert next_off == 103
        assert handled == 2
        assert answered_cbs == ["cb_42"]
        assert len(sent_messages) == 2
        assert all(m["chat_id"] == "752740624" for m in sent_messages)
        assert "МОЙ ПОРТФЕЛЬ" in sent_messages[0]["text"]
        assert "INSTANT SELL" in sent_messages[1]["text"]
        assert "reply_markup" in sent_messages[0]


def test_price_drop_invalidates_alert_and_stale_cooldown():
    nft = "0:" + "1" * 64
    # Legacy float entry stays cooled down inside TTL
    cache_legacy = {nft: NOW - 100}
    assert _is_cooled_down(cache_legacy, nft, 10_000_000_000, ts=NOW, cooldown_s=3600) is True

    # New {ts, price_nano} stays cooled down on small -5% trim, but resets immediately on >=10% drop!
    cache = {nft: {"ts": NOW - 100, "price_nano": 20_000_000_000}}
    assert _is_cooled_down(cache, nft, 19_000_000_000, ts=NOW, cooldown_s=3600) is True
    assert _is_cooled_down(cache, nft, 17_900_000_000, ts=NOW, cooldown_s=3600) is False
    assert nft not in cache
