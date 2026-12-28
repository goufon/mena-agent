"""Network collector for ton_market_search (Stage 2, Step 2.2).

100% Toncenter v3 + local GiftStore (gifts.sqlite) + optional MENA_API_URL public listings.
Zero Getgems API, zero paid APIs.

Three scopes:
- `listings`: freshest 100 NFTs of any collection -> batched /accountStates decode of
  active fixprice sales, auctions, and Fragment teleitem auctions/buy-now (+ optional Mena).
- `deals`: recent deployed contracts from confirmed marketplace factories (Marketapp swap
  deployer, Getgems deployer, Marketapp deployer) -> batched /accountStates decode of live deals.
- `holders`: up to 200 NFTs of any collection -> group unlisted wallets -> batched /walletStates
  + recent activity check for unlisted holder discovery.
"""

from __future__ import annotations

import os
import time

import httpx

from mena_agent.chain import toncenter as tc
from mena_agent.chain.bundle_fetch import batched, raw_upper
from mena_agent.registry import Registry
from mena_agent.ton.toncenter import ToncenterClient, ToncenterError
from mena_agent.tools.gifts.fetch import owner_last_activity
from mena_agent.tools.gifts.store import GiftStore

LISTINGS_SCAN = 100
TELEITEM_STATE_CAP = 60
FACTORY_TX_LIMIT = 25
DEALS_CONTRACT_CAP = 60
HOLDERS_NFT_PAGES = 2
HOLDERS_NFT_PAGE_SIZE = 100
MAX_HOLDER_CHECKS = 20
MAX_WALLET_STATE_CHECKS = 50

SERVICE_WALLET_PREFIXES = ("tg-wallet", "highload", "lockup", "vesting")


def is_service_wallet_type(wallet_type: str | None) -> bool:
    """Return True for custodial/relayer/highload wallet contracts (not human collectors)."""
    wt = (wallet_type or "").strip().lower()
    return bool(wt) and any(wt == p or wt.startswith(p) for p in SERVICE_WALLET_PREFIXES)

# Confirmed factories from registry/marketplaces.json
FACTORY_MARKETAPP_SWAPS = "0:ee007f6b7bf272a50821e2558373fb1c0c64eaa62951e008eac7f3451a516e46"
FACTORY_GETGEMS_DEPLOYER = "0:39d63083e48f46452ff8a04cd0d3733a90c8be299aa5951b62741759b2c17e0e"
FACTORY_MARKETAPP_DEPLOYER = "0:53191a57801de242aef8a4735c9cacc553f4b88f85869ee6ce89860b53924538"

# Confirmed fee wallets receiving CollectionOffer Instant Sell fees on-chain
FEE_GETGEMS_COLLECTION_OFFERS = "0:bee7a3d7b8c06f9552032c3880a56a74b702ad8b224f42bfb1ac1c33bd719080"
FEE_MARKETAPP_COLLECTION_OFFERS = "0:3718704898d8c4e29f609426864626f43a07f014a2b25a91b8732caf6c0165b0"
OPCODE_MARKETAPP_COLLECTION_OFFER_DEPLOY = "0x47b1b5c9"
INSTANT_SELL_TX_PAGE = 100
INSTANT_SELL_MSG_LIMIT = 100
INSTANT_SELL_COLLECTION_PAGES = 5
INSTANT_SELL_PROBE_MSG_LIMIT = 30


def _normalize_nft_item(item: dict, metadata: dict) -> dict | None:
    addr = tc.raw(item.get("address"))
    if not addr:
        return None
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
    return {
        "address": addr,
        "owner": owner,
        "real_owner": real_owner,
        "on_sale": on_sale,
        "sale_contract": sale_contract,
        "collection_address": coll_addr,
        "collection_name": coll_content.get("name"),
        "name": token_info.get("name") or content.get("name"),
    }


def _fetch_mena_public_listings(
    collection_address: str | None,
    errors: list[str],
    *,
    mena_api_url: str | None = None,
) -> list[dict]:
    """Optionally read public active listings from Mena backend when MENA_API_URL is configured."""
    base = (mena_api_url or os.getenv("MENA_API_URL") or "").strip().rstrip("/")
    if not base:
        return []
    params = {"status": "ACTIVE", "limit": 50}
    if collection_address:
        params["collection"] = collection_address
    try:
        with httpx.Client(timeout=5.0) as hc:
            resp = hc.get(f"{base}/api/listings", params=params)
            if resp.status_code != 200:
                return []
            data = resp.json()
            if isinstance(data, list):
                return data
            if isinstance(data, dict):
                return list(data.get("listings") or data.get("items") or [])
    except (httpx.HTTPError, ValueError) as exc:
        errors.append(f"Mena listings API: {exc}")
    return []


def collect_listings(
    client: ToncenterClient,
    collection_address: str,
    registry: Registry,
    *,
    marketplace: str | None = None,
    mena_listings: list[dict] | None = None,
    mena_api_url: str | None = None,
    now: int | None = None,
) -> dict:
    """Collect active sale/auction/Fragment contracts for the freshest NFTs of `collection_address`."""
    errors: list[str] = []
    ts = now or int(time.time())

    nfts: list[dict] = []
    if marketplace != "mena":
        try:
            ans = client.get(
                "/nft/items",
                [
                    ("collection_address", raw_upper(collection_address)),
                    ("sort_by_last_transaction_lt", "true"),
                    ("limit", LISTINGS_SCAN),
                ],
            )
            meta = ans.get("metadata") or {}
            for raw_item in ans.get("nft_items") or []:
                norm = _normalize_nft_item(raw_item, meta)
                if norm:
                    nfts.append(norm)
        except ToncenterError as exc:
            errors.append(f"nft/items: {exc}")

    # Collect contract addresses to decode in one batched /accountStates call
    entry = registry.collection(collection_address)
    is_fragment_coll = bool(entry and (entry.primary_market == "Fragment" or entry.gift))
    contracts_to_read: list[str] = []
    for n in nfts:
        if n["on_sale"]:
            # Getgems/Marketapp use a separate sale_contract; Fragment teleitem auctions live inside the NFT itself
            contracts_to_read.append(n["sale_contract"] or n["address"])
    if is_fragment_coll and marketplace in (None, "fragment"):
        for n in nfts[:TELEITEM_STATE_CAP]:
            if not n["on_sale"] and (n["real_owner"] or n["owner"]) not in registry.gift_gateways:
                contracts_to_read.append(n["address"])
    contracts_to_read = list(dict.fromkeys(contracts_to_read))

    account_states: dict[str, dict] = {}
    if contracts_to_read:
        b: dict = {"errors": []}
        states_upper, _ = batched(
            client, "/accountStates", "accounts", [raw_upper(a) for a in contracts_to_read], b,
            extra=[("include_boc", "true")],
        )
        errors += [f"accountStates: {e}" for e in b["errors"]]
        for k, v in states_upper.items():
            rk = tc.raw(k)
            if rk:
                account_states[rk] = v

    if mena_listings is None and marketplace in (None, "mena"):
        mena_rows = _fetch_mena_public_listings(collection_address, errors, mena_api_url=mena_api_url)
    else:
        mena_rows = list(mena_listings or [])

    return {
        "scope": "listings",
        "fetched_at": ts,
        "collection_address": collection_address,
        "nfts": nfts,
        "account_states": account_states,
        "mena_listings": mena_rows,
        "errors": errors,
    }


def collect_deals(
    client: ToncenterClient,
    registry: Registry,
    *,
    collection_address: str | None = None,
    marketplace: str | None = None,
    deal_kind: str = "all",
    mena_listings: list[dict] | None = None,
    mena_api_url: str | None = None,
    now: int | None = None,
) -> dict:
    """Collect fresh deployed deal contracts from confirmed marketplace factories."""
    errors: list[str] = []
    ts = now or int(time.time())

    factories: list[tuple[str, str]] = []
    if marketplace in (None, "marketapp") and deal_kind in ("all", "swap"):
        factories.append(("marketapp_swaps", FACTORY_MARKETAPP_SWAPS))
    if marketplace in (None, "getgems") and deal_kind in ("all", "sale", "auction"):
        factories.append(("getgems_deployer", FACTORY_GETGEMS_DEPLOYER))
    if marketplace in (None, "marketapp") and deal_kind in ("all", "sale", "auction"):
        factories.append(("marketapp_deployer", FACTORY_MARKETAPP_DEPLOYER))

    deployed: list[str] = []
    for label, faddr in factories:
        try:
            ans = client.get("/transactions", [("account", raw_upper(faddr)), ("limit", FACTORY_TX_LIMIT)])
        except ToncenterError as exc:
            errors.append(f"transactions ({label}): {exc}")
            continue
        for tx in ans.get("transactions") or []:
            for msg in tx.get("out_msgs") or []:
                if msg.get("init_state") and msg.get("destination"):
                    dst = tc.raw(msg["destination"])
                    if dst and dst not in deployed:
                        deployed.append(dst)

    deployed = deployed[:DEALS_CONTRACT_CAP]
    account_states: dict[str, dict] = {}
    if deployed:
        b: dict = {"errors": []}
        states_upper, _ = batched(
            client, "/accountStates", "accounts", [raw_upper(a) for a in deployed], b,
            extra=[("include_boc", "true")],
        )
        errors += [f"accountStates: {e}" for e in b["errors"]]
        for k, v in states_upper.items():
            rk = tc.raw(k)
            if rk:
                account_states[rk] = v

    if mena_listings is None and marketplace in (None, "mena") and deal_kind in ("all", "sale", "swap"):
        mena_rows = _fetch_mena_public_listings(collection_address, errors, mena_api_url=mena_api_url)
    else:
        mena_rows = list(mena_listings or [])

    return {
        "scope": "deals",
        "fetched_at": ts,
        "collection_address": collection_address,
        "deployed_order": deployed,
        "account_states": account_states,
        "nft_snapshots": {},  # filled on demand by collect_nft_snapshots if needed
        "mena_listings": mena_rows,
        "errors": errors,
    }


def enrich_deal_nfts(client: ToncenterClient, bundle: dict, nft_addresses: list[str]) -> None:
    """Batched /nft/items calls (50 per req) to attach owner, collection & metadata to all NFTs in deals."""
    unique = list(dict.fromkeys(a for a in nft_addresses if a))
    if not unique:
        return
    snaps = bundle.setdefault("nft_snapshots", {})
    for start in range(0, len(unique), 50):
        chunk = unique[start:start + 50]
        try:
            ans = client.get("/nft/items", [("address", raw_upper(a)) for a in chunk] + [("limit", len(chunk))])
        except ToncenterError as exc:
            bundle["errors"].append(f"nft/items (deals): {exc}")
            continue
        meta = ans.get("metadata") or {}
        for raw_item in ans.get("nft_items") or []:
            norm = _normalize_nft_item(raw_item, meta)
            if norm:
                snaps[norm["address"]] = norm


def collect_holders(
    client: ToncenterClient,
    collection_address: str,
    registry: Registry,
    *,
    exclude_on_sale: bool = True,
    min_nfts_in_collection: int = 1,
    store: GiftStore | None = None,
    now: int | None = None,
) -> dict:
    """Collect unlisted holders of `collection_address` with wallet states and recent activity."""
    errors: list[str] = []
    ts = now or int(time.time())

    nfts: list[dict] = []
    seen: set[str] = set()
    for page_idx in range(HOLDERS_NFT_PAGES):
        offset = page_idx * HOLDERS_NFT_PAGE_SIZE
        try:
            ans = client.get(
                "/nft/items",
                [
                    ("collection_address", raw_upper(collection_address)),
                    ("sort_by_last_transaction_lt", "true"),
                    ("limit", HOLDERS_NFT_PAGE_SIZE),
                    ("offset", offset),
                ],
            )
        except ToncenterError as exc:
            errors.append(f"nft/items (offset {offset}): {exc}")
            break
        raw_items = ans.get("nft_items") or []
        meta = ans.get("metadata") or {}
        for raw_item in raw_items:
            norm = _normalize_nft_item(raw_item, meta)
            if norm and norm["address"] not in seen:
                seen.add(norm["address"])
                nfts.append(norm)
        if len(raw_items) < HOLDERS_NFT_PAGE_SIZE:
            break

    # Group candidate wallets (skip gateways, burn address, and on_sale when exclude_on_sale=True)
    gateways = registry.gift_gateways
    by_owner: dict[str, list[dict]] = {}
    for n in nfts:
        if exclude_on_sale and n["on_sale"]:
            continue
        owner = n["real_owner"] or n["owner"]
        if not owner or owner == tc.BURN_ADDRESS or owner in gateways:
            continue
        by_owner.setdefault(owner, []).append(n)

    ranked_owners = [
        o for o, items in sorted(by_owner.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        if len(items) >= min_nfts_in_collection
    ][:MAX_WALLET_STATE_CHECKS]

    wallet_states: dict[str, dict] = {}
    if ranked_owners:
        try:
            ans = client.get("/walletStates", [("address", raw_upper(o)) for o in ranked_owners])
            for w in ans.get("wallets") or []:
                rw = tc.raw(w.get("address"))
                if rw:
                    wallet_states[rw] = w
        except ToncenterError as exc:
            errors.append(f"walletStates: {exc}")

    # Check last activity only for confirmed personal wallets (skip unknown contracts and tg-wallet/highload bots!)
    confirmed_wallets = [
        o for o in ranked_owners
        if o in wallet_states
        and wallet_states[o].get("is_wallet", True)
        and not is_service_wallet_type(wallet_states[o].get("wallet_type"))
    ][:MAX_HOLDER_CHECKS]
    activity, act_errs = owner_last_activity(client, confirmed_wallets, limit=MAX_HOLDER_CHECKS)
    errors += act_errs

    # Local GiftStore traits if this is a gift collection (zero network)
    gift_traits: dict[str, dict] = {}
    entry = registry.collection(collection_address)
    if entry and entry.gift and confirmed_wallets:
        own_store = store is None
        active_store = store
        if active_store is None:
            try:
                active_store = GiftStore()
            except Exception:
                active_store = None
        try:
            if active_store is not None:
                for o in confirmed_wallets:
                    for n in by_owner.get(o, [])[:5]:
                        g = active_store.get(n["address"])
                        if g:
                            gift_traits[n["address"]] = {
                                "number": g.get("number"),
                                "model": g.get("model"),
                                "backdrop": g.get("backdrop"),
                                "symbol": g.get("symbol"),
                            }
        finally:
            if own_store and active_store is not None:
                active_store.close()

    return {
        "scope": "holders",
        "fetched_at": ts,
        "collection_address": collection_address,
        "scanned_nfts": len(nfts),
        "nfts": nfts,
        "candidate_owners": ranked_owners,
        "wallet_states": wallet_states,
        "owner_activity": activity,
        "gift_traits": gift_traits,
        "errors": errors,
    }


def collect_instant_sell(
    client: ToncenterClient,
    registry: Registry,
    *,
    collection_address: str | None = None,
    marketplace: str | None = None,
    min_price_nano: int | None = None,
    max_price_nano: int | None = None,
    store: GiftStore | None = None,
    getgems_api=None,
    getgems_pages: int = 2,
    marketapp_pages: int = 1,
    include_unfilled: bool = True,
    market_probe_collections: int = 12,
    now: int | None = None,
) -> dict:
    """Collect active & recent on-chain Instant Sell (`CollectionOffer`) contracts across Getgems
    (`v1` & `v2`) and Marketapp (`marketapp_v1`) — including free 0/N unfilled bids via Toncenter v3
    `/messages` (`body_hash` for Getgems deploy comments + `opcode=0x47b1b5c9` for Marketapp).
    """
    from mena_agent.chain import getgems_swap_data
    from mena_agent.chain.getgems_api import GetgemsReadClient

    errors: list[str] = []
    ts = now or int(time.time())

    # Local fixed-sale floors & liquidity from GiftStore first (zero network; guides market-wide probing)
    fixed_floors: dict[str, dict] = {}
    liq_by_addr: dict[str, dict] = {}
    own_store = store is None
    active_store = store
    if active_store is None:
        try:
            active_store = GiftStore()
        except Exception:
            active_store = None
    try:
        if active_store is not None:
            fixed_floors = active_store.fixed_collection_floors()
            liq_cid = active_store.collection_liquidity_map()
            cid_addr = dict(active_store._db.execute("SELECT id, address FROM collection").fetchall())
            liq_by_addr = {cid_addr[cid]: lq for cid, lq in liq_cid.items() if cid in cid_addr}
    finally:
        if own_store and active_store is not None:
            active_store.close()

    senders: list[str] = []
    seen: set[str] = set()
    unfilled_scanned = False
    probed_collections = 0

    # 1. Free 0/N unfilled on-chain discovery via Toncenter v3 /messages (zero paid APIs!)
    if include_unfilled:
        if collection_address and marketplace in (None, "getgems"):
            ce = registry.collection(collection_address)
            if ce and ce.name:
                bh = getgems_swap_data.collection_offer_body_hash(ce.name)
                for page in range(INSTANT_SELL_COLLECTION_PAGES):
                    try:
                        ans = client.get(
                            "/messages",
                            [
                                ("body_hash", bh),
                                ("direction", "in"),
                                ("sort", "desc"),
                                ("limit", INSTANT_SELL_MSG_LIMIT),
                                ("offset", page * INSTANT_SELL_MSG_LIMIT),
                            ],
                        )
                    except ToncenterError as exc:
                        errors.append(f"messages (getgems_unfilled): {exc}")
                        break
                    unfilled_scanned = True
                    msgs = ans.get("messages") or []
                    for m in msgs:
                        dst = tc.raw(m.get("destination"))
                        if dst and dst not in seen:
                            seen.add(dst)
                            senders.append(dst)
                    if len(msgs) < INSTANT_SELL_MSG_LIMIT:
                        break
        elif collection_address is None and marketplace in (None, "getgems") and market_probe_collections > 0 and liq_by_addr:
            # Market-wide mode: probe active 0/N Getgems books for top liquid gift collections in one pass.
            probe_candidates: list[tuple[float, str, str]] = []
            for caddr, lq in liq_by_addr.items():
                if lq.get("liquidity_tier") not in ("high", "medium"):
                    continue
                ce = registry.collection(caddr)
                if ce is None or not ce.gift or not ce.name:
                    continue
                fl_nano = (fixed_floors.get(caddr) or {}).get("floor_nano")
                if min_price_nano is not None and fl_nano is not None and fl_nano < int(min_price_nano * 0.8):
                    continue
                if max_price_nano is not None and fl_nano is not None and fl_nano > int(max_price_nano * 1.25):
                    continue
                spd = float(lq.get("sales_per_day") or 0.0)
                if lq.get("liquidity_tier") == "high":
                    spd += 10_000.0  # prioritize high-liquidity collections first
                probe_candidates.append((spd, caddr, ce.name))
            probe_candidates.sort(key=lambda x: (-x[0], x[2]))
            for _score, _caddr, cname in probe_candidates[:market_probe_collections]:
                bh = getgems_swap_data.collection_offer_body_hash(cname)
                try:
                    ans = client.get(
                        "/messages",
                        [
                            ("body_hash", bh),
                            ("direction", "in"),
                            ("sort", "desc"),
                            ("limit", INSTANT_SELL_PROBE_MSG_LIMIT),
                        ],
                    )
                    unfilled_scanned = True
                    probed_collections += 1
                    for m in ans.get("messages") or []:
                        dst = tc.raw(m.get("destination"))
                        if dst and dst not in seen:
                            seen.add(dst)
                            senders.append(dst)
                except ToncenterError as exc:
                    errors.append(f"messages (getgems_probe {cname}): {exc}")
                    break
        if marketplace in (None, "marketapp"):
            try:
                ans = client.get(
                    "/messages",
                    [
                        ("opcode", OPCODE_MARKETAPP_COLLECTION_OFFER_DEPLOY),
                        ("direction", "in"),
                        ("sort", "desc"),
                        ("limit", INSTANT_SELL_MSG_LIMIT),
                    ],
                )
                unfilled_scanned = True
                for m in ans.get("messages") or []:
                    dst = tc.raw(m.get("destination"))
                    if dst and dst not in seen:
                        seen.add(dst)
                        senders.append(dst)
            except ToncenterError as exc:
                errors.append(f"messages (marketapp_unfilled): {exc}")

    # 2. Fee-wallet inflow stream (catches long-lived partially filled offers & whole-market gift offers)
    fee_sources: list[tuple[str, str, int]] = []
    if marketplace in (None, "getgems"):
        fee_sources.append(("getgems_offers", FEE_GETGEMS_COLLECTION_OFFERS, max(1, getgems_pages)))
    if marketplace in (None, "marketapp"):
        fee_sources.append(("marketapp_offers", FEE_MARKETAPP_COLLECTION_OFFERS, max(1, marketapp_pages)))

    for label, faddr, pages in fee_sources:
        for p in range(pages):
            try:
                ans = client.get(
                    "/transactions",
                    [
                        ("account", raw_upper(faddr)),
                        ("sort", "desc"),
                        ("limit", INSTANT_SELL_TX_PAGE),
                        ("offset", p * INSTANT_SELL_TX_PAGE),
                    ],
                )
            except ToncenterError as exc:
                errors.append(f"transactions ({label}): {exc}")
                break
            txs = ans.get("transactions") or []
            for tx in txs:
                src = tc.raw((tx.get("in_msg") or {}).get("source"))
                if src and src not in seen:
                    seen.add(src)
                    senders.append(src)
            if len(txs) < INSTANT_SELL_TX_PAGE:
                break

    account_states: dict[str, dict] = {}
    if senders:
        b: dict = {"errors": []}
        states_upper, _ = batched(
            client, "/accountStates", "accounts", [raw_upper(a) for a in senders], b,
            extra=[("include_boc", "true")],
        )
        errors += [f"accountStates: {e}" for e in b["errors"]]
        for k, v in states_upper.items():
            rk = tc.raw(k)
            if rk:
                account_states[rk] = v

    # Optional read-only Getgems Public API enrichment (only if user explicitly sets paid GETGEMS_API_KEY)
    api_offers: list[dict] = []
    offchain_floor: dict | None = None
    api_used = False
    if collection_address and marketplace in (None, "getgems"):
        own_gg = getgems_api is None
        gg = getgems_api if getgems_api is not None else GetgemsReadClient()
        try:
            if getattr(gg, "configured", False):
                api_used = True
                api_offers, err1 = gg.collection_offers(collection_address, limit=50)
                if err1:
                    errors.append(err1)
                offchain_floor, err2 = gg.offchain_floor(collection_address, limit=50)
                if err2:
                    errors.append(err2)
        finally:
            if own_gg and hasattr(gg, "close"):
                gg.close()

    return {
        "scope": "instant_sell",
        "fetched_at": ts,
        "collection_address": collection_address,
        "scanned_contracts": len(senders),
        "unfilled_scanned": unfilled_scanned,
        "probed_collections": probed_collections,
        "account_states": account_states,
        "api_used": api_used,
        "api_offers": api_offers,
        "offchain_floor": offchain_floor,
        "fixed_floors": fixed_floors,
        "liquidity_by_collection": liq_by_addr,
        "errors": errors,
    }
