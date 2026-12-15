"""All deals of one NFT from data already fetched: purchases, escrow deals, swaps.

Shared by the NFT history (one NFT) and the wallet (each NFT the wallet
touched) so both count deals the same way (ADR-0073: logic by subject,
tools by question). Moved out of nft_history/analyze.py unchanged; the
101-NFT dataset gives the same result before and after the move.

`Context` holds what is fetched once for many NFTs: who is a wallet, contract
codes at deal time, escrow data, money flows of settlement traces. `of_nft`
takes one NFT's ownership changes (already in mena_agent.chain words, auction
wins included) and its listings. Pure: no network.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from mena_agent.chain import marketapp_data, toncenter as tc
from mena_agent.chain.escrow_data import EscrowTerms
from mena_agent.chain.escrow_data import terms as escrow_terms
from mena_agent.registry import CollectionEntry, Registry

from . import contracts as contract_kind
from . import deals


@dataclass(frozen=True)
class Context:
    registry: Registry
    account_states: dict[str, tc.Account]
    kinds: dict[str, bool | None]  # True wallet, False contract, None not deployed
    contract_txs: dict | None = None  # transactions of deal contracts (code at deal time); None = not fetched
    escrow_data: dict = field(default_factory=dict)  # raw data of current escrows, by upper-case address
    trace_flows: dict[str, list[dict]] = field(default_factory=dict)  # trace_id -> tc.flows(trace)
    jetton_meta: dict = field(default_factory=dict)

    def describe(self, address: str, lt: int) -> dict | None:
        """Which contract `address` was at the deal; None if it is a wallet."""
        if self.kinds.get(address) is True:
            return None
        if self.contract_txs is not None and address.upper() in self.contract_txs:
            return contract_kind.by_code(tc.code_at(self.contract_txs, address, lt), "код на момент сделки",
                                         self.registry)
        acc = self.account_states.get(address)
        return contract_kind.by_code(acc.code_hash if acc else None, "текущий или последний код контракта",
                                     self.registry)

    def terms_of(self, address: str) -> EscrowTerms | None:
        """The escrow's own data (fee wallet, supervisor); None if not fetched or not readable."""
        acc = self.account_states.get(address)
        code = self.registry.escrow_codes.get(acc.code_hash) if acc else None
        if code is None:
            return None
        boc = self.escrow_data.get(address.upper())
        if code.data_layout in marketapp_data.SWAP_LAYOUTS:
            parsed = marketapp_data.swap_details(boc, code.data_layout)
            if not parsed:
                return None
            return EscrowTerms(
                owner1=parsed.side1.owner,
                owner2=parsed.side2.owner,
                fee_wallet=parsed.fee_wallet,
                supervisor=None,
            )
        return escrow_terms(boc, supervised=code.supervised)

    def code_of(self, address: str) -> str | None:
        acc = self.account_states.get(address)
        return acc.code_hash if acc else None

    def decimals_of(self, master: str) -> int:
        return tc.jetton_decimals(self.jetton_meta, master)


@dataclass(frozen=True)
class NftDeals:
    contracts: dict[str, dict]  # sale contracts from listings
    purchases: list[dict]  # through a marketplace sale contract or auction
    escrow_deals: list[dict]  # sales and swaps through an intermediate contract
    returned: list[dict]  # the NFT came back from an escrow to the one who put it in
    by_supervisor: list[dict]  # the escrow's supervisor took the NFT
    sales: list[dict]  # payment seen (ADR-0063)
    owner_changes: list[dict]  # went to a new owner through a contract, no payment seen
    swaps: list[dict]


def of_nft(
    nft: str, transfers: list[dict], listings: list[dict], auctions: list[dict],
    collection_entry: CollectionEntry | None, ctx: Context,
) -> NftDeals:
    """`transfers` sorted by (lt, action_id), all of this one NFT: escrow deals pair a deposit
    with a later release, so transfers of different NFTs must not be mixed."""
    contracts = deals.sale_contracts(listings)
    purchases = [
        deals.purchase(t, auctions, contracts, collection_entry, ctx.registry, ctx.describe)
        for t in transfers
        if t["is_purchase"] or deals.is_unlabeled_sale(t, contracts)
    ]
    escrow_deals, returned, by_supervisor = deals.escrow_deals(
        transfers, ctx.kinds, ctx.trace_flows,
        code_of=ctx.code_of, decimals_of=ctx.decimals_of,
        registry=ctx.registry, nft=nft, contracts=contracts, describe=ctx.describe, terms_of=ctx.terms_of,
    )
    found = sorted(purchases + [d for d in escrow_deals if d["kind"] == "sale"], key=lambda s: s["lt"])
    return NftDeals(
        contracts=contracts,
        purchases=purchases,
        escrow_deals=escrow_deals,
        returned=returned,
        by_supervisor=by_supervisor,
        sales=[d for d in found if deals.payment_proven(d)],
        owner_changes=[{**d, "kind": "owner_change"} for d in found if not deals.payment_proven(d)],
        swaps=[d for d in escrow_deals if d["kind"] == "swap"],
    )
