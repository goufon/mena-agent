"""Unit tests for Getgems open-code `NftSwap` and `CollectionOffer` BoC decoders."""

from __future__ import annotations

import base64
from fractions import Fraction

from pytoniq_core import Address, HashMap, begin_cell

from mena_agent.chain import getgems_swap_data

GG_MP = "0:584ee61b2dff0837116d0fcb5078d93964bcbe9c05fd6a141b1bfca5d6a43e18"
GG_FEE = "0:a3935861f79daf59a13d6d182e1640210c02f98e3df18fda74b8f5ab141abf18"
USERNAMES_COL = "0:80d78a35f955a14b679faa887ff4cd5bfc0f43b4a4eea2a7e6927f3701b273c2"
ROY = "0:408da3b28b6c065a593e10391269baaa9c5f8caebc0c69d9f0aabbab2a99256b"
W1 = "0:1111111111111111111111111111111111111111111111111111111111111111"
W2 = "0:2222222222222222222222222222222222222222222222222222222222222222"
SUP = "0:65ee9b68f9c67ff82665614bc2b6586885dfbb4b9870152ae4c85e616fb349bd"
NFT1 = "0:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
NFT2 = "0:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


def _b64(cell) -> str:
    return base64.b64encode(cell.to_boc()).decode()


def _nft_dict(items: list[tuple[str, bool]]):
    if not items:
        return None
    hm = HashMap(256, value_serializer=lambda v, b: b.store_uint(1 if v else 0, 1))
    for addr, dep in items:
        hm.set_int_key(int(addr.split(":", 1)[1], 16), dep)
    return hm.serialize()


def make_nft_swap_boc(
    *,
    state: int = 1,
    left: str = W1,
    right: str = W2,
    l_comm: int = 100_000_000,
    l_sur: int = 10 * 10**9,
    l_got: int = 10 * 10**9 + 100_000_000,
    l_nfts: list[tuple[str, bool]] | None = None,
    r_comm: int = 100_000_000,
    r_sur: int = 0,
    r_got: int = 0,
    r_nfts: list[tuple[str, bool]] | None = None,
    comm_gainer: str = GG_FEE,
    supervisor: str | None = SUP,
) -> str:
    ln = [(NFT1, True)] if l_nfts is None else l_nfts
    rn = [(NFT2, False)] if r_nfts is None else r_nfts
    ctrl = (
        begin_cell()
        .store_address(Address(comm_gainer))
        .store_address(Address(supervisor) if supervisor else None)
        .end_cell()
    )
    root = (
        begin_cell()
        .store_uint(state, 2)
        .store_address(Address(left))
        .store_address(Address(right))
        .store_coins(l_comm)
        .store_coins(l_sur)
        .store_coins(l_got)
        .store_maybe_ref(_nft_dict(ln))
        .store_coins(r_comm)
        .store_coins(r_sur)
        .store_coins(r_got)
        .store_maybe_ref(_nft_dict(rn))
        .store_ref(ctrl)
        .end_cell()
    )
    return _b64(root)


def make_collection_offer_boc(
    *,
    complete: bool = False,
    created_at: int = 1797004545,
    finish_at: int = 1797609344,
    marketplace: str = GG_MP,
    buyer: str = W2,
    collection: str = USERNAMES_COL,
    price_per_item: int = 6_650_000_000,
    fee_wallet: str = GG_FEE,
    mp_factor: int = 1,
    mp_base: int = 100,
    roy_addr: str = ROY,
    roy_factor: int = 0,
    roy_base: int = 100,
    total_budget: int = 66_550_000_000,
    filled_count: int = 6,
    total_count: int = 10,
) -> str:
    addrs = (
        begin_cell()
        .store_address(Address(marketplace))
        .store_address(Address(buyer))
        .store_address(Address(collection))
        .end_cell()
    )
    fees = (
        begin_cell()
        .store_address(Address(fee_wallet))
        .store_uint(mp_factor, 32)
        .store_uint(mp_base, 32)
        .store_address(Address(roy_addr))
        .store_uint(roy_factor, 32)
        .store_uint(roy_base, 32)
        .end_cell()
    )
    payload = begin_cell().store_uint(0, 8).end_cell()
    extra = begin_cell().store_uint(23389, 16).end_cell()
    root = (
        begin_cell()
        .store_uint(1 if complete else 0, 1)
        .store_uint(created_at, 32)
        .store_uint(finish_at, 32)
        .store_ref(addrs)
        .store_coins(price_per_item)
        .store_ref(fees)
        .store_ref(payload)
        .store_uint(0x123456, 256)
        .store_ref(extra)
        .store_coins(total_budget)
        .store_uint(filled_count, 64)
        .store_uint(total_count, 64)
        .store_uint(0, 1)
        .store_uint(256, 9)
        .store_uint(1, 2)
        .end_cell()
    )
    return _b64(root)


def test_nft_swap_active_and_done():
    d = getgems_swap_data.swap_details(make_nft_swap_boc(state=1))
    assert d is not None
    assert d.state == 1 and d.state_name == "ACTIVE"
    assert d.left.trader == W1 and d.right.trader == W2
    assert d.left.surcharge_nano == 10 * 10**9
    assert d.left.nfts_received_count == 1 and d.left.nfts_total_count == 1
    assert d.right.nfts_received_count == 0 and d.right.nfts_total_count == 1
    assert d.commission_gainer == GG_FEE
    assert d.supervisor == SUP
    assert d.fee_percent == Fraction(2, 1)

    done = getgems_swap_data.swap_details(make_nft_swap_boc(state=3, l_sur=0, r_sur=0))
    assert done is not None and done.state_name == "DONE" and done.fee_percent is None


def test_collection_offer_active_and_complete():
    co = getgems_swap_data.collection_offer_details(make_collection_offer_boc(complete=False))
    assert co is not None
    assert co.complete is False
    assert co.marketplace == GG_MP
    assert co.buyer == W2
    assert co.collection == USERNAMES_COL
    assert co.price_per_item_nano == 6_650_000_000
    assert co.filled_count == 6 and co.total_count == 10
    assert co.fee_percent == Fraction(1, 1)
    assert co.royalty_percent == Fraction(0, 1)


def test_invalid_inputs():
    assert getgems_swap_data.swap_details(None) is None
    assert getgems_swap_data.swap_details("bad") is None
    assert getgems_swap_data.collection_offer_details(None) is None
    assert getgems_swap_data.collection_offer_details("bad") is None
