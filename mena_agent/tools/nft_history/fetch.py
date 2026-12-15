"""Collect raw data about one NFT from Toncenter into a "bundle".

This module only talks to the API; it does not interpret anything.
The bundle is plain JSON, so the same analysis can run on live data or
on a recorded fixture (tests, frozen golden dataset).

Facts about the API this code relies on (checked 2026-10-29):
- /actions takes ONE account per request: several `account` values are
  silently reduced to the last one, so we never batch it by account;
- /actions DOES take many `trace_id` values (checked 2026-10-29: 5 of 5
  traces identical to one-by-one requests), so settlement traces are batched;
- /actions paginates with `next_cursor`; the last page has no cursor;
- sales on Fragment auctions are missing from /nft/transfers but present
  in /actions — deals come only from /actions;
- action TYPES are versioned (supported_action_types, ton-indexer
  action_versioning.go). Default "latest" splits a marketplace sale into
  nft_put_on_sale / nft_purchase / ...; with "v1" every ownership change
  is one nft_transfer (purchases flagged with price). We read the ownership
  chain in v1 (nothing can hide behind a type we do not know) and take only
  listings (who took the fee = marketplace) and Fragment auctions from
  "latest" (checked 2026-11-01: v1 == TonAPI events on 41 of 41 NFTs);
- /walletStates and /accountStates accept many addresses per request.
"""

from __future__ import annotations

import time
from typing import Any

from mena_agent.chain import sale_data, toncenter as tc
from mena_agent.chain.toncenter import BURN_ADDRESS, CHAIN_ACTION_TYPES, MARKET_TYPES
from mena_agent.ton.toncenter import ToncenterClient, ToncenterError
from mena_agent.chain.bundle_fetch import (  # shared with wallet deals
    HASH_BATCH, PAGE_LIMIT, TRACE_BATCH, batched, deleted_contracts, escrow_data,
    fetch_traces, jetton_metadata, raw_upper,
)

MAX_PAGES = 20  # safety valve: 20 000 actions; beyond that complete=False

BUNDLE_VERSION = 5  # 3: bids in "listings", deleted accounts in batches; 4: contract_txs (code at deal time); 5: escrow_data


def collect(
    client: ToncenterClient, nft: str, *, max_pages: int = MAX_PAGES, data_codes: frozenset[str] | None = None
) -> dict[str, Any]:
    """Gather everything the analysis needs. Problems go to bundle["errors"].

    data_codes: code hashes whose contract DATA we need (escrows: fee wallet
    and supervisor live in data). Default: escrow codes from our registry.
    """
    from mena_agent.registry import load
    registry = load()
    if data_codes is None:
        data_codes = frozenset(h for h, c in registry.escrow_codes.items() if c.data_layout)
    bundle: dict[str, Any] = {
        "version": BUNDLE_VERSION,
        "nft": nft,
        "fetched_at": int(time.time()),
        "errors": [],
        "complete": {},
    }

    bundle["item"], bundle["item_metadata"] = _item(client, nft, bundle)
    bundle["actions"], bundle["complete"]["actions"] = _actions(client, nft, bundle, max_pages)
    bundle["listings"], bundle["complete"]["listings"] = _actions(
        client, nft, bundle, max_pages, extra=[("action_type", t) for t in MARKET_TYPES], label="listings"
    )

    participants = _participants(bundle["actions"] + bundle["listings"], nft)
    bundle["wallet_states"], bundle["complete"]["wallet_states"] = batched(
        client, "/walletStates", "wallets", participants, bundle
    )
    contracts = [a for a in participants if not bundle["wallet_states"].get(a, {}).get("is_wallet")]
    bundle["account_states"], bundle["complete"]["account_states"] = batched(
        client, "/accountStates", "accounts", contracts, bundle, extra=[("include_boc", "false")]
    )
    bundle["owner_sale_boc"] = _owner_sale_boc(client, bundle, registry)

    bundle["escrow_data"] = escrow_data(client, bundle, data_codes)
    bundle["contract_txs"] = _contract_txs(client, nft, bundle)
    deleted_contracts(client, participants, bundle)
    bundle["settlement_traces"] = _settlement_traces(client, nft, bundle)
    bundle["jetton_metadata"] = jetton_metadata(client, bundle)
    bundle["collection_check"] = _collection_check(client, bundle)
    return bundle


def _owner_sale_boc(client: ToncenterClient, bundle: dict, registry) -> str | None:
    """Fetch storage BoC for an active sale contract holding this NFT (e.g. gift_v1 8k0Y8Bj2…,
    which Toncenter /nft/items marks on_sale=False) or an active Fragment Teleitem listing."""
    item = bundle.get("item")
    if not item:
        return None
    owner_raw = tc.raw(item.get("owner_address"))
    target: str | None = None
    if owner_raw:
        acc = (bundle.get("account_states") or {}).get(raw_upper(owner_raw)) or {}
        code = registry.contract_codes.get(acc.get("code_hash"))
        if code is not None and code.type == "fixprice_sale" and code.version in sale_data.VERSIONS:
            target = raw_upper(owner_raw)
    if target is None and item.get("on_sale"):
        item_code = registry.contract_codes.get(item.get("code_hash"))
        if item_code is not None and item_code.type == "telemint":
            target = raw_upper(tc.raw(item.get("address")) or bundle["nft"])
    if not target:
        return None
    try:
        ans = client.get("/accountStates", [("address", target), ("include_boc", "true")])
    except ToncenterError:
        return None
    accs = ans.get("accounts") or []
    return accs[0].get("data_boc") if accs else None


def _item(client: ToncenterClient, nft: str, bundle: dict) -> tuple[dict | None, dict]:
    try:
        data = client.get("/nft/items", [("address", nft), ("include_on_sale", "true")])
    except ToncenterError as exc:
        bundle["errors"].append(f"nft item: {exc}")
        return None, {}
    items = data.get("nft_items") or []
    return (items[0] if items else None), data.get("metadata") or {}


def _actions(
    client: ToncenterClient, nft: str, bundle: dict, max_pages: int, *, extra: list | None = None, label: str = "actions"
) -> tuple[list[dict], bool]:
    """Ownership chain in v1 words by default; `extra` = filtered request in latest words."""
    actions: list[dict] = []
    seen: set[str] = set()
    cursor = None
    version = [] if extra else [("supported_action_types", CHAIN_ACTION_TYPES)]
    for _ in range(max_pages):
        params: list[tuple[str, Any]] = [("account", nft), ("limit", PAGE_LIMIT), ("sort", "asc")] + version + (extra or [])
        if cursor:
            params.append(("cursor", cursor))
        try:
            page = client.get("/actions", params)
        except ToncenterError as exc:
            bundle["errors"].append(f"{label}: {exc}")
            return actions, False
        for action in page.get("actions") or []:
            if action["action_id"] not in seen:  # pages may overlap; count each action once
                seen.add(action["action_id"])
                actions.append(action)
        cursor = page.get("next_cursor")
        if not cursor or not page.get("actions"):
            return actions, True
    bundle["errors"].append(f"{label}: stopped after {max_pages} pages of {PAGE_LIMIT}; history is longer")
    return actions, False


def _participants(actions: list[dict], nft: str) -> list[str]:
    """Every address that ever held this NFT, as Toncenter wrote it — including
    winners of Fragment auctions (successful bidders), which have no transfer action."""
    found = {a for action in actions for a in tc.holders(action, tc.raw(nft))}
    # the burn address has no state to ask about: it is known by definition
    return sorted(raw_upper(a) for a in found if a != BURN_ADDRESS)


def _contract_txs(client: ToncenterClient, nft: str, bundle: dict) -> dict[str, list]:
    """Contracts that released this NFT in what can be a deal (a purchase, or an
    intermediary a wallet put the NFT into): their transactions IN THOSE DEALS
    as [lt, code before, code after].

    A contract may change its own code (upgradable contracts), so the code
    that matters is the one at the deal. Each action lists the hashes of its
    transactions, and /transactions takes many `hash` values per request
    (checked 2026-11-02: 54 of 54), so we read exactly the deal transactions —
    not the whole history of a contract (a marketplace contract may have
    hundreds of thousands). The same rows give the former code of contracts
    that later deleted themselves.
    """
    contracts, hashes = deal_transactions(bundle["actions"], nft, bundle["wallet_states"])
    result: dict[str, list] = {}
    for start in range(0, len(hashes), HASH_BATCH):
        chunk = hashes[start : start + HASH_BATCH]
        try:
            txs = client.get("/transactions", [("hash", h) for h in chunk] + [("limit", PAGE_LIMIT)]).get("transactions") or []
        except ToncenterError as exc:
            bundle["errors"].append(f"deal transactions {len(chunk)}: {exc}")
            continue
        for t in txs:
            key = raw_upper(t["account"])
            if key in contracts:
                result.setdefault(key, []).append([
                    int(t["lt"]),
                    (t.get("account_state_before") or {}).get("code_hash"),
                    (t.get("account_state_after") or {}).get("code_hash"),
                ])
    for rows in result.values():
        rows.sort(key=lambda r: r[0])
    return result


def deal_transactions(actions: list[dict], nft: str, states: dict) -> tuple[set[str], list[str]]:
    """Which contracts released `nft` in what can be a deal (a purchase, or an intermediary
    a wallet put the NFT into), and the hashes of those transactions. Shared with the wallet
    collector so both read the same deal transactions."""
    contracts: set[str] = set()
    hashes: list[str] = []
    from_wallet: dict[str, bool] = {}  # contract -> did a wallet put the NFT into it last time
    chain = sorted(
        (a for a in actions if a.get("type") == "nft_transfer" and a.get("success")
         and tc.nft_of(a) == tc.raw(nft)),
        key=lambda a: int(a["start_lt"]),
    )
    for action in chain:
        old, new = (raw_upper(a) if a else None for a in tc.transfer_ends(action))
        if new and not states.get(raw_upper(new), {}).get("is_wallet"):
            from_wallet[raw_upper(new)] = bool(old and states.get(raw_upper(old), {}).get("is_wallet"))
        if not old or states.get(raw_upper(old), {}).get("is_wallet"):
            continue
        # only contracts that can be a deal: a sale (purchase) or an intermediary a wallet used;
        # chains of disposable contracts are not deals and are not read here
        if not (tc.is_purchase(action) or from_wallet.get(raw_upper(old))):
            continue
        contracts.add(raw_upper(old))
        hashes.extend(h for h in action.get("transactions") or [] if h not in hashes)
    return contracts, hashes


def _settlement_traces(client: ToncenterClient, nft: str, bundle: dict) -> dict[str, list[dict]]:
    """Full traces where a contract (escrow) released this NFT to someone.

    In a Mena deal the escrow pays both sides in the same trace, so the
    payment to the seller is only visible in the whole trace.
    """
    wanted: list[str] = []
    states = bundle["wallet_states"]
    for action in bundle["actions"]:
        if action.get("type") != "nft_transfer" or not action.get("success"):
            continue
        if tc.nft_of(action) != tc.raw(nft) or tc.is_purchase(action):
            continue
        old = tc.transfer_ends(action)[0]
        if not old or states.get(raw_upper(old), {}).get("is_wallet", True):
            continue  # released by a wallet, not by a contract
        if action["trace_id"] not in wanted:
            wanted.append(action["trace_id"])

    traces: dict[str, list[dict]] = {}
    for start in range(0, len(wanted), TRACE_BATCH):
        fetch_traces(client, wanted[start : start + TRACE_BATCH], traces, bundle)
    missing = [t for t in wanted if t not in traces]
    if missing:
        bundle["errors"].append(f"traces: no answer for {len(missing)} trace(s)")
    return traces


def _collection_check(client: ToncenterClient, bundle: dict) -> dict:
    """Ask the collection which NFT has this index (TEP-62 get_nft_address_by_index)."""
    item = bundle["item"]
    if not item or not item.get("collection_address") or item.get("index") is None:
        return {"status": "not_applicable"}
    body = {
        "address": item["collection_address"],
        "method": "get_nft_address_by_index",
        "stack": [{"type": "num", "value": hex(int(item["index"]))}],
    }
    try:
        result = client.post("/runGetMethod", body)
    except ToncenterError as exc:
        bundle["errors"].append(f"collection check: {exc}")
        return {"status": "error"}
    return {"status": "ok", "exit_code": result.get("exit_code"), "stack": result.get("stack")}

