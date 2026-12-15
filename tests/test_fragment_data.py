"""Unit tests for Fragment / Telegram `teleitem` BoC decoder (`fragment_data.py`)."""

from __future__ import annotations

import base64
from fractions import Fraction

from pytoniq_core import Address, begin_cell

from mena_agent.chain import fragment_data
from mena_agent.registry import load as load_registry

USERNAMES_COL = "0:80d78a35f955a14b679faa887ff4cd5bfc0f43b4a4eea2a7e6927f3701b273c2"
NUMBERS_COL = "0:0e41dc1dc3c9067ed24248580e12b3359818d83dee0304fabcf80845eafafdb2"
FAKE_COL = "0:9999999999999999999999999999999999999999999999999999999999999999"
FRAG_ROY = "0:408da3b28b6c065a593e10391269baaa9c5f8caebc0c69d9f0aabbab2a99256b"
GIFT_ROY = "0:68f3a076d3451a18fd41e05c71b4c020545d46b2757064e65825ded0c49bf02c"
OTHER_ROY = "0:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
OWN = "0:1111111111111111111111111111111111111111111111111111111111111111"
BEN = "0:2222222222222222222222222222222222222222222222222222222222222222"
BID = "0:3333333333333333333333333333333333333333333333333333333333333333"


def _b64(cell) -> str:
    return base64.b64encode(cell.to_boc()).decode()


def make_telemint_boc(
    *,
    collection: str = USERNAMES_COL,
    index: int = 123456,
    initialized: bool = True,
    owner: str | None = OWN,
    has_auction: bool = True,
    beneficiary: str = BEN,
    initial_min_bid: int = 10 * 10**9,
    min_bid: int = 11 * 10**9,
    max_bid: int = 0,
    min_bid_step: int = 5,
    min_extend_time: int = 3600,
    duration: int = 604800,
    end_time: int = 1797548512,
    last_bidder: str | None = BID,
    last_bid: int = 10 * 10**9,
    last_bid_ts: int = 1796943712,
    roy_num: int = 5,
    roy_den: int = 100,
    roy_addr: str = FRAG_ROY,
) -> str:
    cfg = begin_cell().store_uint(index, 256).store_address(Address(collection)).end_cell()
    if not initialized:
        root = begin_cell().store_ref(cfg).store_maybe_ref(None).end_cell()
        return _b64(root)

    content = begin_cell().store_uint(0, 8).end_cell()
    roy = begin_cell().store_uint(roy_num, 16).store_uint(roy_den, 16).store_address(Address(roy_addr)).end_cell()

    auction_cell = None
    if has_auction:
        lb_cell = None
        if last_bidder is not None:
            lb_cell = (
                begin_cell()
                .store_address(Address(last_bidder))
                .store_coins(last_bid)
                .store_uint(last_bid_ts, 32)
                .end_cell()
            )
        ast = begin_cell().store_maybe_ref(lb_cell).store_coins(min_bid).store_uint(end_time, 32).end_cell()
        acfg = (
            begin_cell()
            .store_address(Address(beneficiary))
            .store_coins(initial_min_bid)
            .store_coins(max_bid)
            .store_uint(min_bid_step, 8)
            .store_uint(min_extend_time, 32)
            .store_uint(duration, 32)
            .end_cell()
        )
        auction_cell = begin_cell().store_ref(ast).store_ref(acfg).end_cell()

    st = (
        begin_cell()
        .store_address(Address(owner) if owner else None)
        .store_ref(content)
        .store_maybe_ref(auction_cell)
        .store_ref(roy)
        .end_cell()
    )
    root = begin_cell().store_ref(cfg).store_maybe_ref(st).end_cell()
    return _b64(root)


def test_primary_mint_auction():
    boc = make_telemint_boc(owner=None, max_bid=0)
    td = fragment_data.details(boc)
    assert td is not None
    assert td.initialized is True
    assert td.owner is None
    assert td.collection == USERNAMES_COL
    assert td.has_auction is True
    assert td.is_buy_now is False
    assert td.beneficiary == BEN
    assert td.last_bidder == BID
    assert td.last_bid_nano == 10 * 10**9
    assert td.min_bid_nano == 11 * 10**9
    assert td.max_bid_nano == 0
    assert td.min_bid_step_percent == 5
    assert td.end_time == 1797548512
    assert td.royalty_percent == Fraction(5, 1)
    assert td.royalty_address == FRAG_ROY
    assert fragment_data.is_confirmed_fragment(td, load_registry()) is True


def test_secondary_buy_now_fixed_price():
    price = 4200 * 10**9
    boc = make_telemint_boc(
        collection=NUMBERS_COL,
        owner=OWN,
        beneficiary=OWN,
        initial_min_bid=price,
        min_bid=price,
        max_bid=price,
        last_bidder=None,
        last_bid=0,
        last_bid_ts=0,
    )
    td = fragment_data.details(boc)
    assert td is not None
    assert td.has_auction is True
    assert td.is_buy_now is True
    assert td.owner == OWN
    assert td.max_bid_nano == price
    assert td.last_bidder is None
    # Anonymous Numbers confirmed via Fragment's royalty wallet even if collection isn't in collections.json
    assert fragment_data.is_confirmed_fragment(td, load_registry()) is True


def test_auction_with_buyout_is_not_buy_now():
    boc = make_telemint_boc(
        initial_min_bid=10 * 10**9,
        min_bid=10 * 10**9,
        max_bid=50 * 10**9,
        last_bidder=None,
        last_bid=0,
    )
    td = fragment_data.details(boc)
    assert td is not None
    assert td.has_auction is True
    assert td.is_buy_now is False
    assert td.max_bid_nano == 50 * 10**9


def test_not_on_sale_and_uninitialized():
    td_idle = fragment_data.details(make_telemint_boc(has_auction=False, roy_addr=GIFT_ROY))
    assert td_idle is not None
    assert td_idle.initialized is True
    assert td_idle.has_auction is False
    assert td_idle.is_buy_now is False
    assert td_idle.owner == OWN
    assert fragment_data.is_confirmed_fragment(td_idle, load_registry()) is True

    td_uninit = fragment_data.details(make_telemint_boc(initialized=False))
    assert td_uninit is not None
    assert td_uninit.initialized is False
    assert td_uninit.has_auction is False
    assert td_uninit.owner is None


def test_unconfirmed_open_source_fork_not_called_fragment():
    boc = make_telemint_boc(collection=FAKE_COL, roy_addr=OTHER_ROY, roy_num=25, roy_den=100)
    td = fragment_data.details(boc)
    assert td is not None
    assert td.royalty_percent == Fraction(25, 1)
    assert fragment_data.is_confirmed_fragment(td, load_registry()) is False


def test_invalid_boc_returns_none():
    assert fragment_data.details(None) is None
    assert fragment_data.details("") is None
    assert fragment_data.details("not-a-boc") is None
