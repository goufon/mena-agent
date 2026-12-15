"""DeDust API (spec 06, § 2.5): riskScore from its curated asset list, and jetton/GRAM pools.

riskScore is DeDust's opinion: shown with source "DeDust", never a signal on its own.
Pools list is 25 MB / 3.3 s (2026-11-19) -> daily cache.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

import httpx

from mena_agent.ton.address import AddressError, normalize

from . import daily_cache
from ._http import error_text, fetch

BASE = "https://api.dedust.io/v2"
SOURCE = "DeDust"


def _key(address: str | None) -> str | None:
    try:
        return normalize(address or "")
    except AddressError:
        return None


@lru_cache(maxsize=2)
def _assets_index(raw: bytes) -> dict[str, dict]:
    return {k: a for a in json.loads(raw) if (k := _key(a.get("address")))}


@lru_cache(maxsize=2)
def _pools_index(raw: bytes) -> dict[str, list[dict]]:
    """jetton address -> its pools with native GRAM."""
    out: dict[str, list[dict]] = {}
    for p in json.loads(raw):
        assets = p.get("assets") or []
        if len(assets) != 2 or [a.get("type") for a in assets].count("native") != 1:
            continue
        jetton_at = 0 if assets[0].get("type") == "jetton" else 1
        jetton = _key(assets[jetton_at].get("address"))
        reserves = [int(r) for r in p.get("reserves") or [0, 0]]
        if jetton:
            out.setdefault(jetton, []).append({
                "address": p["address"], "dex": SOURCE, "source": SOURCE,
                "reserve_jetton": reserves[jetton_at], "reserve_gram": reserves[1 - jetton_at]})
    return out


def labels(master: str, *, client: httpx.Client | None = None, cache_root: Path | None = None) -> dict:
    """{"source", "listed": bool | None, "risk_score", "error"}."""
    try:
        raw = daily_cache.get("dedust-assets", lambda: fetch(client, "GET", f"{BASE}/assets"), root=cache_root)
        asset = _assets_index(raw).get(_key(master))
    except (httpx.HTTPError, ValueError) as exc:
        return {"source": SOURCE, "listed": None, "risk_score": None, "error": error_text(SOURCE, exc)}
    if asset is None:
        return {"source": SOURCE, "listed": False, "risk_score": None, "error": None}
    return {"source": SOURCE, "listed": True, "risk_score": asset.get("riskScore"), "error": None}


def pools(master: str, *, client: httpx.Client | None = None, cache_root: Path | None = None) -> list[dict]:
    """DeDust jetton/GRAM pools (reserves as of the daily list). Raises httpx.HTTPError."""
    raw = daily_cache.get("dedust-pools", lambda: fetch(client, "GET", f"{BASE}/pools"), root=cache_root)
    return _pools_index(raw).get(_key(master), [])
