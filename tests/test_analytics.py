"""Тесты ядра аналитики (без сети)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.analytics import (_aggregate_average_prices, compute_recommendation,
                            normalize_vat, round_rate)
from core.config import Settings
from core.models import RateSource


def test_normalize_vat():
    assert normalize_vat(100, True, 0.22) == 100
    assert normalize_vat(100, False, 0.22) == 122


def test_round_rate():
    assert round_rate(83.6, 1) == 84
    assert round_rate(83.4, 1) == 83


def test_aggregate_average_prices():
    data = {
        "Data": [
            {"LoadsCount": 10, "Prices": {"AveragePrice": 80.0}},
            {"LoadsCount": 30, "Prices": {"AveragePrice": 90.0}},
        ],
        "Distance": 600,
        "WithNDS": True,
    }
    agg = _aggregate_average_prices(data, 0.22)
    # средневзвешенная: (80*10 + 90*30)/40 = 87.5
    assert agg["rub_per_km"] == 87.5
    assert agg["loads_count"] == 40
    assert agg["distance_km"] == 600


def _settings(**kw):
    defaults = dict(tg_bot_token="", ati_token="", weight_1c_3m=0.35,
                    weight_1c_cur=0.25, weight_ati_region=0.2, weight_ati_city=0.2,
                    weight_ati_loads=0.15, recommend_threshold=0.05,
                    min_1c_shipments=5, round_to=1)
    defaults.update(kw)
    return Settings(**defaults)


def _src(key, rate, weight, sample=None, available=True, label=None):
    return RateSource(key=key, label=label or key, rub_per_km=rate,
                      weight=weight, sample=sample, available=available)


def test_recommendation_no_data():
    rec = compute_recommendation({}, None, _settings())
    assert rec.action == "нет данных"
    assert rec.confidence == "low"


def test_recommendation_1c_only_set_rate():
    sources = {
        "1c_3m": _src("1c_3m", 83.3, 0.35, sample="24 отправки"),
        "1c_cur": _src("1c_cur", 83.3, 0.25, sample="8 отправок"),
    }
    rec = compute_recommendation(sources, 95, _settings())
    # target = (83.3*.35 + 83.3*.25)/.6 = 83.3 -> 83
    # delta = (83-95)/95 = -12.6% -> понизить
    assert rec.action == "понизить"
    assert rec.value_rub_per_km == 83


def test_recommendation_within_threshold():
    sources = {
        "1c_3m": _src("1c_3m", 92.0, 0.35, sample="10 отправок"),
        "ati_region": _src("ati_region", 96.5, 0.2, sample="120 грузов"),
        "ati_city": _src("ati_city", 97.1, 0.2, sample="80 грузов"),
    }
    rec = compute_recommendation(sources, 95, _settings())
    # target = (92*.35+96.5*.2+97.1*.2)/.75 = 94.03 -> 94; delta=-1.05% -> без изменений
    assert rec.action == "без изменений"
    assert rec.value_rub_per_km == 95
    assert rec.confidence == "high"


def test_recommendation_renames_weight_normalization():
    # только ati_city доступен — вес нормализуется, target = его значение
    sources = {"ati_city": _src("ati_city", 100.0, 0.2, sample="50 грузов")}
    rec = compute_recommendation(sources, None, _settings())
    assert rec.action == "установить"
    assert rec.value_rub_per_km == 100
    assert rec.confidence == "medium"


def test_recommendation_low_confidence_few_shipments():
    sources = {"1c_3m": _src("1c_3m", 80.0, 0.35, sample="2 отправки")}
    rec = compute_recommendation(sources, None, _settings())
    assert rec.confidence == "low"