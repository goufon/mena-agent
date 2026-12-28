"""Concise shape of the offer analysis result for the LLM (spec 07, § 2.5).

Keeps every side total, contract verdict, risk signal summary, check list and
omitted count identical to `detailed`, while enforcing a hard UTF-8 byte ceiling
(OWASP Agentic Security 2026: Denial of Wallet / Token Budget Pre-Transaction Check)
so large offers (20-50 NFTs) stay well under Groq's 8000-token per-request cap.
"""

from __future__ import annotations

import json

MAX_NFT_ROWS = 10
MAX_CONCISE_BYTES = 12_000  # ~3000-3500 tokens even for Russian text + JSON
MAX_UNTRUSTED_CHARS = 120


def _json_bytes(obj: dict) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _trim_to_budget(out: dict, max_bytes: int) -> dict:
    """Progressively trim non-critical details until UTF-8 JSON size <= max_bytes.

    Never drops `offer`, `sides`, `contract`, `signals_summary`, or critical signals.
    """
    if _json_bytes(out) <= max_bytes:
        return out

    omitted = dict(out.get("omitted") or {})

    # 1. Trim untrusted text blocks
    untrusted = out.get("untrusted")
    if isinstance(untrusted, dict):
        trimmed_u = {}
        for k, v in untrusted.items():
            if isinstance(v, dict) and isinstance(v.get("text"), str) and len(v["text"]) > MAX_UNTRUSTED_CHARS:
                trimmed_u[k] = {**v, "text": v["text"][:MAX_UNTRUSTED_CHARS] + "…"}
            else:
                trimmed_u[k] = v
        out["untrusted"] = trimmed_u
    if _json_bytes(out) <= max_bytes:
        return out

    # 2. Trim NFT rows (drop least critical rows from the back)
    nfts = list(out.get("nfts") or [])
    dropped_nfts = 0
    while nfts and _json_bytes(out) > max_bytes:
        nfts.pop()
        dropped_nfts += 1
        out["nfts"] = nfts
    if dropped_nfts:
        omitted["nfts_summary_trimmed"] = omitted.get("nfts_summary_trimmed", 0) + dropped_nfts
        omitted["budget_trimmed"] = True
        out["omitted"] = omitted
    if _json_bytes(out) <= max_bytes:
        return out

    # 3. Strip evidence on warning signals (keep code, severity, text), then cap warnings if still huge
    signals = list(out.get("signals") or [])
    compact_signals = [
        {"code": s["code"], "severity": s["severity"], "text": s["text"]}
        if s.get("severity") != "critical"
        else s
        for s in signals
    ]
    out["signals"] = compact_signals
    omitted["budget_trimmed"] = True
    out["omitted"] = omitted
    if _json_bytes(out) <= max_bytes:
        return out

    # 4. Keep all critical signals; drop trailing warning signals until under cap
    crit = [s for s in compact_signals if s.get("severity") == "critical"]
    warn = [s for s in compact_signals if s.get("severity") != "critical"]
    dropped_warn = 0
    while warn and _json_bytes(out) > max_bytes:
        warn.pop()
        dropped_warn += 1
        out["signals"] = crit + warn
    if dropped_warn:
        omitted["warning_signals_trimmed"] = dropped_warn
        out["omitted"] = omitted
    return out


def _compact_valuation(v: dict | None) -> dict | None:
    """Keep valuation concise for the LLM: drop redundant zero counters and null deltas."""
    if not isinstance(v, dict):
        return None

    def _side(s: dict) -> dict:
        out = {"known_floor_gram": s["known_floor_gram"], "complete_floor": s["complete_floor"]}
        if s.get("nfts_total"):
            out["nfts_total"] = s["nfts_total"]
            out["nfts_floor_priced"] = s["nfts_floor_priced"]
            if s.get("nfts_last_sale_priced"):
                out["nfts_last_sale_priced"] = s["nfts_last_sale_priced"]
        if v.get("side1", {}).get("nfts_last_sale_priced") or v.get("side2", {}).get("nfts_last_sale_priced"):
            out["known_last_sale_gram"] = s["known_last_sale_gram"]
            out["complete_last_sale"] = s["complete_last_sale"]
        if s.get("jettons_total"):
            out["jettons_gram"] = s["jettons_gram"]
            out["jettons_priced"] = s["jettons_priced"]
            out["jettons_total"] = s["jettons_total"]
        for k in ("jettons_excluded_risk", "nfts_excluded_risk", "nfts_wash_excluded", "floor_sampled"):
            if s.get(k):
                out[k] = s[k]
        return out

    s1, s2 = _side(v["side1"]), _side(v["side2"])
    has_data = any(
        s.get("nfts_floor_priced") or s.get("nfts_last_sale_priced") or s.get("jettons_priced")
        or s.get("jettons_excluded_risk") or s.get("nfts_excluded_risk") or s.get("nfts_wash_excluded")
        for s in (s1, s2)
    ) or bool(v.get("fees_gram"))
    if not has_data:
        return {"currency": v["currency"], "partial_floor": v["partial_floor"], "note": v["note"]}

    out: dict = {
        "currency": v["currency"],
        "perspective": v["perspective"],
        "side1": s1,
        "side2": s2,
        "partial_floor": v["partial_floor"],
    }
    for k in (
        "fees_gram", "seller_net_gram",
        "delta_floor_gram", "delta_floor_percent",
        "delta_last_sale_gram", "delta_last_sale_percent",
        "note",
    ):
        if v.get(k) is not None:
            out[k] = v[k]
    return out


def concise(result: dict, *, max_bytes: int = MAX_CONCISE_BYTES) -> dict:
    if "offer" not in result:
        return result
    nfts = result.get("nfts") or []
    # Keep all NFTs that have deep history, price guide, SBT/custody/lock flags, or failed ownership/found checks; cap the rest
    important = [
        n for n in nfts
        if (
            n.get("deep_checked")
            or n.get("gift_price_guide")
            or not n.get("found")
            or n.get("burned")
            or n.get("is_sbt")
            or n.get("in_sale_contract") is False
            or n.get("auction_locked")
        )
    ]
    extra = [n for n in nfts if n not in important]
    shown_nfts = important + extra[:max(0, MAX_NFT_ROWS - len(important))]
    hidden_nfts = len(nfts) - len(shown_nfts)

    short_nfts = []
    for n in shown_nfts:
        item = {k: n[k] for k in ("address", "side", "found", "deep_checked", "actual_owner", "burned", "is_sbt",
                                  "in_sale_contract", "auction_locked",
                                  "collection_in_registry", "collection_registry_name", "totals",
                                  "last_sale", "sales_stats", "gift_price_guide",
                                  "listing_age_days", "listed_since") if k in n}
        short_nfts.append(item)

    omitted = dict(result.get("omitted") or {})
    if hidden_nfts > 0:
        omitted["nfts_summary_trimmed"] = hidden_nfts

    out = {
        "as_of": result["as_of"],
        "complete": result["complete"],
        "errors": result["errors"],
        "offer": result["offer"],
        "sides": {
            k: {f: v[f] for f in ("wallet", "gram", "nfts_count", "jettons_count")}
            for k, v in result["sides"].items()
        },
        "valuation": _compact_valuation(result.get("valuation")),
        "contract": result["contract"],
        "wallets": result["wallets"],
        "nfts": short_nfts,
        "jettons": result["jettons"],
        "signals": result["signals"],
        "signals_summary": result["signals_summary"],
        "notes": result["notes"],
        "checks_run": result["checks_run"],
        "omitted": omitted,
        "untrusted": result["untrusted"],
        "roles": result["roles"],
    }
    return _trim_to_budget(out, max_bytes)
