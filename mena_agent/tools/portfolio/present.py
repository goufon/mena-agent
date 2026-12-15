"""Concise shape of the wallet portfolio for the LLM (Stage 1, Step 1.2).

Keeps wallet balance, all verified Tonkeeper jettons, collection breakdown,
top prioritized NFTs (gifts with floor guides -> on_sale items -> verified NFTs),
valuation, and risk signals while enforcing a hard UTF-8 byte cap.
"""

from __future__ import annotations

import json

MAX_SHOWN_NFTS = 12
MAX_SHOWN_COLLECTIONS = 10
MAX_SHOWN_JETTONS = 15
MAX_CONCISE_BYTES = 12_000


def _json_bytes(obj: dict) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _nft_priority(item: dict) -> tuple:
    has_floor = bool((item.get("floor_guide") or {}).get("min_gram"))
    is_gift = item.get("category") == "gift"
    on_sale = bool(item.get("on_sale"))
    verified = bool(item.get("collection_in_registry"))
    return (not has_floor, not on_sale, not is_gift, not verified, item.get("address") or "")


def _trim_to_budget(out: dict, max_bytes: int) -> dict:
    if _json_bytes(out) <= max_bytes:
        return out
    omitted = dict(out.get("omitted") or {})

    items = list((out.get("nfts") or {}).get("items") or [])
    dropped = 0
    while items and _json_bytes(out) > max_bytes:
        items.pop()
        dropped += 1
        out["nfts"]["items"] = items
    if dropped:
        omitted["nfts_trimmed"] = omitted.get("nfts_trimmed", 0) + dropped
        omitted["budget_trimmed"] = True
        out["omitted"] = omitted
    if _json_bytes(out) <= max_bytes:
        return out

    colls = list((out.get("nfts") or {}).get("by_collection") or [])
    dropped_c = 0
    while colls and _json_bytes(out) > max_bytes:
        colls.pop()
        dropped_c += 1
        out["nfts"]["by_collection"] = colls
    if dropped_c:
        omitted["collections_trimmed"] = dropped_c
        omitted["budget_trimmed"] = True
        out["omitted"] = omitted
    return out


def _compact_item(item: dict) -> dict:
    out = {k: item[k] for k in ("address", "category", "collection_name", "on_sale") if item.get(k) is not None}
    for k in ("collection_address", "sale_contract", "listed_price_gram", "gift_traits", "floor_guide"):
        if item.get(k) is not None:
            out[k] = item[k]
    return out


def concise(result: dict, *, max_bytes: int = MAX_CONCISE_BYTES) -> dict:
    if "wallet" not in result:
        return result

    all_items = list((result.get("nfts") or {}).get("items") or [])
    ranked = sorted(all_items, key=_nft_priority)
    shown_items = [_compact_item(it) for it in ranked[:MAX_SHOWN_NFTS]]
    hidden_nfts = len(all_items) - len(shown_items)

    all_colls = list((result.get("nfts") or {}).get("by_collection") or [])
    shown_colls = all_colls[:MAX_SHOWN_COLLECTIONS]
    hidden_colls = len(all_colls) - len(shown_colls)

    all_vjets = list((result.get("jettons") or {}).get("verified") or [])
    shown_vjets = [
        {"minter": j["minter"], "symbol": j["symbol"], "balance": j["balance"]}
        for j in all_vjets[:MAX_SHOWN_JETTONS]
    ]
    hidden_vjets = len(all_vjets) - len(shown_vjets)

    omitted = dict(result.get("omitted") or {})
    if hidden_nfts > 0:
        omitted["nfts_hidden"] = hidden_nfts
    if hidden_colls > 0:
        omitted["collections_hidden"] = hidden_colls
    if hidden_vjets > 0:
        omitted["verified_jettons_hidden"] = hidden_vjets
    unv_jets = (result.get("jettons") or {}).get("totals", {}).get("unverified", 0)
    if unv_jets > 0:
        omitted["unverified_jettons_hidden"] = unv_jets

    out = {
        "as_of": result["as_of"],
        "complete": result["complete"],
        "errors": result["errors"],
        "wallet": result["wallet"],
        "jettons": {
            "totals": result["jettons"]["totals"],
            "verified": shown_vjets,
        },
        "nfts": {
            "totals": result["nfts"]["totals"],
            "by_collection": shown_colls,
            "items": shown_items,
        },
        "valuation": result["valuation"],
        "signals": result["signals"],
        "omitted": omitted,
        "roles": result["roles"],
    }
    return _trim_to_budget(out, max_bytes)
