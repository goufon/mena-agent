"""Translator for Getgems open-code NftOffer ("Make Offer") contracts (v1, v1r3, v1r3_2026).

Layouts verified against github.com/getgems-io/nft-contracts (nft-offer.fc, nft-offer-v1r3.fc)
and live mainnet contracts EQCDN-4tPic3cs2aJKHk0NaTFOqYo2QHaWELxaP8gK_z1I0f (v1r3) and
EQCssIEoM87zXRhA1k4KsMkUoeOW2dV4jhT-7pCG8AkEcz6r (v1r3_2026, 2026-12-10):
- v1:
    root: is_complete(1), created_at(32), finish_at(32), marketplace, nft, offer_owner,
          full_price(coins), can_deploy(1), ^fees_cell
- v1r3 / v1r3_2026:
    root: is_complete(1), created_at(32), finish_at(32), swap_at(32), marketplace, nft,
          offer_owner, full_price(coins), can_deploy(1), ^fees_cell
- fees_cell (both):
    marketplace_fee_address, fee_factor(32), fee_base(32),
    royalty_address, royalty_factor(32), royalty_base(32)

Pure function, no network. Any parse error returns None.
"""

from __future__ import annotations

from fractions import Fraction
from typing import NamedTuple

from pytoniq_core import Cell

VERSIONS = ("v1", "v1r3", "v1r3_2026")


class OfferDetails(NamedTuple):
    complete: bool
    created_at: int
    finish_at: int
    swap_at: int
    marketplace: str | None
    nft: str | None
    buyer: str | None
    price_nano: int
    fee_wallet: str | None
    fee_percent: Fraction | None
    royalty_address: str | None
    royalty_percent: Fraction | None


def _raw(address) -> str | None:
    return f"{address.wc}:{address.hash_part.hex()}" if address is not None else None


def _pct(factor: int, base: int) -> Fraction | None:
    if base <= 0:
        return None
    return Fraction(factor * 100, base)


def details(data_boc: str | None, version: str) -> OfferDetails | None:
    if not data_boc or version not in VERSIONS:
        return None
    try:
        s = Cell.one_from_boc(data_boc).begin_parse()
        complete = bool(s.load_bit())
        created_at = s.load_uint(32)
        finish_at = s.load_uint(32)
        swap_at = s.load_uint(32) if version != "v1" else 0
        marketplace = _raw(s.load_address())
        nft = _raw(s.load_address())
        buyer = _raw(s.load_address())
        price_nano = s.load_coins()
        if s.remaining_bits:
            s.load_bit()  # can_deploy
        if s.remaining_bits:
            return None
        fees = s.load_ref().begin_parse()
        fee_wallet = _raw(fees.load_address())
        fee_factor, fee_base = fees.load_uint(32), fees.load_uint(32)
        royalty_addr = _raw(fees.load_address())
        roy_factor, roy_base = fees.load_uint(32), fees.load_uint(32)
        if fees.remaining_bits:
            return None
        return OfferDetails(
            complete=complete,
            created_at=created_at,
            finish_at=finish_at,
            swap_at=swap_at,
            marketplace=marketplace,
            nft=nft,
            buyer=buyer,
            price_nano=price_nano,
            fee_wallet=fee_wallet,
            fee_percent=_pct(fee_factor, fee_base),
            royalty_address=royalty_addr,
            royalty_percent=_pct(roy_factor, roy_base),
        )
    except Exception:
        return None
