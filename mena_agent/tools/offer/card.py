"""Fact card for the offer analysis tool: printed by code above the model's answer (spec 07)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mena_agent.agent.labels import Labels

KIND_RU = {"swap": "Обмен", "sale": "Покупка", "auction": "Аукцион", "offer": "Оффер (предложение цены)"}
MAX_TEXT = 80


def _side_line(label: str, side: dict, labels: Labels) -> str:
    who = labels.tag(side["wallet"]) if side.get("wallet") else "не указан"
    parts = []
    if side.get("gram") and side["gram"] != "0":
        parts.append(f"{side['gram']} GRAM")
    if side.get("nfts_count"):
        parts.append(f"NFT: {side['nfts_count']}")
    if side.get("jettons_count"):
        parts.append(f"жетонов: {side['jettons_count']}")
    gives = ", ".join(parts) or "ничего"
    return f"  {label} ({who}): отдаёт {gives}"


def card(result: dict, labels: Labels) -> list[str]:
    if "offer" not in result:
        return ["Оффер: данных нет — " + "; ".join(result.get("errors") or ["причина неизвестна"])]

    o = result["offer"]
    kind = KIND_RU.get(o["kind"], o["kind"])
    state = "данные полные" if result.get("complete") else "ДАННЫЕ НЕПОЛНЫЕ"
    status = f", статус {o['status']}" if o.get("status") else ""
    lines = [f"{kind} ({o['platform']}{status}) — {state}, на {result.get('as_of') or '—'}"]

    viewer = o.get("viewer")
    l1 = "Вы (сторона 1)" if viewer == "side1" else "Контрагент (сторона 1)" if viewer == "side2" else "Сторона 1"
    l2 = "Вы (сторона 2)" if viewer == "side2" else "Контрагент (сторона 2)" if viewer == "side1" else "Сторона 2"
    lines.append(_side_line(l1, result["sides"]["side1"], labels))
    lines.append(_side_line(l2, result["sides"]["side2"], labels))

    c = result.get("contract") or {}
    if not c.get("deployed"):
        lines.append(f"  Контракт: {c.get('note') or 'не развёрнут'}")
    else:
        prog = c.get("program") or c.get("kind") or "неизвестный код"
        phase = f", фаза {c['phase']}" if c.get("phase") else ""
        fees_parts = []
        if c.get("fee_percent") is not None:
            fees_parts.append(f"комиссия {c['fee_percent']}")
        if c.get("royalty_percent") is not None:
            fees_parts.append(f"роялти {c['royalty_percent']}")
        fees_txt = f" ({', '.join(fees_parts)})" if fees_parts else ""
        lines.append(f"  Контракт {labels.tag(c['address'])}: {prog}{phase}{fees_txt}")
        if c.get("kind") == "mena_escrow" and (mterms := c.get("terms")):
            r1, q1 = mterms.get("received1_count"), mterms.get("required1_count")
            r2, q2 = mterms.get("received2_count"), mterms.get("required2_count")
            if q1 is not None and q2 is not None:
                m_parts = [f"внесено активов: сторона 1 — {r1}/{q1}, сторона 2 — {r2}/{q2}"]
                if mterms.get("pending_wallets"):
                    m_parts.append(f"ожидается кошельков жетонов: {mterms['pending_wallets']}")
                lines.append("  Эскроу Mena: " + "; ".join(m_parts))
        if auc := c.get("auction"):
            auc_parts = []
            if auc.get("primary_mint"):
                auc_parts.append("первичный аукцион")
            if auc.get("last_bid_gram"):
                auc_parts.append(f"текущая ставка {auc['last_bid_gram']} GRAM")
            if auc.get("min_bid_gram"):
                auc_parts.append(f"мин. ставка {auc['min_bid_gram']} GRAM")
            if auc.get("max_bid_gram"):
                auc_parts.append(f"выкуп {auc['max_bid_gram']} GRAM")
            if auc.get("min_step"):
                auc_parts.append(f"шаг {auc['min_step']}")
            if auc.get("end_time"):
                auc_parts.append(f"окончание {auc['end_time']}")
            elif (auc.get("duration_sec") or 0) > 0:
                dur_s = int(auc["duration_sec"])
                if dur_s >= 3600:
                    hrs = round(dur_s / 3600, 1)
                    d_str = f"{int(hrs) if hrs.is_integer() else hrs} ч"
                else:
                    d_str = f"{max(1, dur_s // 60)} мин"
                auc_parts.append(f"таймер не запущен (длительность {d_str} после 1-й ставки)")
            if auc.get("anti_snipe_sec"):
                mins = max(1, int(auc["anti_snipe_sec"]) // 60)
                auc_parts.append(f"антиснайп {mins} мин")
            if auc.get("last_bidder"):
                auc_parts.append(f"лидер {labels.tag(auc['last_bidder'])}")
            if auc.get("beneficiary"):
                auc_parts.append(f"получатель {labels.tag(auc['beneficiary'])}")
            if auc_parts:
                lines.append("  Аукцион: " + "; ".join(auc_parts))
        if frag := c.get("fragment"):
            if frag.get("mode") == "buy_now":
                bn_parts = [f"цена {frag['price_gram']} GRAM"]
                if frag.get("end_time"):
                    bn_parts.append(f"до {frag['end_time']}")
                if frag.get("beneficiary"):
                    bn_parts.append(f"получатель {labels.tag(frag['beneficiary'])}")
                lines.append("  Покупка Fragment (фиксированная цена): " + "; ".join(bn_parts))
            elif frag.get("mode") == "not_on_sale":
                lines.append("  Fragment: сейчас не выставлен на продажу или аукцион")
        if noff := c.get("nft_offer"):
            off_parts = [f"предложено {noff['price_gram']} GRAM"]
            if noff.get("finish_at"):
                off_parts.append(f"до {noff['finish_at']}")
            lines.append("  Предложение цены: " + "; ".join(off_parts))
        if mswap := c.get("marketapp_swap"):
            ms_parts = [
                f"внесено NFT: сторона 1 — {mswap['side1_nfts_deposited']}, сторона 2 — {mswap['side2_nfts_deposited']}",
            ]
            if mswap.get("side1_deposited_gram") is not None:
                ms_parts.append(f"внесено GRAM стороной 1: {mswap['side1_deposited_gram']}")
            if mswap.get("side2_deposited_gram") is not None:
                ms_parts.append(f"внесено GRAM стороной 2: {mswap['side2_deposited_gram']}")
            if mswap.get("expires_at"):
                ms_parts.append(f"истекает {mswap['expires_at']}")
            lines.append("  Обмен: " + "; ".join(ms_parts))
        if bnd := c.get("bundle_sale"):
            b_parts = [f"NFT в контракте {bnd['nfts_received']}/{bnd['nfts_total']}", f"цена {bnd['price_gram']} GRAM"]
            if bnd.get("expires_at"):
                b_parts.append(f"истекает {bnd['expires_at']}")
            lines.append("  Набор NFT: " + "; ".join(b_parts))
        if nsw := c.get("nft_swap"):
            sw_parts = [
                f"внесено NFT: сторона 1 — {nsw['side1_nfts_deposited']}, сторона 2 — {nsw['side2_nfts_deposited']}",
            ]
            if nsw.get("side1_commission_gram"):
                sw_parts.append(f"комиссия стороны 1: {nsw['side1_commission_gram']} GRAM")
            if nsw.get("side2_commission_gram"):
                sw_parts.append(f"комиссия стороны 2: {nsw['side2_commission_gram']} GRAM")
            if nsw.get("supervisor"):
                sw_parts.append(f"супервизор {labels.tag(nsw['supervisor'])}")
            lines.append("  Обмен (NftSwap): " + "; ".join(sw_parts))
        if coff := c.get("collection_offer"):
            co_parts = [
                f"цена {coff['price_per_item_gram']} GRAM за NFT",
                f"исполнено {coff['filled_count']}/{coff['total_count']}",
            ]
            if coff.get("collection_registry_name"):
                co_parts.append(f"коллекция {coff['collection_registry_name']}")
            elif coff.get("collection"):
                co_parts.append(f"коллекция {labels.tag(coff['collection'])}")
            if coff.get("finish_at"):
                co_parts.append(f"до {coff['finish_at']}")
            lines.append("  Коллекционный оффер: " + "; ".join(co_parts))

    # Compact per-NFT, per-jetton, and per-wallet lines so concise cards never drop addresses or balances
    for n in result.get("nfts") or []:
        if not isinstance(n, dict) or not n.get("address"):
            continue
        side_num = "1" if n.get("side") == "side1" else ("2" if n.get("side") == "side2" else str(n.get("side") or "?"))
        n_parts = [f"сторона {side_num}"]
        if n.get("collection_registry_name"):
            n_parts.append(f"коллекция {n['collection_registry_name']}")
        elif n.get("collection_in_registry") is False:
            n_parts.append("коллекция не в реестре")
        if n.get("found") is False:
            n_parts.append("НЕ НАЙДЕН")
        if n.get("burned"):
            n_parts.append("СОЖЖЁН")
        if n.get("is_sbt"):
            n_parts.append("SBT")
        lines.append(f"  NFT {labels.tag(n['address'])}: " + ", ".join(n_parts))
        gf = n.get("gift_price_guide")
        if gf:
            traits = ", ".join(f"{k}={v}" for k, v in (gf.get("traits") or {}).items())
            price = f"от {gf['min_gram']} GRAM" if gf.get("min_gram") else "на продаже с видимой ценой не найдены"
            if gf.get("sampled"):
                scope = f"выборка {gf['checked']} из {gf['total']} (не полный флор)"
            else:
                scope = f"проверены все {gf['checked']}"
            extras = [f"{price}; {scope}"]
            if cp := gf.get("combo_peers"):
                ct = ", ".join(f"{k}={v}" for k, v in (cp.get("traits") or {}).items())
                extras.append(f"других в связке ({ct}): {cp['total']} шт., на продаже с ценой: {cp['on_sale_priced']}")
            for field_name, trait_key, label_ru in (
                ("model_floor", "model", "по модели"),
                ("backdrop_floor", "backdrop", "по фону"),
                ("symbol_floor", "symbol", "по символу"),
            ):
                tf = gf.get(field_name)
                if tf and tf.get("min_gram"):
                    rx = f", {tf['vs_collection']} к коллекции" if tf.get("vs_collection") else ""
                    med = f", медиана {tf['median_gram']} GRAM" if tf.get("median_gram") else ""
                    sp = f", {tf['supply_pressure_pct']}%" if tf.get("supply_pressure_pct") is not None else ""
                    extras.append(f"{label_ru} {tf[trait_key]}: от {tf['min_gram']} GRAM{med}{rx} (на продаже {tf['on_sale_priced']}/{tf['total']}{sp})")
            if (pf := gf.get("pattern_floor")) and pf.get("min_gram"):
                rx = f", {pf['vs_collection']} к коллекции" if pf.get("vs_collection") else ""
                med = f", медиана {pf['median_gram']} GRAM" if pf.get("median_gram") else ""
                sp = f", {pf['supply_pressure_pct']}%" if pf.get("supply_pressure_pct") is not None else ""
                extras.append(f"по паттерну {pf.get('label_ru', pf['pattern'])}: от {pf['min_gram']} GRAM{med}{rx} (на продаже {pf['on_sale_priced']}/{pf['total']}{sp})")
            if dom := gf.get("dominant_driver"):
                t_ru = {"model": "модель", "backdrop": "фон", "symbol": "символ", "pattern": "паттерн"}.get(dom["trait"], dom["trait"])
                extras.append(f"главный драйвер наценки: {t_ru} {dom['value']} ({dom['vs_collection']}, от {dom['min_gram']} GRAM)")
            if pats := gf.get("patterns"):
                extras.append("паттерны: " + ", ".join(pats))
            if (cf := gf.get("collection_floor")) and cf.get("min_gram"):
                if cf.get("source") == "listing_index" and not cf.get("sampled"):
                    csp = f", на продаже {cf['on_sale_priced']}/{cf['total']} ({cf['supply_pressure_pct']}%)" if cf.get("supply_pressure_pct") is not None else ""
                    extras.append(f"истинный флор коллекции (по всем {cf['total']}): от {cf['min_gram']} GRAM{csp}")
                else:
                    extras.append(f"базовый срез коллекции ({cf['checked']} шт.): от {cf['min_gram']} GRAM")
            lines.append(
                f"  Ориентир цены подарка {labels.tag(n['address'])} ({gf['collection']}, {traits}): "
                + "; ".join(extras)
            )
            if d30 := gf.get("driver_sales_30d"):
                t_ru = {"model": "модель", "backdrop": "фон", "symbol": "символ", "pattern": "паттерн"}.get(d30["trait"], d30["trait"])
                scope_s = f"{d30['checked']}/{d30['total']} шт."
                if d30.get("sales_count"):
                    last_s = f", последняя {d30['last_sale_date']}" if d30.get("last_sale_date") else ""
                    p75_s = f", p75 {d30['p75_gram']} GRAM" if d30.get("p75_gram") else ""
                    lines.append(
                        f"  Продажи драйвера ({t_ru} {d30['value']}) за {d30['window_days']}д ({scope_s}): "
                        f"{d30['sales_count']} покупок, медиана {d30['median_gram']} GRAM{p75_s} "
                        f"(диапазон {d30['min_gram']}–{d30['max_gram']} GRAM{last_s})"
                    )
                else:
                    lines.append(
                        f"  Продажи драйвера ({t_ru} {d30['value']}) за {d30['window_days']}д ({scope_s}): "
                        f"0 подтверждённых покупок (передач: {d30['transfers_30d']})"
                    )
            if liq := gf.get("collection_liquidity"):
                l_parts = []
                if liq.get("liquidity_tier"):
                    tier_ru = {"high": "высокая", "medium": "средняя", "low": "НИЗКАЯ"}.get(liq["liquidity_tier"], liq["liquidity_tier"])
                    l_parts.append(f"ликвидность {tier_ru}")
                if liq.get("sales_per_day") is not None:
                    l_parts.append(f"~{liq['sales_per_day']} покупок/день (за {liq['span_hours']}ч: {liq['confirmed_sales']} продаж, {liq['cancellations']} снятий, {liq['new_listings']} новых листингов)")
                if liq.get("transfers_per_day") is not None:
                    l_parts.append(f"~{liq['transfers_per_day']} передач/день")
                if liq.get("buy_to_list_ratio") is not None:
                    l_parts.append(f"покупок/листингов {liq['buy_to_list_ratio']}")
                if liq.get("floor_change_24h_pct") is not None:
                    l_parts.append(f"флор 24ч {liq['floor_change_24h_pct']:+.1f}%")
                if liq.get("floor_change_7d_pct") is not None:
                    l_parts.append(f"7д {liq['floor_change_7d_pct']:+.1f}%")
                if liq.get("recent_sales_count"):
                    rs_min = liq.get("recent_sale_min_gram")
                    rs_max = liq.get("recent_sale_max_gram")
                    rs_med = liq.get("recent_sale_median_gram")
                    l_parts.append(f"реальные продажи: от {rs_min} до {rs_max} GRAM (медиана {rs_med}, {liq['recent_sales_count']} шт.)")
                for trs in liq.get("trait_recent_sales") or []:
                    t_ru = {"model": "модель", "backdrop": "фон"}.get(trs["trait"], trs["trait"])
                    l_parts.append(f"продажи {t_ru} {trs['value']}: медиана {trs['median_gram']} GRAM ({trs['count']} шт.)")
                if liq.get("floor_volatility_7d_pct") is not None:
                    l_parts.append(f"волатильность 7д {liq['floor_volatility_7d_pct']}%")
                if l_parts:
                    lines.append(f"  Динамика коллекции {gf['collection']}: " + "; ".join(l_parts))
            if isf := gf.get("instant_sell_floor"):
                slots_s = (
                    f"{isf['filled_count']}/{isf['total_count']}"
                    if isf.get("total_count") is not None
                    else f"{isf.get('filled_count', 0)}/∞"
                )
                fin_s = f", до {isf['finish_at'][:10]}" if isf.get("finish_at") else ""
                c_s = f", контракт {labels.tag(isf['contract'])}" if isf.get("contract") else ""
                b2_s = f", 2-й бид {isf['second_bid_gram']} GRAM" if isf.get("second_bid_gram") else ""
                mp_s = isf.get("marketplace") or "Getgems"
                if isf.get("arb_viable"):
                    verdict_s = f" → ✅ арбитраж аукциона до ~{isf['safe_max_bid_gram']} GRAM (перепроверь бид в финальном окне!)"
                elif isf.get("covers_auction_end") is False:
                    verdict_s = " → истекает раньше конца аукциона (+2ч запас не выполнен)"
                else:
                    verdict_s = f" → безопасный потолок ~{isf['safe_max_bid_gram']} GRAM (не покрывает текущую ставку)"
                lines.append(
                    f"  Instant Sell пол {gf['collection']} ({mp_s}): топ {isf['top_bid_gram']} GRAM "
                    f"(нетто ~{isf['instant_net_gram']} GRAM после {isf.get('fee_percent', '2')}%+{isf.get('royalty_percent', '0')}% и 0.35 газа, "
                    f"исполнено {slots_s}{fin_s}{b2_s}{c_s}){verdict_s}"
                )
        if n.get("listing_age_days") is not None:
            since = f" (с {n['listed_since']})" if n.get("listed_since") else ""
            lines.append(f"  Возраст текущего выставления NFT {labels.tag(n['address'])}: ~{n['listing_age_days']} дн{since}")
        if ss := n.get("sales_stats"):
            s_parts = [f"последняя {ss['last_sale_gram']} GRAM"]
            if ss.get("gram_sales_count", 0) >= 2:
                s_parts.append(f"средняя {ss['avg_sale_gram']} GRAM (по {ss['gram_sales_count']} продажам)")
            if ss.get("wash_trade_warning"):
                s_parts.append("⚠ был круговой оборот")
            lines.append(f"  История продаж NFT {labels.tag(n['address'])}: " + "; ".join(s_parts))

    for j in result.get("jettons") or []:
        if not isinstance(j, dict) or not j.get("address"):
            continue
        if j.get("checked") is False:
            lines.append(f"  Жетон {labels.tag(j['address'])}: не проверен (лимит)")
            continue
        sym = j.get("registry_symbol") or ("в списке Tonkeeper" if j.get("in_tonkeeper_list") else "непроверенный жетон")
        j_parts = [sym]
        amts = [
            f"ст.{'1' if a.get('side') == 'side1' else '2'}: {a['human']}"
            for a in (j.get("amounts") or [])
            if isinstance(a, dict) and a.get("human") is not None
        ]
        if amts:
            j_parts.append(", ".join(amts))
        pnow = j.get("price_now")
        if isinstance(pnow, dict) and pnow.get("gram") is not None:
            usd = f" (≈ {pnow['usd']} $)" if pnow.get("usd") else ""
            j_parts.append(f"цена {pnow['gram']} GRAM{usd}")
        elif isinstance(pnow, (str, int, float)):
            j_parts.append(f"цена {pnow}")
        lines.append(f"  Жетон {labels.tag(j['address'])}: " + "; ".join(j_parts))

    w_block = result.get("wallets")
    w_list = w_block.get("wallets") if isinstance(w_block, dict) else (w_block if isinstance(w_block, list) else [])
    for w in w_list or []:
        if not isinstance(w, dict) or not w.get("address"):
            continue
        w_parts = []
        if w.get("balance_gram") is not None:
            w_parts.append(f"баланс {w['balance_gram']} GRAM")
        if w.get("days") is not None:
            w_parts.append(f"возраст {w['days']} дн")
        if w.get("funder_role"):
            w_parts.append(f"фондирован: {w['funder_role']}")
        if w_parts:
            lines.append(f"  Кошелёк {labels.tag(w['address'])}: " + ", ".join(w_parts))

    # Side valuation summary (printed when there is priced NFT/jetton/fee/risk-exclusion info)
    if (v := result.get("valuation")) and "side1" in v and "side2" in v:
        v1, v2 = v["side1"], v["side2"]
        has_floor_info = (
            v1.get("nfts_floor_priced", 0) > 0 or v2.get("nfts_floor_priced", 0) > 0
            or v1.get("jettons_priced", 0) > 0 or v2.get("jettons_priced", 0) > 0
        )
        has_ls_info = v1.get("nfts_last_sale_priced", 0) > 0 or v2.get("nfts_last_sale_priced", 0) > 0
        has_excl = any(
            s.get("jettons_excluded_risk") or s.get("nfts_excluded_risk") or s.get("nfts_wash_excluded")
            for s in (v1, v2)
        )
        persp_ru = "стороны 2" if v.get("perspective") == "side2" else "стороны 1"

        def _fmt_side_val(s: dict, total_key: str, complete_key: str, priced_key: str) -> str:
            if s.get(complete_key):
                has_non_gram = bool(s.get("nfts_total") or s.get("jettons_total"))
                return f"~{s[total_key]} GRAM" if has_non_gram else f"{s[total_key]} GRAM"
            notes = []
            if s.get("nfts_total"):
                notes.append(f"NFT {s.get(priced_key, 0)}/{s['nfts_total']}")
            if s.get("jettons_total"):
                notes.append(f"жетоны {s.get('jettons_priced', 0)}/{s['jettons_total']}")
            detail = f" ({', '.join(notes)})" if notes else ""
            if s.get(total_key, "0") != "0":
                return f"от {s[total_key]} GRAM{detail}"
            return f"нет оценки{detail}"

        if has_floor_info:
            tag = "неполная, по флору" if v.get("partial_floor") else "ориентир по флору"
            parts = [
                f"сторона 1 — {_fmt_side_val(v1, 'known_floor_gram', 'complete_floor', 'nfts_floor_priced')}",
                f"сторона 2 — {_fmt_side_val(v2, 'known_floor_gram', 'complete_floor', 'nfts_floor_priced')}",
            ]
            if v.get("fees_gram"):
                fee_txt = f"комиссии ~{v['fees_gram']} GRAM"
                if v.get("seller_net_gram") is not None:
                    fee_txt += f" (продавцу нетто ~{v['seller_net_gram']} GRAM)"
                parts.append(fee_txt)
            if v.get("delta_floor_gram") is not None:
                pct = f" ({v['delta_floor_percent']})" if v.get("delta_floor_percent") else ""
                parts.append(f"разница для {persp_ru}: {v['delta_floor_gram']} GRAM{pct}")
            lines.append(f"  Оценка сторон ({tag}): " + "; ".join(parts))
        elif v.get("fees_gram"):
            fee_txt = f"~{v['fees_gram']} GRAM"
            if v.get("seller_net_gram") is not None:
                fee_txt += f" (продавцу нетто ~{v['seller_net_gram']} GRAM)"
            lines.append(f"  Комиссии контракта: {fee_txt}")

        if has_ls_info:
            partial_ls = v.get("partial_last_sale")
            if partial_ls is None:
                partial_ls = v.get("delta_last_sale_gram") is None
            tag_ls = "неполная" if partial_ls else "полная"
            ls_parts = [
                f"сторона 1 — {_fmt_side_val(v1, 'known_last_sale_gram', 'complete_last_sale', 'nfts_last_sale_priced')}",
                f"сторона 2 — {_fmt_side_val(v2, 'known_last_sale_gram', 'complete_last_sale', 'nfts_last_sale_priced')}",
            ]
            if v.get("delta_last_sale_gram") is not None:
                pct = f" ({v['delta_last_sale_percent']})" if v.get("delta_last_sale_percent") else ""
                ls_parts.append(f"разница для {persp_ru}: {v['delta_last_sale_gram']} GRAM{pct}")
            lines.append(f"  По последней чистой продаже NFT ({tag_ls}): " + "; ".join(ls_parts))

        if has_excl:
            excl_parts = []
            for label_s, s in (("стороны 1", v1), ("стороны 2", v2)):
                if s.get("jettons_excluded_risk"):
                    excl_parts.append(f"жетоны {label_s} ({s['jettons_excluded_risk']} шт.)")
                if s.get("nfts_excluded_risk"):
                    excl_parts.append(f"NFT {label_s} ({s['nfts_excluded_risk']} шт.)")
                if s.get("nfts_wash_excluded"):
                    excl_parts.append(f"последние продажи с круговым владением {label_s} ({s['nfts_wash_excluded']} шт.)")
            lines.append("  Исключено из оценки из-за рисков: " + ", ".join(excl_parts))

    # Untrusted offer messages
    u = result.get("untrusted") or {}
    for field, title in (("offer_message", "Сообщение оффера"), ("response_message", "Ответ"), ("listing_comment", "Комментарий листинга")):
        block = u.get(field) or {}
        text = block.get("text")
        if text:
            shown = text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "…"
            warn = " ⚠ похоже на команду агенту" if "instruction_like" in (block.get("flags") or []) else ""
            lines.append(f"  {title} (текст участника): «{shown}»{warn}")

    # Risk signals
    sigs = result.get("signals") or []
    if sigs:
        lines.append("  Сигналы риска:")
        for s in sigs:
            mark = "⚠ КРИТИЧНО" if s.get("severity") == "critical" else "⚠"
            lines.append(f"    - {mark}: {s['text']}")
    else:
        lines.append("  Сигналы риска: не найдены среди выполненных проверок")

    if result.get("notes"):
        for note in result["notes"]:
            lines.append(f"  Важно: {note}")

    om = result.get("omitted") or {}
    if om.get("nfts_without_deep_history"):
        lines.append(f"  Без полной истории NFT: {len(om['nfts_without_deep_history'])} шт. (проверены владение и коллекция)")
    if om.get("jettons_not_checked"):
        lines.append(f"  Не проверены жетоны (лимит): {len(om['jettons_not_checked'])} шт.")
    if result.get("checks_run"):
        lines.append("  Выполненные проверки: " + "; ".join(result["checks_run"]))
    return lines
