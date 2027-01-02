"""Fact card for ton_market_search: printed by code above the model's answer."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mena_agent.tools.gifts.patterns import PATTERN_RU

if TYPE_CHECKING:
    from mena_agent.agent.labels import Labels

SCOPE_RU = {
    "listings": "Листинги и аукционы",
    "deals": "Свежие активные сделки",
    "holders": "Активные держатели (не на продаже)",
    "underpriced": "Недооценённые подарки Telegram (локальный индекс)",
    "instant_sell": "Instant Sell / коллекционные офферы",
}
KIND_RU = {"sale": "продажа", "auction": "аукцион", "swap": "обмен"}


def card(result: dict, labels: Labels) -> list[str]:
    if result.get("unknown_collection"):
        name = result["unknown_collection"]
        close = result.get("close_matches") or []
        tail = f"; похожие: {', '.join(close)}" if close else ""
        return [f"Поиск по рынку: коллекции «{name[:60]}» нет в реестре{tail} (можно передать адрес коллекции)"]
    if "scope" not in result or "items" not in result:
        return ["Поиск по рынку: данных нет — " + "; ".join(result.get("errors") or ["причина неизвестна"])]

    scope = result["scope"]
    state = "данные полные" if result.get("complete") else "ДАННЫЕ НЕПОЛНЫЕ"
    coll = result.get("collection")
    coll_txt = ""
    if coll:
        cname = coll.get("name") or labels.tag(coll["address"])
        if scope == "instant_sell" and coll.get("name") and coll.get("address"):
            coll_txt = f" · {cname} ({labels.tag(coll['address'])})"
        else:
            coll_txt = f" · {cname}"
    lines = [f"Рынок TON ({SCOPE_RU.get(scope, scope)}{coll_txt}) — {state}, на {result.get('as_of') or '—'}"]

    if ms := result.get("market_stats"):
        ms_parts = [f"просмотрено {ms['scanned']}", f"активных {ms['active_found']}"]
        if min_p := (ms.get("slice_min_price_gram") or ms.get("floor_gram")):
            ms_parts.append(f"мин. цена в срезе {min_p} GRAM")
        if ms.get("median_gram"):
            ms_parts.append(f"медиана {ms['median_gram']} GRAM")
        if ms.get("by_marketplace"):
            bm = ms["by_marketplace"]
            if isinstance(bm, list):
                mp_txt = ", ".join(f"{e['marketplace']}: {e['count']}" for e in bm)
            else:
                mp_txt = ", ".join(f"{k}: {v}" for k, v in sorted(bm.items()))
            ms_parts.append(f"площадки ({mp_txt})")
        lines.append("  Сводка среза: " + "; ".join(ms_parts))

    if ss := result.get("scan_summary"):
        if scope == "underpriced":
            age = ss.get("oldest_sync_age_min")
            age_txt = f"; индекс до {age} мин назад" if age is not None else ""
            ar = ss.get("auto_refresh")
            ar_txt = f"; автообновлено {ar['updated']}/{ar['stale_before']} за {ar['elapsed_s']} с" if ar and ar.get("updated") else ""
            fi = ss.get("filtered_illiquid_collections") or 0
            fi_txt = f"; отсеяно неликвидных коллекций {fi}" if fi else ""
            lines.append(
                f"  Скан индекса: коллекций {ss['indexed_collections']}, "
                f"прайсовых листингов {ss['scanned_listings']}, "
                f"кандидатов найдено {ss['candidates_total']}{fi_txt}{age_txt}{ar_txt}"
            )
        elif scope == "instant_sell":
            api_txt = " + Getgems Public API" if ss.get("getgems_api_used") else " (чистый ончейн)"
            lines.append(
                f"  Instant Sell скан{api_txt}: проверено контрактов {ss['scanned_contracts']}, "
                f"найдено офферов {ss['offers_found']} (активных {ss['active_offers']})"
            )
            if cs := result.get("collection_summary"):
                c_parts = []
                if cs.get("fixed_floor_gram"):
                    c_parts.append(f"фикс-флор {cs['fixed_floor_gram']} GRAM")
                if cs.get("offchain_floor_gram"):
                    c_parts.append(f"оффчейн-флор Getgems {cs['offchain_floor_gram']} GRAM")
                if cs.get("top_active_bid_gram"):
                    c_parts.append(f"лучший бид {cs['top_active_bid_gram']} GRAM")
                if cs.get("max_safe_bid_gram"):
                    c_parts.append(f"потолок безоп. бида {cs['max_safe_bid_gram']} GRAM")
                if cs.get("recommended_bid_gram"):
                    c_parts.append(f"реком. бид {cs['recommended_bid_gram']} GRAM")
                if c_parts:
                    lines.append("  Ориентиры коллекции: " + "; ".join(c_parts))
        else:
            srv = ss.get("skipped_service_wallets") or 0
            srv_txt = f", сервисных кошельков {srv}" if srv else ""
            lines.append(
                f"  Срез держателей: просмотрено NFT {ss['scanned_nfts']} "
                f"(на продаже пропущено {ss['skipped_on_sale']}, в Telegram {ss['skipped_in_telegram']}{srv_txt}); "
                f"проверено кошельков {ss['wallets_checked']}, активных подходит {ss['active_holders_found']}"
            )

    items = result.get("items") or []
    if not items:
        lines.append("  Подходящих позиций не найдено.")
    elif scope == "underpriced":
        for it in items:
            cname = it.get("collection_name") or labels.tag(it["collection_address"])
            num = f" #{it['number']}" if it.get("number") is not None else ""
            pats = it.get("patterns") or []
            pat_txt = " [" + ", ".join(PATTERN_RU.get(p, p) for p in pats) + "]" if pats else ""
            lkind = "аукцион" if it.get("listing_kind") == "auction" else "фикс. продажа"
            drv = it["driver"]
            if drv["kind"] == "collection":
                drv_label = "флор коллекции"
            elif drv["kind"] == "pattern":
                drv_label = f"паттерн {PATTERN_RU.get(drv['value'], drv['value'])}"
            else:
                drv_label = f"{drv['kind']}={drv['value']}"
            parts = [
                f"[{lkind}" + (f" · {it['marketplace']}" if it.get("marketplace") else "") + f"] {cname}{num}{pat_txt}: {it['price_gram']} GRAM "
                f"(−{drv['discount_vs_next_pct']}% к 2-му {drv['next_lowest_gram']} GRAM; "
                f"3-й {drv['third_lowest_gram']}, медиана {drv['median_gram']}, "
                f"конкурентов {drv['peers_count']}/{drv['distinct_top15']} цен; "
                f"драйвер: {drv_label}; флор коллекции {it['collection_floor_gram']} GRAM)",
                f"NFT {labels.tag(it['nft'])}",
            ]
            if it.get("contract"):
                parts.append(f"контракт {labels.tag(it['contract'])}")
            if it.get("listing_age_days") is not None:
                parts.append(f"возраст ~{it['listing_age_days']} дн")
            if drv.get("backdrop_above_model_floor"):
                parts.append("⚠ фон выше флора модели")
            if drv.get("asking_above_recent_sales"):
                parts.append("⚠ витрина выше реальных продаж")
            if it.get("collection_liquidity"):
                cl = it["collection_liquidity"]
                tier_u = (cl.get("liquidity_tier") or "").upper()
                l_txt = f"ликв. {tier_u}"
                if cl.get("sales_per_day") is not None:
                    l_txt += f" ~{cl['sales_per_day']}/дн"
                if cl.get("recent_sale_median_gram"):
                    l_txt += f" (мед. прод. {cl['recent_sale_median_gram']} GRAM)"
                parts.append(l_txt)
            if it.get("auction_end_time"):
                hrs = it.get("auction_ends_in_hours")
                h_txt = f" (~{hrs}ч)" if hrs is not None else ""
                parts.append(f"до {it['auction_end_time'][:16]}{h_txt}")
            lines.append("  - " + "; ".join(parts))
    elif scope == "instant_sell":
        for o in items:
            cname = o.get("collection_name") or labels.tag(o["collection_address"])
            coll_disp = (
                f"{cname} ({labels.tag(o['collection_address'])})"
                if o.get("collection_name") and o.get("collection_address")
                else cname
            )
            st_txt = "АКТИВЕН" if o.get("active") else "завершён"
            mp = o.get("marketplace") or "—"
            fills = f"{o.get('filled_count', 0)}/{o['total_count']}" if o.get("total_count") else f"{o.get('filled_count', 0)}"
            parts = [f"[{st_txt} · {mp}] {coll_disp}: бид {o['price_gram']} GRAM (исполнено {fills})"]
            if o.get("fixed_floor_gram"):
                sp = o.get("spread_vs_floor_pct")
                sp_txt = f" ({sp:+.1f}%)" if sp is not None else ""
                parts.append(f"фикс-флор {o['fixed_floor_gram']} GRAM{sp_txt}")
            if o.get("max_safe_bid_gram"):
                parts.append(f"безоп. потолок {o['max_safe_bid_gram']} GRAM")
            if o.get("kill_switch_floor_gram"):
                parts.append(f"kill-switch {o['kill_switch_floor_gram']} GRAM")
            if o.get("liquidity_tier"):
                lt = str(o["liquidity_tier"]).upper()
                spd_txt = f" ~{o['sales_per_day']}/дн" if o.get("sales_per_day") is not None else ""
                parts.append(f"ликв. {lt}{spd_txt}")
            if o.get("expires_at"):
                parts.append(f"до {str(o['expires_at'])[:16]}")
            elif o.get("finish_at"):
                parts.append(f"finish_at={o['finish_at']}")
            if o.get("outbid_viable"):
                parts.append("срез: проверь полный стакан с collection" if o.get("partial_book") else "можно перебить с запасом")
            if o.get("trait_filtered"):
                attrs = o.get("attributes") or []
                if attrs:
                    at_txt = ", ".join(f"{a['trait']}={'/'.join(a['values'][:2])}" for a in attrs[:2])
                    parts.append(f"трейт-оффер ({at_txt})")
                else:
                    parts.append("фильтр по трейтам/белому списку")
            if o.get("is_offchain"):
                parts.append("оффчейн")
            if o.get("contract"):
                parts.append(f"контракт {labels.tag(o['contract'])}")
            lines.append("  - " + "; ".join(parts))
    elif scope == "holders":
        for h in items:
            nft_parts = []
            for n in h.get("nfts") or []:
                tag = labels.tag(n["address"])
                gt = n.get("gift_traits") or {}
                extra = []
                if gt.get("number") is not None:
                    extra.append(f"#{gt['number']}")
                if gt.get("model"):
                    extra.append(gt["model"])
                if n.get("patterns"):
                    extra.append("[" + ", ".join(PATTERN_RU.get(p, p) for p in n["patterns"]) + "]")
                nft_parts.append(f"{tag}" + (f" ({' '.join(extra)})" if extra else ""))
            lines.append(
                f"  - {labels.tag(h['wallet'])}: NFT в коллекции — {h['nfts_count']}, "
                f"баланс {h['balance_gram']} GRAM, активен {h['active_days_ago']} дн. назад; "
                f"примеры: {', '.join(nft_parts)}"
            )
    else:
        for it in items:
            kind = KIND_RU.get(it.get("deal_kind"), it.get("deal_kind") or "сделка")
            mp = it.get("marketplace") or "площадка не определена"
            parts = [f"{kind} ({mp})"]
            if it.get("deal_kind") == "swap":
                s1n = len(it.get("side1_nfts") or [])
                s2n = len(it.get("side2_nfts") or [])
                parts.append(f"обмен {s1n} NFT ↔ {s2n} NFT")
                if it.get("price_gram") and it["price_gram"] != "0":
                    parts.append(f"доплата {it['price_gram']} GRAM")
            else:
                parts.append(f"{it['price_gram']} GRAM")
            if it.get("collections"):
                parts.append(", ".join(it["collections"][:2]))
            if it.get("nft"):
                parts.append(f"NFT {labels.tag(it['nft'])}")
            if it.get("contract") and it.get("contract") != it.get("nft"):
                parts.append(f"контракт {labels.tag(it['contract'])}")
            if it.get("end_time"):
                parts.append(f"до {it['end_time'][:16]}")
            elif it.get("expires_at"):
                parts.append(f"истекает {it['expires_at'][:16]}")
            lines.append("  - " + "; ".join(parts))

    for s in result.get("signals") or []:
        lines.append(f"  ⚠ {s['text']}")
    for err in result.get("errors") or []:
        lines.append(f"  Данные неполные: {err}")
    return lines
