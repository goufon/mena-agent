"""Where did a deal happen — and how we know (spec 01, "площадка").

Order of evidence for a sale, strongest first:
Toncenter label -> fee wallet or factory of the listing in our registry ->
the seller started a Fragment auction -> primary sale of a known collection
-> unknown. Only CONFIRMED registry entries give a name (owner's decision
2026-11-02): the contract code is open and proves nothing about whose
marketplace it was — that is said separately (contracts.py).
For a deal through an intermediate contract: its code is a current version
in our registry AND its own data names a confirmed fee wallet and (for
supervised versions) a confirmed supervisor of the same marketplace. The
code alone is not enough: users deploy escrows and choose the data, so a
copy can carry anyone's supervisor — who can take every asset (ADR-0009,
contract source read 2026-11-03).
A registry entry that is only a candidate never gives a name. A candidate
with strong evidence (`likely`) gives a hedged one: «вероятно Getgems (не
подтверждено)» — the same hedge for a deal through a contract of unknown code
whose fee went to a confirmed fee wallet (owner 2026-11-11: «так мы точно не
соврём»).
"""

from __future__ import annotations

from typing import NamedTuple

from mena_agent.chain.escrow_data import EscrowTerms
from mena_agent.registry import CollectionEntry, Registry

UNKNOWN = "не определена"


def likely(marketplace: str) -> str:
    return f"вероятно {marketplace} (не подтверждено)"


class Verdict(NamedTuple):
    marketplace: str
    how: str


def of_sale(
    t: dict, seller: str | None, listing: dict | None, auctions: list[dict],
    collection: CollectionEntry | None, registry: Registry,
) -> Verdict:
    """t: ownership change (chain.toncenter); listing: the one it left, if any;
    auctions: Fragment auction starts of this NFT."""
    if t["marketplace"]:
        return Verdict(str(t["marketplace"]), "метка Toncenter")
    if listing is not None:
        return by_listing(listing, registry)
    if seller:
        if started_auction(seller, auctions, t["lt"]):
            return Verdict("Fragment", "продавец выставил NFT на аукцион Fragment перед продажей")
    elif collection is not None and collection.primary_market:
        return Verdict(collection.primary_market, f"первичная продажа коллекции «{collection.name}» из нашего реестра")
    return Verdict(UNKNOWN, "площадку определить не удалось")


def started_auction(seller: str, auctions: list[dict], lt: int) -> bool:
    # <=: an auction can be started and bought out in one transaction
    return any(a["seller"] == seller and a["lt"] <= lt for a in auctions)


def by_listing(listing: dict, registry: Registry) -> Verdict:
    """Fee wallet first, then the factory (listing_address) that deployed the sale contract."""
    verdict = by_fee_wallet(listing["fee_wallet"], registry)
    if verdict.marketplace != UNKNOWN and not verdict.marketplace.startswith("вероятно"):
        return verdict  # a confirmed fee wallet
    factory = registry.factories.get(listing.get("factory")) if listing.get("factory") else None
    if factory is not None and factory.confirmed:
        return Verdict(factory.marketplace, f"контракт продажи создан заводом {factory.marketplace} из нашего реестра")
    if verdict.marketplace != UNKNOWN:
        return verdict  # a likely fee wallet: weaker than a confirmed factory, stronger than a candidate one
    if factory is not None:
        return Verdict(UNKNOWN, f"{verdict.how}; завод {listing['factory']} — кандидат {factory.marketplace}, ещё не подтверждён")
    return verdict


def by_fee_wallet(fee: str | None, registry: Registry) -> Verdict:
    wallet = registry.fee_wallets.get(fee) if fee else None
    if wallet is not None and wallet.confirmed:
        return Verdict(wallet.marketplace, f"комиссия при выставлении ушла на адрес {wallet.marketplace} из нашего реестра")
    if wallet is not None and wallet.likely:
        return Verdict(likely(wallet.marketplace),
                       f"комиссия при выставлении ушла на {fee} — вероятно кошелёк {wallet.marketplace}, не подтверждён")
    if wallet is not None:
        return Verdict(UNKNOWN, f"комиссия при выставлении ушла на {fee} — кандидат {wallet.marketplace}, ещё не подтверждён")
    return Verdict(UNKNOWN, f"продано через контракт продаж; комиссия при выставлении ушла на неизвестный адрес {fee}")


def by_escrow_code(
    code_hash: str | None, terms: EscrowTerms | None, registry: Registry, paid_to: frozenset[str] = frozenset(),
) -> Verdict:
    """terms: the escrow's own data (fee wallet, supervisor) — set by whoever deployed it;
    paid_to: who got GRAM from the escrow in the settlement (for codes whose data we cannot read)."""
    code = registry.escrow_codes.get(code_hash)
    if code is None:
        # old codes we know only as «a contract»: the owner decided not to name their marketplace
        fee = None if code_hash in registry.contract_only_codes else _fee_wallet_paid(registry, paid_to)
        if fee is not None:
            return Verdict(likely(fee.marketplace), "сделка через контракт-посредник с неизвестным кодом; комиссия ушла на "
                           f"{'подтверждённый' if fee.confirmed else 'вероятный'} кошелёк {fee.marketplace}")
        return Verdict(UNKNOWN, "сделка через контракт-посредник с неизвестным кодом")
    if not code.confirmed:
        return Verdict(UNKNOWN, f"код посредника — кандидат {code.marketplace}, ещё не подтверждён в реестре")
    m = code.marketplace
    if not code.supervised and terms is None:
        # data unreadable or absent (historical snapshot / deleted contract): the fee paid in this very deal is the evidence (2026-11-11)
        if any(_ours(registry.fee_wallets, a, m) for a in paid_to):
            return Verdict(m, f"код посредника {m}, комиссия в сделке ушла на кошелёк {m} из нашего реестра")
        if code.data_layout is None:
            return Verdict(UNKNOWN, f"код посредника {m}, но комиссии на кошелёк {m} в сделке не видно")
    if terms is None:
        return Verdict(UNKNOWN, f"код посредника {m}, но его данные не прочитаны: кому комиссия и кто супервизор — неизвестно")
    if not _ours(registry.fee_wallets, terms.fee_wallet, m):
        return Verdict(UNKNOWN, f"код посредника {m}, но комиссия в его данных идёт не на кошелёк {m}")
    if code.supervised and not _ours(registry.supervisors, terms.supervisor, m):
        return Verdict(UNKNOWN, f"код посредника {m}, но супервизор не {m}: он может забрать все активы сделки")
    return Verdict(m, f"код посредника, комиссия{' и супервизор' if code.supervised else ''} {m} из нашего реестра")


def _fee_wallet_paid(registry: Registry, paid_to: frozenset[str]):
    """A confirmed or likely fee wallet among who got GRAM in the deal; one marketplace only, else None."""
    found = {registry.fee_wallets[a] for a in paid_to if a in registry.fee_wallets
             and (registry.fee_wallets[a].confirmed or registry.fee_wallets[a].likely)}
    if len({f.marketplace for f in found}) != 1:
        return None
    return max(found, key=lambda f: f.confirmed)


def _ours(entries: dict, address: str | None, marketplace: str) -> bool:
    entry = entries.get(address) if address else None
    return entry is not None and entry.confirmed and entry.marketplace == marketplace
