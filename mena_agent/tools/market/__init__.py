"""Tool "ton_market_search" (Stage 2, Step 2.2).

Full-chain market & unlisted-holder scanner on TON (100% Toncenter v3 + local GiftStore +
optional MENA_API_URL public listings; zero Getgems API, zero paid APIs).
"""

from __future__ import annotations

import difflib
from fractions import Fraction

from mena_agent.chain.units import GRAM_DECIMALS
from mena_agent.registry import load as load_registry
from mena_agent.ton.address import AddressError, normalize
from mena_agent.ton.toncenter import ToncenterClient
from mena_agent.tools.gifts.store import GiftStore

from .analyze import (
    DEAL_KINDS,
    DRIVERS,
    MARKETPLACES,
    SCOPES,
    analyze_deals,
    analyze_holders,
    analyze_instant_sell,
    analyze_listings,
    analyze_underpriced,
    decode_bundle_deals,
)
from .card import card
from .fetch import collect_deals, collect_holders, collect_instant_sell, collect_listings, enrich_deal_nfts
from .present import concise

FORMATS = ("concise", "detailed")
MAX_LIMIT = 20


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


def _resolve_collection(collection: str, registry) -> tuple[str | None, list[str]]:
    """Resolve either a TON address or a verified collection name from registry."""
    try:
        return normalize(collection), []
    except AddressError:
        pass
    entry = registry.collection_by_name(collection)
    if entry is not None:
        return entry.address, []
    names = [n for c in registry.collections.values() for n in (c.name, c.alias) if n]
    return None, difflib.get_close_matches(collection, names, n=5, cutoff=0.5)


def get_market_search(
    *,
    scope: str = "listings",
    collection: str | None = None,
    marketplace: str | None = None,
    deal_kind: str = "all",
    driver: str = "auto",
    min_price_gram: float | int | str | None = None,
    max_price_gram: float | int | str | None = None,
    max_auction_hours: float | int | None = None,
    owner_active_days: int | None = None,
    min_nfts_in_collection: int = 1,
    min_balance_gram: float | int | str | None = None,
    limit: int = 10,
    response_format: str = "concise",
    client: ToncenterClient | None = None,
    store: GiftStore | None = None,
    mena_listings: list[dict] | None = None,
    mena_api_url: str | None = None,
    getgems_api=None,
    now: int | None = None,
) -> dict:
    """Scan active TON listings/auctions, live marketplace deals/swaps, unlisted active holders, or underpriced gifts."""
    if response_format not in FORMATS:
        return {"complete": False, "errors": [f"response_format должен быть одним из {FORMATS}"]}
    if scope not in SCOPES:
        return {"complete": False, "errors": [f"scope должен быть одним из {SCOPES}"]}
    if marketplace is not None and marketplace.lower() not in MARKETPLACES:
        return {"complete": False, "errors": [f"marketplace должен быть одним из {MARKETPLACES}"]}
    if deal_kind not in DEAL_KINDS:
        return {"complete": False, "errors": [f"deal_kind должен быть одним из {DEAL_KINDS}"]}
    if driver not in DRIVERS:
        return {"complete": False, "errors": [f"driver должен быть одним из {DRIVERS}"]}
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_LIMIT:
        return {"complete": False, "errors": [f"limit — целое число от 1 до {MAX_LIMIT}"]}
    min_nano = _to_nano(min_price_gram) if min_price_gram is not None else None
    max_nano = _to_nano(max_price_gram) if max_price_gram is not None else None
    min_bal_nano = _to_nano(min_balance_gram) if min_balance_gram is not None else None
    if min_price_gram is not None and min_nano is None:
        return {"complete": False, "errors": ["min_price_gram должно быть неотрицательным числом"]}
    if max_price_gram is not None and max_nano is None:
        return {"complete": False, "errors": ["max_price_gram должно быть неотрицательным числом"]}
    if min_balance_gram is not None and min_bal_nano is None:
        return {"complete": False, "errors": ["min_balance_gram должно быть неотрицательным числом"]}
    if min_nano is not None and max_nano is not None and min_nano > max_nano:
        return {"complete": False, "errors": ["min_price_gram больше max_price_gram"]}
    if max_auction_hours is not None and (
        not isinstance(max_auction_hours, (int, float))
        or isinstance(max_auction_hours, bool)
        or not 1 <= float(max_auction_hours) <= 8760
    ):
        return {"complete": False, "errors": ["max_auction_hours — число часов от 1 до 8760"]}
    if owner_active_days is not None and (
        not isinstance(owner_active_days, int) or isinstance(owner_active_days, bool) or not 1 <= owner_active_days <= 365
    ):
        return {"complete": False, "errors": ["owner_active_days — целое число от 1 до 365"]}
    if not isinstance(min_nfts_in_collection, int) or isinstance(min_nfts_in_collection, bool) or min_nfts_in_collection < 1:
        return {"complete": False, "errors": ["min_nfts_in_collection — целое >= 1"]}

    registry = load_registry()
    coll_addr: str | None = None
    if collection:
        coll_addr, close = _resolve_collection(collection, registry)
        if coll_addr is None:
            return {
                "complete": True,
                "errors": [],
                "unknown_collection": collection,
                "close_matches": close,
                "next_step": "назови похожие коллекции из реестра или попроси адрес коллекции; поиск снова не вызывай",
            }
    elif scope in ("listings", "holders"):
        return {
            "complete": False,
            "errors": [f"для scope={scope} нужно указать коллекцию (название из реестра или адрес коллекции)"],
        }

    mp_norm = marketplace.lower() if marketplace else None
    if scope == "underpriced":
        own_store = store is None
        gs = store or GiftStore()
        refresh_info = None
        try:
            # In live mode (own_store), keep the local index fresh automatically:
            # single collection uses 60s TTL; full-market scan refreshes stalest collections (>10m) within 45s budget.
            if coll_addr is not None:
                own_c = client is None
                c = client or ToncenterClient()
                try:
                    gs.ensure_fresh_listings(c, coll_addr, registry)
                except Exception:
                    pass
                finally:
                    if own_c:
                        c.close()
            elif own_store:
                own_c = client is None
                c = client or ToncenterClient()
                try:
                    refresh_info = gs.refresh_stale_listings(c, registry, ttl_s=600.0, budget_s=45.0)
                except Exception:
                    pass
                finally:
                    if own_c:
                        c.close()
            u_kind = deal_kind if deal_kind in ("sale", "auction", "all") else "all"
            scan = gs.scan_underpriced(
                collection=coll_addr,
                deal_kind=u_kind,
                min_price_nano=min_nano,
                max_price_nano=max_nano,
                max_auction_hours=float(max_auction_hours) if max_auction_hours is not None else None,
                driver=driver,
                limit=limit,
                now=(lambda: float(now)) if now is not None else __import__("time").time,
            )
            if refresh_info is not None:
                scan["auto_refresh"] = refresh_info
        finally:
            if own_store:
                gs.close()
        result = analyze_underpriced(
            scan, registry,
            collection_address=coll_addr, driver=driver,
            min_price_nano=min_nano, max_price_nano=max_nano,
            max_auction_hours=float(max_auction_hours) if max_auction_hours is not None else None,
            now_ts=now,
        )
        return concise(result) if response_format == "concise" else result

    own_client = client is None
    client = client or ToncenterClient()
    try:
        if scope == "listings":
            bundle = collect_listings(
                client, coll_addr, registry,
                marketplace=mp_norm, mena_listings=mena_listings, mena_api_url=mena_api_url, now=now,
            )
            result = analyze_listings(
                bundle, registry,
                marketplace=mp_norm, deal_kind=deal_kind,
                min_price_nano=min_nano, max_price_nano=max_nano, limit=limit,
            )
        elif scope == "deals":
            bundle = collect_deals(
                client, registry,
                collection_address=coll_addr, marketplace=mp_norm, deal_kind=deal_kind,
                mena_listings=mena_listings, mena_api_url=mena_api_url, now=now,
            )
            prelim = decode_bundle_deals(bundle, registry)
            nft_addrs = [a for d in prelim for a in (d.get("nfts") or [])]
            if nft_addrs:
                enrich_deal_nfts(client, bundle, nft_addrs)
            result = analyze_deals(
                bundle, registry,
                collection_address=coll_addr, marketplace=mp_norm, deal_kind=deal_kind,
                min_price_nano=min_nano, max_price_nano=max_nano, limit=limit,
            )
        elif scope == "instant_sell":
            bundle = collect_instant_sell(
                client, registry,
                collection_address=coll_addr, marketplace=mp_norm,
                min_price_nano=min_nano, max_price_nano=max_nano,
                store=store, getgems_api=getgems_api, now=now,
            )
            result = analyze_instant_sell(
                bundle, registry,
                collection_address=coll_addr, marketplace=mp_norm,
                min_price_nano=min_nano, max_price_nano=max_nano, limit=limit,
            )
        else:  # holders
            days = owner_active_days if owner_active_days is not None else 30
            bundle = collect_holders(
                client, coll_addr, registry,
                exclude_on_sale=True, min_nfts_in_collection=min_nfts_in_collection,
                store=store, now=now,
            )
            result = analyze_holders(
                bundle, registry,
                owner_active_days=days, exclude_on_sale=True,
                min_nfts_in_collection=min_nfts_in_collection,
                min_balance_nano=min_bal_nano,
                limit=limit,
            )
    finally:
        if own_client:
            client.close()

    return concise(result) if response_format == "concise" else result


__all__ = [
    "DEAL_KINDS",
    "DRIVERS",
    "MARKETPLACES",
    "SCOPES",
    "analyze_deals",
    "analyze_holders",
    "analyze_instant_sell",
    "analyze_listings",
    "analyze_underpriced",
    "card",
    "collect_deals",
    "collect_holders",
    "collect_instant_sell",
    "collect_listings",
    "concise",
    "get_market_search",
]
