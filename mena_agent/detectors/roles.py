"""What role an address plays — the one place that decides it (ADR-0071).

Every tool asks here, so the same address is never «a seller» in one answer
and «a marketplace» in another. Three wrong calls in one day (2026-11-10:
a Fragment highload wallet read as a marketplace contract, a Getgems deployer
read as a seller, a wash ring nearly read as withdrawals) came from deciding
roles in place, by guess.

Rules:
- only CONFIRMED registry entries give a name; a candidate is said as a
  candidate and the address keeps its plain role;
- code says WHAT program a contract runs, not WHOSE it is (open code is reused);
- what cannot be established is said as such: «неизвестный контракт», never a guess;
- an intermediary (sale contract, escrow, gateway, deployer, exchange) is not a
  link between people (spec 04, rule 6) — `intermediary` tells the caller so.

Pure function over data the tool already has: no extra API requests.
"""

from __future__ import annotations

from dataclasses import dataclass

from mena_agent.chain.toncenter import BURN_ADDRESS, Account
from mena_agent.detectors import marketplace
from mena_agent.detectors.accounts import AccountKind
from mena_agent.registry import Registry

WALLET_TEXT = "кошелёк"  # the role text of a wallet: labels show these addresses as UQ…, the rest as EQ…


@dataclass(frozen=True)
class Role:
    kind: str  # burn | collection | gift_gateway | exchange | marketplace_fee | marketplace_deployer | escrow_supervisor
    #            | sale_contract | escrow | known_contract | contract | wallet | not_deployed | no_data
    text: str  # short, for the card and the model
    intermediary: bool  # passes assets between people; not a link between them
    evidence: str  # how it was established

    def public(self, address: str) -> dict:
        return {"address": address, "role": self.text, "kind": self.kind, "evidence": self.evidence}


def of(
    address: str, account: Account | None, kind: AccountKind | None, registry: Registry,
    sale_contracts: dict[str, dict] | None = None, collection: str | None = None,
) -> Role:
    """account: its state (code); kind: wallet or contract (accounts.classify), None if unknown;
    sale_contracts: sale / auction contract -> the listing that deployed it (deals.sale_contracts);
    collection: the collection of the NFT being looked at, if any."""
    notes: list[str] = []

    if address == BURN_ADDRESS:
        return Role("burn", "адрес сожжения", False, "нулевой адрес: ключа от него нет ни у кого")

    if collection and address == collection:
        entry = registry.collection(address)
        return Role("collection", "коллекция этого NFT", True,
                    f"адрес коллекции из данных NFT; в нашем реестре — {'да, ' + entry.name if entry else 'нет'}")

    if (name := registry.gift_gateways.get(address)) is not None:
        return Role("gift_gateway", f"шлюз подарков Telegram ({name})", True, "адрес в нашем реестре шлюзов, подтверждён")

    exchange = registry.exchanges.get(address)
    if exchange is not None and exchange.confirmed:
        return Role("exchange", f"биржа или кастодиальный сервис ({exchange.name})", True, f"адрес в нашем реестре бирж; {exchange.source}")
    if exchange is not None:
        notes.append(f"кандидат в биржи ({exchange.name}, список Tonkeeper), не подтверждён")

    for entries, role_kind, words in (
        (registry.fee_wallets, "marketplace_fee", "кошелёк комиссии площадки"),
        (registry.factories, "marketplace_deployer", "деплоер площадки"),
        (registry.supervisors, "escrow_supervisor", "супервизор эскроу площадки"),
    ):
        entry = entries.get(address)
        if entry is not None and entry.confirmed:
            return Role(role_kind, f"{words} {entry.marketplace}", True, f"адрес в нашем реестре площадок ({entry.marketplace}), подтверждён")
        if entry is not None and getattr(entry, "likely", False):
            return Role(role_kind, f"{words}, вероятно {entry.marketplace} (не подтверждено)", True,
                        f"адрес в нашем реестре площадок: вероятно {entry.marketplace}, не подтверждён")
        if entry is not None:
            notes.append(f"кандидат: {words} {entry.marketplace}, не подтверждён")

    listing = (sale_contracts or {}).get(address)
    if listing is not None:
        verdict = marketplace.by_listing(listing, registry)
        where = "" if verdict.marketplace == marketplace.UNKNOWN else f" {verdict.marketplace}"
        return Role("sale_contract", f"контракт продажи{where}", True,
                    _join(["NFT выставили на продажу через этот контракт", verdict.how, *notes]))

    code = account.code_hash if account else None
    if code in registry.escrow_codes:
        escrow = registry.escrow_codes[code]
        whose = f"код из реестра ({escrow.marketplace})" if escrow.confirmed else "код — кандидат в реестре"
        return Role("escrow", "контракт-посредник (эскроу)", True,
                    _join([f"{whose}; чей это контракт — по его данным, не по коду", *notes]))
    if code in registry.contract_codes:
        c = registry.contract_codes[code]
        return Role("known_contract", f"контракт: {c.name} {c.version}",
                    c.type in ("fixprice_sale", "bundle_sale", "auction", "offer", "collection_offer", "nft_swap", "escrow"),
                    _join([f"код совпал с опубликованным ({c.family}); код не говорит, чей это контракт", *notes]))
    if code in registry.contract_only_codes:
        return Role("contract", "контракт (код из реестра, без подробностей)", True,
                    _join(["код в нашем списке «это контракт»; подробнее о нём не говорим", *notes]))

    if kind is None:
        return Role("no_data", "нет данных об адресе", False, _join(["состояние аккаунта не получено", *notes]))
    if kind.is_wallet is True:
        return Role("wallet", WALLET_TEXT, False, _join([kind.reason, *notes]))
    if kind.is_wallet is False:
        return Role("contract", "неизвестный контракт", False,
                    _join([kind.reason, "код не из нашего реестра: что он делает, не знаем", *notes]))
    return Role("not_deployed", "кошелёк или контракт — не определить", False, _join([kind.reason, *notes]))


def _join(parts: list[str]) -> str:
    return "; ".join(p for p in parts if p)
