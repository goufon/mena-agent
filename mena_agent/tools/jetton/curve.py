"""Launchpad bonding curves (spec 06, § 2.6): which launchpad made the jetton, and the curve's state.

A jetton belongs to a launchpad only if its master was deployed by one of the launchpad's
factories AND runs one of its codes. Description links are untrusted: a link to the
launchpad's host without the factory and code is a fake (live example 2026-11-19).
The curve's state is read, never computed: no price formula (owner: facts only).
"""

from __future__ import annotations

from fractions import Fraction
from urllib.parse import urlparse

from mena_agent.chain.toncenter import raw
from mena_agent.chain.units import GRAM_DECIMALS, fmt
from mena_agent.registry import Registry

# topblast get_bonding_curve_data, 10 numbers; meanings checked 2026-11-19 on a traded curve
# (sold 146.47 M, collected 162.58 GRAM, contract balance 183.71 GRAM) and two fresh ones (0 and 0).
TOPBLAST10 = ("status", "total_supply", "sold", "sale_alloc", "dex_alloc", "cap_gram", "init_gram",
              "collected_gram", "virtual_jetton", "virtual_gram")


def _hosts(master: dict) -> set[str]:
    values = [master.get("image"), *[v for v in (master.get("content") or {}).values() if isinstance(v, str)]]
    return {urlparse(v).hostname for v in values if v and "://" in v} - {None}


def launchpad_of(master: dict, deployer: str | None, registry: Registry) -> dict | None:
    """{"name", "confirmed", "fake": bool, "why"} or None when nothing points to a launchpad."""
    by_code = registry.launchpad_by_code(master.get("code_hash"))
    if by_code:
        if raw(deployer) is None:  # the creator was not received: no verdict either way (review 2026-11-20)
            return {"name": by_code.name, "confirmed": by_code.confirmed, "fake": None,
                    "why": "код лаунчпада; создатель не получен, фабрика не проверена"}
        genuine = raw(deployer) in by_code.factories
        return {"name": by_code.name, "confirmed": by_code.confirmed, "fake": not genuine,
                "why": "фабрика и код лаунчпада" if genuine else "код лаунчпада, но создан не его фабрикой"}
    hosts = _hosts(master)
    for lp in registry.launchpads:
        if lp.confirmed and hosts & set(lp.content_hosts):  # an unconfirmed launchpad accuses nobody
            return {"name": lp.name, "confirmed": lp.confirmed, "fake": True,
                    "why": "описание ссылается на сайт лаунчпада, но код и создатель не его"}
    return None


def parse_curve(layout: str | None, response: dict) -> dict | None:
    """The get-method answer read by the launchpad's layout; None if unknown layout or a failed call."""
    if layout != "topblast10" or response.get("exit_code") != 0:
        return None
    stack = response.get("stack") or []
    if len(stack) != len(TOPBLAST10):
        return None
    try:
        values = dict(zip(TOPBLAST10, (int(item["value"], 16) for item in stack)))
    except (KeyError, TypeError, ValueError):
        return None
    # the DEX share is sent to an exchange when the sale part is sold out
    return {**values, "on_dex": values["sold"] >= values["sale_alloc"] > 0}


def facts(state: dict, decimals: int) -> dict:
    """Two separate numbers, never one "progress" (which of the two is right is unknown, spec § 2.6)."""
    return {"sold": fmt(Fraction(state["sold"], 10**decimals)),
            "sale_alloc": fmt(Fraction(state["sale_alloc"], 10**decimals)),
            "collected_gram": fmt(Fraction(state["collected_gram"], 10**GRAM_DECIMALS)),
            "cap_gram": fmt(Fraction(state["cap_gram"], 10**GRAM_DECIMALS)),
            "on_dex": state["on_dex"]}
