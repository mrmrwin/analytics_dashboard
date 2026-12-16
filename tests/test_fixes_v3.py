"""Тесты правок: города фирмы для региональных запросов, экспорт АТИ, значимость."""

import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from core.analytics import _weight_label, company_city_pair, manual_ati_sources
from core.ati_export import detect_ati_export, parse_ati_export, save_ati_export
from core.config import Settings
from core.models import RateSource, ResolvedPoint, Shipment
from core.store import Store


def _settings(**kw):
    defaults = dict(tg_bot_token="", ati_token="")
    defaults.update(kw)
    return Settings(**defaults)


def _order(date, from_text, to_text, from_rid=68, to_rid=73, amount=50000, km=1000):
    return Shipment(date=date, from_text=from_text, to_text=to_text,
                    from_region_id=from_rid, to_region_id=to_rid,
                    amount_rub=amount, distance_km=km, order_type="БХИ",
                    vat_included=True, order_number=f"УЛТИ{date}", vat_rate_row=0.22)


# ---------------------------------------------------------------------- города фирмы
def test_company_city_pair_from_orders(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    store.dataset_add("o.xlsx", True, {}, [
        asdict(_order("2026-11-10", "Ростов-на-Дону г", "Димитровград г")),
        asdict(_order("2026-11-25", "Ростов-на-Дону г", "Димитровград г")),
        asdict(_order("2026-12-01", "Миллерово г", "Ульяновск г", from_rid=68, to_rid=73)),
    ])
    from_p = ResolvedPoint(query="Ростовская область", region_id=68,
                           region_name="Ростовская область")
    to_p = ResolvedPoint(query="Ульяновская область", region_id=73,
                         region_name="Ульяновская область")
    pair = company_city_pair(store, from_p, to_p)
    assert pair is not None
    # самая частая пара: Ростов-на-Дону→Димитровград (2 заказа), а не Миллерово (1)
    assert pair["from_text"] == "Ростов-на-Дону г"
    assert pair["to_text"] == "Димитровград г"
    assert "отгрузка" in pair["source"]
    store.close()


def test_company_city_pair_from_arm(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    store.arm_replace_all([
        {"key": "a|b", "from_region": "Ростовская область", "from_city": "Миллерово г",
         "to_region": "Ульяновская область", "to_city": "Димитровград г",
         "trips_7m": None, "calc_vat": 94},
        {"key": "c|d", "from_region": "Ростовская область", "from_city": "Ростов-на-Дону г",
         "to_region": "Ульяновская область", "to_city": "Ульяновск г",
         "trips_7m": 5, "calc_vat": 94},
    ])
    from_p = ResolvedPoint(query="Ростовская область", region_id=68,
                           region_name="Ростовская область")
    to_p = ResolvedPoint(query="Ульяновская область", region_id=73,
                         region_name="Ульяновская область")
    pair = company_city_pair(store, from_p, to_p)
    # без заказов — АРМ, приоритет маршруту с поездками
    assert pair["from_text"] == "Ростов-на-Дону г"
    assert pair["to_text"] == "Ульяновск г"
    assert "АРМ" in pair["source"]
    store.close()


def test_company_city_pair_none(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    from_p = ResolvedPoint(query="A", region_id=1, region_name="Регион А")
    to_p = ResolvedPoint(query="B", region_id=2, region_name="Регион Б")
    assert company_city_pair(store, from_p, to_p) is None
    store.close()


# ---------------------------------------------------------------------- значимость
def test_weight_label():
    assert _weight_label(0.35) == "высокая значимость"
    assert _weight_label(0.25) == "средняя значимость"
    assert _weight_label(0.1) == "низкая значимость"


def test_recommendation_reasons_use_labels_not_weights():
    from core.analytics import compute_recommendation
    src = {"1c_3m": RateSource(key="1c_3m", label="Факт 1С", rub_per_km=80.0,
                               weight=0.35, sample="10 отправок", available=True)}
    rec = compute_recommendation(src, 95.0, _settings())
    joined = " ".join(rec.reasons)
    assert "значимость" in joined
    assert "вес 0.35" not in joined and "(вес" not in joined


# ---------------------------------------------------------------------- экспорт АТИ
ATI_ROWS = [
    ["Откуда (город)", "Куда (город)", "Средняя ставка, руб/км", "Расстояние, км"],
    ["Ростов-на-Дону", "Димитровград", "87.5", "1341"],
    ["Ростов-на-Дону", "Ульяновск", "94,30", "1317"],
    [None, None, None, None],
]


def test_detect_ati_export():
    colmap = detect_ati_export(ATI_ROWS)
    assert colmap is not None
    assert colmap["from"] == 0 and colmap["to"] == 1 and colmap["rate"] == 2


def test_detect_not_1c_orders():
    rows = [["Дата", "Вид заказа", "Откуда", "Куда", "Сумма, руб", "Ставка НДС"],
            ["01.12.2026", "БХИ", "Пермь", "Казань", 50000, "22%"]]
    assert detect_ati_export(rows) is None


def test_detect_not_arm():
    rows = [["ФО", "Субъект", "Город", "ФО", "Субъект", "Город", "Расст., км",
             "Сред. факт за 3 мес. без НДС", "Для расчета", "Эталон", "Новый эталон"]]
    assert detect_ati_export(rows) is None


def test_parse_and_save_ati_export(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    colmap = detect_ati_export(ATI_ROWS)
    entries, summary = parse_ati_export(ATI_ROWS, colmap)
    assert summary["rows"] == 2
    assert entries[0]["rate"] == 87.5
    assert entries[1]["rate"] == 94.3
    res = save_ati_export(store, entries, "ставки_ати.xlsx")
    assert res["kind"] == "ati_export"
    assert res["routes"] == 2 and res["saved"] == 2
    assert res["city_level"] == 2
    # ключ городских ставок (city_key: дефисы → пробелы, без слов типа пункта)
    got = store.manual_ati_get("n:ростов на дону|димитровград")
    assert got is not None
    payload, _ts = got
    assert payload["city_rate"] == 87.5
    assert payload["source"] == "ati_export"
    # повторная загрузка не перезаписывает
    res2 = save_ati_export(store, entries, "ставки_ати_2.xlsx")
    assert res2["saved"] == 0
    store.close()


def test_ati_export_fills_city_slot(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    colmap = detect_ati_export(ATI_ROWS)
    entries, _ = parse_ati_export(ATI_ROWS, colmap)
    save_ati_export(store, entries, "x.xlsx")
    from_p = ResolvedPoint(query="Ростов-на-Дону", city_name="Ростов-на-Дону",
                           city_id=17555)
    to_p = ResolvedPoint(query="Димитровград", city_name="Димитровград", city_id=1234)
    sources = {
        "ati_region": RateSource(key="ati_region", label="АТИ обл", rub_per_km=None,
                                 weight=0.2, available=False),
        "ati_city": RateSource(key="ati_city", label="АТИ гор", rub_per_km=None,
                               weight=0.2, available=False),
    }
    manual_ati_sources(store, _settings(), sources, from_p, to_p, [])
    assert sources["ati_city"].available
    assert sources["ati_city"].rub_per_km == 87.5
    assert not sources["ati_region"].available  # городская ставка не лезет в регион
    store.close()


def test_ati_export_region_level(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    rows = [["Регион отправления", "Регион прибытия", "Ставка, руб/км"],
            ["Ростовская область", "Ульяновская область", "94"]]
    colmap = detect_ati_export(rows)
    assert colmap is not None
    entries, _ = parse_ati_export(rows, colmap)
    res = save_ati_export(store, entries, "reg.xlsx")
    assert res["region_level"] == 1
    got = store.manual_ati_get("n:ростовская область|ульяновская область")
    assert got is not None and got[0]["region_rate"] == 94.0
    store.close()