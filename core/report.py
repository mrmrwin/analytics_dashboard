"""Форматирование результатов: таблица как в ТЗ (CLI) и HTML для Telegram."""

from __future__ import annotations

import html
from typing import Optional

from .models import DirectionAnalytics, RateSource

COLUMNS = [
    ("1c_3m", "Ср. факт из 1С за 3 мес."),
    ("1c_cur", "Ср. факт из 1С за текущ. мес."),
    ("ati_region", "ATI.SU область-область"),
    ("ati_city", "ATI.SU город-город (крупные города)"),
]


def _fmt_rate(src: Optional[RateSource]) -> str:
    if src is None:
        return "—"
    if src.available and src.rub_per_km is not None:
        return f"{src.rub_per_km:.1f} руб/км"
    return "н/д"


def set_rate_label(set_rate: Optional[float]) -> str:
    return f"{set_rate:.0f} руб/км" if set_rate else "—"


def recommendation_label(res: DirectionAnalytics) -> str:
    rec = res.recommendation
    if not rec:
        return "—"
    val = rec.value_rub_per_km
    # val может быть None у любого действия — форматируем только если есть значение
    if rec.action == "без изменений":
        return f"{val:.0f} руб/км (без изменений)" if val is not None else "без изменений"
    if rec.action == "установить":
        return f"{val:.0f} руб/км (установить)" if val is not None else "установить"
    if rec.action == "по АРМ":
        return f"{val:.0f} руб/км (новый эталон АРМ)" if val is not None else "новый эталон АРМ"
    if rec.action == "наблюдаем":
        return "наблюдаем (калибровка)"
    if val is not None:
        return f"{rec.action.title()} до {val:.0f} руб/км"
    return rec.action


def table_row(res: DirectionAnalytics, set_rate: Optional[float]) -> list[str]:
    row = [_fmt_rate(res.sources.get(k)) for k, _ in COLUMNS]
    row.append(set_rate_label(set_rate))
    row.append(recommendation_label(res))
    return row


def format_table_cli(res: DirectionAnalytics, set_rate: Optional[float]) -> str:
    """Текстовая таблица как в ТЗ + детали."""
    set_rate = res.set_rate if res.set_rate is not None else set_rate
    headers = [label for _, label in COLUMNS] + ["Установленная ставка в 1С", "Рекоменд. ставка"]
    row = table_row(res, set_rate)

    lines = []
    direction = _direction_title(res)
    lines.append(f"Направление: {direction}")
    lines.append(f"Тип: фура {res.tonnage_t}т, {_car_type_label(res.car_type)}, с НДС {res.vat_rate*100:.0f}%")
    if res.city_note:
        lines.append(f"  📍 {res.city_note}")
    lines.append("")
    # широкая таблица — построчно-столбечно для читаемости в терминале
    widths = [max(len(headers[i]), len(row[i])) for i in range(len(headers))]
    sep = "+" + "+".join("-" * (w + 2) for w in widths) + "+"
    lines.append(sep)
    lines.append("| " + " | ".join(h.ljust(widths[i]) for i, h in enumerate(headers)) + " |")
    lines.append(sep)
    lines.append("| " + " | ".join(c.ljust(widths[i]) for i, c in enumerate(row)) + " |")
    lines.append(sep)

    lines.append("")
    lines.append("Детали:")
    for key, label in COLUMNS:
        src = res.sources.get(key)
        if src is None:
            continue
        status = f"{src.rub_per_km:.2f} руб/км" if src.available and src.rub_per_km else "н/д"
        extra = []
        if src.sample:
            extra.append(src.sample)
        if src.note:
            extra.append(src.note)
        lines.append(f"  • {label}: {status}" + (f" ({'; '.join(extra)})" if extra else ""))
    rec = res.recommendation
    if rec:
        conf = {"high": "высокая", "medium": "средняя", "low": "низкая"}.get(rec.confidence, rec.confidence)
        lines.append(f"  • Рекомендация: {rec.action}" +
                     (f" до {rec.value_rub_per_km:.0f} руб/км" if rec.value_rub_per_km else "") +
                     f" | доверие: {conf}" +
                     (f" | дельта: {rec.delta_pct:+.1f}%" if rec.delta_pct is not None else ""))
        for r in rec.reasons:
            lines.append(f"      - {r}")
    if res.report_route:
        rr = res.report_route
        lines.append("  • Недельный отчёт (направление найдено):")
        if rr.get("actual_rate") is not None:
            lines.append(f"      факт за период: {rr['actual_rate']:.1f} руб/км "
                         f"({rr.get('trips') or '?'} поезд.)")
        if rr.get("etalon_rate") is not None:
            lines.append(f"      эталон: {rr['etalon_rate']:.0f} руб/км" +
                         (f" (от {rr['etalon_date']})" if rr.get("etalon_date") else ""))
        if rr.get("deviation") is not None:
            lines.append(f"      отклонение: {rr['deviation']*100:+.1f}%")
        if rr.get("new_etalon_rate"):
            lines.append(f"      новый эталон в отчёте: {rr['new_etalon_rate']:.0f} руб/км")
        if rr.get("analyst_comment"):
            lines.append(f"      комментарий: {rr['analyst_comment'][:200]}")
    if res.arm_route:
        ar = res.arm_route
        vat_mul = 1 + (res.vat_rate or 0.22)
        km = float(ar["km_total"]) if ar.get("km_total") else None
        lines.append("  • АРМ 1С (направление найдено):")
        if km:
            lines.append(f"      расстояние ВСЕГО: {km} км")
        if ar.get("trips_7m"):
            lines.append(f"      поездок за 7 мес: {ar['trips_7m']:.0f}")
        if ar.get("fact_7m") is not None and km:
            lines.append(f"      ср. факт за 7 мес: {ar['fact_7m']/km:.1f} руб/км")
        if ar.get("fact_3m_exvat") is not None and km:
            lines.append(f"      ср. факт за 3 мес: {ar['fact_3m_exvat']*vat_mul/km:.1f} руб/км (с НДС)")
        if ar.get("fact_1m_exvat") is not None and km:
            lines.append(f"      ср. факт за месяц: {ar['fact_1m_exvat']*vat_mul/km:.1f} руб/км (с НДС)")
        if ar.get("calc_vat") is not None:
            lines.append(f"      эталон («Для расчета», с НДС): {ar['calc_vat']} руб/км")
        if ar.get("new_etalon_rub") and km:
            lines.append(f"      новый эталон: {ar['new_etalon_rub']:.0f} руб = "
                         f"{ar['new_etalon_rub']/km:.1f} руб/км")
        if ar.get("dev_month") is not None:
            lines.append(f"      откл. факта за месяц от эталона: {ar['dev_month']:+.1f}%")
    if res.distance_km:
        lines.append(f"  • Расстояние: {res.distance_km} км ({res.distance_source})")
    loads = res.sources.get("ati_loads")
    if loads and (loads.sample or loads.available):
        val = (f"{loads.rub_per_km:.1f} руб/км" if loads.available and loads.rub_per_km
               else "цены не указаны")
        lines.append(f"  • Активные грузы ATI: {loads.sample or '0'} ({val})")
    ex = res.exchange
    if ex:
        if ex.get("ok"):
            lines.append(f"  • Биржа ATI.SU: {ex.get('total')} предл. — {ex.get('note')}")
        elif ex.get("raw_note"):
            lines.append(f"  • Биржа ATI.SU: {ex['raw_note']}")
    if res.market_index:
        mi = res.market_index
        lines.append(
            f"  • Индекс ATI.SU (real-time): {mi.get('Index')} — "
            f"месяц {_dyn_delta(mi, 'month'):+.1f}%, "
            f"неделя {_dyn_delta(mi, 'week'):+.1f}%, "
            f"день {_dyn_delta(mi, 'day'):+.1f}%")
    if res.warnings:
        lines.append("  Предупреждения:")
        for w in res.warnings:
            lines.append(f"    ! {w}")
    return "\n".join(lines)


def format_tg_html(res: DirectionAnalytics, set_rate: Optional[float]) -> str:
    """Сообщение для Telegram (HTML)."""
    e = html.escape
    set_rate = res.set_rate if res.set_rate is not None else set_rate
    direction = e(_direction_title(res))
    lines = [
        f"📊 <b>{direction}</b>",
        f"Фура {res.tonnage_t}т, {_car_type_label(res.car_type)}, с НДС {res.vat_rate*100:.0f}%",
    ]
    if res.city_note:
        lines.append(f"📍 {e(res.city_note)}")
    lines.append("")
    icons = {"1c_3m": "🗄", "1c_cur": "🗄", "ati_region": "🌐", "ati_city": "🌆"}
    for key, label in COLUMNS:
        src = res.sources.get(key)
        icon = icons.get(key, "•")
        if src and src.available and src.rub_per_km is not None:
            val = f"<b>{src.rub_per_km:.1f} руб/км</b>"
            if src.sample:
                val += f" <i>({e(src.sample)})</i>"
        else:
            val = f"н/д{f' — {e(src.note)}' if src and src.note else ''}"
        lines.append(f"{icon} {e(label)}: {val}")
    rep_src = res.sources.get("report_fact")
    if rep_src and rep_src.available:
        lines.append(f"📋 Факт из недельного отчёта: <b>{rep_src.rub_per_km:.1f} руб/км</b> "
                     f"<i>({e(rep_src.note or '')})</i>")
    lines.append(f"🗄 Установленная ставка в 1С: <b>{set_rate_label(set_rate)}</b>")
    lines.append("")
    if res.report_route:
        rr = res.report_route
        lines.append(f"📄 <b>Из отчёта:</b> {e(rr.get('from_city', ''))} → {e(rr.get('to_city', ''))}")
        if rr.get("analyst_comment"):
            lines.append(f"   💬 {e(rr['analyst_comment'][:250])}")
        lines.append("")
    if res.arm_route:
        ar = res.arm_route
        vat_mul = 1 + (res.vat_rate or 0.22)
        lines.append(f"🗂 <b>АРМ 1С:</b> {e(ar.get('from_city', ''))} → {e(ar.get('to_city', ''))}")
        arm_parts = []
        arm_km = float(ar["km_total"]) if ar.get("km_total") else None
        if arm_km:
            arm_parts.append(f"{arm_km} км")
        if ar.get("trips_7m"):
            arm_parts.append(f"{ar['trips_7m']:.0f} поездок за 7 мес")
        if ar.get("fact_3m_exvat") is not None and arm_km:
            arm_parts.append(f"факт 3 мес <b>{ar['fact_3m_exvat']*vat_mul/arm_km:.1f}</b> руб/км")
        if ar.get("fact_1m_exvat") is not None and arm_km:
            arm_parts.append(f"факт месяц <b>{ar['fact_1m_exvat']*vat_mul/arm_km:.1f}</b> руб/км")
        if ar.get("calc_vat") is not None:
            arm_parts.append(f"эталон <b>{ar['calc_vat']}</b> руб/км")
        if ar.get("new_etalon_rub") and arm_km:
            arm_parts.append(f"новый эталон {ar['new_etalon_rub']/arm_km:.1f} руб/км")
        if arm_parts:
            lines.append("   " + " · ".join(arm_parts))
        lines.append("")

    rec = res.recommendation
    if rec:
        conf = {"high": "высокая", "medium": "средняя", "low": "низкая"}.get(rec.confidence, rec.confidence)
        if rec.action == "без изменений":
            emoji = "✅"
            head = f"Рекомендация: <b>без изменений</b> — {rec.value_rub_per_km:.0f} руб/км"
        elif rec.action == "нет данных":
            emoji = "⚠️"
            head = "Рекомендация: <b>нет данных</b> для расчёта"
        elif rec.action == "наблюдаем":
            emoji = "👁"
            head = "Рекомендация: <b>наблюдаем</b> — пока без действий"
        elif rec.action == "по АРМ":
            emoji = "📋"
            head = (f"Рекомендация: <b>новый эталон из АРМ</b> — "
                    f"{rec.value_rub_per_km:.0f} руб/км" if rec.value_rub_per_km else
                    "Рекомендация: по данным АРМ")
        else:
            emoji = "📈" if rec.action == "повысить" else "📉"
            head = (f"Рекомендация: <b>{e(rec.action)}</b> до "
                    f"<b>{rec.value_rub_per_km:.0f} руб/км</b>" if rec.value_rub_per_km else
                    f"Рекомендация: <b>{e(rec.action)}</b>")
        lines.append(f"{emoji} {head}")
        if rec.delta_pct is not None:
            lines.append(f"   отклонение от установленной: {rec.delta_pct:+.1f}% | доверие: {conf}")
        else:
            lines.append(f"   доверие: {conf}")
        # причины — только ключевые
        for r in rec.reasons[:6]:
            lines.append(f"   • {e(r)}")
    if res.distance_km:
        lines.append("")
        lines.append(f"📏 Расстояние: {res.distance_km} км ({e(res.distance_source)})")
    loads = res.sources.get("ati_loads")
    if loads and (loads.sample or loads.available):
        val = (f"<b>{loads.rub_per_km:.1f} руб/км</b>"
               if loads.available and loads.rub_per_km else "без цен")
        lines.append(f"🚛 Активные грузы: {e(loads.sample or '0')} ({val})")
    ex = res.exchange
    if ex and ex.get("ok"):
        lines.append(f"🛒 <b>Биржа ATI.SU: {ex.get('total')}</b> предл. — {e(ex.get('note') or '')}")
    elif ex and ex.get("raw_note"):
        lines.append(f"🛒 Биржа ATI.SU: {e(ex['raw_note'])}")
    if res.market_index:
        mi = res.market_index
        m_delta = _dyn_delta(mi, "month")
        arrow = "📈" if m_delta > 0 else "📉"
        lines.append(f"{arrow} Индекс ATI.SU: <b>{mi.get('Index')}</b> — "
                     f"месяц {m_delta:+.1f}%, неделя {_dyn_delta(mi, 'week'):+.1f}%")
    if res.warnings:
        lines.append("")
        for w in res.warnings[:5]:
            lines.append(f"⚠️ {e(w)}")
    return "\n".join(lines)


def _dyn_delta(index: Optional[dict], period: str) -> float:
    """Динамика индекса ATI за период: Dynamic может быть {"Delta": x} или числом."""
    dyn = (index or {}).get("Dynamic") or {}
    v = dyn.get(period)
    if isinstance(v, dict):
        v = v.get("Delta")
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _direction_title(res: DirectionAnalytics) -> str:
    f = res.from_point.label() if res.from_point else res.from_query
    t = res.to_point.label() if res.to_point else res.to_query
    return f"{f} – {t}"


def _car_type_label(car_type: str) -> str:
    return {"tent": "тент", "close": "закрытый", "ref": "рефрижератор",
            "open": "открытый", "tral": "трал", "docker": "контейнер"}.get(car_type, car_type)