"""Translator for Marketapp closed-source P2P swap and NFT bundle sale contracts.

Layouts reverse-engineered via Fift `Disasm.fif` from live mainnet bytecode and verified
bit-for-bit with zero remaining bits/refs against live 2026 mainnet contracts:

1. Marketapp P2P Swap (`marketapp_v2` = `Sxbn1Q4x…`, `marketapp_v1` = `ezbvqhIg…`):
   - root:
       status: uint2 (0=ACTIVE, 1=DONE, 2=CANCELLED)
       created_at: uint64
       expires_at: uint64
       ^side1_cell, ^side2_cell, ^market_cell
       [v2 only: maybe ^jetton_cell]
   - side1_cell / side2_cell:
       owner: MsgAddress
       amount_required: Coins (GRAM nano, or jetton minimal units if jetton_cell present)
       amount_received: Coins
       fee: Coins (taken from this side's amount on execution -> fee_wallet)
       nfts_received_count: uint8
       nfts_total_count: uint8
       nfts: Dict(uint256 raw_hash -> uint1 deposited_flag)
   - market_cell:
       marketplace_address: MsgAddress (admin/cancel address, op=555 allowed only when status!=0)
       fee_wallet: MsgAddress (receives "Market fee")
   - jetton_cell (v2 only, optional):
       jetton_master: MsgAddress
       jetton_wallet: MsgAddress (addr_none until initialized via signed op=2703097857)
       public_key: uint256

2. Marketapp NFT Bundle Sale (`DTKSis21…`, getter `78535 == get_bundle_data`):
   - root: ^header_cell, ^state_cell, ^fees_cell
   - header_cell: owner_address, marketplace_address, created_at: uint64
   - state_cell: state: uint3 (0=NOT_ACTIVATED, 1=ACTIVE, 2=CANCELLED, 3=COMPLETE),
                 expires_at: uint64, full_price: Coins, nfts_received: uint8, nfts_total: uint8,
                 nfts: Dict(uint256 raw_hash -> uint1 deposited_flag)
   - fees_cell: fee_wallet, royalty_address, fee_num: uint32, fee_den: uint32,
                royalty_num: uint32, royalty_den: uint32

Pure functions, no network. Any parse error returns None.
"""

from __future__ import annotations

from fractions import Fraction
from typing import NamedTuple

from pytoniq_core import Cell, HashMap

SWAP_LAYOUTS = ("marketapp_v1", "marketapp_v2")
SWAP_STATUSES = {0: "ACTIVE", 1: "DONE", 2: "CANCELLED"}
BUNDLE_STATES = {0: "NOT_ACTIVATED", 1: "ACTIVE", 2: "CANCELLED", 3: "COMPLETE"}
COLLECTION_OFFER_STATES = {0: "NOT_ACTIVATED", 1: "ACTIVE", 2: "CANCELLED", 3: "DONE"}


class MarketappSwapSide(NamedTuple):
    owner: str | None
    amount_required: int
    amount_received: int
    fee: int
    nfts_received_count: int
    nfts_total_count: int
    nfts: tuple[tuple[str, bool], ...]


class MarketappSwapDetails(NamedTuple):
    status: int
    status_name: str
    created_at: int
    expires_at: int
    side1: MarketappSwapSide
    side2: MarketappSwapSide
    marketplace: str | None
    fee_wallet: str | None
    jetton_master: str | None = None
    jetton_wallet: str | None = None
    is_jetton_mode: bool = False
    fee_percent: Fraction | None = None


class MarketappBundleDetails(NamedTuple):
    state: int
    state_name: str
    owner: str | None
    marketplace: str | None
    created_at: int
    expires_at: int
    price_nano: int
    nfts_received_count: int
    nfts_total_count: int
    nfts: tuple[tuple[str, bool], ...]
    fee_wallet: str | None
    royalty_address: str | None
    fee_percent: Fraction | None
    royalty_percent: Fraction | None


class MarketappCollectionOfferDetails(NamedTuple):
    state: int
    state_name: str
    complete: bool
    created_at: int
    finish_at: int
    marketplace: str | None
    buyer: str | None
    collection: str | None
    price_per_item_nano: int
    total_budget_nano: int
    filled_count: int
    total_count: int | None
    fee_wallet: str | None
    fee_per_item_nano: int
    fee_percent: Fraction | None
    royalty_address: str | None
    royalty_per_item_nano: int
    royalty_percent: Fraction | None
    merkle_root_hex: str | None = None
    whitelist_url: str | None = None
    trait_filtered: bool = False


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


def _parse_swap_side(cell) -> MarketappSwapSide:
    sc = cell.begin_parse()
    owner = _raw(sc.load_address())
    req_amt = sc.load_coins()
    rec_amt = sc.load_coins()
    fee = sc.load_coins()
    rec_n = sc.load_uint(8)
    tot_n = sc.load_uint(8)
    nfts = _parse_nft_dict(sc.load_maybe_ref())
    return MarketappSwapSide(
        owner=owner,
        amount_required=req_amt,
        amount_received=rec_amt,
        fee=fee,
        nfts_received_count=rec_n,
        nfts_total_count=tot_n,
        nfts=nfts,
    )


def swap_details(data_boc: str | None, layout: str = "marketapp_v2") -> MarketappSwapDetails | None:
    """Parse Marketapp P2P swap c4 data BoC (`marketapp_v1` or `marketapp_v2`)."""
    if not data_boc or layout not in SWAP_LAYOUTS:
        return None
    try:
        s = Cell.one_from_boc(data_boc).begin_parse()
        status = s.load_uint(2)
        created_at = s.load_uint(64)
        expires_at = s.load_uint(64)
        side1 = _parse_swap_side(s.load_ref())
        side2 = _parse_swap_side(s.load_ref())
        mc = s.load_ref().begin_parse()
        marketplace = _raw(mc.load_address())
        fee_wallet = _raw(mc.load_address())

        jetton_master = None
        jetton_wallet = None
        if layout == "marketapp_v2":
            jcell = s.load_maybe_ref()
            if jcell is not None:
                jc = jcell.begin_parse()
                jetton_master = _raw(jc.load_address())
                jetton_wallet = _raw(jc.load_address())
                jc.load_uint(256)  # public_key

        total_amt = side1.amount_required + side2.amount_required
        total_fee = side1.fee + side2.fee
        fee_pct = _pct(total_fee, total_amt) if total_amt > 0 else None

        return MarketappSwapDetails(
            status=status,
            status_name=SWAP_STATUSES.get(status, f"UNKNOWN_{status}"),
            created_at=created_at,
            expires_at=expires_at,
            side1=side1,
            side2=side2,
            marketplace=marketplace,
            fee_wallet=fee_wallet,
            jetton_master=jetton_master,
            jetton_wallet=jetton_wallet,
            is_jetton_mode=jetton_master is not None,
            fee_percent=fee_pct,
        )
    except Exception:
        return None


def bundle_details(data_boc: str | None) -> MarketappBundleDetails | None:
    """Parse Marketapp NFT bundle sale c4 data BoC (`DTKSis21…`)."""
    if not data_boc:
        return None
    try:
        s = Cell.one_from_boc(data_boc).begin_parse()
        r0 = s.load_ref().begin_parse()
        r1 = s.load_ref().begin_parse()
        r2 = s.load_ref().begin_parse()

        owner = _raw(r0.load_address())
        marketplace = _raw(r0.load_address())
        created_at = r0.load_uint(64)

        state = r1.load_uint(3)
        expires_at = r1.load_uint(64)
        price_nano = r1.load_coins()
        rec_n = r1.load_uint(8)
        tot_n = r1.load_uint(8)
        nfts = _parse_nft_dict(r1.load_maybe_ref())

        fee_wallet = _raw(r2.load_address())
        royalty_address = _raw(r2.load_address())
        fee_num, fee_den = r2.load_uint(32), r2.load_uint(32)
        roy_num, roy_den = r2.load_uint(32), r2.load_uint(32)

        return MarketappBundleDetails(
            state=state,
            state_name=BUNDLE_STATES.get(state, f"UNKNOWN_{state}"),
            owner=owner,
            marketplace=marketplace,
            created_at=created_at,
            expires_at=expires_at,
            price_nano=price_nano,
            nfts_received_count=rec_n,
            nfts_total_count=tot_n,
            nfts=nfts,
            fee_wallet=fee_wallet,
            royalty_address=royalty_address,
            fee_percent=_pct(fee_num, fee_den),
            royalty_percent=_pct(roy_num, roy_den),
        )
    except Exception:
        return None


def collection_offer_details(data_boc: str | None) -> MarketappCollectionOfferDetails | None:
    """Parse Marketapp Collection/Whitelist Instant Sell Offer (`1A1uzNc+…`) c4 data BoC.

    Verified bit-for-bit with zero remaining bits against 5 live mainnet contracts (2026-12-20):
    - root: buyer:MsgAddress, marketplace:MsgAddress, merkle_root:uint256, ^state_cell, ^fees_cell, ^target_cell
    - state_cell: state:uint3 (1=ACTIVE, 2=CANCELLED, 3=DONE), created_at:uint32, finish_at:uint32,
                  price_per_item:Coins, accumulated_fee:Coins, accumulated_royalty:Coins
    - fees_cell: fee_wallet:MsgAddress, fee_per_item:Coins, royalty_address:MsgAddress, royalty_per_item:Coins
    - target_cell: collection:MsgAddress, optional ^whitelist_url_cell (0x01 + UTF-8 URL)
    """
    if not data_boc:
        return None
    try:
        root = Cell.one_from_boc(data_boc)
        s = root.begin_parse()
        buyer = _raw(s.load_address())
        marketplace = _raw(s.load_address())
        merkle_root = s.load_uint(256)
        if s.remaining_bits or len(root.refs) < 3:
            return None

        r0 = root.refs[0].begin_parse()
        state = r0.load_uint(3)
        created_at = r0.load_uint(32)
        finish_at = r0.load_uint(32)
        price_per_item = r0.load_coins()
        accumulated_fee = r0.load_coins()
        _accumulated_roy = r0.load_coins()
        if r0.remaining_bits:
            return None

        r1 = root.refs[1].begin_parse()
        fee_wallet = _raw(r1.load_address())
        fee_per_item = r1.load_coins()
        royalty_addr = _raw(r1.load_address())
        royalty_per_item = r1.load_coins()
        if r1.remaining_bits:
            return None

        r2_cell = root.refs[2]
        r2 = r2_cell.begin_parse()
        collection = _raw(r2.load_address())
        whitelist_url: str | None = None
        unparsed_whitelist_ref = False
        if r2_cell.refs:
            chunks: list[bytes] = []
            cur = r2_cell.refs[0]
            depth = 0
            while cur is not None and depth < 16:
                if len(cur.refs) > 1 or (cur.bits and len(cur.bits) % 8 != 0):
                    unparsed_whitelist_ref = True
                    break
                if cur.bits:
                    chunks.append(cur.bits.tobytes())
                cur = cur.refs[0] if cur.refs else None
                depth += 1
            if cur is not None:
                unparsed_whitelist_ref = True
            raw_bytes = b"".join(chunks)
            if not unparsed_whitelist_ref and raw_bytes[:1] == b"\x01":
                try:
                    whitelist_url = raw_bytes[1:].decode("utf-8", errors="strict").strip() or None
                except UnicodeDecodeError:
                    unparsed_whitelist_ref = True
            elif raw_bytes:
                unparsed_whitelist_ref = True

        filled = (accumulated_fee // fee_per_item) if fee_per_item > 0 else 0
        fee_pct = _pct(fee_per_item, price_per_item) if price_per_item > 0 else None
        roy_pct = _pct(royalty_per_item, price_per_item) if price_per_item > 0 else None
        merkle_hex = f"{merkle_root:064x}" if merkle_root else None
        return MarketappCollectionOfferDetails(
            state=state,
            state_name=COLLECTION_OFFER_STATES.get(state, f"UNKNOWN_{state}"),
            complete=(state != 1),
            created_at=created_at,
            finish_at=finish_at,
            marketplace=marketplace,
            buyer=buyer,
            collection=collection,
            price_per_item_nano=price_per_item,
            total_budget_nano=0,
            filled_count=int(filled),
            total_count=None,
            fee_wallet=fee_wallet,
            fee_per_item_nano=fee_per_item,
            fee_percent=fee_pct,
            royalty_address=royalty_addr,
            royalty_per_item_nano=royalty_per_item,
            royalty_percent=roy_pct,
            merkle_root_hex=merkle_hex,
            whitelist_url=whitelist_url,
            trait_filtered=bool(merkle_hex or whitelist_url or unparsed_whitelist_ref),
        )
    except Exception:
        return None
