"""A wallet's NFT deals in its recent window (spec 04, § 5; ADR-0073).

`collect` downloads, `deals` is pure — the same split as the NFT history, and
the deals themselves come from the same module (detectors/nft_deals), so a
wallet's deal and the same deal seen from the NFT's history are one record.

Why more than the wallet's own actions: a deal through a contract has two
halves, and the wallet's window holds only its own. "The seller put the NFT
into the escrow" is the seller's action; "the sale contract gave the NFT to
the buyer" after a sale through the Getgems factory is not in the seller's
window. Per (NFT, contract) with an exit and no entry seen, or an entry and no
exit seen, the missing transfer is looked up in ONE /nft/transfers request
filtered by both the NFTs and the contracts (without the NFT filter, a reused
contract returns its whole history), and its trace is read in full.

Checked 2026-11-12 (scripts/bench/wallet_deals_check.py): 3 wallets × 500
actions, deals equal to the NFT histories (104/104, 3/3, 15/15), 17–22
requests, under 5 s.
"""

from __future__ import annotations

import time
from collections import defaultdict
from typing import Any

from mena_agent.chain import toncenter as tc
from mena_agent.chain.toncenter import CHAIN_ACTION_TYPES, MARKET_TYPES
from mena_agent.chain.units import iso_time
from mena_agent.detectors import accounts, nft_deals, signals
from mena_agent.registry import Registry
from mena_agent.ton.toncenter import ToncenterClient, ToncenterError
from mena_agent.chain import bundle_fetch as shared
from mena_agent.tools.nft_history import fetch as nft_fetch

WINDOW = 500  # the wallet's recent actions; one request
BUNDLE_VERSION = 3  # 2: gram_in (2026-11-13); 3: collection_checks (2026-11-13)
GAP_NFTS, GAP_CONTRACTS = 25, 50  # per /nft/transfers request (URL length)


def collect(client: ToncenterClient, address: str, *, window: int = WINDOW,
            data_codes: frozenset[str] | None = None) -> dict[str, Any]:
    """Everything `deals` needs. Problems go to bundle["errors"]."""
    if data_codes is None:
        from mena_agent.registry import load

        data_codes = frozenset(h for h, c in load().escrow_codes.items() if c.data_layout)
    wallet = tc.raw(address)
    b: dict[str, Any] = {"version": BUNDLE_VERSION, "wallet": wallet, "window": window,
                         "fetched_at": int(time.time()), "errors": [], "complete": {},
                         "participants": [], "wallet_states": {}, "account_states": {}}

    def get(label: str, path: str, params: list) -> dict:
        try:
            return client.get(path, params)
        except ToncenterError as exc:
            b["errors"].append(f"{label}: {exc}")
            return {}

    own = get("actions", "/actions", [("account", wallet), ("limit", window), ("sort", "desc"),
                                      ("supported_action_types", CHAIN_ACTION_TYPES)]).get("actions") or []
    b["window_actions"] = len(own)
    b["window_start_lt"] = min((int(a["start_lt"]) for a in own), default=None)
    b["window_start_utime"] = min((int(a["start_utime"]) for a in own), default=None)
    # the listings request has its own limit: keep only those inside the actions window
    listings = get("listings", "/actions", [("account", wallet), ("limit", window), ("sort", "desc")]
                   + [("action_type", t) for t in MARKET_TYPES]).get("actions") or []
    b["listings"] = [a for a in listings if b["window_start_lt"] is not None and int(a["start_lt"]) >= b["window_start_lt"]]
    b["actions"] = [a for a in own if a.get("type") == "nft_transfer" and _done(a)]
    # GRAM that came to the wallet: what a sale contract paid the seller (profit after fees)
    b["gram_in"] = [{"trace_id": a["trace_id"], "source": v["from"], "amount": v["nano"]}
                    for a in own if a.get("type") == "ton_transfer" and _done(a)
                    and (v := tc.value_transfer(a))["to"] == wallet]

    _learn(client, b, b["actions"] + b["listings"])
    _fill_gaps(client, b, get)
    _learn(client, b, b["actions"] + b["listings"])

    b["collection_checks"] = _primary_collections(client, b, get)
    b["escrow_data"] = shared.escrow_data(client, b, data_codes)
    b["contract_txs"] = _contract_txs(client, b)
    shared.deleted_contracts(client, b["participants"], b)
    b["settlement_traces"] = _settlement_traces(client, b)
    b["jetton_metadata"] = shared.jetton_metadata(client, b)
    return b


def deals(bundle: dict, registry: Registry) -> dict:
    """Every deal of the wallet's NFTs in the window where the wallet is the seller or the buyer."""
    wallet = bundle["wallet"]
    states = tc.accounts(bundle.get("wallet_states") or {}, bundle.get("account_states") or {})
    ctx = nft_deals.Context(
        registry=registry, account_states=states,
        kinds={a: k.is_wallet for a, k in accounts.classify(states, registry).items()},
        contract_txs=bundle.get("contract_txs"), escrow_data=bundle.get("escrow_data") or {},
        trace_flows={t: tc.flows(x) for t, x in (bundle.get("settlement_traces") or {}).items()},
        jetton_meta=bundle.get("jetton_metadata") or {},
    )
    found: dict[str, list] = {"sales": [], "owner_changes": [], "swaps": []}
    for nft, group in sorted(_by_nft(bundle["actions"]).items()):
        transfers = sorted((tc.ownership_change(a) for a in group), key=lambda t: (t["lt"], t["action_id"]))
        raw = [a for a in bundle.get("listings") or [] if tc.concerns(a, nft) and a.get("success")]
        listings = tc.listings_from(raw, nft)
        auctions = [s for s in map(tc.auction_start, raw) if s]
        # the collection only where it decides the marketplace (a purchase from the collection itself),
        # and only once the collection named this NFT by its index: a fake NFT can claim any collection
        f = nft_deals.of_nft(nft, transfers, listings, auctions, _issued_entry(bundle, nft, registry), ctx)
        collection = next((c for a in group if (c := tc.collection_of(a))), None)  # as Toncenter indexed it, not checked
        net = _seller_got(f.sales, transfers, bundle.get("gram_in") or [], wallet)
        came = {d["lt"]: {"arrived": arrival(transfers, d["lt"], wallet, f, ctx, registry, collection)}
                for d in f.sales if d["seller"] == wallet}
        for name, rows in (("sales", f.sales), ("owner_changes", f.owner_changes), ("swaps", f.swaps)):
            found[name] += [{"nft": nft, "collection": collection, **d, **net.get(d["lt"], {}),
                             **(came.get(d["lt"], {}) if name == "sales" else {})}
                            for d in rows if wallet in (d["seller"], d["buyer"])]
    for rows in found.values():
        rows.sort(key=lambda d: d["lt"])
    return {
        "wallet": wallet,
        "window": {"actions": bundle.get("window_actions"), "from": _iso(bundle.get("window_start_utime"))},
        **found,
        "round_trips": signals.paid_round_trips(found["sales"], wallet),
        "errors": list(bundle.get("errors") or []),
    }


ARRIVALS = ("bought", "before_window", "telegram", "minted", "swap", "from_wallet", "from_contract")


SALE_CODES = ("fixprice_sale", "auction")  # sends the NFT only to a buyer (a purchase) or back to the owner


def arrival(transfers: list[dict], sale_lt: int, wallet: str, f, ctx: nft_deals.Context, registry: Registry,
            collection: str | None = None) -> dict:
    """How the NFT the wallet sold at `sale_lt` came to the wallet: the last change of owner to it
    before the sale. A return to the owner who sent it out (a listing taken off, an escrow giving it
    back) is not how the wallet got it: those are skipped and the search goes further back. So is an
    NFT coming without a purchase from a known sale contract: the wallet took it off sale, and the
    listing may be older than the window (3 of 4 such cases of one trader, 2026-11-15).

    Why it matters: profit needs a purchase price. A gift withdrawn from Telegram was bought for stars
    or received as a present inside Telegram, so no price is on chain; calling it «bought before the
    window» would be wrong (owner 2026-11-15).
    """
    before = [t for t in transfers if t["lt"] < sale_lt]
    sent_out = {t["to"] for t in before if t["from"] == wallet}  # contracts the wallet itself gave the NFT to
    bought = {d["lt"] for d in f.sales if d["buyer"] == wallet}
    swapped = {d["lt"] for d in f.swaps if d["buyer"] == wallet} | {d.get("trace_id") for d in f.swaps if d["buyer"] == wallet}
    for t in reversed(before):
        if t["to"] != wallet:
            continue
        if t["lt"] in bought:
            return {"how": "bought"}
        if t["lt"] in swapped or t["trace_id"] in swapped:
            return {"how": "swap", "from": t["from"]}
        if t["from"] is None or t["from"] == collection:  # minted to the wallet, or handed out by the collection
            return {"how": "minted"}
        if t["from"] in registry.gift_gateways:
            return {"how": "telegram", "from": t["from"]}
        wallet_like = ctx.kinds.get(t["from"])
        if not wallet_like and (t["from"] in sent_out or _code_type(ctx, registry, t["from"]) in SALE_CODES):
            continue  # came back from a contract the wallet had put it into
        return {"how": "from_wallet" if wallet_like else "from_contract", "from": t["from"]}
    return {"how": "before_window"}


def _code_type(ctx: nft_deals.Context, registry: Registry, address: str) -> str | None:
    account = ctx.account_states.get(address)
    code = registry.contract_codes.get(getattr(account, "code_hash", None) or "")
    return code.type if code else None


def _issued_entry(bundle: dict, nft: str, registry: Registry):
    check = (bundle.get("collection_checks") or {}).get(nft)
    if not check or tc.collection_issued(check["check"], nft) is not True:
        return None
    return registry.collection(check["collection"])


# --- collect steps -------------------------------------------------------------


PRIMARY_CHUNK = 50


def _primary_collections(client: ToncenterClient, b: dict, get) -> dict:
    """NFTs the wallet bought with no previous owner (from the collection itself, e.g. a Fragment
    username auction). The marketplace of such a sale comes from our registry by collection, so ask
    the collection whether it issued the NFT (TEP-62 get_nft_address_by_index), as the NFT history does:
    1 request per 50 NFTs + 1 per NFT of a registry collection with a primary market. Usually none."""
    from mena_agent.registry import load

    registry = load()
    nfts = sorted({n for a in b["actions"] if not tc.transfer_ends(a)[0] and (n := tc.nft_of(a))})
    items = []
    for i in range(0, len(nfts), PRIMARY_CHUNK):
        chunk = nfts[i:i + PRIMARY_CHUNK]
        items += get("primary nft items", "/nft/items", [("address", n) for n in chunk] + [("limit", len(chunk))]
                     ).get("nft_items") or []
    out = {}
    for item in items:
        nft, collection = tc.raw(item.get("address")), tc.raw(item.get("collection_address"))
        entry = registry.collection(collection)
        if not nft or entry is None or not entry.primary_market or item.get("index") is None:
            continue
        body = {"address": collection, "method": "get_nft_address_by_index",
                "stack": [{"type": "num", "value": hex(int(item["index"]))}]}
        try:
            result = client.post("/runGetMethod", body)
            check = {"status": "ok", "exit_code": result.get("exit_code"), "stack": result.get("stack")}
        except ToncenterError as exc:
            b["errors"].append(f"collection check {nft}: {exc}")
            check = {"status": "error"}
        out[nft] = {"collection": collection, "check": check}
    return out


def _seller_got(sales: list[dict], transfers: list[dict], gram_in: list[dict], wallet: str) -> dict[int, dict]:
    """What the wallet got on hand when it sold through a sale contract: the GRAM that sale
    contract sent to the wallet in the deal's trace (after the marketplace fee and royalty,
    plus a little unused gas sent back).

    Toncenter leaves `payout_amount` empty (164 of 164 purchases of one trader, 2026-11-13),
    and newer Getgems listings come without fee and royalty, so the price alone overstates
    the profit by about a tenth (seen: 1.75 price, 1.564 to the seller; 11.9 and 11.043).
    These transfers are the wallet's own actions: no extra request. Matched by trace AND by
    the sale contract, since one trace can buy several NFTs from several sellers.
    """
    by_lt = {t["lt"]: t for t in transfers}
    got: dict[tuple[str, str], int] = {}
    for g in gram_in:
        got[(g["trace_id"], g["source"])] = got.get((g["trace_id"], g["source"]), 0) + g["amount"]
    out = {}
    for d in sales:
        t = by_lt.get(d["lt"])
        if d["seller"] != wallet or t is None or "via_contract" in d or not t["from"]:
            continue
        amount = got.get((d.get("trace_id"), t["from"]))
        if amount is not None:
            out[d["lt"]] = {"seller_got_nano": amount}
    return out


def _done(a: dict) -> bool:
    return bool(a.get("success")) and a.get("finality") in (None, "finalized")


def _by_nft(actions: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for a in actions:
        if nft := tc.nft_of(a):
            out[nft].append(a)
    return out


def _learn(client: ToncenterClient, b: dict, actions: list[dict]) -> None:
    """Wallet or contract, for every address in these actions not known yet."""
    new = sorted({
        r for a in actions for r in tc.people(a)
        if r != tc.BURN_ADDRESS
        and r not in b["participants"]
    })
    if not new:
        return
    b["participants"] += new
    states, ok = shared.batched(client, "/walletStates", "wallets", new, b)
    b["wallet_states"].update(states)
    contracts = [a for a in new if not states.get(shared.raw_upper(a), {}).get("is_wallet")]
    if contracts:
        acc, ok2 = shared.batched(client, "/accountStates", "accounts", contracts, b, extra=[("include_boc", "false")])
        b["account_states"].update(acc)
        ok = ok and ok2
    b["complete"]["states"] = b["complete"].get("states", True) and ok


def _is_contract(b: dict, address: str | None) -> bool:
    return bool(address) and b["wallet_states"].get(shared.raw_upper(address), {}).get("is_wallet") is False


def _gaps(b: dict) -> tuple[dict, dict]:
    """(nft, contract) -> lt of the first exit with no entry seen before it / of the last entry with no exit after."""
    no_entry: dict[tuple[str, str], int] = {}
    no_exit: dict[tuple[str, str], int] = {}
    for nft, group in _by_nft(b["actions"]).items():
        inside: dict[str, int] = {}
        for a in sorted(group, key=lambda a: int(a["start_lt"])):
            old, new = tc.transfer_ends(a)
            if _is_contract(b, old):
                if old not in inside:
                    no_entry.setdefault((nft, old), int(a["start_lt"]))
                inside.pop(old, None)
            if _is_contract(b, new):
                inside[new] = int(a["start_lt"])
        for contract, lt in inside.items():
            no_exit[(nft, contract)] = lt
    return no_entry, no_exit


def _fill_gaps(client: ToncenterClient, b: dict, get) -> None:
    no_entry, no_exit = _gaps(b)
    pairs = set(no_entry) | set(no_exit)
    b["gaps"] = len(pairs)
    if not pairs:
        return
    nfts, contracts = sorted({p[0] for p in pairs}), sorted({p[1] for p in pairs})
    rows = []
    for i in range(0, len(nfts), GAP_NFTS):
        for j in range(0, len(contracts), GAP_CONTRACTS):
            page = get("missing halves", "/nft/transfers",
                       [("item_address", x) for x in nfts[i:i + GAP_NFTS]]
                       + [("owner_address", x) for x in contracts[j:j + GAP_CONTRACTS]]
                       + [("limit", shared.PAGE_LIMIT), ("sort", "desc")]).get("nft_transfers") or []
            if len(page) >= shared.PAGE_LIMIT:
                b["errors"].append("missing halves: a page is full, older transfers may be cut")
            rows += [r for r in page if not r.get("transaction_aborted")]

    rows = [tc.transfer_row(r) for r in rows]

    chain_traces, listing_traces = set(), set()
    for (nft, contract), first_exit in no_entry.items():
        ins = [r for r in rows if r["nft"] == nft and r["to"] == contract and r["lt"] < first_exit]
        if ins:
            tid = max(ins, key=lambda r: r["lt"])["trace_id"]
            chain_traces.add(tid)
            listing_traces.add(tid)  # the entry into a sale contract carries the seller's listing
    for (nft, contract), last_entry in no_exit.items():
        outs = [r for r in rows if r["nft"] == nft and r["from"] == contract and r["lt"] > last_entry]
        if outs:
            chain_traces.add(min(outs, key=lambda r: r["lt"])["trace_id"])

    # whole traces: the wallet's window holds only the wallet's own actions of a trace
    traces: dict[str, list[dict]] = {}
    ids = sorted(chain_traces)
    for i in range(0, len(ids), shared.TRACE_BATCH):
        shared.fetch_traces(client, ids[i:i + shared.TRACE_BATCH], traces, b)
    ours = set(_by_nft(b["actions"]))
    seen = {a["action_id"] for a in b["actions"]}
    for trace in traces.values():
        for a in trace:
            if a.get("type") == "nft_transfer" and _done(a) and tc.nft_of(a) in ours \
                    and a["action_id"] not in seen:
                b["actions"].append(a)
                seen.add(a["action_id"])
    ids = sorted(listing_traces)
    seen = {a["action_id"] for a in b["listings"]}
    for i in range(0, len(ids), shared.TRACE_BATCH):
        for a in get("missing listings", "/actions", [("trace_id", t) for t in ids[i:i + shared.TRACE_BATCH]]
                     + [("limit", shared.PAGE_LIMIT)] + [("action_type", t) for t in MARKET_TYPES]).get("actions") or []:
            if a["action_id"] not in seen and tc.nft_of(a) in ours:
                b["listings"].append(a)
                seen.add(a["action_id"])


def _contract_txs(client: ToncenterClient, b: dict) -> dict[str, list]:
    """Code of deal contracts at the deal: the NFT tool's selection per NFT, requests batched over all NFTs."""
    contracts: set[str] = set()
    hashes: list[str] = []
    for nft, group in _by_nft(b["actions"]).items():
        c, h = nft_fetch.deal_transactions(group, nft, b["wallet_states"])
        contracts |= c
        hashes += [x for x in h if x not in hashes]
    result: dict[str, list] = {}
    for i in range(0, len(hashes), shared.HASH_BATCH):
        chunk = hashes[i:i + shared.HASH_BATCH]
        try:
            txs = client.get("/transactions", [("hash", x) for x in chunk] + [("limit", shared.PAGE_LIMIT)]).get("transactions") or []
        except ToncenterError as exc:
            b["errors"].append(f"deal transactions {len(chunk)}: {exc}")
            continue
        for t in txs:
            key = shared.raw_upper(t["account"])
            if key in contracts:
                result.setdefault(key, []).append([int(t["lt"]), (t.get("account_state_before") or {}).get("code_hash"),
                                                   (t.get("account_state_after") or {}).get("code_hash")])
    for rows in result.values():
        rows.sort(key=lambda r: r[0])
    return result


def _settlement_traces(client: ToncenterClient, b: dict) -> dict[str, list[dict]]:
    """Traces where a contract (not a sale) released an NFT: the payment to the seller is in them."""
    wanted: list[str] = []
    for a in b["actions"]:
        old = tc.transfer_ends(a)[0]
        if old and not tc.is_purchase(a) and not b["wallet_states"].get(shared.raw_upper(old), {}).get("is_wallet", True) \
                and a["trace_id"] not in wanted:
            wanted.append(a["trace_id"])
    traces: dict[str, list[dict]] = {}
    for i in range(0, len(wanted), shared.TRACE_BATCH):
        shared.fetch_traces(client, wanted[i:i + shared.TRACE_BATCH], traces, b)
    if missing := [t for t in wanted if t not in traces]:
        b["errors"].append(f"traces: no answer for {len(missing)} trace(s)")
    return traces


def _iso(utime: int | None) -> str | None:
    return iso_time(utime) if utime is not None else None


# --- links between the offer's wallets ------------------------------------------

LINK_KINDS = {"sales": "NFT за оплату", "owner_changes": "передача через контракт", "swaps": "обмен"}


def links(results: list[dict], ours: set[str]) -> list[dict]:
    """«A sold B» between the offer's wallets from their deals (spec 04, § 6 А).

    A deal through a sale contract or an escrow is never a direct transfer between the two
    wallets, so the plain «NFT went from A to B» link misses it; here the contract is only
    the way (rule 6: an intermediary is not a party). One deal = one trace: a swap of
    five NFTs for five is one deal, and a deal seen from both wallets is counted once.
    A swap has no direction: `from` and `to` are sorted.

    A deal paid with GRAM or jettons is named by what was paid, «NFT за жетоны», not
    «продажа»: on Mena an NFT given for jettons is a swap to the user (owner, 2026-11-13).
    `paid_with` holds "GRAM" or the jetton's master address, never its symbol: the symbol
    is the issuer's text (a jetton may call itself GRAM). The small inexact GRAM next to
    an exact jetton payment is fees and change seen in the trace, not the price.
    """
    seen: set[tuple[str, int]] = set()
    found: dict[tuple[str, str, str], dict] = {}
    for r in results:
        for name, kind in LINK_KINDS.items():
            for d in r.get(name) or []:
                if (d["nft"], d["lt"]) in seen or d["seller"] not in ours or d["buyer"] not in ours:
                    continue
                seen.add((d["nft"], d["lt"]))
                a, b = (sorted((d["seller"], d["buyer"])) if name == "swaps" else (d["seller"], d["buyer"]))
                paid = _paid_with(d) if name == "sales" else ()
                if paid:
                    kind = "NFT за GRAM" if paid == ("GRAM",) else (
                        "NFT за жетоны" if "GRAM" not in paid else "NFT за GRAM и жетоны")
                link = found.setdefault((a, b, kind, paid), {"from": a, "to": b, "kind": kind, "deals": set(), "nfts": set(),
                                                             "marketplaces": set(), "last": None, "example": None})
                if paid:
                    link["paid_with"] = list(paid)
                link["deals"].add(d.get("trace_id") or f"{d['nft']}:{d['lt']}")
                link["nfts"].add(d["nft"])
                link["marketplaces"].add(d.get("marketplace") or "не определена")
                if (link["last"] or "") <= d["time"]:
                    link["last"] = d["time"]
                    link["example"] = {k: v for k, v in (("nft", d["nft"]), ("time", d["time"]), ("trace_id", d.get("trace_id")),
                                                          ("via_contract", d.get("via_contract"))) if v}
    out = [{"from": x["from"], "to": x["to"], "kind": x["kind"], "times": len(x["deals"]), "nfts": len(x["nfts"]),
            "marketplaces": sorted(x["marketplaces"]), "last": x["last"], "example": x["example"],
            **({"paid_with": x["paid_with"]} if "paid_with" in x else {})} for x in found.values()]
    return sorted(out, key=lambda x: (x["from"], x["to"], x["kind"]))


def _paid_with(deal: dict) -> tuple[str, ...]:
    """What was paid: exact amounts first; only inexact ones -> those."""
    pay = deal.get("payment") or []
    exact = [p for p in pay if p.get("exact")] or pay
    return tuple(sorted({p["currency"] for p in exact}))


def paid_cycles(found_links: list[dict]) -> list[list[str]]:
    """Circles of paid deals between the offer's wallets: A→B→A, A→B→C→A (spec 04, § 6 Б).

    Built from `links` with a payment (`paid_with`); swaps and transfers are left out
    (moving NFTs between one's own wallets is normal). Each circle once, starting from
    its smallest address. An offer has a few wallets, so a plain search is enough.
    """
    edges: dict[str, set[str]] = {}
    for x in found_links:
        if x.get("paid_with"):
            edges.setdefault(x["from"], set()).add(x["to"])
    cycles: list[list[str]] = []

    def walk(start: str, node: str, path: list[str]) -> None:
        for nxt in sorted(edges.get(node, ())):
            if nxt == start:
                cycles.append(path[:])
            elif nxt > start and nxt not in path:
                walk(start, nxt, path + [nxt])

    for start in sorted(edges):
        walk(start, start, [start])
    return cycles
