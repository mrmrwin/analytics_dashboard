"""Запись ставок АТИ из файлов, присланных командой /ati.

Распознаются два вида файлов:

1. Недельный отчёт «Отклонение_от_Эталонов» — ставки извлекаются из
   комментариев аналитика (report_parser.extract_ati_rates) и пишутся
   с source="manual": файл, ЯВНО присланный в /ati, всегда важнее
   значений, которые бот вытащил из комментариев при обычной загрузке
   отчёта (те пишутся с source="report:…").
2. Простая таблица «Откуда | Куда | Ставка» (парсер ati_export):
   опционально колонки «Регион отправления/прибытия», «Расстояние», «Дата».
   Одиночная ставка строки пишется в оба слота (region_rate и city_rate) —
   как в ручном /ati с одним числом.

Файл — авторитетный источник: записи ПЕРЕЗАПИСЫВАют прежние значения под
теми же ключами (в отличие от автозаполнения из отчётов, которое ручные
не перекрывает). Ключи — именными схемами (регионы/города, normalize и
city_key), те же, что ищет analytics.manual_ati_lookup.

ВАЖНО: если файл распознан как недельный отчёт «Отклонение_от_Эталонов»,
он разбирается ТОЛЬКО как отчёт — в парсер простой таблицы он падать не
должен. Иначе detect_ati_export принимает колонку эталона «Руб/км» за
«Ставка» и пишет эталоны как ручные АТИ (баг 14.12.2026: 172 эталона из
отчёта записаны как manual-ставки АТИ). Отчёт без АТИ-комментариев →
отказ с понятным сообщением.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from .geo import city_key, normalize
from .store import Store


def _name_keys(from_region: str, from_city: str,
               to_region: str, to_city: str) -> list:
    """Именные ключи поиска: пара регионов + пара городов (обе схемы)."""
    keys: list = []
    nf, nt = normalize(from_region or ""), normalize(to_region or "")
    if nf and nt:
        keys.append(f"n:{nf}|{nt}")
    cf, ct = normalize(from_city or ""), normalize(to_city or "")
    if cf and ct:
        k = f"n:{cf}|{ct}"
        if k not in keys:
            keys.append(k)
    cfk, ctk = city_key(from_city or ""), city_key(to_city or "")
    if cfk and ctk:
        k = f"n:{cfk}|{ctk}"
        if k not in keys:
            keys.append(k)
    return keys


def _save(store: Store, keys: list, payload: dict) -> bool:
    if not keys:
        return False
    for k in keys:
        store.manual_ati_set(k, payload)
    return True


def save_ati_from_file(store: Store, data: bytes, filename: str = "") -> dict:
    """Разбирает файл и записывает ставки АТИ как ручные (source="manual").

    Возвращает сводку {"kind", "saved", "skipped", "filename"};
    ValueError — файл не распознан ни как отчёт, ни как таблица ставок.
    """
    now = datetime.now().isoformat(timespec="seconds")

    # ---- тип 1: недельный отчёт (ставки из комментариев аналитика)
    from .ingest import looks_like_report
    if looks_like_report(data, filename):
        from .report_parser import parse_report_xlsx
        report = parse_report_xlsx(data, filename)
        saved = skipped = 0
        for m in report.ati_mentions:
            rate = m.get("rate")
            if not rate:
                skipped += 1
                continue
            keys = _name_keys(m.get("from_region") or "", m.get("from_city") or "",
                              m.get("to_region") or "", m.get("to_city") or "")
            payload = {
                "region_rate": rate if m.get("kind") in ("region", "any") else None,
                "city_rate": rate if m.get("kind") == "city" else None,
                "comment": f"файл /ati «{filename}»: {(m.get('snippet') or '')[:220]}",
                "source": "manual",
                "from_text": f"{m.get('from_city') or ''}, {m.get('from_region') or ''}"[:120],
                "to_text": f"{m.get('to_city') or ''}, {m.get('to_region') or ''}"[:120],
                "saved_at": now,
            }
            if _save(store, keys, payload):
                saved += 1
            else:
                skipped += 1
        if not saved:
            # отчёт — авторитетный формат: в парсер таблицы «Откуда|Куда|Ставка»
            # такой файл разбирать нельзя (колонка эталона «Руб/км» будет
            # принята за ставку АТИ — см. баг 14.12.2026 в докстринге модуля)
            raise ValueError(
                "в комментариях этого отчёта нет ставок АТИ — записывать "
                "нечего. Если нужно, чтобы бот использовал факт из отчёта, "
                "пришли файл обычным сообщением (без /ati) — он сохранится "
                "как недельный отчёт с фактом и эталоном.")
        return {"kind": "report_comments", "saved": saved,
                "skipped": skipped, "filename": filename}

    # ---- тип 2: простая таблица «Откуда | Куда | Ставка»
    from .ati_export import detect_ati_export, parse_ati_export
    from .source_1c import read_table
    try:
        rows = read_table(data, filename)
    except Exception:
        rows = []
    if rows:
        colmap = detect_ati_export(rows)
        if colmap:
            entries, parse_summary = parse_ati_export(rows, colmap)
            saved = 0
            for e in entries:
                keys = _name_keys(e.get("from_region") or "", e.get("from_text") or "",
                                  e.get("to_region") or "", e.get("to_text") or "")
                payload = {
                    "region_rate": e["rate"],
                    "city_rate": e["rate"],  # одно число — в оба слота (как /ati с одним числом)
                    "comment": f"файл /ati «{filename}»"[:300],
                    "source": "manual",
                    "from_text": (e.get("from_text") or "")[:120],
                    "to_text": (e.get("to_text") or "")[:120],
                    "saved_at": now,
                }
                if _save(store, keys, payload):
                    saved += 1
            if saved:
                return {"kind": "table", "saved": saved,
                        "skipped": parse_summary.get("skipped", 0),
                        "filename": filename}

    raise ValueError(
        "не распознал ставки в файле. Ожидается либо недельный отчёт "
        "«Отклонение_от_Эталонов» (ставки берутся из комментариев), либо "
        "таблица с колонками «Откуда», «Куда», «Ставка» (XLSX/CSV). "
        "Пришли файл ещё раз или введи ставки вручную: "
        "/ati Откуда – Куда 96.5 97.1")