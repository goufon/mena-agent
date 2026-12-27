"""Network side of gift search (spec 05, ADR-0079).

- all_gifts: every gift of a collection, 1000 per request — for the trait store;
- recent_gifts: the gifts with the newest transactions, until the known ones — the quick update;
- fresh_states: owner and listing of the gifts that fit, 50 per request — never stored;
- sale_prices: the price in fixed-price sale contracts, 100 per request.
"""

from __future__ import annotations

from collections import Counter
from typing import Callable
import time

from mena_agent.chain import auction_data, fragment_data, sale_data
from mena_agent.chain import toncenter as tc
from mena_agent.chain.bundle_fetch import batched, raw_upper
from mena_agent.registry import Registry
from mena_agent.ton.toncenter import ToncenterClient, ToncenterError

PAGE = 1000
MAX_PAGES = 150  # safety valve: 150 000 gifts; the largest gift collection has ~71 000 (2026-11-17)
SMALLER_PAGES = (250, 50)  # deep in a big collection Toncenter fails pages of 1000 (Lol Pops, 2026-11-17)
CHANGE_PRICE_OPCODES: tuple[str, ...] = (
    "0x6c6c2080",  # Getgems fixprice_sale v3r3 change_price
    "0xfd135f7b",  # Getgems fixprice_sale v4r1 op::fix_price_v4_change_price
)


def _page(
    client: ToncenterClient, collection: str, offset: int, newest_first: bool, *, page_size: int = PAGE,
) -> tuple[list[dict], list, int]:
    """One page: (gifts, their lts, the page size asked). A page that fails is asked again in smaller pieces;
    if even those fail, ToncenterError goes up."""
    extra = [("sort_by_last_transaction_lt", "true")] if newest_first else []
    sizes = (page_size, *(s for s in SMALLER_PAGES if s < page_size)) if page_size < PAGE else (PAGE, *SMALLER_PAGES)
    for limit in sizes:
        try:
            answer = client.get("/nft/items", [("collection_address", collection), ("limit", limit),
                                               ("offset", offset), *extra])
            break
        except ToncenterError:
            if limit == sizes[-1]:
                raise
    items = answer.get("nft_items") or []
    metadata = answer.get("metadata") or {}
    return [tc.gift_item(item, metadata) for item in items], [tc.item_lt(item) for item in items], limit


def all_gifts(client: ToncenterClient, collection: str) -> tuple[list[dict], bool, int | None]:
    """Every gift of the collection; (gifts, complete, the newest transaction lt seen)."""
    gifts: list[dict] = []
    top = None
    while len(gifts) < MAX_PAGES * PAGE:
        page, lts, limit = _page(client, collection, len(gifts), newest_first=False)
        gifts += page
        top = max([lt for lt in lts if lt is not None] + ([top] if top is not None else []), default=None)
        if len(page) < limit:
            return gifts, True, top
    return gifts, False, top


def recent_gifts(client: ToncenterClient, collection: str, since_lt: int | None,
                 known: Callable[[str], bool]) -> tuple[list[dict], bool, int | None]:
    """The gifts with the newest transactions: (gifts, complete, the newest lt seen). A new gift's first
    transaction is newer than anything seen at the last update, so it is near the top; deep pages, which
    Toncenter fails in big collections (Lol Pops, 2026-11-20), are not needed.

    A page is old when it reaches lts not newer than `since_lt`; without one (a store loaded before lts were
    kept), when nothing on it is new. After the first old page one more is read: Toncenter warns that this
    order can shift while paging, if a gift moves meanwhile."""
    gifts: list[dict] = []
    top, offset, margin = None, 0, None
    while offset < MAX_PAGES * PAGE:
        page, lts, limit = _page(client, collection, offset, newest_first=True)
        gifts += page
        offset += len(page)
        seen = [lt for lt in lts if lt is not None]
        top = max(seen + ([top] if top is not None else []), default=None)
        if len(page) < limit:
            return gifts, True, top
        if margin is not None:
            return gifts, True, top
        old = (min(seen) <= since_lt) if since_lt is not None and seen else not any(not known(g["address"]) for g in page)
        if old:
            margin = True
    return gifts, False, top


def recent_listing_changes(
    client: ToncenterClient,
    collection: str,
    since_lt: int | None,
    *,
    first_page: int = 100,
    max_pages: int = 10,
) -> tuple[list[dict], bool, int | None]:
    """Fast incremental fetch of ONLY the gifts whose `last_transaction_lt > since_lt`.

    Starts with a small page (`first_page=100`) so a hot refresh (e.g. every 1–5 minutes)
    finishes in 1 HTTP call and returns only the handful of actually changed gifts instead
    of re-checking prices for 2000 unchanged gifts. If page 1 is all new, ramps up to `PAGE`
    (1000) up to `max_pages` pages (plus 1 margin page when paginating past page 1)."""
    changed: list[dict] = []
    seen_addrs: set[str] = set()
    top: int | None = None
    offset = 0
    margin = False
    for page_idx in range(max_pages):
        req_size = first_page if page_idx == 0 else PAGE
        page, lts, limit = _page(client, collection, offset, newest_first=True, page_size=req_size)
        offset += len(page)
        page_lts = [lt for lt in lts if lt is not None]
        top = max(page_lts + ([top] if top is not None else []), default=None)
        for g, lt in zip(page, lts):
            addr = g.get("address")
            if not addr or addr in seen_addrs:
                continue
            if since_lt is None or lt is None or lt > since_lt:
                seen_addrs.add(addr)
                changed.append(g)
        if len(page) < limit:
            return changed, True, top
        reached_old = since_lt is not None and bool(page_lts) and min(page_lts) <= since_lt
        if reached_old:
            # Single-page hot hit: no paging shift possible, stop immediately!
            if page_idx == 0 or margin:
                return changed, True, top
            margin = True
        elif margin:
            return changed, True, top
    return changed, False, top


def sale_prices(
    client: ToncenterClient,
    gifts: list[dict],
    registry: Registry,
    *,
    now_ts: int | None = None,
    out_fetched: set[str] | None = None,
) -> tuple[dict, list[str]]:
    """Gift address -> SalePrice for active on-sale gifts:
    - Getgems/Marketapp fixed-price sales (`fixprice_sale` v3r3/v4r1) on `sale_contract`,
    - Getgems/Marketapp auctions (`auction` v4r1) on `sale_contract`,
    - Fragment (`telemint` gifts/usernames) Buy Now & auctions directly inside the NFT contract (`sale_contract=None`).
    One request per 100 contracts. Any unknown contract: no entry — never guessed."""
    target_of = {
        (g["sale_contract"] or g["address"]): g["address"]
        for g in gifts
        if g.get("on_sale") and (g.get("sale_contract") or g.get("address"))
    }
    if not target_of:
        return {}, []
    bundle: dict = {"errors": []}
    states, _ = batched(client, "/accountStates", "accounts", [raw_upper(c) for c in target_of], bundle,
                        extra=[("include_boc", "true")])
    now = now_ts if now_ts is not None else int(time.time())
    prices = {}
    for contract, gift_address in target_of.items():
        key_up = raw_upper(contract)
        if key_up not in states:
            continue
        if out_fetched is not None:
            out_fetched.add(gift_address)
        state = states[key_up] or {}
        code = registry.contract_codes.get(state.get("code_hash"))
        boc = state.get("data_boc")
        if code is None or not boc:
            continue
        if code.type == "fixprice_sale":
            sd = sale_data.details(boc, code.version)
            if (
                sd is not None
                and sale_data.has_invalid_workchain(sd) is None
                and sale_data.is_untrusted_marketplace(sd, code.version, registry) is None
            ):
                prices[gift_address] = sale_data.SalePrice(
                    sd.nano, sd.complete, sd.jettons, auction_end_ts=None, listing_kind="fixed_sale",
                )
        elif code.type == "telemint":
            td = fragment_data.details(boc)
            if td is None or not td.has_auction:
                continue
            if any(sale_data.invalid_workchain(a) is not None for a in (td.beneficiary, td.royalty_address, td.owner)):
                continue
            # Fragment stores absolute unix end_time once started, or relative duration (<1e9) before first bid.
            end_ts = int(td.end_time) if (td.end_time and td.end_time > 1_000_000_000) else None
            expired = bool(end_ts and now > end_ts)
            nano = td.max_bid_nano if td.is_buy_now else (td.min_bid_nano or td.initial_min_bid_nano)
            if nano and nano > 0:
                auc_end = None if td.is_buy_now else end_ts
                lkind = "fixed_sale" if td.is_buy_now else "auction"
                prices[gift_address] = sale_data.SalePrice(
                    nano=int(nano), jettons={}, complete=expired, auction_end_ts=auc_end, listing_kind=lkind,
                )
        elif code.type == "auction":
            ad = auction_data.details(boc, code.version)
            if ad is None or ad.is_broken_state or ad.is_jetton_mode:
                continue
            if any(
                sale_data.invalid_workchain(a) is not None
                for a in (ad.fee_wallet, ad.royalty_address, ad.marketplace, ad.owner, ad.nft)
            ):
                continue
            end_ts = int(ad.end_time) if (ad.end_time and ad.end_time > 1_000_000_000) else None
            done = bool(ad.ended or ad.canceled or (end_ts and now > end_ts))
            nano = ad.last_bid_nano if ad.last_bid_nano > 0 else ad.min_bid_nano
            if nano and nano > 0:
                prices[gift_address] = sale_data.SalePrice(
                    nano=int(nano), jettons={}, complete=done, auction_end_ts=end_ts, listing_kind="auction",
                )
    return prices, [f"цены продажи: {e}" for e in bundle["errors"]]


def recent_price_change_events(
    client: ToncenterClient,
    registry: Registry,
    *,
    since_utime: int | None = None,
    pages_per_opcode: int = 2,
    page_size: int = 100,
    out_meta: dict | None = None,
) -> tuple[list[tuple[str, str, sale_data.SalePrice]], int | None, list[str]]:
    """Fetch in-place fixed-sale price changes across ALL TON sale contracts via Toncenter `/messages`.

    When a seller edits an existing Getgems v3r3 (`0x6c6c2080`) or v4r1 (`0xfd135f7b`) sale price
    without cancelling/re-listing, the NFT's `last_transaction_lt` does not change. Querying these
    two opcodes catches 100% of in-place price drops in ~3-4 HTTP calls (~1-2s).

    Returns `(events, cursor_utime, errors)` where each event is `(nft_raw, contract_raw, SalePrice)`.
    Returning a per-contract list ensures an unowned decoy contract cannot overwrite a legitimate
    contract's update for the same `sd.nft` in the same batch.
    """
    errors: list[str] = []
    contracts: list[str] = []
    seen: set[str] = set()
    use_asc = since_utime is not None and since_utime > 0
    op_max_utimes: list[int] = []
    truncated_utimes: list[int] = []
    any_opcode_errored = False

    for opcode in CHANGE_PRICE_OPCODES:
        op_max: int | None = None
        op_truncated = False
        pages = max(1, pages_per_opcode)
        for page_idx in range(pages):
            params: list[tuple[str, object]] = [
                ("opcode", opcode),
                ("direction", "in"),
                ("sort", "asc" if use_asc else "desc"),
                ("limit", page_size),
                ("offset", page_idx * page_size),
            ]
            if use_asc:
                params.append(("start_utime", int(since_utime)))
            try:
                ans = client.get("/messages", params)
            except ToncenterError as exc:
                errors.append(f"messages({opcode}): {exc}")
                any_opcode_errored = True
                break
            msgs = ans.get("messages") or []
            for m in msgs:
                ut = m.get("created_at")
                if ut is not None:
                    ut_i = int(ut)
                    if op_max is None or ut_i > op_max:
                        op_max = ut_i
                dst = tc.raw(m.get("destination"))
                if dst and dst not in seen:
                    seen.add(dst)
                    contracts.append(dst)
            if len(msgs) < page_size:
                break
            if page_idx == pages - 1:
                op_truncated = True
        if op_max is not None:
            op_max_utimes.append(op_max)
            if op_truncated:
                truncated_utimes.append(op_max)

    # Never skip past an errored opcode or past the slowest truncated opcode's high-water mark.
    if any_opcode_errored:
        newest_utime: int | None = None
    elif truncated_utimes:
        newest_utime = min(truncated_utimes)
    elif op_max_utimes:
        newest_utime = max(op_max_utimes)
    else:
        newest_utime = None

    if out_meta is not None:
        out_meta["truncated"] = bool(truncated_utimes)
        out_meta["errored"] = bool(any_opcode_errored)

    if not contracts:
        return [], newest_utime, errors

    bundle: dict = {"errors": []}
    states, states_complete = batched(
        client, "/accountStates", "accounts", [raw_upper(c) for c in contracts], bundle,
        extra=[("include_boc", "true")],
    )
    errors += [f"цены change_price: {e}" for e in bundle["errors"]]
    if not states_complete or bundle["errors"]:
        newest_utime = None
        if out_meta is not None:
            out_meta["errored"] = True

    events: list[tuple[str, str, sale_data.SalePrice]] = []
    for caddr in contracts:
        st = states.get(raw_upper(caddr)) or {}
        code = registry.contract_codes.get(st.get("code_hash"))
        boc = st.get("data_boc")
        if code is None or code.type != "fixprice_sale" or code.version not in sale_data.VERSIONS or not boc:
            continue
        sd = sale_data.details(boc, code.version)
        if sd is None or not sd.nft or sale_data.has_invalid_workchain(sd) is not None:
            continue
        # Drop self-deployed / untrusted fixprice honeypots from the listing index
        if sale_data.is_untrusted_marketplace(sd, code.version, registry) is not None:
            events.append((sd.nft, caddr, sale_data.SalePrice(sd.nano, True, sd.jettons)))
            continue
        events.append((sd.nft, caddr, sale_data.SalePrice(sd.nano, sd.complete, sd.jettons)))
    return events, newest_utime, errors


def recent_price_changes(
    client: ToncenterClient,
    registry: Registry,
    *,
    since_utime: int | None = None,
    pages_per_opcode: int = 2,
    page_size: int = 100,
) -> tuple[dict[str, tuple[str, sale_data.SalePrice]], int | None, list[str]]:
    """Backwards-compatible dict view of `recent_price_change_events` keyed by `nft_raw`."""
    events, newest_utime, errors = recent_price_change_events(
        client, registry, since_utime=since_utime, pages_per_opcode=pages_per_opcode, page_size=page_size,
    )
    out: dict[str, tuple[str, sale_data.SalePrice]] = {}
    for nft_raw, caddr, sp in events:
        prev = out.get(nft_raw)
        if prev is None or (prev[1].complete and not sp.complete):
            out[nft_raw] = (caddr, sp)
    return out, newest_utime, errors


def detect_unflagged_sales(
    client: ToncenterClient, gifts: list[dict], registry: Registry,
) -> tuple[dict[str, sale_data.SalePrice], dict[str, tuple[str, str | None]], list[str]]:
    """Find active fixed-price sales that Toncenter `/nft/items` marks `on_sale=False` (notably
    Telegram Gifts `gift_v1` 8k0Y8Bj2…, which holds 1 NFT per contract).

    Two-step batching keeps network cost tiny:
    1. Only single-gift `on_sale=False` owners (not in `gift_gateways`) are checked via
       `/accountStates?include_boc=false` (100/req) for a known `fixprice_sale` code hash.
    2. Only matched contracts are fetched with `include_boc=true` and decoded via `sale_data.details`.

    Returns `(prices, contracts, errors)` where `contracts[gift_addr] = (sale_contract, seller)`.
    """
    gateways = registry.gift_gateways
    owner_counts = Counter(g["owner"] for g in gifts if g.get("owner"))
    cand_owner_to_gift: dict[str, str] = {}
    for g in gifts:
        if g.get("on_sale"):
            continue
        owner = g.get("owner")
        if not owner or owner in gateways or owner_counts[owner] != 1:
            continue
        cand_owner_to_gift[owner] = g["address"]
    if not cand_owner_to_gift:
        return {}, {}, []

    bundle: dict = {"errors": []}
    code_states, _ = batched(
        client, "/accountStates", "accounts",
        [raw_upper(o) for o in cand_owner_to_gift], bundle,
        extra=[("include_boc", "false")],
    )
    matched: dict[str, tuple[str, str]] = {}  # contract -> (gift_addr, version)
    for owner, gift_addr in cand_owner_to_gift.items():
        st = code_states.get(raw_upper(owner)) or {}
        code = registry.contract_codes.get(st.get("code_hash"))
        if code is not None and code.type == "fixprice_sale" and code.version in sale_data.VERSIONS:
            matched[owner] = (gift_addr, code.version)
    if not matched:
        return {}, {}, [f"скрытые продажи: {e}" for e in bundle["errors"]]

    boc_states, _ = batched(
        client, "/accountStates", "accounts",
        [raw_upper(c) for c in matched], bundle,
        extra=[("include_boc", "true")],
    )
    prices: dict[str, sale_data.SalePrice] = {}
    contracts: dict[str, tuple[str, str | None]] = {}
    for contract, (gift_addr, version) in matched.items():
        boc = (boc_states.get(raw_upper(contract)) or {}).get("data_boc")
        if not boc:
            continue
        sd = sale_data.details(boc, version)
        if sd is None or sd.complete or sd.nano <= 0:
            continue
        if sale_data.has_invalid_workchain(sd) is not None:
            continue
        if sale_data.is_untrusted_marketplace(sd, version, registry) is not None:
            continue
        if sd.nft and sd.nft != gift_addr:
            continue
        prices[gift_addr] = sale_data.SalePrice(nano=sd.nano, complete=False, jettons=sd.jettons)
        contracts[gift_addr] = (contract, sd.owner)
    return prices, contracts, [f"скрытые продажи: {e}" for e in bundle["errors"]]


STATE_BATCH = 50  # addresses per /nft/items request (URL length; as the wallet collector)
STATE_FIELDS = ("owner", "real_owner", "on_sale", "sale_contract")
MAX_OWNER_ACTIVITY = 20  # bound latency when filtering unlisted holders by recent activity


def owner_last_activity(client: ToncenterClient, owners: list[str], *, limit: int = MAX_OWNER_ACTIVITY) -> tuple[dict[str, int | None], list[str]]:
    """Last finalized transaction unix timestamp per unique owner wallet (1 tx per wallet, capped at `limit`)."""
    out: dict[str, int | None] = {}
    errors: list[str] = []
    unique = list(dict.fromkeys(o for o in owners if o))[:limit]
    for owner in unique:
        try:
            ans = client.get("/transactions", [("account", raw_upper(owner)), ("sort", "desc"), ("limit", 1)])
        except ToncenterError as exc:
            errors.append(f"активность владельца: {exc}")
            continue
        txs = ans.get("transactions") or []
        out[owner] = int(txs[0]["now"]) if txs and txs[0].get("now") is not None else None
    return out, errors


def fresh_states_by_address(
    client: ToncenterClient, known_gifts: list[dict],
) -> tuple[list[dict], bool, int | None]:
    """Fetch fresh owner/on_sale/sale_contract + max_lt for a known collection's gifts in batches of 50
    via `/nft/items?address=...` (no `offset` — never hits Toncenter's deep-offset 500 on 60k+ collections)."""
    out: list[dict] = []
    top: int | None = None
    complete = True
    by_addr = {g["address"]: g for g in known_gifts if g.get("address")}
    addrs = list(by_addr)
    for start in range(0, len(addrs), STATE_BATCH):
        chunk = addrs[start:start + STATE_BATCH]
        try:
            answer = client.get("/nft/items", [("address", raw_upper(a)) for a in chunk] + [("limit", len(chunk))])
        except ToncenterError:
            complete = False
            continue
        for item in answer.get("nft_items") or []:
            parsed = tc.gift_item(item, {})
            addr = parsed["address"]
            if addr in by_addr:
                base = by_addr[addr]
                out.append({
                    **base,
                    "owner": parsed["owner"],
                    "real_owner": parsed["real_owner"],
                    "on_sale": parsed["on_sale"],
                    "sale_contract": parsed["sale_contract"],
                })
            lt = tc.item_lt(item)
            if lt is not None and (top is None or lt > top):
                top = lt
    return out, complete, top


def fresh_states(client: ToncenterClient, addresses: list[str]) -> tuple[dict[str, dict], list[str]]:
    """Owner, the one who listed it, on sale, sale contract — asked now, never stored (ADR-0079).
    A gift Toncenter does not return gets no state."""
    states: dict[str, dict] = {}
    errors: list[str] = []
    for start in range(0, len(addresses), STATE_BATCH):
        chunk = addresses[start:start + STATE_BATCH]
        try:
            answer = client.get("/nft/items", [("address", raw_upper(a)) for a in chunk] + [("limit", len(chunk))])
        except ToncenterError as exc:
            errors.append(f"владельцы подарков ({len(chunk)}): {exc}")
            continue
        for item in answer.get("nft_items") or []:
            gift = tc.gift_item(item, {})
            states[gift["address"]] = {k: gift[k] for k in STATE_FIELDS}
    return states, errors
