"""Put the sources side by side. Pure function: facts in, verdicts out.

Two levels (owner's decision 2026-10-29, plan 01 § 2):
1. Full history — our count of ownership changes vs TonAPI events
   (independent indexer). A mismatch goes to the human review queue.
2. Recent window — every indexer vs the liteserver, compared by
   transaction HASH, not by count. Here the node is the judge.

Statuses: "ok", "mismatch", "unavailable". A missing source is never
counted as agreement.
"""

from __future__ import annotations

from typing import Any


def compare(facts: dict[str, Any]) -> list[dict]:
    """facts: {"ours", "tonapi_events", "toncenter_nft_transfers", "toncenter_tx",
    "tonapi_tx", "tonapi_owner", "liteserver"}; a failed source holds {"unavailable": reason}."""
    ours = facts["ours"]
    checks = [
        _transfers(ours, facts),
        _owner(ours, facts),
        _window(ours, facts),
    ]
    if not ours["complete"]:
        checks.append({"check": "our_tool_complete", "status": "mismatch",
                       "values": {"errors": ours["errors"]},
                       "note": "инструмент сам сказал, что ответ неполный"})
    return checks


def _transfers(ours: dict, facts: dict) -> dict:
    """Ownership changes: ours vs TonAPI events (independent indexer).

    Raw transfer-op counts go to `reference`: they are not a judge, because
    a Fragment NFT changes owner without the transfer op.
    """
    values: dict[str, Any] = {
        "ours": ours["transfers"],
        "tonapi_events": _value(facts["tonapi_events"], lambda v: v),
    }
    cap = ours["cap_lt"]
    check = _verdict("transfers_count", values, "уровень 1: смены владельца, вся история; при расхождении — разбор")
    check["reference"] = {
        "toncenter_nft_transfers": _value(facts["toncenter_nft_transfers"], lambda v: v),
        "transfer_ops_toncenter": _value(facts["toncenter_tx"], lambda txs: _ok_transfers(txs, cap)),
        "transfer_ops_tonapi": _value(facts["tonapi_tx"], lambda txs: _ok_transfers(txs, cap)),
    }
    return check


def _owner(ours: dict, facts: dict) -> dict:
    # When the NFT is on sale, the on-chain owner is the sale contract and
    # TonAPI reports the seller as owner plus the sale contract separately.
    values: dict[str, Any] = {"ours": ours["owner"]}
    ta = facts["tonapi_owner"]
    if _missing(ta):
        values["tonapi"] = ta
    else:
        values["tonapi"] = ta["sale_contract"] or ta["owner"]
    ls = facts["liteserver"]
    values["liteserver"] = ls if _missing(ls) else ls["owner"]
    return _verdict("owner", values, "владелец из контракта (liteserver) — судья")


def _window(ours: dict, facts: dict) -> dict:
    ls = facts["liteserver"]
    if _missing(ls):
        return {"check": "recent_window", "status": "unavailable", "values": {"liteserver": ls}}
    node = [t for t in ls["transactions"] if t["lt"] <= ours["cap_lt"]]
    if not node:
        return {"check": "recent_window", "status": "ok",
                "values": {"transactions": 0, "node_stopped": ls.get("window_edge")},
                "note": "в окне узла нет транзакций этого NFT — сверять по узлу нечего"}
    lo = min(t["lt"] for t in node)
    node_hashes = {t["hash"] for t in node}
    values: dict[str, Any] = {"window_lt": [lo, max(t["lt"] for t in node)], "liteserver": len(node_hashes),
                              "node_stopped": ls.get("window_edge")}
    status = "ok"
    for name in ("toncenter_tx", "tonapi_tx"):
        src = facts[name]
        if _missing(src):
            values[name] = src
            status = "unavailable" if status == "ok" else status
            continue
        hashes = {t["hash"] for t in src if lo <= t["lt"] <= ours["cap_lt"]}
        missing, extra = sorted(node_hashes - hashes), sorted(hashes - node_hashes)
        values[name] = {"count": len(hashes), "missing": missing, "extra": extra}
        if missing or extra:
            status = "mismatch"
    return {"check": "recent_window", "status": status, "values": values,
            "note": "уровень 2: последние транзакции, сверка по хешам с узлом сети"}


def _ok_transfers(txs: list[dict], cap_lt: int) -> int:
    return sum(1 for t in txs if t["transfer_ok"] and t["lt"] <= cap_lt)


def _value(src, fn):
    return src if _missing(src) else fn(src)


def _missing(src) -> bool:
    return isinstance(src, dict) and "unavailable" in src


def _verdict(name: str, values: dict, note: str) -> dict:
    present = [v for v in values.values() if not _missing(v)]
    if len(set(map(str, present))) > 1:
        status = "mismatch"
    elif len(present) < len(values):
        status = "unavailable"
    else:
        status = "ok"
    return {"check": name, "status": status, "values": values, "note": note}
