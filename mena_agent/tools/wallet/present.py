"""The concise shape of the wallet tool for the model (detailed = analyze output).

Same rules as nft_history.present: facts are only selected, never recomputed,
so the two shapes cannot disagree; whatever is cut is named in `omitted`, so
the model does not invent it. Addresses stay raw and full: the agent swaps
them for labels, and a user-friendly «UQ…» would slip past that swap.

Measured on the owner's three wallets (2026-11-11): detailed 5265 characters.
"""

from __future__ import annotations

from collections import Counter

STATE = ("type", "status", "balance_gram", "seqno", "seqno_meaning")
FUNDER = ("address", "gram", "time", "role", "intermediary")


def concise(result: dict) -> dict:
    if "state" not in result:  # not a wallet or an invalid address: already short
        return result
    out = {k: result[k] for k in ("address", "as_of", "complete", "errors") if k in result}
    out["state"] = {k: result["state"][k] for k in STATE if k in result["state"]}
    out["age"] = result["age"]
    omitted = ["source: Toncenter v3", "funder.evidence: как установлена роль пополнившего"]

    funder = result.get("funder")
    if funder is None:
        out["funder"] = None
    else:
        out["funder"] = {k: funder[k] for k in FUNDER if k in funder}
        if funder.get("profile"):
            out["funder"]["profile"] = funder["profile"]["meaning"]
    skipped = result.get("funder_skipped") or []
    if skipped:
        out["funder_skipped"] = dict(Counter(s["why"] for s in skipped))
        omitted.append("funder_skipped: только причины и сколько раз, без адресов (спам и неизвестные контракты)")

    activity = result["activity"]
    out["activity"] = {"actions_seen": activity["actions_seen"], "from": activity["from"], "to": activity["to"],
                       "by_type": activity["by_type"], "note": activity["note"]}
    out["holdings"] = result["holdings"]
    out["lookalikes"] = result["lookalikes"]
    out["signals"] = result["signals"]
    out["untrusted"] = result["untrusted"]
    if "roles" in result:  # what each address is (ADR-0071): the reader sees a wallet as UQ…, not EQ…
        out["roles"] = result["roles"]
    out["omitted"] = {"what": omitted, "how_to_get": "полные данные — тот же инструмент с response_format=detailed"}
    return out


EXAMPLE_TRADES = 3  # the model answers from totals; a paid model with a larger limit may get more (owner 2026-11-15)


def concise_profile(result: dict) -> dict:
    """The trader profile for the model: every total, and only the 3 best and 3 worst closed trades
    instead of all of them. The full list was ~90 % of the result: an active trader's profile with
    the question made one request of 8411 tokens, over Groq's free 8000 (exam, 2026-11-15).
    The card is printed from totals only, so it is the same from either form."""
    realized = result.get("realized")
    if not isinstance(realized, dict) or "trades" not in realized:
        return result
    from fractions import Fraction

    trades = sorted(realized["trades"], key=lambda t: Fraction(t["profit_gram"]))
    short = {k: v for k, v in realized.items() if k != "trades"}
    short |= {"trades_total": len(trades), "best_trades": trades[-EXAMPLE_TRADES:][::-1],
              "worst_trades": trades[:EXAMPLE_TRADES]}
    return {**result, "realized": short}
