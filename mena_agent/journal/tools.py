"""MCP-ready tool wrappers for the local Shadow Mode paper-trading journal (L1 + L2).

Every tool here writes ONLY to local SQLite (`paper_journal.sqlite`). Zero network calls,
zero blockchain transactions, zero signing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from mena_agent.ton.address import AddressError, to_friendly

from .store import ACTIONS, CONFIDENCES, LESSON_CATEGORIES, OUTCOMES, STRATEGIES, PaperJournal, _compact_decision

JOURNAL_TOOLS = (
    "paper_record_decision",
    "paper_close_position",
    "paper_portfolio_report",
    "paper_list_decisions",
    "paper_add_lesson",
    "paper_get_lessons",
)


@dataclass(frozen=True)
class JournalToolSpec:
    name: str
    description: str
    input_schema: dict
    read_only: bool
    handler: Callable[[dict], tuple[str, dict]]


def _summary_decision(d: dict) -> str:
    parts = [
        f"Бумажная запись #{d['id']} ({d['action']}, статус: {d['status']}): вход {d['entry_gram']} GRAM",
    ]
    if d.get("collection"):
        parts.append(f"коллекция: {d['collection']}")
    if d.get("marketplace"):
        parts.append(f"площадка: {d['marketplace']}")
    if d.get("target_exit_gram"):
        parts.append(f"цель выхода: {d['target_exit_gram']} GRAM")
    if d.get("available_cash_gram"):
        parts.append(f"свободно виртуально: {d['available_cash_gram']} GRAM")
    lines = ["; ".join(parts)]
    for w in d.get("warnings") or []:
        lines.append(f"  ⚠ {w}")
    return "\n".join(lines)


def _summary_close(d: dict) -> str:
    if d.get("settled_auction"):
        return (
            f"Аукцион #{d['id']} выигран → переведён в открытую покупку (buy): "
            f"факт. вход {d['entry_gram']} GRAM (возвращено в кэш {d.get('released_gram') or '0'} GRAM), "
            f"цель выхода {d.get('target_exit_gram') or '—'} GRAM; "
            f"свободно виртуально: {d.get('available_cash_gram')} GRAM"
        )
    if d.get("settled_collection_bid"):
        return (
            f"Instant Sell бид #{d['id']} исполнен → переведён в открытую покупку (buy): "
            f"вход {d['entry_gram']} GRAM (возвращено в кэш {d.get('released_gram') or '0'} GRAM), "
            f"цель выхода {d.get('target_exit_gram') or '—'} GRAM; "
            f"свободно виртуально: {d.get('available_cash_gram')} GRAM"
        )
    lines = [
        f"Бумажная позиция #{d['id']} закрыта ({d['outcome']}): "
        f"вход {d['entry_gram']} GRAM, выход {d.get('exit_gram') or '—'} GRAM, "
        f"комиссии {d.get('actual_fee_gram') or '0'} GRAM, PnL: {d.get('pnl_gram') or '0'} GRAM; "
        f"свободно виртуально: {d.get('available_cash_gram')} GRAM"
    ]
    return "\n".join(lines)


def _summary_report(rep: dict) -> str:
    c = rep["counts"]
    roi = f" ({rep['realized_roi_pct']})" if rep.get("realized_roi_pct") else ""
    wr = f", винрейт {rep['win_rate_pct']}" if rep.get("win_rate_pct") else ""
    lines = [
        "Бумажный портфель (Shadow Mode — без реальных средств):",
        f"  Стартовый банк: {rep['starting_bankroll_gram']} GRAM; капитал: {rep['virtual_equity_gram']} GRAM; "
        f"свободно: {rep['available_cash_gram']} GRAM; в открытых: {rep['reserved_in_open_gram']} GRAM",
        f"  Реализованный PnL: {rep['realized_pnl_gram']} GRAM{roi}; "
        f"открыто: {c['open']}, закрыто: {c['closed']} (плюс {c['wins']}, минус {c['losses']}, ноль {c['breakeven']}{wr}), "
        f"пропущено: {c['skipped']}; активных уроков L2: {c['active_lessons']}",
    ]
    if rep.get("mtm_equity_gram") and rep.get("mtm_priced_count"):
        tot_b = int(rep["mtm_priced_count"]) + int(rep.get("mtm_unpriced_count") or 0)
        lines.append(
            f"  Mark-to-Market (по фикс-флору, оценено {rep['mtm_priced_count']}/{tot_b} покупок): "
            f"нереализ. PnL {rep['unrealized_mtm_gram']} GRAM, MTM-капитал {rep['mtm_equity_gram']} GRAM"
        )
    for pos in rep.get("open_positions") or []:
        addr = pos.get("asset_address") or ""
        try:
            addr_disp = to_friendly(addr, bounceable=True) if addr else ""
        except AddressError:
            addr_disp = addr
        addr_kind = "коллекция" if pos["action"] == "collection_bid" else "NFT"
        tag = "WATCH" if pos["action"] == "watch_auction" else "OPEN"
        strat = pos.get("strategy") or ""
        strat_s = f" · {strat}" if strat else ""
        lines.append(
            f"  - [{tag} #{pos['id']}{strat_s}] {pos['action']} {pos['entry_gram']} GRAM"
            + (f" ({pos['collection']})" if pos.get("collection") else "")
            + (f" @ {pos['marketplace']}" if pos.get("marketplace") else "")
            + (f" цель {pos['target_exit_gram']} GRAM" if pos.get("target_exit_gram") else "")
            + (f" · {addr_kind} {addr_disp}" if addr_disp else "")
        )
    if rep.get("by_strategy"):
        lines.append("  Сравнение стратегий:")
        for st in rep["by_strategy"]:
            wr_s = f", WR {st['win_rate_pct']}" if st.get("win_rate_pct") else ""
            rpd_s = f", {st['roi_per_day_pct']:+.1f}%/дн" if st.get("roi_per_day_pct") is not None else ""
            stale_s = f", висяков {st['stale_open']}" if st.get("stale_open") else ""
            w_s = f", watch {st['watch_count']}" if st.get("watch_count") else ""
            stat_s = f" [{st['stat_note']}]" if st.get("stat_note") else ""
            lines.append(
                f"  - [{st['strategy']}] откр {st['open_count']}{w_s}, закр {st['closed_count']}, "
                f"резерв {st['reserved_gram']} GRAM, PnL {st['realized_pnl_gram']} GRAM{wr_s}{rpd_s}{stale_s}{stat_s}"
            )
    if stale := rep.get("stale_positions"):
        lines.append("  Висяки (уценка / Time-Stop):")
        for sp in stale[:10]:
            st_lbl = "TIME-STOP" if sp["stage"] == "time_stop" else "УЦЕНКА"
            lines.append(
                f"  - [{st_lbl} #{sp['id']} · {sp['strategy']}] {sp.get('collection') or '—'} "
                f"({sp['age_days']}д) вход {sp['entry_gram']} → цель {sp.get('target_exit_gram') or '—'} GRAM"
            )
    if skipped := rep.get("recent_skipped"):
        lines.append("  Недавно пропущенные (не перепроверять, если цена/статус не менялись):")
        for sk in skipped[:15]:
            addr = sk.get("asset_address") or ""
            try:
                addr_disp = to_friendly(addr, bounceable=True) if addr else ""
            except AddressError:
                addr_disp = addr
            lines.append(
                f"  - [SKIP #{sk['id']}] {addr_disp}"
                + (f" ({sk['collection']})" if sk.get("collection") else "")
                + f" {sk['entry_gram']} GRAM"
                + (f" @ {sk['marketplace']}" if sk.get("marketplace") else "")
            )
    return "\n".join(lines)


def _summary_lesson(ls: dict) -> str:
    scope = ls["collection"] or "общий"
    return f"Урок L2 #{ls['id']} [{ls['category']} · {ls['confidence']} · {scope}]: {ls['rule']} (основа L1: {ls['evidence_ids']})"


def _summary_lessons(items: list[dict]) -> str:
    if not items:
        return "Активных уроков L2 пока нет."
    return "Активные уроки L2:\n" + "\n".join(f"  - {_summary_lesson(x)}" for x in items)


_PLACEHOLDER_THESES = frozenset({"test", "skip", "ok", "none", "null", "n/a", "-", "пропуск"})
_RARE_PATTERN_WORDS = (
    "palindrome",
    "палиндром",
    "repdigit",
    "репдиджит",
    "single_digit",
    "double_digit",
    "#1–#9",
    "#1-#9",
    "#10–#99",
    "#10-#99",
)


def _validate_mcp_record_args(args: dict) -> None:
    """Guard MCP `paper_record_decision` against malformed LLM calls and strategy/ceiling bugs."""
    thesis = str(args.get("thesis") or "").strip()
    if len(thesis) < 15 or thesis.lower() in _PLACEHOLDER_THESES:
        raise ValueError(
            "thesis слишком короткий или заглушка: укажи конкретные факты (минимум 15 символов: цена, флор, ликвидность, причина)"
        )
    if not str(args.get("asset_address") or "").strip():
        raise ValueError("asset_address обязателен: укажи полный TON-адрес NFT (EQ…/UQ… или 0:…)")
    if not str(args.get("collection") or "").strip():
        raise ValueError("collection обязательна: укажи название коллекции (например, Hex Pots)")

    action = str(args.get("action") or "").strip()
    strategy = args.get("strategy")
    entry_raw = args.get("entry_gram")
    target_raw = args.get("target_exit_gram")
    if action == "watch_auction":
        if target_raw is None:
            raise ValueError("для watch_auction обязателен target_exit_gram (консервативный ориентир выхода)")
        try:
            e_val = float(entry_raw)
            t_val = float(target_raw)
        except (TypeError, ValueError):
            return
        if e_val <= 0:
            raise ValueError("для watch_auction укажи положительный entry_gram (жёсткий потолок max_bid)")
        if t_val <= e_val:
            raise ValueError(
                f"watch_auction: target_exit_gram ({target_raw}) должен быть строго выше потолка max_bid entry_gram ({entry_raw})"
            )
    elif action == "buy" and strategy == "fast_flip" and entry_raw is not None and target_raw is not None:
        try:
            e_val = float(entry_raw)
            t_val = float(target_raw)
        except (TypeError, ValueError):
            return
        if e_val > 0 and t_val >= e_val * 1.60:
            pct = round((t_val - e_val) / e_val * 100)
            raise ValueError(
                f"цель +{pct}% ({entry_raw} → {target_raw} GRAM) слишком велика для strategy='fast_flip' (+15–35%, Time-Stop 7д): "
                "используй strategy='rare_hold' или снизь target_exit_gram"
            )
        t_low = thesis.lower()
        if e_val > 0 and t_val >= e_val * 1.40 and any(w in t_low for w in _RARE_PATTERN_WORDS):
            raise ValueError(
                "редкий номер/паттерн с целью ≥ +40% относится к strategy='rare_hold' (21д), а не к 'fast_flip' (7д)"
            )


def _default_collection_floors() -> dict[str, int] | None:
    """Best-effort local read of live fixed collection floors from gifts.sqlite for MTM reporting."""
    try:
        from mena_agent.registry import load as load_registry
        from mena_agent.tools.gifts.store import DEFAULT_PATH as DEFAULT_GIFTS_PATH
        from mena_agent.tools.gifts.store import GiftStore

        if not DEFAULT_GIFTS_PATH.exists():
            return None
        reg = load_registry()
        with GiftStore(DEFAULT_GIFTS_PATH) as store:
            raw_floors = store.fixed_collection_floors()
        out: dict[str, int] = {}
        for addr, info in raw_floors.items():
            fl = int(info.get("floor_nano") or 0)
            if fl <= 0:
                continue
            out[addr.lower()] = fl
            ce = reg.collection(addr)
            if ce and ce.name:
                out[ce.name.strip().lower()] = fl
            if ce and ce.alias:
                out[ce.alias.strip().lower()] = fl
        return out or None
    except Exception:
        return None


def build_journal_tools(
    journal: PaperJournal,
    *,
    floor_provider: Callable[[], dict[str, int] | None] | None = None,
) -> dict[str, JournalToolSpec]:
    """Bind the Shadow Mode paper-trading journal tools to a PaperJournal instance."""

    def h_record(args: dict) -> tuple[str, dict]:
        _validate_mcp_record_args(args)
        d = journal.record_decision(
            action=args["action"],
            entry_gram=args["entry_gram"],
            thesis=args["thesis"],
            asset_address=args.get("asset_address"),
            collection=args.get("collection"),
            marketplace=args.get("marketplace"),
            contract_address=args.get("contract_address"),
            target_exit_gram=args.get("target_exit_gram"),
            est_fee_gram=args["est_fee_gram"] if args.get("est_fee_gram") is not None else 0,
            offer_checked=bool(args.get("offer_checked", False)),
            signals=args.get("signals"),
            strategy=args.get("strategy"),
            enforce_risk_caps=True,
        )
        return _summary_decision(d), d

    def h_close(args: dict) -> tuple[str, dict]:
        d = journal.close_position(
            int(args["decision_id"]),
            outcome=args["outcome"],
            exit_gram=args.get("exit_gram"),
            actual_entry_gram=args.get("actual_entry_gram"),
            actual_fee_gram=args.get("actual_fee_gram"),
            asset_address=args.get("asset_address"),
            notes=args.get("notes"),
        )
        return _summary_close(d), d

    def h_report(_args: dict) -> tuple[str, dict]:
        floors = floor_provider() if floor_provider is not None else _default_collection_floors()
        rep = journal.portfolio_report(compact=True, floor_by_collection=floors)
        return _summary_report(rep), rep

    def h_list(args: dict) -> tuple[str, dict]:
        full = bool(args.get("include_full_thesis", False))
        items = journal.list_decisions(
            status=args.get("status"),
            action=args.get("action"),
            strategy=args.get("strategy"),
            collection=args.get("collection"),
            decision_id=int(args["decision_id"]) if args.get("decision_id") is not None else None,
            limit=int(args.get("limit") or 30),
        )
        out_items = items if full else [_compact_decision(x, thesis_max=160) for x in items]
        if not out_items:
            return "Записей L1 по заданному фильтру не найдено.", {"decisions": [], "count": 0}
        lines = [f"Записи журнала L1 (найдено {len(out_items)}):"]
        for d in out_items:
            addr = d.get("asset_address") or ""
            try:
                addr_disp = to_friendly(addr, bounceable=True) if addr else ""
            except AddressError:
                addr_disp = addr
            th = d.get("thesis") if full else d.get("thesis_short")
            lines.append(
                f"  - [#{d['id']} · {d['status']} · {d['action']} · {d['strategy']}] "
                f"{d.get('collection') or '—'} @ {d.get('marketplace') or '—'} "
                f"вход {d['entry_gram']} → цель {d.get('target_exit_gram') or '—'} GRAM"
                + (f" · {addr_disp}" if addr_disp else "")
                + (f" | {th}" if th else "")
            )
        return "\n".join(lines), {"decisions": out_items, "count": len(out_items)}

    def h_add_lesson(args: dict) -> tuple[str, dict]:
        ls = journal.add_lesson(
            category=args["category"],
            rule=args["rule"],
            evidence_ids=args.get("evidence_ids"),
            collection=args.get("collection"),
            confidence=args.get("confidence") or "hypothesis",
            lesson_id=args.get("lesson_id"),
        )
        return _summary_lesson(ls), ls

    def h_get_lessons(args: dict) -> tuple[str, dict]:
        items = journal.get_lessons(
            category=args.get("category"),
            collection=args.get("collection"),
            include_retired=bool(args.get("include_retired", False)),
            limit=int(args.get("limit") or 20),
        )
        return _summary_lessons(items), {"lessons": items, "count": len(items)}

    specs = [
        JournalToolSpec(
            name="paper_record_decision",
            description=(
                "Записать бумажное торговое решение (Shadow Mode, L1) в локальный SQLite-журнал БЕЗ отправки "
                "транзакций в блокчейн. Используй после анализа рынка и проверки ton_check_offer, чтобы "
                "эмулировать покупку (buy), ставку на аукционе с жёстким потолком max_bid (bid, entry_gram=max_bid), "
                "наблюдение за аукционом без заморозки кэша до финального окна (watch_auction, entry_gram=плановый max_bid), "
                "оффер на покупку одного NFT (make_offer), коллекционный Instant Sell бид на коллекцию (collection_bid, "
                "asset_address=адрес коллекции, entry_gram=цена бида не выше max_safe_bid), P2P-обмен (swap), выставление (list_for_sale), "
                "проактивное предложение продажи/обмена целевому покупателю (sell_offer) или отказ (skip) с точной ценой в GRAM, стратегией и тезисом."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": list(ACTIONS), "description": "buy | bid | watch_auction | make_offer | collection_bid | swap | list_for_sale | sell_offer | skip"},
                    "strategy": {"type": ["string", "null"], "enum": [*STRATEGIES, None], "description": "Тег стратегии: fast_flip | rare_hold | auction_late | auction_instant_arb | instant_sell | p2p_arb (если null — определится автоматически)."},
                    "entry_gram": {"type": "number", "description": "Сумма входа (для bid/watch_auction — жёсткий потолок max_bid) или оценки в GRAM (> 0 для активных сделок, >= 0 для skip)."},
                    "thesis": {"type": "string", "description": "Короткое обоснование решения на основе данных TON-тулзов (минимум 15 символов)."},
                    "asset_address": {"type": "string", "description": "Обязательный полный TON-адрес NFT/подарка (или коллекции для collection_bid): EQ…/UQ… или 0:…."},
                    "collection": {"type": "string", "description": "Обязательное название коллекции (например, Hex Pots)."},
                    "marketplace": {"type": ["string", "null"], "description": "Площадка (Getgems, Marketapp, Fragment, Mena) или null."},
                    "contract_address": {"type": ["string", "null"], "description": "Адрес контракта сделки или null."},
                    "target_exit_gram": {"type": ["number", "null"], "description": "Целевая цена продажи в GRAM или null."},
                    "est_fee_gram": {"type": ["number", "null"], "description": "Ожидаемые комиссии/роялти в GRAM (по умолчанию 0)."},
                    "offer_checked": {"type": "boolean", "description": "True только если перед записью вызван ton_check_offer."},
                    "signals": {"type": ["array", "null"], "items": {"type": "string"}, "description": "Замеченные сигналы риска."},
                },
                "required": ["action", "entry_gram", "thesis", "asset_address", "collection"],
                "additionalProperties": False,
            },
            read_only=False,
            handler=h_record,
        ),
        JournalToolSpec(
            name="paper_close_position",
            description=(
                "Закрыть открытую бумажную позицию L1 по её ID (или перевести выигранный аукцион в открытую покупку buy), "
                "зафиксировать реальный рыночный исход (sold / bid_won / filled / outbid / offer_accepted / offer_rejected / expired / "
                "cancelled / mark_to_market) и точно посчитать бумажный PnL в GRAM кодом. "
                "ВАЖНО для bid_won и filled: если аукцион выигран или collection_bid исполнен и NFT ещё НЕ перепродан — передай "
                "actual_entry_gram=<факт. цена входа> и exit_gram=null (позиция станет open buy, а остаток кэша вернётся; "
                "НИКОГДА не передавай цену входа в exit_gram!)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "decision_id": {"type": "integer", "description": "ID открытой записи из paper_record_decision."},
                    "outcome": {"type": "string", "enum": list(OUTCOMES)},
                    "exit_gram": {"type": ["number", "null"], "description": "Фактическая цена перепродажи/выхода в GRAM (для bid_won без перепродажи — null)."},
                    "actual_entry_gram": {"type": ["number", "null"], "description": "Для bid_won: фактическая цена выигрыша аукциона в GRAM (<= max_bid)."},
                    "actual_fee_gram": {"type": ["number", "null"], "description": "Фактические комиссии/роялти в GRAM (если null — берутся est_fee)."},
                    "asset_address": {"type": ["string", "null"], "description": "Для outcome='filled' (collection_bid -> buy): полный адрес конкретного полученного NFT (EQ…/0:…), если известен."},
                    "notes": {"type": ["string", "null"], "description": "Комментарий к исходу сделки."},
                },
                "required": ["decision_id", "outcome"],
                "additionalProperties": False,
            },
            read_only=False,
            handler=h_close,
        ),
        JournalToolSpec(
            name="paper_portfolio_report",
            description=(
                "Компактный отчёт по бумажному портфелю (Shadow Mode): виртуальный баланс GRAM, ВСЕ открытые "
                "позиции (без обрезки до 15), рейтинг стратегий (ROI/день), висяки по Time-Stop, недавние "
                "закрытые и пропущенные сделки. Для полного текста тезиса конкретной записи используй paper_list_decisions."
            ),
            input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            read_only=True,
            handler=h_report,
        ),
        JournalToolSpec(
            name="paper_list_decisions",
            description=(
                "Просмотреть записи бумажного журнала L1 с фильтрами (status, action, strategy, collection, decision_id). "
                "По умолчанию возвращает компактные карточки; передай include_full_thesis=true, чтобы прочитать полный тезис "
                "конкретной сделки. Только чтение."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "status": {"type": ["string", "null"], "enum": ["open", "closed", "skipped", None]},
                    "action": {"type": ["string", "null"], "enum": [*ACTIONS, None]},
                    "strategy": {"type": ["string", "null"], "enum": [*STRATEGIES, None]},
                    "collection": {"type": ["string", "null"]},
                    "decision_id": {"type": ["integer", "null"], "description": "Точный ID записи L1."},
                    "limit": {"type": ["integer", "null"], "description": "Максимум записей (по умолчанию 30, до 500)."},
                    "include_full_thesis": {"type": ["boolean", "null"], "description": "True — вернуть полный текст thesis."},
                },
                "required": [],
                "additionalProperties": False,
            },
            read_only=True,
            handler=h_list,
        ),
        JournalToolSpec(
            name="paper_add_lesson",
            description=(
                "Записать или обновить урок/правило опыта (L2) на основе закрытых бумажных сделок L1 "
                "(категория, коллекция, формулировка правила, ID подтверждающих сделок, статус уверенности)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "category": {"type": "string", "enum": list(LESSON_CATEGORIES)},
                    "rule": {"type": "string", "description": "Короткое проверяемое правило трейдера."},
                    "evidence_ids": {"type": ["array", "null"], "items": {"type": "integer"}, "description": "Список ID записей L1."},
                    "collection": {"type": ["string", "null"], "description": "Конкретная коллекция или null (общее правило)."},
                    "confidence": {"type": ["string", "null"], "enum": [*CONFIDENCES, None]},
                    "lesson_id": {"type": ["integer", "null"], "description": "Если указан — обновить существующий урок L2."},
                },
                "required": ["category", "rule"],
                "additionalProperties": False,
            },
            read_only=False,
            handler=h_add_lesson,
        ),
        JournalToolSpec(
            name="paper_get_lessons",
            description=(
                "Прочитать активные уроки опыта (L2) перед принятием нового торгового решения. "
                "Фильтруется по категории и коллекции. Только чтение."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "category": {"type": ["string", "null"], "enum": [*LESSON_CATEGORIES, None]},
                    "collection": {"type": ["string", "null"], "description": "Вернёт общие уроки и уроки этой коллекции."},
                    "include_retired": {"type": ["boolean", "null"]},
                    "limit": {"type": ["integer", "null"]},
                },
                "required": [],
                "additionalProperties": False,
            },
            read_only=True,
            handler=h_get_lessons,
        ),
    ]
    return {s.name: s for s in specs}
