"""Translators for Getgems open-code `NftSwap` and `CollectionOffer` contracts.

1. Getgems `NftSwap v1` (`Sp5KVHcQpKXty1Y2mqqzawv8FGGRRwKSPZlH8fHeXHI=`):
   Verified bit-for-bit against github.com/getgems-io/nft-contracts (`sources/nft-swap.fc`,
   `nft-swap/Swap.data.ts`) and 8 live mainnet contracts:
   - root:
       state: uint2 (1=ACTIVE, 2=CANCELLED, 3=DONE)
       left_trader: MsgAddress, right_trader: MsgAddress
       left_commission: Coins, left_surcharge: Coins, left_coins_got: Coins,
       left_nft: Dict(uint256 raw_hash -> uint1 deposited_flag)
       right_commission: Coins, right_surcharge: Coins, right_coins_got: Coins,
       right_nft: Dict(uint256 raw_hash -> uint1 deposited_flag)
       ^controls_cell
   - controls_cell (note: swap.md reverses order in docs, nft-swap.fc & Swap.data.ts are authoritative):
       commission_gainer: MsgAddress
       supervisor: MsgAddress (op=3 maintain can execute arbitrary send_raw_message even while ACTIVE!)

2. Getgems `CollectionOffer v1` (`ppHyVW0boC17x954hovjcHogw0Ux2luV3h3hTlsJ/QQ=`):
   Reverse-engineered via Fift `Disasm.fif` (getter `79847 == get_collection_offer_data`) and
   verified with zero remaining bits/refs on live 2026 mainnet Getgems collection offers:
   - root:
       complete: uint1, created_at: uint32, finish_at: uint32,
       ^addrs_cell (marketplace, buyer, collection),
       price_per_item: Coins,
       ^fees_cell (mp_fee_addr, mp_fee_factor: uint32, mp_fee_base: uint32,
                   royalty_addr, royalty_factor: uint32, royalty_base: uint32),
       ^payload_cell, salt: uint256, ^extra_cell,
       total_budget: Coins, filled_count: uint64, total_count: uint64, ...

Pure functions, no network. Any parse error returns None.
"""

from __future__ import annotations

import base64
import json
from fractions import Fraction
from typing import NamedTuple

from pytoniq_core import Cell, HashMap, begin_cell

SWAP_STATES = {1: "ACTIVE", 2: "CANCELLED", 3: "DONE"}


class GetgemsSwapSide(NamedTuple):
    trader: str | None
    commission_nano: int
    surcharge_nano: int
    coins_got_nano: int
    nfts: tuple[tuple[str, bool], ...]

    @property
    def nfts_received_count(self) -> int:
        return sum(1 for _, dep in self.nfts if dep)

    @property
    def nfts_total_count(self) -> int:
        return len(self.nfts)


class GetgemsSwapDetails(NamedTuple):
    state: int
    state_name: str
    left: GetgemsSwapSide
    right: GetgemsSwapSide
    commission_gainer: str | None
    supervisor: str | None
    fee_percent: Fraction | None


class CollectionOfferDetails(NamedTuple):
    complete: bool
    created_at: int
    finish_at: int
    marketplace: str | None
    buyer: str | None
    collection: str | None
    price_per_item_nano: int
    total_budget_nano: int
    filled_count: int
    total_count: int
    fee_wallet: str | None
    fee_percent: Fraction | None
    royalty_address: str | None
    royalty_percent: Fraction | None
    attributes: tuple[dict, ...] = ()
    trait_filtered: bool = False


def collection_offer_body_hash(collection_name: str) -> str:
    """Deterministic base64 cell hash of Getgems's `CollectionOffer` deploy comment
    (`Offer for <collection_name> for any NFT on getgems.io`), usable with Toncenter v3
    `/messages?body_hash=...` to discover active 0/N unfilled offers for free."""
    comment = f"Offer for {collection_name} for any NFT on getgems.io"
    cell = begin_cell().store_uint(0, 32).store_string(comment).end_cell()
    return base64.b64encode(cell.hash).decode("ascii")


def _raw(address) -> str | None:
    return f"{address.wc}:{address.hash_part.hex()}" if address is not None else None


def _pct(num: int, den: int) -> Fraction | None:
    if den <= 0:
        return None
    return Fraction(num * 100, den)


def _parse_nft_dict(d_cell) -> tuple[tuple[str, bool], ...]:
    if d_cell is None:
        return ()
    hm = HashMap.parse(
        d_cell.begin_parse(),
        256,
        key_deserializer=lambda k: int(k, 2),
        value_deserializer=lambda v: v.load_uint(1),
    )
    if not hm:
        return ()
    return tuple((f"0:{k:064x}", bool(v)) for k, v in sorted(hm.items()))


def swap_details(data_boc: str | None) -> GetgemsSwapDetails | None:
    """Parse Getgems open-code `nft-swap.fc` storage BoC."""
    if not data_boc:
        return None
    try:
        s = Cell.one_from_boc(data_boc).begin_parse()
        state = s.load_uint(2)
        left_trader = _raw(s.load_address())
        right_trader = _raw(s.load_address())

        l_comm = s.load_coins()
        l_sur = s.load_coins()
        l_got = s.load_coins()
        l_nfts = _parse_nft_dict(s.load_maybe_ref())

        r_comm = s.load_coins()
        r_sur = s.load_coins()
        r_got = s.load_coins()
        r_nfts = _parse_nft_dict(s.load_maybe_ref())

        ctrl = s.load_ref().begin_parse()
        comm_gainer = _raw(ctrl.load_address())
        supervisor = _raw(ctrl.load_address())

        total_sur = l_sur + r_sur
        total_comm = l_comm + r_comm
        fee_pct = _pct(total_comm, total_sur) if total_sur > 0 else None

        return GetgemsSwapDetails(
            state=state,
            state_name=SWAP_STATES.get(state, f"UNKNOWN_{state}"),
            left=GetgemsSwapSide(left_trader, l_comm, l_sur, l_got, l_nfts),
            right=GetgemsSwapSide(right_trader, r_comm, r_sur, r_got, r_nfts),
            commission_gainer=comm_gainer,
            supervisor=supervisor,
            fee_percent=fee_pct,
        )
    except Exception:
        return None


def _read_snake_bytes(cell: Cell | None, *, max_depth: int = 16) -> bytes:
    """Walk a TON snake-cell chain (`refs[0]`) to reconstruct UTF-8/JSON payloads > 127 bytes.

    Fails closed (raises ValueError) on branching refs, non-byte-aligned bits, or chains deeper
    than `max_depth` so hidden trait filters can never silently collapse to empty bytes.
    """
    chunks: list[bytes] = []
    cur = cell
    depth = 0
    while cur is not None and depth < max_depth:
        if len(cur.refs) > 1:
            raise ValueError("snake cell has multiple refs")
        if cur.bits:
            if len(cur.bits) % 8 != 0:
                raise ValueError("snake cell bits not byte-aligned")
            chunks.append(cur.bits.tobytes())
        cur = cur.refs[0] if cur.refs else None
        depth += 1
    if cur is not None:
        raise ValueError("snake cell exceeds max_depth")
    return b"".join(chunks)


def _parse_v2_attributes(cell: Cell | None) -> tuple[tuple[dict, ...], bool]:
    """Decode Getgems v2 attributes filter cell.

    Returns `(attributes, unparsed_nonempty)`. Fail-closed: if a non-empty filter cell cannot be
    parsed as `[]` or valid trait dicts (e.g. truncated/corrupted snake-cell), sets
    `unparsed_nonempty=True` so callers treat the offer as `trait_filtered=True` rather than
    misclassifying it as a collection-wide Instant Sell floor.
    """
    if cell is None:
        return (), False
    try:
        raw_bytes = _read_snake_bytes(cell)
        raw = raw_bytes.decode("utf-8", errors="strict").strip()
        if not raw or raw == "[]":
            return (), False
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            return (), True
        if not parsed:
            return (), False
        out: list[dict] = []
        for item in parsed:
            if isinstance(item, dict) and item.get("trait") and item.get("values"):
                vals = item["values"] if isinstance(item["values"], list) else [item["values"]]
                out.append({"trait": str(item["trait"]), "values": [str(v) for v in vals]})
        if not out:
            return (), True
        return tuple(out), False
    except Exception:
        return (), True


def collection_offer_v2_details(data_boc: str | None) -> CollectionOfferDetails | None:
    """Parse Getgems `CollectionOffer v2` (`BdJ0avGM…`, 2026) storage BoC.

    Verified bit-for-bit on active 0/1, 0/3, cancelled 0/2, and filled 1/1 mainnet contracts:
    - root: public_key:uint256, buyer:MsgAddress, complete:uint1, price_per_item:Coins,
            total_count:uint20, filled_count:uint20, finish_at:uint32, tail:uint64 + 2 flags,
            ^fees_cell, ^meta_cell
    - fees_cell: marketplace, fee_wallet, royalty_address, mp_factor:uint16, mp_base:uint16,
                 roy_factor:uint16, roy_base:uint16
    - meta_cell: created_at:uint32, flags:uint16, collection:MsgAddress, optional ^attrs_json_cell
    """
    if not data_boc:
        return None
    try:
        root = Cell.one_from_boc(data_boc)
        if len(root.refs) < 2:
            return None
        s = root.begin_parse()
        _pubkey = s.load_uint(256)
        buyer = _raw(s.load_address())
        complete = bool(s.load_uint(1))
        price_per_item = s.load_coins()
        total_count = s.load_uint(20)
        filled_count = s.load_uint(20)
        finish_at = s.load_uint(32)
        if s.remaining_bits < 64:
            return None

        fees = root.refs[0].begin_parse()
        marketplace = _raw(fees.load_address())
        fee_wallet = _raw(fees.load_address())
        royalty_addr = _raw(fees.load_address())
        mp_factor, mp_base = fees.load_uint(16), fees.load_uint(16)
        roy_factor, roy_base = fees.load_uint(16), fees.load_uint(16)
        if fees.remaining_bits:
            return None

        meta_cell = root.refs[1]
        meta = meta_cell.begin_parse()
        created_at = meta.load_uint(32)
        _flags = meta.load_uint(16)
        collection = _raw(meta.load_address())
        if meta.remaining_bits or not collection:
            return None
        attrs, unparsed_filter = _parse_v2_attributes(meta_cell.refs[0] if meta_cell.refs else None)

        return CollectionOfferDetails(
            complete=complete,
            created_at=created_at,
            finish_at=finish_at,
            marketplace=marketplace,
            buyer=buyer,
            collection=collection,
            price_per_item_nano=price_per_item,
            total_budget_nano=price_per_item * total_count,
            filled_count=filled_count,
            total_count=total_count,
            fee_wallet=fee_wallet,
            fee_percent=_pct(mp_factor, mp_base),
            royalty_address=royalty_addr,
            royalty_percent=_pct(roy_factor, roy_base),
            attributes=attrs,
            trait_filtered=bool(attrs) or unparsed_filter,
        )
    except Exception:
        return None


def collection_offer_details(data_boc: str | None, version: str = "v1") -> CollectionOfferDetails | None:
    """Parse Getgems `CollectionOffer` (`v1` `ppHyVW0b…` or `v2` `BdJ0avGM…`) storage BoC."""
    if not data_boc:
        return None
    if version == "v2":
        return collection_offer_v2_details(data_boc)
    try:
        s = Cell.one_from_boc(data_boc).begin_parse()
        complete = bool(s.load_uint(1))
        created_at = s.load_uint(32)
        finish_at = s.load_uint(32)

        addrs = s.load_ref().begin_parse()
        marketplace = _raw(addrs.load_address())
        buyer = _raw(addrs.load_address())
        collection = _raw(addrs.load_address())

        price_per_item = s.load_coins()

        fees = s.load_ref().begin_parse()
        fee_wallet = _raw(fees.load_address())
        mp_factor, mp_base = fees.load_uint(32), fees.load_uint(32)
        royalty_addr = _raw(fees.load_address())
        roy_factor, roy_base = fees.load_uint(32), fees.load_uint(32)

        _payload = s.load_ref()
        _salt = s.load_uint(256)
        _extra = s.load_ref()
        total_budget = s.load_coins()
        filled_count = s.load_uint(64)
        total_count = s.load_uint(64)

        return CollectionOfferDetails(
            complete=complete,
            created_at=created_at,
            finish_at=finish_at,
            marketplace=marketplace,
            buyer=buyer,
            collection=collection,
            price_per_item_nano=price_per_item,
            total_budget_nano=total_budget,
            filled_count=filled_count,
            total_count=total_count,
            fee_wallet=fee_wallet,
            fee_percent=_pct(mp_factor, mp_base),
            royalty_address=royalty_addr,
            royalty_percent=_pct(roy_factor, roy_base),
        )
    except Exception:
        return None
