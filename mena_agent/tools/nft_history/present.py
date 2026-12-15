"""Two shapes of the same facts: detailed (everything) and concise (for the model).

The concise answer exists because the tool output goes into the model's
context: 49 escrow swaps with full addresses were ~75 % of ~15 700 tokens
and pushed the important facts out of focus (context rot, lesson 02).

Rules of the concise shape:
- facts are never recomputed here — only selected from the detailed result,
  so concise can't disagree with detailed;
- where a list is replaced by a summary, `omitted` says so explicitly,
  so the model does not invent what it did not see;
- addresses stay full (shortened addresses help address poisoning).
"""

from __future__ import annotations

import json
from statistics import median

LAST_SWAPS = 5
MAX_SALES = 5  # totals for all sales stay in sales_summary and the omitted note (2026-11-08)
MAX_COMMENTS = 10

KEEP = (
    "address", "as_of", "source", "complete", "errors", "totals", "owner",
    "burned", "holders_not_deployed", "holders_including_contracts", "mint",
    "returned_from_escrow", "signals", "collection", "gift_price_guide",
    "untrusted", "invariant_violations",
)


def concise(result: dict) -> dict:
    if "swaps" not in result:  # invalid address or not an NFT: already short
        return result
    out = {k: result[k] for k in KEEP if k in result}
    omitted = []
    if isinstance(out.get("signals"), dict):  # only what was found; the model must not list absent signals anyway
        found = lambda v: v.get("detected") if isinstance(v, dict) else bool(v)  # noqa: E731
        absent = len(out["signals"])
        out["signals"] = {k: v for k, v in out["signals"].items() if found(v)}
        absent -= len(out["signals"])
        if absent:
            omitted.append(f"signals: показаны только найденные, {absent} проверенных не сработали")
    if out.get("mint"):  # «first_owner» was the collection for Telegram gifts; models named it the first owner
        m = out["mint"]
        out["mint"] = {"time": m.get("time"), "minted_to": m.get("first_owner"), "first_wallet": m.get("first_wallet")}

    sales = result["sales"]
    out["sales"] = [short_contract(x) for x in sales[-MAX_SALES:]]
    if len(sales) > MAX_SALES:
        omitted.append(f"sales: показаны последние {MAX_SALES} из {len(sales)}; итоги по всем — в sales_summary")

    changes = result.get("owner_changes_via_contract") or []
    out["owner_changes_via_contract"] = {
        "count": len(changes),
        "meaning": "переход через контракт без видимой оплаты продавцу: не продажа",
        "last": [short_contract(x) for x in changes[-MAX_SALES:]],
    }

    swaps = result["swaps"]
    out["swaps_summary"] = _swaps_summary(swaps)
    if len(swaps) > LAST_SWAPS:
        omitted.append(f"swaps: показаны последние {LAST_SWAPS} из {len(swaps)}; итоги по всем — в swaps_summary")

    comments = (result.get("untrusted") or {}).get("comments") or []
    if len(comments) > MAX_COMMENTS:
        groups = _comment_groups(comments)
        out["untrusted"] = {**out["untrusted"], "comments": groups}
        omitted.append(f"comments: {len(comments)} комментариев к передачам сгруппированы по тексту "
                       f"({len(groups)} групп: все помеченные и последние по времени)")

    out["holding_summary"] = _holding_summary(result["holding"])
    omitted.append("holding: вместо всех периодов владения — итоги в holding_summary")
    omitted.append("contract: одной строкой; хеш кода и как он определён — в detailed")
    omitted.append("счётчики и сводка цен — в totals, цены уже в GRAM")

    if result.get("roles") is not None:
        # ADR-0071: what each address the model sees here is, grouped by role (after labels: a few tokens each)
        shown = json.dumps(out, ensure_ascii=False)
        grouped: dict[str, list[str]] = {}
        for r in result["roles"]:
            if r["address"] in shown:
                grouped.setdefault(r["role"], []).append(r["address"])
        out["roles"] = grouped
        omitted.append("roles: роли адресов из этого ответа; как роль установлена — в detailed")
    out["omitted"] = {
        "what": omitted,
        "how_to_get": "полные списки — тот же инструмент с response_format=detailed",
    }
    return out


_KIND_RU = {"fixprice_sale": "продажа по фиксированной цене", "bundle_sale": "продажа набора NFT",
            "auction": "аукцион", "offer": "предложение цены (оффер)",
            "collection_offer": "коллекционный оффер", "nft_swap": "обмен (NftSwap)",
            "escrow": "эскроу", "auction_in_nft": "аукцион"}
# any open code can be deployed by anyone; the marketplace comes only from the marketplace field (ADR-0009)
_CODE_IS_NOT_THE_MARKETPLACE = {"fixprice_sale", "bundle_sale", "auction", "offer", "collection_offer", "nft_swap", "escrow"}


def short_contract(deal: dict) -> dict:
    """The deal for the model: contract as one line, prices as values only, no trace ids.
    The exact minimal units and the trace stay in detailed (2026-11-10: ~20 % of a long result)."""
    out = {k: v for k, v in deal.items() if k != "trace_id"}
    if out.get("payment"):
        out["payment"] = [{k: p[k] for k in ("currency", "value", "exact") if k in p} for p in out["payment"]]
    c = out.get("contract")
    if c is None or isinstance(c, str):
        return out
    if c.get("known"):
        program = " ".join(str(x) for x in (c.get("name"), c.get("version")) if x)
        family = c["family"]
        if family.endswith(" (открытый код)"):  # «Getgems (открытый код)» -> «открытый код Getgems»
            family = "открытый код " + family.removesuffix(" (открытый код)")
        line = f"{_KIND_RU.get(c['type'], c['type'])}; код контракта — " + " ".join(x for x in (family, program) if x)
        if c["type"] in _CODE_IS_NOT_THE_MARKETPLACE:
            # «fixprice_sale — Getgems (открытый код)» read as «контракт Getgems» (Qwen, 2026-11-12); ADR-0009
            line += ": код говорит, какой это контракт, но не чей — площадку он не доказывает"
    else:
        line = c["note"]
    return {**out, "contract": line}


def _comment_groups(comments: list[dict]) -> list[dict]:
    """Same text once with a count; flagged texts are always kept, the rest — most recent first.

    83 transfer comments, mostly "back home", were ~half of one concise result and
    pushed the request over the provider's per-minute input limit (2026-11-08).
    """
    groups: dict[str, dict] = {}
    for c in comments:
        g = groups.setdefault(c["text"], {"text": c["text"], "count": 0, "first": c["time"],
                                          "last": c["time"], "flags": []})
        g["count"] += 1
        g["first"], g["last"] = min(g["first"], c["time"]), max(g["last"], c["time"])
        g["flags"] = sorted(set(g["flags"]) | set(c.get("flags") or []))
    flagged = [g for g in groups.values() if g["flags"]]
    plain = sorted((g for g in groups.values() if not g["flags"]), key=lambda g: g["last"], reverse=True)
    keep = flagged + plain[:max(MAX_COMMENTS - len(flagged), 0)]
    return sorted(keep, key=lambda g: g["last"])


def _swaps_summary(swaps: list[dict]) -> dict:
    counterparts = {s.get("buyer") for s in swaps} | {s.get("seller") for s in swaps}
    counterparts.discard(None)
    by_marketplace: dict[str, int] = {}
    for s in swaps:
        by_marketplace[s.get("marketplace", "не определена")] = by_marketplace.get(s.get("marketplace", "не определена"), 0) + 1
    times = [s["time"] for s in swaps if s.get("time")]
    return {
        "count": len(swaps),
        "first": min(times) if times else None,
        "last": max(times) if times else None,
        "distinct_wallets": len(counterparts),
        "by_marketplace": by_marketplace,
        "last_swaps": [short_contract(x) for x in swaps[-LAST_SWAPS:]],
    }


def duration(seconds: float | None) -> str | None:
    """Whole units a reader uses; the model must not convert seconds itself (it got 217 days wrong)."""
    if seconds is None:
        return None
    seconds = int(seconds)
    for size, unit in ((86400, "дн"), (3600, "ч"), (60, "мин")):
        if seconds >= size * (2 if size == 86400 else 1):
            return f"{seconds // size} {unit}"
    return f"{seconds} с"


def _holding_summary(holding: dict) -> dict:
    periods = holding["periods"]
    closed = [p for p in periods if p["seconds"] is not None]
    longest = max(closed, key=lambda p: p["seconds"], default=None)
    current = periods[-1] if periods and periods[-1]["to"] is None else None
    return {
        "periods": len(periods),
        "median": duration(median(p["seconds"] for p in closed)) if closed else None,
        "shortest": duration(min((p["seconds"] for p in closed), default=None)),
        "short_holds": holding["short_holds"],
        "short_hold_threshold": duration(holding["short_hold_threshold_seconds"]),
        "longest": {"wallet": longest["wallet"], "from": longest["from"], "to": longest["to"],
                    "duration": duration(longest["seconds"])} if longest else None,
        "current_holder_since": current["from"] if current else None,
    }
