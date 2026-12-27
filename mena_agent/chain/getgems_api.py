"""Optional strictly read-only Getgems Public API client (opt-in via `GETGEMS_API_KEY`).

Used purely for read-only market intelligence:
- Complete live orderbook of active `CollectionOffer` & `TraitOffer` bids (including 0/N unfilled).
- Off-chain Telegram Gift floor snapshot on Getgems (to avoid overpaying vs off-chain listings).

Never signs or broadcasts transactions, never required (everything degrades gracefully to pure
on-chain Toncenter v3 when `GETGEMS_API_KEY` is unset), and never logs or echoes the API key.
"""

from __future__ import annotations

import os
import random
import threading
import time
from typing import Any, Callable

import httpx

from mena_agent.ton.address import AddressError, normalize, to_friendly

DEFAULT_BASE_URL = "https://api.getgems.io/public-api"


def getgems_api_configured(*, api_key: str | None = None) -> bool:
    key = (api_key if api_key is not None else os.getenv("GETGEMS_API_KEY") or "").strip()
    return bool(key)


def _int_or_none(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(str(val).strip())
    except ValueError:
        return None


def _norm_addr(val: Any) -> str | None:
    if not val or not isinstance(val, str):
        return None
    try:
        return normalize(val.strip())
    except AddressError:
        return None


def _friendly_coll(addr: str) -> str:
    try:
        return to_friendly(addr, bounceable=True)
    except AddressError:
        return addr


class GetgemsReadClient:
    """Thin read-only wrapper over Getgems Public API v1 (`GET` endpoints only)."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 10.0,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._api_key = (api_key if api_key is not None else os.getenv("GETGEMS_API_KEY") or "").strip()
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._external_client = client
        self._sleep = sleep
        self._http: httpx.Client | None = None
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            if self._http is not None:
                self._http.close()
                self._http = None

    def __enter__(self) -> GetgemsReadClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _client(self) -> httpx.Client:
        if self._external_client is not None:
            return self._external_client
        with self._lock:
            if self._http is None:
                self._http = httpx.Client(timeout=self._timeout)
            return self._http

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    def _get(self, path: str, params: dict | None = None) -> tuple[dict | None, str | None]:
        if not self._api_key:
            return None, None
        url = f"{self._base_url}{path}"
        headers = {"Authorization": self._api_key, "Accept": "application/json"}
        hc = self._client()
        last_err: str | None = None
        for attempt in range(2):
            try:
                resp = hc.get(url, params=params, headers=headers)
                if resp.status_code == 401:
                    return None, "Getgems API: неверный или отозванный ключ (HTTP 401)"
                if resp.status_code == 429:
                    return None, "Getgems API: превышен лимит запросов (HTTP 429)"
                if resp.status_code >= 500 and attempt == 0:
                    last_err = f"Getgems API: HTTP {resp.status_code}"
                    self._sleep(random.uniform(0.15, 0.35))
                    continue
                if resp.status_code != 200:
                    return None, f"Getgems API: HTTP {resp.status_code}"
                body = resp.json()
                if not isinstance(body, dict) or not body.get("success"):
                    return None, "Getgems API: ответ без success=true"
                return body.get("response") or {}, None
            except (httpx.HTTPError, ValueError) as exc:
                last_err = f"Getgems API: сетевая ошибка ({type(exc).__name__})"
                if attempt == 0 and isinstance(exc, httpx.TransportError):
                    self._sleep(random.uniform(0.15, 0.35))
                    continue
                return None, last_err
        return None, last_err

    def collection_offers(
        self,
        collection_address: str,
        *,
        limit: int = 50,
    ) -> tuple[list[dict], str | None]:
        """Fetch active CollectionOffer & TraitOffer orderbook for one collection (read-only)."""
        coll_eq = _friendly_coll(collection_address)
        data, err = self._get(f"/v1/offers/collection/{coll_eq}", params={"limit": min(max(1, limit), 100)})
        if err or data is None:
            return [], err
        out: list[dict] = []
        for item in data.get("items") or []:
            if not isinstance(item, dict):
                continue
            if not item.get("isCollectionOffer"):
                continue
            if str(item.get("currency") or "TON").upper() != "TON":
                continue
            full_nano = _int_or_none(item.get("fullPrice"))
            profit_nano = _int_or_none(item.get("profitPrice"))
            if not full_nano or full_nano <= 0:
                continue
            attrs_raw = item.get("attributes") or []
            attrs: list[dict] = []
            for a in attrs_raw:
                if isinstance(a, dict) and a.get("trait") and a.get("values"):
                    attrs.append({"trait": str(a["trait"]), "values": [str(v) for v in a["values"]]})
            out.append({
                "marketplace": "Getgems",
                "source": "getgems_api",
                "contract": _norm_addr(item.get("offerAddress")),
                "collection": _norm_addr(item.get("collectionAddress")) or _norm_addr(collection_address),
                "price_nano": full_nano,
                "net_payout_nano": profit_nano if profit_nano and profit_nano > 0 else full_nano,
                "filled_count": int(item.get("purchasedQuantity") or 0),
                "total_count": _int_or_none(item.get("maxQuantity")),
                "finish_at": _int_or_none(item.get("finishAt")),
                "is_offchain": bool(item.get("isOffchain")),
                "is_auto_buy": bool(item.get("isAutoBuy")),
                "attributes": attrs,
                "active": True,
            })
        return out, None

    def offchain_floor(
        self,
        collection_address: str,
        *,
        limit: int = 50,
    ) -> tuple[dict | None, str | None]:
        """Read-only snapshot of cheapest off-chain Getgems listings for a gift collection."""
        coll_eq = _friendly_coll(collection_address)
        data, err = self._get(f"/v1/nfts/offchain/on-sale/{coll_eq}", params={"limit": min(max(1, limit), 100)})
        if err or data is None:
            return None, err
        prices: list[int] = []
        for item in data.get("items") or []:
            if not isinstance(item, dict):
                continue
            sale = item.get("sale") or {}
            if not isinstance(sale, dict):
                continue
            if str(sale.get("currency") or "TON").upper() != "TON":
                continue
            p = _int_or_none(sale.get("fullPrice") or sale.get("price"))
            if p and p > 0:
                prices.append(p)
        if not prices:
            return {"count_sampled": 0, "min_nano": None}, None
        prices.sort()
        return {"count_sampled": len(prices), "min_nano": prices[0]}, None
