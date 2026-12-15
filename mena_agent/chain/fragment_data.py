"""Translator for Fragment / Telegram `teleitem` contracts (TelegramMessenger/telemint).

Verified bit-for-bit against github.com/TelegramMessenger/telemint (`telemint_common.fc`,
`telemint_item.fc`) and 97 live 2026 mainnet contracts across all 4 active code hashes
(Telegram Usernames, Anonymous Telegram Numbers, Telegram Gifts v1 & v2):

- root (`unpack_item_data`):
    ^config, maybe ^state
- config (`unpack_item_config`):
    index: uint256, collection_address: address
- state (`unpack_item_state`):
    owner_address: address (addr_none during primary mint auction),
    ^content, maybe ^auction, ^royalty_params
- royalty_params (`unpack_nft_royalty_params`):
    numerator: uint16, denominator: uint16, destination: address
- auction (`unpack_auction`, present only while auction or Buy Now listing is active):
    ^auction_state, ^auction_config
- auction_state (`unpack_auction_state`):
    maybe ^last_bid, min_bid: coins, end_time: uint32
- last_bid (`unpack_last_bid`):
    bidder_address: address, bid: coins, bid_ts: uint32
- auction_config (`unpack_auction_config`):
    beneficiary_address: address, initial_min_bid: coins, max_bid: coins,
    min_bid_step: uint8 (%), min_extend_time: uint32, duration: uint32

Fragment "Buy Now" (fixed-price purchase) is represented as an active auction with
`max_bid > 0 and max_bid == initial_min_bid` and no bids yet (`last_bid is None`).

Pure function, no network. Any parse error returns None.
"""

from __future__ import annotations

from fractions import Fraction
from typing import TYPE_CHECKING, NamedTuple

from pytoniq_core import Cell

if TYPE_CHECKING:
    from mena_agent.registry import Registry

VERSIONS = ("usernames", "numbers", "gifts_v1", "gifts_v2")

# Confirmed Fragment royalty payout wallets (verified on 97 live 2026 op=0x370fec51 settlements):
# - 0:408da3b2... : Fragment main wallet (Telegram Usernames, Anonymous Telegram Numbers)
# - 0:68f3a076... : Telegram Gifts royalty wallet (Fragment gifts v1 & v2)
FRAGMENT_ROYALTY_WALLETS = frozenset({
    "0:408da3b28b6c065a593e10391269baaa9c5f8caebc0c69d9f0aabbab2a99256b",
    "0:68f3a076d3451a18fd41e05c71b4c020545d46b2757064e65825ded0c49bf02c",
})


class TelemintDetails(NamedTuple):
    initialized: bool
    index: int
    collection: str | None
    owner: str | None
    has_auction: bool
    is_buy_now: bool
    beneficiary: str | None
    initial_min_bid_nano: int
    min_bid_nano: int
    max_bid_nano: int
    min_bid_step_percent: int
    min_extend_time: int
    duration: int
    end_time: int
    last_bidder: str | None
    last_bid_nano: int
    last_bid_ts: int
    royalty_address: str | None
    royalty_percent: Fraction | None


def _raw(address) -> str | None:
    return f"{address.wc}:{address.hash_part.hex()}" if address is not None else None


def _pct(numerator: int, denominator: int) -> Fraction | None:
    if denominator <= 0:
        return None
    return Fraction(numerator * 100, denominator)


def is_confirmed_fragment(td: TelemintDetails, registry: Registry) -> bool:
    """Confirm Fragment marketplace only by verified collection or verified Fragment royalty wallet,
    never by open-source code hash alone (ADR-0009)."""
    coll = registry.collection(td.collection) if td.collection else None
    if coll and (coll.primary_market == "Fragment" or coll.gift):
        return True
    if td.royalty_address and td.royalty_address in FRAGMENT_ROYALTY_WALLETS:
        return True
    return False


def details(data_boc: str | None) -> TelemintDetails | None:
    """Parse a Fragment/telemint item's storage cell (data BoC). Returns None on parse error."""
    if not data_boc:
        return None
    try:
        root = Cell.one_from_boc(data_boc).begin_parse()
        cfg = root.load_ref().begin_parse()
        index = cfg.load_uint(256)
        collection = _raw(cfg.load_address())
        state_cell = root.load_maybe_ref()

        if state_cell is None:
            return TelemintDetails(
                initialized=False,
                index=index,
                collection=collection,
                owner=None,
                has_auction=False,
                is_buy_now=False,
                beneficiary=None,
                initial_min_bid_nano=0,
                min_bid_nano=0,
                max_bid_nano=0,
                min_bid_step_percent=0,
                min_extend_time=0,
                duration=0,
                end_time=0,
                last_bidder=None,
                last_bid_nano=0,
                last_bid_ts=0,
                royalty_address=None,
                royalty_percent=None,
            )

        st = state_cell.begin_parse()
        owner = _raw(st.load_address())
        _content = st.load_ref()
        auction_cell = st.load_maybe_ref()
        roy = st.load_ref().begin_parse()
        roy_num = roy.load_uint(16)
        roy_den = roy.load_uint(16)
        roy_addr = _raw(roy.load_address())
        roy_pct = _pct(roy_num, roy_den)

        if auction_cell is None:
            return TelemintDetails(
                initialized=True,
                index=index,
                collection=collection,
                owner=owner,
                has_auction=False,
                is_buy_now=False,
                beneficiary=None,
                initial_min_bid_nano=0,
                min_bid_nano=0,
                max_bid_nano=0,
                min_bid_step_percent=0,
                min_extend_time=0,
                duration=0,
                end_time=0,
                last_bidder=None,
                last_bid_nano=0,
                last_bid_ts=0,
                royalty_address=roy_addr,
                royalty_percent=roy_pct,
            )

        ac = auction_cell.begin_parse()
        ast = ac.load_ref().begin_parse()
        acfg = ac.load_ref().begin_parse()

        last_bid_cell = ast.load_maybe_ref()
        min_bid = ast.load_coins()
        end_time = ast.load_uint(32)

        if last_bid_cell is not None:
            lb = last_bid_cell.begin_parse()
            last_bidder = _raw(lb.load_address())
            last_bid_nano = lb.load_coins()
            last_bid_ts = lb.load_uint(32)
        else:
            last_bidder = None
            last_bid_nano = 0
            last_bid_ts = 0

        beneficiary = _raw(acfg.load_address())
        initial_min_bid = acfg.load_coins()
        max_bid = acfg.load_coins()
        min_bid_step = acfg.load_uint(8)
        min_extend_time = acfg.load_uint(32)
        duration = acfg.load_uint(32)

        is_buy_now = max_bid > 0 and max_bid == initial_min_bid and last_bid_nano == 0

        return TelemintDetails(
            initialized=True,
            index=index,
            collection=collection,
            owner=owner,
            has_auction=True,
            is_buy_now=is_buy_now,
            beneficiary=beneficiary,
            initial_min_bid_nano=initial_min_bid,
            min_bid_nano=min_bid,
            max_bid_nano=max_bid,
            min_bid_step_percent=min_bid_step,
            min_extend_time=min_extend_time,
            duration=duration,
            end_time=end_time,
            last_bidder=last_bidder,
            last_bid_nano=last_bid_nano,
            last_bid_ts=last_bid_ts,
            royalty_address=roy_addr,
            royalty_percent=roy_pct,
        )
    except Exception:
        return None
