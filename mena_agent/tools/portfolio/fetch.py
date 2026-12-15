"""Network collector for wallet portfolio (Stage 1, Step 1.2).

100% Toncenter v3 + local GiftStore (gifts.sqlite): no paid APIs, no Getgems API.
Core queries:
1. /walletStates (fallback /accountStates if not a wallet);
2. /jetton/wallets (exclude_zero_balance=true, limit=100) + /metadata for missing masters;
3. /nft/items (owner_address, include_on_sale=true, paginated up to 200 items);
4. Batched /accountStates via sale_prices() for listed NFTs (exact fixed-price listings);
5. Local GiftStore traits + up to `max_gift_floors` deduplicated gift floor samples.
"""

from __future__ import annotations

import time
from pathlib import Path

from mena_agent.chain import toncenter as tc
from mena_agent.chain.bundle_fetch import raw_upper
from mena_agent.registry import Registry
from mena_agent.ton.toncenter import ToncenterClient, ToncenterError
from mena_agent.tools.gifts.fetch import sale_prices
from mena_agent.tools.gifts.store import GiftStore
from mena_agent.tools.offer.fetch import GIFT_FLOOR_SAMPLE, _gift_floor_sample

JETTON_LIMIT = 100
NFT_PAGE = 100
MAX_NFT_PAGES = 2  # up to 200 NFTs per wallet
MAX_META_MINTERS = 50
MAX_GIFT_FLOORS = 5


def _extract_jetton_meta(metadata: dict, minter_raw: str) -> dict | None:
    """Read jetton_masters metadata (name, symbol, decimals) from Toncenter /metadata or inline metadata."""
    entry = metadata.get(raw_upper(minter_raw)) or metadata.get(minter_raw)
    if not isinstance(entry, dict):
        return None
    for ti in entry.get("token_info") or []:
        if not isinstance(ti, dict):
            continue
        if ti.get("type") == "jetton_masters":
            extra = ti.get("extra") or {}
            dec = extra.get("decimals")
            try:
                dec_int = int(dec) if dec is not None else None
            except (TypeError, ValueError):
                dec_int = None
            return {
                "name": ti.get("name"),
                "symbol": ti.get("symbol"),
                "decimals": dec_int,
            }
    return None


def _fetch_missing_jetton_meta(
    client: ToncenterClient,
    minters: list[str],
    metadata: dict,
    errors: list[str],
) -> dict[str, dict]:
    """Fetch /metadata in one batch for jetton masters not already present in inline metadata."""
    out: dict[str, dict] = {}
    missing: list[str] = []
    for m in minters:
        found = _extract_jetton_meta(metadata, m)
        if found is not None:
            out[m] = found
        else:
            missing.append(m)
    if not missing:
        return out
    batch = missing[:MAX_META_MINTERS]
    try:
        ans = client.get("/metadata", [("address", raw_upper(m)) for m in batch])
    except ToncenterError as exc:
        errors.append(f"jetton metadata: {exc}")
        return out
    if isinstance(ans, dict):
        for m in batch:
            found = _extract_jetton_meta(ans, m)
            if found is not None:
                out[m] = found
    return out


def _fetch_nfts(client: ToncenterClient, address: str, errors: list[str]) -> tuple[list[dict], bool]:
    """Paginated /nft/items with include_on_sale=true (up to NFT_PAGE * MAX_NFT_PAGES items)."""
    items: list[dict] = []
    truncated = False
    seen: set[str] = set()
    for page_idx in range(MAX_NFT_PAGES):
        offset = page_idx * NFT_PAGE
        try:
            ans = client.get(
                "/nft/items",
                [
                    ("owner_address", raw_upper(address)),
                    ("include_on_sale", "true"),
                    ("limit", NFT_PAGE),
                    ("offset", offset),
                ],
            )
        except ToncenterError as exc:
            errors.append(f"nft/items (offset {offset}): {exc}")
            break
        raw_items = ans.get("nft_items") or []
        metadata = ans.get("metadata") or {}
        for item in raw_items:
            addr = tc.raw(item.get("address"))
            if not addr or addr in seen:
                continue
            seen.add(addr)
            meta = metadata.get(item.get("address")) or metadata.get(raw_upper(addr)) or {}
            token_info = next((t for t in (meta.get("token_info") or []) if isinstance(t, dict)), {})
            coll = item.get("collection") or {}
            coll_addr = tc.raw(item.get("collection_address") or coll.get("address"))
            coll_content = coll.get("collection_content") or {}
            content = item.get("content") or {}
            owner = tc.raw(item.get("owner_address"))
            real_owner = tc.raw(item.get("real_owner"))
            on_sale = bool(item.get("on_sale") or item.get("sale_contract_address"))
            sale_contract = tc.raw(item.get("sale_contract_address"))
            if not sale_contract and on_sale and owner and real_owner and owner != real_owner:
                sale_contract = owner
            items.append({
                "address": addr,
                "owner": owner,
                "real_owner": real_owner,
                "on_sale": on_sale,
                "sale_contract": sale_contract,
                "collection_address": coll_addr,
                "collection_name": coll_content.get("name"),
                "name": token_info.get("name") or content.get("name"),
                "description": token_info.get("description") or content.get("description"),
            })
        if len(raw_items) < NFT_PAGE:
            break
        if page_idx == MAX_NFT_PAGES - 1:
            truncated = True
    return items, truncated


def collect(
    client: ToncenterClient,
    address: str,
    registry: Registry,
    *,
    include_floors: bool = True,
    max_gift_floors: int = MAX_GIFT_FLOORS,
    gift_floor_sample: int = GIFT_FLOOR_SAMPLE,
    store: GiftStore | None = None,
    now: int | None = None,
) -> dict:
    """Collect wallet state, jettons, NFTs (including on_sale), listing prices, and gift floors."""
    errors: list[str] = []
    ts = now or int(time.time())

    # 1. Wallet / account state
    wallet_state = None
    account_state = None
    try:
        ws = client.get("/walletStates", [("address", raw_upper(address))])
        wallets_list = ws.get("wallets") or []
        wallet_state = wallets_list[0] if wallets_list else None
    except ToncenterError as exc:
        errors.append(f"walletStates: {exc}")

    if wallet_state is None:
        try:
            acc = client.get("/accountStates", [("address", raw_upper(address)), ("include_boc", "false")])
            accounts = acc.get("accounts") or []
            account_state = accounts[0] if accounts else None
        except ToncenterError as exc:
            errors.append(f"accountStates: {exc}")

    # 2. Jetton holdings (non-zero)
    jetton_rows: list[dict] = []
    jettons_truncated = False
    jetton_meta: dict[str, dict] = {}
    try:
        jw = client.get(
            "/jetton/wallets",
            [
                ("owner_address", raw_upper(address)),
                ("exclude_zero_balance", "true"),
                ("limit", JETTON_LIMIT),
            ],
        )
        raw_jw = jw.get("jetton_wallets") or []
        jettons_truncated = len(raw_jw) >= JETTON_LIMIT
        inline_meta = jw.get("metadata") or {}
        minters: list[str] = []
        for row in raw_jw:
            minter = tc.raw(row.get("jetton"))
            if not minter:
                continue
            try:
                bal = int(row.get("balance") or 0)
            except (TypeError, ValueError):
                bal = 0
            if bal <= 0:
                continue
            jetton_rows.append({
                "wallet_address": tc.raw(row.get("address")),
                "minter": minter,
                "balance": bal,
            })
            if minter not in minters:
                minters.append(minter)
        if minters:
            jetton_meta = _fetch_missing_jetton_meta(client, minters, inline_meta, errors)
    except ToncenterError as exc:
        errors.append(f"jetton/wallets: {exc}")

    # 3. NFTs owned (including on_sale)
    nft_items, nfts_truncated = _fetch_nfts(client, address, errors)

    # 4. Exact listed sale prices for on_sale NFTs (1 batched /accountStates call)
    listed_prices: dict[str, dict] = {}
    on_sale_items = [n for n in nft_items if n["on_sale"] and n["sale_contract"]]
    if on_sale_items:
        prices, errs = sale_prices(client, on_sale_items, registry)
        errors += errs
        for nft_addr, sp in prices.items():
            if not sp.complete and sp.nano > 0:
                listed_prices[nft_addr] = {"nano": sp.nano, "complete": sp.complete}

    # 5. Local GiftStore traits + deduplicated gift floors (capped at max_gift_floors)
    gift_traits: dict[str, dict] = {}
    gift_floors: dict[str, dict] = {}
    gift_candidates = [
        n for n in nft_items
        if (entry := registry.collection(n.get("collection_address"))) is not None and entry.gift
    ]
    if gift_candidates:
        own_store = store is None
        active_store = store
        if active_store is None:
            try:
                active_store = GiftStore()
            except Exception:
                active_store = None
        try:
            if active_store is not None:
                floor_cache: dict[tuple[str, str | None, str | None], dict | None] = {}
                floor_queries = 0
                for n in gift_candidates:
                    addr = n["address"]
                    coll_addr = n["collection_address"]
                    g = active_store.get(addr)
                    if not g:
                        continue
                    gift_traits[addr] = {
                        "number": g.get("number"),
                        "model": g.get("model"),
                        "backdrop": g.get("backdrop"),
                        "symbol": g.get("symbol"),
                    }
                    if not include_floors or active_store.synced_at(coll_addr) is None:
                        continue
                    cache_key = (coll_addr, g.get("model"), g.get("backdrop"))
                    if cache_key in floor_cache:
                        cached = floor_cache[cache_key]
                        if cached:
                            gift_floors[addr] = {**cached, "nft": addr}
                        continue
                    if floor_queries >= max_gift_floors:
                        continue
                    guide = _gift_floor_sample(
                        client, active_store, registry, addr, coll_addr, gift_floor_sample, errors
                    )
                    floor_cache[cache_key] = guide
                    floor_queries += 1
                    if guide:
                        gift_floors[addr] = guide
        finally:
            if own_store and active_store is not None:
                active_store.close()

    return {
        "fetched_at": ts,
        "address": address,
        "wallet_state": wallet_state,
        "account_state": account_state,
        "jettons": jetton_rows,
        "jetton_meta": jetton_meta,
        "jettons_truncated": jettons_truncated,
        "nfts": nft_items,
        "nfts_truncated": nfts_truncated,
        "listed_prices": listed_prices,
        "gift_traits": gift_traits,
        "gift_floors": gift_floors,
        "limits": {
            "max_nfts": NFT_PAGE * MAX_NFT_PAGES,
            "max_jettons": JETTON_LIMIT,
            "max_gift_floors": max_gift_floors,
        },
        "errors": errors,
    }
