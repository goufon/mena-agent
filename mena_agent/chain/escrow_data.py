"""Translator for the data of Mena escrow contracts (SwapEscrow, SwapEscrowNosup, SwapEscrowV2).

The deal's terms live in the contract's DATA, set by whoever deploys it —
users do, not Mena. So the same code can carry anyone's fee wallet and
anyone's supervisor; the code hash alone proves only which program runs.

Layout (github.com/menabarter/contract, contracts/storage.tolk and
contracts/v2/storage.tolk, read 2026-11-03), root cell:
swapId uint64, phase uint3, owner1, owner2, feeWallet (addresses), nine
uint16 counters, assets (map = maybe-ref), then refs grams, [sup], dist.
`sup` exists only in supervised versions; its first field is the
supervisor address. Read strictly in order, and anything left over means
"not this layout". Checked on 16 live escrows:
the parsed supervisor equals the V2 getter supervisor().

Pure function, no network. Any parse problem gives None: the caller then
says "terms not read" instead of guessing.
"""

from __future__ import annotations

from typing import NamedTuple

from pytoniq_core import Cell


PHASES = {
    0: "SETUP",
    1: "ACTIVE",
    2: "EXECUTING",
    3: "DONE",
    4: "CANCELLED",
}


class EscrowTerms(NamedTuple):
    owner1: str | None
    owner2: str | None
    fee_wallet: str | None
    supervisor: str | None  # None also for versions without a supervisor
    phase: int | None = None
    assets_count: int | None = None
    required1_count: int | None = None
    required2_count: int | None = None
    received1_count: int | None = None
    received2_count: int | None = None
    pending_wallets: int | None = None
    jettons_count: int | None = None
    received_jettons1: int | None = None
    received_jettons2: int | None = None
    gram1_nano: int = 0
    gram2_nano: int = 0
    nfts1: tuple[str, ...] = ()
    nfts2: tuple[str, ...] = ()
    jettons1: tuple[tuple[str, int], ...] = ()
    jettons2: tuple[tuple[str, int], ...] = ()


def _raw(address) -> str | None:
    return f"{address.wc}:{address.hash_part.hex()}" if address is not None else None


def _parse_asset(s) -> tuple[int, int, str | None, int]:
    """Parse Asset prefix shared by SwapEscrow, SwapEscrowNosup, SwapEscrowV2:
    kind: uint2 (0=NFT, 1=Jetton), ownerSide: uint2 (1|2), addr: address,
    jettonWallet: address?, amount: coins, received: bool, ...
    """
    kind = s.load_uint(2)
    owner_side = s.load_uint(2)
    addr = _raw(s.load_address())
    s.load_address()  # jettonWallet (optional; addr_none for NFT)
    amount = s.load_coins()
    return kind, owner_side, addr, amount


def terms(data_boc: str | None, *, supervised: bool) -> EscrowTerms | None:
    if not data_boc:
        return None
    try:
        root = Cell.one_from_boc(data_boc)
        s = root.begin_parse()
        s.load_uint(64)  # swapId
        phase = s.load_uint(3)
        owner1, owner2, fee = s.load_address(), s.load_address(), s.load_address()
        # 9 uint16 counters in exact order (SwapEscrow / SwapEscrowNosup / SwapEscrowV2 Storage):
        (
            assets_count,
            required1_count,
            required2_count,
            received1_count,
            received2_count,
            pending_wallets,
            jettons_count,
            received_jettons1,
            received_jettons2,
        ) = (s.load_uint(16) for _ in range(9))
        assets_dict = s.load_dict(16, value_deserializer=_parse_asset) or {}
        grams_slice = s.load_ref().begin_parse()
        gram1_nano = grams_slice.load_coins()
        gram2_nano = grams_slice.load_coins()
        supervisor = _raw(s.load_ref().begin_parse().load_address()) if supervised else None
        s.load_ref()  # dist: the last ref; nothing must be left after it
        if s.remaining_bits or s.remaining_refs:
            return None  # not the layout we know
        nfts1: list[str] = []
        nfts2: list[str] = []
        jettons1: list[tuple[str, int]] = []
        jettons2: list[tuple[str, int]] = []
        for idx in sorted(assets_dict):
            kind, side, addr, amount = assets_dict[idx]
            if side not in (1, 2) or kind not in (0, 1):
                return None  # unknown ownerSide or asset kind: fail closed (L4)
            if not addr:
                continue
            if kind == 0:
                (nfts1 if side == 1 else nfts2).append(addr)
            else:
                (jettons1 if side == 1 else jettons2).append((addr, amount))
        return EscrowTerms(
            _raw(owner1),
            _raw(owner2),
            _raw(fee),
            supervisor,
            phase=phase,
            assets_count=assets_count,
            required1_count=required1_count,
            required2_count=required2_count,
            received1_count=received1_count,
            received2_count=received2_count,
            pending_wallets=pending_wallets,
            jettons_count=jettons_count,
            received_jettons1=received_jettons1,
            received_jettons2=received_jettons2,
            gram1_nano=gram1_nano,
            gram2_nano=gram2_nano,
            nfts1=tuple(nfts1),
            nfts2=tuple(nfts2),
            jettons1=tuple(jettons1),
            jettons2=tuple(jettons2),
        )
    except Exception:  # malformed or foreign data: never crash the analysis on chain data
        return None
