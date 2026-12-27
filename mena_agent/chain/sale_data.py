"""The price in a fixed-price sale contract of Getgems' open code, read from its data.

Reading the data of 100 contracts takes one /accountStates request; asking each
contract its get-method takes one request per contract. Layouts — from the source
(github.com/getgems-io/nft-contracts, packages/contracts/sources):
- v3r3: is_complete:1, created_at:32, marketplace, nft, owner, full_price:coins, ^fees, ...
- v4r1: is_complete:1, marketplace, owner, full_price:coins, sold_at:32, query_id:64,
  ^static, jetton_price_dict. The dict key is the hash of the sale contract's own
  jetton wallet (workchain 0) — the sender of the payment — value: price in coins.
- gift_v1 (Telegram Gifts / Fragment fixed sale, code_hash 8k0Y8Bj2…, op 0x474d0001/2):
  root: price:coins (seller payout), state:uint8 (1=active, 3=sold, !=1=inactive), ^info;
  info: seller:address, nft:address, initial_price:coins, nonce:uint64, ^fee;
  fee: fee_address:address, fee_bps:uint16 (base 10_000; buyer pays price + floor(price*fee_bps/10_000)).
Checked 2026-11-15 against the contracts' get-methods (tests/fixtures/gifts) and
2026-12-14 against 22 live mainnet Telegram Gift fixed-sale contracts.
"""

from __future__ import annotations

from fractions import Fraction
from typing import NamedTuple

from pytoniq_core import Cell

VERSIONS = ("v3r3", "v4r1", "gift_v1")
V4R1_FEE_BASE = 100_000
GIFT_V1_FEE_BASE = 10_000


VALID_WORKCHAINS = (0, -1)


def invalid_workchain(address: str | None) -> int | None:
    """Return the workchain id if `address` (`<wc>:<hex>`) points to a non-existent TON workchain
    (anything outside basechain 0 and masterchain -1), else None."""
    if not address or ":" not in address:
        return None
    head = address.split(":", 1)[0]
    try:
        wc = int(head)
    except ValueError:
        return None
    return None if wc in VALID_WORKCHAINS else wc


class SalePrice(NamedTuple):
    nano: int  # price in nanograms; 0 when sold only for jettons
    complete: bool  # sold or cancelled: no longer on sale
    jettons: dict[str, int]  # the contract's jetton wallet ("0:…") -> price in the jetton's units
    auction_end_ts: int | None = None  # unix end_time for live auctions (None for fixed sales or unstarted)
    listing_kind: str = "fixed_sale"  # "fixed_sale" | "auction"


class SaleDetails(NamedTuple):
    nano: int
    complete: bool
    marketplace: str | None
    nft: str | None
    owner: str | None
    fee_wallet: str | None
    jettons: dict[str, int]
    fee_percent: Fraction | None = None
    royalty_address: str | None = None
    royalty_percent: Fraction | None = None
    created_at: int | None = None


def has_invalid_workchain(sd: SaleDetails) -> tuple[str, str, int] | None:
    """First `(field_name, address, workchain)` in `sd` that targets a non-existent TON workchain, else None."""
    for name, addr in (
        ("fee_wallet", sd.fee_wallet),
        ("royalty_address", sd.royalty_address),
        ("marketplace", sd.marketplace),
        ("owner", sd.owner),
        ("nft", sd.nft),
    ):
        wc = invalid_workchain(addr)
        if wc is not None:
            return name, addr, wc
    return None


def _raw(address) -> str | None:
    return f"{address.wc}:{address.hash_part.hex()}" if address is not None else None


def _gift_v1_details(data_boc: str) -> SaleDetails | None:
    """Decode Telegram Gifts / Fragment fixed-price sale (`gift_v1`, 8k0Y8Bj2…)."""
    try:
        s = Cell.one_from_boc(data_boc).begin_parse()
        seller_nano = s.load_coins()
        state = s.load_uint(8)
        if s.remaining_bits or not s.remaining_refs:
            return None
        info = s.load_ref().begin_parse()
        seller = _raw(info.load_address())
        nft = _raw(info.load_address())
        if not seller or not nft:
            return None
        info.load_coins()  # initial_price
        info.load_uint(64)  # nonce / salt
        if info.remaining_bits or not info.remaining_refs:
            return None
        fee_cell = info.load_ref().begin_parse()
        fee_wallet = _raw(fee_cell.load_address())
        fee_bps = fee_cell.load_uint(16)
        if fee_cell.remaining_bits:
            return None
        fee_nano = (seller_nano * fee_bps) // GIFT_V1_FEE_BASE
        total_nano = seller_nano + fee_nano
        fee_pct = Fraction(fee_bps * 100, GIFT_V1_FEE_BASE)
        # state == 1: active on sale; 0 = pending deposit, 2 = cancelled, 3 = sold
        complete = state != 1
        return SaleDetails(
            nano=total_nano,
            complete=complete,
            marketplace=None,
            nft=nft,
            owner=seller,
            fee_wallet=fee_wallet,
            jettons={},
            fee_percent=fee_pct,
            royalty_address=None,
            royalty_percent=None,
        )
    except Exception:
        return None


def details(data_boc: str, version: str) -> SaleDetails | None:
    """Full sale fields (marketplace, nft, owner, fee_wallet, fees/royalty, price, complete) for v3r3/v4r1/gift_v1."""
    if version not in VERSIONS:
        return None
    if version == "gift_v1":
        return _gift_v1_details(data_boc)
    try:
        s = Cell.one_from_boc(data_boc).begin_parse()
        complete = bool(s.load_bit())
        if version == "v3r3":
            created_at = s.load_uint(32) or None
            marketplace = _raw(s.load_address())
            nft = _raw(s.load_address())
            owner = _raw(s.load_address())
            if not marketplace or not nft or not owner:
                return None
            nano = s.load_coins()
            fee_wallet = None
            fee_pct = None
            royalty_addr = None
            royalty_pct = None
            if s.remaining_refs:
                fees = s.load_ref().begin_parse()
                fee_wallet = _raw(fees.load_address())
                fee_val = fees.load_coins()
                royalty_addr = _raw(fees.load_address())
                roy_val = fees.load_coins()
                if nano > 0:
                    fee_pct = Fraction(fee_val * 100, nano)
                    royalty_pct = Fraction(roy_val * 100, nano)
            return SaleDetails(nano, complete, marketplace, nft, owner, fee_wallet, {}, fee_pct, royalty_addr, royalty_pct, created_at)
        marketplace = _raw(s.load_address())
        owner = _raw(s.load_address())
        nano = s.load_coins()
        s.load_uint(32)  # sold_at
        s.load_uint(64)  # query_id
        st = s.load_ref().begin_parse()
        fee_wallet = _raw(st.load_address())
        royalty_addr = _raw(st.load_address())
        mp_fee_u17 = st.load_uint(17)
        roy_u17 = st.load_uint(17)
        nft = _raw(st.load_address())
        created_at = st.load_uint(32) or None
        if st.remaining_bits or not marketplace or not nft or not owner:
            return None
        table = s.load_dict(256, value_deserializer=lambda v: v.load_coins())
        jettons = {"0:" + format(k, "064x"): v for k, v in (table or {}).items()}
        fee_pct = Fraction(mp_fee_u17 * 100, V4R1_FEE_BASE)
        royalty_pct = Fraction(roy_u17 * 100, V4R1_FEE_BASE)
        return SaleDetails(nano, complete, marketplace, nft, owner, fee_wallet, jettons, fee_pct, royalty_addr, royalty_pct, created_at)
    except Exception:
        return None


def is_untrusted_marketplace(sd: SaleDetails, version: str, registry) -> str | None:
    """Detect self-deployed / untrusted-admin fixprice sale contracts (Teleitem auction-lock honeypot).

    In Getgems `v4r1` (and `v3r3`), the `marketplace` address holds admin privileges — notably
    `v4r1` opcode `0x0000022b` can send arbitrary messages from the sale contract, letting a
    malicious seller (even via a second wallet with a non-zero fee!) start a hidden Fragment
    Teleitem auction (`0x487a8e81`) on the escrowed NFT so buyer purchases pay out GRAM while
    the NFT transfer bounces with exit=214.

    Returns:
      - `"missing_marketplace"` when `sd.marketplace` is absent on `v3r3`/`v4r1`,
      - `"seller_is_marketplace"` when `sd.marketplace == sd.owner`,
      - `"untrusted_marketplace"` when a `v3r3`/`v4r1` contract's `marketplace` is not in
        `registry.factories` or `registry.fee_wallets` (regardless of `fee_percent`),
      - `None` otherwise (e.g. Fragment `gift_v1` where no `marketplace` admin exists, or verified
        Getgems/Marketapp sales).
    """
    if version not in ("v3r3", "v4r1"):
        return None
    mp = sd.marketplace
    if not mp:
        return "missing_marketplace"
    if sd.owner and mp == sd.owner:
        return "seller_is_marketplace"
    if registry is None:
        return "untrusted_marketplace"
    known_mp = (mp in registry.factories) or (mp in registry.fee_wallets)
    if not known_mp:
        return "untrusted_marketplace"
    return None


def price(data_boc: str, version: str) -> SalePrice | None:
    """None for an unknown version, broken/uninitialized contract, or data that does not parse."""
    sd = details(data_boc, version)
    return SalePrice(sd.nano, sd.complete, sd.jettons) if sd is not None else None
