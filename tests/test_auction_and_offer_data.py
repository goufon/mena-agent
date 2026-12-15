"""Tests for Getgems open-code NftAuction (v2/v3r2/v3r3/v4r1), NftOffer (v1/v1r3/v1r3_2026),
and sale_data fee/royalty decoding."""

from __future__ import annotations

import base64
from fractions import Fraction

from pytoniq_core import Address, begin_cell

from mena_agent.chain import auction_data, offer_data, sale_data

MP = "0:584ee61b2dff0837116d0fcb5078d93964bcbe9c05fd6a141b1bfca5d6a43e18"
FEE = "0:bee7a3d7b8c06f9552032c3880a56a74b702ad8b224f42bfb1ac1c33bd719080"
ROY = "0:68f3a076d3451a18fd41e05c71b4c020545d46b2757064e65825ded0c49bf02c"
NFT = "0:14568f06ce94381386f45290d83fc42cb4348a49302c3f82b056e2434bcf51b2"
OWN = "0:52f88ff9100374b629d27699940251e9f1c207c43acf6cebe6cedf2cbc17f5d1"
BID = "0:9baca71243add9a38ff26f6c2c0d303b8ec0b13d8eeae7c98d8359365f45fddb"
JMINTER = "0:b113a994b5024a16719f69139328eb759596c38a25f59028b146fecdc3621dfe"
JWALLET = "0:fc4c9f311160754a99d113877cf583b78e5d16d048819cd4b820168769499d7e"


def _b64(cell) -> str:
    return base64.b64encode(cell.to_boc()).decode()


def _auction_v4r1_boc(
    *, ended=False, canceled=False, last_bid=12_000_000_000, min_bid=5_000_000_000,
    max_bid=50_000_000_000, fee_factor=5, fee_base=100, roy_factor=10, roy_base=100,
    jetton_master=None, jetton_wallet=None, end_time=1800000000,
) -> str:
    fees = (begin_cell()
            .store_address(Address(FEE)).store_address(Address(ROY))
            .store_uint(fee_factor, 32).store_uint(fee_base, 32)
            .store_uint(roy_factor, 32).store_uint(roy_base, 32).end_cell())
    const = (begin_cell()
             .store_address(Address(MP)).store_coins(min_bid).store_coins(max_bid)
             .store_uint(5, 7).store_uint(300, 17).store_address(Address(NFT))
             .store_uint(1790000000, 32).end_cell())
    root = (begin_cell()
            .store_bit(1 if ended else 0).store_bit(1 if canceled else 0)
            .store_address(Address(BID) if last_bid else None)
            .store_coins(last_bid).store_uint(1795000000, 32).store_uint(end_time, 32)
            .store_address(Address(OWN)).store_uint(0, 64)
            .store_ref(fees).store_ref(const))
    if jetton_master or jetton_wallet:
        jt = (begin_cell()
              .store_address(Address(jetton_wallet) if jetton_wallet else None)
              .store_address(Address(jetton_master) if jetton_master else None)
              .store_bit(0).end_cell())
        root.store_bit(1).store_ref(jt)
    else:
        root.store_bit(0)
    return _b64(root.end_cell())


def _auction_v3r3_boc(*, ended=False, canceled=False, fee_factor=5, fee_base=100) -> str:
    fees = begin_cell().store_address(Address(FEE)).store_address(Address(ROY)).end_cell()
    const = (begin_cell()
             .store_address(Address(MP)).store_coins(10**9).store_coins(10**10)
             .store_uint(5, 7).store_uint(60, 17).store_address(Address(NFT))
             .store_uint(1790000000, 32).end_cell())
    root = (begin_cell()
            .store_bit(1 if ended else 0).store_bit(1 if canceled else 0)
            .store_address(Address(BID)).store_coins(2 * 10**9)
            .store_uint(1795000000, 32).store_uint(1800000000, 32)
            .store_address(Address(OWN)).store_uint(0, 64)
            .store_uint(fee_factor, 32).store_uint(fee_base, 32)
            .store_uint(10, 32).store_uint(100, 32)
            .store_ref(fees).store_ref(const))
    return _b64(root.end_cell())


def _auction_v3r2_boc() -> str:
    fees = (begin_cell()
            .store_address(Address(FEE)).store_uint(5, 32).store_uint(100, 32)
            .store_address(Address(ROY)).store_uint(10, 32).store_uint(100, 32).end_cell())
    const = (begin_cell()
             .store_int(0, 32).store_address(Address(MP))
             .store_coins(10**9).store_coins(0).store_coins(10**8)
             .store_uint(30, 32).store_address(Address(NFT)).store_uint(1790000000, 32).end_cell())
    root = (begin_cell()
            .store_bit(0).store_bit(1).store_bit(0)
            .store_address(Address(BID)).store_coins(3 * 10**9)
            .store_uint(1795000000, 32).store_uint(1800000000, 32)
            .store_address(Address(OWN)).store_ref(fees).store_ref(const))
    return _b64(root.end_cell())


def _offer_boc(*, version="v1r3_2026", complete=False, price=175 * 10**9, fee_factor=2, fee_base=100,
               roy_factor=0, roy_base=100, finish_at=1800000000) -> str:
    fees = (begin_cell()
            .store_address(Address(FEE)).store_uint(fee_factor, 32).store_uint(fee_base, 32)
            .store_address(Address(ROY)).store_uint(roy_factor, 32).store_uint(roy_base, 32).end_cell())
    root = begin_cell().store_bit(1 if complete else 0).store_uint(1796000000, 32).store_uint(finish_at, 32)
    if version != "v1":
        root.store_uint(0, 32)  # swap_at
    root.store_address(Address(MP)).store_address(Address(NFT)).store_address(Address(BID))
    root.store_coins(price).store_bit(0).store_ref(fees)
    return _b64(root.end_cell())


def test_auction_v4r1_v3r3_v3r2_decoders():
    v4 = auction_data.details(_auction_v4r1_boc(), "v4r1")
    assert v4 is not None and not v4.ended and not v4.canceled and v4.activated
    assert v4.nft == NFT and v4.owner == OWN and v4.last_bidder == BID
    assert v4.last_bid_nano == 12 * 10**9 and v4.min_bid_nano == 5 * 10**9 and v4.max_bid_nano == 50 * 10**9
    assert v4.fee_percent == Fraction(5, 1) and v4.royalty_percent == Fraction(10, 1)
    assert v4.min_step == 5 and v4.min_step_is_percent is True and not v4.is_jetton_mode and not v4.is_broken_state

    v4_jt = auction_data.details(_auction_v4r1_boc(jetton_master=JMINTER, jetton_wallet=JWALLET), "v4r1")
    assert v4_jt is not None and v4_jt.is_jetton_mode and v4_jt.jetton_master == JMINTER and not v4_jt.is_broken_state

    v4_broken = auction_data.details(_auction_v4r1_boc(jetton_master=JMINTER, jetton_wallet=None), "v4r1")
    assert v4_broken is not None and v4_broken.is_broken_state is True

    v33 = auction_data.details(_auction_v3r3_boc(ended=True), "v3r3")
    assert v33 is not None and v33.ended and v33.nft == NFT and v33.fee_percent == Fraction(5, 1)

    v32 = auction_data.details(_auction_v3r2_boc(), "v3r2")
    assert v32 is not None and v32.activated and not v32.min_step_is_percent and v32.min_step == 10**8
    assert v32.fee_wallet == FEE and v32.royalty_percent == Fraction(10, 1)

    assert auction_data.details("bad-boc", "v4r1") is None
    assert auction_data.details(_auction_v4r1_boc(), "v9") is None


def test_offer_v1_and_v1r3_decoders():
    o1 = offer_data.details(_offer_boc(version="v1", price=50 * 10**9, fee_factor=5), "v1")
    assert o1 is not None and not o1.complete and o1.price_nano == 50 * 10**9
    assert o1.nft == NFT and o1.buyer == BID and o1.fee_percent == Fraction(5, 1)

    o3 = offer_data.details(_offer_boc(version="v1r3_2026", complete=True, fee_factor=2, roy_factor=20), "v1r3_2026")
    assert o3 is not None and o3.complete and o3.price_nano == 175 * 10**9
    assert o3.fee_percent == Fraction(2, 1) and o3.royalty_percent == Fraction(20, 1)

    assert offer_data.details("not-a-boc", "v1r3") is None
    assert offer_data.details(_offer_boc(), "v99") is None


def test_sale_data_v4r1_fee_percent_on_real_fixture():
    import json
    from pathlib import Path

    fix = json.loads((Path(__file__).parent / "fixtures" / "gifts" / "sale_contracts.json").read_text())
    with_fee = [c for c in fix if c["version"] == "v4r1" and int(c["stack"][7]["value"], 16) > 0]
    assert with_fee
    got = sale_data.details(with_fee[0]["data_boc"], "v4r1")
    assert got is not None and got.fee_percent == Fraction(1, 1) and got.royalty_percent == Fraction(0, 1)
