"""Raw data about one wallet from Toncenter (spec 04, section 5).

Only downloads; every judgement is in analyze.py. Problems go to
bundle["errors"] instead of raising, so the analysis can say what is missing.

Requests per wallet (measured on the owner's test wallet, 2026-11-10: 7 in
1.1 s): state, first and last transactions, actions, jettons, NFTs, names;
plus one batch of states for the first senders (is the funder a wallet?)
and one page of the funder's own transactions (is it an exchange-like
service?).
"""

from __future__ import annotations

import time
from typing import Any

from mena_agent.ton.toncenter import ToncenterClient, ToncenterError

FIRST_TXS = 10  # where the funder is: the first incoming transfers
RECENT_TXS = 50  # activity and look-alike senders
RECENT_ACTIONS = 100
FUNDER_TXS = 50  # how many recipients the funder pays: a person tens, an exchange hundreds
BUNDLE_VERSION = 1


def collect(client: ToncenterClient, address: str) -> dict[str, Any]:
    bundle: dict[str, Any] = {"version": BUNDLE_VERSION, "address": address,
                              "fetched_at": int(time.time()), "errors": []}

    def get(label: str, path: str, params: list[tuple[str, Any]], key: str | None = None):
        try:
            data = client.get(path, params)
        except ToncenterError as exc:
            bundle["errors"].append(f"{label}: {exc}")
            return None
        return data.get(key) if key else data

    states = get("state", "/walletStates", [("address", address)], "wallets")
    bundle["wallet_state"] = states[0] if states else None
    if bundle["wallet_state"] is None:  # not a wallet in Toncenter's eyes: the account state says what it is
        accounts = get("account", "/accountStates", [("address", address), ("include_boc", "false")], "accounts")
        bundle["account_state"] = accounts[0] if accounts else None
    bundle["first_txs"] = get("first transactions", "/transactions",
                              [("account", address), ("sort", "asc"), ("limit", FIRST_TXS)], "transactions")
    bundle["recent_txs"] = get("recent transactions", "/transactions",
                               [("account", address), ("sort", "desc"), ("limit", RECENT_TXS)], "transactions")
    bundle["actions"] = get("actions", "/actions",
                            [("account", address), ("sort", "desc"), ("limit", RECENT_ACTIONS)], "actions")
    bundle["jettons"] = get("jettons", "/jetton/wallets",
                            [("owner_address", address), ("exclude_zero_balance", "true"), ("limit", 100)], "jetton_wallets")
    bundle["nfts"] = get("nfts", "/nft/items", [("owner_address", address), ("limit", 100)], "nft_items")
    bundle["address_book"] = get("names", "/addressBook", [("address", address)]) or {}

    senders = _first_senders(bundle["first_txs"] or [])
    bundle["sender_states"] = {}
    if senders:
        rows = get("sender states", "/walletStates", [("address", a) for a in senders], "wallets") or []
        bundle["sender_states"] = {r["address"].upper(): r for r in rows}
        contracts = [a for a in senders if not bundle["sender_states"].get(a.upper(), {}).get("is_wallet")]
        if contracts:
            rows = get("sender accounts", "/accountStates",
                       [("address", a) for a in contracts] + [("include_boc", "false")], "accounts") or []
            bundle["sender_accounts"] = {r["address"].upper(): r for r in rows}
    return bundle


def collect_funder(client: ToncenterClient, bundle: dict, funder: str) -> None:
    """Second step, after analysis picked the funder: its recent outgoing transfers."""
    try:
        data = client.get("/transactions", [("account", funder), ("sort", "desc"), ("limit", FUNDER_TXS)])
    except ToncenterError as exc:
        bundle["errors"].append(f"funder transactions: {exc}")
        return
    bundle["funder_txs"] = {"address": funder, "transactions": data.get("transactions") or []}


def _first_senders(txs: list[dict]) -> list[str]:
    out = []
    for t in txs:
        source = (t.get("in_msg") or {}).get("source")
        if source and source.upper() not in out:
            out.append(source.upper())
    return out
