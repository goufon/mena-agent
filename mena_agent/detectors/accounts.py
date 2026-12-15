"""Who is this address: a wallet, a contract, or unknown — and why."""

from __future__ import annotations

from dataclasses import dataclass

from mena_agent.chain.toncenter import Account
from mena_agent.registry import Registry


@dataclass(frozen=True)
class AccountKind:
    is_wallet: bool | None  # True wallet, False contract, None cannot tell (not deployed)
    reason: str


def classify(accounts: dict[str, Account], registry: Registry) -> dict[str, AccountKind]:
    """Addresses that cannot be classified are left OUT, so the caller sees a
    data gap instead of a silent guess.

    A deleted account is judged by the code it had: a known escrow code (or a
    code known only as "a contract") from our registry, or the same code as a LIVE account Toncenter already
    classified in the same data (same code = same kind of account). A
    deleted wallet must not silently drop out of the owners.
    """
    out = {}
    live_kind: dict[str, tuple[bool, str]] = {}
    for address, acc in accounts.items():
        if acc.status == "wallet":
            out[address] = AccountKind(True, "код аккаунта — код кошелька")
        elif acc.status == "contract":
            out[address] = AccountKind(False, "у аккаунта код, но не кошелька")
        elif acc.status == "undeployed":
            out[address] = AccountKind(None, "у аккаунта ещё нет кода: кошелёк или контракт — не определить")
        if acc.status in ("wallet", "contract") and acc.code_hash:
            live_kind.setdefault(acc.code_hash, (acc.status == "wallet", address))
    for address, acc in accounts.items():
        if acc.status != "deleted" or not acc.code_hash:
            continue
        if acc.code_hash in registry.escrow_codes or acc.code_hash in registry.contract_only_codes:
            out[address] = AccountKind(False, "аккаунт удалён; его прежний код — код контракта из нашего реестра")
        elif acc.code_hash in live_kind:
            is_wallet, twin = live_kind[acc.code_hash]
            what = "кошелька" if is_wallet else "контракта"
            out[address] = AccountKind(is_wallet, f"аккаунт удалён; его прежний код совпадает с кодом живого {what} {twin}")
    return out
