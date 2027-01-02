"""Deterministic Shadow Mode watcher for open TON positions & Telegram Gift market anomalies.

Strictly read-only against the TON blockchain (only local SQLite journal + monitor cache writes).
Uses batched `/accountStates` and `/nft/items` calls so checking 25+ open positions costs 2-3 HTTP
requests and zero LLM tokens. Only wakes an LLM when actionable events fire (opt-in).
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Callable

from mena_agent.chain import auction_data, fragment_data, sale_data, toncenter as tc
from mena_agent.chain.bundle_fetch import batched, raw_upper
from mena_agent.chain.units import GRAM, GRAM_DECIMALS, fmt, iso_time, valid_unix_ts
from mena_agent.journal import PaperJournal
from mena_agent.monitor.notify import fragment_slug
from mena_agent.monitor.runtime import atomic_write_json
from mena_agent.registry import Registry, load as load_registry
from mena_agent.ton.address import AddressError, to_friendly
from mena_agent.ton.toncenter import ToncenterClient, ToncenterError
from mena_agent.tools.gifts.patterns import RARE_PREMIUM_BACKDROPS, valuation_patterns
from mena_agent.tools.gifts.store import GiftStore
from mena_agent.tools.nft_history import get_nft_history
from mena_agent.tools.offer.fetch import (
    TRAIT_SALES_CACHE_TTL_S,
    _collection_instant_sell_floor,
    _trait_sales_30d,
)

_CACHE_DIR = Path(__file__).resolve().parents[2] / ".cache"
DEFAULT_STATE_PATH = _CACHE_DIR / "monitor_state.json"
DEFAULT_EVENTS_PATH = _CACHE_DIR / "monitor_events.jsonl"
_UNIT = 10**GRAM_DECIMALS
_AUCTION_END_GRACE_S = 90  # clock-skew / anti-snipe landing grace before declaring auction ended by wall-clock
_SYNTHETIC_INSTANT_MIN_TTL_S = 900  # 15m minimum remaining lifetime on an Instant Sell bid to count as executable exit
_SYNTHETIC_FLOOR_MAX_AGE_S = 24 * 3600.0  # local listing index must be <= 24h old for floor-based synthetic exits
_SYNTHETIC_TRAIT_MIN_PEERS = 2  # at least 2 independent fixed-sale competitors for model/rare backdrop (excluding our NFT)
_SYNTHETIC_PATTERN_MIN_PEERS = 3  # at least 3 fixed-sale peers for structural pattern (matches offer/fetch.py)
_SYNTHETIC_TRAIT_MIN_SALES_30D = 3  # strictly >= 3 confirmed 30d sales (excludes 0/1 and 2-sample outlier spread)


@dataclass(frozen=True)
class MonitorConfig:
    ending_soon_minutes: int = 30
    auto_settle: bool = False
    scan_market: bool = False
    refresh_stale: bool = True
    refresh_ttl_s: float = 600.0
    refresh_budget_s: float = 45.0
    max_price_gram: float = 45.0
    max_auction_hours: float = 72.0
    min_sale_score: float = 40.0
    min_auction_score: float = 25.0
    snipe_limit: int = 5
    alert_cooldown_s: float = 6 * 3600.0
    max_listing_age_days: int = 14
    price_drop_recheck_pct: float = 10.0
    price_drop_fresh_days: int = 3
    require_realistic_sales: bool = True
    verify_live_snipes: bool = True
    verify_live_auctions: bool = True
    conservative_auction_fill: bool = True
    check_synthetic_exits: bool = True
    stale_snipe_cooldown_s: float = 7 * 86400.0
    portfolio_floor_drop_pct: float = 10.0
    market_floor_drop_pct: float = 18.0
    floor_alert_cooldown_s: float = 6 * 3600.0
    collection_bid_kill_margin_pct: float = 8.0


@dataclass
class MonitorEvent:
    kind: str
    severity: str  # "info" | "action" | "critical"
    message: str
    decision_id: int | None = None
    nft: str | None = None
    collection: str | None = None
    data: dict = field(default_factory=dict)

    def to_dict(self, *, ts_iso: str) -> dict:
        out: dict = {
            "ts": ts_iso,
            "kind": self.kind,
            "severity": self.severity,
            "message": self.message,
        }
        if self.decision_id is not None:
            out["decision_id"] = self.decision_id
        if self.nft:
            out["nft"] = self.nft
        if self.collection:
            out["collection"] = self.collection
        if self.data:
            out["data"] = self.data
        return out


def _gram(nano: int | None) -> str:
    if nano is None:
        return "—"
    return fmt(Fraction(int(nano), _UNIT))


def _friendly(raw: str | None, *, bounceable: bool = True) -> str:
    if not raw:
        return "—"
    try:
        return to_friendly(raw, bounceable=bounceable)
    except AddressError:
        return raw


def _load_state(path: Path | None) -> dict:
    empty = {
        "p2p_owners": {},
        "alerted_snipes": {},
        "stale_snipes": {},
        "recent_price_drops": {},
        "buy_seen_complete": {},
        "floor_baseline": {},
        "floor_alerted": {},
        "watch_alerted": {},
        "ending_soon_alerted": {},
        "timestop_alerted": {},
        "synthetic_exit_alerted": {},
        "synthetic_instant_checked": {},
        "synthetic_trait_checked": {},
    }
    if path is None or not path.exists():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for k, v in empty.items():
                data.setdefault(k, dict(v))
            return data
    except (OSError, ValueError):
        pass
    return empty


def _save_state(path: Path | None, state: dict) -> None:
    if path is None:
        return
    atomic_write_json(path, state)


def append_events(events: list[MonitorEvent], *, ts_iso: str, path: Path = DEFAULT_EVENTS_PATH) -> None:
    if not events:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev.to_dict(ts_iso=ts_iso), ensure_ascii=False) + "\n")


def _extract_last_gram_sale(history: dict | None) -> tuple[int | None, str | None, str | None]:
    """Return (price_nano, time_iso, marketplace) of the most recent exact GRAM sale from ton_nft_history."""
    if not isinstance(history, dict):
        return None, None, None
    sales = history.get("sales") or []
    for s in reversed(sales):
        if s.get("kind", "sale") != "sale":
            continue
        pay = s.get("payment") or []
        if not pay or any(p.get("currency") != GRAM for p in pay):
            continue
        exact_parts = [p for p in pay if p.get("currency") == GRAM and p.get("exact") is True]
        if not exact_parts:
            continue
        total = 0
        ok = True
        for p in exact_parts:
            if p.get("minimal_units") is not None:
                total += int(p["minimal_units"])
            elif p.get("value") is not None:
                total += int(round(Fraction(str(p["value"])) * _UNIT))
            else:
                ok = False
                break
        if ok and total > 0:
            return total, s.get("time"), s.get("marketplace")
    return None, None, None


def _compute_min_next_bid_nano(
    *,
    last_bid_nano: int,
    min_bid_nano: int,
    max_bid_nano: int,
    min_step: int,
    min_step_is_percent: bool,
    is_fragment: bool,
) -> int:
    """Compute the true live minimum next bid in nanoGRAM for Fragment and Getgems auctions (C4)."""
    if is_fragment:
        if min_bid_nano > 0 and (last_bid_nano <= 0 or min_bid_nano > last_bid_nano):
            return min_bid_nano
        if last_bid_nano > 0:
            pct = max(1, int(min_step or 5))
            nxt = last_bid_nano + max(1, (last_bid_nano * pct + 99) // 100)
            if max_bid_nano > 0 and nxt > max_bid_nano:
                return max_bid_nano
            return max(min_bid_nano, nxt)
        return max(0, min_bid_nano)

    # Getgems NftAuction: `min_bid_nano` in constant_cell is static and never updates after bids!
    if last_bid_nano <= 0:
        return max(0, min_bid_nano)
    if min_step_is_percent:
        pct = max(1, int(min_step or 5))
        step = max(1, (last_bid_nano * pct + 99) // 100)
    else:
        step = max(1, int(min_step or 0))
    nxt = last_bid_nano + step
    if max_bid_nano > 0 and nxt > max_bid_nano:
        nxt = max_bid_nano
    return max(min_bid_nano, nxt)


def _conservative_win_nano(market_close_nano: int, auc: dict, *, conservative: bool) -> int:
    """Simulate realistic clearing price in Shadow Mode by adding one auction bid step (§3.2).

    Our paper bid was not on-chain, so winning against the historical top bidder would have
    required outbidding them by at least one step (capped by auction `max_bid` if set).
    """
    if not conservative or market_close_nano <= 0:
        return market_close_nano
    if auc.get("min_step_is_percent", True):
        pct = int(auc.get("min_step") or 5)
        if pct <= 0:
            pct = 5
        step = max(1, (market_close_nano * pct + 99) // 100)
    else:
        step = int(auc.get("min_step") or 0)
        if step <= 0:
            step = max(1, (market_close_nano * 5 + 99) // 100)
    fill = market_close_nano + step
    max_b = int(auc.get("max_bid_nano") or 0)
    if max_b > 0 and fill > max_b:
        fill = max_b
    return fill


def _decode_auction_state(
    state: dict | None,
    registry: Registry,
) -> dict | None:
    """Decode Fragment teleitem or standard auction state from a single /accountStates entry."""
    if not state or not state.get("data_boc"):
        return None
    cc = registry.contract_codes.get(state.get("code_hash"))
    if cc is None:
        return None
    if cc.type == "telemint" and cc.version in fragment_data.VERSIONS:
        td = fragment_data.details(state["data_boc"])
        if td is None:
            return None
        end_t = int(td.end_time or 0)
        step_pct = int(td.min_bid_step_percent or 5)
        min_next = _compute_min_next_bid_nano(
            last_bid_nano=int(td.last_bid_nano or 0),
            min_bid_nano=int(td.min_bid_nano or td.initial_min_bid_nano or 0),
            max_bid_nano=int(td.max_bid_nano or 0),
            min_step=step_pct,
            min_step_is_percent=True,
            is_fragment=True,
        )
        confirmed_frag = fragment_data.is_confirmed_fragment(td, registry)
        extreme_fees = bool(td.royalty_percent is not None and td.royalty_percent >= 50)
        return {
            "kind": "fragment",
            "active": bool(td.has_auction),
            "ended": not td.has_auction,
            "canceled": False,
            "is_buy_now": bool(td.is_buy_now),
            "last_bid_nano": int(td.last_bid_nano or 0),
            "min_bid_nano": int(td.min_bid_nano or 0),
            "min_next_nano": min_next,
            "max_bid_nano": int(td.max_bid_nano or 0),
            "min_step": step_pct,
            "min_step_is_percent": True,
            "end_time": end_t,
            "has_valid_end_time": valid_unix_ts(end_t) is not None,
            "anti_snipe_sec": int(td.min_extend_time or 0),
            "last_bidder": td.last_bidder,
            "marketplace": "Fragment" if confirmed_frag else None,
            "trusted_marketplace": confirmed_frag,
            "extreme_fees": extreme_fees,
            "invalid_wc": any(
                sale_data.invalid_workchain(a) is not None
                for a in (td.beneficiary, td.royalty_address, td.owner)
            ),
        }
    if cc.type == "auction" and cc.version in auction_data.VERSIONS:
        ad = auction_data.details(state["data_boc"], cc.version)
        if ad is None or ad.is_jetton_mode or ad.is_broken_state:
            return None
        end_t = int(ad.end_time or 0)
        min_next = _compute_min_next_bid_nano(
            last_bid_nano=int(ad.last_bid_nano or 0),
            min_bid_nano=int(ad.min_bid_nano or 0),
            max_bid_nano=int(ad.max_bid_nano or 0),
            min_step=int(ad.min_step or 0),
            min_step_is_percent=bool(ad.min_step_is_percent),
            is_fragment=False,
        )
        # Never infer marketplace from open-source code hash alone (ADR-0009);
        # also require `ad.marketplace` (the contract admin) itself to be a confirmed factory/fee wallet!
        mp = _detect_sale_marketplace(registry, ad.fee_wallet, ad.marketplace)
        self_deployed = bool(ad.marketplace and ad.owner and ad.marketplace == ad.owner)
        fac = registry.factories.get(ad.marketplace) if ad.marketplace else None
        mp_fw = registry.fee_wallets.get(ad.marketplace) if ad.marketplace else None
        admin_trusted = bool((fac and fac.confirmed) or (mp_fw and mp_fw.confirmed))
        trusted_mp = bool(mp and admin_trusted and not self_deployed)
        extreme_fees = bool(
            (ad.fee_percent is not None and ad.fee_percent >= 50)
            or (ad.royalty_percent is not None and ad.royalty_percent >= 50)
        )
        return {
            "kind": "auction",
            "active": bool(ad.activated and not ad.ended and not ad.canceled),
            "ended": bool(ad.ended),
            "canceled": bool(ad.canceled),
            "is_buy_now": False,
            "last_bid_nano": int(ad.last_bid_nano or 0),
            "min_bid_nano": int(ad.min_bid_nano or 0),
            "min_next_nano": min_next,
            "max_bid_nano": int(ad.max_bid_nano or 0),
            "min_step": int(ad.min_step or 0),
            "min_step_is_percent": bool(ad.min_step_is_percent),
            "end_time": end_t,
            "has_valid_end_time": valid_unix_ts(end_t) is not None,
            "anti_snipe_sec": int(ad.step_time or 0),
            "last_bidder": ad.last_bidder,
            "marketplace": mp,
            "trusted_marketplace": trusted_mp,
            "extreme_fees": extreme_fees,
            "nft": ad.nft,
            "invalid_wc": any(
                sale_data.invalid_workchain(a) is not None
                for a in (ad.owner, ad.nft, ad.fee_wallet, ad.royalty_address, ad.marketplace)
            ),
        }
    return None


def _fetch_account_states(client: ToncenterClient, addrs: list[str], errors: list[str]) -> dict[str, dict]:
    uniq = list(dict.fromkeys(a for a in addrs if a))
    if not uniq:
        return {}
    b: dict = {"errors": []}
    states_upper, _ = batched(
        client, "/accountStates", "accounts", [raw_upper(a) for a in uniq], b,
        extra=[("include_boc", "true")],
    )
    errors += [f"accountStates: {e}" for e in b["errors"]]
    out: dict[str, dict] = {}
    for k, v in states_upper.items():
        rk = tc.raw(k)
        if rk:
            out[rk] = v
    return out


def _fetch_nft_items(client: ToncenterClient, addrs: list[str], errors: list[str]) -> dict[str, dict]:
    uniq = list(dict.fromkeys(a for a in addrs if a))
    if not uniq:
        return {}
    out: dict[str, dict] = {}
    for start in range(0, len(uniq), 50):
        chunk = uniq[start:start + 50]
        try:
            ans = client.get("/nft/items", [("address", raw_upper(a)) for a in chunk] + [("limit", len(chunk))])
        except ToncenterError as exc:
            errors.append(f"nft/items: {exc}")
            continue
        for item in ans.get("nft_items") or []:
            a = tc.raw(item.get("address"))
            if a:
                out[a] = {
                    "owner": tc.raw(item.get("real_owner")) or tc.raw(item.get("owner_address")),
                    "raw_owner": tc.raw(item.get("owner_address")),
                    "on_sale": bool(item.get("on_sale") or item.get("sale_contract_address")),
                    "sale_contract": tc.raw(item.get("sale_contract_address")),
                }
    return out


def _fetch_contract_created_ts(client: ToncenterClient, contract: str, errors: list[str]) -> int | None:
    """Earliest transaction unix timestamp for contracts that do not store `created_at` in data BoC (e.g. gift_v1)."""
    try:
        ans = client.get("/transactions", [("account", raw_upper(contract)), ("sort", "asc"), ("limit", 1)])
    except ToncenterError as exc:
        errors.append(f"transactions(age): {exc}")
        return None
    txs = ans.get("transactions") or []
    if txs and txs[0].get("now") is not None:
        return int(txs[0]["now"])
    return None


def _detect_sale_marketplace(registry: Registry, fee_wallet: str | None, factory: str | None) -> str | None:
    fw = registry.fee_wallets.get(fee_wallet) if fee_wallet else None
    if fw and fw.confirmed:
        return fw.marketplace
    fac = registry.factories.get(factory) if factory else None
    if fac and fac.confirmed:
        return fac.marketplace
    return None


def _cooldown_ts_and_price(entry: object) -> tuple[float, int | None]:
    if isinstance(entry, dict):
        ts_val = float(entry.get("ts") or 0.0)
        p = entry.get("price_nano")
        return ts_val, (int(p) if p is not None else None)
    try:
        return float(entry), None
    except (TypeError, ValueError):
        return 0.0, None


def _price_dropped_enough(cur_price_nano: int, prev_price_nano: int, *, drop_pct: float) -> bool:
    if prev_price_nano <= 0 or cur_price_nano <= 0 or cur_price_nano >= prev_price_nano:
        return False
    try:
        pct = float(drop_pct)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(pct) or pct <= 0.0 or pct >= 100.0:
        return False
    return Fraction(prev_price_nano - cur_price_nano, prev_price_nano) * 100 >= Fraction(str(pct))


def _is_cooled_down(cache: dict, key: str, cur_price_nano: int, *, ts: int, cooldown_s: float, drop_pct: float = 10.0) -> bool:
    """Return True if `key` is still inside cooldown AND its price has NOT dropped by >= `drop_pct`."""
    raw = cache.get(key)
    if raw is None:
        return False
    saved_ts, saved_price = _cooldown_ts_and_price(raw)
    if (ts - saved_ts) >= cooldown_s:
        del cache[key]
        return False
    if saved_price is not None and _price_dropped_enough(cur_price_nano, saved_price, drop_pct=drop_pct):
        del cache[key]
        return False
    return True


def _record_price_drop(
    recent_drops: dict,
    nft_addr: str,
    *,
    contract: str | None,
    old_nano: int,
    new_nano: int,
    ts: int,
    drop_pct: float = 10.0,
) -> bool:
    """Record a verified >= `drop_pct` price drop with anti-yo-yo `lowest_nano` protection.

    Prevents sellers from resetting the stale-listing age window by raising and re-lowering price:
    on the same contract, the freshness timestamp `ts` only advances when `new_nano` undercuts the
    prior 7-day `lowest_nano` by at least `drop_pct`.
    """
    if not nft_addr or not _price_dropped_enough(new_nano, old_nano, drop_pct=drop_pct):
        return False
    prev = recent_drops.get(nft_addr)
    if isinstance(prev, dict) and prev.get("contract") == contract:
        try:
            prev_low = int(prev.get("lowest_nano") or prev.get("new_nano") or 0)
        except (TypeError, ValueError):
            prev_low = 0
        if prev_low > 0:
            if _price_dropped_enough(new_nano, prev_low, drop_pct=drop_pct):
                recent_drops[nft_addr] = {
                    "ts": ts,
                    "seen_ts": ts,
                    "contract": contract,
                    "old_nano": max(old_nano, prev_low),
                    "new_nano": new_nano,
                    "lowest_nano": new_nano,
                }
                return True
            # Price bounced or dropped < drop_pct below lowest_nano: tighten lowest_nano without extending freshness!
            prev["seen_ts"] = ts
            if new_nano < prev_low:
                prev["lowest_nano"] = new_nano
            return False
    recent_drops[nft_addr] = {
        "ts": ts,
        "seen_ts": ts,
        "contract": contract,
        "old_nano": old_nano,
        "new_nano": new_nano,
        "lowest_nano": new_nano,
    }
    return True


def _has_fresh_price_drop(
    recent_drops: dict | None,
    nft_addr: str,
    *,
    contract: str | None,
    live_price_nano: int,
    ts: int,
    fresh_days: int,
) -> dict | None:
    """Return the active drop record if `nft_addr` had a >=10% price drop within `fresh_days` on this contract
    and its live on-chain price is still at or within +5% of the dropped price."""
    if not recent_drops or fresh_days <= 0:
        return None
    drop = recent_drops.get(nft_addr)
    if not isinstance(drop, dict):
        return None
    try:
        drop_ts = float(drop.get("ts") or 0.0)
        drop_new = int(drop.get("new_nano") or 0)
    except (TypeError, ValueError):
        return None
    if drop_ts <= 0 or drop_new <= 0 or (ts - drop_ts) > fresh_days * 86400:
        return None
    if drop.get("contract") != contract:
        return None
    if live_price_nano <= 0 or live_price_nano > drop_new * 105 // 100:
        return None
    return drop


def _verify_live_sale_candidates(
    client: ToncenterClient,
    candidates: list[dict],
    registry: Registry,
    *,
    ts: int,
    max_age_days: int,
    stale_snipes: dict,
    errors: list[str],
    recent_price_drops: dict | None = None,
    price_drop_fresh_days: int = 3,
) -> list[tuple[dict, int | None, str | None]]:
    """Batch-verify fixed-sale snipe candidates live on-chain before alerting Telegram.

    Drops already-completed sales, listings whose price jumped >5%, and dead/stale listings
    older than `max_age_days` (recording rejected stale NFTs with price so price drops re-trigger).
    Old contracts that just received a verified >=10% price drop within `price_drop_fresh_days`
    bypass the static `created_at > max_age_days` rejection while their live price stays dropped.
    Also resolves the confirmed marketplace (Fragment / Getgems / Marketapp) with zero extra HTTP calls.
    """
    if not candidates:
        return []
    addrs_to_fetch: list[str] = []
    for c in candidates:
        if c.get("contract"):
            addrs_to_fetch.append(c["contract"])
        if c.get("nft") and c.get("nft") != c.get("contract"):
            addrs_to_fetch.append(c["nft"])
    states = _fetch_account_states(client, list(dict.fromkeys(addrs_to_fetch)), errors) if addrs_to_fetch else {}
    gift_v1_lookups = 0
    verified_ranked: list[tuple[int, dict, int | None, str | None]] = []
    need_escrow_items: list[tuple[int, dict, str, str, str | None, int | None, str, int]] = []

    def _with_live_price(cand: dict, live_price_nano: int) -> dict | None:
        cached_nano = int(cand["price_nano"])
        if live_price_nano == cached_nano:
            return cand
        updated_cand = {**cand, "price_nano": live_price_nano}
        drv = cand.get("driver")
        if isinstance(drv, dict) and drv.get("next_lowest_nano"):
            nxt_nano = int(drv["next_lowest_nano"])
            if live_price_nano >= nxt_nano:
                return None
            new_disc = round(float(Fraction(nxt_nano - live_price_nano, nxt_nano) * 100), 1)
            updated_cand["driver"] = {**drv, "discount_vs_next_pct": new_disc}
        return updated_cand

    def _check_age_and_record(
        cand: dict, nft_addr: str, caddr: str, cc_ver: str, created_ts: int | None, live_price_nano: int,
    ) -> tuple[bool, int | None]:
        nonlocal gift_v1_lookups
        if created_ts is None and cc_ver == "gift_v1" and caddr and gift_v1_lookups < 5:
            gift_v1_lookups += 1
            created_ts = _fetch_contract_created_ts(client, caddr, errors)
        age_days: int | None = None
        if created_ts is not None and created_ts > 0 and ts >= created_ts:
            age_days = max(0, int((ts - created_ts) // 86400))
            if max_age_days >= 0 and age_days > max_age_days:
                if _has_fresh_price_drop(
                    recent_price_drops, nft_addr,
                    contract=caddr, live_price_nano=live_price_nano,
                    ts=ts, fresh_days=price_drop_fresh_days,
                ):
                    return True, age_days
                stale_snipes[nft_addr] = {"ts": ts, "price_nano": max(int(cand["price_nano"]), live_price_nano)}
                return False, age_days
        return True, age_days

    for idx, cand in enumerate(candidates):
        caddr = cand.get("contract")
        if not caddr:
            # Fragment Buy-Now (`sale_contract=None`): verify live Teleitem state on-chain!
            nft_st = states.get(cand.get("nft") or "")
            if not nft_st or not nft_st.get("data_boc"):
                continue
            nft_cc = registry.contract_codes.get(nft_st.get("code_hash")) if nft_st.get("code_hash") else None
            if nft_cc is None or nft_cc.type != "telemint":
                continue
            td_bn = fragment_data.details(nft_st["data_boc"])
            if td_bn is None or not td_bn.has_auction or not td_bn.is_buy_now:
                continue
            if not fragment_data.is_confirmed_fragment(td_bn, registry):
                continue
            if any(sale_data.invalid_workchain(a) is not None for a in (td_bn.beneficiary, td_bn.royalty_address, td_bn.owner)):
                continue
            bn_end_ts = valid_unix_ts(td_bn.end_time)
            if bn_end_ts and ts > bn_end_ts:
                continue
            if td_bn.max_bid_nano <= 0 or td_bn.max_bid_nano > int(cand["price_nano"]) * 105 // 100:
                continue
            upd = _with_live_price(cand, int(td_bn.max_bid_nano))
            if upd is not None:
                verified_ranked.append((idx, upd, None, "Fragment"))
            continue
        st = states.get(caddr)
        # Fail closed (H7): never emit an alert if live contract state is missing or unparseable!
        if not st or not st.get("data_boc"):
            continue
        cc = registry.contract_codes.get(st.get("code_hash"))
        if not cc:
            continue
        if cc.type == "telemint" and cc.version in fragment_data.VERSIONS:
            td_bn = fragment_data.details(st["data_boc"])
            if td_bn is None or not td_bn.has_auction or not td_bn.is_buy_now:
                continue
            if not fragment_data.is_confirmed_fragment(td_bn, registry):
                continue
            if any(sale_data.invalid_workchain(a) is not None for a in (td_bn.beneficiary, td_bn.royalty_address, td_bn.owner)):
                continue
            bn_end_ts = valid_unix_ts(td_bn.end_time)
            if bn_end_ts and ts > bn_end_ts:
                continue
            if td_bn.max_bid_nano <= 0 or td_bn.max_bid_nano > int(cand["price_nano"]) * 105 // 100:
                continue
            upd = _with_live_price(cand, int(td_bn.max_bid_nano))
            if upd is not None:
                verified_ranked.append((idx, upd, None, "Fragment"))
            continue
        if cc.type != "fixprice_sale" or cc.version not in sale_data.VERSIONS:
            continue
        sd = sale_data.details(st["data_boc"], cc.version)
        if sd is None or sd.complete:
            continue
        nft_addr = cand.get("nft")
        if not nft_addr or (sd.nft and sd.nft != nft_addr) or nft_addr == caddr:
            continue
        if any(
            sale_data.invalid_workchain(a) is not None
            for a in (sd.owner, sd.nft, sd.fee_wallet, sd.royalty_address, sd.marketplace)
        ):
            continue
        # Drop Teleitem auction-lock (exit=214), phantom escrow (exit=216) & self-deployed marketplace honeypots!
        if sale_data.is_untrusted_marketplace(sd, cc.version, registry) is not None:
            continue
        if sd.nano <= 0 or sd.nano > int(cand["price_nano"]) * 105 // 100:
            continue
        escrow_verified = False
        nft_st = states.get(nft_addr) or {}
        nft_cc = registry.contract_codes.get(nft_st.get("code_hash")) if nft_st.get("code_hash") else None
        if nft_cc is not None and nft_cc.type == "telemint":
            # Fail closed on missing/unreadable Teleitem data_boc so exit=214 can never be bypassed via /nft/items
            td_nft = fragment_data.details(nft_st.get("data_boc"))
            if td_nft is None or td_nft.has_auction or td_nft.owner != caddr:
                continue
            escrow_verified = True
        mp = _detect_sale_marketplace(registry, sd.fee_wallet, sd.marketplace)
        live_nano = int(sd.nano)
        upd_cand = _with_live_price(cand, live_nano)
        if upd_cand is None:
            continue
        if escrow_verified:
            ok_age, age_days = _check_age_and_record(cand, nft_addr, caddr, cc.version, sd.created_at, live_nano)
            if ok_age:
                verified_ranked.append((idx, upd_cand, age_days, mp))
        else:
            # Defer gift_v1 RPC & stale_snipes recording until after raw_owner == caddr is proven
            need_escrow_items.append((idx, cand, nft_addr, caddr, mp, sd.created_at, cc.version, live_nano))

    if need_escrow_items:
        snaps = _fetch_nft_items(client, [x[2] for x in need_escrow_items], errors)
        for idx, cand, nft_addr, caddr, mp, created_ts, cc_ver, live_nano in need_escrow_items:
            sn = snaps.get(nft_addr)
            if sn is None or sn.get("raw_owner") != caddr:
                continue
            upd_cand = _with_live_price(cand, live_nano)
            if upd_cand is None:
                continue
            ok_age, age_days = _check_age_and_record(cand, nft_addr, caddr, cc_ver, created_ts, live_nano)
            if ok_age:
                verified_ranked.append((idx, upd_cand, age_days, mp))
    verified_ranked.sort(key=lambda x: x[0])
    return [(cand, age_days, mp) for _, cand, age_days, mp in verified_ranked]


def _verify_live_auction_candidates(
    client: ToncenterClient,
    candidates: list[dict],
    registry: Registry,
    *,
    ts: int,
    errors: list[str],
    max_price_nano: int | None = None,
) -> list[tuple[dict, int | None, str | None]]:
    """Fail-closed live on-chain verification for auction snipe candidates (H7 / C4 / ADR-0009).

    Drops ended, canceled, buy-now, untrusted-marketplace, extreme-fee, Teleitem-locked (exit=214),
    phantom-escrow (exit=216), broken, invalid-workchain, mismatched-NFT, or >5% bid-up auctions,
    and propagates the true live minimum next bid (`min_next_nano`) into verified candidates.
    """
    if not candidates:
        return []
    addrs: list[str] = []
    for c in candidates:
        if c.get("contract"):
            addrs.append(c["contract"])
        if c.get("nft") and c.get("nft") != c.get("contract"):
            addrs.append(c["nft"])
    states = _fetch_account_states(client, list(dict.fromkeys(addrs)), errors) if addrs else {}
    verified_ranked: list[tuple[int, dict, str | None]] = []
    need_escrow_items: list[tuple[int, dict, str | None, str, str]] = []
    for idx, cand in enumerate(candidates):
        caddr = cand.get("contract") or cand.get("nft")
        if not caddr:
            continue
        auc = _decode_auction_state(states.get(caddr), registry)
        if auc is None or not auc["active"] or auc["ended"] or auc["canceled"] or auc["is_buy_now"]:
            continue
        if auc.get("invalid_wc") or auc.get("extreme_fees") or not auc.get("trusted_marketplace"):
            continue
        if auc.get("nft") and cand.get("nft") and auc["nft"] != cand["nft"]:
            continue
        # Reject external auctions wrapping a Teleitem with hidden Fragment auction (exit=214)
        # OR without the NFT physically held in the auction contract (exit=216)
        escrow_verified = True
        ext_nft = cand.get("nft")
        if auc["kind"] == "auction":
            if not ext_nft or ext_nft == caddr:
                continue  # reject missing or self-referencing external auction NFT
            escrow_verified = False
            nft_st = states.get(ext_nft) or {}
            nft_cc = registry.contract_codes.get(nft_st.get("code_hash")) if nft_st.get("code_hash") else None
            if nft_cc is not None and nft_cc.type == "telemint":
                # Fail closed on missing/unreadable Teleitem data_boc so exit=214 can never be bypassed
                td_nft = fragment_data.details(nft_st.get("data_boc"))
                if td_nft is None or td_nft.has_auction or td_nft.owner != caddr:
                    continue
                escrow_verified = True
        if auc["has_valid_end_time"] and ts > auc["end_time"]:
            continue
        live_min = int(auc["min_next_nano"] or 0)
        if live_min <= 0:
            continue
        if max_price_nano is not None and live_min > max_price_nano:
            continue
        # GiftStore stores last_bid_nano for active Getgems bids; compare apples-to-apples against cached snapshot
        cached_nano = int(cand["price_nano"])
        compare_nano = int(auc["last_bid_nano"]) if (auc["kind"] == "auction" and auc["last_bid_nano"] > 0) else live_min
        if compare_nano > cached_nano * 105 // 100:
            continue
        updated_cand = cand
        if live_min != cached_nano:
            updated_cand = {**cand, "price_nano": live_min}
            drv = cand.get("driver")
            if isinstance(drv, dict) and drv.get("next_lowest_nano"):
                nxt_nano = int(drv["next_lowest_nano"])
                if live_min >= nxt_nano:
                    continue
                new_disc = round(float(Fraction(nxt_nano - live_min, nxt_nano) * 100), 1)
                updated_cand["driver"] = {**drv, "discount_vs_next_pct": new_disc}
        if escrow_verified:
            verified_ranked.append((idx, updated_cand, auc.get("marketplace")))
        else:
            need_escrow_items.append((idx, updated_cand, auc.get("marketplace"), ext_nft, caddr))

    if need_escrow_items:
        snaps = _fetch_nft_items(client, [x[3] for x in need_escrow_items], errors)
        for idx, updated_cand, mp, ext_nft, caddr in need_escrow_items:
            sn = snaps.get(ext_nft)
            if sn is not None and sn.get("raw_owner") == caddr:
                verified_ranked.append((idx, updated_cand, mp))
    verified_ranked.sort(key=lambda x: x[0])
    return [(updated_cand, None, mp) for _, updated_cand, mp in verified_ranked]


def evaluate_synthetic_exits(
    open_buys: list[dict],
    store: GiftStore | None,
    registry: Registry,
    *,
    state: dict,
    ts: int,
    cooldown_s: float = 6 * 3600.0,
    client: ToncenterClient | None = None,
    instant_sell_fn: Callable | None = None,
    trait_sales_fn: Callable | None = None,
    instant_check_interval_s: float = 900.0,
    trait_check_interval_s: float = 3600.0,
    active_entry_listing_prices: dict[int, int] | None = None,
) -> list[MonitorEvent]:
    """Emit honest synthetic exit signals for open Shadow Mode `buy` positions (§3.1, PR #46).

    Supports three conservative, evidence-backed exit sources without fabricating PnL:
    1. `collection_floor`: liquid collection (`tier != low`, `priced_count >= 5`, index <= 24h old)
       where live collection fixed floor >= `target_exit` and our entry fixed listing is not sitting
       unsold below `target_exit` (5% + 0.25 gas fee).
    2. `trait_floor_confirmed`: liquid collection where an eligible pricing driver (`model`,
       `RARE_PREMIUM_BACKDROPS`, or narrow structural `valuation_patterns` excluding `iconic_number`
       and non-rare `monochrome`) has >= 2 fixed-sale peers (`>= 3` for patterns) excluding our NFT
       with 2nd-cheapest >= `target_exit`, our entry fixed listing is NOT still sitting unsold below
       `target_exit`, AND confirmed 30d on-chain sales show `sales_count >= 3`, `median >= target_exit`,
       AND at least one real post-entry clearing sale strictly AFTER acquisition (`sale_ts > acquired_ts`)
       at `price >= target_exit` (5% + 0.25 gas fee).
    3. `instant_sell_bid`: live funded collection-wide Instant Sell bid (`finish_at` >= 15m left
       or perpetual, open slots) whose exact net payout (`top_bid - fee - royalty - 0.35 gas`)
       is strictly profitable (`> entry_gram`) — triggered immediately for `auction_instant_arb`
       (even in low-liquidity collections), and for other strategies only when `instant_net >= target_net`.
    """
    if not open_buys:
        return []
    if store is None and client is None and instant_sell_fn is None:
        return []

    floors: dict[str, dict] = {}
    liq_by_addr: dict[str, dict] = {}
    if store is not None:
        floors = store.fixed_collection_floors() or {}
        liq_by_cid = store.collection_liquidity_map()
        cid_to_addr = dict(store._db.execute("SELECT id, address FROM collection").fetchall())
        liq_by_addr = {cid_to_addr[cid]: lq for cid, lq in liq_by_cid.items() if cid in cid_to_addr}

    def _prune_ts_map(bucket: dict, ttl_s: float) -> None:
        if ttl_s <= 0:
            bucket.clear()
            return
        for k in list(bucket):
            try:
                if (ts - float(bucket[k])) >= ttl_s:
                    del bucket[k]
            except (TypeError, ValueError):
                del bucket[k]

    alerted = state.setdefault("synthetic_exit_alerted", {})
    _prune_ts_map(alerted, cooldown_s)
    instant_checked = state.setdefault("synthetic_instant_checked", {})
    _prune_ts_map(instant_checked, instant_check_interval_s)
    trait_checked = state.setdefault("synthetic_trait_checked", {})
    _prune_ts_map(trait_checked, trait_check_interval_s)

    active_entry_map = active_entry_listing_prices or {}
    raw_instant_cache: dict = {}
    isf_by_coll: dict[str, dict | None] = {}
    raw_trait_cache: dict[tuple[str, str, str], dict | None] = {}
    trait_sales_by_key: dict[str, dict | None] = {}

    def _has_unsold_entry_below_target(did: int, nft_raw: str | None, target_nano: int) -> bool:
        live_p = active_entry_map.get(did)
        if live_p is not None and live_p < target_nano:
            return True
        if store is not None and nft_raw:
            idx_p = store.active_fixed_listing_nano(nft_raw)
            if idx_p is not None and idx_p < target_nano:
                return True
        return False

    def _try_instant_sell_exit(
        *,
        pos: dict,
        did: int,
        coll_addr: str,
        coll_eq: str,
        cname: str,
        slug: str | None,
        ev_nft: str | None,
        label_addr: str,
        num: int | None,
        strat: str,
        entry_nano: int,
        target_nano: int | None,
        priced_n: int,
        tier: str,
        lq: dict,
        require_target_net: bool,
    ) -> MonitorEvent | None:
        if instant_sell_fn is None and client is None:
            return None
        if require_target_net:
            if target_nano is None:
                return None
            if (
                coll_addr not in isf_by_coll
                and instant_check_interval_s > 0
                and coll_addr in instant_checked
            ):
                return None

        if coll_addr in isf_by_coll:
            isf = isf_by_coll[coll_addr]
        else:
            fn = instant_sell_fn or _collection_instant_sell_floor
            try:
                isf = fn(
                    client,
                    registry,
                    coll_addr,
                    now_ts=ts,
                    min_finish_ts=ts + _SYNTHETIC_INSTANT_MIN_TTL_S,
                    cache=raw_instant_cache,
                )
            except Exception:
                isf = None
            isf_by_coll[coll_addr] = isf
            if instant_check_interval_s > 0:
                instant_checked[coll_addr] = ts

        if not isinstance(isf, dict):
            return None
        fin = isf.get("finish_at")
        if fin is not None:
            try:
                fin_i = int(fin)
            except (TypeError, ValueError):
                return None
            if fin_i < ts + _SYNTHETIC_INSTANT_MIN_TTL_S:
                return None
        else:
            fin_i = None
        rem = isf.get("remaining_slots")
        if rem is not None:
            try:
                if int(rem) <= 0:
                    return None
            except (TypeError, ValueError):
                return None
        try:
            top_nano = int(isf.get("top_bid_nano") or 0)
            net_nano = int(isf.get("instant_net_nano") or 0)
        except (TypeError, ValueError):
            return None
        if top_nano <= 0 or net_nano <= 0 or net_nano > top_nano:
            return None
        if net_nano <= entry_nano:
            return None
        if require_target_net and target_nano is not None:
            target_fee_nano = (target_nano * 5) // 100 + 250_000_000
            target_net_nano = max(0, target_nano - target_fee_nano)
            if net_nano < target_net_nano:
                return None

        fee_nano = top_nano - net_nano
        pnl_nano = net_nano - entry_nano
        mp_is = isf.get("marketplace") or "Getgems"
        c_eq = _friendly(isf.get("contract")) if isf.get("contract") else None
        return MonitorEvent(
            "SYNTHETIC_EXIT_REACHED", "action",
            f"Мгновенный выход в Instant Sell #{did} ({cname}, {label_addr}): живой бид {mp_is} "
            f"{_gram(top_nano)} GRAM (нетто {_gram(net_nano)}, комиссия {_gram(fee_nano)}, "
            f"оценка PnL +{_gram(pnl_nano)} GRAM)",
            decision_id=did, nft=ev_nft, collection=cname,
            data={
                "collection_address": coll_eq,
                "entry_gram": _gram(entry_nano),
                "target_exit_gram": _gram(target_nano) if target_nano is not None else None,
                "exit_gram": _gram(top_nano),
                "est_fee_gram": _gram(fee_nano),
                "floor_gram": _gram(top_nano),
                "est_net_exit_gram": _gram(net_nano),
                "est_pnl_gram": _gram(pnl_nano),
                "instant_sell_contract": c_eq,
                "instant_sell_marketplace": mp_is,
                "instant_sell_finish_at": iso_time(fin_i) if fin_i is not None else None,
                "remaining_slots": rem,
                "strategy": strat or None,
                "priced_count": priced_n or None,
                "liquidity_tier": tier or None,
                "sales_per_day": lq.get("sales_per_day"),
                "source": "instant_sell_bid",
                "marketplace": pos.get("marketplace"),
                "fragment_slug": slug,
                "number": num,
            },
        )

    def _try_collection_floor_exit(
        *,
        pos: dict,
        did: int,
        coll_eq: str,
        cname: str,
        slug: str | None,
        ev_nft: str | None,
        label_addr: str,
        num: int | None,
        entry_nano: int,
        target_nano: int | None,
        fl_info: dict | None,
        priced_n: int,
        tier: str,
        lq: dict,
    ) -> MonitorEvent | None:
        if store is None or target_nano is None or not fl_info:
            return None
        if active_entry_map.get(did) is not None and active_entry_map[did] < target_nano:
            return None
        fl_sync = fl_info.get("synced_at")
        if fl_sync is not None and (ts - float(fl_sync)) > _SYNTHETIC_FLOOR_MAX_AGE_S:
            return None
        if priced_n < 5 or tier in ("", "low"):
            return None
        fl_nano = int(fl_info["floor_nano"])
        if fl_nano < target_nano:
            return None
        est_fee_nano = (target_nano * 5) // 100 + 250_000_000
        est_net_nano = max(0, target_nano - est_fee_nano)
        est_pnl_nano = est_net_nano - entry_nano
        return MonitorEvent(
            "SYNTHETIC_EXIT_REACHED", "action",
            f"Синтетическая цель выхода #{did} ({cname}, {label_addr}): фикс-флор {_gram(fl_nano)} GRAM "
            f">= цель {_gram(target_nano)} GRAM (ликв. {tier.upper()}, оценка нетто PnL {_gram(est_pnl_nano)} GRAM)",
            decision_id=did, nft=ev_nft, collection=cname,
            data={
                "collection_address": coll_eq,
                "entry_gram": _gram(entry_nano),
                "target_exit_gram": _gram(target_nano),
                "exit_gram": _gram(target_nano),
                "est_fee_gram": _gram(est_fee_nano),
                "floor_gram": _gram(fl_nano),
                "est_net_exit_gram": _gram(est_net_nano),
                "est_pnl_gram": _gram(est_pnl_nano),
                "priced_count": priced_n,
                "liquidity_tier": tier,
                "sales_per_day": lq.get("sales_per_day"),
                "source": "collection_floor",
                "marketplace": pos.get("marketplace"),
                "fragment_slug": slug,
                "number": num,
            },
        )

    def _try_trait_floor_exit(
        *,
        pos: dict,
        did: int,
        nft_raw: str | None,
        meta: dict | None,
        coll_addr: str,
        coll_eq: str,
        cname: str,
        slug: str | None,
        ev_nft: str | None,
        label_addr: str,
        num: int | None,
        entry_nano: int,
        target_nano: int | None,
        acquired_ts: int | None,
        fl_info: dict | None,
        priced_n: int,
        tier: str,
        lq: dict,
    ) -> MonitorEvent | None:
        if store is None or meta is None or target_nano is None or acquired_ts is None or not fl_info:
            return None
        if ts <= acquired_ts:
            return None
        if priced_n < 5 or tier in ("", "low"):
            return None
        # Causal integrity: if our own entry listing is still sitting unsold below target_exit,
        # we cannot claim a synthetic resale at target_exit!
        if _has_unsold_entry_below_target(did, nft_raw, target_nano):
            return None

        drivers: list[tuple[str, str]] = []
        m_val = meta.get("model")
        if isinstance(m_val, str) and m_val.strip():
            drivers.append(("model", m_val.strip()))
        b_val = meta.get("backdrop")
        has_rare_backdrop = isinstance(b_val, str) and b_val.strip().lower() in RARE_PREMIUM_BACKDROPS
        if has_rare_backdrop:
            drivers.append(("backdrop", str(b_val).strip()))
        for pat in valuation_patterns(meta.get("number"), meta.get("model"), meta.get("backdrop")):
            if pat == "iconic_number":
                continue
            if pat == "monochrome" and not has_rare_backdrop:
                continue
            drivers.append(("pattern", pat))

        for kind, val in drivers:
            if kind == "model":
                tfl = store.trait_floor(coll_addr, model=val, exclude_address=nft_raw, now=lambda: float(ts))
            elif kind == "backdrop":
                tfl = store.trait_floor(coll_addr, backdrop=val, exclude_address=nft_raw, now=lambda: float(ts))
            else:
                tfl = store.pattern_floor(coll_addr, val, exclude_address=nft_raw, now=lambda: float(ts))
            if not tfl:
                continue
            t_sync = tfl.get("synced_at")
            if t_sync is not None and (ts - float(t_sync)) > _SYNTHETIC_FLOOR_MAX_AGE_S:
                continue
            peers_n = int(tfl.get("on_sale_priced") or 0)
            min_peers = _SYNTHETIC_PATTERN_MIN_PEERS if kind == "pattern" else _SYNTHETIC_TRAIT_MIN_PEERS
            t_min = tfl.get("min_nano")
            if peers_n < min_peers or t_min is None or int(t_min) < target_nano:
                continue

            # Require fresh post-entry 30d sales data (cache saved BEFORE acquisition cannot confirm a post-entry sale!)
            sales30 = store.get_trait_sales_30d(
                coll_addr, kind, val, max_age_s=TRAIT_SALES_CACHE_TTL_S, now=lambda: float(ts),
            )
            if sales30 is not None:
                upd_at = sales30.get("updated_at")
                if (
                    upd_at is None
                    or float(upd_at) <= float(acquired_ts)
                    or not isinstance(sales30.get("recent_sales"), list)
                ):
                    sales30 = None

            if sales30 is None and (trait_sales_fn is not None or client is not None):
                tkey = f"{coll_addr}|{kind}|{val}"
                if tkey in trait_sales_by_key:
                    sales30 = trait_sales_by_key[tkey]
                elif trait_check_interval_s <= 0 or tkey not in trait_checked:
                    try:
                        if trait_sales_fn is not None:
                            sales30 = trait_sales_fn(
                                client, store, registry, coll_addr, kind, val,
                                now_ts=ts, cache=raw_trait_cache,
                            )
                        else:
                            sales30 = _trait_sales_30d(
                                client, store, registry, coll_addr, kind, val,
                                now_ts=ts, cache=raw_trait_cache,
                                min_updated_at=float(acquired_ts),
                                require_recent_sales=True,
                            )
                    except Exception:
                        sales30 = None
                    trait_sales_by_key[tkey] = sales30
                    if trait_check_interval_s > 0:
                        trait_checked[tkey] = ts

            if not isinstance(sales30, dict):
                continue
            try:
                sales_cnt = int(sales30.get("sales_count") or 0)
                med_nano = int(sales30["median_nano"]) if sales30.get("median_nano") is not None else None
                last_ts_i = int(sales30["last_sale_ts"]) if sales30.get("last_sale_ts") is not None else None
            except (TypeError, ValueError):
                continue
            if (
                sales_cnt < _SYNTHETIC_TRAIT_MIN_SALES_30D
                or med_nano is None
                or med_nano < target_nano
                or last_ts_i is None
                or last_ts_i < ts - 30 * 86400
                or last_ts_i <= acquired_ts
            ):
                continue

            # Causal post-entry demand proof: at least one real on-chain clearing sale of this driver
            # strictly AFTER we acquired the position at price >= target_nano!
            recent_sales = sales30.get("recent_sales")
            if not isinstance(recent_sales, list):
                continue
            best_post_sale: tuple[int, int] | None = None  # (sale_ts, price_nano)
            for item in recent_sales:
                if not isinstance(item, (list, tuple)) or len(item) < 2:
                    continue
                try:
                    s_ts, s_nano = int(item[0]), int(item[1])
                except (TypeError, ValueError):
                    continue
                if s_ts > acquired_ts and s_ts >= ts - 30 * 86400 and s_nano >= target_nano:
                    if best_post_sale is None or (s_ts, s_nano) > best_post_sale:
                        best_post_sale = (s_ts, s_nano)
            if best_post_sale is None:
                continue

            post_sale_ts, post_sale_nano = best_post_sale
            est_fee_nano = (target_nano * 5) // 100 + 250_000_000
            est_net_nano = max(0, target_nano - est_fee_nano)
            est_pnl_nano = est_net_nano - entry_nano
            return MonitorEvent(
                "SYNTHETIC_EXIT_REACHED", "action",
                f"Синтетическая цель выхода #{did} ({cname}, {label_addr}): 2-й лот {kind}={val} "
                f"{_gram(int(t_min))} GRAM ≥ цель {_gram(target_nano)} GRAM "
                f"(после входа сделка {_gram(post_sale_nano)} GRAM; 30д: {sales_cnt} сд., медиана {_gram(med_nano)} GRAM, "
                f"оценка нетто PnL {_gram(est_pnl_nano)} GRAM)",
                decision_id=did, nft=ev_nft, collection=cname,
                data={
                    "collection_address": coll_eq,
                    "entry_gram": _gram(entry_nano),
                    "target_exit_gram": _gram(target_nano),
                    "exit_gram": _gram(target_nano),
                    "est_fee_gram": _gram(est_fee_nano),
                    "floor_gram": _gram(int(t_min)),
                    "est_net_exit_gram": _gram(est_net_nano),
                    "est_pnl_gram": _gram(est_pnl_nano),
                    "driver_kind": kind,
                    "driver_value": val,
                    "driver_peers_on_sale": peers_n,
                    "driver_sales_30d_count": sales_cnt,
                    "driver_sales_30d_median_gram": _gram(med_nano),
                    "post_entry_sale_gram": _gram(post_sale_nano),
                    "post_entry_sale_at": iso_time(post_sale_ts),
                    "priced_count": priced_n,
                    "liquidity_tier": tier,
                    "sales_per_day": lq.get("sales_per_day"),
                    "source": "trait_floor_confirmed",
                    "marketplace": pos.get("marketplace"),
                    "fragment_slug": slug,
                    "number": num,
                },
            )
        return None

    events: list[MonitorEvent] = []
    for pos in open_buys:
        did = pos["id"]
        if cooldown_s > 0 and str(did) in alerted:
            continue
        try:
            entry_nano = int(round(Fraction(str(pos["entry_gram"])) * _UNIT))
        except (TypeError, ValueError, ZeroDivisionError):
            continue
        if entry_nano <= 0:
            continue

        target_nano: int | None = None
        target_s = pos.get("target_exit_gram")
        if target_s is not None and str(target_s).strip():
            try:
                tn = int(round(Fraction(str(target_s)) * _UNIT))
                if tn > 0:
                    target_nano = tn
            except (TypeError, ValueError, ZeroDivisionError):
                target_nano = None

        nft_raw = pos.get("asset_address")
        meta = store.get(nft_raw) if (store is not None and nft_raw) else None
        coll_addr = meta.get("collection") if meta else None
        if not coll_addr and nft_raw and registry.collection(nft_raw):
            coll_addr = nft_raw
        if not coll_addr and pos.get("collection"):
            ce_by_name = registry.collection_by_name(pos["collection"])
            if ce_by_name:
                coll_addr = ce_by_name.address
        if not coll_addr:
            continue

        ce = registry.collection(coll_addr)
        cname = pos.get("collection") or (ce.name if ce else coll_addr)
        slug = fragment_slug(ce.alias or ce.name) if (ce and ce.gift) else None
        is_coll_asset = bool(not nft_raw or nft_raw == coll_addr or registry.collection(nft_raw) is not None)
        ev_nft = None if is_coll_asset else _friendly(nft_raw)
        coll_eq = _friendly(coll_addr)
        label_addr = ev_nft or coll_eq
        num = meta.get("number") if meta else None
        strat = (pos.get("strategy") or "").strip().lower()
        acquired_ts = _parse_iso_ts(pos.get("acquired_at") or pos.get("created_at"))
        fl_info = floors.get(coll_addr)
        lq = liq_by_addr.get(coll_addr) or {}
        tier = (lq.get("liquidity_tier") or "").lower()
        priced_n = int(fl_info["priced_count"]) if fl_info else 0

        ev: MonitorEvent | None = None
        if strat == "auction_instant_arb":
            ev = _try_instant_sell_exit(
                pos=pos, did=did, coll_addr=coll_addr, coll_eq=coll_eq, cname=cname, slug=slug,
                ev_nft=ev_nft, label_addr=label_addr, num=num, strat=strat,
                entry_nano=entry_nano, target_nano=target_nano,
                priced_n=priced_n, tier=tier, lq=lq, require_target_net=False,
            )
        if ev is None:
            ev = _try_collection_floor_exit(
                pos=pos, did=did, coll_eq=coll_eq, cname=cname, slug=slug,
                ev_nft=ev_nft, label_addr=label_addr, num=num,
                entry_nano=entry_nano, target_nano=target_nano, fl_info=fl_info,
                priced_n=priced_n, tier=tier, lq=lq,
            )
        if ev is None:
            ev = _try_trait_floor_exit(
                pos=pos, did=did, nft_raw=nft_raw, meta=meta, coll_addr=coll_addr, coll_eq=coll_eq,
                cname=cname, slug=slug, ev_nft=ev_nft, label_addr=label_addr, num=num,
                entry_nano=entry_nano, target_nano=target_nano, acquired_ts=acquired_ts, fl_info=fl_info,
                priced_n=priced_n, tier=tier, lq=lq,
            )
        if ev is None and strat != "auction_instant_arb":
            ev = _try_instant_sell_exit(
                pos=pos, did=did, coll_addr=coll_addr, coll_eq=coll_eq, cname=cname, slug=slug,
                ev_nft=ev_nft, label_addr=label_addr, num=num, strat=strat,
                entry_nano=entry_nano, target_nano=target_nano,
                priced_n=priced_n, tier=tier, lq=lq, require_target_net=True,
            )
        if ev is not None:
            events.append(ev)
            if cooldown_s > 0:
                alerted[str(did)] = ts
    return events


def _check_floor_drops(
    store: GiftStore,
    registry: Registry,
    open_positions: list[dict],
    state: dict,
    cfg: MonitorConfig,
    *,
    ts: int,
) -> list[MonitorEvent]:
    """Compare live fixed-sale collection floors against rolling 24h baselines; emit drop alerts."""
    floors = store.fixed_collection_floors()
    if not floors:
        return []
    liq_by_cid = store.collection_liquidity_map()
    cid_to_addr = dict(store._db.execute("SELECT id, address FROM collection").fetchall())
    liq_by_addr = {cid_to_addr[cid]: lq for cid, lq in liq_by_cid.items() if cid in cid_to_addr}

    # Collections where we currently hold an open position (match by name or raw address)
    open_coll_names = {(p.get("collection") or "").strip().lower() for p in open_positions if p.get("collection")}
    open_coll_addrs: set[str] = set()
    for addr in floors:
        ce = registry.collection(addr)
        if addr.lower() in open_coll_names or (ce and ce.name.strip().lower() in open_coll_names):
            open_coll_addrs.add(addr)

    baseline = state["floor_baseline"]
    alerted = state["floor_alerted"]
    for k in list(alerted):
        if (ts - float(alerted[k])) >= cfg.floor_alert_cooldown_s:
            del alerted[k]

    events: list[MonitorEvent] = []
    for addr, info in floors.items():
        cur_nano = int(info["floor_nano"])
        priced_n = int(info["priced_count"])
        rec = baseline.get(addr)
        if not isinstance(rec, dict) or not rec.get("high_nano"):
            baseline[addr] = {"high_nano": cur_nano, "high_ts": ts, "last_nano": cur_nano, "last_ts": ts}
            continue
        high_nano = int(rec["high_nano"])
        high_ts = int(rec.get("high_ts") or ts)
        last_nano = int(rec.get("last_nano") or cur_nano)
        if (ts - high_ts) > 86400:
            high_nano = max(last_nano, cur_nano)
            high_ts = ts
        elif cur_nano > high_nano:
            high_nano = cur_nano
            high_ts = ts
        baseline[addr] = {"high_nano": high_nano, "high_ts": high_ts, "last_nano": cur_nano, "last_ts": ts}

        if high_nano <= 0 or cur_nano >= high_nano or addr in alerted:
            continue
        drop_pct = round(float(Fraction(high_nano - cur_nano, high_nano) * 100), 1)
        is_portfolio = addr in open_coll_addrs
        ce = registry.collection(addr)
        cname = ce.name if ce else addr
        lq = liq_by_addr.get(addr) or {}
        tier = lq.get("liquidity_tier")
        coll_eq = _friendly(addr)
        ce = registry.collection(addr)
        slug = fragment_slug(ce.alias or ce.name) if (ce and ce.gift) else None

        if is_portfolio:
            if priced_n < 5 or drop_pct < cfg.portfolio_floor_drop_pct:
                continue
            sev = "critical" if drop_pct >= 20.0 else "action"
            events.append(MonitorEvent(
                "PORTFOLIO_FLOOR_DROP", sev,
                f"Просел флор коллекции в портфеле {cname}: {_gram(high_nano)} → {_gram(cur_nano)} GRAM (−{drop_pct}% за ≤24ч)",
                collection=cname,
                data={
                    "collection_address": coll_eq,
                    "fragment_slug": slug,
                    "prev_floor_gram": _gram(high_nano),
                    "floor_gram": _gram(cur_nano),
                    "drop_pct": drop_pct,
                    "priced_count": priced_n,
                    "liquidity_tier": tier,
                },
            ))
            alerted[addr] = ts
        else:
            if tier == "low" or priced_n < 10 or drop_pct < cfg.market_floor_drop_pct:
                continue
            events.append(MonitorEvent(
                "MARKET_FLOOR_DROP", "action",
                f"Просел флор коллекции {cname}: {_gram(high_nano)} → {_gram(cur_nano)} GRAM (−{drop_pct}% за ≤24ч)",
                collection=cname,
                data={
                    "collection_address": coll_eq,
                    "fragment_slug": slug,
                    "prev_floor_gram": _gram(high_nano),
                    "floor_gram": _gram(cur_nano),
                    "drop_pct": drop_pct,
                    "priced_count": priced_n,
                    "liquidity_tier": tier,
                    "sales_per_day": lq.get("sales_per_day"),
                },
            ))
            alerted[addr] = ts
    return events


def _parse_iso_ts(val: str | None) -> int | None:
    if not val:
        return None
    from datetime import datetime
    try:
        return int(datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _check_collection_bids(
    client: ToncenterClient,
    journal: PaperJournal,
    store: GiftStore | None,
    registry: Registry,
    col_bids: list[dict],
    cfg: MonitorConfig,
    *,
    ts: int,
    errors: list[str],
) -> tuple[list[MonitorEvent], int]:
    """Monitor open paper `collection_bid` (Instant Sell) positions:
    1. Kill-switch when live fixed-sale floor drops within `collection_bid_kill_margin_pct` of bid.
    2. Detect real mainnet Instant Sell fills at `<= our_bid` created after our paper bid.
    """
    from mena_agent.chain import getgems_swap_data, marketapp_data
    from mena_agent.tools.market.fetch import collect_instant_sell

    if not col_bids:
        return [], 0

    events: list[MonitorEvent] = []
    settled = 0
    floors = store.fixed_collection_floors() if store is not None else {}
    surviving: list[tuple[dict, int, int]] = []

    for pos in col_bids:
        did = pos["id"]
        coll_addr = pos["asset_address"]
        coll_eq = _friendly(coll_addr)
        ce = registry.collection(coll_addr)
        cname = pos.get("collection") or (ce.name if ce else coll_eq)
        slug = fragment_slug(ce.alias or ce.name) if (ce and ce.gift) else None
        bid_nano = int(round(Fraction(str(pos["entry_gram"])) * _UNIT))
        kill_nano = int(round(bid_nano * (100.0 + cfg.collection_bid_kill_margin_pct) / 100.0))

        fl_info = floors.get(coll_addr)
        fl_nano = int(fl_info["floor_nano"]) if fl_info and fl_info.get("floor_nano") else None
        if fl_nano is not None and fl_nano <= kill_nano:
            msg = (
                f"Kill-Switch Instant Sell #{did} ({cname}): фикс-флор упал до {_gram(fl_nano)} GRAM "
                f"(≤ порог {_gram(kill_nano)} при нашем биде {_gram(bid_nano)} GRAM) — авто-отмена!"
            )
            if cfg.auto_settle:
                journal.close_position(
                    did,
                    outcome="cancelled",
                    actual_fee_gram=Fraction(1, 10),  # ~0.1 GRAM simulated TON cancel gas
                    notes=f"Монитор: kill-switch — фикс-флор {_gram(fl_nano)} <= порог {_gram(kill_nano)} GRAM",
                    now_ts=ts,
                )
                settled += 1
                msg += " [отменён, кэш возвращён]"
            events.append(MonitorEvent(
                "COLLECTION_BID_KILL_SWITCH", "critical", msg,
                decision_id=did, collection=cname,
                data={
                    "collection_address": coll_eq,
                    "fragment_slug": slug,
                    "marketplace": pos.get("marketplace"),
                    "bid_gram": _gram(bid_nano),
                    "floor_gram": _gram(fl_nano),
                    "kill_floor_gram": _gram(kill_nano),
                    "auto_settled": cfg.auto_settle,
                },
            ))
            continue

        created_ts = _parse_iso_ts(pos.get("created_at")) or 0
        surviving.append((pos, bid_nano, created_ts))

    if not surviving:
        return events, settled

    # Check live mainnet CollectionOffer fills only when at least one paper collection_bid is active
    bundle = collect_instant_sell(
        client, registry, store=store, getgems_pages=1, marketapp_pages=1, include_unfilled=False, now=ts,
    )
    errors.extend(bundle.get("errors") or [])

    filled_offers: list[dict] = []
    for caddr, st in (bundle.get("account_states") or {}).items():
        if not st or not st.get("data_boc"):
            continue
        cc = registry.contract_codes.get(st.get("code_hash"))
        if cc is None or cc.type != "collection_offer":
            continue
        co = (
            marketapp_data.collection_offer_details(st["data_boc"])
            if cc.version == "marketapp_v1"
            else getgems_swap_data.collection_offer_details(st["data_boc"], cc.version or "v1")
        )
        if co is None or not co.collection or int(co.filled_count or 0) <= 0 or getattr(co, "trait_filtered", False):
            continue
        filled_offers.append({
            "contract": caddr,
            "collection": co.collection,
            "price_nano": int(co.price_per_item_nano),
            "created_at": int(co.created_at or 0),
            "marketplace": "Marketapp" if cc.version == "marketapp_v1" else "Getgems",
        })

    for pos, bid_nano, created_ts in surviving:
        did = pos["id"]
        coll_addr = pos["asset_address"]
        coll_eq = _friendly(coll_addr)
        ce = registry.collection(coll_addr)
        cname = pos.get("collection") or (ce.name if ce else coll_eq)
        hit = next(
            (
                o for o in filled_offers
                if o["collection"] == coll_addr
                and o["created_at"] >= created_ts
                and o["price_nano"] <= bid_nano
            ),
            None,
        )
        if hit is None:
            continue
        msg = (
            f"Instant Sell бид #{did} ({cname}) сработал бы на мейннете: реальный оффер {hit['marketplace']} "
            f"исполнился по {_gram(hit['price_nano'])} GRAM ≤ наш бид {_gram(bid_nano)} GRAM"
        )
        if cfg.auto_settle:
            journal.close_position(
                did,
                outcome="filled",
                actual_entry_gram=Fraction(bid_nano, _UNIT),
                notes=f"Монитор: реальный Instant Sell на {hit['marketplace']} по {_gram(hit['price_nano'])} GRAM (контракт {_friendly(hit['contract'])})",
                now_ts=ts,
            )
            settled += 1
            msg += " [переведён в buy]"
        events.append(MonitorEvent(
            "COLLECTION_BID_FILLED", "action", msg,
            decision_id=did, collection=cname,
            data={
                "collection_address": coll_eq,
                "bid_gram": _gram(bid_nano),
                "matched_offer_gram": _gram(hit["price_nano"]),
                "matched_contract": _friendly(hit["contract"]),
                "marketplace": hit["marketplace"],
                "auto_settled": cfg.auto_settle,
            },
        ))
    return events, settled


def run_watch_cycle(
    *,
    client: ToncenterClient | None = None,
    journal: PaperJournal | None = None,
    store: GiftStore | None = None,
    registry: Registry | None = None,
    config: MonitorConfig | None = None,
    state_path: Path | None = DEFAULT_STATE_PATH,
    history_fn: Callable = get_nft_history,
    instant_sell_fn: Callable | None = None,
    trait_sales_fn: Callable | None = None,
    now: Callable[[], float] = time.time,
) -> dict:
    """Run one deterministic read-only monitoring pass over open paper positions and (optionally) the Telegram Gift market."""
    cfg = config or MonitorConfig()
    reg = registry or load_registry()
    ts = int(now())
    ts_iso = iso_time(ts)
    errors: list[str] = []
    events: list[MonitorEvent] = []
    state = _load_state(state_path)

    own_client = client is None
    own_journal = journal is None
    own_store = store is None
    c = client or ToncenterClient()
    j = journal or PaperJournal()
    s = store if store is not None else (GiftStore() if cfg.scan_market else None)

    summary = {
        "as_of": ts_iso,
        "bids_checked": 0,
        "buys_checked": 0,
        "p2p_checked": 0,
        "settled_count": 0,
        "snipes_found": 0,
        "auto_refresh": None,
        "errors": errors,
        "events": events,
    }

    try:
        open_positions = j.list_decisions(status="open", limit=None)
        bids = [p for p in open_positions if p["action"] == "bid" and (p.get("contract_address") or p.get("asset_address"))]
        watch_aucs = [p for p in open_positions if p["action"] == "watch_auction" and (p.get("contract_address") or p.get("asset_address"))]
        buys = [p for p in open_positions if p["action"] == "buy" and p.get("contract_address")]
        all_open_buys = [p for p in open_positions if p["action"] == "buy"]
        p2ps = [p for p in open_positions if p["action"] in ("make_offer", "swap", "sell_offer") and p.get("asset_address")]
        col_bids = [p for p in open_positions if p["action"] == "collection_bid" and p.get("asset_address")]
        if (col_bids or (isinstance(c, ToncenterClient) and cfg.check_synthetic_exits and all_open_buys)) and s is None:
            try:
                from mena_agent.tools.gifts.store import DEFAULT_PATH as _DEFAULT_GIFTS_PATH
                if _DEFAULT_GIFTS_PATH.exists():
                    s = GiftStore()
                    own_store = True
            except Exception:
                s = None

        # 1. Single batched /accountStates for ALL open bids + watch_auctions + open fixed buys
        contracts_needed = (
            [p.get("contract_address") or p.get("asset_address") for p in bids]
            + [p.get("contract_address") or p.get("asset_address") for p in watch_aucs]
            + [p["contract_address"] for p in buys]
        )
        acc_states = _fetch_account_states(c, contracts_needed, errors)

        # --- Check 1: Open Auctions (bid) ---
        ending_soon_alerted = state.setdefault("ending_soon_alerted", {})
        for k in list(ending_soon_alerted):
            try:
                if (ts - float(ending_soon_alerted[k])) >= 3600.0:
                    del ending_soon_alerted[k]
            except (TypeError, ValueError):
                del ending_soon_alerted[k]
        for pos in bids:
            summary["bids_checked"] += 1
            did = pos["id"]
            caddr = pos.get("contract_address") or pos.get("asset_address")
            nft_addr = pos.get("asset_address") or caddr
            nft_eq = _friendly(nft_addr)
            coll = pos.get("collection") or "—"
            max_bid_nano = int(round(Fraction(str(pos["entry_gram"])) * _UNIT))
            auc = _decode_auction_state(acc_states.get(caddr), reg)

            if auc is None:
                continue

            end_ts = auc["end_time"]
            has_end = bool(auc.get("has_valid_end_time"))
            if auc["canceled"]:
                msg = f"Аукцион #{did} ({coll}, {nft_eq}) отменён продавцом"
                if cfg.auto_settle:
                    j.close_position(did, outcome="cancelled", actual_fee_gram=0, notes="Монитор: аукцион отменён продавцом", now_ts=ts)
                    summary["settled_count"] += 1
                    msg += " [закрыт: cancelled]"
                events.append(MonitorEvent("AUCTION_CANCELED", "info", msg, decision_id=did, nft=nft_eq, collection=coll))
                continue

            if auc["ended"] or auc["is_buy_now"] or (has_end and ts > end_ts + _AUCTION_END_GRACE_S):
                # Auction finished on-chain -> inspect real final sale price via ton_nft_history
                hist = None
                try:
                    hist = history_fn(nft_addr, response_format="concise", client=c)
                except Exception as exc:
                    errors.append(f"nft_history(#{did}): {exc}")
                market_close_nano, win_time, win_mp = _extract_last_gram_sale(hist)
                # Reject stale historical sales that occurred BEFORE this paper bid was opened (C4)
                if market_close_nano is not None and win_time and pos.get("created_at"):
                    st_ts = _parse_iso_ts(str(win_time))
                    cr_ts = _parse_iso_ts(str(pos["created_at"]))
                    if st_ts is not None and cr_ts is not None and st_ts < cr_ts - 600:
                        market_close_nano, win_time, win_mp = None, None, None
                if market_close_nano is None and auc["last_bid_nano"] > 0:
                    market_close_nano = auc["last_bid_nano"]
                if market_close_nano is None:
                    msg = f"Аукцион #{did} ({coll}, {nft_eq}) завершился без видимой продажи в GRAM"
                    if cfg.auto_settle:
                        j.close_position(
                            did, outcome="expired", actual_fee_gram=0,
                            notes="Монитор: аукцион завершился без видимой продажи в GRAM (кэш освобождён)",
                            now_ts=ts,
                        )
                        summary["settled_count"] += 1
                        msg += " [закрыт: expired, кэш возвращён]"
                    events.append(MonitorEvent(
                        "AUCTION_ENDED_NO_SALE", "info", msg,
                        decision_id=did, nft=nft_eq, collection=coll,
                        data={"auto_settled": cfg.auto_settle},
                    ))
                    continue

                # Honest Shadow Mode fill (§3.2): to beat historical winner we would have needed +1 step
                win_nano = _conservative_win_nano(market_close_nano, auc, conservative=cfg.conservative_auction_fill)
                if win_nano > max_bid_nano:
                    step_note = (
                        f" (с учётом шага ставки нужно {_gram(win_nano)} GRAM)"
                        if market_close_nano <= max_bid_nano
                        else ""
                    )
                    msg = (
                        f"Аукцион #{did} ({coll}, {nft_eq}) закрылся за {_gram(market_close_nano)} GRAM{step_note} "
                        f"> наш потолок {_gram(max_bid_nano)} GRAM (outbid)"
                    )
                    if cfg.auto_settle:
                        j.close_position(
                            did, outcome="outbid", actual_fee_gram=0,
                            notes=f"Монитор: цена закрытия {_gram(market_close_nano)} GRAM (шаг -> {_gram(win_nano)}) > потолка {_gram(max_bid_nano)} GRAM",
                            now_ts=ts,
                        )
                        summary["settled_count"] += 1
                        msg += " [закрыт: outbid, кэш возвращён]"
                    events.append(MonitorEvent(
                        "AUCTION_OUTBID", "action", msg,
                        decision_id=did, nft=nft_eq, collection=coll,
                        data={
                            "final_gram": _gram(market_close_nano),
                            "effective_bid_gram": _gram(win_nano),
                            "max_bid_gram": _gram(max_bid_nano),
                            "time": win_time,
                            "auto_settled": cfg.auto_settle,
                        },
                    ))
                else:
                    msg = (
                        f"Аукцион #{did} ({coll}, {nft_eq}) выигран за {_gram(win_nano)} GRAM "
                        f"(рынок {_gram(market_close_nano)}, <= потолок {_gram(max_bid_nano)} GRAM)"
                    )
                    released = "0"
                    if cfg.auto_settle:
                        settled = j.close_position(
                            did, outcome="bid_won", actual_entry_gram=Fraction(win_nano, _UNIT),
                            notes=f"Монитор: аукцион закрылся {win_time or ts_iso} за {_gram(market_close_nano)} GRAM (консервативный вход {_gram(win_nano)} GRAM, {win_mp or 'Fragment'})",
                            now_ts=ts,
                        )
                        summary["settled_count"] += 1
                        released = settled.get("released_gram") or "0"
                        msg += f" [переведён в buy, возвращено в кэш {released} GRAM]"
                    events.append(MonitorEvent(
                        "AUCTION_WON", "action", msg,
                        decision_id=did, nft=nft_eq, collection=coll,
                        data={
                            "win_gram": _gram(win_nano),
                            "market_close_gram": _gram(market_close_nano),
                            "max_bid_gram": _gram(max_bid_nano),
                            "released_gram": released,
                            "time": win_time,
                            "auto_settled": cfg.auto_settle,
                        },
                    ))
                continue

            # Still active: check live outbid or ending soon using exact min_next_nano (C4)
            min_next = int(auc["min_next_nano"] or 0)
            if min_next > max_bid_nano:
                msg = (
                    f"Аукцион #{did} ({coll}, {nft_eq}) перебит вживую: мин. ставка {_gram(min_next)} GRAM "
                    f"> наш потолок {_gram(max_bid_nano)} GRAM"
                )
                if cfg.auto_settle:
                    j.close_position(
                        did, outcome="outbid", actual_fee_gram=0,
                        notes=f"Монитор: живая мин. ставка {_gram(min_next)} GRAM превысила потолок {_gram(max_bid_nano)} GRAM",
                        now_ts=ts,
                    )
                    summary["settled_count"] += 1
                    msg += " [закрыт: outbid, кэш возвращён]"
                events.append(MonitorEvent(
                    "AUCTION_OUTBID", "action", msg,
                    decision_id=did, nft=nft_eq, collection=coll,
                    data={"min_next_gram": _gram(min_next), "max_bid_gram": _gram(max_bid_nano), "auto_settled": cfg.auto_settle},
                ))
            elif has_end and end_ts > ts and (end_ts - ts) <= cfg.ending_soon_minutes * 60 and str(did) not in ending_soon_alerted:
                mins = max(1, (end_ts - ts) // 60)
                ending_soon_alerted[str(did)] = ts
                events.append(MonitorEvent(
                    "AUCTION_ENDING_SOON", "critical",
                    f"Аукцион #{did} ({coll}, {nft_eq}) заканчивается через ~{mins} мин! "
                    f"Текущая {_gram(auc['last_bid_nano'])}, мин. след. {_gram(min_next)} GRAM <= потолок {_gram(max_bid_nano)} GRAM",
                    decision_id=did, nft=nft_eq, collection=coll,
                    data={"minutes_left": mins, "last_bid_gram": _gram(auc["last_bid_nano"]), "min_next_gram": _gram(min_next), "max_bid_gram": _gram(max_bid_nano)},
                ))

        # --- Check 2: Open Fixed Buys (buy) ---
        seen_complete = state["buy_seen_complete"]
        active_entry_listing_prices: dict[int, int] = {}
        for pos in buys:
            summary["buys_checked"] += 1
            did = pos["id"]
            caddr = pos["contract_address"]
            nft_addr = pos.get("asset_address")
            nft_eq = _friendly(nft_addr)
            coll = pos.get("collection") or "—"
            st = acc_states.get(caddr)
            if not st or not st.get("data_boc"):
                continue
            cc = reg.contract_codes.get(st.get("code_hash"))
            if cc and cc.type == "telemint":
                fd = fragment_data.details(st["data_boc"])
                bn_nano = int(fd.max_bid_nano or fd.min_bid_nano or 0) if fd else 0
                if fd and fd.has_auction and fd.is_buy_now and bn_nano > 0:
                    fd_end = valid_unix_ts(fd.end_time)
                    if fd_end is None or fd_end > ts:
                        active_entry_listing_prices[did] = bn_nano
                continue
            if not cc or cc.type != "fixprice_sale" or cc.version not in sale_data.VERSIONS:
                continue
            sd = sale_data.details(st["data_boc"], cc.version)
            if sd is None:
                continue
            if not sd.complete:
                if sd.nano > 0:
                    active_entry_listing_prices[did] = int(sd.nano)
                continue
            if str(did) in seen_complete:
                continue
            seen_complete[str(did)] = ts_iso

            hist = None
            if nft_addr:
                try:
                    hist = history_fn(nft_addr, response_format="concise", client=c)
                except Exception as exc:
                    errors.append(f"nft_history(#{did}): {exc}")
            last_sale_nano, sale_time, sale_mp = _extract_last_gram_sale(hist)
            # Ignore historical sales that occurred BEFORE this paper position was opened!
            sale_is_fresh = last_sale_nano is not None
            if sale_is_fresh and sale_time and pos.get("created_at"):
                try:
                    from datetime import datetime
                    st_ts = datetime.fromisoformat(str(sale_time).replace("Z", "+00:00")).timestamp()
                    cr_ts = datetime.fromisoformat(str(pos["created_at"]).replace("Z", "+00:00")).timestamp()
                    if st_ts < cr_ts - 600:
                        sale_is_fresh = False
                except ValueError:
                    pass
            if sale_is_fresh:
                events.append(MonitorEvent(
                    "BUY_LISTING_SOLD", "action",
                    f"Лот по позиции #{did} ({coll}, {nft_eq}, вход {pos['entry_gram']} GRAM) "
                    f"завершился на мейннете — последняя продажа {_gram(last_sale_nano)} GRAM ({sale_mp or '—'}, {sale_time or '—'})",
                    decision_id=did, nft=nft_eq, collection=coll,
                    data={"last_sale_gram": _gram(last_sale_nano), "entry_gram": pos["entry_gram"], "sale_time": sale_time, "marketplace": sale_mp},
                ))
            else:
                events.append(MonitorEvent(
                    "BUY_LISTING_DELISTED", "info",
                    f"Лот по позиции #{did} ({coll}, {nft_eq}) снят с продажи без видимой сделки после входа",
                    decision_id=did, nft=nft_eq, collection=coll,
                ))

        # --- Check 3: Open P2P (make_offer / swap / sell_offer) ---
        if p2ps:
            p2p_snaps = _fetch_nft_items(c, [p["asset_address"] for p in p2ps], errors)
            prev_owners = state["p2p_owners"]
            for pos in p2ps:
                summary["p2p_checked"] += 1
                did = pos["id"]
                nft_addr = pos["asset_address"]
                nft_eq = _friendly(nft_addr)
                coll = pos.get("collection") or "—"
                snap = p2p_snaps.get(nft_addr)
                if not snap:
                    continue
                cur_owner = snap.get("owner")
                key = str(did)
                old_rec = prev_owners.get(key)
                if old_rec is None:
                    prev_owners[key] = {"owner": cur_owner, "on_sale": snap["on_sale"]}
                else:
                    if cur_owner and old_rec.get("owner") and cur_owner != old_rec["owner"]:
                        events.append(MonitorEvent(
                            "P2P_OWNER_CHANGED", "action",
                            f"У P2P-позиции #{did} ({pos['action']}, {coll}, {nft_eq}) сменился владелец "
                            f"({_friendly(old_rec['owner'], bounceable=False)} → {_friendly(cur_owner, bounceable=False)})",
                            decision_id=did, nft=nft_eq, collection=coll,
                            data={"old_owner": _friendly(old_rec["owner"], bounceable=False), "new_owner": _friendly(cur_owner, bounceable=False)},
                        ))
                    elif snap["on_sale"] and not old_rec.get("on_sale"):
                        events.append(MonitorEvent(
                            "P2P_NFT_LISTED", "action",
                            f"Невыставленный подарок по позиции #{did} ({coll}, {nft_eq}) появился на продаже!",
                            decision_id=did, nft=nft_eq, collection=coll,
                            data={"sale_contract": _friendly(snap.get("sale_contract"))},
                        ))
                    prev_owners[key] = {"owner": cur_owner, "on_sale": snap["on_sale"]}

        # --- Check 4: Whole-Market Telegram Gift Anomaly Snipe Scan ---
        if cfg.scan_market and s is not None:
            if cfg.refresh_stale:
                try:
                    summary["auto_refresh"] = s.refresh_stale_listings(
                        c, reg, ttl_s=cfg.refresh_ttl_s, budget_s=cfg.refresh_budget_s, now=now,
                    )
                except Exception as exc:
                    errors.append(f"refresh_stale: {exc}")

            rep = j.portfolio_report()
            open_ignore_nfts = {p["asset_address"] for p in open_positions if p.get("asset_address")}
            skipped_by_nft = {
                sk["asset_address"]: sk
                for sk in (rep.get("recent_skipped") or [])
                if sk.get("asset_address")
            }
            alerted = state["alerted_snipes"]
            stale_snipes = state["stale_snipes"]
            recent_drops = state.setdefault("recent_price_drops", {})
            # Drop expired alert, stale-listing, and anti-yo-yo price-drop entries
            for k in list(alerted):
                saved_ts, _ = _cooldown_ts_and_price(alerted[k])
                if (ts - saved_ts) >= cfg.alert_cooldown_s:
                    del alerted[k]
            for k in list(stale_snipes):
                saved_ts, _ = _cooldown_ts_and_price(stale_snipes[k])
                if (ts - saved_ts) >= cfg.stale_snipe_cooldown_s:
                    del stale_snipes[k]
            for k in list(recent_drops):
                rec = recent_drops[k]
                try:
                    seen_t = float(rec.get("seen_ts") or rec.get("ts") or 0.0) if isinstance(rec, dict) else 0.0
                except (TypeError, ValueError):
                    seen_t = 0.0
                if (ts - seen_t) >= cfg.stale_snipe_cooldown_s:
                    del recent_drops[k]
            for item in (summary.get("auto_refresh") or {}).get("dropped_items") or []:
                nft_d = item.get("nft")
                if not nft_d:
                    continue
                new_d = int(item["new_nano"])
                old_d = int(item["old_nano"])
                # Anti-yo-yo against stale_snipes: a bounce (20 -> 25 -> 20) before stale_snipes expires
                # must NOT create a fresh recent_price_drops entry!
                if nft_d in stale_snipes:
                    _, prev_stale_p = _cooldown_ts_and_price(stale_snipes[nft_d])
                    if prev_stale_p is not None and not _price_dropped_enough(
                        new_d, prev_stale_p, drop_pct=cfg.price_drop_recheck_pct,
                    ):
                        continue
                _record_price_drop(
                    recent_drops,
                    nft_d,
                    contract=item.get("contract"),
                    old_nano=old_d,
                    new_nano=new_d,
                    ts=ts,
                    drop_pct=cfg.price_drop_recheck_pct,
                )

            max_nano = int(round(Fraction(str(cfg.max_price_gram)) * _UNIT))
            skip_drop_meta: dict[str, tuple[int, int]] = {}
            for kind, min_score, max_hrs, ev_kind in (
                ("sale", cfg.min_sale_score, None, "NEW_SNIPE_SALE"),
                ("auction", cfg.min_auction_score, cfg.max_auction_hours, "NEW_SNIPE_AUCTION"),
            ):
                scan = s.scan_underpriced(
                    deal_kind=kind,
                    max_price_nano=max_nano,
                    max_auction_hours=max_hrs,
                    driver="auto",
                    limit=cfg.snipe_limit * 6,
                    now=now,
                )
                shortlist: list[dict] = []
                for cand in scan.get("items") or []:
                    nft_raw = cand["nft"]
                    cur_p_nano = int(cand["price_nano"])
                    if nft_raw in open_ignore_nfts:
                        continue
                    sk_drop_info: tuple[int, int, bool] | None = None
                    if sk := skipped_by_nft.get(nft_raw):
                        # Never re-alert intrinsic critical NFTs (SBT/burned/fake/trap) or same-contract critical skips
                        if sk.get("has_intrinsic_critical"):
                            continue
                        eff_cand_contract = cand.get("contract") or nft_raw
                        crit_contracts = set(sk.get("critical_contracts") or ())
                        if eff_cand_contract in crit_contracts:
                            continue
                        if sk.get("has_critical"):
                            sk_c = sk.get("contract_address")
                            if sk_c is None or sk_c == eff_cand_contract:
                                continue
                        try:
                            sk_nano = int(round(Fraction(str(sk.get("entry_gram") or "")) * _UNIT))
                        except (TypeError, ValueError, ZeroDivisionError):
                            sk_nano = 0
                        if not _price_dropped_enough(cur_p_nano, sk_nano, drop_pct=cfg.price_drop_recheck_pct):
                            continue
                        same_c = bool(cand.get("contract") and sk.get("contract_address") == cand.get("contract"))
                        sk_drop_info = (int(sk["id"]), sk_nano, same_c)
                    if _is_cooled_down(
                        alerted, nft_raw, cur_p_nano,
                        ts=ts, cooldown_s=cfg.alert_cooldown_s, drop_pct=cfg.price_drop_recheck_pct,
                    ):
                        continue
                    prev_stale = stale_snipes.get(nft_raw)
                    if _is_cooled_down(
                        stale_snipes, nft_raw, cur_p_nano,
                        ts=ts, cooldown_s=cfg.stale_snipe_cooldown_s, drop_pct=cfg.price_drop_recheck_pct,
                    ):
                        continue
                    score = float(cand.get("rank_score") or 0.0)
                    if score < min_score:
                        continue
                    drv = cand["driver"]
                    if cfg.require_realistic_sales and (
                        drv.get("asking_above_recent_sales") or drv.get("backdrop_above_model_floor")
                    ):
                        continue
                    if sk_drop_info is not None:
                        sk_id, sk_nano, same_c = sk_drop_info
                        skip_drop_meta[nft_raw] = (sk_id, sk_nano)
                        if kind == "sale" and same_c:
                            _record_price_drop(
                                recent_drops,
                                nft_raw,
                                contract=cand.get("contract"),
                                old_nano=sk_nano,
                                new_nano=cur_p_nano,
                                ts=ts,
                                drop_pct=cfg.price_drop_recheck_pct,
                            )
                    if kind == "sale" and prev_stale is not None and nft_raw not in stale_snipes:
                        _, prev_stale_price = _cooldown_ts_and_price(prev_stale)
                        if prev_stale_price is not None and _price_dropped_enough(
                            cur_p_nano, prev_stale_price, drop_pct=cfg.price_drop_recheck_pct,
                        ):
                            _record_price_drop(
                                recent_drops,
                                nft_raw,
                                contract=cand.get("contract"),
                                old_nano=prev_stale_price,
                                new_nano=cur_p_nano,
                                ts=ts,
                                drop_pct=cfg.price_drop_recheck_pct,
                            )
                    shortlist.append(cand)
                    if len(shortlist) >= cfg.snipe_limit * 2:
                        break

                if kind == "sale" and cfg.verify_live_snipes and shortlist:
                    verified_triples = _verify_live_sale_candidates(
                        c, shortlist, reg,
                        ts=ts,
                        max_age_days=cfg.max_listing_age_days,
                        stale_snipes=stale_snipes,
                        errors=errors,
                        recent_price_drops=recent_drops,
                        price_drop_fresh_days=cfg.price_drop_fresh_days,
                    )
                elif kind == "auction" and cfg.verify_live_snipes and cfg.verify_live_auctions and shortlist:
                    verified_triples = _verify_live_auction_candidates(
                        c, shortlist, reg,
                        ts=ts,
                        errors=errors,
                        max_price_nano=max_nano,
                    )
                else:
                    verified_triples = [
                        (cand, None, ("Fragment" if not cand.get("contract") else None))
                        for cand in shortlist
                    ]

                picked = 0
                for cand, age_days, cand_mp in verified_triples:
                    if picked >= cfg.snipe_limit:
                        break
                    nft_raw = cand["nft"]
                    score = float(cand.get("rank_score") or 0.0)
                    centry = reg.collection(cand["collection_address"])
                    cname = centry.name if centry else cand["collection_address"]
                    slug = fragment_slug(centry.alias or centry.name) if (centry and centry.gift) else None
                    nft_eq = _friendly(nft_raw)
                    drv = cand["driver"]
                    liq = cand.get("collection_liquidity") or {}
                    tier = (liq.get("liquidity_tier") or "—").upper()
                    spd = liq.get("sales_per_day")
                    spd_txt = f" ~{spd}/дн" if spd is not None else ""
                    auc_txt = ""
                    hrs_left = None
                    cand_end_ts = valid_unix_ts(cand.get("auction_end_ts"))
                    if cand_end_ts:
                        hrs_left = round((cand_end_ts - ts) / 3600.0, 1)
                        auc_txt = f", до финала ~{hrs_left}ч"
                    live_p_nano = int(cand["price_nano"])
                    age_txt = f", возраст {age_days}д" if age_days is not None else ""
                    mp_txt = f" @{cand_mp}" if cand_mp else ""
                    drop_from_nano: int | None = None
                    drop_pct_val: float | None = None
                    recheck_skip_id: int | None = None
                    if sk_meta := skip_drop_meta.get(nft_raw):
                        sk_id, sk_nano = sk_meta
                        # Re-validate against LIVE verified price (live auction min_next or sale sd.nano!)
                        if not _price_dropped_enough(live_p_nano, sk_nano, drop_pct=cfg.price_drop_recheck_pct):
                            continue
                        recheck_skip_id = sk_id
                        drop_from_nano = sk_nano
                        drop_pct_val = round(float(Fraction(sk_nano - live_p_nano, sk_nano) * 100), 1)
                    elif kind == "sale" and (fresh_d := _has_fresh_price_drop(
                        recent_drops, nft_raw,
                        contract=cand.get("contract"),
                        live_price_nano=live_p_nano,
                        ts=ts,
                        fresh_days=cfg.price_drop_fresh_days,
                    )):
                        old_d = int(fresh_d.get("old_nano") or 0)
                        if old_d > live_p_nano > 0:
                            drop_from_nano = old_d
                            drop_pct_val = round(float(Fraction(old_d - live_p_nano, old_d) * 100), 1)
                    drop_txt = (
                        f", снижение с {_gram(drop_from_nano)} (−{drop_pct_val}%)"
                        if drop_from_nano is not None and drop_pct_val is not None else ""
                    )
                    msg = (
                        f"Новый снайп [{kind}{mp_txt}] {cname} #{cand.get('number') or '?'}: "
                        f"{_gram(cand['price_nano'])} GRAM (−{drv['discount_vs_next_pct']}% к 2-му {_gram(drv['next_lowest_nano'])}, "
                        f"score {score}, ликв. {tier}{spd_txt}{auc_txt}{age_txt}{drop_txt}) · NFT {nft_eq}"
                    )
                    ev_data = {
                        "number": cand.get("number"),
                        "price_gram": _gram(cand["price_nano"]),
                        "next_lowest_gram": _gram(drv["next_lowest_nano"]),
                        "discount_pct": drv["discount_vs_next_pct"],
                        "rank_score": score,
                        "driver": f"{drv['kind']}={drv['value']}",
                        "contract": _friendly(cand.get("contract")) if cand.get("contract") else nft_eq,
                        "marketplace": cand_mp,
                        "fragment_slug": slug,
                        "liquidity_tier": liq.get("liquidity_tier"),
                        "sales_per_day": spd,
                    }
                    if hrs_left is not None:
                        ev_data["auction_ends_in_hours"] = hrs_left
                    if age_days is not None:
                        ev_data["listing_age_days"] = age_days
                    if drop_from_nano is not None and drop_pct_val is not None:
                        ev_data["price_drop_from_gram"] = _gram(drop_from_nano)
                        ev_data["price_drop_pct"] = drop_pct_val
                    if recheck_skip_id is not None:
                        ev_data["recheck_after_skip_id"] = recheck_skip_id
                    events.append(MonitorEvent(
                        ev_kind, "action", msg,
                        nft=nft_eq, collection=cname,
                        data=ev_data,
                    ))
                    alerted[nft_raw] = {"ts": ts, "price_nano": int(cand["price_nano"])}
                    summary["snipes_found"] += 1
                    picked += 1

            # --- Check 5: Fixed-Sale Collection Floor Drop Tracking ---
            floor_evs = _check_floor_drops(s, reg, open_positions, state, cfg, ts=ts)
            if floor_evs:
                events.extend(floor_evs)

        # --- Check 6: Open Instant Sell (collection_bid) Kill-Switch & Live Fill Check ---
        summary["collection_bids_checked"] = len(col_bids)
        if col_bids:
            cb_evs, cb_settled = _check_collection_bids(c, j, s, reg, col_bids, cfg, ts=ts, errors=errors)
            if cb_evs:
                events.extend(cb_evs)
            summary["settled_count"] += cb_settled

        # --- Check 7: Auction Watchlist (two-phase anti-snipe entry window, zero cash lock) ---
        summary["watch_auctions_checked"] = len(watch_aucs)
        watch_alerted = state["watch_alerted"]
        for k in list(watch_alerted):
            if (ts - float(watch_alerted[k])) >= 3600.0:
                del watch_alerted[k]
        for pos in watch_aucs:
            did = pos["id"]
            caddr = pos.get("contract_address") or pos.get("asset_address")
            nft_addr = pos.get("asset_address") or caddr
            nft_eq = _friendly(nft_addr)
            coll = pos.get("collection") or "—"
            ce = reg.collection_by_name(coll) if coll != "—" else None
            slug = fragment_slug(ce.alias or ce.name) if (ce and ce.gift) else None
            planned_max_nano = int(round(Fraction(str(pos["entry_gram"])) * _UNIT))
            auc = _decode_auction_state(acc_states.get(caddr), reg)
            if auc is None:
                continue
            end_ts = auc["end_time"]
            has_end = bool(auc.get("has_valid_end_time"))
            if auc["canceled"] or auc["ended"] or auc["is_buy_now"] or (has_end and ts > end_ts + _AUCTION_END_GRACE_S):
                if cfg.auto_settle:
                    outc = "cancelled" if auc["canceled"] else "expired"
                    j.close_position(did, outcome=outc, actual_fee_gram=0, notes="Монитор: аукцион из Watchlist завершился без входа", now_ts=ts)
                    summary["settled_count"] += 1
                continue
            min_next = int(auc["min_next_nano"] or 0)
            if min_next > planned_max_nano:
                if cfg.auto_settle:
                    j.close_position(
                        did, outcome="outbid", actual_fee_gram=0,
                        notes=f"Монитор Watchlist: мин. ставка {_gram(min_next)} GRAM превысила план {_gram(planned_max_nano)} GRAM (кэш не морозился)",
                        now_ts=ts,
                    )
                    summary["settled_count"] += 1
                continue
            anti_s = int(auc.get("anti_snipe_sec") or 0)
            # Trigger just BEFORE the anti-snipe extension window: ~70m for Fragment 60m, ~10m for Getgems 5m
            window_s = max(600, anti_s + 600) if anti_s > 0 else 4200
            if has_end and end_ts > ts and (end_ts - ts) <= window_s and str(did) not in watch_alerted:
                mins = max(1, (end_ts - ts) // 60)
                anti_min = max(1, anti_s // 60) if anti_s > 0 else None
                mp = auc.get("marketplace") or pos.get("marketplace")
                strat = pos.get("strategy") or "auction_late"
                recheck_hint = (
                    "перепроверь живой Instant Sell бид (активен/слоты/срок) прямо перед ставкой!"
                    if strat == "auction_instant_arb"
                    else "пересчитай max_bid по свежему флору!"
                )
                events.append(MonitorEvent(
                    "WATCH_AUCTION_WINDOW", "critical",
                    f"Окно входа Watchlist #{did} ({coll}, {nft_eq}): до конца ~{mins} мин"
                    + (f" (антиснайп {anti_min} мин)" if anti_min else "")
                    + f", мин. ставка {_gram(min_next)} <= план {_gram(planned_max_nano)} GRAM — {recheck_hint}",
                    decision_id=did, nft=nft_eq, collection=coll,
                    data={
                        "minutes_left": mins,
                        "anti_snipe_min": anti_min,
                        "last_bid_gram": _gram(auc["last_bid_nano"]),
                        "min_next_gram": _gram(min_next),
                        "max_bid_gram": _gram(planned_max_nano),
                        "marketplace": mp,
                        "fragment_slug": slug,
                        "strategy": strat,
                    },
                ))
                watch_alerted[str(did)] = ts

        # --- Check 8: Synthetic Shadow Exit Signal (§3.1, PR #46) ---
        if cfg.check_synthetic_exits:
            completed_buy_ids = {
                ev.decision_id for ev in events
                if ev.kind in ("BUY_LISTING_SOLD", "BUY_LISTING_DELISTED") and ev.decision_id is not None
            }
            seen_complete_ids = set(state.get("buy_seen_complete") or ())
            open_buys_now = [
                p for p in j.list_decisions(status="open", action="buy", limit=None)
                if p["id"] not in completed_buy_ids and str(p["id"]) not in seen_complete_ids
            ]
            if open_buys_now:
                if s is None and isinstance(c, ToncenterClient):
                    try:
                        from mena_agent.tools.gifts.store import DEFAULT_PATH as _DEFAULT_GIFTS_PATH
                        if _DEFAULT_GIFTS_PATH.exists():
                            s = GiftStore()
                            own_store = True
                    except Exception:
                        s = None
                syn_evs = evaluate_synthetic_exits(
                    open_buys_now, s, reg, state=state, ts=ts,
                    client=c,
                    instant_sell_fn=instant_sell_fn,
                    trait_sales_fn=trait_sales_fn,
                    active_entry_listing_prices=active_entry_listing_prices,
                )
                if syn_evs:
                    events.extend(syn_evs)

        # --- Check 9: Time-Stop / Aging Inventory Alerts ---
        ts_alerted = state["timestop_alerted"]
        for k in list(ts_alerted):
            if (ts - float(ts_alerted[k])) >= 86400.0:
                del ts_alerted[k]
        _, stale_pos = j.strategy_analytics(now_ts=ts)
        for sp in stale_pos:
            key = f"{sp['id']}:{sp['stage']}"
            if key in ts_alerted:
                continue
            ts_alerted[key] = ts
            did = sp["id"]
            nft_eq = _friendly(sp.get("asset_address"))
            coll = sp.get("collection") or "—"
            ce = reg.collection_by_name(coll) if coll != "—" else None
            slug = fragment_slug(ce.alias or ce.name) if (ce and ce.gift) else None
            if sp["stage"] == "time_stop":
                events.append(MonitorEvent(
                    "POSITION_TIME_STOP", "action",
                    f"Time-Stop #{did} ({coll}, {sp['strategy']}): открыт {sp['age_days']}д (>= {sp['time_stop_days']}д) — "
                    f"вход {sp['entry_gram']} GRAM, цель {sp['target_exit_gram'] or '—'}: пора снижать цену к флору или выходить!",
                    decision_id=did, nft=nft_eq, collection=coll,
                    data={
                        "strategy": sp["strategy"],
                        "age_days": sp["age_days"],
                        "time_stop_days": sp["time_stop_days"],
                        "entry_gram": sp["entry_gram"],
                        "target_exit_gram": sp["target_exit_gram"],
                        "marketplace": sp.get("marketplace"),
                        "fragment_slug": slug,
                    },
                ))
            else:
                events.append(MonitorEvent(
                    "POSITION_MARKDOWN", "info",
                    f"Уценка #{did} ({coll}, {sp['strategy']}): открыт {sp['age_days']}д (>= {sp['markdown_days']}д) — "
                    f"вход {sp['entry_gram']} GRAM, стоит подрезать цель на 3–5% или отправить sell_offer",
                    decision_id=did, nft=nft_eq, collection=coll,
                    data=sp,
                ))

        _save_state(state_path, state)
    finally:
        if own_client:
            c.close()
        if own_journal:
            j.close()
        if own_store and s is not None:
            s.close()

    return summary


def format_report(res: dict) -> str:
    """Human-readable Russian summary of one watch cycle."""
    ar = res.get("auto_refresh")
    ar_txt = f"; автообновлено {ar['updated']}/{ar['stale_before']} за {ar['elapsed_s']} с" if ar and ar.get("updated") else ""
    pc = (ar or {}).get("price_changes") if isinstance(ar, dict) else None
    if pc and (pc.get("updated") or pc.get("removed")):
        ar_txt += f" (change_price: {pc['updated']} обн., {pc['dropped']} снижений)"
    cb_n = res.get("collection_bids_checked") or 0
    cb_txt = f", Instant Sell {cb_n}" if cb_n else ""
    wa_n = res.get("watch_auctions_checked") or 0
    wa_txt = f", Watchlist {wa_n}" if wa_n else ""
    lines = [
        f"Монитор Shadow Mode ({res['as_of']}): "
        f"проверено аукционов {res['bids_checked']}{wa_txt}, покупок {res['buys_checked']}, P2P {res['p2p_checked']}{cb_txt}; "
        f"событий {len(res['events'])}, авто-закрытий {res['settled_count']}, снайпов {res['snipes_found']}{ar_txt}"
    ]
    if not res["events"]:
        lines.append("  Изменений и новых сильных аномалий нет — Hermes не требуется.")
    else:
        for ev in res["events"]:
            tag = {"critical": "🔴", "action": "🟡", "info": "ℹ️"}.get(ev.severity, "•")
            lines.append(f"  {tag} [{ev.kind}] {ev.message}")
    for err in res.get("errors") or []:
        lines.append(f"  ⚠ Ошибка: {err}")
    return "\n".join(lines)
