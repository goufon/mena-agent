"""Regression unit tests for PR #31: Teleitem Auction-Lock & Untrusted-Marketplace Honeypot guards,
index/snipe filtering, and stale BUY_LISTING_SOLD date protection. Zero live network calls.
"""

from __future__ import annotations

import base64

import pytest
from pytoniq_core import Address, begin_cell

from mena_agent.chain import sale_data
from mena_agent.journal import PaperJournal
from mena_agent.monitor import MonitorConfig, run_watch_cycle
from mena_agent.registry import load as load_registry
from mena_agent.tools.gifts.fetch import recent_price_changes, sale_prices
from mena_agent.tools.offer import adapters
from mena_agent.tools.offer.analyze import analyze as analyze_offer

NOW = 1_798_290_000
SELLER = "0:a87597fd1703ee3960c66d8e6e10c13dcf45d6ac228f55c23e8db7e8da6fff58"
NFT = "0:c67b210b89299b66b8c9f23e0187c794c41f735fcc11ec2e0a153b22e3757a05"
SALE_CONTRACT = "0:95dd6c166c38bd0f3c83f757be45bed9a331bc5366e50de515bbfbe2ce01140d"
GETGEMS_SALES = "0:584ee61b2dff0837116d0fcb5078d93964bcbe9c05fd6a141b1bfca5d6a43e18"
GETGEMS_FEE = "0:bee7a3d7b8c06f9552032c3880a56a74b702ad8b224f42bfb1ac1c33bd719080"
ROYALTY = "0:408da3b28b6c065a593e10391269baaa9c5f8caebc0c69d9f0aabbab2a99256b"
UNKNOWN_MP = "0:" + "7" * 64


@pytest.fixture(scope="module")
def reg():
    return load_registry()


def _make_v4r1_boc(
    *,
    marketplace: str,
    owner: str = SELLER,
    nft: str = NFT,
    price_nano: int = 29 * 10**9,
    fee_u17: int = 0,
    roy_u17: int = 0,
    complete: bool = False,
) -> str:
    st = (
        begin_cell()
        .store_address(Address(GETGEMS_FEE))
        .store_address(Address(ROYALTY))
        .store_uint(fee_u17, 17)
        .store_uint(roy_u17, 17)
        .store_address(Address(nft))
        .store_uint(NOW - 300, 32)
        .end_cell()
    )
    root = (
        begin_cell()
        .store_uint(1 if complete else 0, 1)
        .store_address(Address(marketplace))
        .store_address(Address(owner))
        .store_coins(price_nano)
        .store_uint(0, 32)
        .store_uint(0, 64)
        .store_ref(st)
        .store_uint(0, 1)  # empty jetton dict
        .end_cell()
    )
    return base64.b64encode(root.to_boc()).decode()


def _make_teleitem_auction_boc(*, owner: str = SALE_CONTRACT, has_auction: bool = True) -> str:
    content = begin_cell().store_uint(0, 8).end_cell()
    roy = begin_cell().store_uint(5, 16).store_uint(100, 16).store_address(Address(ROYALTY)).end_cell()
    auction_cell = None
    if has_auction:
        astate = begin_cell().store_maybe_ref(None).store_coins(100 * 10**9).store_uint(NOW + 86400, 32).end_cell()
        acfg = (
            begin_cell()
            .store_address(Address(SELLER))
            .store_coins(100 * 10**9)
            .store_coins(0)
            .store_uint(5, 8)
            .store_uint(3600, 32)
            .store_uint(7 * 86400, 32)
            .end_cell()
        )
        auction_cell = begin_cell().store_ref(astate).store_ref(acfg).end_cell()
    st = (
        begin_cell()
        .store_address(Address(owner))
        .store_ref(content)
        .store_maybe_ref(auction_cell)
        .store_ref(roy)
        .end_cell()
    )
    cfg = begin_cell().store_uint(1, 256).store_address(Address(SELLER)).end_cell()
    root = begin_cell().store_ref(cfg).store_maybe_ref(st).end_cell()
    return base64.b64encode(root.to_boc()).decode()


def test_honeypot_v4r1_self_marketplace_and_teleitem_auction_lock_raise_critical(reg):
    """Exact Toy Bears #36946 (#122) honeypot replay: authentic Getgems v4r1 code with
    marketplace==owner + active Teleitem auction must raise BOTH CRITICAL signals and never confirm Getgems."""
    v4_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "v4r1")
    telemint_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "telemint")
    honeypot_boc = _make_v4r1_boc(marketplace=SELLER, owner=SELLER, fee_u17=0)
    teleitem_locked_boc = _make_teleitem_auction_boc(owner=SALE_CONTRACT, has_auction=True)

    sd = sale_data.details(honeypot_boc, "v4r1")
    assert sd is not None
    assert sale_data.is_untrusted_marketplace(sd, "v4r1", reg) == "seller_is_marketplace"

    # Legitimate Getgems sale (marketplace = Getgems Sales) MUST pass cleanly!
    legit_boc = _make_v4r1_boc(marketplace=GETGEMS_SALES, owner=SELLER, fee_u17=5_000)
    sd_legit = sale_data.details(legit_boc, "v4r1")
    assert sd_legit is not None and sale_data.is_untrusted_marketplace(sd_legit, "v4r1", reg) is None

    # Direct unknown zero-fee marketplace MUST also be caught!
    untrusted_boc = _make_v4r1_boc(marketplace=UNKNOWN_MP, owner=SELLER, fee_u17=0)
    sd_untrusted = sale_data.details(untrusted_boc, "v4r1")
    assert sd_untrusted is not None and sale_data.is_untrusted_marketplace(sd_untrusted, "v4r1", reg) == "untrusted_zero_fee_marketplace"

    bundle = {
        "fetched_at": NOW,
        "offer": adapters.from_sale(NFT, str(29 * 10**9), seller=SELLER, contract=SALE_CONTRACT, platform="direct"),
        "wallets": {"wallets": [], "links": [], "paid_cycles": [], "round_trips": {}, "errors": []},
        "nft_order": [NFT],
        "nft_batch": {
            NFT: {"address": NFT, "owner": SALE_CONTRACT, "real_owner": SELLER, "on_sale": True, "sale_contract": SALE_CONTRACT, "name": "Toy Bears #36946"}
        },
        "sbt_flags": {NFT: False},
        "nft_account_states": {NFT: {"code_hash": telemint_hash, "data_boc": teleitem_locked_boc, "status": "active"}},
        "deep_nfts": {},
        "jetton_order": [],
        "jettons": {},
        "jetton_balances": {},
        "contract_state": {"deployed": True, "status": "active", "code_hash": v4_hash, "data_boc": honeypot_boc},
        "gift_floors": {},
    }
    res = analyze_offer(bundle, reg)
    crit_codes = {s["code"] for s in res["signals"] if s["severity"] == "critical"}
    assert "seller_controls_sale_marketplace" in crit_codes
    assert "nft_auction_locked" in crit_codes
    assert res["contract"].get("confirmed_marketplace") is None
    assert res["nfts"][0].get("auction_locked") is True


    # Two-wallet + non-zero fee v4r1 bypass attempt: must still strip confirmed_marketplace and raise HIGH!
    bypass_boc = _make_v4r1_boc(marketplace=UNKNOWN_MP, owner=SELLER, fee_u17=10)
    bypass_bundle = dict(
        bundle,
        contract_state={"deployed": True, "status": "active", "code_hash": v4_hash, "data_boc": bypass_boc},
        nft_account_states={NFT: {"code_hash": telemint_hash, "data_boc": _make_teleitem_auction_boc(owner=SALE_CONTRACT, has_auction=False), "status": "active"}},
    )
    bypass_res = analyze_offer(bypass_bundle, reg)
    high_codes = {s["code"] for s in bypass_res["signals"] if s["severity"] == "high"}
    assert "untrusted_v4r1_marketplace" in high_codes
    assert bypass_res["contract"].get("confirmed_marketplace") is None


def test_indexer_and_change_price_drop_honeypot_sales(reg):
    """Self-deployed marketplace==owner contracts must NOT enter listing index or drop collection floors."""
    v4_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "v4r1")
    honeypot_boc = _make_v4r1_boc(marketplace=SELLER, owner=SELLER, price_nano=29 * 10**9, fee_u17=0)
    legit_nft = "0:" + "2" * 64
    legit_contract = "0:" + "3" * 64
    legit_boc = _make_v4r1_boc(marketplace=GETGEMS_SALES, owner=SELLER, nft=legit_nft, price_nano=48 * 10**9, fee_u17=5_000)

    class _FakeTC:
        def get(self, path: str, params=None):
            if path == "/messages":
                return {"messages": [{"destination": SALE_CONTRACT.upper(), "created_at": NOW}, {"destination": legit_contract.upper(), "created_at": NOW}]}
            if path == "/accountStates":
                return {
                    "accounts": [
                        {"address": SALE_CONTRACT.upper(), "code_hash": v4_hash, "data_boc": honeypot_boc},
                        {"address": legit_contract.upper(), "code_hash": v4_hash, "data_boc": legit_boc},
                    ]
                }
            return {}

    prices, _ = sale_prices(
        _FakeTC(),
        [
            {"address": NFT, "on_sale": True, "sale_contract": SALE_CONTRACT},
            {"address": legit_nft, "on_sale": True, "sale_contract": legit_contract},
        ],
        reg,
        now_ts=NOW,
    )
    assert NFT not in prices
    assert legit_nft in prices and prices[legit_nft].nano == 48 * 10**9

    updates, _, _ = recent_price_changes(_FakeTC(), reg, since_utime=NOW - 60)
    # Honeypot is marked complete=True so it is purged if previously indexed; legit stays active!
    assert updates[NFT][1].complete is True
    assert updates[legit_nft][1].complete is False and updates[legit_nft][1].nano == 48 * 10**9


def test_monitor_ignores_stale_historical_sale_before_position_created(reg, tmp_path):
    """Regression for #122: when a sale contract is cancelled, a historical sale from a month
    earlier MUST trigger BUY_LISTING_DELISTED (not BUY_LISTING_SOLD with fake profit!)."""
    v4_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "v4r1")
    completed_boc = _make_v4r1_boc(marketplace=GETGEMS_SALES, owner=SELLER, price_nano=29 * 10**9, complete=True)

    class _FakeTC:
        def get(self, path: str, params=None):
            if path == "/accountStates":
                return {"accounts": [{"address": SALE_CONTRACT.upper(), "code_hash": v4_hash, "data_boc": completed_boc}]}
            return {}

    def _stale_history(addr, **kw):
        return {
            "sales": [
                {
                    "kind": "sale",
                    "time": "2026-11-27T08:53:02Z",
                    "marketplace": "Getgems",
                    "payment": [{"currency": "GRAM", "value": "42", "exact": True}],
                },
            ]
        }

    with PaperJournal(tmp_path / "j.sqlite", starting_bankroll_gram=200) as j:
        j.record_decision(
            action="buy", strategy="rare_hold", asset_address=NFT, contract_address=SALE_CONTRACT,
            collection="Toy Bears", marketplace="Getgems", entry_gram=29, target_exit_gram=49.5,
            offer_checked=True, thesis="Open buy for stale sale date regression test", now_ts=NOW - 300,
        )
        res = run_watch_cycle(
            client=_FakeTC(), journal=j, registry=reg,
            config=MonitorConfig(auto_settle=True, scan_market=False),
            state_path=tmp_path / "state.json",
            history_fn=_stale_history,
            now=lambda: float(NOW),
        )
        kinds = [e.kind for e in res["events"]]
        assert "BUY_LISTING_SOLD" not in kinds
        assert "BUY_LISTING_DELISTED" in kinds
