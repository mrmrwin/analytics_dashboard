"""Парсинг выгрузки фактических отгрузок из 1С (XLSX/CSV).

Ожидаемый источник (по ТЗ): раздел 1С «УАТ — Заказы на ТС» / отчёт по
фактическим отгрузкам, виды заказов БХИ и экспедирование. Точный формат
выгрузки неизвестен, поэтому парсер эвристический:
- автоматически находит строку заголовка (по синонимам колонок);
- маппит колонки: дата, вид заказа, откуда, куда, сумма/ставка, пробег, вес;
- чистит суммы ("1 234,56 руб." -> 1234.56) и даты (различные форматы);
- фильтрует виды заказов (БХИ/экспедирование), если такая колонка есть;
- из адресов извлекает текст города для гео-резолвинга (отдельный шаг).

НДС: уровень "с НДС / без НДС" задаётся для всей выгрузки при загрузке
(флаг vat_included); колонка "НДС" в файле на нормализацию не влияет.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime, timedelta
from typing import Optional

from .geo_data import COLUMN_SYNONYMS, ORDER_TYPE_FILTERS
from .models import Shipment

REQUIRED_FIELDS = ("date", "from", "to", "amount")


class ParseError(Exception):
    pass


# ---------------------------------------------------------------------- числа и даты
# непрерывный "числовый суп": цифры с разделителями пробел/точка/запятая
_NUM_RE = re.compile(r"[-+]?\d(?:[ \u00a0.,]*\d)*")
_THOUSANDS_RE = re.compile(r"\d{1,3}(?:\.\d{3})+")


def parse_number(value) -> Optional[float]:
    """'1 234,56 руб.' -> 1234.56; '1.234,56' -> 1234.56; '590' -> 590.0.

    Российский формат 1С: пробел/неразрывный пробел — разделитель тысяч,
    запятая — десятичный. Точка как разделитель тысяч ('1.234') тоже
    поддерживается. Одиночная точка после 1–3 цифр без других разделителей
    считается десятичной ('1.5' -> 1.5).
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().lower()
    if not s or s in ("-", "—", "н/д", "нет"):
        return None
    s = s.replace("руб", "").replace("р.", "").replace("₽", "").replace("км", "").strip()
    m = _NUM_RE.search(s)
    if not m:
        return None
    num = m.group(0).replace("\u00a0", "").replace(" ", "").rstrip(".,")
    if not num or num in ("-", "+"):
        return None
    if "," in num:
        # запятая — десятичный разделитель; точка — тысячи
        num = num.replace(".", "").replace(",", ".")
    elif _THOUSANDS_RE.fullmatch(num):
        # '1.234' / '12.345.678' без запятой — разделитель тысяч
        num = num.replace(".", "")
    try:
        return float(num)
    except ValueError:
        return None


_DATE_FORMATS = (
    "%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y",
    "%d.%m.%g", "%Y/%m/%d",
)


def parse_date(value) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Excel-серийник: выгрузки 1С часто хранят дату как обычное число
        # (ячейка без date-формата). Отсчёт Excel — 1899-12-30; диапазон
        # 20000..80000 (~1954..2119) отсекает случайные числа вроде пробегов.
        if 20000 <= value <= 80000:
            return date.fromordinal(date(1899, 12, 30).toordinal() + int(value))
        return None
    s = str(value).strip()
    if not s:
        return None
    # дата с временем; часы могут быть однозначными ('11.12.2026 9:29:44')
    s = re.sub(r"\s+\d{1,2}:\d{2}(:\d{2})?", "", s)
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------- заголовки и колонки
def _norm_header(value) -> str:
    s = str(value or "").lower().replace("ё", "е")
    s = re.sub(r"[^a-zа-я0-9 ]", " ", s)
    return " " + " ".join(s.split()) + " "


def detect_header(rows: list[list]) -> tuple[int, dict[str, int]]:
    """Ищет строку заголовка и маппит 'поле -> номер колонки'.

    Возвращает (index строки заголовка, mapping). Бросает ParseError,
    если заголовок не найден.
    """
    best_idx, best_map, best_score = -1, {}, 0
    for i, row in enumerate(rows[:30]):
        mapping: dict[str, int] = {}
        score = 0
        for j, cell in enumerate(row):
            h = _norm_header(cell)
            if not h.strip():
                continue
            for synonym, field in COLUMN_SYNONYMS.items():
                if synonym not in h:
                    continue
                # 'Расходы.Ставка НДС' — процент налога: слабое synonym
                # 'ставка' не должно забирать НДС-колонку под сумму (баг
                # 15.12.2026: в выгрузке сумма заказа становилась 22 руб —
                # из значения '22%'). Заголовки с сильными синонимами
                # суммы ('Сумма с НДС') — легитимны.
                if field == "amount" and "ндс" in h and not any(
                        w in h for w in ("сумма", "стоимост", "выручк", "итого")):
                    continue
                if field not in mapping:  # первое совпадение выигрывает
                    mapping[field] = j
                    score += 1
                break
        if score > best_score:
            best_idx, best_map, best_score = i, mapping, score
    missing = [f for f in REQUIRED_FIELDS if f not in best_map]
    if best_score < 2 or missing:
        raise ParseError(
            "не найдена строка заголовка выгрузки (ожидаются колонки: дата, "
            f"откуда, куда, сумма/ставка; не хватает: {', '.join(missing) or '—'})"
        )
    return best_idx, best_map


def extract_city_text(value) -> str:
    """Из адреса/названия пункта извлекает правдоподобный текст города."""
    s = str(value or "").strip()
    if not s:
        return ""
    s = re.sub(r"^\d{6},?\s*", "", s)                       # почтовый индекс
    # явный маркер города
    m = re.search(
        r"(?:г\.|город|пос\.|посёлок|п\.|рп|с\.|село|д\.|деревня)\s*[«\"']?([А-ЯЁA-Z][\w.\- ]{2,})",
        s,
    )
    if m:
        return m.group(1).strip().rstrip(",.")
    # без маркера: убираем название области/края и берём первое слово
    s2 = re.sub(r"(область|обл\.|край|республика|респ\.|округ|област\w+)", "", s, flags=re.I)
    parts = [p.strip() for p in re.split(r"[,;/]", s2) if p.strip()]
    for p in parts:
        if re.fullmatch(r"\d+", p):
            continue
        word = re.split(r"\s+", p)[0].strip(".—-,")
        if len(word) >= 3 and not word.lower().startswith(("ул", "шоссе", "тупик", "переулок")):
            return word
    return parts[0] if parts else s


def _row_get(row: list, mapping: dict, field: str):
    j = mapping.get(field)
    if j is None or j >= len(row):
        return None
    return row[j]


def parse_rows(rows: list[list], vat_included: bool = True,
               filename: str = "") -> tuple[list[Shipment], dict]:
    """Парсит строки таблицы в отгрузки + статистику/предупреждения."""
    header_idx, mapping = detect_header(rows)
    data_rows = rows[header_idx + 1:]

    shipments: list[Shipment] = []
    skipped = {"no_date": 0, "no_city": 0, "no_amount": 0, "other_type": 0, "empty": 0}
    # примеры сырых значений пропущенных строк — чтобы в сводке было видно,
    # что именно не распарсилось (баг: «у всех заказов есть дата», а
    # no_date=157; без примеров причина не находилась)
    skip_samples: dict[str, list[str]] = {"no_date": [], "no_city": [], "no_amount": []}
    order_types_seen: set[str] = set()

    def _sample(bucket: list, value) -> None:
        if len(bucket) < 5:
            bucket.append(repr(value)[:80])

    for row in data_rows:
        if not row or all(c is None or str(c).strip() == "" for c in row):
            skipped["empty"] += 1
            continue

        d = parse_date(_row_get(row, mapping, "date"))
        if d is None:
            skipped["no_date"] += 1
            _sample(skip_samples["no_date"], _row_get(row, mapping, "date"))
            continue

        from_text = extract_city_text(_row_get(row, mapping, "from"))
        to_text = extract_city_text(_row_get(row, mapping, "to"))
        if not from_text or not to_text:
            skipped["no_city"] += 1
            _sample(skip_samples["no_city"],
                    (_row_get(row, mapping, "from"), _row_get(row, mapping, "to")))
            continue

        amount = parse_number(_row_get(row, mapping, "amount"))
        if amount is None or amount <= 0:
            skipped["no_amount"] += 1
            _sample(skip_samples["no_amount"], _row_get(row, mapping, "amount"))
            continue

        order_number_raw = _row_get(row, mapping, "order_number")
        order_number = str(order_number_raw).strip() if order_number_raw else None

        order_type = str(_row_get(row, mapping, "order_type") or "").strip()
        order_types_seen.add(order_type)
        if order_type:
            ot_norm = order_type.lower().replace("ё", "е")
            if ORDER_TYPE_FILTERS and not any(f in ot_norm for f in ORDER_TYPE_FILTERS):
                skipped["other_type"] += 1
                continue

        distance = parse_number(_row_get(row, mapping, "distance"))
        shipments.append(Shipment(
            date=d.isoformat(),
            from_text=from_text,
            to_text=to_text,
            amount_rub=round(amount, 2),
            distance_km=round(distance, 1) if distance and distance > 0 else None,
            order_type=order_type,
            order_number=order_number or None,
            vat_included=vat_included,
        ))

    if not shipments:
        raise ParseError(
            "в файле не найдено подходящих строк "
            f"(пропущено: {skipped}; виды заказов в файле: {sorted(order_types_seen) or '—'})"
        )

    summary = {
        "filename": filename,
        "header_row": header_idx + 1,
        "columns": {v: k for k, v in mapping.items()},
        "total_rows": len(data_rows),
        "parsed": len(shipments),
        "skipped": skipped,
        "skip_samples": {k: v for k, v in skip_samples.items() if v},
        "order_types": sorted(order_types_seen),
        "date_min": min(s.date for s in shipments),
        "date_max": max(s.date for s in shipments),
        "vat_included": vat_included,
    }
    return shipments, summary


# ---------------------------------------------------------------------- чтение файлов
def read_table(data: bytes, filename: str) -> list[list]:
    """Читает XLSX (первый лист) или CSV/XLS в список строк."""
    name = (filename or "").lower()
    if name.endswith((".xlsx", ".xlsm")):
        return _read_xlsx(data)
    if name.endswith(".xls"):
        raise ParseError("старый формат .xls не поддерживается; пересохраните в .xlsx или .csv")
    return _read_csv(data)


def _read_xlsx(data: bytes) -> list[list]:
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover
        raise ParseError("для XLSX нужен пакет openpyxl") from exc
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    rows = []
    for row in ws.iter_rows(values_only=True):
        rows.append(list(row))
        if len(rows) > 20000:
            break
    wb.close()
    return rows


def _read_csv(data: bytes) -> list[list]:
    text = None
    for enc in ("utf-8-sig", "cp1251", "utf-8"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ParseError("не удалось определить кодировку CSV (ожидались UTF-8 или Windows-1251)")
    sample = text[:8192]
    delim = ";"
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t|")
        delim = dialect.delimiter
    except csv.Error:
        counts = {d: sample.count(d) for d in (";", ",", "\t", "|")}
        delim = max(counts, key=counts.get) if max(counts.values()) > 0 else ";"
    rows = []
    for row in csv.reader(io.StringIO(text), delimiter=delim):
        rows.append(row)
        if len(rows) > 20000:
            break
    return rows


def parse_file(data: bytes, filename: str, vat_included: bool = True):
    """Полный цикл: байсы -> (shipments, summary)."""
    rows = read_table(data, filename)
    return parse_rows(rows, vat_included=vat_included, filename=filename)


# ---------------------------------------------------------------------- агрегация по направлению
def shipment_matches(s: Shipment, from_region_id: Optional[int],
                     to_region_id: Optional[int],
                     from_city_id: Optional[int] = None,
                     to_city_id: Optional[int] = None) -> bool:
    """Соответствие отгрузки направлению: по регионам (и опционально городам)."""
    if from_region_id is not None and s.from_region_id != from_region_id:
        return False
    if to_region_id is not None and s.to_region_id != to_region_id:
        return False
    if from_city_id is not None and s.from_city_id != from_city_id:
        return False
    if to_city_id is not None and s.to_city_id != to_city_id:
        return False
    return True


def _window_stats(shipments: list[Shipment], vat_rate: float) -> dict:
    """Средневзвешенная ставка руб/км (с НДС) = сумма / километраж."""
    n = 0
    total_amount_vat = 0.0
    total_km = 0.0
    km_estimated = 0
    per_km_values = []
    for s in shipments:
        rate = s.rub_per_km(vat_rate)
        if rate is None:
            continue
        n += 1
        amount = s.amount_rub * (1 + vat_rate) if not s.vat_included else s.amount_rub
        total_amount_vat += amount
        km = s.distance_km or 0.0
        total_km += km
        if s.distance_estimated:
            km_estimated += 1
        per_km_values.append(rate)
    weighted = (total_amount_vat / total_km) if total_km > 0 else None
    simple = (sum(per_km_values) / len(per_km_values)) if per_km_values else None
    return {
        "shipments": n,
        "total_amount_vat_rub": round(total_amount_vat, 2),
        "total_km": round(total_km, 1),
        "km_estimated_rows": km_estimated,
        "rub_per_km_weighted": round(weighted, 2) if weighted else None,
        "rub_per_km_simple": round(simple, 2) if simple else None,
    }


def aggregate_1c(shipments: list[Shipment], today: date, vat_rate: float,
                 months_window: int = 3) -> dict:
    """Разбивает отгрузки на '3 месяца' и 'текущий месяц', считает средние.

    Возврат: {"three_months": {...}, "current_month": {...}} — каждая половина
    в формате _window_stats + границы периодов.
    """
    start_3m = today - timedelta(days=30 * months_window)
    start_cur = today.replace(day=1)

    def in_window(s: Shipment, start: date) -> bool:
        try:
            d = date.fromisoformat(s.date)
        except ValueError:
            return False
        return start <= d <= today

    three = [s for s in shipments if in_window(s, start_3m)]
    cur = [s for s in shipments if in_window(s, start_cur)]

    st3 = _window_stats(three, vat_rate)
    stc = _window_stats(cur, vat_rate)
    st3["period"] = f"{start_3m.isoformat()} — {today.isoformat()}"
    stc["period"] = f"{start_cur.isoformat()} — {today.isoformat()}"
    return {
        "three_months": st3,
        "current_month": stc,
        "all_time": _window_stats(shipments, vat_rate),
    }