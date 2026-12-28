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
