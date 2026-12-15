"""What was the deal: sale, swap, or a listing that ended without a sale.

Input: one NFT's ownership changes, listings, account kinds and money
flows (all in mena_agent.chain words). Output: deal records, each with
its marketplace verdict and how it was determined.
"""

from __future__ import annotations

from collections import Counter
from typing import Callable

from mena_agent.chain.escrow_data import EscrowTerms
from mena_agent.chain.units import GRAM, GRAM_DECIMALS, amount, iso_time
from mena_agent.registry import CollectionEntry, Registry

from . import contracts as contract_kind
from . import marketplace

# describe(address, lt) -> contract info, or None if the address is a wallet
Describe = Callable[[str, int], dict | None]


# ADR-0063: GRAM the seller got back from an intermediate contract above this is a payment;
# below it may be only the returned gas (~0.05 GRAM seen). Lowest real payment in dataset v3: 1 GRAM.
MIN_GRAM_PAYMENT = 5 * 10**8  # 0.5 GRAM
SALE_CODE_TYPES = {"fixprice_sale"}  # sale contracts whose code hands the NFT over only after full payment


def payment_proven(deal: dict) -> bool:
    """ADR-0063: a sale only with a payment we can see; anything else is an owner change.

    - marketplace purchase: the price comes from the purchase or the winning auction bid
      (the contract took GRAM, then sent the NFT on); restored from a listing — only if
      the sale contract's code is known to release the NFT after full payment;
    - through an intermediate contract: jettons to the seller, or GRAM above the gas level.
    """
    payment = deal.get("payment") or []
    if "via_contract" not in deal:
        if not payment:
            return False
        if deal.get("restored_from_listing"):
            contract = deal.get("contract") or {}
            return bool(contract.get("known")) and contract.get("type") in SALE_CODE_TYPES
        return True
    return any(p["currency"] != GRAM or int(p["minimal_units"]) > MIN_GRAM_PAYMENT for p in payment)


def sale_contracts(listings: list[dict]) -> dict[str, dict]:
    """Sale / auction contract -> the listing that created it."""
    return {c: listing for listing in listings for c in listing["contracts"]}


def is_unlabeled_sale(t: dict, contracts: dict[str, dict]) -> bool:
    """NFT left a sale contract to someone other than who listed it, but Toncenter
    did not flag a purchase (seen 2026-11-01 on a Marketapp sale: buyer paid,
    seller got paid, NFT moved). That is a sale; going back to the lister is a cancel."""
    listing = contracts.get(t["from"])
    return (
        listing is not None and not t["is_purchase"]
        and t["to"] not in contracts and t["to"] != listing["lister"]
    )


def is_cancelled_listing(t: dict, contracts: dict[str, dict]) -> bool:
    """The listing ended without a sale: the NFT went back to who listed it."""
    listing = contracts.get(t["from"])
    return listing is not None and not t["is_purchase"] and t["to"] == listing["lister"]


def purchase(
    t: dict, auctions: list[dict], contracts: dict[str, dict],
    collection: CollectionEntry | None, registry: Registry, describe: Describe | None = None,
) -> dict:
    """A sale on a marketplace (flagged by Toncenter, or restored by the listing)."""
    seller = t["real_from"] or t["from"]
    price = int(t["price"]) if t["price"] is not None else None
    listing = contracts.get(t["from"])
    purchased_exact = bool(listing is not None and listing.get("purchased_price_exact"))
    restored = not t["is_purchase"] and t.get("restored_from") != "auction_bid" and not purchased_exact
    if listing is not None:
        seller = t["real_from"] or listing["lister"] or seller
        if price is None and listing["full_price"] is not None:
            price = listing["full_price"]  # the price the NFT was listed for
    verdict = marketplace.of_sale(t, seller, listing, auctions, collection, registry)
    how = verdict.how
    if t.get("restored_from") == "auction_bid":
        how += "; смена владельца восстановлена по выигравшей ставке аукциона, цена — эта ставка"
    elif purchased_exact:
        how += "; цена подтверждена действием nft_fixed_sale_purchase (включая комиссию контракта)"
    elif restored:
        how += "; Toncenter не пометил покупку — продажа восстановлена по выставлению, цена из выставления"
    royalty_nano = int(t["royalty"]) if t["royalty"] else (
        int(listing["fee_amount"]) if (listing is not None and listing.get("purchased_price_exact") and listing.get("fee_amount")) else 0
    )
    sale = {
        "lt": t["lt"],
        "time": iso_time(t["utime"]),
        "kind": "sale",
        "seller": seller,
        "buyer": t["to"],
        "marketplace": verdict.marketplace,
        "marketplace_source": how,
        "payment": [amount(GRAM, price, GRAM_DECIMALS, exact=True)] if price is not None else [],
        "exact": price is not None,
        "royalty_nano": royalty_nano,
        "trace_id": t["trace_id"],
    }
    if restored:
        sale["restored_from_listing"] = True
    if describe is not None:
        info = describe(t["from"], t["lt"]) if t["from"] else None
        if info is None:  # the NFT left a wallet, not a contract
            in_nft = listing is None and seller and marketplace.started_auction(seller, auctions, t["lt"])
            info = contract_kind.auction_in_nft() if in_nft else contract_kind.none_used()
        sale["contract"] = info
    return sale


def auction_wins(
    transfers: list[dict], auctions: list[dict], bids: list[dict],
    first_holder: str | None, current_owner: str | None,
) -> list[dict]:
    """Ownership changes that Toncenter has no action for: a Fragment auction
    won by a bid (instant buy-out, or finished by an external message).

    Where the chain breaks (A held it, next B passes it on, or B owns it now),
    and A started an auction, and B made a successful bid after that start
    and before B passed it on (same lt allowed: auction started and bought out in
    one transaction, seen 2026-11-02) — A -> B is restored as a purchase at B's last
    such bid. Anything else stays a break (the invariant reports it).
    """
    links = [(None, first_holder)] + [(t, t["to"]) for t in transfers]
    restored = []
    for i, (prev, holder) in enumerate(links):
        nxt = transfers[i] if i < len(transfers) else None
        new_owner = nxt["from"] if nxt else current_owner
        if not holder or not new_owner or holder == new_owner:
            continue
        after = prev["lt"] if prev else -1
        before = nxt["lt"] if nxt else float("inf")
        started = [a for a in auctions if a["seller"] == holder and after < a["lt"] < before]
        if not started:
            continue
        won = [b for b in bids if b["bidder"] == new_owner and min(a["lt"] for a in started) <= b["lt"] < before]
        if not won:
            continue
        bid = max(won, key=lambda b: b["lt"])
        restored.append({
            "action_id": f"auction:{bid['action_id']}",
            "trace_id": bid["trace_id"],
            "lt": bid["lt"],
            "utime": bid["utime"],
            "from": holder,
            "to": new_owner,
            "real_from": None,
            "is_purchase": True,
            "price": bid["amount"],
            "payout": None,
            "royalty": None,
            "marketplace": None,
            "comment": None,
            "restored_from": "auction_bid",
        })
    return restored


def escrow_deals(
    transfers: list[dict], kinds: dict[str, bool | None], trace_flows: dict[str, list[dict]],
    code_of: Callable[[str], str | None], decimals_of: Callable[[str], int],
    registry: Registry, nft: str, contracts: dict[str, dict], describe: Describe | None = None,
    terms_of: Callable[[str], EscrowTerms | None] = lambda _: None,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Deals through an intermediate contract (Mena escrow and alike).

    The NFT goes wallet A -> contract E, later E -> wallet B. If B != A it is
    a deal; what A got back is in the trace where E released the NFT.
    If B is the escrow's supervisor (its data, or a supervisor from our
    registry) it is not a deal: the supervisor used its emergency powers.
    Returns (deals, transfers where the NFT simply came back to A,
    supervisor actions).
    """
    deals, returned, by_supervisor = [], [], []
    last_deposit: dict[str, dict] = {}
    for t in transfers:
        if t["to"] in contracts or t["from"] in contracts:
            continue  # marketplace listing, not an escrow deal
        if t["to"] and kinds.get(t["to"]) is False:
            last_deposit[t["to"]] = t
            continue
        if t["is_purchase"] or not t["from"] or kinds.get(t["from"]) is not False:
            continue
        escrow, buyer = t["from"], t["to"]
        deposit = last_deposit.get(escrow)
        factory = registry.factories.get(deposit["from"]) if deposit and deposit["from"] else None
        if factory is not None and factory.confirmed:
            # a marketplace deployer passed the NFT on to the deal contract it created (Marketapp deals,
            # 2026-11-11): the person is who sent it to the deployer
            deposit = last_deposit.get(deposit["from"])
        if deposit is None or not deposit["from"]:
            continue
        seller = deposit["from"]
        if kinds.get(seller) is not True:
            continue  # passed on by another contract (chains of disposable contracts): not a deal by a person
        if seller == buyer:
            returned.append(t)
            continue
        terms = terms_of(escrow)
        if buyer in registry.supervisors or (terms is not None and buyer == terms.supervisor):
            sup = registry.supervisors.get(buyer)
            by_supervisor.append({
                "lt": t["lt"], "time": iso_time(t["utime"]), "from_owner": seller, "supervisor": buyer,
                "supervisor_of": sup.marketplace if sup is not None and sup.confirmed else None,
                "via_contract": escrow, "trace_id": t["trace_id"],
            })
            continue

        flows = trace_flows.get(t["trace_id"], [])
        got_nfts, payment = received(flows, escrow, seller, nft, decimals_of)
        paid_to = frozenset(f["to"] for f in flows if f["from"] == escrow and f["kind"] == "gram")
        verdict = marketplace.by_escrow_code(code_of(escrow), terms, registry, paid_to)
        deals.append(
            {
                "lt": t["lt"],
                "time": iso_time(t["utime"]),
                "kind": "swap" if got_nfts else "sale",
                "seller": seller,
                "buyer": buyer,
                "marketplace": verdict.marketplace,
                "marketplace_source": verdict.how,
                "via_contract": escrow,
                "received_nfts": got_nfts,
                "payment": payment,
                "exact": all(p["exact"] for p in payment) and bool(payment),
                "trace_id": t["trace_id"],
            }
        )
        if describe is not None:
            deals[-1]["contract"] = describe(escrow, t["lt"]) or contract_kind.none_used()
    return deals, returned, by_supervisor


def received(
    flows: list[dict], escrow: str, seller: str, nft: str, decimals_of: Callable[[str], int]
) -> tuple[list[str], list[dict]]:
    """What the seller got from the escrow: other NFTs, jettons, GRAM."""
    nfts, jettons, gram = [], Counter(), 0
    for f in flows:
        if f["from"] != escrow or f["to"] != seller:
            continue
        if f["kind"] == "nft":
            if f["item"] != nft:
                nfts.append(f["item"])
        elif f["kind"] == "jetton":
            jettons[f["asset"]] += f["amount"]
        else:
            gram += f["amount"]
    payment = [amount(m, v, decimals_of(m), exact=True) for m, v in sorted(jettons.items())]
    if gram:
        # The escrow also returns unused gas in the same trace, so this is an upper bound, not the price.
        payment.append(amount(GRAM, gram, GRAM_DECIMALS, exact=False))
    return sorted(nfts), payment
