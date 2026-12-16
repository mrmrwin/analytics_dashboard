"""Тесты: дедупликация заказов, аномалии, свежесть, отчётные эталоны. Без сети."""

import sys
import time
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from core.anomaly import check_anomalies, format_anomalies, shipment_rate
from core.config import Settings
from core.ingest import save_1c_workbook
from core.models import Shipment
from core.store import Store


def _settings(**kw):
    defaults = dict(tg_bot_token="", ati_token="")
    defaults.update(kw)
    return Settings(**defaults)


def _shipment(num="УЛТИ0001", amount=64400, km=644, vat=0.22, vat_incl=True,
              from_text="Пермь г", to_text="Стерлитамак г") -> Shipment:
    return Shipment(
        date="2026-12-08", from_text=from_text, to_text=to_text,
        amount_rub=amount, distance_km=km, order_type="БХИ",
        vat_included=vat_incl, order_number=num, vat_rate_row=vat,
        from_region_name="Пермский край", to_region_name="Республика Башкортостан",
    )


# ---------------------------------------------------------------------- дедуп
def test_dedup_same_file_twice(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    orders = [_shipment("УЛТИ0001"), _shipment("УЛТИ0002")]
    parsed = {"orders": orders, "orders_summary": {"parsed": 2}, "sheets": []}
    s1 = save_1c_workbook(store, parsed, geo=None)
    assert s1["orders"]["parsed"] == 2
    # повторная загрузка того же файла — всё дедуплицируется
    s2 = save_1c_workbook(store, parsed, geo=None)
    assert s2["orders"]["parsed"] == 0
    assert s2["orders"]["dedup_skipped"] == 2
    assert "уже загружены" in s2["orders"].get("note", "")
    # один новый + один дубль — добавляется только новый
    orders3 = [_shipment("УЛТИ0002"), _shipment("УЛТИ0003")]
    s3 = save_1c_workbook(store, {"orders": orders3, "orders_summary": {}, "sheets": []}, geo=None)
    assert s3["orders"]["parsed"] == 1
    assert s3["orders"]["dedup_skipped"] == 1
    assert store.dataset_existing_order_numbers() == {"УЛТИ0001", "УЛТИ0002", "УЛТИ0003"}
    store.close()


def test_dedup_within_file(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    orders = [_shipment("УЛТИ0001"), _shipment("УЛТИ0001")]  # дубль внутри файла
    save_1c_workbook(store, {"orders": orders, "orders_summary": {}, "sheets": []}, geo=None)
    assert store.dataset_existing_order_numbers() == {"УЛТИ0001"}
    store.close()


def test_shipments_without_numbers_never_deduped(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    s = _shipment()
    s.order_number = None
    save_1c_workbook(store, {"orders": [s], "orders_summary": {}, "sheets": []}, geo=None)
    save_1c_workbook(store, {"orders": [s], "orders_summary": {}, "sheets": []}, geo=None)
    # без номера дедуп невозможен — датасетов два
    assert len(store.datasets_list()) == 2
    store.close()


# ---------------------------------------------------------------------- аномалии
def _arm_route(calc_vat=100.0, from_city="Пермь г", to_city="Стерлитамак г"):
    from core.geo import city_key
    return {
        "key": f"{city_key(from_city)}|{city_key(to_city)}",
        "from_region": "Пермский край", "from_city": from_city,
        "to_region": "Республика Башкортостан", "to_city": to_city,
        "km_total": 644, "calc_vat": calc_vat,
    }


def test_no_anomaly_when_within_threshold(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    store.arm_replace_all([_arm_route(100.0)])
    store.dataset_add("t.xlsx", True, {}, [asdict(_shipment(amount=68000))])  # 105.6 vs 100 = +5.6%
    anomalies, checked = check_anomalies(store, _settings())
    assert checked == 1
    assert anomalies == []
    store.close()


def test_anomaly_detected(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    store.arm_replace_all([_arm_route(100.0)])
    store.dataset_add("t.xlsx", True, {}, [asdict(_shipment(amount=80000))])  # 124.2 vs 100 = +24%
    anomalies, checked = check_anomalies(store, _settings())
    assert checked == 1
    assert len(anomalies) == 1
    a = anomalies[0]
    assert a.deviation_pct == pytest.approx(24.2, abs=0.2)
    assert a.etalon_source == "АРМ"
    assert a.order_number == "УЛТИ0001"
    # водяная метка установлена: повтор без новых данных ничего не находит
    anomalies2, checked2 = check_anomalies(store, _settings())
    assert checked2 == 0 and anomalies2 == []
    # full=True находит заново
    anomalies3, checked3 = check_anomalies(store, _settings(), full=True)
    assert checked3 == 1 and len(anomalies3) == 1
    store.close()


def test_vat_mismatch_rows_skipped(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    store.arm_replace_all([_arm_route(100.0)])
    bad_vat = _shipment(amount=80000, vat=0.0)          # без НДС — не сопоставимо
    low_vat = _shipment(num="УЛТИ0002", amount=80000, vat=0.05)
    store.dataset_add("t.xlsx", True, {}, [asdict(bad_vat), asdict(low_vat)])
    anomalies, checked = check_anomalies(store, _settings())
    assert checked == 0   # обе строки отсеяны по базе НДС
    assert anomalies == []
    store.close()


def test_etalon_from_bulk(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    from core.geo import city_key
    store.bulk_replace_all([{
        "key": f"{city_key('Пермь г')}|{city_key('Стерлитамак г')}",
        "from_region": "Пермский край", "from_city": "Пермь г",
        "to_region": "Республика Башкортостан", "to_city": "Стерлитамак г",
        "etalon_rub_km_exvat": 80.0,   # ×1.22 = 97.6 с НДС
    }])
    store.dataset_add("t.xlsx", True, {}, [asdict(_shipment(amount=80000))])  # 124.2 vs 97.6 = +27%
    anomalies, checked = check_anomalies(store, _settings())
    assert checked == 1 and len(anomalies) == 1
    assert anomalies[0].etalon_source == "заливка"
    assert anomalies[0].etalon_rub_km == pytest.approx(97.6, abs=0.05)
    store.close()


def test_shipment_rate_basis():
    s = _shipment(amount=64400, km=644, vat=0.22, vat_incl=True)
    assert shipment_rate(s, 0.22) == pytest.approx(100.0)
    s2 = _shipment(amount=64400, km=644, vat=0.22, vat_incl=False)  # AD без НДС
    assert shipment_rate(s2, 0.22) == pytest.approx(122.0)
    s3 = _shipment(amount=64400, km=644, vat=0.0)
    assert shipment_rate(s3, 0.22) is None      # 0% — не сопоставимо
    s4 = _shipment(amount=64400, km=644, vat=None, vat_incl=True)
    assert shipment_rate(s4, 0.22) == pytest.approx(100.0)  # AE как есть
    s5 = _shipment(amount=64400, km=644, vat=None, vat_incl=False)
    assert shipment_rate(s5, 0.22) is None      # AD без ставки — не знаем база


def test_format_anomalies_grouped(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    store.arm_replace_all([_arm_route(100.0)])
    # 20 заказов на одном маршруте — в дайджесте это одна строка
    for i in range(20):
        store.dataset_add(f"f{i}.xlsx", True, {},
                          [asdict(_shipment(num=f"УЛТИ{i:04d}", amount=80000 + i * 1000))])
    anomalies, _ = check_anomalies(store, _settings(anomaly_max_report=5))
    assert len(anomalies) == 20
    text = format_anomalies(anomalies, _settings(anomaly_max_report=5), plain=True)
    assert "20 зак." in text
    assert "Пермь г → Стерлитамак г" in text
    assert len([l for l in text.splitlines() if l.startswith("•")]) == 1
    # второй маршрут — отдельная строка
    s2 = _shipment(num="УЛТИ9001", from_text="Клин г", to_text="Красная Пахра с")
    s2.from_region_name = "Московская область"
    s2.to_region_name = "Московская область"
    store2 = Store(str(tmp_path / "t2.sqlite3"))
    store2.arm_replace_all([_arm_route(100.0),
                            {**_arm_route(200.0, "Клин г", "Красная Пахра с")}])
    store2.dataset_add("f.xlsx", True, {}, [asdict(_shipment(amount=80000)), asdict(s2)])
    anomalies2, _ = check_anomalies(store2, _settings())
    text2 = format_anomalies(anomalies2, _settings(), plain=True)
    assert len([l for l in text2.splitlines() if l.startswith("•")]) == 2
    store.close()
    store2.close()


# ---------------------------------------------------------------------- freshness
def test_report_etalon_tie_no_crash(tmp_path):
    """Регрессия: в отчёте несколько маршрутов с ОДИНАКОВЫМИ (эталон, поездки).

    max() по кортежам (rate, trips, dict) без key сравнивал словари и падал
    с TypeError ('>' not supported between instances of 'dict' and 'dict') —
    боевой кейс «/rate Ленинградская область - Московская область».
    """
    from core.analytics import build_report_sources
    from core.models import ResolvedPoint
    store = Store(str(tmp_path / "t.sqlite3"))
    routes = [
        {"from_region": "Ленинградская область", "from_city": "Гатчина г",
         "to_region": "Московская область", "to_city": "Москва г",
         "deviation": 0.10, "trips": 3, "actual_rate": 110.0,
         "etalon_rate": 100.0, "new_etalon_rate": None, "analyst_comment": ""},
        {"from_region": "Ленинградская область", "from_city": "Всеволожск г",
         "to_region": "Московская область", "to_city": "Красногорск г",
         "deviation": -0.05, "trips": 3, "actual_rate": 95.0,
         "etalon_rate": 100.0, "new_etalon_rate": None, "analyst_comment": ""},
    ]
    store.report_add("t.xlsx", {"period": "тест"}, routes)
    from_p = ResolvedPoint(query="Ленинградская область",
                           region_name="Ленинградская область", region_id=39)
    to_p = ResolvedPoint(query="Московская область",
                         region_name="Московская область", region_id=1)
    warnings: list = []
    sources, etalon, route = build_report_sources(
        store, _settings(), from_p, to_p, warnings)
    assert etalon == 100.0
    assert route is not None
    store.close()


def test_freshness_warnings(tmp_path):
    from core.analytics import _freshness_warnings
    store = Store(str(tmp_path / "t.sqlite3"))
    s = _settings(orders_stale_days=10, arm_stale_days=14)
    store.dataset_add("t.xlsx", True, {}, [asdict(_shipment())])
    store.arm_replace_all([_arm_route()])
    warnings = []
    _freshness_warnings(store, s, warnings)
    assert warnings == []  # данные свежие
    # старим таблицы
    old = int(time.time()) - 40 * 86400
    with store._lock:
        store._conn.execute("UPDATE datasets SET uploaded_at = ?", (old,))
        store._conn.execute("UPDATE arm_routes SET ts = ?", (old,))
        store._conn.commit()
    _freshness_warnings(store, s, warnings)
    assert any("заказам 1С уже" in w for w in warnings)
    assert any("АРМ устарел" in w for w in warnings)
    store.close()