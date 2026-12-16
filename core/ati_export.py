"""Парсер экспорта ставок АТИ.SU (файлы, скачиваемые с сайта АТИ).

Точный формат выгрузки заранее неизвестен — парсер толерантный: ищет пары
колонок «откуда/куда» + «ставка» (опционально расстояние, дата, регионы/города)
и сохраняет каждый маршрут как ручную ставку АТИ (source="ati_export").
Эти ставки используются в расчёте наравне с введёнными вручную
(`/ati ...`) — как замена платной лицензии «API Средних ставок».

Защита от ложных срабатываний: файлы выгрузки 1С (с колонками «Вид заказа»,
«Статус», «Ставка НДС») под детект НЕ попадают — «Ставка НДС» исключена из
кандидатов в ставки, а 1С-маркеры presence блокируют распознавание.
"""

from __future__ import annotations

import re
from typing import Optional

# маркеры, которые точно означают «это не экспорт АТИ»
_NOT_ATI_MARKERS = ("вид заказа", "статус", "заказ на тс", "расходы",
                    "грузоотправител", "факт_ставк", "эталон с ндс")

_FROM_HINTS = ("откуда", "отправлени", "погрузк", "from", "направлен")
_TO_HINTS = ("куда", "прибыт", "выгруз", " to ", "to_", "destination", "назначен")
_RATE_HINTS = ("ставк", "средня", "руб/км", "руб._км", "rate", "цена", "стоимост",
               "price", "руб/км")
_DIST_HINTS = ("расст", "пробег", "дистан", "distance")
_DATE_HINTS = ("дата", "период", "date")
_EXCLUDE_IN_RATE = ("ндс", "vat", "%")


def _norm(v) -> str:
    s = str(v or "").lower().replace("ё", "е")
    s = re.sub(r"[^a-zа-я0-9/_. ]", " ", s)
    return " " + " ".join(s.split()) + " "


def _find_col(head: list[str], hints: tuple, exclude: tuple = (),
              skip_cols=frozenset()) -> Optional[int]:
    for i, h in enumerate(head):
        if i in skip_cols or not h.strip():
            continue
        if any(x in h for x in exclude):
            continue
        if any(hint in h for hint in hints):
            return i
    return None


def detect_ati_export(rows: list[list]) -> Optional[dict]:
    """Ищет строку заголовка экспорта АТИ. Возвращает colmap или None."""
    for row in rows[:15]:
        head = [_norm(v) for v in row]
        joined = " ".join(head)
        if any(marker in joined for marker in _NOT_ATI_MARKERS):
            return None  # выгрузка 1С — не экспорт АТИ
        from_col = _find_col(head, _FROM_HINTS)
        if from_col is None:
            continue
        # «откуда» содержит «куда» — исключаем уже занятые колонки
        to_col = _find_col(head, _TO_HINTS, skip_cols={from_col})
        if to_col is None:
            continue
        rate_col = _find_col(head, _RATE_HINTS, exclude=_EXCLUDE_IN_RATE,
                             skip_cols={from_col, to_col})
        if rate_col is None:
            continue
        colmap = {
            "header_row": rows.index(row),
            "from": from_col, "to": to_col, "rate": rate_col,
            "distance": _find_col(head, _DIST_HINTS, exclude=_EXCLUDE_IN_RATE),
            "date": _find_col(head, _DATE_HINTS),
            "from_region": _find_col(head, ("регион отправл", "регион погрузк",
                                            "область отправл", "субъект отправл")),
            "to_region": _find_col(head, ("регион прибыт", "регион выгруз",
                                          "область прибыт", "субъект прибыт")),
        }
        return colmap
    return None


def _rate_value(v) -> Optional[float]:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        return f if 1 <= f <= 10000 else None
    s = str(v).strip().lower().replace("руб", "").replace("₽", "").strip()
    s = s.replace(" ", "").replace("\u00a0", "")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    else:
        s = s.replace(",", ".")
    try:
        f = float(s)
        return f if 1 <= f <= 10000 else None
    except ValueError:
        return None


def _cell(v) -> str:
    return str(v or "").strip()


def parse_ati_export(rows: list[list], colmap: dict) -> tuple[list[dict], dict]:
    """Строки экспорта → список маршрутов со ставками + сводка."""
    from .geo import city_key, normalize

    h = colmap["header_row"]
    entries: list[dict] = []
    skipped = 0
    for row in rows[h + 1:]:
        def g(key):
            j = colmap.get(key)
            return row[j] if j is not None and j < len(row) else None

        rate = _rate_value(g("rate"))
        from_text = _cell(g("from"))
        to_text = _cell(g("to"))
        if rate is None or not from_text or not to_text:
            skipped += 1
            continue
        from_region = _cell(g("from_region"))
        to_region = _cell(g("to_region"))
        dist = _rate_value(g("distance")) if colmap.get("distance") is not None else None
        entries.append({
            "from_text": from_text, "to_text": to_text,
            "from_region": from_region, "to_region": to_region,
            "rate": rate,
            "distance_km": dist if dist and 1 <= dist <= 20000 else None,
            "date": _cell(g("date")) or None,
        })
    summary = {"rows": len(entries), "skipped": skipped}
    return entries, summary


def save_ati_export(store, entries: list[dict], filename: str) -> dict:
    """Сохраняет маршруты экспорта как ручные ставки АТИ (source=ati_export).

    Региональные строки (есть колонки регионов) → region_rate под ключом
    регионов; городские → city_rate под ключом городов. Явно присланные
    записи (ручной /ati, ati_export, ati_file) важнее экспорта и не
    перезаписываются; автозаполнение из отчётов (source=report:…) —
    перезаписывается, т.к. экспорт прислал пользователь.
    """
    from datetime import datetime

    from .geo import city_key, normalize

    now = datetime.now().isoformat(timespec="seconds")
    saved_keys: list[str] = []
    region_level = city_level = 0
    for e in entries:
        if e.get("from_region") and e.get("to_region"):
            key = f"n:{normalize(e['from_region'])}|{normalize(e['to_region'])}"
            payload = {"region_rate": e["rate"], "city_rate": None,
                       "comment": f"экспорт АТИ: {filename}", "source": "ati_export",
                       "from_text": e["from_text"], "to_text": e["to_text"],
                       "saved_at": now}
            region_level += 1
        else:
            key = f"n:{city_key(e['from_text'])}|{city_key(e['to_text'])}"
            payload = {"region_rate": None, "city_rate": e["rate"],
                       "comment": f"экспорт АТИ: {filename}", "source": "ati_export",
                       "from_text": e["from_text"], "to_text": e["to_text"],
                       "saved_at": now}
            city_level += 1
        existing = store.manual_ati_get(key)
        if existing and not str((existing[0] or {}).get("source", "")).startswith("report"):
            continue  # ручные записи (/ati, другие файлы) не трогаем
        store.manual_ati_set(key, payload)
        saved_keys.append(key)
    return {"kind": "ati_export", "filename": filename,
            "routes": len(entries), "saved": len(saved_keys),
            "region_level": region_level, "city_level": city_level,
            "skipped_keys": len(entries) - len(saved_keys)}