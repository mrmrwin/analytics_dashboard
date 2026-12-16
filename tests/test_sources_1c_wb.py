"""Тесты парсеров книги 1С (Заказы/АРМ/Заливка) и Excel-отчёта. Без сети."""

import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

openpyxl = pytest.importorskip("openpyxl")

from core.analytics import arm_route_for, bulk_etalon_for
from core.config import Settings
from core.excel_report import build_final_report_xlsx, route_recommendation
from core.geo import city_key
from core.ingest import save_1c_workbook
from core.models import ResolvedPoint
from core.sources_1c_wb import looks_like_1c_workbook, parse_arm, parse_bulk, parse_orders
from core.store import Store


# ---------------------------------------------------------------------- city_key
def test_city_key():
    assert city_key("Пермь г") == "пермь"
    assert city_key("Купанское с") == "купанское"
    assert city_key("Мурыгино пгт") == "мурыгино"
    assert city_key("Ессентукская ст-ца") == "ессентукская"
    assert city_key("Ростов-на-Дону г") == city_key("Ростов-на-Дону")
    assert city_key("г. Киров") == "киров"
    assert city_key("Кемерово г") == "кемерово"


# ---------------------------------------------------------------------- заказы
HDR = ["Вид заказа"] + [None] * 46  # 47 колонок, данные доинициализируем


def _order_row(**kw) -> list:
    row = [None] * 47
    row[0] = kw.get("order_type", "БХИ")
    row[4] = kw.get("status", "Выполнен")
    row[7] = kw.get("km", 644)
    row[9] = kw.get("ship_date", "2026-12-08 00:00:00")
    row[13] = kw.get("from_region", "Пермский край")
    row[14] = kw.get("from_city", "Пермь г")
    row[18] = kw.get("to_region", "Республика Башкортостан")
    row[19] = kw.get("to_city", "Стерлитамак г")
    row[25] = kw.get("vat_rate", "22%")
    row[28] = kw.get("etalon_rub", 66000)
    row[29] = kw.get("fact_exvat", 44983.61)
    row[30] = kw.get("fact_vat", 54880)
    row[46] = kw.get("analyzed", "Да")
    return row


def test_parse_orders_basic():
    rows = [HDR,
            _order_row(),
            _order_row(order_type="Экспедирование", fact_vat=None, fact_exvat=50000,
                       vat_rate="Без НДС"),
            _order_row(ship_date=None, order_date=None),          # нет даты -> пропуск
            _order_row(from_city=None),                            # нет города -> пропуск
            _order_row(fact_vat=None, fact_exvat=None),            # нет суммы -> пропуск
            ]
    shipments, summary = parse_orders(rows)
    assert summary["parsed"] == 2
    assert shipments[0].amount_rub == 54880
    assert shipments[0].vat_included is True
    assert shipments[0].distance_km == 644
    assert shipments[0].order_type == "БХИ"
    assert shipments[1].vat_included is False      # только «без НДС» -> нормализация потом
    assert shipments[1].amount_rub == 50000
    assert summary["order_types"] == {"БХИ": 1, "Экспедирование": 1}
    assert summary["skipped"]["no_date"] == 1
    assert summary["skipped"]["no_cities"] == 1
    assert summary["skipped"]["no_amount"] == 1


# ---------------------------------------------------------------------- АРМ
def _arm_row(**kw) -> list:
    row = [None] * 29
    row[0] = kw.get("from_fd", "СФО"); row[1] = kw.get("from_region", "Республика Хакасия")
    row[2] = kw.get("from_city", "Абакан г")
    row[3] = kw.get("to_fd", "СФО"); row[4] = kw.get("to_region", "Кемеровская область")
    row[5] = kw.get("to_city", "Кемерово г")
    row[8] = kw.get("km", 751); row[11] = kw.get("km_total", 751)
    row[12] = kw.get("trips_7m", 4)
    row[14] = kw.get("fact_3m_exvat", 53.28)
    row[15] = kw.get("fact_1m_exvat", 60.0)
    row[16] = kw.get("dev_month", -12.5)
    row[18] = kw.get("calc_exvat", 53.28); row[19] = kw.get("calc_vat", 65)
    row[21] = kw.get("etalon_rub", 44000)
    row[23] = kw.get("new_etalon_rub", 49000)
    row[24] = kw.get("etalon_date", "23.11.2026")
    row[25] = kw.get("new_dev_pct", 11)
    row[7] = kw.get("comment", "тестовый комментарий")
    return row


def test_parse_arm():
    rows = [[None] * 29, _arm_row()]
    routes, summary = parse_arm(rows)
    assert summary["routes"] == 1
    r = routes[0]
    assert r["from_city"] == "Абакан г"
    assert r["km_total"] == 751
    assert r["fact_3m_exvat"] == 53.28
    assert r["calc_vat"] == 65
    assert r["new_etalon_rub"] == 49000
    assert r["etalon_date"] == "2026-11-23"


# ---------------------------------------------------------------------- заливка
def test_parse_bulk():
    rows = [
        ["ФО отправления", "Регион отправления", "Город отправления",
         "ФО прибытия", "Регион прибытия", "Город прибытия", "ЭталонРегиона_Руб_км"],
        ["СФО", "Республика Хакасия", "Абакан г", "СФО", "Кемеровская область",
         "Кемерово г", "53.28"],
        ["СФО", "Республика Хакасия", "Абакан г", "ПФО", "Пермский край", "Пермь г", 45.9],
        [None, None, None, None, None, None, None],
    ]
    bulk, summary = parse_bulk(rows)
    assert summary["routes"] == 2
    assert bulk[0]["etalon_rub_km_exvat"] == 53.28
    assert bulk[1]["etalon_rub_km_exvat"] == 45.9


def test_parse_bulk_bad_header():
    with pytest.raises(ValueError):
        parse_bulk([["а", "б"], [1, 2]])


def _xlsx_with_sheets(sheets: dict[str, list[list]]) -> bytes:
    """Мини-xlsx с указанными листами (имя -> строки) для тестов детекта."""
    wb = openpyxl.Workbook()
    first = True
    for name, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet()
        ws.title = name
        first = False
        for r in rows:
            ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_looks_like_1c_workbook():
    # книга с листом «Заказ»
    data = _xlsx_with_sheets({"Заказ": [["Вид заказа", "Статус", "КМ"], ["БХИ", "Да", 10]]})
    assert looks_like_1c_workbook(data, "отчёт.xlsx")
    # самодельный «АРМ.xlsx» с листом «Лист_1» — детект по сигнатуре заголовков
    arm_headers = ["ФО", "Субъект", "Город", "ФО", "Субъект", "Город",
                   "Междунар.", "Комм.", "Расст., км", "Перепроб.", "Перепроб.",
                   "Расст. ВСЕГО, км", "Кол-во за 7 мес", "Ср. факт за 7 мес.",
                   "Сред. факт за 3 мес. без НДС", "Средний факт за месяц без НДС",
                   "Откл. факта", "Среднее", "Для расчёта без НДС", "Для расчета",
                   "Эталон без НДС", "Эталон", "Новый эталон без НДС", "Новый эталон",
                   "Дата измен. эталона", "Отклонение нового", "Согласовать",
                   "Коррект. расчет", "На перерасчет"]
    data = _xlsx_with_sheets({"Лист_1": [arm_headers, ["СФО", "Хакасия", "Абакан г"] + [None] * 26]})
    assert looks_like_1c_workbook(data, "АРМ.xlsx")
    # «Заливка» отдельным файлом
    data = _xlsx_with_sheets({"Заливка": [["ФО отправления", "Город отправления", "ЭталонРегиона_Руб_км"]]})
    assert looks_like_1c_workbook(data, "Массовая_заливка_эталонов_дек26.xlsx")
    # недельный отчёт НЕ должен определяться как книга 1С (заголовки с 8-й строки)
    weekly_rows = [[None] * 8, [None] * 8]
    weekly_rows[0][7] = "Отклонение среднего факта за "
    weekly = _xlsx_with_sheets({"Форма_1": weekly_rows, "Форма_2": [], "Новые_эталоны": []})
    assert not looks_like_1c_workbook(weekly, "Отклонение_от_Эталонов.xlsx")


# ---------------------------------------------------------------------- recommendation
def test_route_recommendation():
    store = Store(":memory:")
    # O/P в АРМ — рубли за поездку (без НДС): 50 руб/км × 751 км = 37550
    arm = {"from_region": "Республика Хакасия", "to_region": "Кемеровская область",
           "fact_3m_exvat": 37550.0, "fact_1m_exvat": 45060.0, "calc_vat": 65.0,
           "new_etalon_rub": 49000.0, "km_total": 751.0}
    rec = route_recommendation(arm, store, 0.22)
    assert rec["fact3_vat"] == pytest.approx(61.0, abs=0.01)
    assert rec["fact1_vat"] == pytest.approx(73.2, abs=0.01)
    # target = (0.4*61 + 0.3*73.2)/0.7 = 66.23
    assert rec["target"] == pytest.approx(66.23, abs=0.01)
    assert rec["delta_vs_etalon_pct"] == pytest.approx(1.9, abs=0.1)
    assert rec["new_etalon_km"] == pytest.approx(65.25, abs=0.01)
    # без факта и АТИ — рекомендации нет
    rec2 = route_recommendation({"calc_vat": 65.0}, store, 0.22)
    assert rec2["target"] is None
    store.close()


# ---------------------------------------------------------------------- store + lookup
def test_arm_and_bulk_lookup(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    arm_rows, _ = parse_arm([[None] * 29, _arm_row()])
    arm_rows[0]["key"] = f"{city_key('Абакан г')}|{city_key('Кемерово г')}"
    store.arm_replace_all(arm_rows)
    bulk_rows, _ = parse_bulk([
        ["ФО отправления", "Регион отправления", "Город отправления",
         "ФО прибытия", "Регион прибытия", "Город прибытия", "ЭталонРегиона_Руб_км"],
        ["СФО", "Республика Хакасия", "Абакан г", "СФО", "Кемеровская область",
         "Кемерово г", 53.28],
    ])
    bulk_rows[0]["key"] = "абакан|кемерово"
    store.bulk_replace_all(bulk_rows)

    from_p = ResolvedPoint(query="Абакан", city_name="Абакан", city_id=1)
    to_p = ResolvedPoint(query="Кемерово", city_name="Кемерово", city_id=2)
    arm = arm_route_for(store, from_p, to_p)
    assert arm is not None and arm["calc_vat"] == 65
    bulk = bulk_etalon_for(store, from_p, to_p)
    assert bulk is not None and bulk["etalon_rub_km_exvat"] == 53.28

    # неузловатый запрос -> None
    nowhere = ResolvedPoint(query="Нигде", city_name="Нигде", city_id=3)
    assert arm_route_for(store, from_p, nowhere) is None
    store.close()


# ---------------------------------------------------------------------- excel
def test_build_excel_report(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    arm_rows, _ = parse_arm([[None] * 29, _arm_row(), _arm_row(
        from_city="Пермь г", to_city="Стерлитамак г", from_region="Пермский край",
        to_region="Республика Башкортостан", fact_3m_exvat=None, fact_1m_exvat=None)])
    for r in arm_rows:
        r["key"] = f"{city_key(r['from_city'])}|{city_key(r['to_city'])}"
    store.arm_replace_all(arm_rows)

    data = build_final_report_xlsx(store, Settings(tg_bot_token="", ati_token=""))
    assert data[:2] == b"PK"
    wb = openpyxl.load_workbook(io.BytesIO(data))
    assert "Аналитика" in wb.sheetnames and "Заливка" in wb.sheetnames
    ws = wb["Аналитика"]
    assert ws.max_row == 3  # заголовок + 2 маршрута
    ws2 = wb["Заливка"]
    # в заливку попадает только маршрут с расчитанной рекомендацией
    assert ws2.max_row == 2
    wb.close()
    store.close()


def test_build_excel_report_empty(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    with pytest.raises(ValueError):
        build_final_report_xlsx(store, Settings(tg_bot_token="", ati_token=""))
    store.close()