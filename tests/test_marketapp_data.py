"""Unit tests for Marketapp P2P swap (v1/v2) and NFT bundle sale BoC decoders."""

from __future__ import annotations

import base64
from fractions import Fraction

from pytoniq_core import Address, HashMap, begin_cell

from mena_agent.chain import marketapp_data

MA_MP = "0:9a9cb80adfbd1662f5108766d73355ac2c03304fda1d25a479670e34efcd72b3"
MA_FEE = "0:3718704898d8c4e29f609426864626f43a07f014a2b25a91b8732caf6c0165b0"
W1 = "0:1111111111111111111111111111111111111111111111111111111111111111"
W2 = "0:2222222222222222222222222222222222222222222222222222222222222222"
NFT1 = "0:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
NFT2 = "0:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
NFT3 = "0:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
JMASTER = "0:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
JWALLET = "0:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
EVIL = "0:9999999999999999999999999999999999999999999999999999999999999999"


def _b64(cell) -> str:
    return base64.b64encode(cell.to_boc()).decode()


def _nft_dict(items: list[tuple[str, bool]]):
    if not items:
        return None
    hm = HashMap(256, value_serializer=lambda v, b: b.store_uint(1 if v else 0, 1))
    for addr, dep in items:
        hm.set_int_key(int(addr.split(":", 1)[1], 16), dep)
    return hm.serialize()


def make_swap_boc(
    *,
    layout: str = "marketapp_v2",
    status: int = 0,
    created_at: int = 1796988457,
    expires_at: int = 1797074857,
    owner1: str = W1,
    amt1_req: int = 120 * 10**9,
    amt1_rec: int = 120 * 10**9,
    fee1: int = 24 * 10**8,
    nfts1: list[tuple[str, bool]] | None = None,
    owner2: str = W2,
    amt2_req: int = 0,
    amt2_rec: int = 0,
    fee2: int = 0,
    nfts2: list[tuple[str, bool]] | None = None,
    marketplace: str = MA_MP,
    fee_wallet: str = MA_FEE,
    jetton_master: str | None = None,
    jetton_wallet: str | None = None,
) -> str:
    n1 = [(NFT1, True)] if nfts1 is None else nfts1
    n2 = [(NFT2, False)] if nfts2 is None else nfts2

    def _side_cell(owner, req, rec, fee, nfts):
        rec_c = sum(1 for _, d in nfts if d)
        return (
            begin_cell()
            .store_address(Address(owner))
            .store_coins(req)
            .store_coins(rec)
            .store_coins(fee)
            .store_uint(rec_c, 8)
            .store_uint(len(nfts), 8)
            .store_maybe_ref(_nft_dict(nfts))
            .end_cell()
        )

    s1 = _side_cell(owner1, amt1_req, amt1_rec, fee1, n1)
    s2 = _side_cell(owner2, amt2_req, amt2_rec, fee2, n2)
    mc = begin_cell().store_address(Address(marketplace)).store_address(Address(fee_wallet)).end_cell()
    root = (
        begin_cell()
        .store_uint(status, 2)
        .store_uint(created_at, 64)
        .store_uint(expires_at, 64)
        .store_ref(s1)
        .store_ref(s2)
        .store_ref(mc)
    )
    if layout == "marketapp_v2":
        jcell = None
        if jetton_master is not None:
            jcell = (
                begin_cell()
                .store_address(Address(jetton_master))
                .store_address(Address(jetton_wallet) if jetton_wallet else None)
                .store_uint(0x1234, 256)
                .end_cell()
            )
        root.store_maybe_ref(jcell)
    return _b64(root.end_cell())


def make_bundle_boc(
    *,
    state: int = 1,
    owner: str = W1,
    marketplace: str = MA_MP,
    created_at: int = 1796991232,
    expires_at: int = 1804767232,
    price_nano: int = 25 * 10**9,
    nfts: list[tuple[str, bool]] | None = None,
    fee_wallet: str = MA_FEE,
    royalty_address: str = MA_FEE,
    fee_num: int = 2,
    fee_den: int = 100,
    roy_num: int = 0,
    roy_den: int = 0,
) -> str:
    items = [(NFT1, True), (NFT2, True), (NFT3, True)] if nfts is None else nfts
    rec_c = sum(1 for _, d in items if d) if state != 3 else 0
    r0 = begin_cell().store_address(Address(owner)).store_address(Address(marketplace)).store_uint(created_at, 64).end_cell()
    r1 = (
        begin_cell()
        .store_uint(state, 3)
        .store_uint(expires_at, 64)
        .store_coins(price_nano)
        .store_uint(rec_c, 8)
        .store_uint(len(items), 8)
        .store_maybe_ref(_nft_dict(items))
        .end_cell()
    )
    r2 = (
        begin_cell()
        .store_address(Address(fee_wallet))
        .store_address(Address(royalty_address))
        .store_uint(fee_num, 32)
        .store_uint(fee_den, 32)
        .store_uint(roy_num, 32)
        .store_uint(roy_den, 32)
        .end_cell()
    )
    return _b64(begin_cell().store_ref(r0).store_ref(r1).store_ref(r2).end_cell())


def test_swap_v2_gram_active():
    d = marketapp_data.swap_details(make_swap_boc(layout="marketapp_v2"), "marketapp_v2")
    assert d is not None
    assert d.status == 0 and d.status_name == "ACTIVE"
    assert d.is_jetton_mode is False
    assert d.side1.owner == W1 and d.side1.amount_required == 120 * 10**9 and d.side1.amount_received == 120 * 10**9
    assert d.side1.nfts == ((NFT1, True),) and d.side1.nfts_received_count == 1 and d.side1.nfts_total_count == 1
    assert d.side2.owner == W2 and d.side2.nfts == ((NFT2, False),) and d.side2.nfts_received_count == 0
    assert d.marketplace == MA_MP and d.fee_wallet == MA_FEE
    assert d.fee_percent == Fraction(2, 1)


def test_swap_v2_jetton_uninitialized():
    boc = make_swap_boc(
        layout="marketapp_v2",
        amt1_req=500_000_000,
        amt1_rec=0,
        fee1=10_000_000,
        jetton_master=JMASTER,
        jetton_wallet=None,
    )
    d = marketapp_data.swap_details(boc, "marketapp_v2")
    assert d is not None
    assert d.is_jetton_mode is True
    assert d.jetton_master == JMASTER
    assert d.jetton_wallet is None
    assert d.fee_percent == Fraction(2, 1)


def test_swap_v1_done():
    boc = make_swap_boc(layout="marketapp_v1", status=1, nfts2=[(NFT2, True)])
    d = marketapp_data.swap_details(boc, "marketapp_v1")
    assert d is not None
    assert d.status == 1 and d.status_name == "DONE"
    assert d.is_jetton_mode is False


def test_bundle_sale_active_and_complete():
    d = marketapp_data.bundle_details(make_bundle_boc(state=1))
    assert d is not None
    assert d.state == 1 and d.state_name == "ACTIVE"
    assert d.owner == W1 and d.marketplace == MA_MP
    assert d.price_nano == 25 * 10**9
    assert d.nfts_received_count == 3 and d.nfts_total_count == 3
    assert len(d.nfts) == 3
    assert d.fee_percent == Fraction(2, 1)
    assert d.royalty_percent is None


def test_invalid_inputs():
    assert marketapp_data.swap_details(None, "marketapp_v2") is None
    assert marketapp_data.swap_details("bad", "marketapp_v2") is None
    assert marketapp_data.swap_details(make_swap_boc(), "unknown") is None
    assert marketapp_data.bundle_details(None) is None
    assert marketapp_data.bundle_details("bad") is None


def test_nft_deals_context_terms_of_marketapp_swap():
    from mena_agent.chain.toncenter import Account
    from mena_agent.detectors.nft_deals import Context
    from mena_agent.registry import load as load_registry

    reg = load_registry()
    swap_v2 = next(h for h, e in reg.escrow_codes.items() if e.data_layout == "marketapp_v2")
    escrow_addr = "0:7c27ff93697cc134ae5af4874124983120a1729ed84022ef45291126c5442d01"
    ctx = Context(
        registry=reg,
        account_states={escrow_addr: Account("contract", swap_v2)},
        kinds={escrow_addr: False},
        escrow_data={escrow_addr.upper(): make_swap_boc(layout="marketapp_v2")},
    )
    terms = ctx.terms_of(escrow_addr)
    assert terms is not None
    assert terms.owner1 == W1
    assert terms.owner2 == W2
    assert terms.fee_wallet == MA_FEE
    assert terms.supervisor is None

