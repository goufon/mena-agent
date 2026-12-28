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
    assert sd_untrusted is not None and sale_data.is_untrusted_marketplace(sd_untrusted, "v4r1", reg) == "untrusted_marketplace"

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


    # C2: Two-wallet + tiny non-zero fee (mp_fee_u17=1, 0.001%) v4r1 bypass attempt MUST raise CRITICAL
    # `untrusted_sale_marketplace` (counted in signals_summary.critical), strip confirmed_marketplace,
    # AND be rejected by `sale_data.is_untrusted_marketplace`!
    bypass_boc = _make_v4r1_boc(marketplace=UNKNOWN_MP, owner=SELLER, fee_u17=1)
    sd_bypass = sale_data.details(bypass_boc, "v4r1")
    assert sd_bypass is not None and sale_data.is_untrusted_marketplace(sd_bypass, "v4r1", reg) == "untrusted_marketplace"
    bypass_bundle = dict(
        bundle,
        contract_state={"deployed": True, "status": "active", "code_hash": v4_hash, "data_boc": bypass_boc},
        nft_account_states={NFT: {"code_hash": telemint_hash, "data_boc": _make_teleitem_auction_boc(owner=SALE_CONTRACT, has_auction=False), "status": "active"}},
    )
    bypass_res = analyze_offer(bypass_bundle, reg)
    bypass_crit = {s["code"] for s in bypass_res["signals"] if s["severity"] == "critical"}
    assert "untrusted_sale_marketplace" in bypass_crit
    assert bypass_res["signals_summary"]["critical"] >= 1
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


def _make_snake_cell(payload: bytes):
    """Build a TON snake-cell chain for payloads > 127 bytes."""
    chunks = [payload[i : i + 100] for i in range(0, len(payload), 100)] or [b""]
    cell = None
    for ch in reversed(chunks):
        b = begin_cell().store_bytes(ch)
        if cell is not None:
            b.store_ref(cell)
        cell = b.end_cell()
    return cell


def test_wave1_c6_unknown_unsupported_and_corrupted_contract_no_offer_error(reg):
    """C6: check_offer_contract must NEVER crash with OfferError on unknown code, v2 sale, or bad BOC."""
    from mena_agent.tools.offer import check_offer_contract

    v2_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "v2")
    v4_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "v4r1")
    unknown_hash = "Z" * 43 + "="

    class _TC:
        def __init__(self, code_hash: str, data_boc: str):
            self._code_hash = code_hash
            self._data_boc = data_boc

        def get(self, path: str, params=None):
            if path == "/accountStates":
                return {"accounts": [{"address": SALE_CONTRACT.upper(), "status": "active", "code_hash": self._code_hash, "data_boc": self._data_boc}]}
            return {}

    for label, ch, boc, expect_code in (
        ("unknown", unknown_hash, "te6ccgEBAQEAAgAAAA==", "unknown_contract_code"),
        ("v2_unsupported", v2_hash, "te6ccgEBAQEAAgAAAA==", "contract_data_unreadable"),
        ("v4_corrupted", v4_hash, "te6ccgEBAQEAAgAAAA==", "contract_data_unreadable"),
    ):
        res = check_offer_contract(SALE_CONTRACT, response_format="concise", client=_TC(ch, boc))
        assert not res.get("errors"), f"{label}: unexpected errors {res.get('errors')}"
        codes = {s["code"] for s in res.get("signals") or []}
        assert expect_code in codes, f"{label}: expected {expect_code}, got {codes}"


def test_wave1_c7_m8_snake_cell_attributes_merkle_root_and_underfunded_collection_offer(reg):
    """C7 + M8: Getgems v2 snake-cell > 127B & corrupted attrs fail-closed; Marketapp merkle_root_hex
    sets trait_filtered=True; underfunded CollectionOffer is excluded from active Instant Sell floors."""
    import json
    from mena_agent.chain import getgems_swap_data, marketapp_data
    from mena_agent.tools.market.analyze import analyze_instant_sell

    coll_addr = "0:" + "4" * 64
    buyer_addr = "0:" + "5" * 64
    v2_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "collection_offer" and cc.version == "v2")
    ma_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "collection_offer" and cc.version == "marketapp_v1")

    def _make_gg_v2(attrs_cell, price_nano: int = 20 * 10**9) -> str:
        fees = (
            begin_cell()
            .store_address(Address(GETGEMS_SALES))
            .store_address(Address(GETGEMS_FEE))
            .store_address(Address(ROYALTY))
            .store_uint(2, 16).store_uint(100, 16)
            .store_uint(0, 16).store_uint(100, 16)
            .end_cell()
        )
        mb = begin_cell().store_uint(NOW - 100, 32).store_uint(0, 16).store_address(Address(coll_addr))
        if attrs_cell is not None:
            mb.store_ref(attrs_cell)
        root = (
            begin_cell()
            .store_uint(1, 256)
            .store_address(Address(buyer_addr))
            .store_uint(0, 1)
            .store_coins(price_nano)
            .store_uint(3, 20)
            .store_uint(0, 20)
            .store_uint(NOW + 86400, 32)
            .store_uint(0, 66)
            .store_ref(fees)
            .store_ref(mb.end_cell())
            .end_cell()
        )
        return base64.b64encode(root.to_boc()).decode()

    # 1. Snake-cell JSON > 127 bytes MUST parse cleanly and mark trait_filtered=True
    long_json = json.dumps([
        {"trait": "Model", "values": ["Pixel Bloom", "Golden Phoenix", "Cosmic Dragon", "Diamond Crown"]},
        {"trait": "Backdrop", "values": ["Onyx Black", "Midnight Blue", "Obsidian Night"]},
    ]).encode("utf-8")
    assert len(long_json) > 127
    co_snake = getgems_swap_data.collection_offer_details(_make_gg_v2(_make_snake_cell(long_json)), "v2")
    assert co_snake is not None and co_snake.trait_filtered is True and len(co_snake.attributes) == 2

    # 2. Corrupted non-empty filter cell MUST fail-closed (trait_filtered=True)
    co_bad = getgems_swap_data.collection_offer_details(_make_gg_v2(begin_cell().store_bytes(b"{broken").end_cell()), "v2")
    assert co_bad is not None and co_bad.trait_filtered is True

    # 3. Marketapp CollectionOffer with non-zero merkle_root_hex (no whitelist_url) MUST set trait_filtered=True
    r0 = (
        begin_cell()
        .store_uint(1, 3)
        .store_uint(NOW - 100, 32)
        .store_uint(NOW + 86400, 32)
        .store_coins(20 * 10**9)
        .store_coins(200_000_000)  # accumulated_fee -> filled_count=1
        .store_coins(0)
        .end_cell()
    )
    r1 = begin_cell().store_address(Address(GETGEMS_FEE)).store_coins(200_000_000).store_address(Address(ROYALTY)).store_coins(0).end_cell()
    r2 = begin_cell().store_address(Address(coll_addr)).end_cell()
    ma_root = (
        begin_cell()
        .store_address(Address(buyer_addr))
        .store_address(Address(GETGEMS_SALES))
        .store_uint(0xABCD, 256)
        .store_ref(r0)
        .store_ref(r1)
        .store_ref(r2)
        .end_cell()
    )
    ma_boc = base64.b64encode(ma_root.to_boc()).decode()
    co_ma = marketapp_data.collection_offer_details(ma_boc)
    assert co_ma is not None and co_ma.merkle_root_hex is not None and co_ma.trait_filtered is True
    assert co_ma.filled_count == 1

    # 4. M8: Underfunded CollectionOffer (balance < price_per_item) must be inactive in analyze_instant_sell
    c_clean_boc = _make_gg_v2(None, price_nano=25 * 10**9)
    c_addr_under = "0:" + "8" * 64
    c_addr_ma = "0:" + "9" * 64
    res_is = analyze_instant_sell(
        {
            "fetched_at": NOW,
            "api_offers": [],
            "account_states": {
                c_addr_under: {"code_hash": v2_hash, "data_boc": c_clean_boc, "balance": str(1 * 10**9)},
                c_addr_ma: {"code_hash": ma_hash, "data_boc": ma_boc, "balance": str(50 * 10**9)},
            },
            "fixed_floors": {coll_addr: {"floor_nano": 35 * 10**9, "priced_count": 10}},
            "liquidity_by_collection": {},
        },
        reg,
        collection_address=coll_addr,
        only_gifts=False,
    )
    by_c = {o["contract"]: o for o in res_is["items"]}
    assert by_c[c_addr_under]["active"] is False  # underfunded!
    assert by_c[c_addr_ma]["trait_filtered"] is True  # merkle_root_hex!
    assert by_c[c_addr_ma]["active"] is True

    # 5. M8 in analyze_offer: underfunded CollectionOffer raises CRITICAL `offer_underfunded`
    from mena_agent.tools.offer.schema import build_offer
    res_co = analyze_offer(
        {
            "fetched_at": NOW,
            "offer": build_offer(
                kind="offer",
                platform="getgems",
                side1={"wallet": buyer_addr},
                contract_address=c_addr_under,
                allow_empty=True,
            ),
            "wallets": {"wallets": [], "links": [], "paid_cycles": [], "round_trips": {}, "errors": []},
            "nft_order": [],
            "nft_batch": {},
            "sbt_flags": {},
            "nft_account_states": {},
            "deep_nfts": {},
            "jetton_order": [],
            "jettons": {},
            "jetton_balances": {},
            "contract_state": {"deployed": True, "status": "active", "code_hash": v2_hash, "data_boc": c_clean_boc, "balance": str(1 * 10**9)},
            "gift_floors": {},
        },
        reg,
    )
    assert any(s["code"] == "offer_underfunded" and s["severity"] == "critical" for s in res_co["signals"])


def test_wave1_h4_m6_journal_guards_fixprice_mismatch_and_hygiene(reg, tmp_path):
    """H4 + M6: PaperJournal blocks entry=0, duplicate open NFT, CRITICAL signals; filled supports NFT
    override; MCP schema requires asset_address & collection; hygiene catches Telegram tokens & seeds."""
    import importlib.util
    from pathlib import Path
    from mena_agent.journal import build_journal_tools

    # 1. H4 PaperJournal guards + filled asset_address update
    with PaperJournal(tmp_path / "j.sqlite", starting_bankroll_gram=200) as j:
        with pytest.raises(ValueError, match="entry_gram"):
            j.record_decision(action="buy", entry_gram=0, asset_address=NFT, collection="Toy Bears", thesis="zero entry invalid")
        with pytest.raises(ValueError, match="CRITICAL"):
            j.record_decision(
                action="buy", entry_gram=10, asset_address=NFT, collection="Toy Bears",
                signals=["nft_auction_locked"], thesis="cannot buy honeypot",
            )
        j.record_decision(action="watch_auction", entry_gram=15, target_exit_gram=22, asset_address=NFT, collection="Toy Bears", thesis="valid first watch")
        with pytest.raises(ValueError, match="уже открыта позиция"):
            j.record_decision(action="buy", entry_gram=15, target_exit_gram=22, asset_address=NFT, collection="Toy Bears", thesis="duplicate open NFT")

        coll = "0:" + "4" * 64
        cb = j.record_decision(action="collection_bid", entry_gram=12, target_exit_gram=18, asset_address=coll, collection="Toy Bears", thesis="collection bid")
        filled = j.close_position(cb["id"], outcome="filled", actual_entry_gram=12, asset_address="0:" + "6" * 64)
        assert filled["action"] == "buy" and filled["asset_address"] == "0:" + "6" * 64

        tools = build_journal_tools(j)
        req = set(tools["paper_record_decision"].input_schema["required"])
        assert {"asset_address", "collection"} <= req

    # 2. H4 fixprice_sale NFT/owner/jetton mismatch check in analyze_offer
    v4_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "v4r1")
    other_nft = "0:" + "b" * 64
    legit_boc = _make_v4r1_boc(marketplace=GETGEMS_SALES, owner=SELLER, nft=other_nft, price_nano=0, fee_u17=5_000)
    res = analyze_offer(
        {
            "fetched_at": NOW,
            "offer": adapters.from_sale(NFT, str(29 * 10**9), seller="0:" + "c" * 64, contract=SALE_CONTRACT, platform="getgems"),
            "wallets": {"wallets": [], "links": [], "paid_cycles": [], "round_trips": {}, "errors": []},
            "nft_order": [NFT],
            "nft_batch": {NFT: {"address": NFT, "owner": SALE_CONTRACT, "real_owner": SELLER, "on_sale": True, "sale_contract": SALE_CONTRACT}},
            "sbt_flags": {NFT: False},
            "nft_account_states": {},
            "deep_nfts": {},
            "jetton_order": [],
            "jettons": {},
            "jetton_balances": {},
            "contract_state": {"deployed": True, "status": "active", "code_hash": v4_hash, "data_boc": legit_boc},
            "gift_floors": {},
        },
        reg,
    )
    crit = {s["code"] for s in res["signals"] if s["severity"] == "critical"}
    assert "contract_terms_mismatch" in crit and "contract_price_mismatch" in crit

    # 3. M6 check_repo_hygiene catches Telegram bot tokens & TON mnemonics
    spec = importlib.util.spec_from_file_location("hyg", Path(__file__).resolve().parents[1] / "scripts" / "check_repo_hygiene.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    pats = dict((n, p) for n, p, _ in mod.SECRET_PATTERNS)
    assert pats["telegram_bot_token"].search("123456789:AA" + "x" * 33)
    assert pats["secret_assignment"].search("GETGEMS_API_KEY=" + "a" * 24)
    assert pats["wallet_or_bot_secret"].search("TON_" + "MNEMONIC='word1 word2 word3 word4 word5'")
    assert pats["telegram_bot_token"].search("https://api.telegram.org/bot123456789:AA" + "x" * 32 + "-/getUpdates")


def test_wave1_review_fixes_watch_promote_critical_codes_snake_depth_and_completed_offers(reg, tmp_path):
    """Regression suite for independent XHigh review findings (HIGH #1-#6, MEDIUM #1-#4, LOW #3)."""
    from mena_agent.chain import getgems_swap_data, marketapp_data, sale_data
    from mena_agent.tools.market.analyze import analyze_instant_sell
    from mena_agent.tools.nft_history.analyze import _current_owner
    from mena_agent.tools.offer import _offer_from_contract_state
    from mena_agent.tools.offer.schema import build_offer

    # 1. HIGH #1 + MEDIUM #4: watch_auction -> bid promotes cleanly, while duplicate buy/filled still blocks
    nft_a = "0:" + "1" * 64
    nft_b = "0:" + "2" * 64
    coll_addr = "0:" + "4" * 64
    with PaperJournal(tmp_path / "j2.sqlite", starting_bankroll_gram=200) as j:
        w = j.record_decision(
            action="watch_auction", strategy="auction_instant_arb",
            entry_gram=20, target_exit_gram=32, est_fee_gram=1.5,
            asset_address=nft_a, collection="Toy Bears", marketplace="Fragment", offer_checked=True,
            signals=["paid_cycles"],
            thesis="Watch auction plan",
        )
        assert w["available_cash_gram"] == "200"
        b = j.record_decision(
            action="bid", entry_gram=19, target_exit_gram=32, est_fee_gram=1.5,
            asset_address=nft_a, collection="Toy Bears", marketplace="Fragment", offer_checked=True,
            thesis="Entered auction in last 30m",
        )
        assert b["id"] == w["id"] and b["action"] == "bid" and b["promoted_from_watch"] is True
        assert b["strategy"] == "auction_instant_arb" and "paid_cycles" in b["signals"]
        assert b["available_cash_gram"] == "179.5"
        assert len(j.list_decisions(status="closed")) == 0  # no fake cancelled!

        # Duplicate bid/buy on already-open bid is still blocked
        with pytest.raises(ValueError, match="уже открыта позиция"):
            j.record_decision(action="bid", entry_gram=18, asset_address=nft_a, collection="Toy Bears", thesis="dup bid")

        # MEDIUM #4: closing collection_bid into an NFT that already has an open position is blocked
        cb = j.record_decision(action="collection_bid", entry_gram=12, target_exit_gram=18, asset_address=coll_addr, collection="Toy Bears", thesis="pool bid")
        with pytest.raises(ValueError, match="уже открыта позиция"):
            j.close_position(cb["id"], outcome="filled", actual_entry_gram=12, asset_address=nft_a)

        # HIGH #2: normalized & complete CRITICAL_SIGNAL_CODES catches uppercase/prefixed & nft_trap/escrow_required_zero
        for bad_sig in ("nft_trap", "escrow_required_zero", "NFT_AUCTION_LOCKED", "critical:untrusted_sale_marketplace"):
            with pytest.raises(ValueError, match="CRITICAL"):
                j.record_decision(action="buy", entry_gram=10, asset_address=nft_b, collection="Toy Bears", signals=[bad_sig], thesis="blocked")

    # 2. HIGH #3 + LOW #3: 2-wallet v4r1 with legit GETGEMS_FEE must NOT claim platform="getgems" or sale_marketplace="Getgems"
    v4_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "v4r1")
    untrusted_mp = "0:" + "f" * 64
    spoof_boc = _make_v4r1_boc(marketplace=untrusted_mp, owner=SELLER, nft=NFT, price_nano=29 * 10**9, fee_u17=1)
    sd_spoof = sale_data.details(spoof_boc, "v4r1")
    assert sd_spoof is not None and sale_data.is_untrusted_marketplace(sd_spoof, "v4r1", None) == "untrusted_marketplace"
    o_spoof = _offer_from_contract_state(
        client=None,
        contract_addr=SALE_CONTRACT,
        acc={"status": "active", "code_hash": v4_hash, "data_boc": spoof_boc},
        registry=reg,
    )
    assert o_spoof is not None and o_spoof["platform"] == "direct"

    class _Acc:
        code_hash = v4_hash

    own_info = _current_owner(
        {"owner_address": SALE_CONTRACT, "on_sale": True},
        kinds={},
        account_states={SALE_CONTRACT: _Acc()},
        registry=reg,
        nft=NFT,
        owner_sale_boc=spoof_boc,
    )
    assert "sale_marketplace" not in own_info

    # 3. HIGH #6: fixprice_sale multi-NFT and jetton-payment mismatches
    legit_gram_boc = _make_v4r1_boc(marketplace=GETGEMS_SALES, owner=SELLER, nft=NFT, price_nano=29 * 10**9, fee_u17=5_000)
    res_multi = analyze_offer(
        {
            "fetched_at": NOW,
            "offer": build_offer(
                kind="sale",
                platform="getgems",
                side1={"wallet": SELLER, "nfts": [NFT, nft_b]},
                side2={"jettons": [{"minter": "0:" + "7" * 64, "amount": 100 * 10**6}]},
                contract_address=SALE_CONTRACT,
            ),
            "wallets": {"wallets": [], "links": [], "paid_cycles": [], "round_trips": {}, "errors": []},
            "nft_order": [NFT, nft_b],
            "nft_batch": {NFT: {"address": NFT, "owner": SALE_CONTRACT, "real_owner": SELLER, "on_sale": True, "sale_contract": SALE_CONTRACT}},
            "sbt_flags": {NFT: False, nft_b: False},
            "nft_account_states": {},
            "deep_nfts": {},
            "jetton_order": [],
            "jettons": {},
            "jetton_balances": {},
            "contract_state": {"deployed": True, "status": "active", "code_hash": v4_hash, "data_boc": legit_gram_boc},
            "gift_floors": {},
        },
        reg,
    )
    crit_multi = [s["code"] for s in res_multi["signals"] if s["severity"] == "critical"]
    assert crit_multi.count("contract_terms_mismatch") >= 2  # multi-NFT AND missing jetton payment!

    # 4. MEDIUM #1 + #2 + #3: price=0 CollectionOffer doesn't crash; snake depth > 16 fails closed;
    # completed/filled CollectionOffer does NOT false-fire offer_underfunded and is inactive in analyze_instant_sell
    v2_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "collection_offer" and cc.version == "v2")
    buyer_addr = "0:" + "5" * 64

    def _gg_v2(price_nano: int, *, complete: int = 0, total: int = 1, filled: int = 0, attrs_cell=None) -> str:
        fees = (
            begin_cell()
            .store_address(Address(GETGEMS_SALES)).store_address(Address(GETGEMS_FEE)).store_address(Address(ROYALTY))
            .store_uint(2, 16).store_uint(100, 16).store_uint(0, 16).store_uint(100, 16).end_cell()
        )
        mb = begin_cell().store_uint(NOW - 100, 32).store_uint(0, 16).store_address(Address(coll_addr))
        if attrs_cell is not None:
            mb.store_ref(attrs_cell)
        root = (
            begin_cell()
            .store_uint(1, 256).store_address(Address(buyer_addr)).store_uint(complete, 1)
            .store_coins(price_nano).store_uint(total, 20).store_uint(filled, 20)
            .store_uint(NOW + 86400, 32).store_uint(0, 66)
            .store_ref(fees).store_ref(mb.end_cell()).end_cell()
        )
        return base64.b64encode(root.to_boc()).decode()

    # MEDIUM #1: price=0 valid CollectionOffer v2 does not raise OfferError
    zero_co_boc = _gg_v2(0)
    o_zero = _offer_from_contract_state(
        client=None, contract_addr="0:" + "8" * 64,
        acc={"status": "active", "code_hash": v2_hash, "data_boc": zero_co_boc}, registry=reg,
    )
    assert o_zero is not None and o_zero["contract"]["expected_kind"] == "collection_offer"

    # MEDIUM #2: snake-cell deeper than 16 empty cells + hidden filter at depth 17 fails closed
    deep = begin_cell().store_bytes(b'[{"trait":"Model","values":["Rare"]}]').end_cell()
    for _ in range(17):
        deep = begin_cell().store_ref(deep).end_cell()
    co_deep = getgems_swap_data.collection_offer_details(_gg_v2(10 * 10**9, attrs_cell=deep), "v2")
    assert co_deep is not None and co_deep.trait_filtered is True

    # MEDIUM #2 (Marketapp): non-0x01 ref in r2 fails closed even with merkle_root == 0
    r0 = begin_cell().store_uint(1, 3).store_uint(NOW - 100, 32).store_uint(NOW + 86400, 32).store_coins(20 * 10**9).store_coins(0).store_coins(0).end_cell()
    r1 = begin_cell().store_address(Address(GETGEMS_FEE)).store_coins(200_000_000).store_address(Address(ROYALTY)).store_coins(0).end_cell()
    r2_bad = begin_cell().store_address(Address(coll_addr)).store_ref(begin_cell().store_bytes(b"\x02custom").end_cell()).end_cell()
    ma_bad_boc = base64.b64encode(
        begin_cell().store_address(Address(buyer_addr)).store_address(Address(GETGEMS_SALES)).store_uint(0, 256)
        .store_ref(r0).store_ref(r1).store_ref(r2_bad).end_cell().to_boc()
    ).decode()
    co_ma_bad = marketapp_data.collection_offer_details(ma_bad_boc)
    assert co_ma_bad is not None and co_ma_bad.trait_filtered is True

    # MEDIUM #3: completed (or 1/1 filled) CollectionOffer does NOT emit offer_underfunded, and is inactive in analyze_instant_sell
    filled_boc = _gg_v2(25 * 10**9, complete=0, total=1, filled=1)
    c_filled = "0:" + "d" * 64
    res_filled = analyze_offer(
        {
            "fetched_at": NOW,
            "offer": build_offer(kind="offer", platform="getgems", side1={"wallet": buyer_addr}, contract_address=c_filled, allow_empty=True),
            "wallets": {"wallets": [], "links": [], "paid_cycles": [], "round_trips": {}, "errors": []},
            "nft_order": [], "nft_batch": {}, "sbt_flags": {}, "nft_account_states": {}, "deep_nfts": {},
            "jetton_order": [], "jettons": {}, "jetton_balances": {},
            "contract_state": {"deployed": True, "status": "active", "code_hash": v2_hash, "data_boc": filled_boc, "balance": str(50_000_000)},
            "gift_floors": {},
        },
        reg,
    )
    filled_codes = {s["code"] for s in res_filled["signals"]}
    assert "offer_already_complete" in filled_codes and "offer_underfunded" not in filled_codes

    res_is2 = analyze_instant_sell(
        {
            "fetched_at": NOW,
            "api_offers": [],
            "account_states": {c_filled: {"code_hash": v2_hash, "data_boc": filled_boc, "balance": str(50 * 10**9)}},
            "fixed_floors": {coll_addr: {"floor_nano": 35 * 10**9, "priced_count": 10}},
            "liquidity_by_collection": {},
        },
        reg,
        collection_address=coll_addr,
        only_gifts=False,
    )
    assert res_is2["items"][0]["active"] is False


def test_phantom_escrow_exit216_and_external_auction_exit214_guards(reg, tmp_path):
    """End-to-end exit=216 phantom listing (authentic Getgems v4r1, gift_v1, bundle_sale, external auction)
    + external auction / bundle_sale Teleitem exit=214 checks across offer_analyze, MCP CaMeL, watcher & deals."""
    from mena_agent.mcp import McpServer
    from mena_agent.monitor.watcher import _verify_live_auction_candidates, _verify_live_sale_candidates
    from mena_agent.ton.address import to_friendly
    from mena_agent.tools.market.analyze import analyze_deals, analyze_listings
    from mena_agent.tools.offer import _offer_from_contract_state, concise as offer_concise
    from tests.test_marketapp_data import NFT1 as MA_NFT1, NFT2 as MA_NFT2, NFT3 as MA_NFT3, make_bundle_boc

    v4_sale_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "v4r1")
    gift_v1_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "gift_v1")
    v4_auc_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "auction" and cc.version == "v4r1")
    bundle_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "bundle_sale")
    tm_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "telemint" and cc.version == "gifts_v2")
    gift_coll = next(c for c in reg.collections.values() if c.gift)
    third_party = "0:" + "7" * 64

    def _gift_v1_boc(price_nano: int, nft: str, seller: str, state: int = 1) -> str:
        fee_c = begin_cell().store_address(Address(GETGEMS_FEE)).store_uint(200, 16).end_cell()
        info_c = begin_cell().store_address(Address(seller)).store_address(Address(nft)).store_coins(price_nano).store_uint(1, 64).store_ref(fee_c).end_cell()
        return base64.b64encode(begin_cell().store_coins(price_nano).store_uint(state, 8).store_ref(info_c).end_cell().to_boc()).decode()

    def _ext_v4_auc_boc(nft: str, seller: str) -> str:
        fees = begin_cell().store_address(Address(GETGEMS_FEE)).store_address(Address(ROYALTY)).store_uint(5, 32).store_uint(100, 32).store_uint(5, 32).store_uint(100, 32).end_cell()
        const = begin_cell().store_address(Address(GETGEMS_SALES)).store_coins(10 * 10**9).store_coins(0).store_uint(5, 7).store_uint(300, 17).store_address(Address(nft)).store_uint(NOW - 300, 32).end_cell()
        root = (
            begin_cell()
            .store_bit(0).store_bit(0).store_address(None).store_coins(0).store_uint(0, 32).store_uint(NOW + 7200, 32)
            .store_address(Address(seller)).store_uint(0, 64).store_bit(0)
            .store_ref(fees).store_ref(const).end_cell()
        )
        return base64.b64encode(root.to_boc()).decode()

    # 1. Authentic Getgems v4r1 where seller KEPT the NFT in their own wallet (exact EQBOZ1o6... pattern!)
    v4_boc = _make_v4r1_boc(marketplace=GETGEMS_SALES, owner=SELLER, nft=NFT, price_nano=39 * 10**9, fee_u17=5000, roy_u17=5000)
    acc_v4 = {"status": "active", "code_hash": v4_sale_hash, "data_boc": v4_boc}
    offer_v4 = _offer_from_contract_state(SALE_CONTRACT, acc_v4, reg)
    assert offer_v4 is not None
    res_phantom_v4 = analyze_offer(
        {
            "offer": offer_v4, "fetched_at": NOW, "errors": [],
            "contract_state": {"deployed": True, "address": SALE_CONTRACT, **acc_v4},
            "nft_order": [NFT],
            "nft_batch": {NFT: {"address": NFT, "owner": SELLER, "real_owner": None, "on_sale": False, "collection_address": gift_coll.address}},
            "nft_account_states": {NFT: {"status": "active", "code_hash": tm_hash, "data_boc": _make_teleitem_auction_boc(owner=SELLER, has_auction=False)}},
            "sbt_flags": {NFT: False}, "deep_nfts": {}, "jettons": {}, "wallets": {},
        },
        reg,
    )
    crit_v4 = {s["code"] for s in res_phantom_v4["signals"] if s["severity"] == "critical"}
    assert "nft_not_in_sale_contract" in crit_v4
    # MCP CaMeL MUST block `buy` on this phantom v4r1 even though marketplace is authentic Getgems!
    with McpServer(journal_path=tmp_path / "p216.sqlite", ton_calls={"ton_check_offer": lambda _a: offer_concise(res_phantom_v4)}) as srv:
        r_chk, _ = srv.call_tool("ton_check_offer", {"address": to_friendly(SALE_CONTRACT)})
        assert r_chk["isError"] is False and "nft_not_in_sale_contract" in r_chk["content"][0]["text"]
        r_buy, _ = srv.call_tool("paper_record_decision", {
            "action": "buy", "entry_gram": 39, "asset_address": to_friendly(NFT),
            "contract_address": to_friendly(SALE_CONTRACT), "collection": gift_coll.name,
            "offer_checked": True, "thesis": "Trying to buy phantom Getgems v4r1 without NFT in escrow",
        })
        assert r_buy["isError"] is True and "nft_not_in_sale_contract" in r_buy["content"][0]["text"]

    # 2. Completed v4r1 (complete=True) where NFT already left contract -> NO spurious nft_not_in_sale_contract
    v4_done = _make_v4r1_boc(marketplace=GETGEMS_SALES, owner=SELLER, nft=NFT, price_nano=39 * 10**9, fee_u17=5000, roy_u17=5000, complete=True)
    acc_done = {"status": "active", "code_hash": v4_sale_hash, "data_boc": v4_done}
    res_done = analyze_offer(
        {
            "offer": _offer_from_contract_state(SALE_CONTRACT, acc_done, reg), "fetched_at": NOW, "errors": [],
            "contract_state": {"deployed": True, "address": SALE_CONTRACT, **acc_done},
            "nft_order": [NFT],
            "nft_batch": {NFT: {"address": NFT, "owner": third_party, "real_owner": None, "on_sale": False}},
            "nft_account_states": {}, "sbt_flags": {NFT: False}, "deep_nfts": {}, "jettons": {}, "wallets": {},
        },
        reg,
    )
    done_codes = {s["code"] for s in res_done["signals"]}
    assert "sale_already_complete" in done_codes and "nft_not_in_sale_contract" not in done_codes

    # 3. Phantom gift_v1 (seller owns NFT) -> CRITICAL nft_not_in_sale_contract
    g1_boc = _gift_v1_boc(222 * 10**9, NFT, SELLER, state=1)
    acc_g1 = {"status": "active", "code_hash": gift_v1_hash, "data_boc": g1_boc}
    res_g1 = analyze_offer(
        {
            "offer": _offer_from_contract_state(SALE_CONTRACT, acc_g1, reg), "fetched_at": NOW, "errors": [],
            "contract_state": {"deployed": True, "address": SALE_CONTRACT, **acc_g1},
            "nft_order": [NFT],
            "nft_batch": {NFT: {"address": NFT, "owner": SELLER, "real_owner": None, "on_sale": False}},
            "nft_account_states": {}, "sbt_flags": {NFT: False}, "deep_nfts": {}, "jettons": {}, "wallets": {},
        },
        reg,
    )
    assert "nft_not_in_sale_contract" in {s["code"] for s in res_g1["signals"] if s["severity"] == "critical"}

    # 4. Active bundle_sale missing 1 NFT in escrow AND wrapping a Teleitem with exit=214 lock -> BOTH caught!
    bn_boc = make_bundle_boc(state=1, expires_at=NOW + 86400)
    acc_bn = {"status": "active", "code_hash": bundle_hash, "data_boc": bn_boc}
    res_bn = analyze_offer(
        {
            "offer": _offer_from_contract_state(SALE_CONTRACT, acc_bn, reg), "fetched_at": NOW, "errors": [],
            "contract_state": {"deployed": True, "address": SALE_CONTRACT, **acc_bn},
            "nft_order": [MA_NFT1, MA_NFT2, MA_NFT3],
            "nft_batch": {
                MA_NFT1: {"address": MA_NFT1, "owner": SALE_CONTRACT, "real_owner": None, "on_sale": False},
                MA_NFT2: {"address": MA_NFT2, "owner": SELLER, "real_owner": None, "on_sale": False},  # phantom!
                MA_NFT3: {"address": MA_NFT3, "owner": SALE_CONTRACT, "real_owner": None, "on_sale": False},
            },
            "nft_account_states": {
                MA_NFT1: {"status": "active", "code_hash": tm_hash, "data_boc": _make_teleitem_auction_boc(owner=SALE_CONTRACT, has_auction=True)},
            },
            "sbt_flags": {}, "deep_nfts": {}, "jettons": {}, "wallets": {},
        },
        reg,
    )
    bn_crits = {s["code"] for s in res_bn["signals"] if s["severity"] == "critical"}
    assert {"nft_not_in_sale_contract", "nft_auction_locked"} <= bn_crits

    # 5. Active external Getgems NftAuction: catches BOTH phantom escrow (exit=216) AND Teleitem lock (exit=214)!
    auc_boc = _ext_v4_auc_boc(NFT, SELLER)
    acc_auc = {"status": "active", "code_hash": v4_auc_hash, "data_boc": auc_boc}
    res_auc = analyze_offer(
        {
            "offer": _offer_from_contract_state(SALE_CONTRACT, acc_auc, reg), "fetched_at": NOW, "errors": [],
            "contract_state": {"deployed": True, "address": SALE_CONTRACT, **acc_auc},
            "nft_order": [NFT],
            "nft_batch": {NFT: {"address": NFT, "owner": SELLER, "real_owner": None, "on_sale": False}},
            "nft_account_states": {NFT: {"status": "active", "code_hash": tm_hash, "data_boc": _make_teleitem_auction_boc(owner=SELLER, has_auction=True)}},
            "sbt_flags": {}, "deep_nfts": {}, "jettons": {}, "wallets": {},
        },
        reg,
    )
    auc_crits = {s["code"] for s in res_auc["signals"] if s["severity"] == "critical"}
    assert {"nft_not_in_sale_contract", "nft_auction_locked"} <= auc_crits

    # 6. watcher._verify_live_sale_candidates & _verify_live_auction_candidates reject Teleitem & non-Teleitem phantoms
    class _WatchTC:
        def __init__(self, states: dict, items: dict):
            self._s = {k.upper(): v for k, v in states.items()}
            self._i = {k.upper(): v for k, v in items.items()}

        def get(self, path: str, params=None):
            addrs = [v.upper() for k, v in (params or []) if k == "address"]
            if path == "/accountStates":
                return {"accounts": [{"address": a, **self._s[a]} for a in addrs if a in self._s]}
            if path == "/nft/items":
                return {"nft_items": [{"address": a, **self._i[a]} for a in addrs if a in self._i]}
            return {}

    # Teleitem phantom sale (td_nft.owner == SELLER != SALE_CONTRACT) -> dropped with 0 extra /nft/items!
    assert _verify_live_sale_candidates(
        _WatchTC({
            SALE_CONTRACT: acc_v4,
            NFT: {"status": "active", "code_hash": tm_hash, "data_boc": _make_teleitem_auction_boc(owner=SELLER, has_auction=False)},
        }, {}),
        [{"nft": NFT, "contract": SALE_CONTRACT, "price_nano": 39 * 10**9}],
        reg, ts=NOW, max_age_days=14, stale_snipes={}, errors=[],
    ) == []
    # Teleitem legitimate sale (td_nft.owner == SALE_CONTRACT, has_auction=False) -> passes!
    assert len(_verify_live_sale_candidates(
        _WatchTC({
            SALE_CONTRACT: acc_v4,
            NFT: {"status": "active", "code_hash": tm_hash, "data_boc": _make_teleitem_auction_boc(owner=SALE_CONTRACT, has_auction=False)},
        }, {}),
        [{"nft": NFT, "contract": SALE_CONTRACT, "price_nano": 39 * 10**9}],
        reg, ts=NOW, max_age_days=14, stale_snipes={}, errors=[],
    )) == 1
    # Non-Teleitem phantom external auction (raw_owner == SELLER != SALE_CONTRACT) -> dropped!
    assert _verify_live_auction_candidates(
        _WatchTC({SALE_CONTRACT: acc_auc}, {NFT: {"owner_address": SELLER}}),
        [{"nft": NFT, "contract": SALE_CONTRACT, "price_nano": 10 * 10**9}],
        reg, ts=NOW, errors=[],
    ) == []

    # 7. market.analyze_deals & analyze_listings filter out phantom sale contracts (owner != contract)
    deals_res = analyze_deals(
        {
            "fetched_at": NOW, "errors": [], "deployed_order": [SALE_CONTRACT],
            "account_states": {SALE_CONTRACT: acc_v4},
            "nft_snapshots": {NFT: {"address": NFT, "owner": SELLER, "collection_address": gift_coll.address}},
            "mena_listings": [],
        },
        reg,
    )
    assert deals_res["items"] == []
    listings_res = analyze_listings(
        {
            "fetched_at": NOW, "errors": [], "collection_address": gift_coll.address,
            "nfts": [{"address": NFT, "owner": SELLER, "real_owner": SELLER, "on_sale": True, "sale_contract": SALE_CONTRACT, "name": "Bear #1"}],
            "account_states": {SALE_CONTRACT: acc_v4},
            "mena_listings": [],
        },
        reg,
    )
    assert listings_res["items"] == []


def test_pr37_round1_review_regressions(reg, tmp_path):
    """Covers all PR #37 Round 1 adversarial review findings (HIGH #1-#6, MEDIUM #1-#4, LOW #1-#2)."""
    from mena_agent.mcp import McpServer
    from mena_agent.monitor.watcher import _verify_live_auction_candidates, _verify_live_sale_candidates
    from mena_agent.ton.address import to_friendly
    from mena_agent.ton.toncenter import ToncenterError
    from mena_agent.tools.market.analyze import analyze_deals
    from mena_agent.tools.offer import _offer_from_contract_state, concise as offer_concise
    from mena_agent.tools.offer.fetch import _batch_nft_account_states, collect as collect_offer
    from tests.test_marketapp_data import NFT1 as MA_NFT1, NFT2 as MA_NFT2, NFT3 as MA_NFT3, make_bundle_boc

    v4_sale_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "fixprice_sale" and cc.version == "v4r1")
    v4_auc_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "auction" and cc.version == "v4r1")
    offer_v1_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "offer" and cc.version == "v1r3")
    bundle_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "bundle_sale")
    tm_hash = next(h for h, cc in reg.contract_codes.items() if cc.type == "telemint" and cc.version == "gifts_v2")
    gift_coll = next(c for c in reg.collections.values() if c.gift)
    sale_real = "0:" + "55" * 32
    buyer = "0:" + "66" * 32

    # 1. HIGH #1 + MEDIUM #3: NftOffer in analyze_deals is NOT dropped (seller owns NFT),
    #    while fixprice_sale with missing snapshot fails closed, and _requires_escrow never leaks!
    offer_fees = begin_cell().store_address(Address(GETGEMS_FEE)).store_uint(5, 32).store_uint(100, 32).store_address(Address(ROYALTY)).store_uint(5, 32).store_uint(100, 32).end_cell()
    nft_offer_boc = base64.b64encode(
        begin_cell()
        .store_bit(0).store_uint(NOW - 60, 32).store_uint(NOW + 86400, 32).store_uint(0, 32)
        .store_address(Address(GETGEMS_SALES)).store_address(Address(NFT)).store_address(Address(buyer))
        .store_coins(15 * 10**9).store_bit(1).store_ref(offer_fees).end_cell().to_boc()
    ).decode()
    acc_nft_offer = {"status": "active", "code_hash": offer_v1_hash, "data_boc": nft_offer_boc}
    v4_boc = _make_v4r1_boc(marketplace=GETGEMS_SALES, owner=SELLER, nft=NFT, price_nano=39 * 10**9, fee_u17=5000, roy_u17=5000)
    acc_v4 = {"status": "active", "code_hash": v4_sale_hash, "data_boc": v4_boc}
    deals_offer = analyze_deals(
        {
            "fetched_at": NOW, "errors": [], "deployed_order": [sale_real, SALE_CONTRACT],
            "account_states": {sale_real: acc_nft_offer, SALE_CONTRACT: acc_v4},
            # NFT is owned by SELLER (normal for NftOffer!) and SALE_CONTRACT has missing/wrong owner
            "nft_snapshots": {NFT: {"address": NFT, "owner": SELLER, "collection_address": gift_coll.address}},
            "mena_listings": [],
        },
        reg,
    )
    assert len(deals_offer["items"]) == 1
    assert deals_offer["items"][0]["contract"] == sale_real
    assert "_requires_escrow" not in deals_offer["items"][0]
    # Missing snapshot for escrow sale -> fail closed!
    deals_missing_snap = analyze_deals(
        {
            "fetched_at": NOW, "errors": [], "deployed_order": [SALE_CONTRACT],
            "account_states": {SALE_CONTRACT: acc_v4}, "nft_snapshots": {}, "mena_listings": [],
        },
        reg,
    )
    assert deals_missing_snap["items"] == []

    # 2. HIGH #2: CaMeL no cross-contract poisoning — phantom SALE_CONTRACT on innocent NFT
    #    blocks SALE_CONTRACT (and contractless buy), but does NOT block clean SALE_REAL or native Fragment!
    acc_v4_real = {"status": "active", "code_hash": v4_sale_hash, "data_boc": v4_boc}
    out_phantom = offer_concise(analyze_offer(
        {
            "offer": _offer_from_contract_state(SALE_CONTRACT, acc_v4, reg), "fetched_at": NOW, "errors": [],
            "contract_state": {"deployed": True, "address": SALE_CONTRACT, **acc_v4},
            "nft_order": [NFT],
            "nft_batch": {NFT: {"address": NFT, "owner": SELLER, "real_owner": None, "on_sale": False, "collection_address": gift_coll.address}},
            "nft_account_states": {NFT: {"status": "active", "code_hash": tm_hash, "data_boc": _make_teleitem_auction_boc(owner=SELLER, has_auction=False)}},
            "sbt_flags": {NFT: False}, "deep_nfts": {}, "jettons": {}, "wallets": {},
        },
        reg,
    ))
    out_real = offer_concise(analyze_offer(
        {
            "offer": _offer_from_contract_state(sale_real, acc_v4_real, reg), "fetched_at": NOW, "errors": [],
            "contract_state": {"deployed": True, "address": sale_real, **acc_v4_real},
            "nft_order": [NFT],
            "nft_batch": {NFT: {"address": NFT, "owner": sale_real, "real_owner": SELLER, "on_sale": True, "collection_address": gift_coll.address}},
            "nft_account_states": {NFT: {"status": "active", "code_hash": tm_hash, "data_boc": _make_teleitem_auction_boc(owner=sale_real, has_auction=False)}},
            "sbt_flags": {NFT: False}, "deep_nfts": {}, "jettons": {}, "wallets": {},
        },
        reg,
    ))
    with McpServer(
        journal_path=tmp_path / "camel_iso.sqlite",
        ton_calls={"ton_check_offer": lambda a: out_phantom if a["address"] == to_friendly(SALE_CONTRACT) else out_real},
    ) as srv:
        assert srv.call_tool("ton_check_offer", {"address": to_friendly(SALE_CONTRACT)})[0]["isError"] is False
        assert srv.call_tool("ton_check_offer", {"address": to_friendly(sale_real)})[0]["isError"] is False
        # Buying via phantom contract STILL blocked!
        assert srv.call_tool("paper_record_decision", {
            "action": "buy", "entry_gram": 39, "asset_address": to_friendly(NFT),
            "contract_address": to_friendly(SALE_CONTRACT), "collection": gift_coll.name, "thesis": "phantom",
        })[0]["isError"] is True
        # Buying without contract_address STILL blocked (asset_only guard)!
        assert srv.call_tool("paper_record_decision", {
            "action": "buy", "entry_gram": 39, "asset_address": to_friendly(NFT),
            "collection": gift_coll.name, "thesis": "no contract",
        })[0]["isError"] is True
        # Buying the innocent NFT via clean SALE_REAL succeeds (no cross-contract DoS)!
        assert srv.call_tool("paper_record_decision", {
            "action": "buy", "entry_gram": 39, "asset_address": to_friendly(NFT),
            "contract_address": to_friendly(sale_real), "collection": gift_coll.name, "thesis": "clean real listing",
        })[0]["isError"] is False

    # 3. HIGH #3: _batch_nft_account_states propagates ToncenterError into errors!
    class _FailingTC:
        def get(self, path: str, params=None):
            raise ToncenterError("HTTP 429 rate limited")

    errs_b: list[str] = []
    assert _batch_nft_account_states(_FailingTC(), [NFT], errs_b) == {}
    assert errs_b and "429" in errs_b[0]

    # 4. HIGH #4: 6-NFT bundle_sale fetches /accountStates for ALL 6 NFTs (not truncated at MAX_DEEP_NFTS=5)
    six_nfts = [f"0:{0x90 + i:064x}" for i in range(6)]
    seen_acc_addrs: list[str] = []

    class _SixNftTC:
        def get(self, path: str, params=None):
            if path == "/accountStates":
                addrs = [v for k, v in (params or []) if k == "address"]
                if any(k == "include_boc" and v == "true" for k, v in (params or [])):
                    seen_acc_addrs.extend(a.lower() for a in addrs)
                return {"accounts": []}
            return {}

    offer_6 = adapters.from_sale(six_nfts[0], 10 * 10**9, seller=SELLER, contract=SALE_CONTRACT, platform="marketapp")
    offer_6["sides"]["side1"]["nfts"] = six_nfts
    collect_offer(
        _SixNftTC(), offer_6, reg,
        wallets_fn=lambda *a, **kw: {"wallets": [], "links": [], "paid_cycles": [], "round_trips": {}, "errors": []},
        nft_fn=lambda *a, **kw: {}, jetton_fn=lambda *a, **kw: {}, max_deep_nfts=0,
    )
    assert set(six_nfts) <= set(seen_acc_addrs)

    # 5. HIGH #5: NOT_ACTIVATED bundle_sale (state=0) emits critical bundle_not_activated,
    #    nft_not_in_sale_contract & nft_auction_locked!
    bn_unact = make_bundle_boc(state=0, expires_at=NOW + 86400)
    acc_bn0 = {"status": "active", "code_hash": bundle_hash, "data_boc": bn_unact}
    res_bn0 = analyze_offer(
        {
            "offer": _offer_from_contract_state(SALE_CONTRACT, acc_bn0, reg), "fetched_at": NOW, "errors": [],
            "contract_state": {"deployed": True, "address": SALE_CONTRACT, **acc_bn0},
            "nft_order": [MA_NFT1, MA_NFT2, MA_NFT3],
            "nft_batch": {n: {"address": n, "owner": SELLER, "real_owner": None, "on_sale": False} for n in (MA_NFT1, MA_NFT2, MA_NFT3)},
            "nft_account_states": {MA_NFT1: {"status": "active", "code_hash": tm_hash, "data_boc": _make_teleitem_auction_boc(owner=SELLER, has_auction=True)}},
            "sbt_flags": {}, "deep_nfts": {}, "jettons": {}, "wallets": {},
        },
        reg,
    )
    bn0_crits = {s["code"] for s in res_bn0["signals"] if s["severity"] == "critical"}
    assert {"bundle_not_activated", "nft_not_in_sale_contract", "nft_auction_locked"} <= bn0_crits

    # 6. MEDIUM #4 + LOW #1: Teleitem missing data_boc -> critical contract_data_unreadable;
    #    live td_nft.owner mismatch overrides stale nft_batch; concise() keeps in_sale_contract & auction_locked!
    res_missing_boc = analyze_offer(
        {
            "offer": _offer_from_contract_state(SALE_CONTRACT, acc_v4, reg), "fetched_at": NOW, "errors": [],
            "contract_state": {"deployed": True, "address": SALE_CONTRACT, **acc_v4},
            "nft_order": [NFT],
            "nft_batch": {NFT: {"address": NFT, "owner": SALE_CONTRACT, "real_owner": SELLER, "on_sale": True}},
            "nft_account_states": {NFT: {"status": "active", "code_hash": tm_hash, "data_boc": None}},
            "sbt_flags": {NFT: False}, "deep_nfts": {}, "jettons": {}, "wallets": {},
        },
        reg,
    )
    assert "contract_data_unreadable" in {s["code"] for s in res_missing_boc["signals"] if s["severity"] == "critical"}
    res_stale_batch = analyze_offer(
        {
            "offer": _offer_from_contract_state(SALE_CONTRACT, acc_v4, reg), "fetched_at": NOW, "errors": [],
            "contract_state": {"deployed": True, "address": SALE_CONTRACT, **acc_v4},
            "nft_order": [NFT],
            "nft_batch": {NFT: {"address": NFT, "owner": SALE_CONTRACT, "real_owner": SELLER, "on_sale": True}},
            "nft_account_states": {NFT: {"status": "active", "code_hash": tm_hash, "data_boc": _make_teleitem_auction_boc(owner=SELLER, has_auction=True)}},
            "sbt_flags": {NFT: False}, "deep_nfts": {}, "jettons": {}, "wallets": {},
        },
        reg,
    )
    stale_short = offer_concise(res_stale_batch)
    assert stale_short["nfts"][0]["in_sale_contract"] is False
    assert stale_short["nfts"][0]["auction_locked"] is True

    # 7. HIGH #6 + MEDIUM #1 + MEDIUM #2 + LOW #2: watcher.py edge cases
    class _WatchTC:
        def __init__(self, states: dict, items: dict):
            self._s = {k.upper(): v for k, v in states.items()}
            self._i = {k.upper(): v for k, v in items.items()}

        def get(self, path: str, params=None):
            addrs = [v.upper() for k, v in (params or []) if k == "address"]
            if path == "/accountStates":
                return {"accounts": [{"address": a, **self._s[a]} for a in addrs if a in self._s]}
            if path == "/nft/items":
                return {"nft_items": [{"address": a, **self._i[a]} for a in addrs if a in self._i]}
            return {}

    # Teleitem with missing data_boc must NOT fall through to /nft/items!
    assert _verify_live_sale_candidates(
        _WatchTC({SALE_CONTRACT: acc_v4, NFT: {"status": "active", "code_hash": tm_hash, "data_boc": None}}, {NFT: {"owner_address": SALE_CONTRACT}}),
        [{"nft": NFT, "contract": SALE_CONTRACT, "price_nano": 39 * 10**9}],
        reg, ts=NOW, max_age_days=14, stale_snipes={}, errors=[],
    ) == []

    # Self-referencing external auction (nft == contract) dropped fail-closed!
    fees_ok = begin_cell().store_address(Address(GETGEMS_FEE)).store_address(Address(ROYALTY)).store_uint(5, 32).store_uint(100, 32).store_uint(5, 32).store_uint(100, 32).end_cell()
    const_self = begin_cell().store_address(Address(GETGEMS_SALES)).store_coins(10 * 10**9).store_coins(0).store_uint(5, 7).store_uint(300, 17).store_address(Address(SALE_CONTRACT)).store_uint(NOW - 300, 32).end_cell()
    self_auc_boc = base64.b64encode(
        begin_cell().store_bit(0).store_bit(0).store_address(None).store_coins(0).store_uint(0, 32).store_uint(NOW + 7200, 32)
        .store_address(Address(SELLER)).store_uint(0, 64).store_bit(0).store_ref(fees_ok).store_ref(const_self).end_cell().to_boc()
    ).decode()
    assert _verify_live_auction_candidates(
        _WatchTC({SALE_CONTRACT: {"status": "active", "code_hash": v4_auc_hash, "data_boc": self_auc_boc}}, {}),
        [{"nft": SALE_CONTRACT, "contract": SALE_CONTRACT, "price_nano": 10 * 10**9}],
        reg, ts=NOW, errors=[],
    ) == []

    # Old phantom non-Teleitem sale (>14d) must NOT poison stale_snipes!
    old_st = begin_cell().store_address(Address(GETGEMS_FEE)).store_address(Address(ROYALTY)).store_uint(5000, 17).store_uint(5000, 17).store_address(Address(NFT)).store_uint(NOW - 30 * 86400, 32).end_cell()
    old_v4_boc = base64.b64encode(
        begin_cell().store_uint(0, 1).store_address(Address(GETGEMS_SALES)).store_address(Address(SELLER))
        .store_coins(10 * 10**9).store_uint(0, 32).store_uint(0, 64).store_ref(old_st).store_uint(0, 1).end_cell().to_boc()
    ).decode()
    stale_map: dict = {}
    assert _verify_live_sale_candidates(
        _WatchTC({SALE_CONTRACT: {"status": "active", "code_hash": v4_sale_hash, "data_boc": old_v4_boc}}, {NFT: {"owner_address": SELLER}}),
        [{"nft": NFT, "contract": SALE_CONTRACT, "price_nano": 10 * 10**9}],
        reg, ts=NOW, max_age_days=14, stale_snipes=stale_map, errors=[],
    ) == []
    assert stale_map == {}

    # Mixed non-Teleitem (#0) + Teleitem (#1) preserves original rank order [0, 1]!
    nft2 = "0:" + "88" * 32
    v4_boc2 = _make_v4r1_boc(marketplace=GETGEMS_SALES, owner=SELLER, nft=nft2, price_nano=39 * 10**9, fee_u17=5000, roy_u17=5000)
    ranked = _verify_live_sale_candidates(
        _WatchTC(
            {
                SALE_CONTRACT: acc_v4,
                sale_real: {"status": "active", "code_hash": v4_sale_hash, "data_boc": v4_boc2},
                nft2: {"status": "active", "code_hash": tm_hash, "data_boc": _make_teleitem_auction_boc(owner=sale_real, has_auction=False)},
            },
            {NFT: {"owner_address": SALE_CONTRACT}},
        ),
        [
            {"nft": NFT, "contract": SALE_CONTRACT, "price_nano": 39 * 10**9},
            {"nft": nft2, "contract": sale_real, "price_nano": 39 * 10**9},
        ],
        reg, ts=NOW, max_age_days=14, stale_snipes={}, errors=[],
    )
    assert [c["nft"] for c, _, _ in ranked] == [NFT, nft2]
