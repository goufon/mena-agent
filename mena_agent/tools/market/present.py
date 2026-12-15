"""Concise shape of ton_market_search for the LLM (Stage 2, Step 2.2). Hard 12KB cap."""

from __future__ import annotations

import json

MAX_CONCISE_BYTES = 12_000


def _json_bytes(obj: dict) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def concise(result: dict, *, max_bytes: int = MAX_CONCISE_BYTES) -> dict:
    if "scope" not in result or "items" not in result:
        return result
    out = dict(result)
    items = list(out.get("items") or [])
    dropped = 0
    while items and _json_bytes(out) > max_bytes:
        items.pop()
        dropped += 1
        out["items"] = items
    if dropped:
        out["shown_count"] = len(items)
        om = dict(out.get("omitted") or {})
        om["items_trimmed"] = dropped
        om["not_shown"] = int(om.get("not_shown") or 0) + dropped
        om["budget_trimmed"] = True
        out["omitted"] = om
    return out
