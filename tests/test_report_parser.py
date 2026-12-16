"""Тесты парсера недельного отчёта и интеграции ручного АТИ (без сети)."""

import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

openpyxl = pytest.importorskip("openpyxl")

from core.analytics import build_report_sources, manual_ati_sources, manual_ati_save
from core.config import Settings
from core.ingest import looks_like_report
from core.models import RateSource, ResolvedPoint
from core.report_parser import extract_ati_rates, parse_report_xlsx, save_report
from core.store import Store

HEADER = [
    "Сцепить_Город", "Сцепить_Город_Эталон", "Сцепить_Регион", "ФО отправления",
    "Регион отправления", "Город отправления", "ФО прибытия", "Регион прибытия",
    "Город прибытия", "Расст. по карте, км", "Перепробег по Пост-ку, км",
    "Перепробег по Покуп-лю, км", "Расст. ВСЕГО, км", "Кол-во поездок", "Руб/км",
    "Руб", "Дата установки", "Руб/км2", "Руб2", "Отклон. факта от актуал. эталона",
    "Дата последней отгрузки", "Экспедирование, руб", "Комментарии Аналитика",
    "Комментарий Валерия Борисовича", "Комментарии Логиста", "Руб/км.", "Руб.",
]


def make_report_xlsx(rows) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Форма_1"
    ws["H1"] = "Отклонение среднего факта за "
    ws["M1"] = "9 ноября - 7 декабря от эталона на ДЕКАБРЬ"
    ws.append([])
    ws.append([])
    ws.append(HEADER)
    for r in rows:
        ws.append(r + [None] * (len(HEADER) - len(r)))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


ROW_MURYOGINO = [
    None, None, None, "ПФО", "Кировская область", "Мурыгино пгт", "ПФО",
    "Республика Марий Эл", "Йошкар-Ола г", 324, 0, 0, 324, 2, 142, 46000,
    None, 117.29, 38001, -0.174, None, None,
    "На АТИ обл-обл 106 руб/км. В ноябре ставка была на уровне 126 руб/км. "
    "Последний факт был в середине ноября. Оставляю без изменений, понаблюдаем.",
]
ROW_CHELNY = [
    None, None, None, "ПФО", "Кировская область", "Мурыгино пгт", "ПФО",
    "Республика Татарстан", "Набережные Челны г", 525, 0, 0, 525, 1, 125, 66000,
    None, 104.76, 55000, -0.166, None, None,
    "На АТИ ставка растёт и на данный момент Киров-Наб.Челны 142 руб/км, "
    "обл-обл 129 руб/км.",
]


# ---------------------------------------------------------------------- извлечение АТИ
def test_extract_ati_region_and_history():
    rates = extract_ati_rates(ROW_MURYOGINO[22])
    assert len(rates) == 1                      # 126 отфильтровано как история
    assert rates[0]["rate"] == 106.0
    assert rates[0]["kind"] == "region"


def test_extract_ati_city_and_region():
    rates = extract_ati_rates(ROW_CHELNY[22])
    kinds = {r["rate"]: r["kind"] for r in rates}
    assert kinds.get(142.0) == "city"           # "Киров-Наб.Челны" — город-город
    assert kinds.get(129.0) == "region"         # "обл-обл"


def test_extract_ati_any():
    rates = extract_ati_rates("На АТИ 110 руб/км. Оставляю без изменений.")
    assert len(rates) == 1
    assert rates[0]["rate"] == 110.0
    assert rates[0]["kind"] == "any"


def test_extract_ati_no_mention():
    assert extract_ati_rates("Просто комментарий без ставок") == []
    assert extract_ati_rates("") == []


# ---------------------------------------------------------------------- парсинг отчёта
def test_parse_report():
    data = make_report_xlsx([ROW_MURYOGINO, ROW_CHELNY])
    assert looks_like_report(data, "Отклонение_от_Эталонов.xlsx")
    rep = parse_report_xlsx(data, "Отклонение_от_Эталонов.xlsx")
    assert rep.period == "9 ноября - 7 декабря"
    assert rep.etalon_month == "ДЕКАБРЬ"
    assert len(rep.routes) == 2
    r = rep.routes[0]
    assert r.from_region == "Кировская область"
    assert r.from_city == "Мурыгино пгт"
    assert r.distance_km == 324
    assert r.trips == 2
    assert r.etalon_rate == 142
    assert abs(r.actual_rate - 117.29) < 1e-6
    assert abs(r.deviation + 0.174) < 1e-6
    assert "АТИ" in r.analyst_comment
    assert len(rep.ati_mentions) == 3           # 106 + 142 + 129


def test_parse_report_not_report():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Данные"
    ws.append(["Дата", "Откуда", "Куда", "Сумма"])
    ws.append(["01.09.2026", "г. Киров", "г. Ярославль", 48500])
    buf = io.BytesIO()
    wb.save(buf)
    data = buf.getvalue()
    assert not looks_like_report(data, "export.xlsx")
    with pytest.raises(ValueError):
        parse_report_xlsx(data, "export.xlsx")


# ---------------------------------------------------------------------- сохранение и источники
def _settings():
    return Settings(tg_bot_token="", ati_token="")


def test_save_report_and_manual_ati(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    data = make_report_xlsx([ROW_MURYOGINO, ROW_CHELNY])
    rep = parse_report_xlsx(data, "report.xlsx")
    summary = save_report(store, rep)
    assert summary["routes_total"] == 2
    assert summary["ati_filled"] == 2           # два направления с АТИ-комментариями
    assert summary["dev_candidates_total"] == 2 # оба с |откл| > 10% и без нового эталона

    latest = store.report_latest()
    assert latest is not None and len(latest["routes"]) == 2

    # ручной АТИ по ключам названий регионов
    got = store.manual_ati_get("n:кировская область|республика марий эл")
    assert got is not None
    payload, _ts = got
    assert payload["region_rate"] == 106.0
    got2 = store.manual_ati_get("n:кировская область|республика татарстан")
    payload2, _ = got2
    assert payload2["city_rate"] == 142.0
    assert payload2["region_rate"] == 129.0
    store.close()


def test_build_report_sources(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    data = make_report_xlsx([ROW_MURYOGINO, ROW_CHELNY])
    save_report(store, parse_report_xlsx(data, "report.xlsx"))

    from_p = ResolvedPoint(query="Кировская область", region_name="Кировская область",
                           region_id=38, city_name="Киров", city_id=89)
    to_p = ResolvedPoint(query="Республика Марий Эл", region_name="Республика Марий Эл",
                         region_id=83, city_name="Йошкар-Ола", city_id=1050)
    warnings = []
    sources, etalon, route = build_report_sources(store, _settings(), from_p, to_p, warnings)
    assert "report_fact" in sources
    assert sources["report_fact"].rub_per_km == pytest.approx(117.29)
    assert "2 поезд" in (sources["report_fact"].sample or "")
    assert etalon == 142
    assert route is not None and route["from_city"] == "Мурыгино пгт"
    store.close()


def test_manual_ati_sources_fills_gap(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    settings = _settings()
    from_p = ResolvedPoint(query="Кировская область", region_name="Кировская область",
                           region_id=38, city_name="Киров", city_id=89)
    to_p = ResolvedPoint(query="Республика Марий Эл", region_name="Республика Марий Эл",
                         region_id=83, city_name="Йошкар-Ола", city_id=1050)
    keys = manual_ati_save(store, from_p, to_p, region_rate=106.0,
                           comment="тест", source="manual")
    assert keys

    sources = {
        "ati_region": RateSource(key="ati_region", label="ATI.SU область-область",
                                 rub_per_km=None, weight=0.2, available=False),
        "ati_city": RateSource(key="ati_city", label="ATI.SU город-город",
                               rub_per_km=None, weight=0.2, available=False),
    }
    manual_ati_sources(store, settings, sources, from_p, to_p, [])
    assert sources["ati_region"].available
    assert sources["ati_region"].rub_per_km == 106.0
    assert "аналитиком" in sources["ati_region"].label
    assert sources["ati_city"].available           # подставился region_rate как approximation
    assert sources["ati_city"].rub_per_km == 106.0
    store.close()


def test_manual_ati_not_overridden_by_license(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    settings = _settings()
    from_p = ResolvedPoint(query="A", region_id=1, region_name="Регион А",
                           city_id=10, city_name="Город А")
    to_p = ResolvedPoint(query="B", region_id=2, region_name="Регион Б",
                         city_id=20, city_name="Город Б")
    manual_ati_save(store, from_p, to_p, region_rate=100.0)
    sources = {
        "ati_region": RateSource(key="ati_region", label="ATI", rub_per_km=999.0,
                                 weight=0.2, available=True),
    }
    manual_ati_sources(store, settings, sources, from_p, to_p, [])
    assert sources["ati_region"].rub_per_km == 999.0  # лицензия важнее ручного ввода
    store.close()