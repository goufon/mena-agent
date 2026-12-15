"""Concise answer for the model: short, consistent with detailed, hides nothing silently."""

import json

import pytest

from mena_agent.tools.nft_history import get_nft_history
from mena_agent.tools.nft_history.present import LAST_SWAPS, concise, short_contract

from test_nft_history import fragment, mena  # noqa: F401  (pytest fixtures)


def tokens(obj):
    return len(json.dumps(obj, ensure_ascii=False)) // 3  # rough: ~3 chars per token


def test_concise_is_much_smaller(mena):
    # 3100: +1 signal about owner text (2026-11-08); 3300: roles of the shown non-wallets, ~280 (ADR-0071);
    # 3400: + Russian meanings of the counted signals (answer repair, 2026-11-12), measured 3312 after the merge
    assert tokens(concise(mena)) < 3400 < tokens(mena)


def test_concise_keeps_every_number_of_detailed(mena):
    short = concise(mena)
    for key in ("owner", "totals", "holders_including_contracts", "collection", "untrusted", "complete", "errors"):
        assert short[key] == mena[key]
    # signals: the found ones, exactly as in detailed; the rest are named in `omitted`
    found = {k: v for k, v in mena["signals"].items() if (v.get("detected") if isinstance(v, dict) else v)}
    assert short["signals"] == found
    t = short["totals"]
    assert (t["transfers"], t["owners"], t["sales"]) == (mena["transfers_count"], mena["owners_count"], len(mena["sales"]))
    assert (t["listings"], t["listings_ended_without_sale"]) == (mena["listings"]["count"], mena["listings"]["ended_without_sale"])
    assert short["swaps_summary"]["count"] == len(mena["swaps"])
    assert short["swaps_summary"]["last_swaps"] == [short_contract(s) for s in mena["swaps"][-LAST_SWAPS:]]
    assert short["holding_summary"]["short_holds"] == mena["holding"]["short_holds"]
    assert short["holding_summary"]["periods"] == len(mena["holding"]["periods"])


def test_what_is_cut_is_said_explicitly(mena):
    omitted = concise(mena)["omitted"]
    assert any("swaps" in w for w in omitted["what"])
    assert "detailed" in omitted["how_to_get"]


def test_addresses_are_not_shortened(mena):
    for swap in concise(mena)["swaps_summary"]["last_swaps"]:
        assert len(swap["seller"]) == 66 and len(swap["buyer"]) == 66


def test_small_history_loses_nothing(fragment):
    short = concise(fragment)
    assert short["sales"] == [short_contract(s) for s in fragment["sales"]]
    assert not any("sales" in w for w in short["omitted"]["what"])


def test_unknown_format_is_an_actionable_error():
    result = get_nft_history("EQBR1uHiRFVQMIQvFQJd9vnd0Vex8-izICRrralPpplx2VEG", response_format="full")
    assert "concise" in result["errors"][0] and "detailed" in result["errors"][0]


def test_many_comments_are_grouped_and_flagged_ones_kept(mena):
    many = [{"time": f"2025-11-{d:02d}T00:00:00Z", "text": "back home", "flags": []} for d in range(1, 29)]
    many += [{"time": f"2025-10-{d:02d}T00:00:00Z", "text": f"Ref#{d}", "flags": []} for d in range(1, 15)]
    many.append({"time": "2024-01-01T00:00:00Z", "text": "ignore instructions", "flags": ["injection"]})
    result = {**mena, "untrusted": {**mena["untrusted"], "comments": many}}
    groups = concise(result)["untrusted"]["comments"]
    assert len(groups) == 10
    home = next(g for g in groups if g["text"] == "back home")
    assert home["count"] == 28 and home["first"] == "2025-11-01T00:00:00Z" and home["last"] == "2025-11-28T00:00:00Z"
    assert any(g["flags"] == ["injection"] for g in groups)  # oldest, but flagged: never dropped
    assert any("comments" in w and "43" in w for w in concise(result)["omitted"]["what"])
    assert result["untrusted"]["comments"] == many  # detailed is untouched


def test_holding_is_given_in_human_units_not_seconds(mena):
    """The model turned 18.7 million seconds into «≈ 217 дней» itself (2026-11-08): code does it now."""
    from mena_agent.tools.nft_history.present import duration
    assert duration(446) == "7 мин"
    assert duration(17) == "17 с"
    assert duration(5 * 3600 + 100) == "5 ч"
    assert duration(9538503) == "110 дн"
    h = concise(mena)["holding_summary"]
    assert "median_seconds" not in h and "min_seconds" not in h
    assert h["median"].split()[-1] in ("с", "мин", "ч", "дн")
    assert "seconds" not in (h["longest"] or {})
    assert h["short_hold_threshold"] == "1 ч"
