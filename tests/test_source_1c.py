"""Тесты парсинга выгрузки 1С (без сети)."""

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from core.source_1c import (ParseError, aggregate_1c, detect_header,
                            extract_city_text, parse_date, parse_number,
                            parse_rows, read_table)

ROWS = [
    ["Отчет по отгрузкам", "", "", "", "", "", ""],
    ["", "", "", "", "", "", ""],
    ["Дата", "Вид заказа", "Откуда", "Куда", "Сумма, руб", "Пробег, км", "Вес, т"],
    ["01.09.2026", "БХИ", "г. Киров", "г. Ярославль", "48 500,00", "590", "20"],
    ["02.09.2026", "Экспедирование", "Кирово-Чепецк", "г. Рыбинск", "51 200", "640", "18"],
    ["03.09.2026", "БХИ", "610000, г. Киров, ул. Лесная, 12", "Ярославская обл., г. Тутаев", "47 800", "600", "20"],
    ["04.09.2026", "Сборный груз", "г. Киров", "г. Москва", "30 000", "900", "5"],
    ["кривая дата", "БХИ", "г. Киров", "г. Ярославль", "1", "1", "1"],
    ["05.09.2026", "БХИ", "", "", "1000", "100", "1"],
]


def test_parse_number():
    assert parse_number("48 500,00") == 48500.0
    assert parse_number("51 200") == 51200.0
    assert parse_number("1 234,56 руб.") == 1234.56
    assert parse_number("590") == 590.0
    assert parse_number(1234.5) == 1234.5
    assert parse_number("") is None
    assert parse_number(None) is None
    assert parse_number("—") is None
    assert parse_number("1.234,56") == 1234.56


def test_parse_date():
    assert parse_date("01.09.2026") == date(2026, 9, 1)
    assert parse_date("2026-09-01") == date(2026, 9, 1)
    assert parse_date("01.09.2026 14:30") == date(2026, 9, 1)
    assert parse_date("мусор") is None


def test_parse_rows_order_number():
    """«Заказ на ТС.Номер» маппится в order_number — ключ дедупа выгрузок."""
    rows = [
        ["Заказ на ТС", "Заказ на ТС.Номер", "Дата", "Откуда", "Куда", "Сумма, руб"],
        ["УЛТИ-1", "УЛТИ-1", "01.12.2026", "Киров", "Ярославль", "50000"],
    ]
    shipments, _ = parse_rows(rows, vat_included=True)
    assert shipments[0].order_number == "УЛТИ-1"


def test_ingest_file_dedup_by_order_number(tmp_path):
    """Повторная/пересекающаяся выгрузка не задваивает заказы: дедуп по
    номеру заказа против всех датасетов и внутри файла (баг 15.12.2026:
    Заказы.xlsx и Отчёт.xlsx пересекались, факт считался дважды)."""
    import io as _io

    import openpyxl

    from core.ingest import ingest_file
    from core.models import ResolvedPoint
    from core.store import Store

    class FakeGeo:
        def resolve(self, text):
            return ResolvedPoint(query=text, city_id=1, region_id=1,
                                 lat=58.6, lon=49.6)

        def distance_km(self, a, b, road_factor=None):
            return 100.0

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Заказ на ТС.Номер", "Дата", "Откуда", "Куда", "Сумма, руб"])
    ws.append(["УЛТИ-1", "01.12.2026", "Киров", "Ярославль", "50000"])
    ws.append(["УЛТИ-2", "02.12.2026", "Киров", "Ярославль", "60000"])
    ws.append(["УЛТИ-1", "03.12.2026", "Киров", "Ярославль", "50000"])  # дубль
    buf = _io.BytesIO()
    wb.save(buf)
    data = buf.getvalue()

    store = Store(str(tmp_path / "t.sqlite3"))
    s1 = ingest_file(data, "t.xlsx", True, FakeGeo(), store)
    assert s1["parsed"] == 2
    assert s1["dedup_skipped"] == 1          # дубль внутри файла
    # весь файл заново: все номера уже в базе — честный отказ, без дублей
    with pytest.raises(ParseError, match="уже есть в базе"):
        ingest_file(data, "t.xlsx", True, FakeGeo(), store)
    store.close()


def test_parse_date_single_digit_hour():
    """Часы с одним знаком ('9:29:44') — вырезались только двухзначные,
    и строка '11.12.2026 9:29:44' не парсилась (157 пропусков no_date
    в Заказы.xlsx 15.12.2026)."""
    assert parse_date("11.12.2026 9:29:44") == date(2026, 12, 11)
    assert parse_date("03.12.2026 12:49:18") == date(2026, 12, 3)
    assert parse_date("11.12.2026 09:29:44") == date(2026, 12, 11)


def test_detect_header_vat_column_not_amount():
    """'Расходы.Ставка НДС' — процент налога; сумма — 'Расходы.Сумма'.
    Синоним 'ставка' не должен забирать НДС-колонку под сумму: иначе
    amount_rub = 22 из значения '22%' (баг 15.12.2026, dataset #3)."""
    rows = [
        ["Вид заказа", "Заказ на ТС.Дата", "Откуда", "Куда",
         "Расходы.Ставка НДС", "Расходы.Сумма"],
    ]
    idx, mapping = detect_header(rows)
    assert mapping["date"] == 1
    assert mapping["amount"] == 5          # не 4 (Ставка НДС)
    assert mapping["vat"] == 4


def test_detect_header():
    idx, mapping = detect_header(ROWS)
    assert idx == 2
    assert mapping["date"] == 0
    assert mapping["order_type"] == 1
    assert mapping["from"] == 2
    assert mapping["to"] == 3
    assert mapping["amount"] == 4
    assert mapping["distance"] == 5
    assert mapping["weight"] == 6


def test_detect_header_fail():
    with pytest.raises(ParseError):
        detect_header([["а", "б"], [1, 2]])


def test_extract_city_text():
    assert extract_city_text("г. Киров") == "Киров"
    assert extract_city_text("610000, г. Киров, ул. Лесная, 12") == "Киров"
    assert extract_city_text("Ярославская обл., г. Тутаев") == "Тутаев"
    assert extract_city_text("Кирово-Чепецк") == "Кирово-Чепецк"


def test_parse_rows_and_filters():
    shipments, summary = parse_rows(ROWS, vat_included=True, filename="t.xlsx")
    # "Сборный груз" отфильтрован, кривая дата и пустой город пропущены
    assert summary["parsed"] == 3
    assert summary["skipped"]["other_type"] == 1
    assert summary["skipped"]["no_date"] == 1
    assert summary["skipped"]["no_city"] == 1
    assert all(s.order_type.lower().find("бхи") >= 0 or "экспедирован" in s.order_type.lower()
               for s in shipments)
    first = shipments[0]
    assert first.amount_rub == 48500.0
    assert first.distance_km == 590.0
    assert first.from_text == "Киров"


def test_rub_per_km_with_vat():
    shipments, _ = parse_rows(ROWS, vat_included=False)
    s = shipments[0]
    # 48500 без НДС -> 59170 с НДС 22%; /590 км
    assert s.rub_per_km(0.22) == pytest.approx(59170 / 590, rel=1e-3)


def test_aggregate_1c():
    shipments, _ = parse_rows(ROWS, vat_included=True)
    # подставим регионы вручную для агрегации
    for s in shipments:
        s.from_region_id, s.to_region_id = 38, 88
    agg = aggregate_1c(shipments, today=date(2026, 9, 10), vat_rate=0.22)
    three = agg["three_months"]
    assert three["shipments"] == 3
    # средневзвешенная: (48500+51200+47800)/(590+640+600)
    expected = (48500 + 51200 + 47800) / (590 + 640 + 600)
    assert three["rub_per_km_weighted"] == pytest.approx(expected, rel=1e-3)
    cur = agg["current_month"]
    assert cur["shipments"] == 3


def test_read_csv_cp1251():
    text = "Дата;Откуда;Куда;Сумма\n01.09.2026;г. Киров;г. Ярославль;48500\n"
    data = text.encode("cp1251")
    rows = read_table(data, "t.csv")
    assert rows[0][0] == "Дата"
    shipments, summary = parse_rows(rows, vat_included=True)
    assert summary["parsed"] == 1


def test_parse_date_excel_serial():
    """Выгрузки 1С хранят дату как обычное число (ячейка без date-формата):
    серийник Excel должен распознаваться, случайные числа — нет."""
    assert parse_date(44927) == date(2023, 1, 1)  # известный серийник
    assert parse_date(46357.0) == date.fromordinal(
        date(1899, 12, 30).toordinal() + 46357)
    assert parse_date(590) is None  # пробег, не дата
    assert parse_date(True) is None
    assert parse_date("01.12.2026") == date(2026, 12, 1)  # строки как раньше


def test_parse_rows_skip_samples():
    """Пропущенные строки попадают в сводку с примерами сырых значений —
    иначе по «no_date: 157» непонятно, что именно смутило парсер."""
    rows = [
        ["Дата отгрузки", "Откуда", "Куда", "Сумма, руб"],
        ["01.12.2026", "Пермь", "Киров", "100 000"],
        ["какая-то дата", "Пермь", "Киров", "100 000"],  # -> no_date
        ["02.12.2026", "Пермь", "Киров", ""],             # -> no_amount
    ]
    shipments, summary = parse_rows(rows, vat_included=True)
    assert len(shipments) == 1
    assert summary["skipped"]["no_date"] == 1
    assert summary["skipped"]["no_amount"] == 1
    assert summary["skip_samples"]["no_date"] == ["'какая-то дата'"]
    assert summary["skip_samples"]["no_amount"] == ["''"]