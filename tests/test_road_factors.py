"""Калибровка дорожных коэффициентов по регионам из своих выгрузок (без сети)."""

import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.geo import haversine_km
from core.models import Shipment
from core.road_factors import (MAX_FACTOR, compute_road_factors,
                               factor_for_point, get_road_factors)
from core.store import Store

PERM = (58.0105, 56.2502)   # Пермский край
YAR = (57.6264, 39.8933)    # Ярославская область
KZN = (55.7963, 49.1088)    # Республика Татарстан
ROSTOV = (47.2357, 39.7015)


def _ship(r_from, r_to, p1, p2, ratio):
    return Shipment(
        date="2026-11-01", from_text="Пермь", to_text="Ярославль",
        amount_rub=100000,
        distance_km=round(haversine_km(*p1, *p2) * ratio, 1),
        order_type="БХИ", vat_included=True,
        from_region_name=r_from, to_region_name=r_to,
        from_lat=p1[0], from_lon=p1[1], to_lat=p2[0], to_lon=p2[1],
        distance_estimated=False,
    )


def _store(tmp_path, shipments):
    store = Store(str(tmp_path / "t.sqlite3"))
    store.dataset_add("t.xlsx", True, {"parsed": len(shipments)},
                      [asdict(s) for s in shipments])
    return store


def test_median_per_region_and_min_samples(tmp_path):
    """Медиана по региону, порог MIN_SAMPLES: Ростовская с 2 наблюдениями — не верим."""
    ships = (
        [_ship("Пермский край", "Ярославская область", PERM, YAR, 1.3)
         for _ in range(10)]
        + [_ship("Республика Татарстан", "Ярославская область", KZN, YAR, 1.1)
           for _ in range(8)]
        + [_ship("Пермский край", "Республика Татарстан", PERM, KZN, 2.0)
           for _ in range(3)]
        + [_ship("Ростовская область", "Ярославская область", ROSTOV, YAR, 1.2)
           for _ in range(2)])
    store = _store(tmp_path, ships)
    fac = compute_road_factors(store)["factors"]
    # Пермский: медиана [1.3]*10 + [2.0]*3 = 1.3; Татарстан: [1.1]*8+[2.0]*3 = 1.1
    assert fac["Пермский край"] == 1.3
    assert fac["Республика Татарстан"] == 1.1
    # Ярославская: медиана [1.1]*8 + [1.2]*2 + [1.3]*10 = (1.2+1.3)/2
    assert fac["Ярославская область"] == 1.25
    assert "Ростовская область" not in fac
    store.close()


def test_outlier_ratio_dropped_and_clipped(tmp_path):
    """ratio > MAX_RATIO — битая дистанция в источнике (отбрасываем);
    медиана выше MAX_FACTOR — зажимаем."""
    store = _store(tmp_path, [_ship("Пермский край", "Ярославская область",
                                    PERM, YAR, 3.5) for _ in range(10)])
    assert "Пермский край" not in compute_road_factors(store)["factors"]
    store.close()
    store = _store(tmp_path, [_ship("Пермский край", "Ярославская область",
                                    PERM, YAR, 2.9) for _ in range(8)])
    assert compute_road_factors(store)["factors"]["Пермский край"] == MAX_FACTOR
    store.close()


def test_estimated_distances_not_source(tmp_path):
    """Оценка по прямой — это то, что калибруем; в саму калибровку не входит."""
    s = _ship("Пермский край", "Ярославская область", PERM, YAR, 1.3)
    s.distance_estimated = True
    store = _store(tmp_path, [s for _ in range(10)])
    assert compute_road_factors(store)["orders_used"] == 0
    store.close()


def test_factor_for_point_fallback():
    fac = {"Пермский край": 1.3}
    assert factor_for_point(("Пермский край", "Неизвестная область"),
                            fac, 1.25) == 1.3
    assert factor_for_point(("Неизвестная А", "Неизвестная Б"), fac, 1.25) == 1.25
    # оба региона есть — среднее плеча
    assert factor_for_point(("Пермский край", "Республика Татарстан"),
                            {"Пермский край": 1.3,
                             "Республика Татарстан": 1.1}, 1.25) == 1.2


def test_get_road_factors_cached_by_watermark(tmp_path):
    store = _store(tmp_path, [_ship("Пермский край", "Ярославская область",
                                    PERM, YAR, 1.3) for _ in range(10)])
    assert get_road_factors(store)["Пермский край"] == 1.3
    meta = store.meta_get("road_factors")
    assert meta and meta["datasets_max_id"] == 1
    # новая выгрузка → водяная метка меняется → пересчёт
    store.dataset_add("t2.xlsx", True, {}, [])
    assert get_road_factors(store)["Пермский край"] == 1.3
    assert store.meta_get("road_factors")["datasets_max_id"] == 2
    store.close()