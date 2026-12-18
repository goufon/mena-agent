"""Trader profile from a wallet's NFT deals (spec 04, § 6 Ж). Pure: no network.

Not about risk — about who is in front of you: what they trade, where, at what prices,
how long they hold, and whether they made or lost money on NFTs they bought and sold.

Everything is within the window of deals (the wallet's last N actions), and the result
says which period. Realized profit counts only an NFT bought AND later sold in the window,
both for GRAM: bought before the window -> profit unknown, never zero; paid in jettons ->
not comparable without a rate, listed apart. A sale counts what the seller got on hand
(the GRAM the sale contract sent it in the deal's trace, after fee and royalty); where that is
not seen, the deal price, and the profit there is an upper bound.
"""

from __future__ import annotations

from collections import Counter
from fractions import Fraction
from statistics import median

from mena_agent.chain.units import GRAM_DECIMALS, fmt

from mena_agent.detectors.signals import _utime


def _gram(deal: dict) -> int | None:
    """The exact GRAM price in nano; None if paid otherwise or not exactly seen."""
    pay = deal.get("payment") or []
    exact = [p for p in pay if p.get("exact")]
    if len(exact) == 1 and exact[0]["currency"] == "GRAM":
        return int(exact[0]["minimal_units"])
    return None


def _g(nano: int | Fraction) -> str:
    return fmt(Fraction(nano, 10**GRAM_DECIMALS))


def _prices(nanos: list[int]) -> dict | None:
    if not nanos:
        return None
    return {"count": len(nanos), "total": _g(sum(nanos)), "median": _g(Fraction(median(nanos))),
            "min": _g(min(nanos)), "max": _g(max(nanos))}


# how an NFT sold without a purchase in the window came to the wallet (tools.wallet.deals.arrival)
WITHOUT_PURCHASE = {
    "before_window": "получены до окна",
    "telegram": "вывод из Telegram через шлюз подарков; цена в Telegram (звёзды) в блокчейне не видна",
    "minted": "выпуск прямо на кошелёк (так выводят подарки из Telegram и выпускают новые NFT); цены покупки в блокчейне нет",
    "swap": "обмен на другие NFT; цены в GRAM нет",
    "from_wallet": "перевод от другого кошелька без оплаты (подарок или свой кошелёк)",
    "from_contract": "от контракта без видимой оплаты",
}


def _how(deal: dict) -> str:
    return (deal.get("arrived") or {}).get("how") or "before_window"  # deals recorded before 2026-11-15


def _without_purchase(sold: list[dict]) -> list[dict]:
    """Sold with no purchase in the window, by how the NFT came. What the wallet got for them is
    shown, never as profit: the cost is unknown (stars in Telegram, a gift, older than the window).
    Got on hand where seen, else the GRAM price (an upper bound); jetton payments are left out."""
    out = []
    for how, meaning in WITHOUT_PURCHASE.items():
        rows = [d for d in sold if _how(d) == how]
        if not rows:
            continue
        gram = [d for d in rows if _gram(d) is not None]
        got = sum(d["seller_got_nano"] if d.get("seller_got_nano") is not None else _gram(d) for d in gram)
        exact = all(d.get("seller_got_nano") is not None for d in gram)
        # where the fee is not seen the price is an upper bound: say so in the field name itself,
        # models dropped a separate «exact: false» flag and wrote «got 3847» (2026-11-15)
        key = "got_gram" if exact else "got_gram_at_most"
        out.append({"how": how, "meaning": meaning, "sold": len(rows), "for_gram": len(gram),
                    **({key: _g(got)} if gram else {})})
    return out


def profile(result: dict) -> dict:
    """`result` is tools.wallet.deals.deals(...) output."""
    wallet = result["wallet"]
    sales = result.get("sales") or []
    bought = [d for d in sales if d["buyer"] == wallet]
    sold = [d for d in sales if d["seller"] == wallet]
    swaps = {d.get("trace_id") or d["nft"] for d in result.get("swaps") or []}

    collections: dict[str, Counter] = {}
    for kind, rows in (("bought", bought), ("sold", sold), ("swapped", result.get("swaps") or [])):
        for d in rows:
            collections.setdefault(d.get("collection") or "неизвестна", Counter())[kind] += 1
    top = sorted(collections.items(), key=lambda kv: -sum(kv[1].values()))

    # realized: each sale matched with the last purchase of the same NFT before it
    last_buy: dict[str, dict] = {}
    closed, no_buy, not_gram = [], [], 0
    for d in sorted(bought + sold, key=lambda d: (d["time"], d.get("lt") or 0)):
        if d["buyer"] == wallet:
            last_buy[d["nft"]] = d
            continue
        b = last_buy.pop(d["nft"], None)
        if b is None:
            no_buy.append(d)
            continue
        pb, ps = _gram(b), _gram(d)
        if pb is None or ps is None:
            not_gram += 1
            continue
        got = d.get("seller_got_nano")
        closed.append({"nft": d["nft"], "bought": {"time": b["time"], "gram": _g(pb)},
                       "sold": {"time": d["time"], "gram": _g(ps), **({"got_gram": _g(got)} if got is not None else {})},
                       "profit_gram": _g((got if got is not None else ps) - pb),
                       "fees_known": got is not None,
                       "hours_held": round((_utime(d["time"]) - _utime(b["time"])) / 3600, 1),
                       "_p": (got if got is not None else ps) - pb})
    profits = [c.pop("_p") for c in closed]

    window = result.get("window") or {}
    w_actions = int(window.get("actions") or 0)
    w_from, w_to = window.get("from"), window.get("to")
    likely_service_wallet = False
    if w_actions >= 200 and not bought and not sold and not swaps and w_from and w_to:
        span_h = max(0.0, (_utime(w_to) - _utime(w_from)) / 3600.0)
        if span_h <= 48.0:
            likely_service_wallet = True

    return {
        "wallet": wallet,
        "window": result.get("window"),
        "likely_service_wallet": likely_service_wallet,
        "deals": {"bought": len(bought), "sold": len(sold), "swaps": len(swaps),
                  "owner_changes": len(result.get("owner_changes") or [])},
        "collections": [{"collection": c, **dict(n)} for c, n in top[:10]],
        "collections_total": len(collections),
        "marketplaces": dict(Counter(d.get("marketplace") or "не определена" for d in sales).most_common()),
        "buy_prices_gram": _prices([p for p in map(_gram, bought) if p is not None]),
        "sell_prices_gram": _prices([p for p in map(_gram, sold) if p is not None]),
        "paid_not_in_gram": sum(_gram(d) is None for d in sales),
        "realized": {
            "closed": len(closed),
            "profit_gram": _g(sum(profits)) if closed else None,
            "won": sum(p > 0 for p in profits), "lost": sum(p < 0 for p in profits), "even": sum(p == 0 for p in profits),
            "fees_unknown": sum(not c["fees_known"] for c in closed),
            "median_hours_held": round(median(c["hours_held"] for c in closed), 1) if closed else None,
            "sold_but_bought_before_window": sum(_how(d) == "before_window" for d in no_buy),
            "sold_without_purchase": _without_purchase(no_buy),
            "not_in_gram": not_gram,
            "still_held_or_moved": len(last_buy),
            "trades": closed,
        },
        "note": ("Только в просмотренном окне. Прибыль — то, что продавец получил на руки от контракта продажи (после "
                 "комиссии площадки и роялти), минус цена покупки; где комиссии не видны (fees_unknown) — "
                 "по цене сделки, и настоящая прибыль там меньше. Проданное без покупки в окне "
                 "(sold_without_purchase: пришло до окна, выведено из Telegram, выпущено на кошелёк, получено "
                 "обменом или переводом) — прибыль неизвестна, показано только полученное; оплата жетонами — не сравнивается без курса. Коллекция — как её указал "
                 "Toncenter, подлинность не проверена."),
    }
