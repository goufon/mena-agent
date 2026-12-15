"""Fact card for the wallet portfolio tool: printed by code above the model's answer."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mena_agent.agent.labels import Labels

MAX_CARD_COLLECTIONS = 6
MAX_CARD_ITEMS = 8


def card(result: dict, labels: Labels) -> list[str]:
    if "wallet" not in result:
        return ["Портфель: данных нет — " + "; ".join(result.get("errors") or ["причина неизвестна"])]

    w = result["wallet"]
    state = "данные полные" if result.get("complete") else "ДАННЫЕ НЕПОЛНЫЕ"
    wtype = f" ({w['type']})" if w.get("type") else ""
    lines = [f"Портфель {labels.tag(w['address'])}{wtype} — {state}, на {result.get('as_of') or '—'}"]
    lines.append(f"  Баланс GRAM: {w['balance_gram']} GRAM")

    # Jettons
    jblock = result.get("jettons") or {}
    jt = jblock.get("totals") or {}
    vjets = jblock.get("verified") or []
    total_verified_j = max(jt.get("verified") or 0, len(vjets))
    if vjets or jt.get("unverified"):
        j_parts = [f"{j['balance']} {j['symbol']}" for j in vjets[:8]]
        if total_verified_j > 8:
            j_parts.append(f"и ещё {total_verified_j - 8} проверенных")
        unv = jt.get("unverified") or 0
        if j_parts:
            tail = f" (+ {unv} непроверенных)" if unv else ""
            lines.append("  Проверенные жетоны (Tonkeeper): " + ", ".join(j_parts) + tail)
        else:
            lines.append(f"  Жетоны: проверенных нет, непроверенных — {unv}")
    else:
        lines.append("  Жетоны: нет")

    # NFTs summary
    nblock = result.get("nfts") or {}
    nt = nblock.get("totals") or {}
    total_nfts = nt.get("total", 0)
    if total_nfts:
        n_parts = [f"всего {total_nfts}"]
        if nt.get("gifts"):
            n_parts.append(f"подарков: {nt['gifts']}")
        if nt.get("on_sale"):
            n_parts.append(f"на продаже: {nt['on_sale']}")
        if nt.get("unverified"):
            n_parts.append(f"непроверенных коллекций: {nt['unverified']}")
        lines.append("  NFT: " + ", ".join(n_parts))

        colls = nblock.get("by_collection") or []
        om_pre = result.get("omitted") or {}
        total_colls = len(colls) + (om_pre.get("collections_hidden") or 0) + (om_pre.get("collections_trimmed") or 0)
        if colls:
            c_parts = []
            for c in colls[:MAX_CARD_COLLECTIONS]:
                cname = c["name"] or (labels.tag(c["collection_address"]) if c.get("collection_address") else "без коллекции")
                sale_txt = f", на продаже {c['on_sale_count']}" if c.get("on_sale_count") else ""
                c_parts.append(f"{cname} — {c['count']} шт.{sale_txt}")
            if total_colls > MAX_CARD_COLLECTIONS:
                c_parts.append(f"и ещё {total_colls - MAX_CARD_COLLECTIONS} коллекций")
            lines.append("  Коллекции: " + "; ".join(c_parts))

        # Highlight gifts with floors or on_sale items
        shown = [
            it for it in (nblock.get("items") or [])
            if it.get("floor_guide") or it.get("on_sale") or it.get("category") == "gift"
        ][:MAX_CARD_ITEMS]
        if shown:
            lines.append("  Подарки и выставленные NFT:")
            for it in shown:
                desc_parts = []
                cname = it.get("collection_name") or "непроверенная коллекция"
                gt = it.get("gift_traits") or {}
                num = f" #{gt['number']}" if gt.get("number") is not None else ""
                trait_vals = [gt[k] for k in ("model", "backdrop") if gt.get(k)]
                trait_txt = f", {' / '.join(trait_vals)}" if trait_vals else ""
                desc_parts.append(f"{cname}{num}{trait_txt}")

                status_parts = []
                if it.get("on_sale"):
                    if it.get("listed_price_gram"):
                        status_parts.append(f"на продаже за {it['listed_price_gram']} GRAM")
                    else:
                        status_parts.append("на продаже (цена не видна)")
                else:
                    status_parts.append("на кошельке")
                fg = it.get("floor_guide") or {}
                if fg.get("min_gram"):
                    by_txt = "по модели+фону" if len(fg.get("traits") or {}) >= 2 else "по модели"
                    scope = f"выборка {fg['checked']}/{fg['total']}" if fg.get("sampled") else f"все {fg['checked']}"
                    status_parts.append(f"ориентир флора ({by_txt}) от {fg['min_gram']} GRAM ({scope})")
                lines.append(f"    - {labels.tag(it['address'])} ({desc_parts[0]}): {'; '.join(status_parts)}")
    else:
        lines.append("  NFT: нет")

    # Valuation
    if v := result.get("valuation"):
        tag = "неполная" if v.get("partial") else "полная"
        prefix = "от " if v.get("partial") else ""
        details = [f"GRAM: {v['liquid_gram']}"]
        if v.get("nfts_floor_gram"):
            details.append(f"флор {v['nfts_floor_priced']} из {v['nfts_total']} NFT: ~{v['nfts_floor_gram']} GRAM")
        elif v.get("nfts_total"):
            details.append(f"NFT без оценки флора: {v['nfts_total']}")
        if v.get("nfts_listed_gram"):
            details.append(f"выставлено с видимой ценой ({v['nfts_listed_priced']} шт.): {v['nfts_listed_gram']} GRAM")
        if jt.get("total"):
            details.append("жетоны без пересчёта в GRAM")
        lines.append(f"  Оценка портфеля ({tag}): {prefix}{v['known_total_gram']} GRAM ({'; '.join(details)})")

    # Risk signals
    sigs = result.get("signals") or []
    if sigs:
        lines.append("  Сигналы риска:")
        for s in sigs:
            mark = "⚠ КРИТИЧНО" if s.get("severity") == "critical" else "⚠"
            lines.append(f"    - {mark}: {s['text']}")

    om = result.get("omitted") or {}
    if om.get("nfts_truncated"):
        lines.append(f"  Ограничение выборки NFT: {om['nfts_truncated']}")
    if om.get("jettons_truncated"):
        lines.append(f"  Ограничение выборки жетонов: {om['jettons_truncated']}")
    return lines
