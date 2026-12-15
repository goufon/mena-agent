"""Toncenter requests both tools need on a bundle: batched states, traces, deleted contracts,
escrow data, jetton metadata. Shared by NFT history and wallet deals (ADR-0073), so neither reaches
into the other's private functions.

Only talks to the API and writes into the bundle; interprets nothing. Facts about the API these rely on
are in nft_history/fetch.py (checked 2026-10-29 and 2026-11-02).
"""

from __future__ import annotations

from mena_agent.chain import toncenter as tc
from mena_agent.chain.toncenter import CHAIN_ACTION_TYPES
from mena_agent.ton.toncenter import ToncenterClient, ToncenterError

PAGE_LIMIT = 1000
BATCH = 100
TRACE_BATCH = 20  # trace_ids per /actions request
HASH_BATCH = 50  # transaction hashes per /transactions request
DELETED_BATCH = 20  # accounts per /transactions request (it takes many `account`, checked 2026-11-02)

def raw_upper(address: str) -> str:
    """Toncenter writes raw addresses in upper case; use the same keys."""
    return address.upper()
def batched(
    client: ToncenterClient, path: str, key: str, addresses: list[str], bundle: dict, extra: list | None = None
) -> tuple[dict[str, dict], bool]:
    """Batch endpoints keyed by address; checks that every address came back."""
    result: dict[str, dict] = {}
    complete = True
    for start in range(0, len(addresses), BATCH):
        chunk = addresses[start : start + BATCH]
        try:
            data = client.get(path, [("address", a) for a in chunk] + (extra or []))
        except ToncenterError as exc:
            bundle["errors"].append(f"{path}: {exc}")
            complete = False
            continue
        for row in data.get(key) or []:
            result[raw_upper(row["address"])] = row
    missing = [a for a in addresses if raw_upper(a) not in result]
    if missing:
        bundle["errors"].append(f"{path}: no answer for {len(missing)} address(es)")
        complete = False
    return {raw_upper(a): result[raw_upper(a)] for a in addresses if raw_upper(a) in result}, complete
def fetch_traces(client: ToncenterClient, ids: list[str], traces: dict, bundle: dict) -> None:
    """Many trace_ids in one /actions request (checked: same result as one by one).

    One response holds at most PAGE_LIMIT actions. A full page may be cut,
    so the batch is split in halves until every part fits.
    """
    try:
        data = client.get(
            "/actions",
            [("trace_id", t) for t in ids] + [("limit", PAGE_LIMIT), ("supported_action_types", CHAIN_ACTION_TYPES)],
        )
    except ToncenterError as exc:
        bundle["errors"].append(f"traces {len(ids)}: {exc}")
        return
    actions = data.get("actions") or []
    if len(actions) >= PAGE_LIMIT:
        if len(ids) == 1:
            bundle["errors"].append(f"trace {ids[0][:8]}: more than {PAGE_LIMIT} actions, cut")
        else:
            half = len(ids) // 2
            fetch_traces(client, ids[:half], traces, bundle)
            fetch_traces(client, ids[half:], traces, bundle)
            return
    wanted = set(ids)
    for action in actions:
        if action.get("trace_id") in wanted:
            traces.setdefault(action["trace_id"], []).append(action)
def deleted_contracts(client: ToncenterClient, participants: list[str], bundle: dict) -> None:
    """Accounts that deleted themselves (Mena escrows of Feb 2026; disposable
    contracts that hold gifts, seen 2026-11-02 by the hundred).

    Two shapes: /walletStates returns nothing, or returns status "nonexist"
    although the account has transactions. The code they had is in the
    state before their last transaction. /transactions takes many accounts
    per request, so they are looked up in batches. Recorded with status
    "deleted"; detectors decide wallet / contract by that code.
    """
    wanted = []
    codes: dict[str, str | None] = {}
    known_txs = bundle.get("contract_txs") or {}
    for address in participants:
        key = raw_upper(address)
        state = bundle["wallet_states"].get(key)
        needs = (state is None and key not in bundle["account_states"]) or (
            state is not None and state.get("status") == "nonexist" and state.get("last_transaction_lt")
        )
        if not needs:
            continue
        if known_txs.get(key):
            codes[key] = known_txs[key][-1][1]  # code before its last deal: already fetched
        else:
            wanted.append(key)
    for start in range(0, len(wanted), DELETED_BATCH):
        _former_codes(client, wanted[start : start + DELETED_BATCH], codes, bundle)
    for key, code in codes.items():
        if code:
            bundle["account_states"][key] = {"address": key, "code_hash": code, "status": "deleted"}
            bundle["wallet_states"][key] = {"address": key, "is_wallet": None, "status": "deleted"}
        elif key not in bundle["wallet_states"]:
            # had transactions but never any code (got coins, never deployed, then
            # removed for storage fees): not deployed, which is a fact, not a gap
            bundle["wallet_states"][key] = {"address": key, "is_wallet": False, "status": "nonexist"}
    missing = [a for a in participants if raw_upper(a) not in bundle["wallet_states"]]
    if not missing:
        bundle["complete"]["wallet_states"] = bundle["complete"]["account_states"] = True
        bundle["errors"] = [
            e for e in bundle["errors"] if not e.startswith(("/walletStates: no answer", "/accountStates: no answer"))
        ]
def _former_codes(client: ToncenterClient, keys: list[str], codes: dict, bundle: dict) -> None:
    """Code each account had before its last transaction (None = it never had code).
    No transactions at all = no answer. A full page may be cut: then the batch
    is split in halves (as with traces)."""
    try:
        txs = client.get(
            "/transactions", [("account", k) for k in keys] + [("limit", PAGE_LIMIT), ("sort", "desc")]
        ).get("transactions") or []
    except ToncenterError as exc:
        bundle["errors"].append(f"deleted contracts {len(keys)}: {exc}")
        return
    if len(txs) >= PAGE_LIMIT and len(keys) > 1:
        half = len(keys) // 2
        _former_codes(client, keys[:half], codes, bundle)
        _former_codes(client, keys[half:], codes, bundle)
        return
    last: dict[str, dict] = {}
    for t in txs:
        key = raw_upper(t["account"])
        if key not in last or int(t["lt"]) > int(last[key]["lt"]):
            last[key] = t
    for key in keys:
        if key in last:
            codes[key] = (last[key].get("account_state_before") or {}).get("code_hash")
def escrow_data(client: ToncenterClient, bundle: dict, codes: frozenset[str]) -> dict[str, str]:
    """Data cells (base64 BOC) of live contracts that run one of `codes`.

    A second /accountStates pass with include_boc=true, only for those
    addresses: the first pass skips BOCs because sale contracts are many
    and their code is large. One request per 100 escrows.
    """
    wanted = sorted(a for a, s in bundle["account_states"].items() if s.get("code_hash") in codes and s.get("status") != "deleted")
    if not wanted:
        return {}
    states, _ = batched(client, "/accountStates", "accounts", wanted, bundle, extra=[("include_boc", "true")])
    return {a: s["data_boc"] for a, s in states.items() if s.get("data_boc")}
def jetton_metadata(client: ToncenterClient, bundle: dict) -> dict[str, dict]:
    masters = sorted(
        {
            tc.jetton_asset_key(a)
            for actions in bundle["settlement_traces"].values()
            for a in actions
            if a.get("type") == "jetton_transfer" and tc.jetton_asset_key(a)
        }
    )
    if not masters:
        return {}
    try:
        return client.get("/metadata", [("address", m) for m in masters])
    except ToncenterError as exc:
        bundle["errors"].append(f"jetton metadata: {exc}")
        return {}
