"""Cross-check tool: is the NFT history tool right, judged by other sources?

Usage:
    python -m mena_agent.verify <nft> [<nft> ...]   [--file list.txt] [--out report.json]

Prints only what disagrees; the full report (every value of every source)
goes to --out. Needs the optional dependency group `verify` (pytoniq).

Parts:
- sources.py — one function per source, all in the same shape;
- compare.py — pure comparison, tested without network;
- this module — runs the sources for each NFT, one client per source for
  the whole run (one shared rate limit per API, one liteserver connection).
"""

from __future__ import annotations

import asyncio
import json
import sys
import time

from mena_agent.ton.address import AddressError, normalize
from mena_agent.ton.toncenter import ToncenterClient
from mena_agent.ton.tonapi import tonapi_client

from . import sources
from .compare import compare


async def verify_many(nfts: list[str]) -> list[dict]:
    from pytoniq import LiteBalancer

    toncenter, tonapi = ToncenterClient(), tonapi_client()
    node = LiteBalancer.from_mainnet_config(trust_level=2)
    await node.start_up()
    reports = []
    try:
        for nft in nfts:
            started = time.time()
            reports.append(await _verify_one(nft, toncenter, tonapi, node))
            reports[-1]["seconds"] = round(time.time() - started, 1)
    finally:
        await node.close_all()
        toncenter.close()
        tonapi.close()
    return reports


async def _verify_one(nft: str, toncenter, tonapi, node) -> dict:
    try:
        nft = normalize(nft)
    except AddressError as exc:
        return {"nft": nft, "checks": [{"check": "address", "status": "mismatch", "values": {"error": str(exc)}}]}
    try:
        ours = sources.ours(nft, toncenter)  # first: its as_of caps everything else
    except sources.SourceUnavailable as exc:
        return {"nft": nft, "checks": [{"check": "our_tool", "status": "unavailable", "values": {"error": str(exc)}}]}
    cap = ours["cap_lt"]
    facts = {"ours": ours}
    for name, fn in (
        ("tonapi_events", lambda: sources.tonapi_ownership_changes(nft, tonapi, cap)),
        ("toncenter_nft_transfers", lambda: sources.toncenter_nft_transfers(nft, toncenter, cap)),
        ("toncenter_tx", lambda: sources.toncenter_transactions(nft, toncenter, cap)),
        ("tonapi_tx", lambda: sources.tonapi_transactions(nft, tonapi, cap)),
        ("tonapi_owner", lambda: sources.tonapi_owner(nft, tonapi)),
    ):
        try:
            facts[name] = fn()
        except sources.SourceUnavailable as exc:
            facts[name] = {"unavailable": str(exc)}
    try:
        facts["liteserver"] = await sources.liteserver(nft, node)
    except sources.SourceUnavailable as exc:
        facts["liteserver"] = {"unavailable": str(exc)}
    return {"nft": nft, "checks": compare(facts)}


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv()
    args, nfts, out = sys.argv[1:], [], None
    while args:
        a = args.pop(0)
        if a == "--file":
            nfts += [line.split("#")[0].strip() for line in open(args.pop(0), encoding="utf-8")]
        elif a == "--out":
            out = args.pop(0)
        else:
            nfts.append(a)
    nfts = [n for n in nfts if n]
    if not nfts:
        sys.exit(__doc__)
    reports = asyncio.run(verify_many(nfts))
    if out:
        with open(out, "w", encoding="utf-8") as f:
            json.dump(reports, f, ensure_ascii=False, indent=2)
    print(summary(reports))


def summary(reports: list[dict]) -> str:
    lines, bad = [], 0
    for r in reports:
        problems = [c for c in r["checks"] if c["status"] != "ok"]
        if problems:
            bad += 1
            lines.append(f"\n{r['nft']}")
            for c in problems:
                lines.append(f"  {c['status'].upper():12} {c['check']}: {json.dumps(c['values'], ensure_ascii=False)}")
    head = f"Проверено NFT: {len(reports)}; всё сошлось: {len(reports) - bad}; требуют разбора: {bad}"
    return head + "\n" + "\n".join(lines)


__all__ = ["verify_many", "compare", "summary"]
