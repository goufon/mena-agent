"""Which contract was used in a deal — by its code, with evidence.

Code says WHAT program the contract runs ("Getgems fix-price sale v4r1"),
not WHOSE it is: open code is reused by many marketplaces (seen 2026-11-02:
the same sale code with Getgems, Marketapp and three unknown fee wallets).
So this answer never names a marketplace; that is marketplace.py's job.
"""

from __future__ import annotations

from mena_agent.registry import Registry

UNKNOWN_CODE = "контракт с неизвестным кодом"


def by_code(code_hash: str | None, how: str, registry: Registry) -> dict:
    """how: where the code hash came from (at the deal / current)."""
    if not code_hash:
        return {"known": False, "code_hash": None, "note": "код контракта не получен"}
    code = registry.contract_codes.get(code_hash)
    if code is not None:
        return {
            "known": True, "type": code.type, "family": code.family, "name": code.name,
            "version": code.version, "code_hash": code_hash,
            "how": f"{how}; хеш совпал с опубликованным кодом ({code.name} {code.version})",
            "confirmed": code.confirmed,
        }
    escrow = registry.escrow_codes.get(code_hash)
    if escrow is not None:
        return {
            "known": True, "type": "escrow", "family": f"код эскроу {escrow.marketplace} (наш реестр)",
            "name": escrow.name, "version": escrow.version, "code_hash": code_hash,
            "how": f"{how}; хеш есть в реестре кодов эскроу", "confirmed": escrow.confirmed,
        }
    return {"known": False, "code_hash": code_hash, "note": UNKNOWN_CODE, "how": how}


def auction_in_nft() -> dict:
    """Telegram items (usernames, numbers, gifts) carry the auction inside the NFT."""
    return {
        "known": True, "type": "auction_in_nft", "family": "аукцион встроен в NFT (предметы Telegram)",
        "name": None, "version": None, "code_hash": None,
        "how": "продавец запустил аукцион в самом NFT; отдельного контракта продажи нет",
        "confirmed": True,
    }


def none_used() -> dict:
    return {"known": False, "code_hash": None, "note": "сделка без контракта продажи (NFT ушёл от кошелька)"}
