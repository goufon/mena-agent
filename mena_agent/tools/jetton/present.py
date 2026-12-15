"""What the model gets: concise (default) drops long lists; detailed keeps everything."""

from __future__ import annotations

from mena_agent.markets.stonfi import RISK_TAGS

SHOWN_TAGS = RISK_TAGS + ("asset:popular",)
TOP_HOLDERS = 10


def concise(result: dict) -> dict:
    out = dict(result)
    out["holders"] = {**result["holders"], "top": result["holders"]["top"][:TOP_HOLDERS]}
    stonfi = result["labels"]["stonfi"]
    out["labels"] = {**result["labels"], "stonfi": {**stonfi, "tags": [t for t in stonfi["tags"] if t in SHOWN_TAGS]}}
    return out
