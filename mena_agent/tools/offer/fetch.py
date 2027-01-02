"""Network collector for offer analysis (spec 07).

Reuses the existing tools (wallet, nft_history, jetton, gifts) on one shared
ToncenterClient and adds two small batched queries:
- /nft/items for 100% of NFTs in the offer (ownership + collection + metadata);
- /accountStates for the deal contract (code hash + data BOC), when deployed.

Produces a plain JSON-serializable bundle; nothing here interprets the chain.
"""

from __future__ import annotations

import time
from fractions import Fraction
from pathlib import Path
from typing import Callable

import httpx

from mena_agent.chain import auction_data, fragment_data, getgems_swap_data, marketapp_data, sale_data
from mena_agent.chain import toncenter as tc
from mena_agent.chain.bundle_fetch import batched, raw_upper
from mena_agent.chain.units import INSTANT_SELL_AUCTION_BUFFER_S, parse_iso_unix_ts, valid_unix_ts
from mena_agent.registry import Registry
from mena_agent.ton.toncenter import ToncenterClient, ToncenterError
from mena_agent.tools.gifts.fetch import fresh_states, sale_prices
from mena_agent.tools.gifts.patterns import RARE_PREMIUM_BACKDROPS, detect_patterns, valuation_patterns
from mena_agent.tools.gifts.store import GiftStore
from mena_agent.tools.jetton import get_jetton
from mena_agent.tools.nft_history import get_nft_history
from mena_agent.tools.wallet import get_wallets

MAX_DEEP_NFTS = 5
MAX_DEEP_JETTONS = 5
MAX_GIFT_FLOORS = 5
GIFT_FLOOR_SAMPLE = 200  # 4 batched /nft/items requests (50 each): fast, never refuses big collections
NFT_BATCH = 50
# TEP-85 SBT getter `get_authority_address` method id
SBT_METHOD_ID = 84760
EXIT_METHOD_NOT_FOUND = 11
MAX_SBT_FALLBACK = 10


def _prioritized_nfts(offer: dict) -> list[str]:
    """Order unique NFTs so those the viewer receives are inspected deeply first."""
    s1, s2 = offer["sides"]["side1"]["nfts"], offer["sides"]["side2"]["nfts"]
    if offer.get("viewer") == "side1":
        ordered = s2 + s1  # side1 receives side2's NFTs
    elif offer.get("viewer") == "side2":
        ordered = s1 + s2  # side2 receives side1's NFTs
    else:
        ordered = s1 + s2
    return list(dict.fromkeys(ordered))


def _unique_jettons(offer: dict) -> list[str]:
    s1 = [j["minter"] for j in offer["sides"]["side1"]["jettons"]]
    s2 = [j["minter"] for j in offer["sides"]["side2"]["jettons"]]
    return list(dict.fromkeys(s1 + s2))


def _batch_nft_items(client: ToncenterClient, addresses: list[str], errors: list[str]) -> dict[str, dict]:
    """Batch /nft/items (50 per request) -> raw address -> normalized snapshot."""
    out: dict[str, dict] = {}
    for start in range(0, len(addresses), NFT_BATCH):
        chunk = addresses[start:start + NFT_BATCH]
        params = [("address", raw_upper(a)) for a in chunk] + [("limit", len(chunk))]
        try:
            answer = client.get("/nft/items", params)
        except ToncenterError as exc:
            errors.append(f"nft/items: {exc}")
            continue
        metadata = answer.get("metadata") or {}
        for item in answer.get("nft_items") or []:
            addr = tc.raw(item.get("address"))
            if not addr:
                continue
            meta = metadata.get(item.get("address")) or metadata.get(raw_upper(addr)) or {}
            token_info = next((t for t in (meta.get("token_info") or []) if isinstance(t, dict)), {})
            coll = item.get("collection") or {}
            coll_addr = tc.raw(item.get("collection_address") or coll.get("address"))
            coll_content = coll.get("collection_content") or {}
            content = item.get("content") or {}
            out[addr] = {
                "address": addr,
                "owner": tc.raw(item.get("owner_address")),
                "real_owner": tc.raw(item.get("real_owner")),
                "on_sale": bool(item.get("sale_contract_address")),
                "sale_contract": tc.raw(item.get("sale_contract_address")),
                "collection_address": coll_addr,
                "collection_name": coll_content.get("name"),
                "name": token_info.get("name") or content.get("name"),
                "description": token_info.get("description") or content.get("description"),
                "init": item.get("init"),
            }
    return out


def _batch_nft_account_states(client: ToncenterClient, addresses: list[str], errors: list[str]) -> dict[str, dict]:
    """Fetch code_hash + data_boc of NFT contracts themselves (used on fixprice_sale offers to detect
    Teleitem auction-lock honeypots where a hidden Fragment auction causes transfer bounce exit=214)."""
    if not addresses:
        return {}
    out: dict[str, dict] = {}
    b: dict = {"errors": []}
    states_upper, _ = batched(
        client, "/accountStates", "accounts", [raw_upper(a) for a in addresses], b,
        extra=[("include_boc", "true")],
    )
    errors += [f"nft accountStates: {e}" for e in b["errors"]]
    for k, v in states_upper.items():
        rk = tc.raw(k)
        if rk and isinstance(v, dict):
            out[rk] = {"code_hash": v.get("code_hash"), "data_boc": v.get("data_boc"), "status": v.get("status")}
    return out


def _batch_sbt_flags(client: ToncenterClient, addresses: list[str], errors: list[str]) -> dict[str, bool | None]:
    """Check whether NFTs are Soulbound Tokens (TEP-85) via `get_authority_address` (method 84760).

    Two-step check:
    1. Batch /accountStates (include_boc=false): if `contract_methods` is present, check SBT_METHOD_ID.
    2. If `contract_methods` is absent (e.g. Telegram gifts) on an active account, fallback to
       /runGetMethod `get_authority_address` (capped at MAX_SBT_FALLBACK to bound latency):
       exit_code == 0 -> True (SBT), exit_code == 11 -> False, anything else -> None (unknown).
    """
    out: dict[str, bool | None] = {}
    need_fallback: list[str] = []
    for start in range(0, len(addresses), NFT_BATCH):
        chunk = addresses[start:start + NFT_BATCH]
        params = [("address", raw_upper(a)) for a in chunk] + [("include_boc", "false")]
        try:
            answer = client.get("/accountStates", params)
        except ToncenterError as exc:
            errors.append(f"sbt accountStates: {exc}")
            continue
        for acc in answer.get("accounts") or []:
            addr = tc.raw(acc.get("address"))
            if not addr:
                continue
            methods = acc.get("contract_methods")
            if isinstance(methods, list) and methods:
                out[addr] = SBT_METHOD_ID in methods
            elif acc.get("status") == "active":
                need_fallback.append(addr)

    for addr in need_fallback[:MAX_SBT_FALLBACK]:
        try:
            res = client.post("/runGetMethod", {"address": raw_upper(addr), "method": "get_authority_address", "stack": []})
        except ToncenterError:
            out[addr] = None
            continue
        exit_code = res.get("exit_code")
        if exit_code == 0:
            out[addr] = True
        elif exit_code == EXIT_METHOD_NOT_FOUND:
            out[addr] = False
        else:
            out[addr] = None
    return out


def _fetch_jetton_balances(client: ToncenterClient, offer: dict, errors: list[str]) -> dict[str, dict[str, int]]:
    """Fetch exact jetton balances for each (side wallet, offered minter) pair."""
    out: dict[str, dict[str, int]] = {}
    for side_key in ("side1", "side2"):
        side = offer["sides"][side_key]
        wallet = side.get("wallet")
        minters = list(dict.fromkeys(j["minter"] for j in side.get("jettons") or []))
        if not wallet or not minters:
            continue
        params = (
            [("owner_address", raw_upper(wallet))]
            + [("jetton_address", raw_upper(m)) for m in minters]
            + [("limit", max(len(minters), 10))]
        )
        try:
            ans = client.get("/jetton/wallets", params)
        except ToncenterError as exc:
            errors.append(f"jetton/wallets ({side_key}): {exc}")
            continue
        w_map = out.setdefault(wallet, {})
        for m in minters:
            w_map.setdefault(m, 0)
        for row in ans.get("jetton_wallets") or []:
            minter = tc.raw(row.get("jetton"))
            if minter and minter in w_map:
                try:
                    w_map[minter] = max(w_map[minter], int(row.get("balance") or 0))
                except (TypeError, ValueError):
                    pass
    return out


def _contract_state(client: ToncenterClient, address: str, errors: list[str]) -> dict | None:
    try:
        answer = client.get("/accountStates", [("address", raw_upper(address)), ("include_boc", "true")])
    except ToncenterError as exc:
        errors.append(f"contract accountStates: {exc}")
        return None
    accounts = answer.get("accounts") or []
    if not accounts:
        return None
    acc = accounts[0]
    return {
        "address": tc.raw(acc.get("address")) or address,
        "status": acc.get("status"),
        "code_hash": acc.get("code_hash"),
        "data_boc": acc.get("data_boc"),
        "balance": acc.get("balance"),
    }


COLLECTION_FLOOR_SLICE = 100
MAX_LISTING_INDEX_AGE = 86_400  # 24h: use local SQLite true-floor index when fresh, else live fallback


def _gift_floor_from_index(
    store: GiftStore,
    registry: Registry,
    nft_address: str,
    collection_addr: str,
    model: str | None,
    backdrop: str | None,
    *,
    symbol: str | None = None,
    number: int | None = None,
    max_index_age_s: float = MAX_LISTING_INDEX_AGE,
    now_ts: float | None = None,
) -> dict | None:
    """Instant (1ms, 0 network) multi-level true floor lookup from local SQLite `listing` index (excluding self!).

    Evaluates combo `(model + backdrop)` as well as individual `model`, `backdrop`, `symbol`, and `collection`
    floors. When no peers of the exact combo are on sale, picks the dominant (highest-floor) individual trait
    instead of blindly falling back to model (e.g. Black backdrop 55 GRAM vs common model 8.9 GRAM)."""
    coll = collection_addr.lower()
    synced_at = store.listing_synced_at(coll)
    if synced_at is None:
        return None
    ref_now = now_ts if now_ts is not None else time.time()
    if max_index_age_s > 0 and (ref_now - synced_at) > max_index_age_s:
        return None

    now_fn = lambda: ref_now  # noqa: E731
    coll_fl = store.collection_floor(coll, exclude_address=nft_address, now=now_fn)
    wanted = {k: v for k, v in (("model", model), ("backdrop", backdrop)) if v}
    if not wanted:
        return None

    combo_fl = store.trait_floor(coll, model=model, backdrop=backdrop, exclude_address=nft_address, now=now_fn)
    if combo_fl is None:
        return None

    m_fl = store.trait_floor(coll, model=model, exclude_address=nft_address, now=now_fn) if model else None
    b_fl = store.trait_floor(coll, backdrop=backdrop, exclude_address=nft_address, now=now_fn) if backdrop else None
    s_fl = store.trait_floor(coll, symbol=symbol, exclude_address=nft_address, now=now_fn) if symbol else None

    def _trait_block(key: str, val: str, fl: dict | None) -> dict | None:
        if fl is None:
            return None
        return {
            key: val,
            "checked": fl["checked"],
            "total": fl["total"],
            "sampled": False,
            "on_sale_priced": fl["on_sale_priced"],
            "min_nano": fl["min_nano"],
            "median_nano": fl.get("median_nano"),
        }

    model_floor_info = _trait_block("model", model, m_fl) if model else None
    backdrop_floor_info = _trait_block("backdrop", backdrop, b_fl) if backdrop else None
    symbol_floor_info = _trait_block("symbol", symbol, s_fl) if symbol else None

    chosen_fl = combo_fl
    combo_peers_info: dict | None = None

    if combo_fl["min_nano"] is None:
        # No exact (model + backdrop) peers on sale: pick the strongest (highest-floor) single-trait driver!
        candidates: list[tuple[str, str, dict]] = []
        if model and m_fl is not None and m_fl.get("min_nano") is not None:
            candidates.append(("model", model, m_fl))
        if backdrop and b_fl is not None and b_fl.get("min_nano") is not None:
            candidates.append(("backdrop", backdrop, b_fl))
        if symbol and s_fl is not None and s_fl.get("min_nano") is not None:
            candidates.append(("symbol", symbol, s_fl))
        if candidates:
            best_key, best_val, best_fl = max(candidates, key=lambda item: item[2]["min_nano"])
            combo_peers_info = {
                "traits": dict(wanted),
                "checked": combo_fl["checked"],
                "total": combo_fl["total"],
                "on_sale_priced": combo_fl["on_sale_priced"],
            }
            wanted = {best_key: best_val}
            chosen_fl = best_fl

    patterns = detect_patterns(
        number,
        model,
        backdrop,
        combo_count=(combo_fl["total"] + 1) if (model and backdrop) else None,
        collection_total=(coll_fl["total"] + 1) if coll_fl is not None else None,
    )

    # Evaluate structural number/monochrome pattern floor from local index (0 network calls)
    pattern_floor_info: dict | None = None
    v_pats = valuation_patterns(number, model, backdrop)
    if v_pats:
        best_pf: dict | None = None
        for pat in v_pats:
            pf = store.pattern_floor(coll, pat, exclude_address=nft_address, now=now_fn)
            if pf is None or pf.get("min_nano") is None or pf.get("on_sale_priced", 0) < 3:
                continue
            if best_pf is None or pf["min_nano"] > best_pf["min_nano"]:
                best_pf = pf
        if best_pf is not None:
            pattern_floor_info = {
                "pattern": best_pf["pattern"],
                "checked": best_pf["checked"],
                "total": best_pf["total"],
                "sampled": False,
                "on_sale_priced": best_pf["on_sale_priced"],
                "min_nano": best_pf["min_nano"],
                "median_nano": best_pf.get("median_nano"),
            }

    floor_dyn = store.floor_dynamics(coll, now=(lambda: ref_now))

    entry = registry.collection(collection_addr)
    out = {
        "nft": nft_address,
        "collection": entry.name if entry else collection_addr,
        "traits": wanted,
        "checked": chosen_fl["checked"],
        "total": chosen_fl["total"],
        "sampled": False,
        "on_sale_priced": chosen_fl["on_sale_priced"],
        "min_nano": chosen_fl["min_nano"],
        "median_nano": chosen_fl.get("median_nano"),
        "excludes_self": True,
        "source": "listing_index",
        "as_of": synced_at,
    }
    if combo_peers_info is not None:
        out["combo_peers"] = combo_peers_info
    if model_floor_info is not None:
        out["model_floor"] = model_floor_info
    if backdrop_floor_info is not None:
        out["backdrop_floor"] = backdrop_floor_info
    if symbol_floor_info is not None:
        out["symbol_floor"] = symbol_floor_info
    if pattern_floor_info is not None:
        out["pattern_floor"] = pattern_floor_info
    if coll_fl is not None:
        out["collection_floor"] = coll_fl
    if floor_dyn is not None:
        out["floor_dynamics"] = floor_dyn
    if patterns:
        out["patterns"] = patterns
    return out


LIQUIDITY_TRANSFER_SAMPLE = 100
TRAIT_SALES_WINDOW_DAYS = 30
TRAIT_SALES_SAMPLE = 90
TRAIT_SALES_CHUNK = 18
INSTANT_SELL_FLOOR_PAGES = 3
INSTANT_SELL_FLOOR_PAGE_SIZE = 100
INSTANT_SELL_ARB_GAS_NANO = 350_000_000  # 0.35 GRAM claim + Instant Sell accept gas


def _extract_auction_end_ts(
    offer: dict,
    contract_state: dict | None,
    registry: Registry,
    *,
    now_ts: int,
) -> int | None:
    """Return effective unix end timestamp of an auction (or now_ts + duration when unstarted)."""
    if contract_state and contract_state.get("status") == "active":
        cc = registry.contract_codes.get(contract_state.get("code_hash"))
        boc = contract_state.get("data_boc")
        if cc and cc.type == "telemint":
            if not boc:
                return None
            td = fragment_data.details(boc)
            if td and td.has_auction and not td.is_buy_now:
                end_ts = valid_unix_ts(td.end_time)
                if end_ts is not None:
                    return end_ts
                raw_dur = td.end_time if (td.end_time and td.end_time > 0) else td.duration
                return (now_ts + int(raw_dur)) if (raw_dur and raw_dur > 0) else None
            return None
        if cc and cc.type == "auction":
            if not boc or cc.version not in auction_data.VERSIONS:
                return None
            ad = auction_data.details(boc, cc.version)
            if ad:
                end_ts = valid_unix_ts(ad.end_time)
                if end_ts is not None:
                    return end_ts
                return (now_ts + int(ad.end_time)) if (ad.end_time and ad.end_time > 0) else None
            return None
    return parse_iso_unix_ts(offer.get("expires_at"))


def _collection_instant_sell_floor(
    client: ToncenterClient,
    registry: Registry,
    collection_addr: str,
    *,
    now_ts: int,
    min_finish_ts: int | None = None,
    perpetual_only: bool = False,
    cache: dict | None = None,
) -> dict | None:
    """Discover the best active non-trait-filtered on-chain Instant Sell bid for `collection_addr`.

    When `min_finish_ts` (or `perpetual_only=True`) is given, prioritizes bids that remain active
    through the auction end + claim buffer so a newer short-expiry higher bid never shadows a valid
    covering bid beneath it. Falls back to the highest active bid when none covers the horizon.
    Best-effort: swallows Toncenter errors cleanly so it never breaks offer analysis.
    """
    cache_key = (collection_addr, min_finish_ts, perpetual_only)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    ce = registry.collection(collection_addr)
    if ce is None or not ce.name:
        if cache is not None:
            cache[cache_key] = None
        return None

    bh = getgems_swap_data.collection_offer_body_hash(ce.name)
    candidates: list[str] = []
    seen: set[str] = set()
    for page in range(INSTANT_SELL_FLOOR_PAGES):
        try:
            ans = client.get(
                "/messages",
                [
                    ("body_hash", bh),
                    ("direction", "in"),
                    ("sort", "desc"),
                    ("limit", INSTANT_SELL_FLOOR_PAGE_SIZE),
                    ("offset", page * INSTANT_SELL_FLOOR_PAGE_SIZE),
                ],
            )
        except ToncenterError:
            break
        msgs = ans.get("messages") or []
        for m in msgs:
            dst = tc.raw(m.get("destination"))
            if dst and dst not in seen:
                seen.add(dst)
                candidates.append(dst)
        if len(msgs) < INSTANT_SELL_FLOOR_PAGE_SIZE:
            break

    if not candidates:
        if cache is not None:
            cache[cache_key] = None
        return None

    b: dict = {"errors": []}
    states_upper, _ = batched(
        client,
        "/accountStates",
        "accounts",
        [raw_upper(a) for a in candidates],
        b,
        extra=[("include_boc", "true")],
    )
    active_bids: list[dict] = []
    for k, st in states_upper.items():
        caddr = tc.raw(k)
        if not caddr or not st or not st.get("data_boc"):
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
        if co is None or co.collection != collection_addr or co.price_per_item_nano <= 0:
            continue
        if co.complete or (co.finish_at and co.finish_at <= now_ts):
            continue
        # Only collection-wide Instant Sell bids guarantee exit for any NFT in the collection
        if (
            getattr(co, "trait_filtered", False)
            or getattr(co, "merkle_root_hex", None)
            or getattr(co, "whitelist_url", None)
            or getattr(co, "attributes", ())
        ):
            continue
        p_nano = int(co.price_per_item_nano)
        bal_raw = st.get("balance")
        if bal_raw is not None:
            try:
                if int(bal_raw) < p_nano:
                    continue
            except (TypeError, ValueError):
                pass
        fee_pct = co.fee_percent if co.fee_percent is not None else Fraction(2)
        roy_pct = co.royalty_percent if co.royalty_percent is not None else Fraction(0)
        net_factor = max(Fraction(0), Fraction(1) - (fee_pct + roy_pct) / Fraction(100))
        net_nano = max(0, int(Fraction(p_nano) * net_factor) - INSTANT_SELL_ARB_GAS_NANO)
        filled = int(co.filled_count or 0)
        tot = co.total_count
        rem = (int(tot) - filled) if tot is not None else None
        if rem is not None and rem <= 0:
            continue
        fw = registry.fee_wallets.get(co.fee_wallet) if co.fee_wallet else None
        mp = (fw.marketplace if fw else None) or co.marketplace or mp_fallback
        active_bids.append({
            "marketplace": mp,
            "contract": caddr,
            "buyer": co.buyer,
            "top_bid_nano": p_nano,
            "instant_net_nano": net_nano,
            "fee_percent": f"{float(fee_pct):g}",
            "royalty_percent": f"{float(roy_pct):g}",
            "filled_count": filled,
            "total_count": int(tot) if tot is not None else None,
            "remaining_slots": rem,
            "finish_at": int(co.finish_at) if co.finish_at else None,
        })

    if not active_bids:
        if cache is not None:
            cache[cache_key] = None
        return None

    if min_finish_ts is not None or perpetual_only:
        covering = [
            b for b in active_bids
            if (b["finish_at"] is None)
            or (not perpetual_only and min_finish_ts is not None and b["finish_at"] >= min_finish_ts)
        ]
        pool = covering if covering else active_bids
    else:
        covering = None
        pool = active_bids
    pool.sort(
        key=lambda x: (
            -x["instant_net_nano"],
            -x["top_bid_nano"],
            0 if x["finish_at"] is None else 1,
            -(x["finish_at"] or 0),
            x["contract"],
        )
    )
    best = dict(pool[0])
    best["active_bids_count"] = len(active_bids)
    if covering is not None:
        best["covering_bids_count"] = len(covering)
    if len(pool) >= 2:
        best["second_bid_nano"] = pool[1]["top_bid_nano"]
    if cache is not None:
        cache[cache_key] = best
    return best
TRAIT_SALES_CACHE_TTL_S = 6 * 3600.0


def _pick_driver_for_30d(guide: dict) -> tuple[str, str, int] | None:
    """Select the primary real valuation driver (>= 1.3x collection floor) for 30-day sales verification.

    Prioritizes real pricing drivers (`model`, `pattern`, and proven rare `backdrop` like Black/Onyx Black)
    so a thin 2-peer `symbol` wall or ordinary non-rare backdrop never steals the 30-day check from the model!
    Falls back to ordinary `backdrop`/`symbol` only when none of the primary drivers is >= 1.3x.
    """
    cf = guide.get("collection_floor") or {}
    coll_min = cf.get("min_nano")
    if not coll_min or coll_min <= 0:
        return None
    primary: list[tuple[int, str, str]] = []
    fallback: list[tuple[int, str, str]] = []

    mf = guide.get("model_floor")
    if mf and mf.get("min_nano") and mf.get("model") and int(mf["min_nano"]) * 10 >= int(coll_min) * 13:
        primary.append((int(mf["min_nano"]), "model", str(mf["model"])))

    pf = guide.get("pattern_floor")
    if (
        pf
        and pf.get("pattern")
        and pf.get("min_nano")
        and int(pf.get("on_sale_priced") or 0) >= 3
        and int(pf["min_nano"]) * 10 >= int(coll_min) * 13
    ):
        primary.append((int(pf["min_nano"]), "pattern", str(pf["pattern"])))

    bf = guide.get("backdrop_floor")
    if bf and bf.get("min_nano") and bf.get("backdrop") and int(bf["min_nano"]) * 10 >= int(coll_min) * 13:
        bval = str(bf["backdrop"])
        (primary if bval.strip().lower() in RARE_PREMIUM_BACKDROPS else fallback).append((int(bf["min_nano"]), "backdrop", bval))

    sf = guide.get("symbol_floor")
    if sf and sf.get("min_nano") and sf.get("symbol") and int(sf["min_nano"]) * 10 >= int(coll_min) * 13:
        fallback.append((int(sf["min_nano"]), "symbol", str(sf["symbol"])))

    pool = primary or fallback
    if not pool:
        return None
    pool.sort(key=lambda item: item[0], reverse=True)
    min_nano, kind, value = pool[0]
    return kind, value, min_nano


def _trait_sales_30d(
    client: ToncenterClient,
    store: GiftStore,
    registry: Registry,
    collection_addr: str,
    kind: str,
    value: str,
    *,
    now_ts: int,
    cache: dict[tuple[str, str, str], dict | None] | None = None,
    sample_limit: int = TRAIT_SALES_SAMPLE,
    min_updated_at: float | None = None,
    require_recent_sales: bool = False,
) -> dict | None:
    """Measure real confirmed on-chain purchases of ONE specific trait/pattern over the last 30 days (ADR-0092).

    Uses local `GiftStore.trait_sample_addresses` (<= 90 evenly stratified NFTs) + batched `/nft/transfers`
    (<= 5 calls) + batched `/accountStates` on sale/auction exit contracts, with a 6h SQLite cache.
    Returns None cleanly if Toncenter does not return `nft_transfers` (e.g. offline/mock clients).
    """
    coll = collection_addr.lower()
    ckey = (coll, kind, value)
    if cache is not None and ckey in cache:
        cand = cache[ckey]
        if cand is None or (
            (min_updated_at is None or float(cand.get("updated_at") or now_ts) > min_updated_at)
            and (not require_recent_sales or isinstance(cand.get("recent_sales"), list))
        ):
            return cand

    try:
        cached = store.get_trait_sales_30d(coll, kind, value, max_age_s=TRAIT_SALES_CACHE_TTL_S, now=(lambda: float(now_ts)))
    except Exception:
        cached = None
    if cached is not None:
        fresh_enough = min_updated_at is None or float(cached.get("updated_at") or 0.0) > min_updated_at
        has_recent = (not require_recent_sales) or isinstance(cached.get("recent_sales"), list)
        if fresh_enough and has_recent:
            if cache is not None:
                cache[ckey] = cached
            return cached

    addrs, total = store.trait_sample_addresses(coll, kind=kind, value=value, limit=sample_limit)
    if not addrs:
        if cache is not None:
            cache[ckey] = None
        return None

    since = max(0, int(now_ts) - TRAIT_SALES_WINDOW_DAYS * 86400)
    addr_set = set(addrs)
    valid_trs: list[dict] = []
    seen_trs: set[tuple] = set()
    got_transfer_schema = False
    partial = False
    for start in range(0, len(addrs), TRAIT_SALES_CHUNK):
        chunk = addrs[start:start + TRAIT_SALES_CHUNK]
        for page_idx in range(3):  # up to 300 transfers per chunk (avoids silent 100-row truncation on busy traits)
            params: list[tuple[str, object]] = [("item_address", raw_upper(a)) for a in chunk]
            params.append(("start_utime", since))
            params.append(("sort", "desc"))
            params.append(("limit", 100))
            if page_idx > 0:
                params.append(("offset", page_idx * 100))
            try:
                ans = client.get("/nft/transfers", params)
            except Exception:
                if page_idx == 0:
                    if cache is not None:
                        cache[ckey] = None
                    return None
                partial = True
                break
            if not isinstance(ans, dict) or "nft_transfers" not in ans:
                if page_idx > 0:
                    partial = True
                break
            got_transfer_schema = True
            page_trs = ans.get("nft_transfers") or []
            for tr in page_trs:
                if tr.get("transaction_aborted"):
                    continue
                it = tc.raw(tr.get("nft_address"))
                if not it or it not in addr_set:
                    continue
                dedup_k = (
                    tr.get("transaction_hash") or tr.get("transaction_lt") or int(tr.get("transaction_now") or 0),
                    it,
                    tc.raw(tr.get("old_owner")),
                    tc.raw(tr.get("new_owner")),
                )
                if dedup_k in seen_trs:
                    continue
                seen_trs.add(dedup_k)
                valid_trs.append(tr)
            if len(page_trs) < 100:
                break

    if not got_transfer_schema:
        if cache is not None:
            cache[ckey] = None
        return None

    gateways = set(registry.gift_gateways)
    old_owners = list({
        raw_upper(oo)
        for tr in valid_trs
        if (oo := tc.raw(tr.get("old_owner"))) and oo not in gateways
    })
    code_map: dict[str, str | None] = {}
    for start in range(0, len(old_owners), 100):
        chunk = old_owners[start:start + 100]
        try:
            st = client.get("/accountStates", [("address", a) for a in chunk] + [("include_boc", "false")])
        except Exception:
            partial = True
            break
        for acc in (st.get("accounts") or []) if isinstance(st, dict) else []:
            a_norm = tc.raw(acc.get("address"))
            if a_norm:
                code_map[a_norm] = acc.get("code_hash")

    sale_exits: list[tuple[int, str, str, str, str]] = []  # (utime, oo, no, ctype, version)
    for tr in valid_trs:
        oo = tc.raw(tr.get("old_owner"))
        no = tc.raw(tr.get("new_owner"))
        ut = int(tr.get("transaction_now") or 0)
        if not oo or not no:
            continue
        oc = registry.contract_codes.get(code_map.get(oo))
        if not oc:
            continue
        if oc.type == "fixprice_sale" and oc.version in sale_data.VERSIONS:
            sale_exits.append((ut, oo, no, "fixprice_sale", oc.version))
        elif oc.type == "auction" and oc.version in auction_data.VERSIONS:
            sale_exits.append((ut, oo, no, "auction", oc.version))
        elif oc.type == "collection_offer":
            sale_exits.append((ut, oo, no, "collection_offer", oc.version or "v1"))

    boc_map: dict[str, str | None] = {}
    uniq_exits = list({raw_upper(x[1]) for x in sale_exits})
    for start in range(0, len(uniq_exits), 100):
        chunk = uniq_exits[start:start + 100]
        try:
            st = client.get("/accountStates", [("address", a) for a in chunk] + [("include_boc", "true")])
        except Exception:
            partial = True
            break
        for acc in (st.get("accounts") or []) if isinstance(st, dict) else []:
            a_norm = tc.raw(acc.get("address"))
            if a_norm:
                boc_map[a_norm] = acc.get("data_boc")

    def _is_trusted_mp(fee_wallet: str | None, mp_addr: str | None, actor: str | None) -> bool:
        if mp_addr and actor and mp_addr == actor:
            return False
        if mp_addr:
            fac = registry.factories.get(mp_addr)
            mp_fw = registry.fee_wallets.get(mp_addr)
            if not ((fac and fac.confirmed) or (mp_fw and mp_fw.confirmed)):
                return False
            return True
        fw = registry.fee_wallets.get(fee_wallet) if fee_wallet else None
        return bool(fw and fw.confirmed)

    sale_prices_nano: list[int] = []
    sale_events: list[tuple[int, int]] = []
    last_sale_ts: int | None = None
    for ut, oo, no, ctype, ver in sale_exits:
        boc = boc_map.get(oo)
        if not boc:
            continue
        if ctype == "fixprice_sale":
            sd = sale_data.details(boc, ver)
            if (
                sd is None
                or not sd.owner
                or no == sd.owner
                or sd.jettons
                or sd.nano < 10**9
                or sale_data.is_untrusted_marketplace(sd, ver, registry) is not None
            ):
                continue
            price_i = int(sd.nano)
            sale_prices_nano.append(price_i)
            if ut:
                sale_events.append((int(ut), price_i))
                if last_sale_ts is None or ut > last_sale_ts:
                    last_sale_ts = ut
        elif ctype == "auction":
            ad = auction_data.details(boc, ver)
            if (
                ad is None
                or ad.is_jetton_mode
                or ad.is_broken_state
                or not ad.owner
                or no == ad.owner
                or not ad.last_bid_nano
                or ad.last_bid_nano < 10**9
                or not _is_trusted_mp(ad.fee_wallet, ad.marketplace, ad.owner)
            ):
                continue
            price_i = int(ad.last_bid_nano)
            sale_prices_nano.append(price_i)
            if ut:
                sale_events.append((int(ut), price_i))
                if last_sale_ts is None or ut > last_sale_ts:
                    last_sale_ts = ut
        elif ctype == "collection_offer":
            co = (
                marketapp_data.collection_offer_details(boc)
                if ver == "marketapp_v1"
                else getgems_swap_data.collection_offer_details(boc, ver)
            )
            if (
                co is None
                or not co.buyer
                or no != co.buyer
                or (co.collection or "").lower() != coll
                or co.price_per_item_nano < 10**9
                or not _is_trusted_mp(co.fee_wallet, co.marketplace, co.buyer)
            ):
                continue
            price_i = int(co.price_per_item_nano)
            sale_prices_nano.append(price_i)
            if ut:
                sale_events.append((int(ut), price_i))
                if last_sale_ts is None or ut > last_sale_ts:
                    last_sale_ts = ut

    sale_events.sort(key=lambda pair: (-pair[0], -pair[1]))
    recent_sales = [[u, p] for u, p in sale_events[:50]]
    res: dict = {
        "trait": kind,
        "value": value,
        "window_days": TRAIT_SALES_WINDOW_DAYS,
        "total": total,
        "checked": len(addrs),
        "sampled": len(addrs) < total,
        "transfers_30d": len(valid_trs),
        "sales_count": len(sale_prices_nano),
        "min_nano": None,
        "median_nano": None,
        "p75_nano": None,
        "max_nano": None,
        "last_sale_ts": last_sale_ts,
        "recent_sales": recent_sales,
        "updated_at": float(now_ts),
        "cached": False,
    }
    if sale_prices_nano:
        sp_sorted = sorted(sale_prices_nano)
        mid = len(sp_sorted) // 2
        med_nano = sp_sorted[mid] if len(sp_sorted) % 2 else (sp_sorted[mid - 1] + sp_sorted[mid]) // 2
        res["min_nano"] = sp_sorted[0]
        res["median_nano"] = med_nano
        if len(sp_sorted) >= 4:
            res["p75_nano"] = sp_sorted[int((len(sp_sorted) - 1) * 0.75)]
        res["max_nano"] = sp_sorted[-1]

    if not partial:
        try:
            store.save_trait_sales_30d(coll, kind, value, res, now=(lambda: float(now_ts)))
        except Exception:
            pass
    if cache is not None and not partial:
        cache[ckey] = res
    return res


def _collection_liquidity(
    client: ToncenterClient,
    registry: Registry,
    collection_addr: str,
    cache: dict[str, dict | None] | None = None,
    store: GiftStore | None = None,
) -> dict | None:
    """Measure live collection purchase velocity, buy/list dynamics, and real recent sale prices
    from the latest 100 NFT transfers.

    Uses 1 `/nft/transfers` + batched `/accountStates` on unique transfer endpoints to separate
    confirmed fixed-price purchases (`new_owner != seller`) from listing cancellations and new listings,
    and reads actual GRAM sale prices directly from the decoded sale contracts (zero extra API calls).
    When `store` is provided, also matches sold NFTs against local traits and persists cached metrics
    to `collection_liquidity` for local scanner ranking.
    """
    coll = collection_addr.lower()
    if cache is not None and coll in cache:
        return cache[coll]
    try:
        ans = client.get("/nft/transfers", [("collection_address", raw_upper(coll)), ("limit", LIQUIDITY_TRANSFER_SAMPLE)])
    except Exception:
        if cache is not None:
            cache[coll] = None
        return None
    raw_trs = ans.get("nft_transfers") or []
    valid = [t for t in raw_trs if not t.get("transaction_aborted")]
    ts_list = [int(t["transaction_now"]) for t in valid if t.get("transaction_now")]
    if len(ts_list) < 2:
        if cache is not None:
            cache[coll] = None
        return None

    span_hours = max(1.0, (max(ts_list) - min(ts_list)) / 3600.0)
    span_days = span_hours / 24.0
    gateways = set(registry.gift_gateways)

    owners = list({
        raw_upper(a)
        for t in valid
        for a in (tc.raw(t.get("old_owner")), tc.raw(t.get("new_owner")))
        if a and a not in gateways
    })
    code_map: dict[str, str | None] = {}
    for start in range(0, len(owners), 100):
        chunk = owners[start:start + 100]
        try:
            st = client.get("/accountStates", [("address", a) for a in chunk] + [("include_boc", "false")])
        except Exception:
            break
        for acc in st.get("accounts") or []:
            a_norm = tc.raw(acc.get("address"))
            if a_norm:
                code_map[a_norm] = acc.get("code_hash")

    sale_exits: list[tuple[str, str, str]] = []
    new_listings = 0
    for t in valid:
        oo = tc.raw(t.get("old_owner"))
        no = tc.raw(t.get("new_owner"))
        oc = registry.contract_codes.get(code_map.get(oo)) if oo else None
        nc = registry.contract_codes.get(code_map.get(no)) if no else None
        if nc and nc.type in ("fixprice_sale", "auction"):
            new_listings += 1
        if oo and no and oc and oc.type == "fixprice_sale" and oc.version in sale_data.VERSIONS:
            sale_exits.append((oo, no, oc.version))

    boc_map: dict[str, str | None] = {}
    uniq_sales = list({oo for oo, _, _ in sale_exits})
    for start in range(0, len(uniq_sales), 100):
        chunk = uniq_sales[start:start + 100]
        try:
            st = client.get("/accountStates", [("address", raw_upper(a)) for a in chunk] + [("include_boc", "true")])
        except Exception:
            break
        for acc in st.get("accounts") or []:
            a_norm = tc.raw(acc.get("address"))
            if a_norm:
                boc_map[a_norm] = acc.get("data_boc")

    confirmed_sales = 0
    cancellations = 0
    sale_prices_nano: list[int] = []
    sold_traits: list[dict] = []
    for oo, no, ver in sale_exits:
        boc = boc_map.get(oo)
        if not boc:
            continue
        sd = sale_data.details(boc, ver)
        if sd is None or not sd.owner or sale_data.is_untrusted_marketplace(sd, ver, registry) is not None:
            continue
        if no != sd.owner:
            confirmed_sales += 1
            if sd.nano >= 10**9 and not sd.jettons:
                sale_prices_nano.append(int(sd.nano))
                if store is not None and sd.nft:
                    g = store.get(sd.nft)
                    if g:
                        sold_traits.append({
                            "price_nano": int(sd.nano),
                            "model": g.get("model"),
                            "backdrop": g.get("backdrop"),
                            "symbol": g.get("symbol"),
                        })
        else:
            cancellations += 1

    spd = round(confirmed_sales / span_days, 1)
    tpd = round(len(valid) / span_days, 1)
    tier = "low" if (spd < 2.0 and tpd < 25.0) else ("medium" if (spd < 8.0 or tpd < 100.0) else "high")
    liq: dict = {
        "liquidity_tier": tier,
        "sample_transfers": len(valid),
        "span_hours": round(span_hours, 1),
        "transfers_per_day": tpd,
        "new_listings": new_listings,
        "confirmed_sales": confirmed_sales,
        "cancellations": cancellations,
        "sales_per_day": spd,
        "buy_to_list_ratio": round(confirmed_sales / new_listings, 2) if new_listings > 0 else None,
    }
    if sale_prices_nano:
        sp_sorted = sorted(sale_prices_nano)
        mid = len(sp_sorted) // 2
        med_nano = sp_sorted[mid] if len(sp_sorted) % 2 else (sp_sorted[mid - 1] + sp_sorted[mid]) // 2
        liq["recent_sales_count"] = len(sp_sorted)
        liq["recent_sale_min_nano"] = sp_sorted[0]
        liq["recent_sale_median_nano"] = med_nano
        liq["recent_sale_max_nano"] = sp_sorted[-1]
    if sold_traits:
        liq["sold_traits"] = sold_traits
    if store is not None:
        try:
            store.save_collection_liquidity(coll, liq)
        except Exception:
            pass
    if cache is not None:
        cache[coll] = liq
    return liq


def _collection_floor_slice(
    client: ToncenterClient,
    store: GiftStore,
    registry: Registry,
    collection_addr: str,
    exclude_nft: str,
    errors: list[str],
    cache: dict[str, list[tuple[str, int]]] | None = None,
) -> dict | None:
    """Fast baseline floor slice of a gift collection (up to 100 items, 2 Toncenter calls, cached)."""
    coll = collection_addr.lower()
    excl = exclude_nft.lower()
    if cache is not None and coll in cache:
        entries, checked, coll_total = cache[coll]
    else:
        try:
            data = client.get("/nft/items", [("collection_address", coll), ("limit", COLLECTION_FLOOR_SLICE)])
        except ToncenterError as exc:
            errors.append(f"срез флора коллекции: {exc}")
            return None
        raw_items = data.get("nft_items") or []
        gateways = registry.gift_gateways
        on_sale_items = []
        for item in raw_items:
            addr = tc.raw(item.get("address"))
            if not addr:
                continue
            owner = tc.raw(item.get("owner_address"))
            real_owner = tc.raw(item.get("real_owner"))
            if (real_owner or owner) in gateways:
                continue
            on_sale = bool(item.get("on_sale"))
            sale_c = tc.raw(item.get("sale_contract_address"))
            if on_sale and sale_c:
                on_sale_items.append({
                    "address": addr,
                    "on_sale": True,
                    "sale_contract": sale_c,
                    "owner": owner,
                    "real_owner": real_owner,
                })
        prices, errs = sale_prices(client, on_sale_items, registry)
        errors.extend(errs)
        entries = [(a.lower(), p.nano) for a, p in prices.items() if not p.complete and p.nano > 0]
        checked = len(raw_items)
        coll_total = len(store.find([coll], {}))
        if cache is not None:
            cache[coll] = (entries, checked, coll_total)

    peer_prices = [nano for a, nano in entries if a != excl]
    if not checked:
        return None
    return {
        "checked": checked,
        "total": max(coll_total, checked),
        "sampled": coll_total > checked,
        "on_sale_priced": len(peer_prices),
        "min_nano": min(peer_prices) if peer_prices else None,
    }


def _gift_floor_sample(
    client: ToncenterClient,
    store: GiftStore,
    registry: Registry,
    nft_address: str,
    collection_addr: str,
    sample_limit: int,
    errors: list[str],
    *,
    collection_floor_cache: dict | None = None,
) -> dict | None:
    """Level B price guide for a Telegram gift: OTHER comparable gifts (excluding self!).

    Never includes `nft_address` in its own floor (prevents circular self-valuation).
    When `(model + backdrop)` has few/zero peers, also reports model-level floor;
    when `collection_floor_cache` is passed, also includes a cached collection baseline slice."""
    gift = store.get(nft_address)
    if not gift:
        return None
    nft_norm = nft_address.lower()
    coll, model, backdrop = gift["collection"], gift["model"], gift["backdrop"]
    symbol, number = gift.get("symbol"), gift.get("number")
    wanted = {k: v for k, v in (("model", model), ("backdrop", backdrop)) if v}
    if not wanted:
        return None

    if client is not None:
        store.ensure_fresh_listings(client, collection_addr.lower(), registry)
    indexed = _gift_floor_from_index(
        store, registry, nft_address, collection_addr, model, backdrop,
        symbol=symbol, number=number,
    )
    if indexed is not None:
        return indexed

    def _peers(traits_filter: dict[str, str]) -> list[dict]:
        return [g for g in store.find([coll], traits_filter) if g["address"].lower() != nft_norm]

    def _sample(fits: list[dict]) -> tuple[list[dict], list[int], int, bool]:
        if not fits:
            return [], [], 0, False
        total = len(fits)
        sampled = total > sample_limit
        chosen = fits[:sample_limit]
        states, errs = fresh_states(client, [g["address"] for g in chosen])
        errors.extend(errs)
        gateways = registry.gift_gateways
        gifts = [
            {**g, **states[g["address"]]}
            for g in chosen
            if g["address"] in states and (states[g["address"]].get("real_owner") or states[g["address"]].get("owner")) not in gateways
        ]
        prices, errs = sale_prices(client, gifts, registry)
        errors.extend(errs)
        gram_prices = [p.nano for a, p in prices.items() if a.lower() != nft_norm and not p.complete and p.nano > 0]
        return chosen, gram_prices, total, sampled

    combo_fits = _peers(wanted)
    chosen, gram_prices, total, sampled = _sample(combo_fits)
    combo_peers_info: dict | None = None
    model_floor_info: dict | None = None

    if model and len(wanted) > 1:
        model_fits = _peers({"model": model})
        need_model = (not chosen or not gram_prices) or (total < 10 and len(model_fits) > total)
        if need_model and len(model_fits) > total:
            m_chosen, m_prices, m_total, m_sampled = _sample(model_fits)
            if not gram_prices and m_chosen and (m_prices or not chosen):
                combo_peers_info = {
                    "traits": dict(wanted),
                    "checked": len(chosen),
                    "total": total,
                    "on_sale_priced": len(gram_prices),
                }
                wanted = {"model": model}
                chosen, gram_prices, total, sampled = m_chosen, m_prices, m_total, m_sampled
            elif m_chosen:
                model_floor_info = {
                    "model": model,
                    "checked": len(m_chosen),
                    "total": m_total,
                    "sampled": m_sampled,
                    "on_sale_priced": len(m_prices),
                    "min_nano": min(m_prices) if m_prices else None,
                }

    coll_floor = None
    if collection_floor_cache is not None:
        coll_floor = _collection_floor_slice(
            client, store, registry, collection_addr, nft_norm, errors, cache=collection_floor_cache,
        )

    if not chosen and not coll_floor:
        return None
    entry = registry.collection(collection_addr)
    out = {
        "nft": nft_address,
        "collection": entry.name if entry else collection_addr,
        "traits": wanted,
        "checked": len(chosen),
        "total": total,
        "sampled": sampled,
        "on_sale_priced": len(gram_prices),
        "min_nano": min(gram_prices) if gram_prices else None,
        "excludes_self": True,
        "as_of": store.synced_at(coll),
    }
    if combo_peers_info is not None:
        out["combo_peers"] = combo_peers_info
    if model_floor_info is not None:
        out["model_floor"] = model_floor_info
    if coll_floor is not None:
        out["collection_floor"] = coll_floor
    return out


def collect(
    client: ToncenterClient,
    offer: dict,
    registry: Registry,
    *,
    max_deep_nfts: int = MAX_DEEP_NFTS,
    max_deep_jettons: int = MAX_DEEP_JETTONS,
    gift_floor_sample: int = GIFT_FLOOR_SAMPLE,
    include_gift_floors: bool = True,
    store: GiftStore | None = None,
    exchange: httpx.Client | None = None,
    cache_root: Path | None = None,
    now: int | None = None,
    wallets_fn: Callable = get_wallets,
    nft_fn: Callable = get_nft_history,
    jetton_fn: Callable = get_jetton,
) -> dict:
    """Fetch every piece of on-chain data needed to analyze `offer`."""
    errors: list[str] = []
    ts = now or int(time.time())

    # 1. Wallets + links between the two sides
    side_wallets = [w for w in (offer["sides"]["side1"]["wallet"], offer["sides"]["side2"]["wallet"]) if w]
    wallets = wallets_fn(side_wallets, response_format="detailed", client=client) if side_wallets else {
        "wallets": [], "links": [], "paid_cycles": [], "round_trips": {}, "errors": [],
    }
    errors += list(wallets.get("errors") or [])

    # 2. Batch check 100% of NFTs in the offer (+ TEP-85 SBT check; + NFT BOC on external sales/auctions for exit=214 check)
    all_nfts = _prioritized_nfts(offer)
    nft_batch = _batch_nft_items(client, all_nfts, errors) if all_nfts else {}
    sbt_flags = _batch_sbt_flags(client, all_nfts, errors) if all_nfts else {}
    offer_contract_addr = (offer.get("contract") or {}).get("address")
    external_nfts = [a for a in all_nfts if a != offer_contract_addr] if offer_contract_addr else []
    nft_account_states = (
        _batch_nft_account_states(client, external_nfts, errors)
        if (external_nfts and offer.get("kind") in ("sale", "auction"))
        else {}
    )

    # 3. Deep history for up to `max_deep_nfts` NFTs
    deep_nfts: dict[str, dict] = {}
    for addr in all_nfts[:max_deep_nfts]:
        deep_nfts[addr] = nft_fn(addr, response_format="detailed", client=client)

    # 4. Jetton checks for up to `max_deep_jettons` unique minters + side jetton balances
    all_jettons = _unique_jettons(offer)
    jettons: dict[str, dict] = {}
    for minter in all_jettons[:max_deep_jettons]:
        jettons[minter] = jetton_fn(
            minter, response_format="detailed", client=client, exchange=exchange, cache_root=cache_root, now=ts
        )
    jetton_balances = _fetch_jetton_balances(client, offer, errors) if all_jettons else {}

    # 5. Deal contract state (when already deployed)
    contract_state = None
    if offer.get("contract"):
        contract_state = _contract_state(client, offer["contract"]["address"], errors)

    # 6. Level B gift price guides (optional, uses local GiftStore + Toncenter sample)
    gift_floors: dict[str, dict] = {}
    if include_gift_floors and all_nfts:
        own_store = store is None
        active_store = store
        if active_store is None:
            try:
                active_store = GiftStore()
            except Exception as exc:
                errors.append(f"локальный индекс подарков: {type(exc).__name__}: {exc}")
                active_store = None
        try:
            if active_store is not None:
                count = 0
                coll_floor_cache: dict = {}
                coll_liq_cache: dict = {}
                trait_sales_cache: dict = {}
                instant_floor_cache: dict = {}
                is_auction_offer = offer.get("kind") == "auction"
                auc_end_ts = (
                    _extract_auction_end_ts(offer, contract_state, registry, now_ts=ts)
                    if is_auction_offer
                    else None
                )
                for addr in all_nfts:
                    if count >= MAX_GIFT_FLOORS:
                        break
                    snap = nft_batch.get(addr) or {}
                    coll_addr = snap.get("collection_address")
                    entry = registry.collection(coll_addr)
                    if entry and entry.gift and active_store.synced_at(coll_addr) is not None:
                        guide = _gift_floor_sample(
                            client, active_store, registry, addr, coll_addr, gift_floor_sample, errors,
                            collection_floor_cache=coll_floor_cache,
                        )
                        if guide:
                            liq = _collection_liquidity(client, registry, coll_addr, cache=coll_liq_cache, store=active_store)
                            if liq:
                                guide["collection_liquidity"] = liq
                            drv = _pick_driver_for_30d(guide)
                            if drv is not None:
                                d_kind, d_val, _ = drv
                                ts30 = _trait_sales_30d(
                                    client, active_store, registry, coll_addr, d_kind, d_val,
                                    now_ts=ts, cache=trait_sales_cache,
                                )
                                if ts30 is not None:
                                    guide["driver_sales_30d"] = ts30
                            if is_auction_offer:
                                isf = _collection_instant_sell_floor(
                                    client,
                                    registry,
                                    coll_addr,
                                    now_ts=ts,
                                    min_finish_ts=(auc_end_ts + INSTANT_SELL_AUCTION_BUFFER_S) if auc_end_ts is not None else None,
                                    perpetual_only=(auc_end_ts is None),
                                    cache=instant_floor_cache,
                                )
                                if isf is not None:
                                    guide["instant_sell_floor"] = isf
                            gift_floors[addr] = guide
                            count += 1
        finally:
            if own_store and active_store is not None:
                active_store.close()

    return {
        "fetched_at": ts,
        "offer": offer,
        "wallets": wallets,
        "nft_order": all_nfts,
        "nft_batch": nft_batch,
        "sbt_flags": sbt_flags,
        "nft_account_states": nft_account_states,
        "deep_nfts": deep_nfts,
        "jetton_order": all_jettons,
        "jettons": jettons,
        "jetton_balances": jetton_balances,
        "contract_state": contract_state,
        "gift_floors": gift_floors,
        "limits": {
            "max_deep_nfts": max_deep_nfts,
            "max_deep_jettons": max_deep_jettons,
            "gift_floor_sample": gift_floor_sample,
        },
        "errors": errors,
    }
