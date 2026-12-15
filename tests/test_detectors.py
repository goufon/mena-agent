"""Detectors and translator, each on its own: answer + evidence, no network."""

from mena_agent.chain import toncenter as tc
from mena_agent.detectors import accounts, deals, marketplace
from mena_agent.chain.escrow_data import EscrowTerms
from mena_agent.registry import EscrowCode, FeeWallet, Registry, Supervisor

A, B, E, NFT = ("0:" + c * 64 for c in "abef")
SALE = "0:" + "5" * 64
FEE_OK, FEE_CANDIDATE = "0:" + "1" * 64, "0:" + "2" * 64

REGISTRY = Registry(
    collections={},
    escrow_codes={"mena=": EscrowCode("mena=", "Mena", True), "cand=": EscrowCode("cand=", "X", False)},
    fee_wallets={FEE_OK: FeeWallet(FEE_OK, "Mena", True), FEE_CANDIDATE: FeeWallet(FEE_CANDIDATE, "Getgems", False)},
)


def change(frm, to, *, lt=10, purchase=False, label=None):
    return {"from": frm, "to": to, "real_from": None, "lt": lt, "is_purchase": purchase, "marketplace": label,
            "price": None, "royalty": None, "utime": 1, "trace_id": "t", "action_id": str(lt)}


# --- translator ----------------------------------------------------------------


def test_translator_listing_excludes_the_nft_itself():
    action = {"type": "teleitem_start_auction", "start_lt": "5",
              "details": {"owner": A.upper(), "auction_address": NFT.upper(), "full_price": "0"}}
    listing = tc.listing(action, NFT)
    assert listing["contracts"] == [] and listing["lister"] == A and listing["full_price"] == 0
    assert tc.auction_start(action) == {"seller": A, "lt": 5}


def test_translator_account_statuses():
    states = {A.upper(): {"is_wallet": True}, B.upper(): {"status": "uninit"},
              E.upper(): {"status": "deleted"}, SALE.upper(): {"status": "active"}}
    got = tc.accounts(states, {E.upper(): {"code_hash": "mena="}})
    assert {k: v.status for k, v in got.items()} == {A: "wallet", B: "undeployed", E: "deleted", SALE: "contract"}
    assert got[E].code_hash == "mena="


def test_translator_flows_skip_failed_actions():
    trace = [
        {"type": "ton_transfer", "success": True, "details": {"source": E, "destination": A, "value": "7"}},
        {"type": "jetton_transfer", "success": False, "details": {"sender": E, "receiver": A, "amount": "9"}},
    ]
    assert tc.flows(trace) == [{"kind": "gram", "from": E, "to": A, "amount": 7}]


# --- who is this? -----------------------------------------------------------------


def test_deleted_account_is_a_contract_only_with_known_escrow_code():
    got = accounts.classify(
        {E: tc.Account("deleted", "mena="), B: tc.Account("deleted", "other=")}, REGISTRY
    )
    assert got[E].is_wallet is False and "реестр" in got[E].reason
    assert B not in got  # unknown stays a data gap, never a silent guess


# --- where was the deal? -------------------------------------------------------------


def test_marketplace_by_fee_wallet_confirmed_candidate_unknown():
    assert marketplace.by_fee_wallet(FEE_OK, REGISTRY).marketplace == "Mena"
    candidate = marketplace.by_fee_wallet(FEE_CANDIDATE, REGISTRY)
    assert candidate.marketplace == marketplace.UNKNOWN and "кандидат Getgems" in candidate.how
    assert marketplace.by_fee_wallet(B, REGISTRY).marketplace == marketplace.UNKNOWN


SUP_OK, SUP_OTHER = "0:" + "3" * 64, "0:" + "4" * 64
REG_SUP = Registry(
    collections={},
    escrow_codes={"mena=": EscrowCode("mena=", "Mena", True, "SwapEscrowV2", "2.0.0-beta", True),
                  "nosup=": EscrowCode("nosup=", "Mena", True, "SwapEscrowNosup", "1.0.0-beta", False),
                  "cand=": EscrowCode("cand=", "X", False)},
    fee_wallets=REGISTRY.fee_wallets,
    supervisors={SUP_OK: Supervisor(SUP_OK, "Mena", True)},
)
GOOD = EscrowTerms(A, B, FEE_OK, SUP_OK)


def test_marketplace_candidate_escrow_code_gives_no_name():
    assert marketplace.by_escrow_code("cand=", GOOD, REG_SUP).marketplace == marketplace.UNKNOWN
    assert marketplace.by_escrow_code("mena=", GOOD, REG_SUP).marketplace == "Mena"


def test_escrow_code_alone_gives_no_name_terms_not_read():
    # ADR-0009, 2026-11-03: users deploy escrows and choose the data; code alone proves nothing about whose
    assert marketplace.by_escrow_code("mena=", None, REG_SUP).marketplace == marketplace.UNKNOWN


def test_escrow_copy_with_a_foreign_supervisor_is_not_mena():
    v = marketplace.by_escrow_code("mena=", GOOD._replace(supervisor=SUP_OTHER), REG_SUP)
    assert v.marketplace == marketplace.UNKNOWN and "забрать все активы" in v.how


def test_escrow_fee_wallet_must_be_a_confirmed_one_of_the_same_marketplace():
    for fee in (FEE_CANDIDATE, B, None):  # Getgems candidate, unknown address, unreadable
        assert marketplace.by_escrow_code("mena=", GOOD._replace(fee_wallet=fee), REG_SUP).marketplace == marketplace.UNKNOWN


def test_escrow_without_supervisor_needs_only_the_fee_wallet():
    assert marketplace.by_escrow_code("nosup=", GOOD._replace(supervisor=None), REG_SUP).marketplace == "Mena"


def _escrow(terms, to=B):
    chain = [change(A, E, lt=1), change(E, to, lt=2)]
    return deals.escrow_deals(chain, {A: True, E: False, to: True}, {}, lambda _: "mena=",
                              lambda _: 9, REG_SUP, NFT, {}, terms_of=lambda _: terms)


def test_escrow_deal_uses_the_escrow_own_data():
    found, _, _ = _escrow(GOOD)
    assert found[0]["marketplace"] == "Mena"
    found, _, _ = _escrow(GOOD._replace(supervisor=SUP_OTHER))
    assert found[0]["marketplace"] == marketplace.UNKNOWN


def test_nft_taken_by_the_supervisor_is_not_a_deal():
    found, _, taken = _escrow(GOOD, to=SUP_OK)  # registry supervisor
    assert found == [] and taken[0]["supervisor_of"] == "Mena"
    found, _, taken = _escrow(GOOD._replace(supervisor=SUP_OTHER), to=SUP_OTHER)  # the escrow's own supervisor
    assert found == [] and taken[0]["supervisor_of"] is None


def test_marketplace_fragment_only_if_auction_started_before_the_sale():
    t = change(A, B, lt=10, purchase=True)
    before, after = [{"seller": A, "lt": 5}], [{"seller": A, "lt": 15}]
    assert marketplace.of_sale(t, A, None, before, None, REGISTRY).marketplace == "Fragment"
    assert marketplace.of_sale(t, A, None, after, None, REGISTRY).marketplace == marketplace.UNKNOWN


def test_toncenter_label_wins():
    t = change(A, B, purchase=True, label="Getgems")
    assert marketplace.of_sale(t, A, None, [], None, REGISTRY) == ("Getgems", "метка Toncenter")


# --- what was the deal? ---------------------------------------------------------------


def test_leaving_sale_contract_to_a_stranger_is_a_sale_back_to_lister_is_a_cancel():
    contracts = deals.sale_contracts([{"contracts": [SALE], "lister": A, "full_price": 5, "fee_wallet": FEE_OK}])
    assert deals.is_unlabeled_sale(change(SALE, B), contracts)
    assert not deals.is_cancelled_listing(change(SALE, B), contracts)
    assert deals.is_cancelled_listing(change(SALE, A), contracts)
    assert not deals.is_unlabeled_sale(change(SALE, A), contracts)


def test_restored_sale_takes_price_and_seller_from_the_listing():
    contracts = deals.sale_contracts([{"contracts": [SALE], "lister": A, "full_price": 5_000_000_000, "fee_wallet": FEE_OK}])
    sale = deals.purchase(change(SALE, B), [], contracts, None, REGISTRY)
    assert sale["seller"] == A and sale["payment"][0]["value"] == "5" and sale["marketplace"] == "Mena"
    assert "восстановлена по выставлению" in sale["marketplace_source"]


def test_escrow_gram_is_an_upper_bound_not_exact():
    flows = [{"kind": "gram", "from": E, "to": A, "amount": 3}, {"kind": "gram", "from": E, "to": B, "amount": 9}]
    nfts, payment = deals.received(flows, E, A, NFT, lambda _: 9)
    assert nfts == [] and payment[0]["minimal_units"] == "3" and payment[0]["exact"] is False


# --- found by the 100-NFT dataset (2026-11-02) ---------------------------------


def test_deleted_account_takes_the_kind_of_a_live_twin_with_the_same_code():
    got = accounts.classify(
        {E: tc.Account("deleted", "box="), SALE: tc.Account("contract", "box="),
         A: tc.Account("wallet", "w="), B: tc.Account("deleted", "w=")}, REGISTRY
    )
    assert got[E].is_wallet is False and SALE in got[E].reason
    assert got[B].is_wallet is True


def test_auction_win_restores_the_missing_owner_change():
    starts, bids = [{"seller": A, "lt": 20}], [{"bidder": B, "amount": 5, "lt": 25, "utime": 1, "trace_id": "x", "action_id": "b"}]
    chain = [change(E, A, lt=10), change(B, E, lt=30)]  # A held it, B passed it on: A -> B missing
    won = deals.auction_wins(chain, starts, bids, None, E)
    assert [(w["from"], w["to"], w["price"], w["is_purchase"]) for w in won] == [(A, B, 5, True)]


def test_auction_win_at_the_end_of_the_chain_uses_the_current_owner():
    starts, bids = [{"seller": A, "lt": 20}], [{"bidder": B, "amount": 5, "lt": 20, "utime": 1, "trace_id": "x", "action_id": "b"}]
    assert len(deals.auction_wins([change(E, A, lt=10)], starts, bids, None, B)) == 1


def test_no_auction_win_without_a_bid_of_the_next_holder():
    starts, bids = [{"seller": A, "lt": 20}], [{"bidder": SALE, "amount": 5, "lt": 25, "utime": 1, "trace_id": "x", "action_id": "b"}]
    assert deals.auction_wins([change(E, A, lt=10), change(B, E, lt=30)], starts, bids, None, E) == []


def test_contract_passing_nft_through_another_contract_is_not_a_deal():
    chain = [change(SALE, E, lt=1), change(E, B, lt=2)]  # depositor is a contract
    deals_found, _, _ = deals.escrow_deals(chain, {SALE: False, E: False, B: True}, {}, lambda _: None,
                                        lambda _: 9, REGISTRY, NFT, {})
    assert deals_found == []


# --- contract by code, factories (2026-11-02) ------------------------------------

from mena_agent.detectors import contracts  # noqa: E402
from mena_agent.registry import ContractCode, Factory  # noqa: E402

FACTORY = "0:" + "9" * 64
REG2 = Registry(
    collections={}, escrow_codes=REGISTRY.escrow_codes, fee_wallets=REGISTRY.fee_wallets,
    contract_codes={"sale4=": ContractCode("sale4=", "fixprice_sale", "Getgems (открытый код)", "NftFixPriceSale", "v4r1", "repo", True)},
    factories={FACTORY: Factory(FACTORY, "Getgems", False)},
)


def test_contract_by_code_names_the_program_never_the_marketplace():
    known = contracts.by_code("sale4=", "код на момент сделки", REG2)
    assert known["known"] and known["version"] == "v4r1" and "marketplace" not in known
    assert contracts.by_code("mena=", "x", REG2)["type"] == "escrow"
    assert contracts.by_code("zzz=", "x", REG2) == {"known": False, "code_hash": "zzz=", "note": contracts.UNKNOWN_CODE, "how": "x"}
    assert contracts.by_code(None, "x", REG2)["known"] is False


def test_code_at_the_deal_not_the_current_code():
    txs = {E.upper(): [[5, None, "old="], [20, "old=", "new="]]}  # upgraded at lt 20
    assert tc.code_at(txs, E, 10) == "old="  # deal at lt 10 ran the old code
    assert tc.code_at(txs, E, 25) == "new="


def test_factory_is_not_a_sale_contract():
    # wallet -> factory -> new sale contract -> back to the wallet: listed and cancelled, not a sale
    action = {"type": "nft_put_on_sale", "start_lt": "1",
              "details": {"owner": A, "listing_address": FACTORY, "sale_address": SALE, "marketplace_fee_address": B}}
    listing = tc.listing(action, NFT)
    assert listing["factory"] == FACTORY and listing["contracts"] == [SALE]
    sale_contracts = deals.sale_contracts([listing])
    assert not deals.is_unlabeled_sale(change(FACTORY, E), sale_contracts)


def test_marketplace_by_factory_only_when_confirmed():
    listing = {"fee_wallet": B, "factory": FACTORY}
    candidate = marketplace.by_listing(listing, REG2)
    assert candidate.marketplace == marketplace.UNKNOWN and "кандидат Getgems" in candidate.how
    confirmed = Registry({}, {}, {}, {}, {FACTORY: Factory(FACTORY, "Getgems", True)})
    assert marketplace.by_listing(listing, confirmed).marketplace == "Getgems"


def test_purchase_from_a_wallet_after_its_auction_is_an_auction_in_the_nft():
    t = change(A, B, lt=10, purchase=True)
    sale = deals.purchase(t, [{"seller": A, "lt": 5}], {}, None, REG2, describe=lambda a, lt: None)
    assert sale["contract"]["type"] == "auction_in_nft"


# --- Marketapp deals: no source code, data not readable (owner 2026-11-11) -----------------

from mena_agent.registry import Factory  # noqa: E402

DEPLOYER, DEAL, MA_FEE = ("0:" + c * 64 for c in "789")
REG_DEALS = Registry(
    collections={},
    escrow_codes={"deal=": EscrowCode("deal=", "Marketapp", True, data_layout=None)},
    fee_wallets={MA_FEE: FeeWallet(MA_FEE, "Marketapp", True), FEE_CANDIDATE: FeeWallet(FEE_CANDIDATE, "Marketapp", False)},
    factories={DEPLOYER: Factory(DEPLOYER, "Marketapp", True)},
)


def test_unreadable_deal_code_is_named_by_the_fee_paid_in_the_deal():
    assert marketplace.by_escrow_code("deal=", None, REG_DEALS, frozenset({MA_FEE})).marketplace == "Marketapp"
    for paid in (frozenset(), frozenset({FEE_CANDIDATE}), frozenset({B})):  # none, candidate, someone else
        assert marketplace.by_escrow_code("deal=", None, REG_DEALS, paid).marketplace == marketplace.UNKNOWN


def _through_deployer(factories):
    # wallet A -> deployer -> deal contract it created -> wallet B, the fee paid in the same trace
    chain = [change(A, DEPLOYER, lt=1), change(DEPLOYER, DEAL, lt=2), change(DEAL, B, lt=3)]
    flows = {"t": [{"kind": "nft", "from": DEAL, "to": A, "item": "0:" + "6" * 64},
                   {"kind": "gram", "from": DEAL, "to": MA_FEE, "amount": 8}]}
    reg = Registry(collections={}, escrow_codes=REG_DEALS.escrow_codes, fee_wallets=REG_DEALS.fee_wallets, factories=factories)
    return deals.escrow_deals(chain, {A: True, B: True, DEPLOYER: False, DEAL: False}, flows,
                              lambda a: "deal=" if a == DEAL else None, lambda _: 9, reg, NFT, {})[0]


def test_deal_through_a_confirmed_deployer_is_seen():
    found = _through_deployer(REG_DEALS.factories)
    assert [(d["kind"], d["seller"], d["buyer"], d["marketplace"]) for d in found] == [("swap", A, B, "Marketapp")]


def test_unconfirmed_deployer_is_not_looked_through():
    assert _through_deployer({DEPLOYER: Factory(DEPLOYER, "Marketapp", False)}) == []


# --- «вероятно» (owner 2026-11-11): strong evidence, not confirmed -------------------------

LIKELY_FEE, GG_FACTORY, OFFER = ("0:" + c * 64 for c in "34a")
REG_LIKELY = Registry(
    collections={}, escrow_codes={},
    fee_wallets={LIKELY_FEE: FeeWallet(LIKELY_FEE, "Getgems", False, likely=True),
                 FEE_CANDIDATE: FeeWallet(FEE_CANDIDATE, "Getgems", False)},
    factories={GG_FACTORY: Factory(GG_FACTORY, "Getgems", True)},
)


def test_likely_fee_wallet_gives_a_hedged_name_and_a_candidate_none():
    assert marketplace.by_fee_wallet(LIKELY_FEE, REG_LIKELY).marketplace == "вероятно Getgems (не подтверждено)"
    assert marketplace.by_fee_wallet(FEE_CANDIDATE, REG_LIKELY).marketplace == marketplace.UNKNOWN


def test_confirmed_factory_beats_a_likely_fee_wallet():
    listing = {"fee_wallet": LIKELY_FEE, "factory": GG_FACTORY}
    assert marketplace.by_listing(listing, REG_LIKELY).marketplace == "Getgems"
    assert marketplace.by_listing({**listing, "factory": None}, REG_LIKELY).marketplace == "вероятно Getgems (не подтверждено)"


def test_unknown_code_deal_named_only_as_likely_by_its_fee():
    v = marketplace.by_escrow_code("unknown=", None, REG_LIKELY, frozenset({LIKELY_FEE, B}))
    assert v.marketplace == "вероятно Getgems (не подтверждено)" and "неизвестным кодом" in v.how
    assert marketplace.by_escrow_code("unknown=", None, REG_LIKELY, frozenset({FEE_CANDIDATE})).marketplace == marketplace.UNKNOWN
    two = Registry(collections={}, escrow_codes={}, fee_wallets={
        LIKELY_FEE: FeeWallet(LIKELY_FEE, "Getgems", True), FEE_OK: FeeWallet(FEE_OK, "Mena", True)})
    assert marketplace.by_escrow_code("unknown=", None, two, frozenset({LIKELY_FEE, FEE_OK})).marketplace == marketplace.UNKNOWN


def test_codes_known_only_as_a_contract_stay_unnamed():
    reg = Registry(collections={}, escrow_codes={}, fee_wallets={FEE_OK: FeeWallet(FEE_OK, "Mena", True)},
                   contract_only_codes=frozenset({"old="}))
    assert marketplace.by_escrow_code("old=", None, reg, frozenset({FEE_OK})).marketplace == marketplace.UNKNOWN
