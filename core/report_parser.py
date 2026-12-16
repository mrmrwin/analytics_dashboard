"""Парсер еженедельного отчёта аналитика «Отклонение_от_Эталонов_на_ГГГГ.ММ.ДД.xlsx».

Структура отчёта (проверено на боевом файле от 07.12.2026):
- лист «Форма_1»: строка заголовка (cols A..AM), далее строки-направления:
    D/E/F  — ФО/Регион/Город отправления
    G/H/I  — ФО/Регион/Город прибытия
    J/K/L/M— Расст. по карте / перепробегPost / перепробегПокуп / Расст. ВСЕГО, км
    N      — Кол-во поездок
    O/P/Q  — Эталон: Руб/км, Руб, Дата установки
    R/S/T/U— Факт за период: Руб/км2, Руб2, Отклонение, Дата последней отгрузки
    V/W/X/Y— Экспедирование, Комментарии Аналитика (здесь ставки АТИ!), комм. ВБ, Логиста
    Z/AA   — Новый эталон на месяц при согласовании: Руб/км., Руб.
    AB..AG — история предыдущих эталонов
- лист «Новые_эталоны»: журнал изменений эталонов (регион/город/предыдущий/текущий/изм%/комментарий).

Из комментариев аналитика извлекаются ставки АТИ («На АТИ обл-обл 106 руб/км»,
«На АТИ 110 руб/км. Оставляю без изменений» и т.п.) — они становятся
ручным источником ATI для расчёта рекомендации.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, asdict, field
from datetime import date, datetime
from typing import Optional

# канонические имена колонок Форма_1 (по заголовку строки) → логическое поле
FORM1_COLUMNS: dict[str, str] = {
    "ФО отправления": "from_fd",
    "Регион отправления": "from_region",
    "Город отправления": "from_city",
    "ФО прибытия": "to_fd",
    "Регион прибытия": "to_region",
    "Город прибытия": "to_city",
    "Расст. по карте, км": "map_km",
    "Перепробег по Пост-ку, км": "overpost_km",
    "Перепробег по Покуп-лю, км": "overbuy_km",
    "Расст. ВСЕГО, км": "distance_km",
    "Кол-во поездок": "trips",
    "Руб/км": "etalon_rate",          # текущий эталон (колонка O)
    "Руб": "etalon_rub",
    "Дата установки": "etalon_date",
    "Руб/км2": "actual_rate",          # факт за период отчёта (R)
    "Руб2": "actual_rub",
    "Отклон. факта от актуал. эталона": "deviation",
    "Дата последней отгрузки": "last_shipment_date",
    "Экспедирование, руб": "forwarding_rub",
    "Комментарии Аналитика": "analyst_comment",
    "Комментарий Валерия Борисовича": "vb_comment",
    "Комментарии Логиста": "logist_comment",
    "Руб/км.": "new_etalon_rate",      # новый эталон при согласовании (Z)
    "Руб.": "new_etalon_rub",
}

# извлечение ставок АТИ из комментариев
_ATI_NUM_RE = re.compile(r"(\d{2,3}(?:[.,]\d{1,2})?)\s*руб\s*/\s*км", re.I)
_ATI_WORD_RE = re.compile(r"АТИ", re.I)
# исторические отсылки («ставка была на уровне 126») — не текущие данные АТИ
_ATI_HISTORICAL_RE = re.compile(
    r"(была|было|был\b|на уровне|ранее|прошл|в (январе|феврале|марте|апреле|мае|июне|"
    r"июле|августе|сентябре|октябре|ноябре|декабре))", re.I)
_ATI_REGION_RE = re.compile(r"(обл|кра[йя]\b|края|респ|округ)", re.I)
_ATI_CITY_PAIR_RE = re.compile(r"[а-яё][а-яё\-\.\s]{2,20}\s*-\s*[а-яё][а-яё\-\.\s]{1,20}\s*$", re.I)


@dataclass
class ReportRoute:
    """Одно направление из FORM_1."""
    from_region: str = ""
    from_city: str = ""
    to_region: str = ""
    to_city: str = ""
    from_fd: str = ""
    to_fd: str = ""
    distance_km: Optional[float] = None
    trips: Optional[int] = None
    etalon_rate: Optional[float] = None       # текущий эталон руб/км
    etalon_date: Optional[str] = None
    actual_rate: Optional[float] = None       # факт за период отчёта
    actual_rub: Optional[float] = None
    deviation: Optional[float] = None
    last_shipment_date: Optional[str] = None
    new_etalon_rate: Optional[float] = None   # новый эталон (колонка Z)
    analyst_comment: str = ""

    @property
    def key(self) -> str:
        return f"{self.from_city}|{self.to_city}"


@dataclass
class ParsedReport:
    filename: str = ""
    period: str = ""                # напр. "9 ноября - 7 декабря"
    etalon_month: str = ""          # напр. "ДЕКАБ"
    extraction_note: str = ""       # напр. "* выгрузка 07.12.2026 в 16:20"
    routes: list = field(default_factory=list)   # list[ReportRoute]
    new_etalons: list = field(default_factory=list)  # журнал "Новые_эталоны"
    ati_mentions: list = field(default_factory=list)  # извлечённые ставки АТИ

    def to_dict(self) -> dict:
        return asdict(self)


def _num(v) -> Optional[float]:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(" ", "").replace("\u00a0", "")
    if not s:
        return None
    s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _date_str(v) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    s = str(v).strip()
    return s or None


def extract_ati_rates(comment: str) -> list[dict]:
    """Достаёт ТЕКУЩИЕ ставки АТИ из комментария аналитика.

    'На АТИ обл-обл 106 руб/км...'        -> [{"rate": 106.0, "kind": "region"}]
    'Киров-Наб.Челны 142 руб/км'          -> [{"rate": 142.0, "kind": "city"}]
    'На АТИ 110 руб/км.'                  -> [{"rate": 110.0, "kind": "any"}]
    'В ноябре ставка была на уровне 126'  -> игнорируется (историческая отсылка)
    """
    if not comment or not _ATI_WORD_RE.search(comment):
        return []
    low = comment.lower().replace("ё", "е")
    ati_pos = low.find("ати")
    out = []
    for m in _ATI_NUM_RE.finditer(comment):
        if m.start() < ati_pos:
            continue  # число до упоминания АТИ — не его ставка
        before = low[max(0, m.start() - 120):m.start()]
        tail = before[-60:]
        if _ATI_HISTORICAL_RE.search(tail):
            continue
        if _ATI_REGION_RE.search(tail):
            kind = "region"
        elif _ATI_CITY_PAIR_RE.search(tail.replace("\u00a0", " ")):
            kind = "city"
        else:
            kind = "any"
        out.append({"rate": _num(m.group(1)), "kind": kind,
                    "snippet": comment.strip()[:200]})
    return out


def _find_header_row(rows: list[list], max_scan: int = 30) -> Optional[tuple[int, dict]]:
    """Ищет строку заголовка Форма_1 и маппит колонки по каноническим именам."""
    for i, row in enumerate(rows[:max_scan]):
        mapping: dict[str, int] = {}
        for j, cell in enumerate(row):
            s = str(cell or "").strip().replace("\n", " ")
            s = re.sub(r"\s+", " ", s)
            if s in FORM1_COLUMNS and FORM1_COLUMNS[s] not in mapping.values():
                mapping[FORM1_COLUMNS[s]] = j
        # заголовок найден, если есть ключевые колонки направления
        if {"from_region", "from_city", "to_region", "to_city"} <= set(mapping):
            return i, mapping
    return None


def parse_report_xlsx(data: bytes, filename: str = "") -> ParsedReport:
    """Парсит отчёт «Отклонение_от_Эталонов» (лист Форма_1 + Новые_эталоны)."""
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("для XLSX нужен openpyxl") from exc

    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    report = ParsedReport(filename=filename)

    if "Форма_1" not in wb.sheetnames:
        # может, лист называется иначе — ищем по содержимому
        target = None
        for name in wb.sheetnames:
            ws = wb[name]
            for row in ws.iter_rows(min_row=1, max_row=30, max_col=40):
                vals = {str(c.value or "").strip() for c in row}
                if "Регион отправления" in vals and "Город прибытия" in vals:
                    target = name
                    break
            if target:
                break
        if target is None:
            raise ValueError(
                "в файле не найден лист «Форма_1» с колонками «Регион отправления»/«Город прибытия» — "
                "это не формат недельного отчёта?")
    ws = wb["Форма_1"] if "Форма_1" in wb.sheetnames else wb[target]

    # метаданные из шапки: «Отклонение среднего факта за ПЕРИОД от эталона на МЕСЯЦ»
    head_cells = []
    for row in ws.iter_rows(min_row=1, max_row=8, max_col=15):
        for c in row:
            if c.value is not None:
                head_cells.append(str(c.value))
    head_text = " | ".join(head_cells)
    m = re.search(r"Отклонение среднего факта за\s+(.+?)\s+от эталона на\s+(\w+)",
                  head_text, re.I)
    if m:
        report.period = m.group(1).strip(" |")
        report.etalon_month = m.group(2)
    m2 = re.search(r"\*\s*(выгрузка[^|]*)", head_text, re.I)
    if m2:
        report.extraction_note = m2.group(1).strip()

    # строки направлений
    rows_all = [[c.value for c in row] for row in ws.iter_rows(max_col=40)]
    found = _find_header_row(rows_all)
    if found is None:
        raise ValueError("не найдена строка заголовка в «Форма_1»")
    header_idx, mapping = found

    for vals in rows_all[header_idx + 1:]:
        def get(field_name: str):
            j = mapping.get(field_name)
            return vals[j] if j is not None and j < len(vals) else None

        from_city = str(get("from_city") or "").strip()
        to_city = str(get("to_city") or "").strip()
        from_region = str(get("from_region") or "").strip()
        to_region = str(get("to_region") or "").strip()
        if not from_city or not to_city:
            continue
        # пропускаем итоговые/пустые строки
        if not any([get("trips"), get("actual_rub"), get("etalon_rate")]):
            continue
        comment = str(get("analyst_comment") or "").strip()
        route = ReportRoute(
            from_region=from_region, from_city=from_city,
            to_region=to_region, to_city=to_city,
            from_fd=str(get("from_fd") or "").strip(),
            to_fd=str(get("to_fd") or "").strip(),
            distance_km=_num(get("distance_km")),
            trips=int(_num(get("trips")) or 0) or None,
            etalon_rate=_num(get("etalon_rate")),
            etalon_date=_date_str(get("etalon_date")),
            actual_rate=_num(get("actual_rate")),
            actual_rub=_num(get("actual_rub")),
            deviation=_num(get("deviation")),
            last_shipment_date=_date_str(get("last_shipment_date")),
            new_etalon_rate=_num(get("new_etalon_rate")),
            analyst_comment=comment,
        )
        report.routes.append(route)
        for ati in extract_ati_rates(comment):
            report.ati_mentions.append({
                "route": route.key,
                "from_region": from_region, "from_city": from_city,
                "to_region": to_region, "to_city": to_city,
                **ati,
            })

    # лист «Новые_эталоны»
    if "Новые_эталоны" in wb.sheetnames:
        ws2 = wb["Новые_эталоны"]
        rows2 = [[c.value for c in row] for row in ws2.iter_rows(max_col=12)]
        hdr_idx = None
        for i, row in enumerate(rows2):
            cells = [str(v or "").strip() for v in row]
            if "Регион отправления" in cells and "Текущий эталон, руб/км" in cells:
                hdr_idx = i
                hdr = cells
                break
        if hdr_idx is not None:
            col = {name: hdr.index(name) for name in hdr if name}
            for row in rows2[hdr_idx + 1:]:
                def g2(name):
                    j = col.get(name)
                    return row[j] if j is not None and j < len(row) else None
                fr = str(g2("Регион отправления") or "").strip()
                fc = str(g2("Город отправления") or "").strip()
                if not fr and not fc:
                    continue
                report.new_etalons.append({
                    "from_region": fr,
                    "from_city": fc,
                    "to_region": str(g2("Регион прибытия") or "").strip(),
                    "to_city": str(g2("Город прибытия") or "").strip(),
                    "prev_rate": _num(g2("Предыдущий эталон, руб/км")),
                    "curr_rate": _num(g2("Текущий эталон, руб/км")),
                    "change_pct": _num(g2("Изм., %")),
                    "over_km": _num(g2("Перепробег, км")),
                    "comment": str(g2("Комментарий") or "").strip(),
                })
                for ati in extract_ati_rates(str(g2("Комментарий") or "")):
                    report.ati_mentions.append({
                        "route": f"{fc}|{g2('Город прибытия')}",
                        "from_region": fr, "from_city": fc,
                        "to_region": str(g2("Регион прибытия") or "").strip(),
                        "to_city": str(g2("Город прибытия") or "").strip(),
                        **ati,
                    })
    wb.close()
    return report


def auto_fill_ati_from_report(store, report: "ParsedReport") -> int:
    """Сохраняет извлечённые ставки АТИ как ручные источники (не перезаписывая).

    Ключи — по нормализованным названиям регионов/городов; они совпадают
    с ключами, которые ищет analytics.manual_ati_sources при запросе направления.
    Возвращает число заполненных направлений.
    """
    from .geo import normalize
    now = datetime.now().isoformat(timespec="seconds")
    filled = 0
    touched: set[str] = set()
    for m in report.ati_mentions:
        rate = m.get("rate")
        if not rate:
            continue
        keys = []
        fr, tr = normalize(m.get("from_region") or ""), normalize(m.get("to_region") or "")
        fc, tc = normalize(m.get("from_city") or ""), normalize(m.get("to_city") or "")
        if fr and tr:
            keys.append(f"n:{fr}|{tr}")
        if fc and tc:
            keys.append(f"n:{fc}|{tc}")
        if not keys:
            continue
        new_region = rate if m.get("kind") in ("region", "any") else None
        new_city = rate if m.get("kind") == "city" else None
        is_new = not (set(keys) & touched)

        existing = None
        for k in keys:
            got = store.manual_ati_get(k)
            if got:
                existing = got
                break
        if existing:
            old_payload, _ts = existing
            touched |= set(keys)
            if not str(old_payload.get("source", "")).startswith("report"):
                continue  # ручной /ati важнее автозаполнения
            # мержим: дополняем пустые слоты (город-город + область-область)
            merged = dict(old_payload)
            if merged.get("region_rate") is None:
                merged["region_rate"] = new_region
            if merged.get("city_rate") is None:
                merged["city_rate"] = new_city
            merged["comment"] = (m.get("snippet") or merged.get("comment") or "")[:300]
            merged["saved_at"] = now
            for key in keys:
                store.manual_ati_set(key, merged)
            continue

        payload = {
            "region_rate": new_region,
            "city_rate": new_city,
            "comment": (m.get("snippet") or "")[:300],
            "source": f"report:{report.filename}",
            "from_text": f"{m.get('from_city')}, {m.get('from_region')}",
            "to_text": f"{m.get('to_city')}, {m.get('to_region')}",
            "saved_at": now,
        }
        for key in keys:
            store.manual_ati_set(key, payload)
        touched |= set(keys)
        if is_new:
            filled += 1
    return filled


def save_report(store, report: "ParsedReport",
                dev_threshold: float = 0.10) -> dict:
    """Сохраняет отчёт в хранилище + автозаполнение АТИ + сводка для ответа."""
    routes = [asdict(r) for r in report.routes]
    meta = {
        "period": report.period,
        "etalon_month": report.etalon_month,
        "extraction_note": report.extraction_note,
        "ati_mentions": len(report.ati_mentions),
        "new_etalons": len(report.new_etalons),
    }
    report_id = store.report_add(report.filename, meta, routes)
    ati_filled = auto_fill_ati_from_report(store, report)

    # кандидаты на пересмотр эталона: большое отклонение и новый эталон ещё не задан
    candidates = [
        r for r in report.routes
        if r.deviation is not None and abs(r.deviation) >= dev_threshold
        and r.new_etalon_rate is None
    ]
    candidates.sort(key=lambda r: -abs(r.deviation or 0))
    top_dev = [{
        "route": f"{r.from_city} → {r.to_city}",
        "from": f"{r.from_region} / {r.from_city}",
        "to": f"{r.to_region} / {r.to_city}",
        "actual_rate": r.actual_rate,
        "etalon_rate": r.etalon_rate,
        "deviation_pct": round(r.deviation * 100, 1) if r.deviation is not None else None,
        "trips": r.trips,
    } for r in candidates[:7]]

    return {
        "report_id": report_id,
        "filename": report.filename,
        "period": report.period,
        "etalon_month": report.etalon_month,
        "routes_total": len(routes),
        "ati_filled": ati_filled,
        "new_etalons": len(report.new_etalons),
        "dev_candidates": top_dev,
        "dev_candidates_total": len(candidates),
    }


def find_route(report: ParsedReport, from_text: str, to_text: str) -> Optional[ReportRoute]:
    """Ищет направление в отчёте по текстам (нечёткое: вхождение/совпадение нормализованных)."""
    from .geo import match_region, normalize
    q_from = normalize(from_text)
    q_to = normalize(to_text)
    best, best_score = None, 0
    for r in report.routes:
        score = 0
        rf, tf = normalize(r.from_city), normalize(r.to_city)
        rfr, rtr = normalize(r.from_region), normalize(r.to_region)
        # регион из запроса
        q_from_region = match_region(from_text)
        q_to_region = match_region(to_text)
        if q_from_region and normalize(q_from_region) == rfr:
            score += 3
        if q_to_region and normalize(q_to_region) == rtr:
            score += 3
        # город из запроса
        if q_from and (q_from in rf or rf in q_from or any(
                t in q_from for t in rf.split() if len(t) > 3)):
            score += 2
        if q_to and (q_to in tf or tf in q_to or any(
                t in q_to for t in tf.split() if len(t) > 3)):
            score += 2
        if score > best_score:
            best, best_score = r, score
    return best if best_score >= 4 else None