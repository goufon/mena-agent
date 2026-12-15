"""STON.fi API (spec 06, § 2.4): asset labels, pools by pair, swap simulation.

Labels are STON.fi's opinion: every result carries source "STON.fi". Of the labels only
RISK_TAGS become risk signals (owner 2026-11-19); the rest are shown as they are.
Endpoints measured 2026-11-19: assets 19.5 MB / 3.2 s (daily cache), simulate 0.23 s, pools 0.25 s.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

import httpx

from mena_agent.ton.address import AddressError, normalize

from . import daily_cache
from ._http import error_text, fetch

BASE = "https://api.ston.fi/v1"
SOURCE = "STON.fi"
RISK_TAGS = ("asset:fake", "asset:honeypot", "asset:suspicious", "taxable")


def _key(address: str) -> str | None:
    try:
        return normalize(address)
    except AddressError:
        return None


@lru_cache(maxsize=2)
def _index(raw: bytes) -> dict[str, dict]:
    data = json.loads(raw)
    return {k: a for a in data.get("asset_list") or [] if (k := _key(a.get("contract_address") or ""))}


def _assets(client: httpx.Client | None, cache_root: Path | None) -> dict[str, dict]:
    raw = daily_cache.get("stonfi-assets", lambda: fetch(client, "GET", f"{BASE}/assets"), root=cache_root)
    return _index(raw)


def labels(master: str, *, client: httpx.Client | None = None, cache_root: Path | None = None) -> dict:
    """{"source", "listed": bool | None, "tags", "risk", "error"}; listed None = STON.fi did not answer."""
    try:
        asset = _assets(client, cache_root).get(_key(master))
    except (httpx.HTTPError, ValueError) as exc:
        return {"source": SOURCE, "listed": None, "tags": [], "risk": [], "error": error_text(SOURCE, exc)}
    if asset is None:
        return {"source": SOURCE, "listed": False, "tags": [], "risk": [], "error": None}
    tags = sorted(set(asset.get("tags") or []) | ({"taxable"} if asset.get("taxable") else set()))
    return {"source": SOURCE, "listed": True, "tags": tags, "risk": [t for t in RISK_TAGS if t in tags], "error": None}


def gram_address(*, client: httpx.Client | None = None, cache_root: Path | None = None) -> str:
    """STON.fi's address for native GRAM: the asset of kind "Ton" (taken from the API, not typed by hand)."""
    return next(a["contract_address"] for a in _assets(client, cache_root).values() if a.get("kind") == "Ton")


def pools(master: str, gram: str, *, client: httpx.Client | None = None) -> list[dict]:
    """STON.fi pools of the pair jetton/GRAM with reserves in minimal units. Raises httpx.HTTPError."""
    data = json.loads(fetch(client, "GET", f"{BASE}/pools/by_market/{master}/{gram}"))
    jetton = _key(master)
    out = []
    for p in data.get("pool_list") or []:
        jetton_first = _key(p.get("token0_address") or "") == jetton
        reserves = (int(p.get("reserve0") or 0), int(p.get("reserve1") or 0))
        out.append({"address": p["address"], "dex": SOURCE, "source": SOURCE,
                    "reserve_jetton": reserves[0] if jetton_first else reserves[1],
                    "reserve_gram": reserves[1] if jetton_first else reserves[0],
                    "deprecated": bool(p.get("deprecated")),
                    "volume_24h_usd": p.get("volume_24h_usd")})
    return out


def simulate_sell(master: str, units: int, gram: str, *, client: httpx.Client | None = None) -> dict:
    """What STON.fi computes selling `units` of the jetton for GRAM returns; nothing is sent to the chain."""
    params = {"offer_address": master, "ask_address": gram, "units": str(units), "slippage_tolerance": "0.01"}
    try:
        data = json.loads(fetch(client, "POST", f"{BASE}/swap/simulate", params=params))
        ask = int(data["ask_units"])
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        return {"source": SOURCE, "units": units, "ask_units": None, "error": error_text(SOURCE, exc)}
    return {"source": SOURCE, "units": units, "ask_units": ask, "error": None}
