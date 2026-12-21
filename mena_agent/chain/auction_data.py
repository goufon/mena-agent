"""Translator for Getgems open-code NFT auction contracts (NftAuction v2, v3r2, v3r3, v4r1).

Layouts verified against github.com/getgems-io/nft-contracts (2026-12-11):
- v2 / v3r2:
    root: end(1), activated(1), is_canceled(1), last_member, last_bid, last_bid_at(32),
          end_time(32), nft_owner, ^fees_cell, ^constant_cell
    fees_cell: mp_fee_addr, mp_fee_factor(32), mp_fee_base(32), royalty_addr, royalty_factor(32), royalty_base(32)
    constant_cell: sub_gas(32), mp_addr, min_bid, max_bid, min_step(coins), step_time(32), nft_addr, created_at(32)
- v3r3:
    root: end(1), is_canceled(1), last_member, last_bid, last_bid_at(32), end_time(32),
          nft_owner, last_query_id(64), mp_fee_factor(32), mp_fee_base(32), royalty_factor(32), royalty_base(32),
          ^fees_cell, ^constant_cell
    fees_cell: mp_fee_addr, royalty_addr
    constant_cell: mp_addr, min_bid, max_bid, min_step(uint7, %), step_time(17), nft_addr, created_at(32)
- v4r1:
    root: end(1), is_canceled(1), last_member, last_bid, last_bid_at(32), end_time(32),
          nft_owner, last_query_id(64), has_jetton_data(1), ^fees_cell, ^constant_cell, [^jt_cell]
    fees_cell: mp_fee_addr, royalty_addr, mp_fee_factor(32), mp_fee_base(32), royalty_factor(32), royalty_base(32)
    constant_cell: mp_addr, min_bid, max_bid, min_step(uint7, %), step_time(17), nft_addr, created_at(32)
    jt_cell (when has_jetton_data==1): jetton_wallet, jetton_master, ...

Pure function, no network. Any parse error returns None.
"""

from __future__ import annotations

from fractions import Fraction
from typing import NamedTuple

from pytoniq_core import Cell

VERSIONS = ("v2", "v3r2", "v3r3", "v4r1")


class AuctionDetails(NamedTuple):
    ended: bool
    canceled: bool
    activated: bool
    marketplace: str | None
    nft: str | None
    owner: str | None
    last_bid_nano: int
    last_bidder: str | None
    min_bid_nano: int
    max_bid_nano: int
    min_step: int
    min_step_is_percent: bool
    end_time: int
    created_at: int
    last_bid_at: int
    fee_wallet: str | None
    fee_percent: Fraction | None
    royalty_address: str | None
    royalty_percent: Fraction | None
    jetton_master: str | None = None
    jetton_wallet: str | None = None
    is_jetton_mode: bool = False
    is_broken_state: bool = False
    step_time: int = 0


def _raw(address) -> str | None:
    return f"{address.wc}:{address.hash_part.hex()}" if address is not None else None


def _pct(factor: int, base: int) -> Fraction | None:
    if base <= 0:
        return None
    return Fraction(factor * 100, base)


def details(data_boc: str | None, version: str) -> AuctionDetails | None:
    if not data_boc or version not in VERSIONS:
        return None
    try:
        s = Cell.one_from_boc(data_boc).begin_parse()
        ended = bool(s.load_bit())
        if version in ("v2", "v3r2"):
            activated = bool(s.load_bit())
            canceled = bool(s.load_bit())
            last_bidder = _raw(s.load_address())
            last_bid = s.load_coins()
            last_bid_at = s.load_uint(32)
            end_time = s.load_uint(32)
            owner = _raw(s.load_address())

            fees = s.load_ref().begin_parse()
            fee_wallet = _raw(fees.load_address())
            mp_factor, mp_base = fees.load_uint(32), fees.load_uint(32)
            royalty_addr = _raw(fees.load_address())
            roy_factor, roy_base = fees.load_uint(32), fees.load_uint(32)

            const = s.load_ref().begin_parse()
            const.load_int(32)  # sub_gas_price_from_bid
            marketplace = _raw(const.load_address())
            min_bid = const.load_coins()
            max_bid = const.load_coins()
            min_step = const.load_coins()
            step_time = const.load_uint(32)
            nft = _raw(const.load_address())
            created_at = const.load_uint(32)
            fee_pct, roy_pct = _pct(mp_factor, mp_base), _pct(roy_factor, roy_base)
            broken = bool(fee_pct is not None and roy_pct is not None and (fee_pct + roy_pct) >= 100)
            return AuctionDetails(
                ended=ended, canceled=canceled, activated=activated,
                marketplace=marketplace, nft=nft, owner=owner,
                last_bid_nano=last_bid, last_bidder=last_bidder,
                min_bid_nano=min_bid, max_bid_nano=max_bid,
                min_step=min_step, min_step_is_percent=False,
                end_time=end_time, created_at=created_at, last_bid_at=last_bid_at,
                fee_wallet=fee_wallet, fee_percent=fee_pct,
                royalty_address=royalty_addr, royalty_percent=roy_pct,
                is_broken_state=broken,
                step_time=step_time,
            )

        # v3r3 and v4r1
        canceled = bool(s.load_bit())
        last_bidder = _raw(s.load_address())
        last_bid = s.load_coins()
        last_bid_at = s.load_uint(32)
        end_time = s.load_uint(32)
        owner = _raw(s.load_address())
        activated = owner is not None
        s.load_uint(64)  # last_query_id

        if version == "v3r3":
            mp_factor, mp_base = s.load_uint(32), s.load_uint(32)
            roy_factor, roy_base = s.load_uint(32), s.load_uint(32)
            fees = s.load_ref().begin_parse()
            fee_wallet = _raw(fees.load_address())
            royalty_addr = _raw(fees.load_address())
            has_jetton_data = False
        else:
            fees = s.load_ref().begin_parse()
            fee_wallet = _raw(fees.load_address())
            royalty_addr = _raw(fees.load_address())
            mp_factor, mp_base = fees.load_uint(32), fees.load_uint(32)
            roy_factor, roy_base = fees.load_uint(32), fees.load_uint(32)
            has_jetton_data = bool(s.load_bit())

        const = s.load_ref().begin_parse()
        marketplace = _raw(const.load_address())
        min_bid = const.load_coins()
        max_bid = const.load_coins()
        min_step = const.load_uint(7)
        step_time = const.load_uint(17)
        nft = _raw(const.load_address())
        created_at = const.load_uint(32)

        jetton_wallet = None
        jetton_master = None
        is_jetton_mode = False
        broken = False
        if has_jetton_data:
            jt = s.load_ref().begin_parse()
            jetton_wallet = _raw(jt.load_address())
            jetton_master = _raw(jt.load_address())
            is_jetton_mode = jetton_wallet is not None
            if jetton_master is not None and not is_jetton_mode:
                broken = True

        fee_pct, roy_pct = _pct(mp_factor, mp_base), _pct(roy_factor, roy_base)
        if (fee_pct or 0) + (roy_pct or 0) >= 100:
            broken = True
        return AuctionDetails(
            ended=ended, canceled=canceled, activated=activated,
            marketplace=marketplace, nft=nft, owner=owner,
            last_bid_nano=last_bid, last_bidder=last_bidder,
            min_bid_nano=min_bid, max_bid_nano=max_bid,
            min_step=min_step, min_step_is_percent=True,
            end_time=end_time, created_at=created_at, last_bid_at=last_bid_at,
            fee_wallet=fee_wallet, fee_percent=fee_pct,
            royalty_address=royalty_addr, royalty_percent=roy_pct,
            jetton_master=jetton_master, jetton_wallet=jetton_wallet,
            is_jetton_mode=is_jetton_mode, is_broken_state=broken,
            step_time=step_time,
        )
    except Exception:
        return None
