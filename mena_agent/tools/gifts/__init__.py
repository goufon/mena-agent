"""Tool "gift search" (spec: docs/specs/05-gift-search.md).

Telegram gifts of 1-3 registry collections by model, backdrop and symbol: owner, price
on sale now, price paid. Layers as in the other tools: fetch (network) -> traits and
search (pure) -> card for the model.
"""

from __future__ import annotations

import difflib
import time
from fractions import Fraction

from mena_agent.chain.units import GRAM, GRAM_DECIMALS, fmt, iso_time
from mena_agent.detectors.signals import instructions
from mena_agent.registry import load as load_registry
from mena_agent.ton.toncenter import ToncenterClient
from mena_agent.tools.nft_history import get_nft_history
from mena_agent.untrusted import clean

from .fetch import MAX_OWNER_ACTIVITY, detect_unflagged_sales, fresh_states, owner_last_activity, sale_prices
from .patterns import PATTERNS, detect_patterns, matches_pattern
from .search import HISTORY_LIMIT, ORDERS, select
from .store import GiftStore
from .traits import match

TRAITS = ("model", "backdrop", "symbol")
MAX_COLLECTIONS = 3
MAX_FRESH = 2000  # gifts whose owner and listing are asked now: 40 requests; more -> ask for a trait (ADR-0079)
NOT_VISIBLE = [
    "подарки, которые не выведены из Telegram в блокчейн",
    "продажи и цены внутри Telegram: там подарок может стоить иначе",
    "цены на площадках, которые держат подарок у себя без открытого контракта продажи",
]


def _gram(nano: int) -> str:
    return fmt(Fraction(nano, 10**GRAM_DECIMALS))


def last_purchase(history: dict) -> dict | None:
    """The price the current holder paid, when the chain shows it: the last sale was to the
    holder (the one who listed it, if it is on sale) and was paid in GRAM only, exactly.
    Anything else -> None: no line, never «unknown» (spec 05)."""
    owner = history.get("owner") or {}
    holder = owner.get("real_owner") or owner.get("address")
    sales = [s for s in history.get("sales") or [] if s.get("kind", "sale") == "sale"]
    if not holder or not sales or sales[-1].get("buyer") != holder:
        return None
    payment = sales[-1].get("payment") or []
    if len(payment) != 1 or payment[0].get("currency") != GRAM or not payment[0].get("exact"):
        return None
    nano = int(payment[0]["minimal_units"])
    return {"nano": nano, "price_gram": _gram(nano), "marketplace": sales[-1].get("marketplace"),
            "time": sales[-1].get("time")}


def _empty(**extra) -> dict:
    return {"shown": [], "total": 0, "errors": [], **extra}


def _to_nano(val: float | int | str | None) -> int | None:
    if val is None:
        return None
    try:
        frac = Fraction(str(val))
    except (ValueError, ZeroDivisionError):
        return None
    if frac < 0:
        return None
    return int(frac * 10**GRAM_DECIMALS)


def _row(
    row: dict,
    collection: str,
    *,
    patterns: list[str] | None = None,
    owner_activity: dict[str, int | None] | None = None,
    now_ts: int | None = None,
) -> dict:
    g, listed = row["gift"], row["listed"]
    untrusted_block = {"name": clean(g["name"]), **{t: clean(g[t]) for t in TRAITS}}
    owner_addr = g["real_owner"] or g["owner"]
    out = {"kind": row["kind"], "address": g["address"], "number": g["number"], "collection": collection,
           "owner": owner_addr, "on_sale": listed is not None,
           # chain text: the gift's name and traits are cleaned and kept apart, never instructions
           "untrusted": untrusted_block}
    if patterns:
        out["patterns"] = patterns
    if owner_activity and owner_addr in owner_activity and owner_activity[owner_addr] is not None:
        last_ts = owner_activity[owner_addr]
        out["owner_last_active"] = iso_time(last_ts)
        if now_ts is not None:
            out["owner_active_days_ago"] = max(0, (now_ts - last_ts) // 86_400)
    instr = instructions(untrusted_block, owner="подарка")
    if instr["detected"]:
        out["signals"] = {"instructions_in_owner_text": instr}
    if listed and not g["real_owner"] and g["owner"] == g["sale_contract"]:
        out["owner_unknown"] = True  # in a sale contract that does not name who listed it
    if listed == "priced":
        out["sale"] = {"gram": _gram(row["price"].nano)}
    elif listed == "jettons":
        out["sale"] = {"jettons_only": True}  # which jetton and how much: not determined (spec 05)
    elif listed == "hidden":
        out["sale"] = {"price_hidden": True}
    if "purchase" in row:
        p = row["purchase"]
        out["purchase"] = {"gram": p["price_gram"], "marketplace": p["marketplace"], "time": p["time"]}
    return out


def get_gift_search(collections: list[str], *, model: str | None = None, backdrop: str | None = None,
                    symbol: str | None = None, order: str = "cheapest", page: int = 1,
                    min_price_gram: float | int | str | None = None,
                    max_price_gram: float | int | str | None = None,
                    pattern: str | None = None,
                    owner_active_days: int | None = None,
                    now: int | None = None,
                    client: ToncenterClient | None = None, store: GiftStore | None = None) -> dict:
    """Gifts of 1-3 registry gift collections with the wanted traits; five at a time.

    Traits come from our own store (ADR-0079); a collection not in it yet is loaded now.
    Owner and listing are asked fresh, only for the gifts that fit."""
    if not collections:
        return _empty(errors=["не названа коллекция: поиск подарков — только по коллекции, попроси её назвать"])
    if order not in ORDERS:
        return _empty(errors=[f"order должен быть одним из {ORDERS}"])
    if pattern is not None and pattern not in PATTERNS:
        return _empty(errors=[f"pattern должен быть одним из {PATTERNS}"])
    min_nano = _to_nano(min_price_gram) if min_price_gram is not None else None
    max_nano = _to_nano(max_price_gram) if max_price_gram is not None else None
    if min_price_gram is not None and min_nano is None:
        return _empty(errors=["min_price_gram должно быть неотрицательным числом"])
    if max_price_gram is not None and max_nano is None:
        return _empty(errors=["max_price_gram должно быть неотрицательным числом"])
    if min_nano is not None and max_nano is not None and min_nano > max_nano:
        return _empty(errors=["min_price_gram больше max_price_gram"])
    if owner_active_days is not None and (
        not isinstance(owner_active_days, int) or isinstance(owner_active_days, bool) or not 1 <= owner_active_days <= 365
    ):
        return _empty(errors=["owner_active_days — целое число от 1 до 365"])
    registry = load_registry()
    names = [n for c in registry.gift_collections() for n in (c.name, c.alias) if n]
    found, unknown = [], {}
    for name in collections[:MAX_COLLECTIONS]:
        entry = registry.collection_by_name(name)
        if entry is None or not entry.gift:
            unknown[name] = difflib.get_close_matches(name, names, n=5, cutoff=0.5)
        elif entry not in found:
            found.append(entry)
    if unknown:
        return _empty(unknown_collections=unknown,
                      next_step="скажи, что такой коллекции подарков нет в реестре, предложи похожие; поиск снова не вызывай")

    own_client, own_store = client is None, store is None
    client = client or ToncenterClient()
    store = store or GiftStore()
    now_ts = now or int(time.time())
    owner_activity: dict[str, int | None] = {}
    owner_activity_checked: int | None = None
    try:
        errors = []
        addresses = [e.address for e in found]
        for entry in found:
            if store.synced_at(entry.address) is None and store.sync(client, entry.address) is None:
                errors.append(f"признаки коллекции «{entry.name}» не загружены")
        wanted, no_match = {}, {}
        for trait, asked in zip(TRAITS, (model, backdrop, symbol)):
            if asked:
                value, options = match(asked, store.values(addresses, trait), trait)
                if value:
                    wanted[trait] = value
                else:
                    no_match[trait] = options
        if no_match:
            return _empty(no_match=no_match, errors=errors,
                          next_step="перечисли пользователю варианты и спроси, какой нужен; поиск снова не вызывай")
        fits = store.find(addresses, wanted)
        if pattern is not None:
            fits = [g for g in fits if matches_pattern(pattern, g.get("number"), g.get("model"), g.get("backdrop"))]
        if len(fits) > MAX_FRESH:
            return _empty(total=len(fits), too_many_matches=len(fits), max_fresh=MAX_FRESH, wanted=wanted,
                          collections=[e.name for e in found], errors=errors,
                          next_step="попроси пользователя назвать признак (модель, фон или символ) и не вызывай "
                                    "поиск снова: свои признаки не придумывай")
        combos, coll_totals = store.combo_stats(addresses)
        states, errs = fresh_states(client, [g["address"] for g in fits])
        errors += errs
        alias = {e.address: e.alias or e.name for e in found}
        gifts = [{**g, **states[g["address"]], "name": alias[g['collection']] + (f" #{g['number']}" if g['number'] else "")}
                 for g in fits if g["address"] in states]
        # taken back into Telegram: the NFT sits on the gift gateway (ADR-0070) — not a person's gift, not for
        # sale on chain; counted apart and never shown with the gateway as the owner (owner 2026-11-20)
        gateways = registry.gift_gateways
        on_gateway = [(g.get("real_owner") or g.get("owner")) in gateways for g in gifts]
        in_telegram = [g for g, t in zip(gifts, on_gateway) if t]
        gifts = [g for g, t in zip(gifts, on_gateway) if not t]
        prices, errs = sale_prices(client, gifts, registry)
        errors += errs
        extra_prices, extra_contracts, extra_errs = detect_unflagged_sales(client, gifts, registry)
        errors += extra_errs
        if extra_contracts:
            prices = {**prices, **extra_prices}
            gifts = [
                {**g, "on_sale": True, "sale_contract": extra_contracts[g["address"]][0],
                 "real_owner": extra_contracts[g["address"]][1]}
                if (g["address"] in extra_contracts and extra_contracts[g["address"]][1] not in gateways)
                else g
                for g in gifts
            ]

        if owner_active_days is not None and gifts:
            # Prioritize candidate owners relevant to `order` before capping at MAX_OWNER_ACTIVITY
            if order == "not_on_sale":
                ordered_pool = [g for g in gifts if not g["on_sale"]]
            elif order == "on_sale":
                ordered_pool = [g for g in gifts if g["on_sale"]]
            else:
                ordered_pool = gifts
            cand_owners = [g.get("real_owner") or g.get("owner") for g in ordered_pool]
            owner_activity, errs = owner_last_activity(client, cand_owners, limit=MAX_OWNER_ACTIVITY)
            errors += errs
            owner_activity_checked = len(owner_activity)
            cutoff = now_ts - owner_active_days * 86_400
            gifts = [
                g for g in gifts
                if (o := g.get("real_owner") or g.get("owner")) in owner_activity
                and owner_activity[o] is not None
                and owner_activity[o] >= cutoff
            ]

        first = select(gifts, wanted, prices, None, order, page,
                       min_price_nano=min_nano, max_price_nano=max_nano, now_ts=now_ts)
        purchases = {}
        for address in first["needs_history"]:
            if (bought := last_purchase(get_nft_history(address, response_format="detailed", client=client))):
                purchases[address] = bought
        result = select(gifts, wanted, prices, purchases, order, page,
                        min_price_nano=min_nano, max_price_nano=max_nano, now_ts=now_ts)
        as_of = min((store.synced_at(a) or 0) for a in addresses)
    finally:
        if own_client:
            client.close()
        if own_store:
            store.close()
    name_of = {e.address: e.name for e in found}
    shown_rows = []
    for r in result["shown"]:
        g = r["gift"]
        c_addr = g["collection"]
        pats = detect_patterns(
            g.get("number"), g.get("model"), g.get("backdrop"),
            combo_count=combos.get((c_addr, g.get("model"), g.get("backdrop"))),
            collection_total=coll_totals.get(c_addr),
        )
        shown_rows.append(_row(r, name_of[c_addr], patterns=pats, owner_activity=owner_activity, now_ts=now_ts))
    filters_out = {}
    if min_nano is not None:
        filters_out["min_price_gram"] = _gram(min_nano)
    if max_nano is not None:
        filters_out["max_price_gram"] = _gram(max_nano)
    if pattern is not None:
        filters_out["pattern"] = pattern
    if owner_active_days is not None:
        filters_out["owner_active_days"] = owner_active_days
        filters_out["owner_activity_checked"] = owner_activity_checked
    out = {
        "collections": [e.name for e in found],
        "wanted": wanted,
        "order": order,
        "page": page,
        "shown_count": len(shown_rows),
        "shown": shown_rows,
        "total": result["total"],
        "on_sale_total": result["on_sale_total"],
        "price_hidden": result["price_hidden"],
        "market_stats": result["market_stats"],
        "no_state": len(fits) - len(gifts) - len(in_telegram) if owner_active_days is None else 0,
        "in_telegram": len(in_telegram),
        "too_many_for_order": result["too_many_for_order"],
        "history_limit": HISTORY_LIMIT,
        "traits_as_of": iso_time(int(as_of)) if as_of else None,
        "other_orders": [o for o in ORDERS if o != order],
        "not_visible": NOT_VISIBLE,
        "errors": errors,
    }
    if filters_out:
        out["filters"] = filters_out
    return out
