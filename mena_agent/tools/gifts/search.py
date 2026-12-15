"""Which gifts fit and which five to show (spec 05). Pure: no network.

Called twice: first without purchases — it says which gifts need their history (the
price paid); then with them. A history costs requests per gift, so orders by the price
paid or by date work only for at most HISTORY_LIMIT candidates.

Default order (owner 2026-11-15): the five cheapest on sale; under them up to two gifts
not on sale that were bought for less than the dearest of those five.
"""

from __future__ import annotations

from fractions import Fraction

from mena_agent.chain.sale_data import SalePrice
from mena_agent.chain.units import GRAM_DECIMALS, fmt

ORDERS = ("cheapest", "recent", "on_sale", "not_on_sale")
PAGE_SIZE = 5
EXTRA_NOT_ON_SALE = 2
HISTORY_LIMIT = 20
_LAST = float("inf")


def _listed(gift: dict, price: SalePrice | None) -> str | None:
    """priced | jettons | hidden for a gift on sale; None when not on sale."""
    if not gift["on_sale"]:
        return None
    if price is None or price.complete:
        return "hidden"  # no contract we can read, or the contract is already sold or cancelled
    if price.nano > 0:
        return "priced"
    return "jettons" if price.jettons else "hidden"


def _market_stats(fits: list[dict], listed: dict[str, str | None], prices: dict[str, SalePrice],
                  purchases: dict[str, dict] | None, *, now_ts: int | None = None) -> dict:
    priced_nanos = sorted(
        prices[g["address"]].nano for g in fits
        if listed[g["address"]] == "priced" and g["address"] in prices
    )
    min_price_gram = fmt(Fraction(priced_nanos[0], 10**GRAM_DECIMALS)) if priced_nanos else None
    median_gram = None
    if len(priced_nanos) >= 2:
        mid = len(priced_nanos) // 2
        med = Fraction(priced_nanos[mid]) if len(priced_nanos) % 2 else Fraction(priced_nanos[mid - 1] + priced_nanos[mid], 2)
        median_gram = fmt(med / 10**GRAM_DECIMALS)
    on_sale_n = sum(1 for v in listed.values() if v is not None)
    listed_ratio = fmt(Fraction(round((on_sale_n / len(fits)) * 1000), 10)) + "%" if fits else None

    out: dict = {
        "subset_min_price_gram": min_price_gram,
        "median_listed_gram": median_gram,
        "priced_on_sale": len(priced_nanos),
        "listed_ratio_pct": listed_ratio,
        "scope_note": "только по отфильтрованной выборке, не флор всей коллекции",
    }
    if purchases is not None and now_ts is not None:
        from datetime import datetime, timezone
        s7 = s30 = 0
        for p in purchases.values():
            t = p.get("time")
            if not t:
                continue
            try:
                dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
                age = now_ts - int(dt.astimezone(timezone.utc).timestamp())
            except ValueError:
                continue
            if 0 <= age <= 7 * 86_400:
                s7 += 1
            if 0 <= age <= 30 * 86_400:
                s30 += 1
        out["recent_sales_7d"] = s7
        out["recent_sales_30d"] = s30
    return out


def select(gifts: list[dict], wanted: dict[str, str], prices: dict[str, SalePrice],
           purchases: dict[str, dict] | None, order: str, page: int, *,
           min_price_nano: int | None = None, max_price_nano: int | None = None,
           now_ts: int | None = None) -> dict:
    fits = [g for g in gifts if all(g.get(trait) == value for trait, value in wanted.items())]
    listed_all = {g["address"]: _listed(g, prices.get(g["address"])) for g in fits}
    stats = _market_stats(fits, listed_all, prices, purchases, now_ts=now_ts)

    if min_price_nano is not None or max_price_nano is not None:
        filtered = []
        for g in fits:
            a = g["address"]
            if listed_all[a] != "priced":
                continue
            nano = prices[a].nano
            if min_price_nano is not None and nano < min_price_nano:
                continue
            if max_price_nano is not None and nano > max_price_nano:
                continue
            filtered.append(g)
        fits = filtered

    listed = {g["address"]: listed_all[g["address"]] for g in fits}
    on_sale = [g for g in fits if listed[g["address"]]]
    not_on_sale = [g for g in fits if not listed[g["address"]]]
    paid = purchases or {}

    def by_price(g):
        kind = listed[g["address"]]
        rank = {"priced": 0, "jettons": 1, "hidden": 2}[kind]
        return rank, prices[g["address"]].nano if kind == "priced" else 0, g["number"] or 0

    def by_paid(g):
        bought = paid.get(g["address"])
        return (bought["nano"] if bought else _LAST), g["number"] or 0

    def newest_first(pool):
        known = [g for g in pool if g["address"] in paid]
        return (sorted(known, key=lambda g: paid[g["address"]]["time"], reverse=True)
                + sorted((g for g in pool if g["address"] not in paid), key=by_number))

    def by_number(g):
        return g["number"] or 0

    too_many = None
    candidates: list[dict] = []  # gifts whose price paid the order (or the extra rows) needs
    if order == "on_sale":
        ranking = sorted(on_sale, key=by_price)
    elif order in ("not_on_sale", "recent"):
        pool = not_on_sale if order == "not_on_sale" else fits
        if len(pool) <= HISTORY_LIMIT:
            candidates = pool
            ranking = sorted(pool, key=by_paid) if order == "not_on_sale" else newest_first(pool)
        else:
            too_many = len(pool)
            ranking = sorted(pool, key=by_number)
    else:
        rest = not_on_sale
        if len(not_on_sale) <= HISTORY_LIMIT:
            candidates = not_on_sale
            rest = sorted(not_on_sale, key=by_paid)
        else:
            rest = sorted(not_on_sale, key=by_number)
        ranking = sorted(on_sale, key=by_price) + rest

    start = (page - 1) * PAGE_SIZE
    shown = [{"gift": g, "kind": "page"} for g in ranking[start:start + PAGE_SIZE]]
    if order == "cheapest" and page == 1 and purchases is not None and candidates:
        dearest = max((prices[x["gift"]["address"]].nano for x in shown
                       if listed[x["gift"]["address"]] == "priced"), default=None)
        on_page = {x["gift"]["address"] for x in shown}
        if dearest is not None:
            cheaper = [g for g in candidates if g["address"] not in on_page
                       and g["address"] in paid and paid[g["address"]]["nano"] < dearest]
            shown += [{"gift": g, "kind": "cheaper_not_on_sale"}
                      for g in sorted(cheaper, key=by_paid)[:EXTRA_NOT_ON_SALE]]
    for row in shown:
        address = row["gift"]["address"]
        row["listed"] = listed[address]
        row["price"] = prices.get(address) if row["listed"] in ("priced", "jettons") else None
        if address in paid:
            row["purchase"] = paid[address]
    needs = list(dict.fromkeys([x["gift"]["address"] for x in shown] + [g["address"] for g in candidates]))
    return {
        "shown": shown,
        "total": len(fits),
        "on_sale_total": len(on_sale),
        "price_hidden": sum(1 for k in listed.values() if k == "hidden"),
        "order": order,
        "page": page,
        "needs_history": needs,
        "too_many_for_order": too_many,
        "market_stats": stats,
    }
