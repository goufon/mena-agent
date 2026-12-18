"""Fact card: what code prints above the model's answer (spec 03, fact card).

Every number comes from `totals` or another field computed by code; every address
goes through the label table. The model explains, it does not copy: copied numbers
and addresses were where its mistakes were («92 выставления» instead of 9, an
address with a Cyrillic «е»). Text written by the NFT owner is quoted and marked.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # the agent package imports this module: no runtime import back
    from mena_agent.agent.labels import Labels

MAX_NAME = 60
RECENT_SALES = 3


def _yes(value) -> str:
    return {True: "да", False: "нет"}.get(value, "не определить")


def _times(n: int) -> str:
    return "раза" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "раз"


_ADDRESS_IN_TEXT = re.compile(r"-?\d:[0-9a-fA-F]{64}")
_LAST_HOLDER_RE = re.compile(r"последний получатель по истории (\S+) != текущий владелец (\S+)")


def _in_words(violation: str, labels: Labels, trap: bool = False) -> str:
    """An invariant violation for a person: labels instead of addresses, words instead of «!=»."""
    m = _LAST_HOLDER_RE.fullmatch(violation)
    if m:
        why = ("так работает ловушка: передача записана, но не сработала" if trap
               else "что верно, по этим данным сказать нельзя")
        return f"по истории NFT ушёл к {labels.tag(m.group(1))}, а сейчас им владеет {labels.tag(m.group(2))}; {why}"
    return _ADDRESS_IN_TEXT.sub(lambda a: labels.tag(a.group()), violation).replace(" != ", " ≠ ")


def _sales(n: int) -> str:
    return f"{n} продаже" if n % 10 == 1 and n % 100 != 11 else f"{n} продажам"


def _price(sale: dict, labels: Labels) -> str:
    """A jetton is named by its master address through the label table: its symbol is the issuer's text."""
    parts = []
    for p in sale.get("payment") or []:
        unit = "GRAM" if p.get("currency") == "GRAM" else f"жетон {labels.tag(p.get('currency'))}"
        parts.append(("до " if not p.get("exact") else "") + f"{p.get('value')} {unit}")
    return " + ".join(parts) or "цена не видна"


def _date(iso: str | None) -> str:
    return (iso or "—")[:10]


def _owner_text(block: dict | None) -> str | None:
    text = (block or {}).get("text")
    if not text:
        return None
    return "«" + (text if len(text) <= MAX_NAME else text[:MAX_NAME] + "…") + "»"


def _signals(signals: dict, labels: Labels) -> list[str]:
    out = []
    circular = signals.get("circular_ownership") or {}
    if circular.get("detected"):
        for w in circular.get("wallets_that_got_it_back") or []:
            out.append(f"вернулся к {labels.tag(w['wallet'])} {w['times']} {_times(w['times'])}")
    if _count(signals.get("no_royalty_purchases")):
        out.append(f"покупок без роялти: {_count(signals['no_royalty_purchases'])}")
    if _count(signals.get("escrow_foreign_supervisor")):
        out.append(f"эскроу с чужим супервизором: {_count(signals['escrow_foreign_supervisor'])}")
    if (signals.get("nft_trap") or {}).get("detected"):
        out.append("NFT-ловушка (подробности выше)")
    instructions = signals.get("instructions_in_owner_text") or {}
    if instructions.get("detected"):
        out.append("текст владельца похож на команду агенту: " + ", ".join(instructions.get("where") or []))
    return out


def card(result: dict, labels: Labels) -> list[str]:
    if not result.get("address"):
        return ["Инструмент не дал данных: " + "; ".join(result.get("errors") or ["причина неизвестна"])]
    state = "данные полные" if result.get("complete") else "ДАННЫЕ НЕПОЛНЫЕ"
    fetched = (result.get("as_of") or {}).get("fetched_at") or "—"
    lines = [f"NFT {labels.tag(result['address'])} — {state}, на {fetched}"]
    trap = (result.get("signals") or {}).get("nft_trap") or {}
    if trap.get("detected"):
        taken = ", ".join(f"{labels.tag(f['address'])} ({f['gram']} GRAM)" for f in trap.get("funds_taken_by") or [])
        lines.append("  ⚠ NFT-ловушка: передача не срабатывает — NFT остаётся у владельца"
                     + (f", а приложенные GRAM забрал {taken}" if taken else "") + ". Не отправляй его и не прикладывай GRAM")
    for violation in result.get("invariant_violations") or []:
        lines.append("  ⚠ данные расходятся: " + _in_words(violation, labels, trap=bool(trap.get("detected"))))

    untrusted = result.get("untrusted") or {}
    if name := _owner_text(untrusted.get("name")):
        lines.append(f"  Имя (пишет владелец NFT): {name}")
    coll = result.get("collection") or {}
    if coll.get("address"):
        named = _owner_text(untrusted.get("collection_name"))
        registry = f"да, {coll['registry_name']}" if coll.get("in_our_registry") else "нет"
        lines.append(f"  Коллекция {labels.tag(coll['address'])}" + (f" {named}" if named else "")
                     + f": в нашем реестре — {registry}; NFT выпущен ею — {_yes(coll.get('issued_by_collection'))}")
    if coll.get("name_mismatch"):
        lines.append("  ⚠ имя коллекции совпадает с проверенной из реестра, а адрес нет — признак подделки")
    if coll.get("issued_by_collection") is False:
        lines.append("  ⚠ коллекция не признаёт этот NFT своим — признак подделки")
    if (coll.get("third_party_flags") or {}).get("toncenter_is_scam"):
        lines.append("  ⚠ Toncenter помечает как скам (чужое мнение, не наш вывод)")
    owner = result.get("owner") or {}
    if result.get("burned"):
        lines.append("  NFT сожжён: владельца нет")
    elif owner.get("address"):
        kind = {True: "кошелёк", False: "контракт"}.get(owner.get("is_wallet"), "тип не определить")
        line = f"  Владелец сейчас: {labels.tag(owner['address'])} ({kind}), выставлен на продажу — {_yes(owner.get('on_sale'))}"
        if owner.get("sale_price_gram"):
            mkt = f" ({owner['sale_marketplace']})" if owner.get("sale_marketplace") else ""
            line += f" за {owner['sale_price_gram']} GRAM{mkt}"
        if owner.get("on_sale"):
            as_of = result.get("as_of") or {}
            if as_of.get("last_action_time") and as_of.get("fetched_at"):
                try:
                    from datetime import datetime
                    d_last = datetime.fromisoformat(as_of["last_action_time"].replace("Z", "+00:00"))
                    d_now = datetime.fromisoformat(as_of["fetched_at"].replace("Z", "+00:00"))
                    age_days = max(0, int((d_now - d_last).total_seconds() // 86400))
                    line += f", висит ~{age_days} дн (с {as_of['last_action_time'][:10]})"
                except ValueError:
                    pass
        if owner.get("real_owner"):
            line += f"; настоящий владелец {labels.tag(owner['real_owner'])}"
        lines.append(line)
    mint = result.get("mint") or {}
    if mint.get("time") or mint.get("minted_to"):
        line = f"  Выпущен: {_date(mint.get('time'))}"
        if mint.get("minted_to") and mint["minted_to"] != coll.get("address"):
            line += f", выпущен на {labels.tag(mint['minted_to'])}"
        line += f"; первый кошелёк-владелец {labels.tag(mint.get('first_wallet'))}" if mint.get("first_wallet") \
            else "; первый кошелёк-владелец не определён"
        lines.append(line)

    t = result.get("totals")
    if t:
        lines.append(f"  Передач: {t['transfers']} · владельцев: {t['owners']}")
        lines.append(f"  Продажи: {t['sales']} (точная цена в GRAM: {t['sales_with_exact_gram_price']}, "
                     f"примерная в GRAM: {t['sales_with_approximate_gram']}, за жетоны: {t['sales_paid_in_jettons']})")
        p = t.get("gram_prices")
        if p:
            lines.append(f"    цены, GRAM, по {_sales(p['from_sales'])} с точной ценой: "
                         f"мин {p['min']} · макс {p['max']} · медиана {p['median']} · последняя {p['last']}")
        recent = (result.get("sales") or [])[-RECENT_SALES:]
        if recent:
            lines.append("    последние продажи:")
            for sale in reversed(recent):
                lines.append(f"      {_date(sale.get('time'))} · {_price(sale, labels)} · площадка: {sale.get('marketplace') or '—'}"
                             f" · {labels.tag(sale.get('seller'))} → {labels.tag(sale.get('buyer'))}")
        u = t.get("gram_upper_bounds")
        if u:
            span = u["min"] if u["min"] == u["max"] else f"от {u['min']} до {u['max']}"
            lines.append(f"    через посредника, по {_sales(u['from_sales'])}: {span} GRAM — верхняя граница цены, включая газ")
        lines.append(f"  Смены владельца через контракт без видимой оплаты: {t['owner_changes_via_contract']}")
        lines.append(f"  Выставлений: {t['listings']}, снято без продажи: {t['listings_ended_without_sale']} · обменов: {t['swaps']}")
        if t.get("returns_via_telegram"):
            n = t["returns_via_telegram"]
            lines.append(f"  Уходил в Telegram и вернулся к тому же кошельку: {n} {_times(n)} (что было в Telegram, в блокчейне не видно)")

    h = result.get("holding_summary")
    if h and h.get("periods"):
        line = (f"  Владение: периодов {h['periods']}, медиана {h['median'] or '—'}, "
                f"короче {h['short_hold_threshold']}: {h['short_holds']}")
        if h.get("longest"):
            line += f"; дольше всех {labels.tag(h['longest']['wallet'])} — {h['longest']['duration']}"
        lines.append(line)

    gf = result.get("gift_price_guide")
    if gf:
        parts = []
        if gf.get("min_gram"):
            med = f", медиана {gf['median_gram']} GRAM" if gf.get("median_gram") else ""
            parts.append(f"ориентир от {gf['min_gram']} GRAM{med}")
        if (pf := gf.get("pattern_floor")) and pf.get("min_gram"):
            rx = f", {pf['vs_collection']}" if pf.get("vs_collection") else ""
            parts.append(f"по паттерну {pf.get('label_ru', pf['pattern'])}: от {pf['min_gram']} GRAM{rx}")
        if dom := gf.get("dominant_driver"):
            t_ru = {"model": "модель", "backdrop": "фон", "symbol": "символ", "pattern": "паттерн"}.get(dom["trait"], dom["trait"])
            parts.append(f"главный драйвер: {t_ru} {dom['value']} ({dom['vs_collection']}, от {dom['min_gram']} GRAM)")
        if (cf := gf.get("collection_floor")) and cf.get("min_gram"):
            parts.append(f"флор коллекции: {cf['min_gram']} GRAM")
        if pats := gf.get("patterns"):
            parts.append("паттерны: " + ", ".join(pats))
        if parts:
            lines.append("  Рыночный ориентир подарка (индекс): " + "; ".join(parts))

    found = _signals(result.get("signals") or {}, labels)
    lines.append("  Сигналы риска:" if found else "  Сигналы риска: не найдены")
    lines += [f"    - {s}" for s in found]
    return lines


def _count(signal) -> int:
    """A counted signal: {"count": n, ...}; a bare number in results recorded before 2026-11-12."""
    return (signal.get("count") or 0) if isinstance(signal, dict) else (signal or 0)
