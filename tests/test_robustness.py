"""Регрессии на класс крашей «None/0 в сравнениях, делении и форматировании».

Семья бага max()-по-словарям (Ленинградская→Московская, 10.12.2026): неявные
операции над значениями, которые могут быть None/0/dict. Каждый тест ниже
повторяет найденный при аудите краш-класс — не удалять.
"""

import sys
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.anomaly import shipment_rate
from core.config import Settings
from core.excel_report import _compose_comment, collect_route_facts
from core.models import Recommendation, Shipment
from core.report import recommendation_label
from core.store import Store

RULES = {"up_min_dev": 18.0, "down_min_dev": 20.0, "down_move_fraction": 0.34}


def _shipment(date="2026-12-01", amount=50000, km=500, **kw):
    base = dict(date=date, from_text="Пермь г", to_text="Казань г",
                amount_rub=amount, distance_km=km, order_type="БХИ",
                vat_included=True, vat_rate_row=0.22)
    base.update(kw)
    return Shipment(**base)


def _p(amount_vat=61000.0, km=500.0, trips=2):
    return {"amount_vat": amount_vat, "km": km, "trips": trips,
            "from_city": "Пермь г", "to_city": "Казань г",
            "from_region": "Пермский край", "to_region": "Республика Татарстан"}


# ---------------------------------------------------------------------- эталон 0/None
def test_compose_comment_etalon_zero():
    """calc_vat=0 раньше давал ZeroDivisionError в (actual-etalon)/etalon."""
    comment, proposal = _compose_comment(_p(), {"calc_vat": 0}, None, RULES)
    assert proposal is None
    assert "Эталона в АРМ нет" in comment


def test_compose_comment_etalon_none():
    comment, proposal = _compose_comment(_p(), None, None, RULES)
    assert proposal is None
    assert "Эталона в АРМ нет" in comment


# ---------------------------------------------------------------------- label с None
def test_recommendation_label_none_values():
    """recommendation_label не должен падать, если у действия value=None."""
    for action in ("без изменений", "установить", "по АРМ", "повысить",
                   "понизить", "наблюдаем", "нет данных"):
        res = SimpleNamespace(recommendation=Recommendation(
            action=action, value_rub_per_km=None, current_rub_per_km=None))
        label = recommendation_label(res)
        assert isinstance(label, str) and label


# ---------------------------------------------------------------------- amount None
def test_shipment_rate_none_amount():
    """Строка с amount_rub=None (легаси-датасет) — не должна ронять comparison."""
    s = _shipment(amount=None)
    assert shipment_rate(s, 0.22) is None


def test_shipment_rate_zero_distance():
    assert shipment_rate(_shipment(km=0), 0.22) is None
    assert shipment_rate(_shipment(km=None), 0.22) is None


# ---------------------------------------------------------------------- мусорные даты
def test_collect_route_facts_bad_rows(tmp_path):
    """Битая дата и amount=None в датасете не должны ронять генерацию отчёта."""
    store = Store(str(tmp_path / "t.sqlite3"))
    rows_in = [
        _shipment(date="мусор"),                          # невалидная дата — пропуск
        _shipment(date="2026-12-01", amount=None),        # None-сумма — trips есть, суммы нет
        _shipment(date="2026-12-02"),                     # валидная
    ]
    store.dataset_add("t.xlsx", True, {}, [asdict(s) for s in rows_in])
    rows, window = collect_route_facts(store, Settings(tg_bot_token="", ati_token=""))
    assert window is not None                 # окно по валидным датам
    assert len(rows) == 1                     # одна пара городов
    assert rows[0]["trips"] == 2              # битая дата исключена, остальные посчитаны
    assert rows[0]["amount_vat"] == 50000     # None-сумма не попала в суммы
    store.close()