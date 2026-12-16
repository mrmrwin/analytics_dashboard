"""Тесты пакетного /rate: разбор файла направлений и XLSX-ответа (без сети)."""

import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

openpyxl = pytest.importorskip("openpyxl")

from core.batch_rate import (MAX_BATCH_ROUTES, SOURCE_COLUMNS,
                             build_directions_xlsx, parse_directions_file)


def _xlsx(rows) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------- разбор
def test_table_format_with_dedup_and_skips():
    data = _xlsx([
        ["Откуда", "Куда"],
        ["Киров", "Ярославль"],
        ["Киров", "Ярославль"],          # дедуп
        ["", ""],                        # пропуск с примером
        ["Пермь", "Казань"],
    ])
    pairs, summary = parse_directions_file(data, "napr.xlsx")
    assert pairs == [("Киров", "Ярославль"), ("Пермь", "Казань")]
    assert summary["pairs"] == 2
    # дедуп-строка не потерялась молча: пример пропущенной строки в сводке
    assert summary["skipped_samples"] and "Киров" in summary["skipped_samples"][0]


def test_table_format_synonym_columns():
    """Колонки «Регион отправления»/«Город прибытия» — тоже таблица направлений."""
    data = _xlsx([
        ["№", "Регион отправления", "Город прибытия", "Прочее"],
        [1, "Кировская область", "Ярославль", 0],
    ])
    pairs, _ = parse_directions_file(data, "v.xlsx")
    assert pairs == [("Кировская область", "Ярославль")]


def test_dash_lines_format():
    """Строки «Откуда – Куда»; дефис без пробелов и даты не режутся."""
    data = _xlsx([
        ["Киров – Ярославль"],
        ["Пермь — Казань"],
        ["Кирово-Чепецк"],               # дефис внутри названия — не разделитель
        ["2026-12-14"],                  # дата — не направление
        ["Киров - Ярославль"],           # дедуп с первой строкой
        ["Откуда – Куда"],               # заголовок — не направление
    ])
    pairs, _ = parse_directions_file(data, "stroki.xlsx")
    assert pairs == [("Киров", "Ярославль"), ("Пермь", "Казань")]


def test_unrecognized_file_raises():
    """Чужой файл не «переосмысляется»: явный отказ с подсказкой форматов."""
    data = _xlsx([["№", "Наименование", "Ед."], [1, "Что-то", "шт"]])
    with pytest.raises(ValueError, match="не нашёл направлений"):
        parse_directions_file(data, "musor.xlsx")


def test_cap_on_long_file():
    rows = [["Откуда", "Куда"]] + [[f"Город{i}", "Град{i}ск"] for i in range(70)]
    pairs, summary = parse_directions_file(_xlsx(rows), "d.xlsx")
    assert len(pairs) == MAX_BATCH_ROUTES
    assert summary["capped"] is True


# ---------------------------------------------------------------------- XLSX
def test_build_directions_xlsx():
    rows = [
        {"n": 1, "from": "Киров", "to": "Ярославль", "status": "ок",
         "resolved": "Киров → Ярославль", "distance": 590.0,
         "distance_source": "ATI", "action": "повысить", "value": 96.5,
         "current": 95.0, "delta": 1.6,
         "sources": {"1c_3m": (96.2, "24 отправки"), "ati_region": None},
         "warnings": ["мало данных"], "error": ""},
        {"n": 2, "from": "Пермь", "to": "Казань", "status": "ошибка",
         "resolved": "", "distance": None, "distance_source": "",
         "action": "", "value": None, "current": None, "delta": None,
         "sources": {}, "warnings": [], "error": "boom"},
    ]
    meta = {"Файл": "napr.xlsx", "Посчитано": 1}
    data = build_directions_xlsx(rows, meta)
    wb = openpyxl.load_workbook(io.BytesIO(data))
    ws = wb["Расчёт"]
    assert ws.max_row == 3                      # заголовок + 2 направления
    assert ws.cell(2, 4).value == "ок"
    first_src_col = 12                          # после 11 базовых колонок
    assert ws.cell(2, first_src_col).value == "96.2 (24 отправки)"
    assert ws.cell(2, first_src_col + 3).value == "н/д"   # ati_region absent
    assert ws.cell(3, 4).value == "ошибка"
    assert ws.cell(3, len(SOURCE_COLUMNS) + 13).value == "boom"
    ws2 = wb["Итоги"]
    assert ws2.cell(2, 1).value == "Файл"
    assert ws2.cell(2, 2).value == "napr.xlsx"