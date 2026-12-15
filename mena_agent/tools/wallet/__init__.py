"""Tool "wallet" (spec: docs/specs/04-wallet.md). Not wired into the agent yet.

Input: one wallet address (or several from one offer). Output: facts computed
by code — what the wallet is, age, activity, who funded it, look-alike
addresses, links between the offer's wallets. The model explains; code counts.

Layers as in nft_history: fetch.collect (network) -> analyze.analyze (pure)
-> this module (address check, the funder's profile as a second step).
"""

from __future__ import annotations

from mena_agent.registry import load as load_registry
from mena_agent.ton.address import AddressError, normalize
from mena_agent.ton.toncenter import ToncenterClient

from . import deals as wallet_deals
from .analyze import analyze, links
from .fetch import collect, collect_funder
from .present import concise, concise_profile

FORMATS = ("concise", "detailed")


def get_wallets(addresses: list[str], *, response_format: str = "concise", client: ToncenterClient | None = None) -> dict:
    """Facts about each wallet and the links between them. Invalid address -> error, no network call.
    response_format: "concise" (default, for the model) or "detailed" (everything)."""
    if response_format not in FORMATS:
        return {"wallets": [], "errors": [f"response_format must be one of {FORMATS}, got {response_format!r}"]}
    try:
        wanted = list(dict.fromkeys(normalize(a) for a in addresses))
    except AddressError as exc:
        return {"wallets": [], "errors": [f"invalid address: {exc}"]}
    own = client is None
    client = client or ToncenterClient()
    registry = load_registry()
    try:
        bundles, results, deal_results = [], [], []
        for address in wanted:
            bundle = collect(client, address)
            first = analyze(bundle, registry)
            funder = first.get("funder") or {}
            if funder.get("address") and not funder.get("intermediary"):  # a known service needs no profile
                collect_funder(client, bundle, funder["address"])
            bundles.append(bundle)
            results.append(analyze(bundle, registry))
            if len(wanted) > 1:  # deals only for links between the offer's wallets (~20 requests per wallet)
                deal_results.append(wallet_deals.deals(wallet_deals.collect(client, address), registry))
    finally:
        if own:
            client.close()
    if response_format == "concise":
        results = [concise(r) for r in results]
    found = links(bundles) + wallet_deals.links(deal_results, set(wanted)) if len(bundles) > 1 else []
    return {"wallets": results, "links": found, "paid_cycles": wallet_deals.paid_cycles(found),
            "round_trips": {d["wallet"]: d["round_trips"] for d in deal_results if d["round_trips"]["detected"]},
            "links_note": "только в просмотренных данных: первые и последние транзакции и действия каждого кошелька;"
                          f" сделки с NFT — в последних {wallet_deals.WINDOW} действиях каждого кошелька",
            "errors": [f"{d['wallet']}: {e}" for d in deal_results for e in d["errors"]]}


def get_trader_profile(address: str, *, response_format: str = "concise", client: ToncenterClient | None = None) -> dict:
    """Trader profile by NFT deals (spec 04, § 6 Ж; ADR-0073: a separate question, a separate call).
    17-22 requests for a quiet wallet, ~86 and ~20 s for an active trader (2026-11-13).
    response_format: "concise" (default: totals and 3 best / 3 worst trades) or "detailed" (every trade)."""
    if response_format not in FORMATS:
        return {"errors": [f"response_format must be one of {FORMATS}, got {response_format!r}"]}
    try:
        wallet = normalize(address)
    except AddressError as exc:
        return {"errors": [f"invalid address: {exc}"]}
    full = _profile_of(wallet, client)
    return full if response_format == "detailed" else concise_profile(full)


def _profile_of(wallet: str, client: ToncenterClient | None) -> dict:
    from .profile import profile

    own = client is None
    client = client or ToncenterClient()
    try:
        result = wallet_deals.deals(wallet_deals.collect(client, wallet), load_registry())
    finally:
        if own:
            client.close()
    return {**profile(result), "errors": result["errors"]}
