"""Tool "jetton" (spec: docs/specs/06-jetton.md). Facts only: what the jetton is and what it costs.

Layers as in wallet: fetch.collect (network) -> analyze.analyze (pure) -> present (what the model sees).
Input: the master address, or a name looked up in Tonkeeper's list (exactly one match -> its address).
"""

from __future__ import annotations

import time
from pathlib import Path

import httpx

from mena_agent.registry import load as load_registry
from mena_agent.ton.address import AddressError, normalize
from mena_agent.ton.toncenter import ToncenterClient, ToncenterError

from .analyze import analyze
from .fetch import NotAMaster, collect
from .present import concise

FORMATS = ("concise", "detailed")
MAX_CANDIDATES = 5
ASK_ADDRESS = "пришли адрес мастера жетона; жетонов с таким именем может быть много поддельных"


def get_jetton(address: str | None = None, *, name: str | None = None, response_format: str = "concise",
               client: ToncenterClient | None = None, exchange: httpx.Client | None = None,
               cache_root: Path | None = None, now: int | None = None) -> dict:
    """Facts about one jetton. Invalid input -> errors, no network call."""
    if response_format not in FORMATS:
        return {"errors": [f"response_format must be one of {FORMATS}, got {response_format!r}"]}
    registry = load_registry()
    resolved = None
    if not address:
        found = registry.jettons_by_name(name)
        if len(found) != 1:
            return {"candidates": [{"name": j.name, "symbol": j.symbol, "address": j.address}
                                   for j in found[:MAX_CANDIDATES]],
                    "candidates_total": len(found), "errors": [ASK_ADDRESS]}
        address, resolved = found[0].address, {"name": name, "address": found[0].address}
    try:
        master = normalize(address)
    except AddressError as exc:
        return {"errors": [f"invalid address: {exc}"]}
    own = client is None
    client = client or ToncenterClient()
    try:
        bundle = collect(client, master, registry, detailed=response_format == "detailed",
                         now=now or int(time.time()), exchange=exchange, cache_root=cache_root)
    except NotAMaster:
        return {"errors": ["это не мастер жетона: Toncenter не знает жетона с таким адресом"]}
    except ToncenterError as exc:
        return {"errors": [f"Toncenter не ответил: {exc}"]}
    finally:
        if own:
            client.close()
    result = analyze(bundle, registry, now or int(time.time()))
    if resolved:
        result["resolved_from_name"] = resolved
    return concise(result) if response_format == "concise" else result
