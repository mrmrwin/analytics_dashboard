"""Парсеры рабочих файлов 1С (книга «Отчёт.xlsx» и смежные).

Разобранные форматы (проверено на файлах от 09.12.2026):

1. Лист «Заказ» (или «Заказ_БХИ_отсортир») — строчные отгрузки, 55 колонок:
   A Вид заказа (БХИ/Экспедирование), E Статус, G Вес т, H КМ,
   I Заказ на ТС.Дата, J Отправление с (дата отгрузки),
   N Регион Откуда, O Откуда (город), S Регион Куда, T Куда (город),
   Z Ставка НДС строки (22%/0%/5%/Без НДС),
   AD Факт_Ставка без НДС, AE Факт_Ставка с НДС, AC Эталон с НДС (руб),
   AT месяц отправления, AU Анализируемый период (Да/…).
   Берём «Заказ» (полный: БХИ + экспедирование); если его нет — «Заказ_БХИ_отсортир».
   Оба сразу не парсим (Иначе дубли).

2. Лист «АРМ» (29 колонок, A..AC) — поурочная рабочая выборка:
   A..FФО/Субъект/Город отправления и прибытия, I Расст. км, L Расст. ВСЕГО,
   M Кол-во за 7 мес, N Ср. факт за 7 мес, O Сред. факт за 3 мес БЕЗ НДС,
   P Средний факт за месяц БЕЗ НДС, Q Откл. факта за месяц от эталона,
   R Среднее, S Для расчёта без НДС, T Для расчета (руб/км С НДС),
   U Эталон без НДС (руб), V Эталон (руб), W Новый эталон без НДС (руб),
   X Новый эталон (руб), Y Дата изм. эталона, Z Отклонение нового к тек. %,
   AA Согласовать, AB Коррект. расчет, AC На перерасчет эталона.
   Заголовки дублируются (ФО/Субъект/Город twice) — маппинг позиционный
   с валидацией по ключевым заголовкам.

3. Лист «Заливка» (Массовая_заливка_эталонов_*.xlsx, 7 колонок) — формат
   массовой загрузки эталонов в 1С:
   A ФО отправления, B Регион отправления, C Город отправления,
   D ФО прибытия, E Регион прибытия, F Город прибытия,
   G ЭталонРегиона_Руб_км (руб/км БЕЗ НДС: 53.28 = 65.0/1.22).
"""

from __future__ import annotations

import io
import re
from datetime import date, datetime
from typing import Optional

from .models import Shipment

# ---------------------------------------------------------------------- утилиты
_VAT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")


def _norm_header(v) -> str:
    s = str(v or "").lower().replace("ё", "е")
    s = re.sub(r"[^a-zа-я0-9 ]", " ", s)
    return " ".join(s.split())


def _num(v) -> Optional[float]:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace("\u00a0", "").replace(" ", "")
    if not s:
        return None
    s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _date(v) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    s = str(v).strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})", s)
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    return None


def _row_vat_rate(v) -> float:
    """'22%' -> 0.22; 'Без НДС'/'0%' -> 0.0; None -> None."""
    if v is None:
        return None
    s = str(v).strip()
    if not s or s.lower() in ("без ндс", "н/д", "none"):
        return 0.0
    m = _VAT_RE.search(s)
    if m:
        return float(m.group(1).replace(",", ".")) / 100.0
    return None


def _find_sheet(wb, *candidates) -> Optional[str]:
    lower = {_norm_header(n): n for n in wb.sheetnames}
    for cand in candidates:
        key = _norm_header(cand)
        for lk, orig in lower.items():
            if lk == key:
                return orig
    return None


def _rows_of(ws, max_col: int) -> list[list]:
    return [[c.value for c in row] for row in ws.iter_rows(max_col=max_col)]


# ---------------------------------------------------------------------- 1. Заказы
# Позиции колонок «Заказ»/«Заказ_БХИ_отсортир» (0-based)
ORDER_COLS = {
    "order_type": 0,    # A Вид заказа
    "order_number": 3,  # D Заказ на ТС.Номер (УЛТИ…) — ключ дедупликации
    "status": 4,        # E Статус
    "weight_t": 6,      # G Вес, т
    "km": 7,            # H КМ
    "order_date": 8,    # I Заказ на ТС.Дата
    "ship_date": 9,     # J Отправление с
    "from_region": 13,  # N Регион Откуда
    "from_city": 14,    # O Откуда
    "to_region": 18,    # S Регион Куда
    "to_city": 19,      # T Куда
    "vat_rate": 25,     # Z Ставка НДС
    "etalon_rub": 28,   # AC Эталон с НДС, руб
    "fact_exvat": 29,   # AD Факт_Ставка без НДС
    "fact_vat": 30,     # AE Факт_Ставка с НДС
    "month": 45,        # AT месяц отправления
    "analyzed": 46,     # AU Анализируемый период
}
_ORDER_REQUIRED_HEADERS = {"вид заказа": "order_type", "км": "km",
                           "откуда": "from_city", "куда": "to_city"}


def _validate_order_header(rows: list[list]) -> bool:
    if not rows:
        return False
    head = {_norm_header(v): i for i, v in enumerate(rows[0][:55])}
    hits = sum(1 for h in _ORDER_REQUIRED_HEADERS if h in head)
    return hits >= 3


def parse_orders(rows: list[list], only_analyzed: bool = False) -> tuple[list[Shipment], dict]:
    """Строки листа «Заказ» → список Shipment + сводка.

    Сумма: приоритет AE «Факт_Ставка с НДС»; иначе AD «без НДС»
    (нормализация к базе с НДС выполнит rub_per_km через vat_included=False).
    Дата: J «Отправление с» (фактическая отгрузка), fallback I «Заказ на ТС.Дата».
    """
    shipments: list[Shipment] = []
    skipped = {"no_date": 0, "no_cities": 0, "no_amount": 0, "other_period": 0}
    order_types: dict[str, int] = {}
    vat_kinds: dict[str, int] = {}

    for vals in rows[1:]:
        if len(vals) < 20 or not vals[ORDER_COLS["order_type"]]:
            continue
        g = lambda k: vals[ORDER_COLS[k]] if ORDER_COLS[k] < len(vals) else None  # noqa: E731

        ship_date = _date(g("ship_date")) or _date(g("order_date"))
        if not ship_date:
            skipped["no_date"] += 1
            continue
        from_city = str(g("from_city") or "").strip()
        to_city = str(g("to_city") or "").strip()
        if not from_city or not to_city:
            skipped["no_cities"] += 1
            continue
        if only_analyzed and str(g("analyzed") or "").strip().lower() not in ("да", "yes", "true", "1"):
            skipped["other_period"] += 1
            continue

        fact_vat = _num(g("fact_vat"))
        fact_ex = _num(g("fact_exvat"))
        if fact_vat and fact_vat > 0:
            amount, vat_incl = fact_vat, True
        elif fact_ex and fact_ex > 0:
            amount, vat_incl = fact_ex, False
        else:
            skipped["no_amount"] += 1
            continue

        km = _num(g("km"))
        order_type = str(g("order_type") or "").strip()
        vat_kind = str(g("vat_rate") or "").strip() or "—"
        order_types[order_type] = order_types.get(order_type, 0) + 1
        vat_kinds[vat_kind] = vat_kinds.get(vat_kind, 0) + 1

        order_number = str(g("order_number") or "").strip() or None
        shipments.append(Shipment(
            date=ship_date,
            from_text=from_city,
            to_text=to_city,
            from_region_name=str(g("from_region") or "").strip() or None,
            to_region_name=str(g("to_region") or "").strip() or None,
            amount_rub=round(amount, 2),
            distance_km=round(km, 1) if km and km > 0 else None,
            order_type=order_type,
            vat_included=vat_incl,
            order_number=order_number,
            vat_rate_row=_row_vat_rate(g("vat_rate")),
        ))

    summary = {
        "parsed": len(shipments),
        "skipped": skipped,
        "order_types": order_types,
        "vat_kinds": vat_kinds,
        "date_min": min((s.date for s in shipments), default=None),
        "date_max": max((s.date for s in shipments), default=None),
        "source": "1c_orders",
    }
    return shipments, summary


# ---------------------------------------------------------------------- 2. АРМ
# Позиции колонок «АРМ» (0-based, A..AC)
ARM_COLS = {
    "from_fd": 0, "from_region": 1, "from_city": 2,
    "to_fd": 3, "to_region": 4, "to_city": 5,
    "international": 6, "comment": 7,
    "km": 8, "overpost_km": 9, "overbuy_km": 10, "km_total": 11,
    "trips_7m": 12, "fact_7m": 13, "fact_3m_exvat": 14, "fact_1m_exvat": 15,
    "dev_month": 16, "average": 17, "calc_exvat": 18, "calc_vat": 19,
    "etalon_exvat_rub": 20, "etalon_rub": 21,
    "new_etalon_exvat_rub": 22, "new_etalon_rub": 23,
    "etalon_date": 24, "new_dev_pct": 25,
    "approve": 26, "correct": 27, "recalc": 28,
}
def _validate_arm_header(rows: list[list]) -> bool:
    if not rows:
        return False
    head = [_norm_header(v) for v in rows[0][:29]]
    def find(sub: str) -> bool:
        return any(sub in h for h in head if h)
    return find("субъект") and find("город") and find("расст")


def parse_arm(rows: list[list]) -> tuple[list[dict], dict]:
    """Строки листа «АРМ» → список маршрутов (словари) + сводка."""
    routes: list[dict] = []
    for vals in rows[1:]:
        if len(vals) < 6:
            continue
        g = lambda k: vals[ARM_COLS[k]] if ARM_COLS[k] < len(vals) else None  # noqa: E731
        from_city = str(g("from_city") or "").strip()
        to_city = str(g("to_city") or "").strip()
        if not from_city or not to_city:
            continue
        etalon_date = _date(g("etalon_date"))
        routes.append({
            "from_fd": str(g("from_fd") or "").strip(),
            "from_region": str(g("from_region") or "").strip(),
            "from_city": from_city,
            "to_fd": str(g("to_fd") or "").strip(),
            "to_region": str(g("to_region") or "").strip(),
            "to_city": to_city,
            "international": str(g("international") or "").strip(),
            "comment": str(g("comment") or "").strip(),
            "km": _num(g("km")),
            "km_total": _num(g("km_total")),
            "trips_7m": _num(g("trips_7m")),
            "fact_7m": _num(g("fact_7m")),
            "fact_3m_exvat": _num(g("fact_3m_exvat")),
            "fact_1m_exvat": _num(g("fact_1m_exvat")),
            "dev_month": _num(g("dev_month")),
            "average": _num(g("average")),
            "calc_exvat": _num(g("calc_exvat")),
            "calc_vat": _num(g("calc_vat")),
            "etalon_exvat_rub": _num(g("etalon_exvat_rub")),
            "etalon_rub": _num(g("etalon_rub")),
            "new_etalon_exvat_rub": _num(g("new_etalon_exvat_rub")),
            "new_etalon_rub": _num(g("new_etalon_rub")),
            "etalon_date": etalon_date,
            "new_dev_pct": _num(g("new_dev_pct")),
            "approve": str(g("approve") or "").strip(),
            "correct": str(g("correct") or "").strip(),
            "recalc": str(g("recalc") or "").strip(),
        })
    summary = {
        "routes": len(routes),
        "with_fact": sum(1 for r in routes if r["fact_3m_exvat"] is not None),
        "with_new_etalon": sum(1 for r in routes if r["new_etalon_rub"] is not None),
        "source": "arm",
    }
    return routes, summary


# ---------------------------------------------------------------------- 2b. АРМ2 (укороченный)
# Позиции колонок «АРМ2»: A ФО, B Субъект, C Город, D ФО_1, E Субъект_2, F Город_3,
# G Расст. км, H/I Перепроб., J Расст. ВСЕГО, K Для расчета (руб/км с НДС),
# L Эталон (руб), M Новый эталон (руб), N Коррект. расчет, P Дата измен.
ARM2_COLS = {
    "from_fd": 0, "from_region": 1, "from_city": 2,
    "to_fd": 3, "to_region": 4, "to_city": 5,
    "km": 6, "overpost_km": 7, "overbuy_km": 8, "km_total": 9,
    "calc_vat": 10, "etalon_rub": 11, "new_etalon_rub": 12,
    "correct": 13, "etalon_date": 15,
}


def _validate_arm2_header(rows: list[list]) -> bool:
    if not rows:
        return False
    head = [_norm_header(v) for v in rows[0][:18]]
    joined = " ".join(head)
    return "субъект" in joined and "город" in joined and "эталон" in joined


def parse_arm2(rows: list[list]) -> tuple[list[dict], dict]:
    """Строки «АРМ2» → маршруты в том же формате, что и parse_arm (пустые поля None)."""
    routes: list[dict] = []
    for vals in rows[1:]:
        if len(vals) < 6:
            continue
        g = lambda k: vals[ARM2_COLS[k]] if ARM2_COLS[k] < len(vals) else None  # noqa: E731
        from_city = str(g("from_city") or "").strip()
        to_city = str(g("to_city") or "").strip()
        if not from_city or not to_city:
            continue
        route = {k: None for k in (
            "trips_7m", "fact_7m", "fact_3m_exvat", "fact_1m_exvat", "dev_month",
            "average", "calc_exvat", "etalon_exvat_rub", "new_etalon_exvat_rub",
            "new_dev_pct", "approve", "recalc", "international", "comment")}
        route.update({
            "from_fd": str(g("from_fd") or "").strip(),
            "from_region": str(g("from_region") or "").strip(),
            "from_city": from_city,
            "to_fd": str(g("to_fd") or "").strip(),
            "to_region": str(g("to_region") or "").strip(),
            "to_city": to_city,
            "km": _num(g("km")),
            "km_total": _num(g("km_total")),
            "calc_vat": _num(g("calc_vat")),
            "etalon_rub": _num(g("etalon_rub")),
            "new_etalon_rub": _num(g("new_etalon_rub")),
            "etalon_date": _date(g("etalon_date")),
            "correct": str(g("correct") or "").strip(),
        })
        routes.append(route)
    summary = {
        "routes": len(routes),
        "with_fact": 0,
        "with_new_etalon": sum(1 for r in routes if r["new_etalon_rub"] is not None),
        "source": "arm2",
    }
    return routes, summary


# ---------------------------------------------------------------------- 3. Заливка
BULK_REQUIRED = ("фo отправления", "регион отправления", "город отправления",
                 "эталон")


def _bulk_colmap(rows: list[list]) -> Optional[dict[str, int]]:
    if not rows:
        return None
    head = [_norm_header(v) for v in rows[0][:10]]
    def find(*subs) -> Optional[int]:
        for i, h in enumerate(head):
            if h and all(s in h for s in subs):
                return i
        return None
    colmap = {
        "from_fd": find("фo", "отправлени"),
        "from_region": find("регион", "отправлени"),
        "from_city": find("город", "отправлени"),
        "to_fd": find("фo", "прибыти"),
        "to_region": find("регион", "прибыти"),
        "to_city": find("город", "прибыти"),
        "etalon": find("эталон"),
    }
    if colmap["from_city"] is None or colmap["to_city"] is None or colmap["etalon"] is None:
        return None
    return colmap


def parse_bulk(rows: list[list]) -> tuple[list[dict], dict]:
    """Строки листа «Заливка» → эталоны (словари) + сводка."""
    colmap = _bulk_colmap(rows)
    if colmap is None:
        raise ValueError("не найдены колонки «Заливка» (ФО/Регион/Город ×2 + Эталон)")
    out: list[dict] = []
    for vals in rows[1:]:
        g = lambda k: vals[colmap[k]] if colmap[k] is not None and colmap[k] < len(vals) else None  # noqa: E731
        from_city = str(g("from_city") or "").strip()
        to_city = str(g("to_city") or "").strip()
        etalon = _num(g("etalon"))
        if not from_city or not to_city or etalon is None:
            continue
        out.append({
            "from_fd": str(g("from_fd") or "").strip(),
            "from_region": str(g("from_region") or "").strip(),
            "from_city": from_city,
            "to_fd": str(g("to_fd") or "").strip(),
            "to_region": str(g("to_region") or "").strip(),
            "to_city": to_city,
            "etalon_rub_km_exvat": etalon,
        })
    summary = {"routes": len(out), "source": "bulk_etalons"}
    return out, summary


# ---------------------------------------------------------------------- книга целиком
def workbook_sheets(data: bytes) -> list[str]:
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
    names = list(wb.sheetnames)
    wb.close()
    return names


def _sniff_kind(first_rows: list[list]) -> Optional[str]:
    """Определяет тип листа по первым непустым строкам (до 3 строк).

    Возвращает "orders" | "arm" | "bulk" | None. Недельный отчёт
    («Отклонение_от_Эталонов») не должен распознаться: в его Форма_1
    заголовки колонок начинаются с 8-й строки, а первые строки —
    только текстовые пометки.
    """
    head: list[str] = []
    for row in first_rows[:3]:
        for v in row:
            s = _norm_header(v)
            if s:
                head.append(s)
        if len(head) >= 5:
            break
    joined = " | ".join(head)
    if not joined:
        return None
    # заказы: «Вид заказа» + «Статус» + города
    if "вид заказа" in joined and ("статус" in joined or "откуда" in joined):
        return "orders"
    # заливка: явный заголовок или пара «город отправления»+«эталон» без «субъект»
    if "эталонрегиона" in joined:
        return "bulk"
    if "город отправлени" in joined and "эталон" in joined and "субъект" not in joined:
        return "bulk"
    # АРМ: «Субъект»+«Город»+расстояния/эталон/факт
    if ("субъект" in joined and "город" in joined
            and any(k in joined for k in ("расст", "эталон", "факт"))):
        return "arm"
    return None


def _first_rows(ws, n: int = 3, max_col: int = 55) -> list[list]:
    return [[c.value for c in row] for row in ws.iter_rows(max_row=n, max_col=max_col)]


def looks_like_1c_workbook(data: bytes, filename: str = "") -> bool:
    """Детект книги 1С: по именам листов и по сигнатурам заголовков."""
    name = (filename or "").lower()
    if "массовая" in name or "заливка" in name:
        return True
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
    except Exception:
        return False
    try:
        lower = {_norm_header(s) for s in wb.sheetnames}
        if lower & {"заказ", "заказ_бхи_отсортир", "арм", "арм2", "заливка"}:
            return True
        for ws_name in wb.sheetnames[:12]:
            ws = wb[ws_name]
            if _sniff_kind(_first_rows(ws)) is not None:
                return True
        return False
    finally:
        wb.close()


def parse_1c_workbook(data: bytes, filename: str = "") -> dict:
    """Разбирает книгу 1С: заказы + АРМ + заливка (что есть в файле).

    Листы находятся и по именам, и по сигнатуре заголовков (самодельные
    файлы пользователя: «АРМ.xlsx» с листом «Лист_1» и т.п.).

    Возврат: {"orders": [Shipment...], "orders_summary": {...},
              "arm": [...], "arm_summary": {...},
              "bulk": [...], "bulk_summary": {...},
              "sheets": [...]}
    """
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    result: dict = {"sheets": list(wb.sheetnames), "filename": filename}

    # собираем тип каждого листа (по имени и по сигнатуре)
    kinds: dict[str, str] = {}
    for ws_name in wb.sheetnames[:12]:
        nl = _norm_header(ws_name)
        if nl in ("заказ",):
            kinds[ws_name] = "orders"
        elif nl in ("заказ_бхи_отсортир",):
            kinds.setdefault(ws_name, "orders")
        elif nl in ("арм",):
            kinds[ws_name] = "arm"
        elif nl in ("арм2",):
            kinds.setdefault(ws_name, "arm_short")
        elif nl == "заливка":
            kinds[ws_name] = "bulk"
        else:
            sniffed = _sniff_kind(_first_rows(wb[ws_name]))
            if sniffed:
                kinds.setdefault(ws_name, sniffed)
    # «Заказ» приоритетнее «Заказ_БХИ_отсортир» (в полном листе оба вида заказов)
    if "Заказ" in kinds and any(k == "orders" for k in kinds.values()):
        pass  # оба могут остаться; дедуп ниже по факту парсинга

    # 1) заказы
    orders_sheets = [n for n, k in kinds.items() if k == "orders"]
    orders_sheets.sort(key=lambda n: (0 if _norm_header(n) == "заказ" else 1, n))
    if orders_sheets:
        rows = _rows_of(wb[orders_sheets[0]], 55)
        if _validate_order_header(rows):
            shipments, summary = parse_orders(rows)
            if shipments:
                result["orders"] = shipments
                result["orders_summary"] = summary
                result["orders_sheet"] = orders_sheets[0]

    # 2) АРМ (полный приоритетнее укороченного АРМ2)
    arm_sheets = [n for n, k in kinds.items() if k in ("arm", "arm_short")]
    arm_sheets.sort(key=lambda n: (0 if _norm_header(n) == "арм" else 1, n))
    for ws_name in arm_sheets:
        kind = kinds[ws_name]
        if kind == "arm_short":
            rows = _rows_of(wb[ws_name], 18)
            if _validate_arm2_header(rows):
                routes, summary = parse_arm2(rows)
                if routes:
                    result["arm"] = routes
                    result["arm_summary"] = summary
                    result["arm_sheet"] = ws_name
                    break
        else:
            rows = _rows_of(wb[ws_name], 29)
            if _validate_arm_header(rows):
                routes, summary = parse_arm(rows)
                if routes:
                    result["arm"] = routes
                    result["arm_summary"] = summary
                    result["arm_sheet"] = ws_name
                    break

    # 3) заливка эталонов
    for ws_name in [n for n, k in kinds.items() if k == "bulk"]:
        rows = _rows_of(wb[ws_name], 10)
        try:
            bulk, summary = parse_bulk(rows)
            if bulk:
                result["bulk"] = bulk
                result["bulk_summary"] = summary
                break
        except ValueError:
            continue

    wb.close()
    return result