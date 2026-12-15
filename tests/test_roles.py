"""Address roles (ADR-0071): one place decides what an address is; candidates never give a name."""

from mena_agent.chain.toncenter import BURN_ADDRESS, Account
from mena_agent.detectors import roles
from mena_agent.detectors.accounts import AccountKind
from mena_agent.registry import (
    ContractCode, EscrowCode, Exchange, Factory, FeeWallet, Registry, load,
)

W, SALE, ESC, UNK, NEW = ("0:" + c * 64 for c in "abcde")
FEE, FEE_C, DEP, GATE, EXC, EXC_C = ("0:" + c * 64 for c in "123456")

REG = Registry(
    collections={},
    escrow_codes={"esc=": EscrowCode("esc=", "Mena", True)},
    fee_wallets={FEE: FeeWallet(FEE, "Getgems", True), FEE_C: FeeWallet(FEE_C, "X", False)},
    contract_codes={"sale=": ContractCode("sale=", "fixprice_sale", "Getgems", "sale", "v4r1", "src", True)},
    factories={DEP: Factory(DEP, "Marketapp", True)},
    gift_gateways={GATE: "Fragment Gift Minter"},
    exchanges={EXC: Exchange(EXC, "Binance", "ton-assets", True), EXC_C: Exchange(EXC_C, "Y", "ton-assets", False)},
)
WALLET = (Account("wallet", "w="), AccountKind(True, "код кошелька"))
CONTRACT = (Account("contract", "zzz="), AccountKind(False, "код не кошелька"))


def role(address, state=(None, None), sale_contracts=None):
    return roles.of(address, *state, REG, sale_contracts)


def test_wallet_and_unknown_contract():
    assert role(W, WALLET).kind == "wallet" and not role(W, WALLET).intermediary
    r = role(UNK, CONTRACT)
    assert r.text == "неизвестный контракт" and "не знаем" in r.evidence


def test_no_guess_without_data():
    assert role(UNK).kind == "no_data"
    assert role(NEW, (Account("undeployed", None), AccountKind(None, "нет кода"))).kind == "not_deployed"


def test_registry_roles_win_over_wallet_code():
    # the Fragment gateway is a highload wallet; its role is the gateway, not «кошелёк»
    assert role(GATE, WALLET).text == "шлюз подарков Telegram (Fragment Gift Minter)"
    assert role(EXC, WALLET).text == "биржа или кастодиальный сервис (Binance)"
    assert role(FEE, WALLET).text == "кошелёк комиссии площадки Getgems"
    assert role(DEP, CONTRACT).text == "деплоер площадки Marketapp"
    assert all(role(a, WALLET).intermediary for a in (GATE, EXC, FEE))


def test_candidates_never_give_a_name():
    r = role(FEE_C, WALLET)
    assert r.kind == "wallet" and "кандидат" in r.evidence and "X" in r.evidence
    r = role(EXC_C, WALLET)
    assert r.kind == "wallet" and "кандидат в биржи" in r.evidence


def test_sale_contract_named_only_by_confirmed_fee_wallet():
    listing = {"fee_wallet": FEE, "factory": None, "lister": W, "contracts": [SALE]}
    r = role(SALE, (Account("contract", "sale="), AccountKind(False, "")), {SALE: listing})
    assert r.text == "контракт продажи Getgems" and r.intermediary
    unknown = {**listing, "fee_wallet": FEE_C}
    assert role(SALE, CONTRACT, {SALE: unknown}).text == "контракт продажи"


def test_code_says_what_program_not_whose():
    r = role(ESC, (Account("contract", "esc="), AccountKind(False, "")))
    assert r.kind == "escrow" and "не по коду" in r.evidence
    r = role(UNK, (Account("contract", "sale="), AccountKind(False, "")))
    assert r.text == "контракт: sale v4r1" and "не говорит, чей" in r.evidence


def test_burn_address():
    assert role(BURN_ADDRESS).kind == "burn"


def test_real_registry_gateways_have_names():
    reg = load()
    assert reg.gift_gateways["0:158136239adb15dd59df90c641f9efd312cfeb8664f218f4c3e5fce9d95e6c07"] == "Fragment Gift Minter"
    # ADR-0068: 128 addresses from Tonkeeper, approved by the owner as a whole (2026-11-11)
    assert len(reg.exchanges) == 128 and all(e.confirmed for e in reg.exchanges.values())


def test_the_nfts_own_collection():
    r = roles.of(UNK, *CONTRACT, REG, None, UNK)
    assert r.kind == "collection" and "в нашем реестре — нет" in r.evidence


def test_likely_fee_wallet_role_is_hedged():
    reg = Registry(collections={}, escrow_codes={}, fee_wallets={FEE_C: FeeWallet(FEE_C, "Getgems", False, likely=True)})
    r = roles.of(FEE_C, *WALLET, reg)
    assert r.text == "кошелёк комиссии площадки, вероятно Getgems (не подтверждено)" and r.intermediary
