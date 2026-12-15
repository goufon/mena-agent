"""Reading Mena escrow data (fee wallet, supervisor) from real recorded cells."""

from mena_agent.chain import escrow_data
from mena_agent.registry import load
from tests.test_nft_history import bundle

MENA_FEE = "0:c1b10f73614ffd13374c8ff8b1a5e630599599a62f3c3adc7f7fe4768b8c6590"
MENA_SUP = "0:28e70a7c24d3d98150de678653dcb9ce23a21670ef865564804b2e04fa19437b"


def _cells():
    b, reg = bundle("mena_test_nft"), load()
    for address, boc in b["escrow_data"].items():
        yield reg.escrow_codes[b["account_states"][address]["code_hash"]], boc


def test_every_recorded_escrow_names_mena_fee_wallet_and_supervisor_where_it_has_one():
    seen = set()
    for code, boc in _cells():
        t = escrow_data.terms(boc, supervised=code.supervised)
        assert t is not None and t.fee_wallet == MENA_FEE
        assert t.supervisor == (MENA_SUP if code.supervised else None)
        assert t.owner1 and t.owner2 and t.owner1 != t.owner2
        assert t.phase in escrow_data.PHASES
        assert t.assets_count == (t.required1_count or 0) + (t.required2_count or 0)
        assert len(t.nfts1) + len(t.jettons1) == t.required1_count
        assert len(t.nfts2) + len(t.jettons2) == t.required2_count
        assert t.gram1_nano >= 0 and t.gram2_nano >= 0
        seen.add(code.name)
    assert seen == {"SwapEscrow", "SwapEscrowNosup", "SwapEscrowV2"}


def test_garbage_or_missing_data_is_none_not_a_crash():
    assert escrow_data.terms(None, supervised=True) is None
    assert escrow_data.terms("bm90IGEgYm9j", supervised=True) is None  # "not a boc"
    _, nosup_boc = next((c, b) for c, b in _cells() if not c.supervised)
    assert escrow_data.terms(nosup_boc, supervised=True) is None  # 3 refs: not the supervised layout
