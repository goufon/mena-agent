"""Raw data about one jetton (spec 06, § 5). Only downloads; judgements are in analyze.py.

Toncenter requests, concise (budget <= 25): master 1, creator 1, holders page 1 + 1 probe,
price 5 points x up to 2 pools (the "now" query also gives recent trading), GRAM/USD 5 points,
curve 1 if a launchpad. Exchange APIs: STON.fi pools + simulate, the big lists from the daily cache.
Problems go to the bundle instead of raising, so the card can say what was not received.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from mena_agent.chain import toncenter as tc
from mena_agent.markets import dedust, stonfi
from mena_agent.markets._http import error_text
from mena_agent.registry import Registry
from mena_agent.ton.address import to_friendly
from mena_agent.ton.toncenter import ToncenterClient, ToncenterError

from . import curve as curve_mod
from .analyze import POINTS

PAGE = 1000  # Toncenter's maximum page of jetton wallets (doc.json)
BRACKET = 20_000  # concise: "от 1000 до 20 000" or "больше 20 000" (owner 2026-11-19)
HOLDERS_MAX = 500_000  # detailed: deeper offsets time out on Toncenter (measured 2026-11-19)
PRICE_POOLS = 2  # the largest pools by GRAM reserve
RECENT = 100  # swaps per pool for trading counts
POINT_SWAPS = 5  # a few, to skip legs of other pairs
SELL_SHARE = 100  # sell check: 1 % of the jetton reserve of the largest STON.fi pool


class NotAMaster(Exception):
    pass


def _has_holder(client: ToncenterClient, master: str, number: int) -> bool:
    page = client.get("/jetton/wallets", [("jetton_address", master), ("limit", 1), ("offset", number - 1),
                                          ("exclude_zero_balance", "true")])
    return tc.has_rows(page)


def count_holders(client: ToncenterClient, master: str, *, detailed: bool, first_page: int) -> dict:
    """Non-zero holders by asking "is there holder #N" (owner 2026-11-19). first_page: rows on the first page."""
    count = {"exact": None, "at_least": first_page, "below": None, "approximate": True, "error": None}
    if first_page < PAGE:
        return {**count, "exact": first_page}
    try:
        if not _has_holder(client, master, BRACKET):
            low, high = PAGE, BRACKET
        elif not detailed:
            return {**count, "at_least": BRACKET}
        elif _has_holder(client, master, HOLDERS_MAX):
            return {**count, "at_least": HOLDERS_MAX}
        else:
            low, high = BRACKET, HOLDERS_MAX
        if not detailed:
            return {**count, "below": high}
        while high - low > 1:  # holder #low exists, #high does not
            middle = (low + high) // 2
            if _has_holder(client, master, middle):
                low = middle
            else:
                high = middle
        return {**count, "exact": low, "at_least": low}
    except ToncenterError as exc:
        return {**count, "error": f"Toncenter не ответил при подсчёте держателей: {exc}"}


def _page(client: ToncenterClient, pool: str, until: int | None, limit: int) -> list[dict]:
    """Raw jetton_swap actions of one pool, newest first."""
    params: list[tuple[str, Any]] = [("account", pool), ("action_type", "jetton_swap"), ("limit", limit),
                                     ("sort", "desc")]
    if until is not None:
        params.append(("end_utime", until))
    return tc.actions_of(client.get("/actions", params))


def _swaps(client: ToncenterClient, pool: str, until: int | None, limit: int) -> list[dict]:
    return [leg for action in _page(client, pool, until, limit) for leg in tc.jetton_swaps(action)]


def _points(client: ToncenterClient, pools: list[dict], now: int, errors: list[str]) -> tuple[dict, list, list]:
    """Swap legs per price point, plus the recent page (from the "now" query) and whether it is complete."""
    by_point: dict[str, list] = {p: [] for p in POINTS}
    recent, cover = [], []
    for pool in pools:
        for point, ago in POINTS.items():
            try:
                limit = RECENT if point == "now" else POINT_SWAPS
                actions = _page(client, pool["address"], None if point == "now" else now - ago, limit)
            except ToncenterError as exc:
                errors.append(f"обмены пула {pool['dex']}: {exc}")
                if point == "now":
                    cover.append({"complete": False, "oldest": None})
                continue
            legs = [leg for action in actions for leg in tc.jetton_swaps(action)]
            by_point[point] += legs
            if point == "now":
                recent += legs
                # complete = the page held fewer ACTIONS than asked (legs can be more or fewer than actions)
                cover.append({"complete": len(actions) < RECENT,
                              "oldest": min((tc.action_time(a) for a in actions), default=None)})
    return by_point, recent, cover


def collect(client: ToncenterClient, master: str, registry: Registry, *, detailed: bool, now: int,
            exchange: httpx.Client | None = None, cache_root: Path | None = None) -> dict:
    answer = client.get("/jetton/masters", [("address", master)])
    m = tc.jetton_master(answer)
    if m is None:
        raise NotAMaster(master)
    address = m["address"]
    errors: list[str] = []
    bundle: dict[str, Any] = {"master": m, "pool_errors": errors}

    try:
        bundle["created"] = tc.jetton_creation(
            client.get("/transactions", [("account", address), ("limit", 1), ("sort", "asc")]))
    except ToncenterError as exc:
        bundle["created"] = None
        errors.append(f"создатель жетона: {exc}")

    try:
        page = client.get("/jetton/wallets", [("jetton_address", address), ("limit", PAGE), ("sort", "desc"),
                                              ("exclude_zero_balance", "true")])
        holders = tc.jetton_holders(page)
        bundle["holders"] = holders[:20]
        bundle["holders_count"] = count_holders(client, address, detailed=detailed, first_page=len(holders))
    except ToncenterError as exc:
        bundle["holders"] = []
        bundle["holders_count"] = {"exact": None, "at_least": 0, "below": None, "approximate": True,
                                   "error": f"Toncenter не ответил: {exc}"}

    bundle["stonfi"] = stonfi.labels(address, client=exchange, cache_root=cache_root)
    bundle["dedust"] = dedust.labels(address, client=exchange, cache_root=cache_root)

    pools: list[dict] = []
    gram = None
    try:
        gram = stonfi.gram_address(client=exchange, cache_root=cache_root)
        pools += [p for p in stonfi.pools(to_friendly(address), gram, client=exchange) if not p["deprecated"]]
    except (httpx.HTTPError, ValueError, StopIteration) as exc:
        errors.append(error_text("STON.fi", exc))
    try:
        pools += dedust.pools(address, client=exchange, cache_root=cache_root)
    except (httpx.HTTPError, ValueError) as exc:
        errors.append(error_text("DeDust", exc))
    pools = [p for p in pools if p["reserve_jetton"] > 0 and p["reserve_gram"] > 0]
    pools.sort(key=lambda p: p["reserve_gram"], reverse=True)
    bundle["pools"] = pools

    top = pools[:PRICE_POOLS]
    bundle["swaps"], bundle["recent"], bundle["recent_cover"] = _points(client, top, now, errors)
    bundle["recent_complete"] = all(c["complete"] for c in bundle["recent_cover"])
    bundle["gram_usd"] = _gram_usd(client, registry, gram, now, exchange, errors)

    ston = next((p for p in pools if p["source"] == "STON.fi"), None)
    bundle["sell_check"] = None
    if ston and gram:
        units = max(ston["reserve_jetton"] // SELL_SHARE, 1)
        bundle["sell_check"] = stonfi.simulate_sell(to_friendly(address), units, gram, client=exchange)

    bundle["curve"] = None
    launchpad = curve_mod.launchpad_of(m, (bundle["created"] or {}).get("deployer"), registry)
    if launchpad:
        state = None
        lp = registry.launchpad_by_code(m["code_hash"])
        if lp and lp.get_method and lp.layout == "topblast10" and not launchpad["fake"]:  # only parsed layouts
            try:
                state = curve_mod.parse_curve(lp.layout, client.post(
                    "/runGetMethod", {"address": address, "method": lp.get_method, "stack": []}))
            except ToncenterError as exc:
                errors.append(f"кривая лаунчпада: {exc}")
        bundle["curve"] = {"launchpad": launchpad, "state": state}
    return bundle


def _gram_usd(client: ToncenterClient, registry: Registry, gram: str | None, now: int,
              exchange: httpx.Client | None, errors: list[str]) -> dict:
    """GRAM price in USDT at each point, from the largest STON.fi USDT/GRAM pool."""
    usdt = next((j.address for j in registry.jettons_by_name("USDT")), None)
    if not (usdt and gram):
        return {}
    try:
        pools = sorted(stonfi.pools(to_friendly(usdt), gram, client=exchange), key=lambda p: p["reserve_gram"], reverse=True)
    except (httpx.HTTPError, ValueError) as exc:
        errors.append(error_text("STON.fi", exc) + " (курс GRAM в долларах)")
        return {}
    if not pools:
        return {}
    out = {}
    for point, ago in POINTS.items():
        try:
            out[point] = _swaps(client, pools[0]["address"], None if point == "now" else now - ago, POINT_SWAPS)
        except ToncenterError as exc:
            errors.append(f"курс GRAM в долларах: {exc}")
    return out
