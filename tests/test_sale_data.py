"""Price in a Getgems-code fixed-price sale contract, read from its data (spec 05).

The expected values are the contract's own get-method answer recorded next to its data.
"""

import json
from pathlib import Path

from mena_agent.chain import sale_data

FIX = json.loads((Path(__file__).parent / "fixtures" / "gifts" / "sale_contracts.json").read_text())


def _getter(c):
    stack = c["stack"]
    if c["version"] == "v4r1":  # complete, created, marketplace, nft, owner, full_price, ...
        return int(stack[0]["value"], 16) != 0, int(stack[5]["value"], 16)
    return int(stack[1]["value"], 16) != 0, int(stack[6]["value"], 16)  # FIXP, complete, created, mkt, nft, owner, price


def test_price_matches_the_contracts_own_answer():
    assert {c["version"] for c in FIX} == {"v4r1", "v3r3"}
    for c in FIX:
        got = sale_data.price(c["data_boc"], c["version"])
        assert got is not None, c["address"]
        assert (got.complete, got.nano) == _getter(c), c["address"]


def test_zero_gram_price_comes_with_jetton_prices():
    zero = [c for c in FIX if c["version"] == "v4r1" and _getter(c)[1] == 0]
    assert zero, "fixture has a jetton-only sale"
    got = sale_data.price(zero[0]["data_boc"], "v4r1")
    assert got.nano == 0 and got.jettons and all(v > 0 for v in got.jettons.values())
    assert all(k.startswith("0:") and len(k) == 66 for k in got.jettons)


def test_garbage_or_unknown_version_is_none():
    assert sale_data.price("not a boc", "v4r1") is None
    assert sale_data.price(FIX[0]["data_boc"], "v9") is None
    assert sale_data.details("not a boc", "v4r1") is None
    assert sale_data.details(FIX[0]["data_boc"], "v9") is None


def test_details_matches_get_sale_data_marketplace_nft_owner():
    from pytoniq_core import Cell

    def raw_cell(item):
        a = Cell.one_from_boc(item["value"]).begin_parse().load_address()
        return f"{a.wc}:{a.hash_part.hex()}"

    for c in FIX:
        got = sale_data.details(c["data_boc"], c["version"])
        assert got is not None, c["address"]
        stack = c["stack"]
        off = 0 if c["version"] == "v4r1" else 1
        assert got.complete == (int(stack[off]["value"], 16) != 0)
        assert got.marketplace == raw_cell(stack[off + 2])
        assert got.nft == raw_cell(stack[off + 3])
        assert got.owner == raw_cell(stack[off + 4])
        assert got.nano == int(stack[off + 5]["value"], 16)


def test_gift_v1_details_and_price():
    import base64
    from fractions import Fraction
    from pytoniq_core import Address, begin_cell

    seller = "0:fcb06a213cbdc436333c9d430c25ffba2ced01c74004832cb204a41e772a8848"
    nft = "0:2f77eacb7333a3465483631790000e3223a5ff986f64ca4bd2e2a1b56956d751"
    fee_addr = "0:68f3a076d3451a18fd41e05c71b4c020545d46b2757064e65825ded0c49bf02c"

    def build_gift_v1(seller_nano: int, state: int, fee_bps: int = 200) -> str:
        fee_c = begin_cell().store_address(Address(fee_addr)).store_uint(fee_bps, 16).end_cell()
        info_c = (
            begin_cell()
            .store_address(Address(seller))
            .store_address(Address(nft))
            .store_coins(seller_nano)
            .store_uint(123456789, 64)
            .store_ref(fee_c)
            .end_cell()
        )
        root = begin_cell().store_coins(seller_nano).store_uint(state, 8).store_ref(info_c).end_cell()
        return base64.b64encode(root.to_boc()).decode()

    # Active listing: 8.127450981 + 2% (0.162549019) = 8.29 GRAM (exact mainnet EQDc_B5HD...)
    active_boc = build_gift_v1(8_127_450_981, state=1, fee_bps=200)
    sd = sale_data.details(active_boc, "gift_v1")
    assert sd is not None
    assert sd.nano == 8_290_000_000
    assert sd.complete is False
    assert sd.owner == seller
    assert sd.nft == nft
    assert sd.fee_wallet == fee_addr
    assert sd.fee_percent == Fraction(2, 1)
    sp = sale_data.price(active_boc, "gift_v1")
    assert sp == sale_data.SalePrice(8_290_000_000, False, {})

    # Sold listing: 7.833333334 + 2% (0.156666666) = 7.99 GRAM (exact mainnet EQANq3...)
    sold_boc = build_gift_v1(7_833_333_334, state=3, fee_bps=200)
    sd_sold = sale_data.details(sold_boc, "gift_v1")
    assert sd_sold is not None
    assert sd_sold.nano == 7_990_000_000
    assert sd_sold.complete is True
    assert sale_data.price(sold_boc, "gift_v1") == sale_data.SalePrice(7_990_000_000, True, {})


def test_broken_uninitialized_v3r3_with_addr_none_is_rejected():
    """Reproduces broken Spiced Wines sale 0:afbb775e... (get_sale_data exit_code=9, addr_none fields):
    must return None instead of a garbage 0.005 GRAM floor."""
    import base64
    from pytoniq_core import begin_cell

    broken = (
        begin_cell()
        .store_bit(0)  # complete=0
        .store_uint(0, 32)  # created_at
        .store_address(None)  # marketplace = addr_none
        .store_address(None)  # nft = addr_none
        .store_address(None)  # owner = addr_none
        .store_coins(5_155_140)
        .end_cell()
    )
    boc = base64.b64encode(broken.to_boc()).decode()
    assert sale_data.details(boc, "v3r3") is None
    assert sale_data.price(boc, "v3r3") is None


def test_gift_v1_invalid_workchain_fee_wallet_detected_and_skipped_in_index():
    """Reproduces mainnet Tama Gadgets #41657 sale 0:14089f9f... whose fee_address targets workchain 6:
    details() decodes it so offer analysis can raise a CRITICAL signal, while has_invalid_workchain() flags it
    and gifts.fetch.sale_prices / detect_unflagged_sales exclude it from the floor index."""
    import base64
    from pytoniq_core import Address, begin_cell
    from mena_agent.registry import load as load_registry
    from mena_agent.tools.gifts.fetch import detect_unflagged_sales, sale_prices

    reg = load_registry()
    gift_v1_hash = next(h for h, c in reg.contract_codes.items() if c.type == "fixprice_sale" and c.version == "gift_v1")
    seller = "0:b20ee637333542a2ce104b5cc2290b10230e35ed01a55695cf25e7af739cffbb"
    nft = "0:2579e600d4228f8f8bcf125283be21f2442b9270303dac7d04e190491ea9b275"
    sale_addr = "0:14089f9fa4d040d2aa7c3f8266e714de4dfa2af8662b56f18d0ee488cbe5e054"
    bad_fee = "6:a3935861f79daf59a13d6d182e1640210c02f98e3df18fda74b8f5ab141abf18"

    fee_c = begin_cell().store_address(Address(bad_fee)).store_uint(200, 16).end_cell()
    info_c = (
        begin_cell()
        .store_address(Address(seller))
        .store_address(Address(nft))
        .store_coins(2_000_000_000)
        .store_uint(117741826904162305, 64)
        .store_ref(fee_c)
        .end_cell()
    )
    root = begin_cell().store_coins(2_000_000_000).store_uint(1, 8).store_ref(info_c).end_cell()
    boc = base64.b64encode(root.to_boc()).decode()

    sd = sale_data.details(boc, "gift_v1")
    assert sd is not None and sd.nano == 2_040_000_000 and sd.fee_wallet == bad_fee
    assert sale_data.invalid_workchain(bad_fee) == 6
    assert sale_data.invalid_workchain(seller) is None
    assert sale_data.has_invalid_workchain(sd) == ("fee_wallet", bad_fee, 6)

    class FakeClient:
        def get(self, path, params=None):
            return {
                "accounts": [{
                    "address": sale_addr.upper(),
                    "status": "active",
                    "code_hash": gift_v1_hash,
                    "data_boc": boc,
                }]
            }

    prices, errs = sale_prices(FakeClient(), [{"address": nft, "on_sale": True, "sale_contract": sale_addr}], reg)
    assert errs == [] and prices == {}

    u_prices, u_contracts, u_errs = detect_unflagged_sales(
        FakeClient(), [{"address": nft, "on_sale": False, "owner": sale_addr}], reg,
    )
    assert u_errs == [] and u_prices == {} and u_contracts == {}



