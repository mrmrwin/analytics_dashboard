"""Дорожные коэффициенты по регионам: калибровка по собственным данным.

Зачем: дорожный коэффициент ROAD_FACTOR — одно число на всю страну. Реальное
отношение «дорожный км / геодезический км» у коротких внутрирегиональных плеч
и у длинных северных разное; оценка по прямой для регионов, где в выгрузке нет
расстояния, искажает руб/км.

Как коэффициент выводится (математически, а не руками):
1. Для каждого маршрута, где известно дорожное расстояние (дистанция заказа
   из выгрузки 1С) и обе точки имеют координаты, берём отношение
   ratio = road_km / haversine_km (геодезическое расстояние).
2. Отношения группируются по регионам, которых маршрут касается (откуда или
   куда); на регион берётся МЕДИАНА — устойчива к выбросам: одна битая
   дистанция в источнике не утащит коэффициент, в отличие от среднего.
3. Регион с числом наблюдений < MIN_SAMPLES не доверяем (верим глобальному
   ROAD_FACTOR). Итоговые коэффициенты зажаты в [MIN_FACTOR, MAX_FACTOR] —
   страховка от мусорных расстояний в выгрузках.
4. Для оценки между точками A и B: factor = среднее коэффициентов обоих
   регионов (если один регион без данных — берётся имеющийся; если оба —
   глобальный ROAD_FACTOR).
5. Пересчёт — когда появилась новая выгрузка (водяная метка: максимальный id
   датасета в meta) или спустя FACTOR_TTL_DAYS дней. Расчёт — локальная
   арифметика по уже сохранённым данным, сети не трогает.

Границы расчёта: источник расстояний пока один — заказы из выгрузок 1С
(у недельных отчётов и АРМ расстояния есть, но координаты городов в
хранилище не сохранены; добавим вторым этапом, когда захотим ещё точности).
"""

from __future__ import annotations

import statistics
import time
from typing import Optional

from .geo import haversine_km, match_region, normalize
from .models import ResolvedPoint
from .store import Store

MIN_SAMPLES = 8            # наблюдений на регион, ниже — не верим
MIN_FACTOR, MAX_FACTOR = 1.05, 2.5
MIN_HAVERSINE_KM = 50.0    # меньше — отношение взрывается (пары точек в одном городе)
MAX_RATIO = 3.0            # ratio выше — битая дистанция в источнике, отбрасываем
FACTOR_TTL_DAYS = 7
_META_KEY = "road_factors"


def _region_key(name: Optional[str]) -> Optional[str]:
    """Каноническое имя региона; None если не субъект РФ/РБ."""
    if not name:
        return None
    canon = match_region(str(name))
    if canon:
        return canon
    norm = normalize(str(name))
    if " (" in norm:  # 'Республика Татарстан (Татарстан)'
        norm = norm.split(" (", 1)[0]
    return norm or None


def _max_dataset_id(store: Store) -> int:
    datasets = store.datasets_list(1)
    return int(datasets[0]["id"]) if datasets else 0


def compute_road_factors(store: Store) -> dict:
    """Считает коэффициенты по регионам из сохранённых заказов.

    Возвращает {"factors": {регион: коэффициент}, "samples": {регион: n},
    "orders_used": int} — только для регионов с достаточной выборкой.
    """
    ratios: dict[str, list[float]] = {}
    orders_used = 0
    for s in store.all_shipments():
        road = s.get("distance_km")
        if not road or road <= 0 or s.get("distance_estimated"):
            continue  # оценка по прямой — это то, что калибруем, а не источник
        lat1, lon1 = s.get("from_lat"), s.get("from_lon")
        lat2, lon2 = s.get("to_lat"), s.get("to_lon")
        if None in (lat1, lon1, lat2, lon2):
            continue
        hav = haversine_km(lat1, lon1, lat2, lon2)
        if hav < MIN_HAVERSINE_KM:
            continue
        ratio = road / hav
        if ratio > MAX_RATIO:
            continue
        orders_used += 1
        for region in (_region_key(s.get("from_region_name")),
                       _region_key(s.get("to_region_name"))):
            if region:
                ratios.setdefault(region, []).append(ratio)

    factors: dict[str, float] = {}
    samples: dict[str, int] = {}
    for region, rs in ratios.items():
        if len(rs) < MIN_SAMPLES:
            continue
        factors[region] = round(min(max(statistics.median(rs), MIN_FACTOR),
                                    MAX_FACTOR), 2)
        samples[region] = len(rs)
    return {"factors": factors, "samples": samples, "orders_used": orders_used}


def get_road_factors(store: Store) -> dict:
    """Кэш коэффициентов в meta: пересчёт по новой выгрузке или по TTL."""
    cached = store.meta_get(_META_KEY)
    max_id = _max_dataset_id(store)
    now = time.time()
    if (cached and cached.get("datasets_max_id") == max_id
            and now - float(cached.get("ts") or 0) < FACTOR_TTL_DAYS * 86400):
        return cached.get("factors") or {}
    computed = compute_road_factors(store)
    store.meta_set(_META_KEY, {
        "ts": now,
        "datasets_max_id": max_id,
        "factors": computed["factors"],
        "samples": computed["samples"],
        "orders_used": computed["orders_used"],
    })
    return computed["factors"]


def factor_for_point(pair: tuple[Optional[str], Optional[str]],
                     factors: dict,
                     default: float) -> float:
    """Среднее коэффициентов регионов пары точек; default — если оба без данных."""
    vals = [factors[k] for k in (_region_key(pair[0]), _region_key(pair[1]))
            if k and k in factors]
    if not vals:
        return default
    return round(sum(vals) / len(vals), 3)


class RoadFactorCache:
    """Обёртка для GeoResolver: кэш факторов на время сессии + сброс по meta."""

    def __init__(self, store: Store):
        self._store = store
        self._factors: Optional[dict] = None
        self._watermark: Optional[int] = None

    def factors(self) -> dict:
        max_id = _max_dataset_id(self._store)
        if self._factors is None or self._watermark != max_id:
            self._factors = get_road_factors(self._store)
            self._watermark = max_id
        return self._factors

    def for_points(self, a: ResolvedPoint, b: ResolvedPoint,
                   default: float) -> float:
        return factor_for_point((a.region_name, b.region_name),
                                self.factors(), default)