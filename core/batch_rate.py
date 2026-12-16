"""Пакетный расчёт ставок по списку направлений из файла (/rate + файл).

Форматы файла — два, распознавание ЯВНОЕ: если файл не похож ни на один,
ValueError с описанием ожидаемых форматов. Тихого «переосмысления» чужого
файла другим парсером здесь не будет (урок бага /ati 14.12.2026: отчёт
молча упал в парсер таблицы и записал эталоны как ставки АТИ).

1. Таблица с колонками «Откуда»/«Куда» (терпимые синонимы: пункт/город/
   адрес отгрузки, погрузка, отправитель, отправление; для прибытия —
   симметрично) — как у экспорта направлений;
2. Строки «Откуда – Куда» в любой ячейке (разделители – — -> →, дефис
   только с пробелами по краям, чтобы «Кирово-Чепецк» и «2026-12-14»
   не резались).

Пропущенные строки копятся в summary как примеры сырых значений (урок
«no_date: 157, хотя у всех заказов есть дата»: счётчик без примеров
бесполезен). Число направлений ограничено MAX_BATCH_ROUTES — расчёт на
каждое направление ходит в ATI, список из сотен строк подвесит бота.
"""

from __future__ import annotations

import io
import re
from typing import Optional

from .source_1c import read_table

MAX_BATCH_ROUTES = 60

_FROM_SYNONYMS = ("откуда", "пункт отгрузки", "город отгрузки",
                  "адрес отгрузки", "погрузка", "отправител", "отправл")
_TO_SYNONYMS = ("куда", "пункт выгрузки", "город выгрузки",
                "адрес выгрузки", "разгрузка", "получател", "назначение",
                "выгрузка", "прибыт")

# разделители в строках «Откуда – Куда»: длинные тире и стрелки — с любыми
# краями; дефис — только с пробелами (иначе «Кирово-Чепецк», «2026-12-14»)
_SEP_RE = re.compile(r"\s*(?:–|—|->|→)\s*|\s+-\s+")

# колонки источников ставки в листе «Расчёт»: key в DirectionAnalytics.sources
SOURCE_COLUMNS = (
    ("1c_3m", "1С 3 мес"),
    ("1c_cur", "1С тек. мес"),
    ("report_fact", "Факт отчёта"),
    ("ati_region", "АТИ обл-обл"),
    ("ati_city", "АТИ город-город"),
    ("ati_exchange", "Биржа ATI"),
    ("ati_loads", "Грузы ATI"),
)

_HEADERS = ["№", "Откуда (файл)", "Куда (файл)", "Статус", "Распознано как",
            "Расст., км", "Источник расст.", "Рекомендация",
            "Ставка, руб/км", "Текущая/эталон", "Δ, %"] + \
           [label for _key, label in SOURCE_COLUMNS] + \
           ["Предупреждения", "Причина/ошибка"]


def _norm(value) -> str:
    s = str(value or "").lower().replace("ё", "е")
    return " ".join(s.split())


def parse_directions_file(data: bytes,
                          filename: str = "") -> tuple[list[tuple[str, str]], dict]:
    """Разбирает файл со списком направлений.

    Возвращает (пары (откуда, куда), summary); если формат не опознан или
    строк нет — ValueError с подсказкой (бот показывает его пользователю).
    """
    rows = read_table(data, filename)
    summary: dict = {"total_rows": 0, "pairs": 0, "skipped_samples": [],
                     "capped": False}
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(f_text, t_text) -> bool:
        f_text = str(f_text or "").strip()
        t_text = str(t_text or "").strip()
        if len(f_text) < 3 or len(t_text) < 3:
            return False
        key = (f_text.lower(), t_text.lower())
        if key in seen:
            return False
        seen.add(key)
        pairs.append((f_text, t_text))
        return True

    # ---- формат 1: таблица с колонками «Откуда»/«Куда»
    header_idx = from_col = to_col = None
    for i, row in enumerate(rows[:30]):
        f = t = None
        for j, cell in enumerate(row):
            h = _norm(cell)
            if not h:
                continue
            if f is None and any(s in h for s in _FROM_SYNONYMS):
                f = j
            elif t is None and any(s in h for s in _TO_SYNONYMS):
                t = j
        if f is not None and t is not None and f != t:
            header_idx, from_col, to_col = i, f, t
            break

    if header_idx is not None:
        for row in rows[header_idx + 1:]:
            if not row or all(c is None or str(c).strip() == "" for c in row):
                continue
            summary["total_rows"] += 1
            f = row[from_col] if from_col < len(row) else None
            t = row[to_col] if to_col < len(row) else None
            if not _add(f, t) and len(summary["skipped_samples"]) < 5:
                summary["skipped_samples"].append(f"{f!r} → {t!r}")
    else:
        # ---- формат 2: строки «Откуда – Куда» в любой ячейке
        for row in rows:
            for cell in row:
                s = str(cell or "").strip()
                if not s or _SEP_RE.search(s) is None:
                    continue
                h = _norm(s)
                if "откуда" in h and "куда" in h:      # заголовок таблицы
                    continue
                parts = _SEP_RE.split(s, maxsplit=1)
                if len(parts) != 2:
                    continue
                f, t = parts[0].strip(), parts[1].strip()
                if not f or not t or (f.isdigit() or t.isdigit()):
                    continue
                summary["total_rows"] += 1
                if not _add(f, t) and len(summary["skipped_samples"]) < 5:
                    summary["skipped_samples"].append(repr(s)[:80])
                break

    if len(pairs) > MAX_BATCH_ROUTES:
        pairs = pairs[:MAX_BATCH_ROUTES]
        summary["capped"] = True
    summary["pairs"] = len(pairs)
    if not pairs:
        raise ValueError(
            "не нашёл направлений в файле. Ожидаю либо таблицу с колонками "
            "«Откуда»/«Куда» (синонимы: пункт/город/адрес отгрузки, погрузка, "
            "получатель…), либо строки вида «Киров – Ярославль». "
            "Пришли файл ещё раз в таком виде или перечисли направления "
            "текстом: /rate Киров – Ярославль")
    return pairs, summary


def _fmt_rate(value: Optional[float]) -> str:
    return f"{value:.1f}" if value is not None else "н/д"


def build_directions_xlsx(rows: list[dict], meta: dict) -> bytes:
    """Собирает XLSX-ответ на пакетный /rate.

    Лист «Расчёт» — по строке на направление (статус, распознавание,
    источники, рекомендация, предупреждения, причина ошибки); лист «Итоги» —
    сводка по файлу. Пропуски и ограничения видны в файле, а не молча.
    """
    import openpyxl
    from openpyxl.styles import Font

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Расчёт"
    ws.append(_HEADERS)
    for cell in ws[1]:
        cell.font = Font(bold=True)

    for row in rows:
        sources = row.get("sources") or {}
        cells = [
            row.get("n"),
            row.get("from"),
            row.get("to"),
            row.get("status"),
            row.get("resolved") or "",
            _fmt_rate(row.get("distance")),
            row.get("distance_source") or "",
            row.get("action") or "",
            _fmt_rate(row.get("value")),
            _fmt_rate(row.get("current")),
            (f"{row['delta']:+.1f}" if row.get("delta") is not None else ""),
        ]
        for key, _label in SOURCE_COLUMNS:
            src = sources.get(key)
            if src and src[0] is not None:
                cells.append(f"{src[0]:.1f}" + (f" ({src[1]})" if src[1] else ""))
            else:
                cells.append("н/д")
        cells.append("; ".join(row.get("warnings") or []))
        cells.append(row.get("error") or "")
        ws.append(cells)

    widths = [4, 26, 26, 10, 34, 10, 14, 14, 12, 14, 7] + \
             [12] * len(SOURCE_COLUMNS) + [40, 40]
    for j, w in enumerate(widths, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(j)].width = w
    ws.freeze_panes = "A2"

    ws2 = wb.create_sheet("Итоги")
    ws2.append(["Параметр", "Значение"])
    for cell in ws2[1]:
        cell.font = Font(bold=True)
    for key, value in (meta or {}).items():
        ws2.append([key, value])
    ws2.column_dimensions["A"].width = 34
    ws2.column_dimensions["B"].width = 70

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()