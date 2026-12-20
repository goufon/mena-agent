"""The tools the agent may call: what the model is shown, how a call is checked, what runs,
which parts of the result are checked facts, and the fact card code prints.

One table, so the loop, the guard and the card cannot disagree about which tools exist.
Every tool here only reads; money actions are a different access level (CLAUDE.md).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from ..tools.gifts import MAX_COLLECTIONS, get_gift_search
from ..tools.gifts.card import card as gift_card
from ..tools.gifts.patterns import PATTERNS
from ..tools.gifts.search import ORDERS
from ..tools.jetton import get_jetton
from ..tools.jetton.card import card as jetton_card
from ..tools.market import DEAL_KINDS, DRIVERS, MARKETPLACES, SCOPES, get_market_search
from ..tools.market.card import card as market_card
from ..tools.nft_history import get_nft_history
from ..tools.nft_history.card import card as nft_card
from ..tools.offer import check_offer_contract
from ..tools.offer.card import card as offer_card
from ..tools.portfolio import get_portfolio
from ..tools.portfolio.card import card as portfolio_card
from ..tools.wallet import get_trader_profile, get_wallets
from ..tools.wallet import card as wallet_card
from .labels import JETTON_ROLES, OFFER_ROLES, ROLES, WALLET_ROLES

if TYPE_CHECKING:
    from .labels import Labels

FORMATS = ("concise", "detailed")
MAX_WALLETS = 5  # one offer; each wallet costs ~20 requests for deals (spec 04)

NFT = "ton_nft_history"
WALLETS = "ton_wallets"
TRADER = "ton_trader_profile"
GIFTS = "ton_gift_search"
GIFT_ROLES = ((("address",), "NFT"), (("owner",), "Владелец"))
JETTON = "ton_jetton"
OFFER = "ton_check_offer"
PORTFOLIO = "ton_portfolio"
MARKET = "ton_market_search"
MAX_NAME = 40  # a jetton name from the question
PROFILE_ROLES = ((("wallet",), "Кошелёк"),)
PORTFOLIO_ROLES = ((("wallet", "address"), "Кошелёк"),)
MARKET_ROLES = ((("collection", "address"), "Коллекция"),)


@dataclass(frozen=True)
class Tool:
    name: str
    schema: dict  # the function definition the model sees
    fields: dict  # argument -> "address" | "addresses" | "format"
    call: Callable[[dict], dict]
    subjects: Callable[[dict], list[dict]]  # checked facts: one dict per NFT or wallet, plus links
    card: Callable[[dict, "Labels"], list[str]]
    roles: tuple  # places in a subject that have a role name for the labels
    max_calls: int | None = None  # per question; None = only the step limit


def _function(name: str, description: str, properties: dict) -> dict:
    """A field that may be null, or has a default, may also be left out: the guard reads a missing field
    as null or the default. If such a field were required, Groq would refuse the whole call when the
    model leaves it out (400 tool_use_failed, trial 2026-11-20). Strict mode needs every field required,
    so it stays only on tools without optional fields."""
    required = [k for k, v in properties.items() if "null" not in (v.get("type") or []) and k != "response_format"]
    return {"type": "function", "function": {
        "name": name, "description": description, "strict": required == list(properties),
        "parameters": {"type": "object", "properties": properties, "required": required,
                       "additionalProperties": False}}}


_FORMAT = {"type": "string", "enum": list(FORMATS)}


def _wallet_subjects(outcome: dict) -> list[dict]:
    """Each wallet apart (its `untrusted` stays its own), then the links part, if any."""
    wallets = [w for w in outcome.get("wallets") or [] if isinstance(w, dict)]
    rest = {k: v for k, v in outcome.items() if k != "wallets"}
    if not wallets:  # invalid address or the tool failed: nothing was checked
        return [{"address": None, "complete": False, "errors": rest.get("errors") or ["нет данных"]}]
    if len(wallets) > 1 or rest.get("errors"):
        wallets.append({"_part": "связи кошельков", **rest})
    return wallets


def _wallet_card(outcome: dict, labels: "Labels") -> list[str]:
    wallets = outcome.get("wallets") or []
    lines = [line for w in wallets for line in wallet_card.card(w, labels)]
    if len(wallets) > 1:
        lines += wallet_card.links_card(outcome.get("links") or [], labels)
        lines += wallet_card.round_trips_card(outcome, labels)
    return lines


def _profile_subjects(outcome: dict) -> list[dict]:
    if "deals" not in outcome:
        return [{"address": None, "complete": False, "errors": outcome.get("errors") or ["нет данных"]}]
    return [{"address": outcome.get("wallet"), "complete": not outcome.get("errors"), **outcome}]


def _profile_card(outcome: dict, labels: "Labels") -> list[str]:
    if "deals" not in outcome:
        return ["Профиль трейдера: данных нет — " + "; ".join(outcome.get("errors") or ["причина неизвестна"])]
    return wallet_card.profile_card(outcome, labels)


def _gift_subjects(outcome: dict) -> list[dict]:
    """Each shown gift apart (its `untrusted` stays its own), then the search itself."""
    rest = {k: v for k, v in outcome.items() if k != "shown"}
    rows = [{**r, "complete": not outcome.get("errors")} for r in outcome.get("shown") or [] if isinstance(r, dict)]
    return rows + [{"_part": "поиск подарков", "address": None, **rest}]
def _jetton_subjects(outcome: dict) -> list[dict]:
    if "passport" not in outcome:
        return [{"address": None, "complete": False, "errors": outcome.get("errors") or ["нет данных"]}]
    return [{"address": outcome["passport"]["address"], "complete": not outcome.get("errors"), **outcome}]


def _offer_subjects(outcome: dict) -> list[dict]:
    if "offer" not in outcome:
        return [{"address": None, "complete": False, "errors": outcome.get("errors") or ["нет данных"]}]
    addr = (outcome.get("contract") or {}).get("address")
    return [{"address": addr, **outcome}]


def _portfolio_subjects(outcome: dict) -> list[dict]:
    if "wallet" not in outcome:
        return [{"address": None, "complete": False, "errors": outcome.get("errors") or ["нет данных"]}]
    return [{"address": outcome["wallet"]["address"], **outcome}]


def _market_subjects(outcome: dict) -> list[dict]:
    if "items" not in outcome:
        return [{"address": None, "complete": not outcome.get("errors"), **outcome}]
    rest = {k: v for k, v in outcome.items() if k != "items"}
    rows = [{**r, "complete": outcome.get("complete", True)} for r in outcome.get("items") or [] if isinstance(r, dict)]
    return [{"_part": "поиск по рынку", "address": None, **rest}] + rows


_NULLABLE = {"type": ["string", "null"]}


TOOLS = {
    NFT: Tool(
        NFT,
        _function(NFT, (
            "История одного NFT в блокчейне TON: текущий владелец, цепочка передач, продажи, "
            "обмены, выставления, коллекция, сигналы риска. Вызывай на любой вопрос о конкретном "
            "NFT, адрес которого дал пользователь. Адрес кошелька или жетона сюда не подходит. "
            "Только чтение. response_format: concise (по умолчанию, итоги) или detailed "
            "(полные списки, намного длиннее: только если в concise нет нужного)."),
            {"address": {"type": "string", "description": "Адрес NFT дословно из вопроса пользователя."},
             "response_format": _FORMAT}),
        {"address": "address", "response_format": "format"},
        lambda a: get_nft_history(a["address"], response_format=a["response_format"]),
        lambda outcome: [outcome],
        nft_card,
        ROLES,
    ),
    WALLETS: Tool(
        WALLETS,
        _function(WALLETS, (
            f"Проверка кошельков TON, от одного до {MAX_WALLETS} (например, кошельки одного оффера): "
            "что за кошелёк, возраст, активность, кто первым пополнил, похожие адреса, сигналы риска. "
            "Для нескольких кошельков ещё и связи между ними: переводы, сделки с NFT, сделки по кругу, "
            "выкупы. Вызывай на вопросы о кошельке или о том, связаны ли кошельки. Все адреса — "
            f"одним вызовом, второй вызов не выполнится. Больше {MAX_WALLETS} — проверь первые {MAX_WALLETS}. Адрес NFT сюда не подходит. Только чтение. response_format: concise "
            "(по умолчанию) или detailed (намного длиннее: только если в concise нет нужного)."),
            {"addresses": {"type": "array", "items": {"type": "string"},
                           "description": "Адреса кошельков дословно из вопроса пользователя."},
             "response_format": _FORMAT}),
        {"addresses": "addresses", "response_format": "format"},
        lambda a: get_wallets(a["addresses"], response_format=a["response_format"]),
        _wallet_subjects,
        _wallet_card,
        WALLET_ROLES,
        # owner 2026-11-13: one call per question; live, each wallet costs ~20 requests, and models
        # covered 6 wallets with 2-6 overlapping calls
        max_calls=1,
    ),
    TRADER: Tool(
        TRADER,
        _function(TRADER, (
            "Сделки одного кошелька с NFT: сколько купил, продал и обменял, в каких коллекциях и на каких "
            "площадках, по каким ценам, сколько заработал или потерял на NFT, купленных и проданных "
            "(по тому, что получил на руки). Только последние 500 действий кошелька. Вызывай на вопросы "
            "о торговле NFT, прибыли, трейдере. Адрес NFT сюда не подходит. Только чтение. response_format: "
            "concise (по умолчанию: итоги и по 3 самые прибыльные и убыточные сделки) или detailed (каждая сделка, "
            "намного длиннее: только если спросили про конкретные сделки)."),
            {"address": {"type": "string", "description": "Адрес кошелька дословно из вопроса пользователя."},
             "response_format": _FORMAT}),
        {"address": "address", "response_format": "format"},
        lambda a: get_trader_profile(a["address"], response_format=a["response_format"]),
        _profile_subjects,
        _profile_card,
        PROFILE_ROLES,
    ),
    GIFTS: Tool(
        GIFTS,
        _function(GIFTS, (
            f"Поиск подарков Telegram в блокчейне TON по коллекции (обязательно, от 1 до {MAX_COLLECTIONS}) и признакам: "
            "модель, фон, символ. Отдаёт 5 подарков: адрес, владелец, цена продажи сейчас, за сколько куплен, паттерны "
            "(красивые номера, монохром, редкие связки) и сводку по выборке (мин. видимая цена среди подходящих, медиана, доля на продаже — не флор всей коллекции). Вызывай, когда "
            "пользователь ищет подарок по признакам или паттерну. Коллекция не названа — попроси назвать и не вызывай. "
            "Признаки передавай как написал пользователь, ненужные — null: код сам сопоставит и вернёт варианты, если "
            "признак неоднозначный. order: cheapest (по умолчанию), recent (недавно купленные), on_sale (только на продаже), "
            "not_on_sale (только не выставленные); page — следующие 5; опционально min_price_gram/max_price_gram, "
            "pattern (pretty_number, low_number, repdigit, palindrome, monochrome), owner_active_days (1–365 дн. для поиска "
            "активных держателей). Один вызов на вопрос: если результат просит уточнить — спроси пользователя. Только чтение."),
            {"collections": {"type": "array", "items": {"type": "string"},
                             "description": "Названия коллекций или подарков, как у пользователя (Plush Pepe)."},
             "model": {**_NULLABLE, "description": "Модель подарка или null."},
             "backdrop": {**_NULLABLE, "description": "Фон подарка (можно по-русски) или null."},
             "symbol": {**_NULLABLE, "description": "Символ (узор) подарка или null."},
             "order": {"type": ["string", "null"], "enum": [*ORDERS, None]},
             "page": {"type": ["integer", "null"]},
             "min_price_gram": {"type": ["number", "null"], "description": "Мин. цена продажи в GRAM или null."},
             "max_price_gram": {"type": ["number", "null"], "description": "Макс. цена продажи в GRAM или null."},
             "pattern": {"type": ["string", "null"], "enum": [*PATTERNS, None], "description": "Фильтр паттерна или null."},
             "owner_active_days": {"type": ["integer", "null"], "description": "Активность владельца за N дней (1–365) или null."}}),
        {"collections": "names", "model": "text", "backdrop": "text", "symbol": "text", "order": "order",
         "page": "page", "min_price_gram": "price", "max_price_gram": "price",
         "pattern": "pattern", "owner_active_days": "days"},
        lambda a: get_gift_search(a["collections"], model=a["model"], backdrop=a["backdrop"], symbol=a["symbol"],
                                  order=a["order"], page=a["page"],
                                  min_price_gram=a["min_price_gram"], max_price_gram=a["max_price_gram"],
                                  pattern=a["pattern"], owner_active_days=a["owner_active_days"]),
        _gift_subjects,
        gift_card,
        GIFT_ROLES,
        # one call per question, as wallets (ADR-0076): on a too wide search Mistral called it five times
        # with invented traits instead of asking (eval 2026-11-17)
        max_calls=1,
    ),
    JETTON: Tool(
        JETTON,
        _function(JETTON, (
            "Жетон TON (токен стандарта TEP-74) по адресу его мастера: в списке ли Tonkeeper, админ и можно ли "
            "допечатать, выпуск и держатели, где торгуется, цена сейчас и час, сутки, неделю, месяц назад "
            "в GRAM и долларах, торговля, ликвидность, кривая лаунчпада, метки STON.fi и оценка DeDust, "
            "проверка продажи, сигналы риска. Вызывай на любой вопрос о жетоне. Адреса нет, но есть "
            "название жетона — передай name, address null; иначе address, name null. Адрес NFT или кошелька "
            "сюда не подходит. Только чтение. response_format: concise (по умолчанию) или detailed "
            "(точное число держателей и все метки; дольше)."),
            {"address": {**_NULLABLE, "description": "Адрес мастера жетона дословно из вопроса, или null."},
             "name": {**_NULLABLE, "description": "Название или символ жетона дословно из вопроса, если адреса нет; иначе null."},
             "response_format": _FORMAT}),
        {"address": "jetton_address", "name": "jetton_name", "response_format": "format"},
        lambda a: get_jetton(a["address"], name=a["name"], response_format=a["response_format"]),
        _jetton_subjects,
        jetton_card,
        JETTON_ROLES,
        max_calls=1,
    ),
    OFFER: Tool(
        OFFER,
        _function(OFFER, (
            "Разбор сделки (оффера) TON по адресу её контракта: эскроу обмена Mena (SwapEscrow, SwapEscrowNosup, "
            "SwapEscrowV2), обмен и продажа набора NFT Marketapp (P2P-обмен v1/v2, NftBundleSale), обмен Getgems "
            "(NftSwap), продажа с фиксированной ценой (Getgems/Marketapp, включая жетоны), аукцион (NftAuction), "
            "оффер цены (NftOffer) и коллекционный оффер (CollectionOffer), а также покупка и аукцион Fragment "
            "(usernames, анонимные номера, подарки Telegram — контракт teleitem). "
            "Проверяет стороны, владение и подлинность NFT, SBT, жетоны, условия, фазу, комиссии/роялти, ориентир цены "
            "подарков, сигналы риска. Вызывай, когда пользователь спрашивает про сделку, обмен, эскроу, оффер, аукцион "
            "или контракт продажи по адресу контракта сделки (для Fragment — адрес самого предмета на аукционе или "
            "продаже). Адрес обычного кошелька или жетона сюда не подходит. Только чтение. response_format: concise "
            "(по умолчанию) или detailed."),
            {"address": {"type": "string", "description": "Адрес контракта сделки дословно из вопроса пользователя."},
             "response_format": _FORMAT}),
        {"address": "address", "response_format": "format"},
        lambda a: check_offer_contract(a["address"], response_format=a["response_format"]),
        _offer_subjects,
        offer_card,
        OFFER_ROLES,
        max_calls=1,
    ),
    PORTFOLIO: Tool(
        PORTFOLIO,
        _function(PORTFOLIO, (
            "Портфель (состав активов) одного кошелька TON: баланс GRAM, проверенные жетоны (Tonkeeper) и число "
            "непроверенных, все NFT и подарки Telegram (включая выставленные на продажу с ценами и ориентирами "
            "флора), группировка по коллекциям и ориентировочная оценка портфеля в GRAM. Вызывай на вопросы "
            "«что лежит на кошельке», «какие подарки/NFT/жетоны у кошелька», «сколько стоит портфель». Для проверки "
            "возраста, источника пополнения и связей между кошельками используй ton_wallets. Только чтение. "
            "response_format: concise (по умолчанию) или detailed."),
            {"address": {"type": "string", "description": "Адрес кошелька дословно из вопроса пользователя."},
             "response_format": _FORMAT}),
        {"address": "address", "response_format": "format"},
        lambda a: get_portfolio(a["address"], response_format=a["response_format"]),
        _portfolio_subjects,
        portfolio_card,
        PORTFOLIO_ROLES,
        max_calls=1,
    ),
    MARKET: Tool(
        MARKET,
        _function(MARKET, (
            "Сканер рынка NFT и держателей в блокчейне TON (Getgems, Marketapp, Fragment, Mena). Пять режимов (scope): "
            "underpriced (быстрый локальный скан недооценённых подарков Telegram по ВСЕМ 122 индексированным коллекциям "
            "или по одной коллекции с автообновлением устаревшего индекса — ищет лоты ниже 2-го конкурента среди всех "
            "прайсовых листингов; поддерживается deal_kind: sale — фикс. продажи, auction — аукционы для расчёта max_bid, "
            "all — оба; кандидатов обязательно перепроверять вживую через ton_check_offer), "
            "instant_sell (сканер коллекционных офферов Instant Sell на Getgems и Marketapp: реальные биды, спред к чистому "
            "фикс-флору, безопасный потолок бида max_safe_bid и порог авто-отмены; при заданном GETGEMS_API_KEY также читает "
            "полный стакан 0/N, Trait Offers и оффчейн-флор Getgems), "
            "listings (активные продажи и аукционы КОНКРЕТНОЙ коллекции — обязательно передай collection: название из "
            "реестра или адрес), deals (живая лента свежих активных продаж, аукционов и P2P-обменов по всему рынку "
            "без указания коллекции), holders (активные кошельки-держатели невыставленных NFT конкретной коллекции с "
            "живым балансом GRAM и датой активности — подходит и для офферов/обменов по невыставленным подаркам, "
            "и для поиска платёжеспособных покупателей через min_balance_gram). Для поиска подарков по признакам используй ton_gift_search. Только чтение."),
            {"scope": {"type": ["string", "null"], "enum": [*SCOPES, None], "description": "underpriced | instant_sell | listings | deals | holders."},
             "collection": {**_NULLABLE, "description": "Название коллекции из реестра или её адрес (обязательно для listings и holders; опционально для underpriced/deals/instant_sell) или null."},
             "marketplace": {"type": ["string", "null"], "enum": [*MARKETPLACES, None], "description": "Фильтр площадки или null."},
             "deal_kind": {"type": ["string", "null"], "enum": [*DEAL_KINDS, None], "description": "all | sale | auction | swap."},
             "driver": {"type": ["string", "null"], "enum": [*DRIVERS, None], "description": "Для underpriced: auto (model+backdrop+pattern+collection) | model | backdrop | symbol | pattern | collection | all, или null."},
             "min_price_gram": {"type": ["number", "null"], "description": "Мин. цена в GRAM или null."},
             "max_price_gram": {"type": ["number", "null"], "description": "Макс. цена в GRAM или null."},
             "max_auction_hours": {"type": ["number", "null"], "description": "Для underpriced + auction: макс. часов до окончания аукциона (1–8760, напр. 72) или null."},
             "owner_active_days": {"type": ["integer", "null"], "description": "Для holders: активность владельца за N дней (1–365) или null."},
             "min_nfts_in_collection": {"type": ["integer", "null"], "description": "Для holders: мин. число NFT у кошелька (по умолчанию 1) или null."},
             "min_balance_gram": {"type": ["number", "null"], "description": "Для holders: мин. баланс кошелька в GRAM (для поиска платёжеспособных покупателей) или null."},
             "limit": {"type": ["integer", "null"], "description": "Сколько позиций вернуть (1–20, по умолчанию 10)."},
             "response_format": _FORMAT}),
        {"scope": "market_scope", "collection": "market_collection", "marketplace": "marketplace",
         "deal_kind": "deal_kind", "driver": "market_driver", "min_price_gram": "price", "max_price_gram": "price",
         "max_auction_hours": "auction_hours",
         "owner_active_days": "days", "min_nfts_in_collection": "min_count", "min_balance_gram": "price",
         "limit": "market_limit",
         "response_format": "format"},
        lambda a: get_market_search(
            scope=a["scope"], collection=a["collection"], marketplace=a["marketplace"],
            deal_kind=a["deal_kind"], driver=a["driver"], min_price_gram=a["min_price_gram"], max_price_gram=a["max_price_gram"],
            max_auction_hours=a["max_auction_hours"],
            owner_active_days=a["owner_active_days"], min_nfts_in_collection=a["min_nfts_in_collection"],
            min_balance_gram=a["min_balance_gram"],
            limit=a["limit"], response_format=a["response_format"],
        ),
        _market_subjects,
        market_card,
        MARKET_ROLES,
        max_calls=1,
    ),
}

SCHEMAS = [t.schema for t in TOOLS.values()]
