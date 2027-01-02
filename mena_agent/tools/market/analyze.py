"""Pure deterministic market analyzer for ton_market_search (Stage 2, Step 2.2). No network.

Decodes on-chain sale, auction, Fragment teleitem, Marketapp swap/bundle, and Getgems
swap/collection_offer contracts using existing pure decoders, confirms marketplace
strictly per ADR-0009 (fee_wallet / factory, never open code alone), applies price &
activity filters, and isolates all untrusted NFT text.
"""

from __future__ import annotations

from fractions import Fraction

from mena_agent import untrusted
from mena_agent.chain import auction_data, fragment_data, getgems_swap_data, marketapp_data, offer_data, sale_data
from mena_agent.chain import toncenter as tc
from mena_agent.chain.units import GRAM_DECIMALS, fmt, iso_time, valid_unix_ts
from mena_agent.detectors import roles, signals as sig
from mena_agent.registry import Registry
from mena_agent.tools.gifts.patterns import detect_patterns
from mena_agent.tools.market.fetch import is_service_wallet_type

SCOPES = ("listings", "deals", "holders", "underpriced", "instant_sell")
MARKETPLACES = ("getgems", "marketapp", "fragment", "mena")
DEAL_KINDS = ("all", "sale", "auction", "swap")
DRIVERS = ("auto", "model", "backdrop", "symbol", "pattern", "collection", "all")


def _gram(nano: int) -> str:
    return fmt(Fraction(nano, 10**GRAM_DECIMALS))


def _confirmed_marketplace(registry: Registry, fee_wallet: str | None, factory: str | None) -> str | None:
    fw = registry.fee_wallets.get(fee_wallet) if fee_wallet else None
    if fw and fw.confirmed:
        return fw.marketplace
    fac = registry.factories.get(factory) if factory else None
    if fac and fac.confirmed:
        return fac.marketplace
    return None


def _decode_contract_deal(
    contract_addr: str,
    state: dict | None,
    registry: Registry,
    *,
    now_ts: int,
    nft_hint: dict | None = None,
) -> dict | None:
    """Decode one active deal/listing/auction contract -> normalized market item, or None if inactive/unknown."""
    if not state or state.get("status") != "active":
        return None
    code_hash = state.get("code_hash")
    data_boc = state.get("data_boc")
    if not code_hash or not data_boc:
        return None

    # 1. Marketapp P2P swap (v1 / v2)
    escrow = registry.escrow_codes.get(code_hash)
    if escrow and escrow.data_layout in marketapp_data.SWAP_LAYOUTS:
        ms = marketapp_data.swap_details(data_boc, escrow.data_layout)
        if not ms or ms.status_name != "ACTIVE":
            return None
        if ms.expires_at and ms.expires_at < now_ts:
            return None
        mp = _confirmed_marketplace(registry, ms.fee_wallet, ms.marketplace)
        surcharge_nano = (ms.side1.amount_required or ms.side2.amount_required) if not ms.is_jetton_mode else 0
        return {
            "deal_kind": "swap",
            "contract": contract_addr,
            "marketplace": mp,
            "program": f"{escrow.name or 'Marketapp swap'} {escrow.version or ''}".strip(),
            "price_nano": surcharge_nano,
            "price_gram": _gram(surcharge_nano) if surcharge_nano > 0 else "0",
            "side1_wallet": ms.side1.owner,
            "side2_wallet": ms.side2.owner,
            "nfts": [a for a, _ in ms.side1.nfts] + [a for a, _ in ms.side2.nfts],
            "side1_nfts": [a for a, _ in ms.side1.nfts],
            "side2_nfts": [a for a, _ in ms.side2.nfts],
            "expires_at": iso_time(ms.expires_at) if ms.expires_at else None,
            "is_jetton_mode": ms.is_jetton_mode,
        }

    cc = registry.contract_codes.get(code_hash)
    if not cc:
        return None

    # 2. Fixed-price sale (Getgems / Marketapp open code)
    if cc.type == "fixprice_sale" and cc.version in sale_data.VERSIONS:
        sd = sale_data.details(data_boc, cc.version)
        if not sd or sd.complete or not sd.nft or sd.nano <= 0:
            return None
        if sale_data.is_untrusted_marketplace(sd, cc.version, registry) is not None:
            return None
        mp = _confirmed_marketplace(registry, sd.fee_wallet, sd.marketplace)
        return {
            "deal_kind": "sale",
            "_requires_escrow": True,
            "contract": contract_addr,
            "nft": sd.nft,
            "nfts": [sd.nft],
            "seller": sd.owner,
            "marketplace": mp,
            "program": f"{cc.name} {cc.version}",
            "price_nano": sd.nano,
            "price_gram": _gram(sd.nano),
        }

    # 3. Auction (Getgems / Marketapp open code)
    if cc.type == "auction" and cc.version in auction_data.VERSIONS:
        ad = auction_data.details(data_boc, cc.version)
        if not ad or ad.ended or ad.canceled or not ad.activated or not ad.nft:
            return None
        ad_end_ts = valid_unix_ts(ad.end_time)
        if ad_end_ts and ad_end_ts < now_ts:
            return None
        if ad.is_jetton_mode:
            return None
        price_nano = ad.last_bid_nano or ad.min_bid_nano
        if price_nano <= 0:
            return None
        mp = _confirmed_marketplace(registry, ad.fee_wallet, ad.marketplace)
        return {
            "deal_kind": "auction",
            "_requires_escrow": True,
            "contract": contract_addr,
            "nft": ad.nft,
            "nfts": [ad.nft],
            "seller": ad.owner,
            "marketplace": mp,
            "program": f"{cc.name} {cc.version}",
            "price_nano": price_nano,
            "price_gram": _gram(price_nano),
            "last_bid_gram": _gram(ad.last_bid_nano) if ad.last_bid_nano else None,
            "min_bid_gram": _gram(ad.min_bid_nano) if ad.min_bid_nano else None,
            "max_bid_gram": _gram(ad.max_bid_nano) if ad.max_bid_nano else None,
            "end_time": iso_time(ad_end_ts),
        }

    # 4. Fragment teleitem (Usernames, Anonymous Numbers, Telegram Gifts)
    if cc.type == "telemint":
        td = fragment_data.details(data_boc)
        if not td or not td.initialized or not td.has_auction:
            return None
        td_end_ts = valid_unix_ts(td.end_time)
        if td_end_ts and td_end_ts < now_ts:
            return None
        mp = "Fragment" if fragment_data.is_confirmed_fragment(td, registry) else None
        if td.is_buy_now:
            price_nano = td.max_bid_nano
            if price_nano <= 0:
                return None
            return {
                "deal_kind": "sale",
                "contract": contract_addr,
                "nft": contract_addr,
                "nfts": [contract_addr],
                "seller": td.owner,
                "marketplace": mp,
                "program": "Fragment Buy Now (teleitem)",
                "price_nano": price_nano,
                "price_gram": _gram(price_nano),
                "end_time": iso_time(td_end_ts),
            }
        price_nano = td.last_bid_nano or td.min_bid_nano
        if price_nano <= 0:
            return None
        return {
            "deal_kind": "auction",
            "contract": contract_addr,
            "nft": contract_addr,
            "nfts": [contract_addr],
            "seller": td.owner,
            "marketplace": mp,
            "program": "Fragment Auction (teleitem)",
            "price_nano": price_nano,
            "price_gram": _gram(price_nano),
            "last_bid_gram": _gram(td.last_bid_nano) if td.last_bid_nano else None,
            "min_bid_gram": _gram(td.min_bid_nano) if td.min_bid_nano else None,
            "max_bid_gram": _gram(td.max_bid_nano) if td.max_bid_nano else None,
            "end_time": iso_time(td_end_ts),
        }

    # 5. Marketapp NftBundleSale
    if cc.type == "bundle_sale":
        bd = marketapp_data.bundle_details(data_boc)
        if not bd or bd.state_name != "ACTIVE" or bd.price_nano <= 0:
            return None
        if bd.expires_at and bd.expires_at < now_ts:
            return None
        mp = _confirmed_marketplace(registry, bd.fee_wallet, bd.marketplace)
        return {
            "deal_kind": "sale",
            "_requires_escrow": True,
            "contract": contract_addr,
            "nfts": [a for a, _ in bd.nfts],
            "seller": bd.owner,
            "marketplace": mp,
            "program": "NftBundleSale v1",
            "price_nano": bd.price_nano,
            "price_gram": _gram(bd.price_nano),
            "expires_at": iso_time(bd.expires_at) if bd.expires_at else None,
        }

    # 6. Getgems NftSwap
    if cc.type == "nft_swap":
        gs = getgems_swap_data.swap_details(data_boc)
        if not gs or gs.state_name != "ACTIVE":
            return None
        mp = _confirmed_marketplace(registry, gs.commission_gainer, gs.supervisor)
        surcharge_nano = gs.left.surcharge_nano or gs.right.surcharge_nano
        return {
            "deal_kind": "swap",
            "contract": contract_addr,
            "marketplace": mp,
            "program": "NftSwap v1",
            "price_nano": surcharge_nano,
            "price_gram": _gram(surcharge_nano) if surcharge_nano > 0 else "0",
            "side1_wallet": gs.left.trader,
            "side2_wallet": gs.right.trader,
            "nfts": [a for a, _ in gs.left.nfts] + [a for a, _ in gs.right.nfts],
            "side1_nfts": [a for a, _ in gs.left.nfts],
            "side2_nfts": [a for a, _ in gs.right.nfts],
        }

    # 7. Getgems NftOffer / CollectionOffer (optional info)
    if cc.type == "offer" and cc.version in offer_data.VERSIONS:
        od = offer_data.details(data_boc, cc.version)
        if not od or od.complete or not od.nft or od.price_nano <= 0:
            return None
        if od.finish_at and od.finish_at < now_ts:
            return None
        mp = _confirmed_marketplace(registry, od.fee_wallet, od.marketplace)
        return {
            "deal_kind": "sale",
            "contract": contract_addr,
            "nft": od.nft,
            "nfts": [od.nft],
            "buyer": od.buyer,
            "marketplace": mp,
            "program": f"{cc.name} {cc.version}",
            "price_nano": od.price_nano,
            "price_gram": _gram(od.price_nano),
            "expires_at": iso_time(od.finish_at) if od.finish_at else None,
        }

    return None


def _parse_mena_listing(row: dict) -> dict | None:
    if not isinstance(row, dict):
        return None
    status = str(row.get("status") or "ACTIVE").upper()
    if status not in ("ACTIVE", "OPEN"):
        return None
    try:
        nano = int(row.get("tonAmount") or 0)
    except (TypeError, ValueError):
        return None
    raw_nfts = row.get("nfts") or []
    nfts = []
    for item in raw_nfts:
        addr = item if isinstance(item, str) else (item.get("address") if isinstance(item, dict) else None)
        norm = tc.raw(addr)
        if norm:
            nfts.append(norm)
    if not nfts:
        return None
    return {
        "deal_kind": "sale",
        "contract": None,
        "offer_id": row.get("id"),
        "nft": nfts[0] if len(nfts) == 1 else None,
        "nfts": nfts,
        "seller": tc.raw(row.get("ownerAddress")),
        "marketplace": "Mena",
        "program": "Mena Listing",
        "price_nano": nano,
        "price_gram": _gram(nano),
        "untrusted_comment": untrusted.clean(row.get("comment")) if row.get("comment") else None,
    }


def _market_stats(items: list[dict], scanned: int) -> dict:
    priced = sorted(x["price_nano"] for x in items if x.get("price_nano", 0) > 0)
    min_price_gram = _gram(priced[0]) if priced else None
    median_gram = None
    if len(priced) >= 2:
        mid = len(priced) // 2
        med = Fraction(priced[mid]) if len(priced) % 2 else Fraction(priced[mid - 1] + priced[mid], 2)
        median_gram = fmt(med / 10**GRAM_DECIMALS)
    by_mp: dict[str, int] = {}
    for x in items:
        mp = x.get("marketplace") or "не определена"
        by_mp[mp] = by_mp.get(mp, 0) + 1
    return {
        "scanned": scanned,
        "active_found": len(items),
        "slice_min_price_gram": min_price_gram,
        "median_gram": median_gram,
        "by_marketplace": [{"marketplace": k, "count": v} for k, v in sorted(by_mp.items())],
        "scope_note": "только по просмотренному срезу, не флор всей коллекции",
    }


def _apply_filters(
    items: list[dict],
    *,
    marketplace: str | None,
    deal_kind: str,
    min_price_nano: int | None,
    max_price_nano: int | None,
) -> list[dict]:
    out = []
    for x in items:
        if marketplace and (x.get("marketplace") or "").lower() != marketplace.lower():
            continue
        if deal_kind != "all" and x.get("deal_kind") != deal_kind:
            continue
        nano = x.get("price_nano", 0)
        if min_price_nano is not None and nano < min_price_nano:
            continue
        if max_price_nano is not None and nano > max_price_nano:
            continue
        out.append(x)
    return out


def decode_bundle_deals(bundle: dict, registry: Registry) -> list[dict]:
    """Decode all active contracts in a `deals` bundle (used before enriching NFT snapshots)."""
    now_ts = int(bundle.get("fetched_at") or 0)
    states = bundle.get("account_states") or {}
    out: list[dict] = []
    for caddr in bundle.get("deployed_order") or []:
        decoded = _decode_contract_deal(caddr, states.get(caddr), registry, now_ts=now_ts)
        if decoded:
            out.append(decoded)
    return out


def analyze_listings(
    bundle: dict,
    registry: Registry,
    *,
    marketplace: str | None = None,
    deal_kind: str = "all",
    min_price_nano: int | None = None,
    max_price_nano: int | None = None,
    limit: int = 10,
) -> dict:
    now_ts = int(bundle.get("fetched_at") or 0)
    coll_addr = bundle["collection_address"]
    coll_entry = registry.collection(coll_addr)
    states = bundle.get("account_states") or {}
    nfts_by_addr = {n["address"]: n for n in bundle.get("nfts") or []}

    decoded: list[dict] = []
    seen_contracts: set[str] = set()
    for n in bundle.get("nfts") or []:
        target = n["sale_contract"] if (n["on_sale"] and n["sale_contract"]) else n["address"]
        if n["on_sale"] and n["sale_contract"] and n.get("owner") != n["sale_contract"]:
            continue  # drop phantom listing where NFT is not physically held by sale_contract (exit=216)
        if not target or target in seen_contracts or target not in states:
            continue
        seen_contracts.add(target)
        item = _decode_contract_deal(target, states.get(target), registry, now_ts=now_ts, nft_hint=n)
        if not item:
            continue
        # Ensure NFT belongs to this collection (guard against unrelated sale contract)
        if item.get("nft") and item["nft"] in nfts_by_addr:
            item["untrusted_name"] = untrusted.clean(nfts_by_addr[item["nft"]].get("name"))
        decoded.append(item)

    for mrow in bundle.get("mena_listings") or []:
        parsed = _parse_mena_listing(mrow)
        if parsed:
            decoded.append(parsed)

    stats = _market_stats(decoded, scanned=len(bundle.get("nfts") or []))
    filtered = _apply_filters(
        decoded, marketplace=marketplace, deal_kind=deal_kind,
        min_price_nano=min_price_nano, max_price_nano=max_price_nano,
    )
    filtered.sort(key=lambda x: (x.get("price_nano", 0), x.get("contract") or x.get("offer_id") or ""))
    shown = filtered[:limit]

    signals_found: list[dict] = []
    clean_shown = []
    wallets: list[str] = []
    contracts: list[str] = []
    for x in shown:
        row = {k: v for k, v in x.items() if k not in ("price_nano", "untrusted_name", "untrusted_comment", "_requires_escrow") and v is not None}
        u_block = {}
        if x.get("untrusted_name"):
            u_block["name"] = x["untrusted_name"]
        if x.get("untrusted_comment"):
            u_block["comment"] = x["untrusted_comment"]
        if u_block:
            row["untrusted"] = u_block
            instr = sig.instructions(u_block, owner="продавца")
            if instr["detected"]:
                signals_found.append({"code": "instructions_in_owner_text", "severity": "warning",
                                      "text": "в имени или комментарии листинга текст, похожий на команду агенту"})
        if row.get("seller"):
            wallets.append(row["seller"])
        if row.get("contract"):
            contracts.append(row["contract"])
        clean_shown.append(row)

    role_map: dict[str, list[str]] = {}
    if wallets:
        role_map[roles.WALLET_TEXT] = list(dict.fromkeys(wallets))
    if contracts:
        role_map["контракт сделки"] = list(dict.fromkeys(contracts))

    out = {
        "scope": "listings",
        "as_of": iso_time(now_ts),
        "complete": not bundle.get("errors"),
        "errors": list(bundle.get("errors") or []),
        "collection": {
            "address": coll_addr,
            "name": coll_entry.name if coll_entry else None,
            "in_registry": coll_entry is not None,
        },
        "filters": {k: v for k, v in (
            ("marketplace", marketplace),
            ("deal_kind", deal_kind if deal_kind != "all" else None),
            ("min_price_gram", _gram(min_price_nano) if min_price_nano is not None else None),
            ("max_price_gram", _gram(max_price_nano) if max_price_nano is not None else None),
        ) if v is not None},
        "market_stats": stats,
        "total_matched": len(filtered),
        "shown_count": len(clean_shown),
        "items": clean_shown,
        "signals": signals_found,
        "roles": role_map,
    }
    if len(filtered) > len(clean_shown):
        out["omitted"] = {"not_shown": len(filtered) - len(clean_shown)}
    return out


def analyze_deals(
    bundle: dict,
    registry: Registry,
    *,
    collection_address: str | None = None,
    marketplace: str | None = None,
    deal_kind: str = "all",
    min_price_nano: int | None = None,
    max_price_nano: int | None = None,
    limit: int = 10,
) -> dict:
    now_ts = int(bundle.get("fetched_at") or 0)
    snaps = bundle.get("nft_snapshots") or {}
    decoded = decode_bundle_deals(bundle, registry)
    for mrow in bundle.get("mena_listings") or []:
        parsed = _parse_mena_listing(mrow)
        if parsed:
            decoded.append(parsed)

    # Enrich each deal with collection names from nft_snapshots and drop phantom listings (exit=216)
    enriched = []
    for x in decoded:
        colls = []
        coll_addrs = set()
        phantom = False
        caddr = x.get("contract")
        needs_escrow = bool(caddr) and bool(x.get("_requires_escrow"))
        for a in x.get("nfts") or []:
            sn = snaps.get(a)
            # Fail closed on escrow-backed sales/bundles/auctions (excludes NftOffer where seller holds NFT!)
            if needs_escrow and a != caddr and (sn is None or sn.get("owner") != caddr):
                phantom = True
                break
            if sn and sn.get("collection_address"):
                ca = sn["collection_address"]
                coll_addrs.add(ca)
                ce = registry.collection(ca)
                cname = ce.name if ce else None
                if cname and cname not in colls:
                    colls.append(cname)
        if phantom:
            continue
        if collection_address and collection_address not in coll_addrs:
            continue
        if colls:
            x["collections"] = colls
        enriched.append(x)

    stats = _market_stats(enriched, scanned=len(bundle.get("deployed_order") or []))
    filtered = _apply_filters(
        enriched, marketplace=marketplace, deal_kind=deal_kind,
        min_price_nano=min_price_nano, max_price_nano=max_price_nano,
    )
    shown = filtered[:limit]

    wallets: list[str] = []
    contracts: list[str] = []
    clean_shown = []
    for x in shown:
        row = {k: v for k, v in x.items() if k not in ("price_nano", "untrusted_comment", "_requires_escrow") and v is not None}
        for wkey in ("seller", "buyer", "side1_wallet", "side2_wallet"):
            if row.get(wkey):
                wallets.append(row[wkey])
        if row.get("contract"):
            contracts.append(row["contract"])
        clean_shown.append(row)

    role_map: dict[str, list[str]] = {}
    if wallets:
        role_map[roles.WALLET_TEXT] = list(dict.fromkeys(wallets))
    if contracts:
        role_map["контракт сделки"] = list(dict.fromkeys(contracts))

    coll_entry = registry.collection(collection_address) if collection_address else None
    out = {
        "scope": "deals",
        "as_of": iso_time(now_ts),
        "complete": not bundle.get("errors"),
        "errors": list(bundle.get("errors") or []),
        "collection": ({"address": collection_address, "name": coll_entry.name if coll_entry else None,
                        "in_registry": coll_entry is not None} if collection_address else None),
        "filters": {k: v for k, v in (
            ("marketplace", marketplace),
            ("deal_kind", deal_kind if deal_kind != "all" else None),
            ("min_price_gram", _gram(min_price_nano) if min_price_nano is not None else None),
            ("max_price_gram", _gram(max_price_nano) if max_price_nano is not None else None),
        ) if v is not None},
        "market_stats": stats,
        "total_matched": len(filtered),
        "shown_count": len(clean_shown),
        "items": clean_shown,
        "signals": [],
        "roles": role_map,
    }
    if len(filtered) > len(clean_shown):
        out["omitted"] = {"not_shown": len(filtered) - len(clean_shown)}
    return out


def analyze_holders(
    bundle: dict,
    registry: Registry,
    *,
    owner_active_days: int = 30,
    exclude_on_sale: bool = True,
    min_nfts_in_collection: int = 1,
    min_balance_nano: int | None = None,
    limit: int = 10,
) -> dict:
    now_ts = int(bundle.get("fetched_at") or 0)
    coll_addr = bundle["collection_address"]
    coll_entry = registry.collection(coll_addr)
    gateways = registry.gift_gateways
    wallet_states = bundle.get("wallet_states") or {}
    activity = bundle.get("owner_activity") or {}
    gift_traits = bundle.get("gift_traits") or {}

    by_owner: dict[str, list[dict]] = {}
    skipped_on_sale = 0
    skipped_gateway = 0
    for n in bundle.get("nfts") or []:
        owner = n["real_owner"] or n["owner"]
        if not owner or owner == tc.BURN_ADDRESS:
            continue
        if owner in gateways:
            skipped_gateway += 1
            continue
        if exclude_on_sale and n["on_sale"]:
            skipped_on_sale += 1
            continue
        by_owner.setdefault(owner, []).append(n)

    cutoff = now_ts - owner_active_days * 86_400
    holders_out: list[dict] = []
    skipped_service_wallets = 0
    for owner in bundle.get("candidate_owners") or []:
        items = by_owner.get(owner) or []
        if len(items) < min_nfts_in_collection:
            continue
        ws = wallet_states.get(owner)
        if not ws or ws.get("is_wallet") is False:
            continue
        if is_service_wallet_type(ws.get("wallet_type")):
            skipped_service_wallets += 1
            continue
        last_ts = activity.get(owner)
        if last_ts is None or last_ts < cutoff:
            continue
        bal_nano = int(ws.get("balance") or 0)
        if min_balance_nano is not None and bal_nano < min_balance_nano:
            continue
        bal_gram = _gram(bal_nano)
        days_ago = max(0, (now_ts - last_ts) // 86_400)
        sample_nfts = []
        for n in items[:5]:
            entry = {"address": n["address"], "on_sale": n["on_sale"]}
            gt = gift_traits.get(n["address"])
            if gt:
                entry["gift_traits"] = gt
                pats = detect_patterns(gt.get("number"), gt.get("model"), gt.get("backdrop"))
                if pats:
                    entry["patterns"] = pats
            sample_nfts.append(entry)
        holder_row: dict = {
            "wallet": owner,
            "balance_gram": bal_gram,
            "_bal_nano": bal_nano,
            "last_active": iso_time(last_ts),
            "active_days_ago": days_ago,
            "nfts_count": len(items),
            "nfts": sample_nfts,
        }
        if ws.get("wallet_type"):
            holder_row["wallet_type"] = ws["wallet_type"]
        holders_out.append(holder_row)

    holders_out.sort(key=lambda h: (-h["nfts_count"], -h["_bal_nano"], h["active_days_ago"], h["wallet"]))
    for h in holders_out:
        h.pop("_bal_nano", None)
    shown = holders_out[:limit]

    role_map = {roles.WALLET_TEXT: [h["wallet"] for h in shown]} if shown else {}
    h_filters: dict = {
        "owner_active_days": owner_active_days,
        "exclude_on_sale": exclude_on_sale,
        "min_nfts_in_collection": min_nfts_in_collection,
    }
    if min_balance_nano is not None:
        h_filters["min_balance_gram"] = _gram(min_balance_nano)
    out = {
        "scope": "holders",
        "as_of": iso_time(now_ts),
        "complete": not bundle.get("errors"),
        "errors": list(bundle.get("errors") or []),
        "collection": {
            "address": coll_addr,
            "name": coll_entry.name if coll_entry else None,
            "in_registry": coll_entry is not None,
        },
        "filters": h_filters,
        "scan_summary": {
            "scanned_nfts": bundle.get("scanned_nfts", len(bundle.get("nfts") or [])),
            "skipped_on_sale": skipped_on_sale,
            "skipped_in_telegram": skipped_gateway,
            "skipped_service_wallets": skipped_service_wallets,
            "wallets_checked": len(wallet_states),
            "active_holders_found": len(holders_out),
        },
        "total_matched": len(holders_out),
        "shown_count": len(shown),
        "items": shown,
        "signals": [],
        "roles": role_map,
    }
    if len(holders_out) > len(shown):
        out["omitted"] = {"not_shown": len(holders_out) - len(shown)}
    return out


def analyze_underpriced(
    scan: dict,
    registry: Registry,
    *,
    collection_address: str | None = None,
    driver: str = "auto",
    min_price_nano: int | None = None,
    max_price_nano: int | None = None,
    max_auction_hours: float | None = None,
    now_ts: int | None = None,
) -> dict:
    """Format local GiftStore underpriced scan into deterministic market output (no network)."""
    import time as _time

    ts = int(now_ts if now_ts is not None else _time.time())
    coll_entry = registry.collections.get(collection_address) if collection_address else None
    if scan.get("not_indexed"):
        return {
            "scope": "underpriced",
            "as_of": iso_time(ts),
            "complete": False,
            "errors": ["локальный индекс листингов подарков не заполнен (запустите scripts/sync_listings.py)"],
            "items": [],
            "signals": [],
        }

    items_out: list[dict] = []
    nft_addrs: list[str] = []
    sale_addrs: list[str] = []
    for raw_item in scan.get("items") or []:
        caddr = raw_item["collection_address"]
        centry = registry.collections.get(caddr)
        traits = raw_item.get("traits") or {}
        pats = detect_patterns(raw_item.get("number"), traits.get("model"), traits.get("backdrop"))
        drv = raw_item["driver"]
        nft_addr = raw_item["nft"]
        contract_addr = raw_item.get("contract")
        nft_addrs.append(nft_addr)
        if contract_addr:
            sale_addrs.append(contract_addr)
        auc_end_ts = valid_unix_ts(raw_item.get("auction_end_ts"))
        auc_end_iso = iso_time(auc_end_ts)
        auc_hours_left = round((auc_end_ts - ts) / 3600.0, 1) if auc_end_ts else None
        liq_raw = raw_item.get("collection_liquidity")
        liq_out = None
        if liq_raw:
            liq_out = {
                "liquidity_tier": liq_raw.get("liquidity_tier"),
                "sales_per_day": liq_raw.get("sales_per_day"),
            }
            if liq_raw.get("recent_sale_median_nano") is not None:
                liq_out["recent_sale_median_gram"] = _gram(int(liq_raw["recent_sale_median_nano"]))
            if liq_raw.get("recent_sale_max_nano") is not None:
                liq_out["recent_sale_max_gram"] = _gram(int(liq_raw["recent_sale_max_nano"]))
        items_out.append({
            "nft": nft_addr,
            "contract": contract_addr,
            "collection_address": caddr,
            "collection_name": centry.name if centry else None,
            "number": raw_item.get("number"),
            "traits": traits,
            "patterns": pats,
            "listing_kind": raw_item.get("listing_kind", "fixed_sale"),
            **({"auction_end_time": auc_end_iso, "auction_ends_in_hours": auc_hours_left} if auc_end_iso else {}),
            "price_gram": _gram(raw_item["price_nano"]),
            "collection_floor_gram": _gram(raw_item["collection_floor_nano"]),
            "driver": {
                "kind": drv["kind"],
                "value": drv["value"],
                "peers_count": drv["peers_count"],
                "distinct_top15": drv["distinct_top15"],
                "next_lowest_gram": _gram(drv["next_lowest_nano"]),
                "third_lowest_gram": _gram(drv["third_lowest_nano"]),
                "median_gram": _gram(drv["median_nano"]),
                "discount_vs_next_pct": drv["discount_vs_next_pct"],
                "discount_vs_median_pct": drv["discount_vs_median_pct"],
                "next_vs_collection": drv.get("next_vs_collection"),
                **({"backdrop_above_model_floor": True} if drv.get("backdrop_above_model_floor") else {}),
                **({"asking_above_recent_sales": True} if drv.get("asking_above_recent_sales") else {}),
            },
            **({"rank_score": raw_item["rank_score"]} if raw_item.get("rank_score") is not None else {}),
            **({"collection_liquidity": liq_out} if liq_out else {}),
            "index_age_min": round(raw_item.get("index_age_s", 0) / 60.0, 1),
        })

    role_map: dict[str, list[str]] = {}
    if nft_addrs:
        role_map["NFT"] = list(dict.fromkeys(nft_addrs))
    if sale_addrs:
        role_map["контракт продажи"] = list(dict.fromkeys(sale_addrs))

    signals_out: list[dict] = []
    oldest_s = scan.get("oldest_sync_age_s")
    if oldest_s is not None and oldest_s > 600:
        signals_out.append({
            "kind": "stale_local_index",
            "severity": "info",
            "text": (
                f"локальный индекс обновлялся до {oldest_s // 60} мин назад — "
                "перед сделкой обязательно перепроверь выбранного кандидата вживую через ton_check_offer"
            ),
        })

    u_kind = scan.get("deal_kind", "all")
    out: dict = {
        "scope": "underpriced",
        "as_of": iso_time(ts),
        "complete": True,
        "errors": [],
        "source": "local_listing_index",
        "filters": {
            "driver": driver,
            "deal_kind": u_kind,
            "min_price_gram": _gram(min_price_nano) if min_price_nano is not None else None,
            "max_price_gram": _gram(max_price_nano) if max_price_nano is not None else None,
            **({"max_auction_hours": max_auction_hours} if max_auction_hours is not None else {}),
        },
        "scan_summary": {
            "indexed_collections": scan.get("indexed_collections", 0),
            "scanned_listings": scan.get("scanned_listings", 0),
            "candidates_total": scan.get("candidates_total", len(items_out)),
            **({"filtered_illiquid_collections": scan["filtered_illiquid_collections"]} if scan.get("filtered_illiquid_collections") else {}),
            "oldest_sync_age_min": round(oldest_s / 60.0, 1) if oldest_s is not None else None,
            **({"auto_refresh": scan["auto_refresh"]} if scan.get("auto_refresh") else {}),
        },
        "total_matched": scan.get("candidates_total", len(items_out)),
        "shown_count": len(items_out),
        "items": items_out,
        "signals": signals_out,
        "next_step": (
            "перепроверь топ-кандидатов вживую через ton_check_offer "
            "(для fixed_sale — по contract, для auction — по nft; для аукциона рассчитай жёсткий max_bid и проверь end_time)"
        ),
        "roles": role_map,
    }
    if collection_address:
        out["collection"] = {
            "address": collection_address,
            "name": coll_entry.name if coll_entry else None,
            "in_registry": coll_entry is not None,
        }
    total_matched = out["total_matched"]
    if total_matched > len(items_out):
        out["omitted"] = {"not_shown": total_matched - len(items_out)}
    return out


def analyze_instant_sell(
    bundle: dict,
    registry: Registry,
    *,
    collection_address: str | None = None,
    marketplace: str | None = None,
    min_price_nano: int | None = None,
    max_price_nano: int | None = None,
    only_gifts: bool = True,
    limit: int = 10,
) -> dict:
    """Analyze on-chain Getgems & Marketapp CollectionOffer Instant Sell pools (+ optional Getgems API orderbook)."""
    ts = int(bundle.get("fetched_at") or 0)
    errors = list(bundle.get("errors") or [])
    states = bundle.get("account_states") or {}
    fixed_floors = bundle.get("fixed_floors") or {}
    liq_map = bundle.get("liquidity_by_collection") or {}

    raw_offers: list[dict] = []
    seen_contracts: set[str] = set()

    # 1. Optional Getgems Public API offers first (includes 0/N unfilled & Trait Offers)
    for api_o in bundle.get("api_offers") or []:
        caddr = api_o.get("contract")
        if caddr:
            seen_contracts.add(caddr)
        coll = api_o.get("collection") or collection_address
        if not coll:
            continue
        finish_at = api_o.get("finish_at")
        filled_n = int(api_o.get("filled_count") or 0)
        total_n = api_o.get("total_count")
        slots_open = (total_n is None) or (filled_n < int(total_n))
        underfunded = False
        if caddr and caddr in states and not api_o.get("is_offchain"):
            bal_raw = (states.get(caddr) or {}).get("balance")
            if bal_raw is not None:
                try:
                    underfunded = int(bal_raw) < int(api_o["price_nano"])
                except (TypeError, ValueError):
                    underfunded = False
        active = bool(api_o.get("active", True)) and slots_open and (not finish_at or finish_at > ts) and (not underfunded)
        raw_offers.append({
            "marketplace": "Getgems",
            "source": "getgems_api",
            "contract": caddr,
            "buyer": api_o.get("buyer"),
            "collection_address": coll,
            "price_nano": int(api_o["price_nano"]),
            "filled_count": int(api_o.get("filled_count") or 0),
            "total_count": api_o.get("total_count"),
            "finish_at": finish_at,
            "active": active,
            "is_offchain": bool(api_o.get("is_offchain")),
            "trait_filtered": bool(api_o.get("attributes")),
            "attributes": api_o.get("attributes") or [],
        })

    # 2. Pure on-chain CollectionOffer contracts (Getgems v1/v2 + Marketapp marketapp_v1)
    for caddr, st in states.items():
        if caddr in seen_contracts or not st or not st.get("data_boc"):
            continue
        cc = registry.contract_codes.get(st.get("code_hash"))
        if cc is None or cc.type != "collection_offer":
            continue
        if cc.version == "marketapp_v1":
            co = marketapp_data.collection_offer_details(st["data_boc"])
            mp_fallback = "Marketapp"
        else:
            co = getgems_swap_data.collection_offer_details(st["data_boc"], cc.version or "v1")
            mp_fallback = "Getgems"
        if co is None or not co.collection or co.price_per_item_nano <= 0:
            continue
        mp = _confirmed_marketplace(registry, co.fee_wallet, co.marketplace) or mp_fallback
        bal_raw = st.get("balance")
        underfunded = False
        if bal_raw is not None:
            try:
                underfunded = int(bal_raw) < int(co.price_per_item_nano)
            except (TypeError, ValueError):
                underfunded = False
        slots_open = (co.total_count is None) or (int(co.filled_count or 0) < int(co.total_count))
        active = (not co.complete) and slots_open and (not co.finish_at or co.finish_at > ts) and (not underfunded)
        attrs = list(getattr(co, "attributes", ()) or ())
        is_filtered = bool(
            getattr(co, "trait_filtered", False)
            or getattr(co, "merkle_root_hex", None)
            or getattr(co, "whitelist_url", None)
            or attrs
        )
        seen_contracts.add(caddr)
        raw_offers.append({
            "marketplace": mp,
            "source": "onchain",
            "contract": caddr,
            "buyer": co.buyer,
            "collection_address": co.collection,
            "price_nano": int(co.price_per_item_nano),
            "filled_count": int(co.filled_count or 0),
            "total_count": co.total_count,
            "finish_at": co.finish_at or None,
            "active": active,
            "is_offchain": False,
            "trait_filtered": is_filtered,
            "attributes": attrs,
        })

    # Compute true top active non-trait-filtered on-chain bid per collection from ALL raw_offers
    # BEFORE applying min_price/max_price display filters so max_price_gram=25 never hides a 30+ GRAM top bid!
    top_active_by_coll: dict[str, int] = {}
    for o in raw_offers:
        if o["active"] and not o["trait_filtered"] and not o["is_offchain"]:
            ca = o["collection_address"]
            if ca not in top_active_by_coll or o["price_nano"] > top_active_by_coll[ca]:
                top_active_by_coll[ca] = o["price_nano"]

    matched: list[dict] = []
    for o in raw_offers:
        caddr = o["collection_address"]
        if collection_address and caddr != collection_address:
            continue
        ce = registry.collection(caddr)
        if only_gifts and collection_address is None and (ce is None or not ce.gift):
            continue
        if marketplace and (o["marketplace"] or "").lower() != marketplace.lower():
            continue
        p_nano = o["price_nano"]
        if min_price_nano is not None and p_nano < min_price_nano:
            continue
        if max_price_nano is not None and p_nano > max_price_nano:
            continue

        fl_info = fixed_floors.get(caddr) or {}
        fl_nano = fl_info.get("floor_nano")
        lq = liq_map.get(caddr) or {}
        rmed_nano = lq.get("recent_sale_median_nano")
        tier = lq.get("liquidity_tier")
        spd = lq.get("sales_per_day")

        spread_pct: float | None = None
        if fl_nano and fl_nano > 0:
            spread_pct = round(float(Fraction(fl_nano - p_nano, fl_nano) * 100), 1)

        # Safe market-making ceiling: 15% safety buffer below min(fixed_floor, median_real_sales)
        ref_nano: int | None = None
        if fl_nano and rmed_nano:
            ref_nano = min(int(fl_nano), int(rmed_nano))
        elif fl_nano:
            ref_nano = int(fl_nano)
        elif rmed_nano:
            ref_nano = int(rmed_nano)
        max_safe_nano = (ref_nano * 85 // 100) if ref_nano else None
        kill_switch_nano = p_nano * 108 // 100
        step_nano = 50_000_000  # 0.05 GRAM outbid step
        top_b = top_active_by_coll.get(caddr)
        effective_bar = max(top_b, p_nano) if (top_b is not None and not o["is_offchain"]) else p_nano
        outbid_viable = bool(
            o["active"]
            and max_safe_nano is not None
            and (effective_bar + step_nano) <= max_safe_nano
            and tier != "low"
        )
        matched.append({
            **o,
            "collection_name": ce.name if ce else None,
            "price_gram": _gram(p_nano),
            "fixed_floor_gram": _gram(fl_nano) if fl_nano else None,
            "spread_vs_floor_pct": spread_pct,
            "recent_sale_median_gram": _gram(rmed_nano) if rmed_nano else None,
            "liquidity_tier": tier,
            "sales_per_day": round(float(spd), 1) if spd is not None else None,
            "max_safe_bid_gram": _gram(max_safe_nano) if max_safe_nano else None,
            "kill_switch_floor_gram": _gram(kill_switch_nano),
            "outbid_viable": outbid_viable,
            **({"partial_book": True} if collection_address is None else {}),
            "expires_at": iso_time(o["finish_at"]) if o.get("finish_at") else None,
            "_max_safe_nano": max_safe_nano,
            "_sort_spread": spread_pct if spread_pct is not None else -999.0,
        })

    if collection_address:
        matched.sort(key=lambda x: (not x["active"], -x["price_nano"]))
        display_pool = matched
    else:
        # In market-wide mode, show the highest competing active bid per (collection, trait_filtered)
        # so one crowded collection never hides outbid-viable opportunities in other collections.
        by_bucket: dict[tuple[str, bool], dict] = {}
        for x in matched:
            key = (x["collection_address"], bool(x["trait_filtered"]))
            prev = by_bucket.get(key)
            if prev is None:
                by_bucket[key] = x
                continue
            # Prefer active over completed; within active prefer highest bid (the real bar to beat!)
            if x["active"] and not prev["active"]:
                by_bucket[key] = x
            elif x["active"] == prev["active"] and x["price_nano"] > prev["price_nano"]:
                by_bucket[key] = x
        display_pool = list(by_bucket.values())
        display_pool.sort(
            key=lambda x: (
                not x["active"],
                not x["outbid_viable"],
                -x["_sort_spread"],
                -(x.get("sales_per_day") or 0.0),
                x["price_nano"],
            )
        )
    shown = display_pool[:limit]
    items_out = [{k: v for k, v in it.items() if k not in ("price_nano", "_sort_spread", "_max_safe_nano")} for it in shown]

    active_n = sum(1 for x in matched if x["active"])
    contract_addrs = [x["contract"] for x in items_out if x.get("contract")]
    buyer_addrs = [x["buyer"] for x in items_out if x.get("buyer")]
    coll_addrs = [x["collection_address"] for x in items_out if x.get("collection_address")]
    if collection_address and collection_address not in coll_addrs:
        coll_addrs.insert(0, collection_address)
    role_map: dict[str, list[str]] = {}
    if coll_addrs:
        role_map["коллекция"] = list(dict.fromkeys(coll_addrs))
    if contract_addrs:
        role_map["коллекционный оффер"] = list(dict.fromkeys(contract_addrs))
    if buyer_addrs:
        role_map["покупатель оффера"] = list(dict.fromkeys(buyer_addrs))

    coll_summary: dict | None = None
    if collection_address:
        ce = registry.collection(collection_address)
        fl_info = fixed_floors.get(collection_address) or {}
        fl_nano = fl_info.get("floor_nano")
        lq = liq_map.get(collection_address) or {}
        rmed_nano = lq.get("recent_sale_median_nano")
        ref_nano = min(int(fl_nano), int(rmed_nano)) if (fl_nano and rmed_nano) else (fl_nano or rmed_nano)
        max_safe_nano = (ref_nano * 85 // 100) if ref_nano else None
        top_bid_nano = top_active_by_coll.get(collection_address)
        off_info = bundle.get("offchain_floor") or {}
        off_min_nano = off_info.get("min_nano")
        rec_nano: int | None = None
        if max_safe_nano and (lq.get("liquidity_tier") or "").lower() != "low":
            if top_bid_nano is None:
                rec_nano = max_safe_nano
            elif top_bid_nano + 50_000_000 <= max_safe_nano:
                rec_nano = top_bid_nano + 50_000_000
        coll_summary = {
            "collection_name": ce.name if ce else None,
            "fixed_floor_gram": _gram(fl_nano) if fl_nano else None,
            "offchain_floor_gram": _gram(off_min_nano) if off_min_nano else None,
            "recent_sale_median_gram": _gram(rmed_nano) if rmed_nano else None,
            "top_active_bid_gram": _gram(top_bid_nano) if top_bid_nano else None,
            "max_safe_bid_gram": _gram(max_safe_nano) if max_safe_nano else None,
            "recommended_bid_gram": _gram(rec_nano) if rec_nano else None,
            "liquidity_tier": lq.get("liquidity_tier"),
            "sales_per_day": round(float(lq["sales_per_day"]), 1) if lq.get("sales_per_day") is not None else None,
        }

    signals_out: list[dict] = []
    if not bundle.get("api_used"):
        if collection_address:
            signals_out.append({
                "kind": "onchain_only_no_offchain",
                "severity": "info",
                "text": (
                    "все ончейн-биды Getgems (v1/v2) и Marketapp, включая пустые 0/N, собраны бесплатно через Toncenter /messages; "
                    "оффчейн-подарки Getgems вне блокчейна не видны"
                ),
            })
        elif int(bundle.get("probed_collections") or 0) > 0:
            n_pr = int(bundle["probed_collections"])
            signals_out.append({
                "kind": "onchain_only_no_offchain",
                "severity": "info",
                "text": (
                    f"бесплатно проверены активные 0/N биды Getgems по {n_pr} наиболее ликвидным коллекциям и пулы Marketapp "
                    "через Toncenter /messages (показан верхний бид на коллекцию; передай collection для полного стакана)"
                ),
            })
        else:
            signals_out.append({
                "kind": "specify_collection_for_getgems_unfilled",
                "severity": "info",
                "text": (
                    "в режиме всего рынка видны свежие 0/N биды Marketapp и исполненные пулы Getgems; "
                    "передай конкретную collection, чтобы бесплатно подтянуть полный стакан 0/N бидов Getgems через /messages"
                ),
            })

    src_name = (
        "onchain_and_getgems_api"
        if bundle.get("api_used")
        else ("onchain_messages_and_fees" if bundle.get("unfilled_scanned") else "onchain_fee_stream")
    )
    out: dict = {
        "scope": "instant_sell",
        "as_of": iso_time(ts),
        "complete": not errors,
        "errors": errors,
        "source": src_name,
        "scan_summary": {
            "scanned_contracts": int(bundle.get("scanned_contracts") or 0),
            "offers_found": len(matched),
            "active_offers": active_n,
            "probed_collections": int(bundle.get("probed_collections") or 0),
            "getgems_api_used": bool(bundle.get("api_used")),
        },
        "total_matched": len(display_pool),
        "shown_count": len(items_out),
        "items": items_out,
        "signals": signals_out,
        "next_step": (
            "если спред ≥ 15%, ликвидность HIGH и recommended_bid_gram задан — ставь бумажный collection_bid "
            "строго выше top_active_bid_gram и не выше max_safe_bid_gram со сроком 6–24ч и kill-switch"
            if collection_address
            else "это срез рынка (не полный стакан) — перед collection_bid ОБЯЗАТЕЛЬНО вызови "
            "ton_market_search(scope='instant_sell', collection='<Имя>') для полного стакана коллекции"
        ),
        "roles": role_map,
    }
    if coll_summary:
        out["collection_summary"] = coll_summary
    if collection_address:
        ce = registry.collection(collection_address)
        out["collection"] = {
            "address": collection_address,
            "name": ce.name if ce else None,
            "in_registry": ce is not None,
        }
    if len(display_pool) > len(items_out):
        out["omitted"] = {"not_shown": len(display_pool) - len(items_out)}
    return out
