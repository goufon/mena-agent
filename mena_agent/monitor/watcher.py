"""Deterministic Shadow Mode watcher for open TON positions & 122-collection market anomalies.

Strictly read-only against the TON blockchain (only local SQLite journal + monitor cache writes).
Uses batched `/accountStates` and `/nft/items` calls so checking 25+ open positions costs 2-3 HTTP
requests and zero LLM tokens. Only wakes an LLM when actionable events fire (opt-in).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Callable

from mena_agent.chain import auction_data, fragment_data, sale_data, toncenter as tc
from mena_agent.chain.bundle_fetch import batched, raw_upper
from mena_agent.chain.units import GRAM, GRAM_DECIMALS, fmt, iso_time
from mena_agent.journal import PaperJournal
from mena_agent.registry import Registry, load as load_registry
from mena_agent.ton.address import AddressError, to_friendly
from mena_agent.ton.toncenter import ToncenterClient, ToncenterError
from mena_agent.tools.gifts.store import GiftStore
from mena_agent.tools.nft_history import get_nft_history

_CACHE_DIR = Path(__file__).resolve().parents[2] / ".cache"
DEFAULT_STATE_PATH = _CACHE_DIR / "monitor_state.json"
DEFAULT_EVENTS_PATH = _CACHE_DIR / "monitor_events.jsonl"
_UNIT = 10**GRAM_DECIMALS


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
    if path is None or not path.exists():
        return {"p2p_owners": {}, "alerted_snipes": {}, "buy_seen_complete": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("p2p_owners", {})
            data.setdefault("alerted_snipes", {})
            data.setdefault("buy_seen_complete", {})
            return data
    except (OSError, ValueError):
        pass
    return {"p2p_owners": {}, "alerted_snipes": {}, "buy_seen_complete": {}}


def _save_state(path: Path | None, state: dict) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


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
        return {
            "kind": "fragment",
            "active": bool(td.has_auction),
            "ended": not td.has_auction,
            "canceled": False,
            "last_bid_nano": int(td.last_bid_nano or 0),
            "min_bid_nano": int(td.min_bid_nano or 0),
            "max_bid_nano": int(td.max_bid_nano or 0),
            "end_time": int(td.end_time or 0),
            "last_bidder": td.last_bidder,
        }
    if cc.type == "auction" and cc.version in auction_data.VERSIONS:
        ad = auction_data.details(state["data_boc"], cc.version)
        if ad is None or ad.is_jetton_mode:
            return None
        return {
            "kind": "auction",
            "active": bool(ad.activated and not ad.ended and not ad.canceled),
            "ended": bool(ad.ended),
            "canceled": bool(ad.canceled),
            "last_bid_nano": int(ad.last_bid_nano or 0),
            "min_bid_nano": int(ad.min_bid_nano or 0),
            "max_bid_nano": int(ad.max_bid_nano or 0),
            "end_time": int(ad.end_time or 0),
            "last_bidder": ad.last_bidder,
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
                    "on_sale": bool(item.get("on_sale") or item.get("sale_contract_address")),
                    "sale_contract": tc.raw(item.get("sale_contract_address")),
                }
    return out


def run_watch_cycle(
    *,
    client: ToncenterClient | None = None,
    journal: PaperJournal | None = None,
    store: GiftStore | None = None,
    registry: Registry | None = None,
    config: MonitorConfig | None = None,
    state_path: Path | None = DEFAULT_STATE_PATH,
    history_fn: Callable = get_nft_history,
    now: Callable[[], float] = time.time,
) -> dict:
    """Run one deterministic read-only monitoring pass over open paper positions and (optionally) the 122-collection market."""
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
        open_positions = j.list_decisions(status="open", limit=100)
        bids = [p for p in open_positions if p["action"] == "bid" and (p.get("contract_address") or p.get("asset_address"))]
        buys = [p for p in open_positions if p["action"] == "buy" and p.get("contract_address")]
        p2ps = [p for p in open_positions if p["action"] in ("make_offer", "swap", "sell_offer") and p.get("asset_address")]

        # 1. Single batched /accountStates for ALL open bids + open fixed buys
        contracts_needed = [p.get("contract_address") or p.get("asset_address") for p in bids] + [
            p["contract_address"] for p in buys
        ]
        acc_states = _fetch_account_states(c, contracts_needed, errors)

        # --- Check 1: Open Auctions (bid) ---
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
            if auc["canceled"]:
                msg = f"Аукцион #{did} ({coll}, {nft_eq}) отменён продавцом"
                if cfg.auto_settle:
                    j.close_position(did, outcome="cancelled", actual_fee_gram=0, notes="Монитор: аукцион отменён продавцом", now_ts=ts)
                    summary["settled_count"] += 1
                    msg += " [закрыт: cancelled]"
                events.append(MonitorEvent("AUCTION_CANCELED", "info", msg, decision_id=did, nft=nft_eq, collection=coll))
                continue

            if auc["ended"] or (end_ts > 0 and ts > end_ts):
                # Auction finished on-chain -> inspect real final sale price via ton_nft_history
                hist = None
                try:
                    hist = history_fn(nft_addr, response_format="concise", client=c)
                except Exception as exc:
                    errors.append(f"nft_history(#{did}): {exc}")
                win_nano, win_time, win_mp = _extract_last_gram_sale(hist)
                if win_nano is None and auc["last_bid_nano"] > 0:
                    win_nano = auc["last_bid_nano"]
                if win_nano is None:
                    events.append(MonitorEvent(
                        "AUCTION_ENDED_NO_SALE", "info",
                        f"Аукцион #{did} ({coll}, {nft_eq}) завершился без видимой продажи в GRAM",
                        decision_id=did, nft=nft_eq, collection=coll,
                    ))
                    continue

                if win_nano > max_bid_nano:
                    msg = (
                        f"Аукцион #{did} ({coll}, {nft_eq}) закрылся за {_gram(win_nano)} GRAM "
                        f"> наш потолок {_gram(max_bid_nano)} GRAM (outbid)"
                    )
                    if cfg.auto_settle:
                        j.close_position(
                            did, outcome="outbid", actual_fee_gram=0,
                            notes=f"Монитор: реальная цена закрытия {_gram(win_nano)} GRAM > потолка {_gram(max_bid_nano)} GRAM",
                            now_ts=ts,
                        )
                        summary["settled_count"] += 1
                        msg += " [закрыт: outbid, кэш возвращён]"
                    events.append(MonitorEvent(
                        "AUCTION_OUTBID", "action", msg,
                        decision_id=did, nft=nft_eq, collection=coll,
                        data={"final_gram": _gram(win_nano), "max_bid_gram": _gram(max_bid_nano), "time": win_time, "auto_settled": cfg.auto_settle},
                    ))
                else:
                    msg = (
                        f"Аукцион #{did} ({coll}, {nft_eq}) выигран за {_gram(win_nano)} GRAM "
                        f"(<= потолок {_gram(max_bid_nano)} GRAM)"
                    )
                    released = "0"
                    if cfg.auto_settle:
                        settled = j.close_position(
                            did, outcome="bid_won", actual_entry_gram=Fraction(win_nano, _UNIT),
                            notes=f"Монитор: аукцион закрылся {win_time or ts_iso} за {_gram(win_nano)} GRAM ({win_mp or 'Fragment'})",
                            now_ts=ts,
                        )
                        summary["settled_count"] += 1
                        released = settled.get("released_gram") or "0"
                        msg += f" [переведён в buy, возвращено в кэш {released} GRAM]"
                    events.append(MonitorEvent(
                        "AUCTION_WON", "action", msg,
                        decision_id=did, nft=nft_eq, collection=coll,
                        data={"win_gram": _gram(win_nano), "max_bid_gram": _gram(max_bid_nano), "released_gram": released, "time": win_time, "auto_settled": cfg.auto_settle},
                    ))
                continue

            # Still active: check live outbid or ending soon
            min_next = auc["min_bid_nano"] or auc["last_bid_nano"]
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
            elif end_ts > ts and (end_ts - ts) <= cfg.ending_soon_minutes * 60:
                mins = max(1, (end_ts - ts) // 60)
                events.append(MonitorEvent(
                    "AUCTION_ENDING_SOON", "critical",
                    f"Аукцион #{did} ({coll}, {nft_eq}) заканчивается через ~{mins} мин! "
                    f"Текущая {_gram(auc['last_bid_nano'])}, мин. след. {_gram(min_next)} GRAM <= потолок {_gram(max_bid_nano)} GRAM",
                    decision_id=did, nft=nft_eq, collection=coll,
                    data={"minutes_left": mins, "last_bid_gram": _gram(auc["last_bid_nano"]), "min_next_gram": _gram(min_next), "max_bid_gram": _gram(max_bid_nano)},
                ))

        # --- Check 2: Open Fixed Buys (buy) ---
        seen_complete = state["buy_seen_complete"]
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
            if not cc or cc.type != "fixprice_sale" or cc.version not in sale_data.VERSIONS:
                continue
            sd = sale_data.details(st["data_boc"], cc.version)
            if sd is None or not sd.complete:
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
            if last_sale_nano is not None:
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
                    f"Лот по позиции #{did} ({coll}, {nft_eq}) снят с продажи без видимой сделки в GRAM",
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

        # --- Check 4: Whole-Market 122-Collection Anomaly Snipe Scan ---
        if cfg.scan_market and s is not None:
            if cfg.refresh_stale:
                try:
                    summary["auto_refresh"] = s.refresh_stale_listings(
                        c, reg, ttl_s=cfg.refresh_ttl_s, budget_s=cfg.refresh_budget_s, now=now,
                    )
                except Exception as exc:
                    errors.append(f"refresh_stale: {exc}")

            rep = j.portfolio_report()
            ignore_nfts = {p["asset_address"] for p in open_positions if p.get("asset_address")}
            ignore_nfts |= {sk["asset_address"] for sk in (rep.get("recent_skipped") or []) if sk.get("asset_address")}
            alerted = state["alerted_snipes"]
            # Drop expired alert cooldown entries
            for k in list(alerted):
                if (ts - float(alerted[k])) >= cfg.alert_cooldown_s:
                    del alerted[k]

            max_nano = int(round(Fraction(str(cfg.max_price_gram)) * _UNIT))
            for kind, min_score, max_hrs, ev_kind in (
                ("sale", cfg.min_sale_score, None, "NEW_SNIPE_SALE"),
                ("auction", cfg.min_auction_score, cfg.max_auction_hours, "NEW_SNIPE_AUCTION"),
            ):
                scan = s.scan_underpriced(
                    deal_kind=kind,
                    max_price_nano=max_nano,
                    max_auction_hours=max_hrs,
                    driver="auto",
                    limit=cfg.snipe_limit * 3,
                    now=now,
                )
                picked = 0
                for cand in scan.get("items") or []:
                    if picked >= cfg.snipe_limit:
                        break
                    nft_raw = cand["nft"]
                    if nft_raw in ignore_nfts or nft_raw in alerted:
                        continue
                    score = float(cand.get("rank_score") or 0.0)
                    if score < min_score:
                        continue
                    centry = reg.collection(cand["collection_address"])
                    cname = centry.name if centry else cand["collection_address"]
                    nft_eq = _friendly(nft_raw)
                    drv = cand["driver"]
                    liq = cand.get("collection_liquidity") or {}
                    tier = (liq.get("liquidity_tier") or "—").upper()
                    spd = liq.get("sales_per_day")
                    spd_txt = f" ~{spd}/дн" if spd is not None else ""
                    auc_txt = ""
                    hrs_left = None
                    if cand.get("auction_end_ts"):
                        hrs_left = round((int(cand["auction_end_ts"]) - ts) / 3600.0, 1)
                        auc_txt = f", до финала ~{hrs_left}ч"
                    msg = (
                        f"Новый снайп [{kind}] {cname} #{cand.get('number') or '?'}: "
                        f"{_gram(cand['price_nano'])} GRAM (−{drv['discount_vs_next_pct']}% к 2-му {_gram(drv['next_lowest_nano'])}, "
                        f"score {score}, ликв. {tier}{spd_txt}{auc_txt}) · NFT {nft_eq}"
                    )
                    events.append(MonitorEvent(
                        ev_kind, "action", msg,
                        nft=nft_eq, collection=cname,
                        data={
                            "number": cand.get("number"),
                            "price_gram": _gram(cand["price_nano"]),
                            "next_lowest_gram": _gram(drv["next_lowest_nano"]),
                            "discount_pct": drv["discount_vs_next_pct"],
                            "rank_score": score,
                            "driver": f"{drv['kind']}={drv['value']}",
                            "contract": _friendly(cand.get("contract")) if cand.get("contract") else nft_eq,
                            "liquidity_tier": liq.get("liquidity_tier"),
                            "sales_per_day": spd,
                            **({"auction_ends_in_hours": hrs_left} if hrs_left is not None else {}),
                        },
                    ))
                    alerted[nft_raw] = ts
                    summary["snipes_found"] += 1
                    picked += 1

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
    lines = [
        f"Монитор Shadow Mode ({res['as_of']}): "
        f"проверено аукционов {res['bids_checked']}, покупок {res['buys_checked']}, P2P {res['p2p_checked']}; "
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
