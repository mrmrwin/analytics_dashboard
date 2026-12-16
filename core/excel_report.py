"""Генератор финального Excel-отчёта: «Аналитика» + «Заливка» для 1С.

«Аналитика» — маршруты из АРМ с фактом (3 мес./месяц, с НДС), эталоном,
отклонениями, ручной ставкой АТИ и нашей рекомендацией руб/км.
«Заливка» — формат массовой загрузки эталонов 1С (7 колонок как в файле
пользователя) + доп. колонки с НДС и дельтой.

Расчёты офлайн: все данные берутся из SQLite (АРМ/ручной АТИ/выгрузки),
сеть не дёргается.
"""

from __future__ import annotations

import io
from datetime import datetime
from typing import Optional

from .config import Settings
from .geo import city_key, normalize
from .store import Store

# веса для офлайн-рекомендации по маршруту (нормализуются по доступным)
W_FACT_3M = 0.40
W_FACT_1M = 0.30
W_ATI = 0.30


def _arm_ati_keys(arm_route: dict) -> list:
    """Ключи поиска АТИ для маршрута АРМ: регионы + города (обе схемы)."""
    keys = []
    nf = normalize(arm_route.get("from_region") or "")
    nt = normalize(arm_route.get("to_region") or "")
    if nf and nt:
        keys.append(f"n:{nf}|{nt}")
    cf = city_key(arm_route.get("from_city") or "")
    ct = city_key(arm_route.get("to_city") or "")
    if cf and ct:
        keys.append(f"n:{cf}|{ct}")
    cf2 = normalize(arm_route.get("from_city") or "")
    ct2 = normalize(arm_route.get("to_city") or "")
    if cf2 and ct2:
        k = f"n:{cf2}|{ct2}"
        if k not in keys:
            keys.append(k)
    return keys


def _arm_ati_rate(store: Store, arm_route: dict) -> Optional[float]:
    """Ставка АТИ для маршрута АРМ: приоритет ручным/файловым записям,
    затем значениям из отчётов; среди равных — свежее (store lookup)."""
    keys = _arm_ati_keys(arm_route)
    if not keys:
        return None
    found = store.manual_ati_lookup(keys)
    if not found:
        return None
    payload, _ts = found
    return payload.get("region_rate") or payload.get("city_rate")


def route_recommendation(arm: dict, store: Store, vat_rate: float) -> dict:
    """Офлайн-рекомендация по маршруту АРМ.

    Возвращает {"fact3_vat", "fact1_vat", "ati", "etalon_vat", "new_etalon_km",
                "target", "delta_vs_etalon_pct"} — все руб/км с НДС, кроме
    new_etalon_km (пересчёт X/L).
    """
    out = {"fact3_vat": None, "fact1_vat": None, "ati": None,
           "etalon_vat": None, "new_etalon_km": None,
           "target": None, "delta_vs_etalon_pct": None}

    # O/P в АРМ — средние суммы поездки в руб (без НДС); руб/км = ×(1+НДС)/км
    km = float(arm["km_total"]) if arm.get("km_total") else None
    f3 = arm.get("fact_3m_exvat")
    f1 = arm.get("fact_1m_exvat")
    if f3 is not None and km:
        out["fact3_vat"] = round(float(f3) * (1 + vat_rate) / km, 2)
    if f1 is not None and km:
        out["fact1_vat"] = round(float(f1) * (1 + vat_rate) / km, 2)
    out["ati"] = _arm_ati_rate(store, arm)
    out["etalon_vat"] = arm.get("calc_vat")

    x, km = arm.get("new_etalon_rub"), arm.get("km_total")
    if x is not None and km:
        out["new_etalon_km"] = round(float(x) / float(km), 2)

    parts = []
    if out["fact3_vat"] is not None:
        parts.append((W_FACT_3M, out["fact3_vat"]))
    if out["fact1_vat"] is not None:
        parts.append((W_FACT_1M, out["fact1_vat"]))
    if out["ati"] is not None:
        parts.append((W_ATI, float(out["ati"])))
    if parts:
        wsum = sum(w for w, _ in parts)
        out["target"] = round(sum(w * v for w, v in parts) / wsum, 2)
        etalon = out["etalon_vat"]
        if etalon:
            out["delta_vs_etalon_pct"] = round((out["target"] - etalon) / etalon * 100, 1)
    return out


ANALITIKA_HEADERS = [
    "Регион отправления", "Город отправления", "Регион прибытия", "Город прибытия",
    "Расст. ВСЕГО, км", "Поездок за 7 мес", "Факт 3 мес, руб/км (с НДС)",
    "Факт месяц, руб/км (с НДС)", "Эталон, руб/км (с НДС)", "Откл. факта от эталона, %",
    "Новый эталон, руб/км", "АТИ (внесено)", "Рекомендация, руб/км",
    "Δ рекомендации к эталону, %", "Комментарий",
]

ZALIVKA_HEADERS = [
    "ФО отправления", "Регион отправления", "Город отправления",
    "ФО прибытия", "Регион прибытия", "Город прибытия",
    "ЭталонРегиона_Руб_км", "Эталон_с_НДС_Руб_км", "Δ к тек. эталону, %",
]

# ---------------------------------------------------------------- недельный отчёт (Форма_1)
MONTH_NOM = {1: "ЯНВАРЬ", 2: "ФЕВРАЛЬ", 3: "МАРТ", 4: "АПРЕЛЬ", 5: "МАЙ",
             6: "ИЮНЬ", 7: "ИЮЛЬ", 8: "АВГУСТ", 9: "СЕНТЯБРЬ", 10: "ОКТЯБРЬ",
             11: "НОЯБРЬ", 12: "ДЕКАБРЬ"}

# Колонки листа Форма_1 — порядок как в отчёте аналитика «Отклонение_от_Эталонов»
FORM1_HEADERS = [
    "Сцепить_Город",
    "ФО отправления", "Регион отправления", "Город отправления",
    "ФО прибытия", "Регион прибытия", "Город прибытия",
    "Расст. по карте, км", "Перепробег по Пост-ку, км", "Перепробег по Покуп-лю, км",
    "Расст. ВСЕГО, км", "Кол-во поездок",
    "Руб/км", "Руб", "Дата установки",
    "Руб/км2", "Руб2", "Отклон. факта от актуал. эталона",
    "Дата последней отгрузки", "Экспедирование, руб",
    "Комментарии Аналитика",
    "Руб/км. (новый эталон)", "Руб. (новый эталон)",
]


def _shipment_amount_vat(s, vat_rate: float) -> float:
    """Сумма отгрузки, приведённая к базе «с НДС» (как в build_1c_sources)."""
    return s.amount_rub if s.vat_included else s.amount_rub * (1 + vat_rate)


def collect_route_facts(store: Store, settings: Settings,
                        window_days: int = 30) -> tuple[list[dict], Optional[tuple]]:
    """Агрегирует заказы по парам городов за окно window_days от последней отгрузки.

    Возвращает (rows, (start, end)) — строки маршрутов с фактом за период
    (поездки, сумма с НДС, км, последняя дата, экспедирование).
    """
    from datetime import date as _date, timedelta

    from .geo import city_key
    from .models import Shipment

    shipments = []
    for r in store.all_shipments():
        try:
            s = Shipment(**{k: v for k, v in r.items() if not k.startswith("_")})
        except TypeError:
            continue
        if s.date:
            shipments.append(s)
    if not shipments:
        return [], None

    # безопасный разбор дат: невалидные строки пропускаем (без падения отчёта)
    dated = []
    for s in shipments:
        try:
            dated.append((_date.fromisoformat(s.date), s))
        except (ValueError, TypeError):
            continue
    if not dated:
        return [], None

    end = max(d for d, _ in dated)
    start = end - timedelta(days=window_days - 1)

    pairs: dict[str, dict] = {}
    for s in shipments:
        try:
            d = _date.fromisoformat(s.date)
        except ValueError:
            continue
        if not (start <= d <= end):
            continue
        key = f"{city_key(s.from_text)}|{city_key(s.to_text)}"
        p = pairs.setdefault(key, {
            "key": key, "from_city": s.from_text, "to_city": s.to_text,
            "from_region": s.from_region_name or "", "to_region": s.to_region_name or "",
            "trips": 0, "amount_vat": 0.0, "km": 0.0, "forwarding_rub": 0.0,
            "last_date": s.date,
        })
        p["trips"] += 1
        if s.amount_rub and s.amount_rub > 0 and s.distance_km and s.distance_km > 0:
            p["amount_vat"] += _shipment_amount_vat(s, settings.vat_rate)
            p["km"] += s.distance_km
            if "экспедирован" in (s.order_type or "").lower():
                p["forwarding_rub"] += s.amount_rub
        if s.date > p["last_date"]:
            p["last_date"] = s.date
    rows = sorted(pairs.values(), key=lambda p: (p["from_region"], p["from_city"]))
    return rows, (start, end)


def _manual_ati_for(store: Store, from_region: str, to_region: str,
                    from_city: str, to_city: str) -> Optional[float]:
    """Ставка АТИ для пары с приоритетом источников (store.manual_ati_lookup):
    ручные/файловые записи важнее автоматически извлечённых из отчётов."""
    from .geo import city_key, normalize

    candidates = []
    if from_region and to_region:
        candidates.append(f"n:{normalize(from_region)}|{normalize(to_region)}")
    cf, ct = city_key(from_city), city_key(to_city)
    if cf and ct:
        candidates.append(f"n:{cf}|{ct}")
    cf2, ct2 = normalize(from_city), normalize(to_city)
    if cf2 and ct2:
        k = f"n:{cf2}|{ct2}"
        if k not in candidates:
            candidates.append(k)
    found = store.manual_ati_lookup(candidates)
    if not found:
        return None
    payload, _ts = found
    rate = payload.get("region_rate") or payload.get("city_rate")
    return float(rate) if rate else None


def _calibration_rules(store: Store, settings: Settings) -> dict:
    """Правила калибровки из накопленных отчётов (или дефолты из .env)."""
    try:
        from .calibration import collect_examples, decision_stats, suggest_rules
        examples = collect_examples(store)
        if examples:
            return suggest_rules(decision_stats(examples), settings)
    except Exception:
        pass
    return {"up_min_dev": settings.calibra_up_dev,
            "down_min_dev": settings.calibra_down_dev,
            "down_move_fraction": settings.calibra_down_fraction}


def _compose_comment(p: dict, arm: Optional[dict], ati: Optional[float],
                     rules: dict) -> tuple[str, Optional[float]]:
    """Комментарий аналитика + предложение нового эталона по правилам калибровки.

    Возвращает (текст комментария, новый_эталон_руб_км или None).
    """
    from .geo import city_key

    actual = (p["amount_vat"] / p["km"]) if p["km"] else None
    etalon = arm.get("calc_vat") if arm else None
    parts = []
    if ati is not None:
        parts.append(f"На АТИ {ati:g} руб/км.")
    if actual is not None:
        parts.append(f"Факт за период: {actual:.1f} руб/км ({p['trips']} поезд.)")
    if not etalon:  # None ИЛИ 0 — делить ниже нельзя
        parts.append("Эталона в АРМ нет — на пересмотр не выносим.")
        return " ".join(parts), None
    parts.append(f"Эталон {etalon:g} руб/км.")
    if actual is None:
        parts.append("По заказам нет расстояний/сумм — наблюдаем.")
        return " ".join(parts), None

    dev = (actual - etalon) / etalon
    up = rules["up_min_dev"] / 100.0
    down = rules["down_min_dev"] / 100.0
    if dev >= up:
        proposal = round(actual)
        parts.append(f"Отклонение {dev*100:+.0f}% ≥ +{rules['up_min_dev']:.0f}% "
                     f"→ повышаю по факту до {proposal} (калибровка).")
        return " ".join(parts), proposal
    if dev <= -down:
        if ati is not None and actual and abs(ati - actual) / actual <= 0.20:
            frac = rules.get("down_move_fraction", 1.0 / 3.0)
            proposal = round(etalon - frac * (etalon - actual))
            parts.append(f"Отклонение {dev*100:+.0f}%, АТИ подтверждает — снижаю "
                         f"консервативно, на ~{int(frac*100)}% разрыва «с запасом» "
                         f"до {proposal} (калибровка).")
            return " ".join(parts), proposal
        parts.append(f"Отклонение {dev*100:+.0f}% — оставляем без изменений, "
                     f"понаблюдаем (нет подтверждения АТИ).")
        return " ".join(parts), None
    parts.append(f"Отклонение {dev*100:+.0f}% — в пределах допуска, без изменений.")
    return " ".join(parts), None


def _fill_form1(wb, store: Store, settings: Settings,
                bold, center, get_column_letter) -> tuple[int, str]:
    """Лист «Форма_1» — черновик недельного отчёта в формате аналитика."""
    rows, window = collect_route_facts(store, settings)
    if not rows or window is None:
        return 0, ""
    start, end = window
    period = f"{start:%d.%m.%Y} - {end:%d.%m.%Y}"
    month = MONTH_NOM[end.month]

    rules = _calibration_rules(store, settings)
    from .geo import city_key

    # собираем строки: АРМ-справка + АТИ + комментарий + предложение
    prepared = []
    for p in rows:
        arm = store.arm_get(f"{city_key(p['from_city'])}|{city_key(p['to_city'])}")
        ati = _manual_ati_for(store, p["from_region"], p["to_region"],
                              p["from_city"], p["to_city"])
        comment, proposal = _compose_comment(p, arm, ati, rules)
        prepared.append((p, arm, ati, comment, proposal))

    # сортировка: сначала маршруты с предложением (|отклонение| по убыванию)
    def _sort_key(item):
        p, arm, ati, comment, proposal = item
        actual = (p["amount_vat"] / p["km"]) if p["km"] else None
        etalon = arm.get("calc_vat") if arm else None
        dev = abs((actual - etalon) / etalon) if (actual and etalon) else -1
        return (0 if proposal is not None else 1, -dev)
    prepared.sort(key=_sort_key)

    ws = wb.active
    ws.title = "Форма_1"
    ws.append([f"Отклонение среднего факта за {period} от эталона на {month}"
               f" (черновик — сформирован ботом)"])
    ws["A1"].font = bold
    ws.append([])
    ws.append([f"* Сгенерировано {datetime.now():%d.%m.%Y %H:%M} из заказов 1С за {period}; "
               f"эталон/расстояния — из АРМ; комментарии и «новый эталон» — по правилам "
               f"калибровки на решениях аналитика (пороги: +{rules['up_min_dev']:.0f}%/"
               f"−{rules['down_min_dev']:.0f}%, снижение ~{int(rules.get('down_move_fraction', 1/3)*100)}% разрыва)"])
    ws.append([])
    # групповые заголовки (как в отчёте аналитика: над своими колонками)
    ws.cell(row=5, column=13, value=f"Эталон на {month}").font = bold
    ws.cell(row=5, column=16, value=f"Факт за {period}").font = bold
    ws.cell(row=5, column=21, value="Комментарии Аналитика (авто)").font = bold
    ws.cell(row=5, column=22, value="Новый эталон при согласовании").font = bold
    ws.append(FORM1_HEADERS)
    hdr_row = ws.max_row
    for c in ws[hdr_row]:
        c.font = bold
        c.alignment = center

    for p, arm, ati, comment, proposal in prepared:
        actual = (p["amount_vat"] / p["km"]) if p["km"] else None
        etalon = arm.get("calc_vat") if arm else None
        km = arm.get("km_total") if arm else (p["km"] / p["trips"] if p["trips"] else None)
        dev = (actual / etalon - 1) if (actual and etalon) else None
        ws.append([
            f"{p['from_city']}{p['to_city']}",
            arm.get("from_fd") if arm else "",
            arm.get("from_region") if arm else p["from_region"],
            arm.get("from_city") if arm else p["from_city"],
            arm.get("to_fd") if arm else "",
            arm.get("to_region") if arm else p["to_region"],
            arm.get("to_city") if arm else p["to_city"],
            arm.get("km") if arm else None,
            arm.get("overpost_km") if arm else None,
            arm.get("overbuy_km") if arm else None,
            km,
            p["trips"],
            etalon,
            round(etalon * km) if (etalon and km) else None,
            arm.get("etalon_date") if arm else None,
            round(actual, 2) if actual else None,
            round(p["amount_vat"], 2) if p["amount_vat"] else None,
            dev,
            p["last_date"],
            round(p["forwarding_rub"], 2) if p["forwarding_rub"] else None,
            comment,
            proposal,
            round(proposal * km) if (proposal and km) else None,
        ])
        ws.cell(row=ws.max_row, column=18).number_format = "0.0%"

    widths = [26, 10, 22, 18, 10, 22, 18, 9, 9, 9, 9, 8,
              8, 9, 12, 9, 10, 10, 12, 10, 70, 10, 10]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = f"A{hdr_row + 1}"
    return len(prepared), period


def build_final_report_xlsx(store: Store, settings: Settings,
                            only_with_rec: bool = False) -> bytes:
    """Собирает финальный отчёт (xlsx, bytes).

    Листы: «Форма_1» — черновик недельного отчёта в формате аналитика
    (маршруты с заказами за период, факт, эталон, отклонение, автокомментарий
    по калибровке,предложение нового эталона); «Аналитика» и «Заливка» — по данным АРМ.
    """
    import openpyxl
    from openpyxl.styles import Alignment, Font
    from openpyxl.utils import get_column_letter

    vat = settings.vat_rate
    arm_routes = store.arm_all(limit=20000)
    form1_rows = 0
    if not arm_routes:
        # без АРМ можно сделать только черновик Форма_1 — если есть заказы
        probe, _w = collect_route_facts(store, settings, window_days=1)
        if not probe:
            raise ValueError(
                "В хранилище нет ни данных АРМ, ни заказов — пришлите «АРМ.xlsx» "
                "(или книгу «Отчёт.xlsx») и/или выгрузку заказов")

    rows = []
    for arm in arm_routes:
        rec = route_recommendation(arm, store, vat)
        if only_with_rec and rec["target"] is None:
            continue
        rows.append((arm, rec))

    wb = openpyxl.Workbook()
    bold = Font(bold=True)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)

    # ---------------------------------------------------------------- Форма_1 (недельный отчёт)
    form1_rows, _period = _fill_form1(wb, store, settings, bold, center,
                                      get_column_letter)

    if not arm_routes:
        buf = io.BytesIO()
        wb.save(buf)
        wb.close()
        return buf.getvalue()

    # ---------------------------------------------------------------- Аналитика
    ws = wb.create_sheet("Аналитика")
    ws.append(ANALITIKA_HEADERS)
    for c in ws[1]:
        c.font = bold
        c.alignment = center
    for arm, rec in rows:
        ws.append([
            arm.get("from_region"), arm.get("from_city"),
            arm.get("to_region"), arm.get("to_city"),
            arm.get("km_total"),
            arm.get("trips_7m"),
            rec["fact3_vat"], rec["fact1_vat"], rec["etalon_vat"],
            arm.get("dev_month"),
            rec["new_etalon_km"],
            rec["ati"], rec["target"], rec["delta_vs_etalon_pct"],
            (arm.get("comment") or "")[:200],
        ])
    widths = [22, 18, 22, 18, 10, 9, 12, 12, 11, 11, 11, 10, 12, 11, 40]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"

    # ---------------------------------------------------------------- Заливка
    ws2 = wb.create_sheet("Заливка")
    ws2.append(ZALIVKA_HEADERS)
    for c in ws2[1]:
        c.font = bold
        c.alignment = center
    n_zal = 0
    for arm, rec in rows:
        target = rec["target"]
        if target is None:
            continue
        exvat = round(target / (1 + vat), 2)  # формат заливки 1С — руб/км без НДС
        delta = None
        etalon_ex = arm.get("calc_exvat")
        if etalon_ex:
            delta = round((exvat - float(etalon_ex)) / float(etalon_ex) * 100, 1)
        ws2.append([
            arm.get("from_fd"), arm.get("from_region"), arm.get("from_city"),
            arm.get("to_fd"), arm.get("to_region"), arm.get("to_city"),
            exvat, target, delta,
        ])
        n_zal += 1
    widths2 = [14, 22, 18, 14, 22, 18, 14, 13, 12]
    for i, w in enumerate(widths2, start=1):
        ws2.column_dimensions[get_column_letter(i)].width = w
    ws2.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()