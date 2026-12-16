"""Тесты калибровки на решениях аналитика. Без сети."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from core.calibration import (DecisionExample, apply_calibration, collect_examples,
                              decision_stats, predict_decision, replay_match,
                              suggest_rules)
from core.config import Settings
from core.models import RateSource, Recommendation
from core.store import Store


def _settings(**kw):
    defaults = dict(tg_bot_token="", ati_token="")
    defaults.update(kw)
    return Settings(**defaults)


def _ex(dev, trips, actual, etalon, decision, ati=None, route="Тест -> Маршрут"):
    return DecisionExample(
        report_id=1, period="p", route=route, from_region="A", to_region="B",
        deviation_pct=dev, trips=trips, actual=actual, etalon=etalon,
        decision=decision, ati=ati, comment="",
    )


# ---------------------------------------------------------------------- статистика
def test_decision_stats():
    examples = [
        _ex(+30.2, 1, 139.3, 107, 139, ati=147),     # повышение
        _ex(+17.9, 1, 107.2, 91, 107, ati=112),      # повышение
        _ex(-20.5, 2, 128.7, 162, 150, ati=122),     # снижение
        _ex(-10.0, 2, 90, 100, None, ati=95),        # сохранён
        _ex(+3.0, 5, 103, 100, None),                # сохранён
        _ex(-29.0, 8, 82, 115, None, ati=81.5),      # сохранён при большом отклонении
    ]
    st = decision_stats(examples)
    assert st["total"] == 6
    assert st["changed"] == 3
    assert st["ups"] == 2 and st["downs"] == 1
    assert st["up_min_dev"] == pytest.approx(17.9)
    assert st["down_min_dev"] == pytest.approx(20.5)
    assert st["changed_with_ati"] == 3
    assert st["kept_max_abs_dev"] == pytest.approx(29.0)


def test_suggest_rules_defaults():
    st = decision_stats([])
    rules = suggest_rules(st, _settings())
    assert rules["up_min_dev"] == 18.0
    assert rules["down_min_dev"] == 20.0
    # с данными: порог = минимум − 0.5 (запас на пограничные случаи),
    # но не ниже safety-floor 10%/15%
    rules2 = suggest_rules({"up_min_dev": 25.0, "down_min_dev": 12.0,
                            "down_move_fraction": 0.25}, _settings())
    assert rules2["up_min_dev"] == 24.5
    assert rules2["down_min_dev"] == 15.0   # floor: данные 11.5 — слишком мягко
    assert rules2["down_move_fraction"] == 0.25
    # пограничный случай из боевого отчёта: изменение при +17.9%
    rules3 = suggest_rules({"up_min_dev": 17.9, "down_min_dev": 20.5}, _settings())
    assert rules3["up_min_dev"] == 17.4
    assert rules3["down_min_dev"] == 20.0


# ---------------------------------------------------------------------- predict
def test_predict_up():
    rules = {"up_min_dev": 18, "down_min_dev": 20, "down_move_fraction": 0.34}
    assert predict_decision(_ex(+20, 1, 120, 100, None, ati=125), rules) == 120
    assert predict_decision(_ex(+15, 1, 115, 100, None, ati=120), rules) is None


def test_predict_down_requires_ati():
    rules = {"up_min_dev": 18, "down_min_dev": 20, "down_move_fraction": 0.34}
    # АТИ ≈ факт -> снижение на 1/3 разрыва: 162 - 0.34*(162-128.7) = 150.7
    p = predict_decision(_ex(-20.5, 2, 128.7, 162, None, ati=122), rules)
    assert p == pytest.approx(151, abs=1)
    # без АТИ — не меняем
    assert predict_decision(_ex(-25, 1, 75, 100, None, ati=None), rules) is None
    # АТИ далеко от факта — не подтверждаем
    assert predict_decision(_ex(-25, 1, 75, 100, None, ati=140), rules) is None


def test_replay_match():
    rules = {"up_min_dev": 18, "down_min_dev": 20, "down_move_fraction": 0.34}
    examples = [
        _ex(+30.2, 1, 139.3, 107, 139, ati=147),   # TP (round(139.3)=139)
        _ex(-3.0, 2, 97, 100, None),               # TN
        # FP: АТИ≈факт (рынок подтверждает), правило бы снизило до 91.5, аналитик сохранил
        _ex(-25, 1, 75, 100, None, ati=76),
        _ex(+5.0, 1, 105, 100, 108),               # FN: аналитик поднял, правило нет
    ]
    m = replay_match(examples, rules)
    assert m["tp"] == 1 and m["tn"] == 1
    assert m["fp"] == 1 and m["fn"] == 1
    assert m["match_pct"] == 50.0
    assert len(m["mismatches"]) == 2


# ---------------------------------------------------------------------- apply
def _rec(action, value, delta, current=100.0, reasons=None):
    return Recommendation(action=action, value_rub_per_km=value,
                          current_rub_per_km=current, delta_pct=delta,
                          confidence="medium", reasons=reasons or [])


ATI_SRC = {"ati_region": RateSource(key="ati_region", label="АТИ", rub_per_km=122.0,
                                    weight=0.2, available=True)}
NO_ATI = {"ati_region": RateSource(key="ati_region", label="АТИ", rub_per_km=None,
                                   weight=0.2, available=False)}
RULES = {"up_min_dev": 18, "down_min_dev": 20, "down_move_fraction": 0.34}
STATS = {"changed": 5}


def test_apply_up_above_threshold():
    rec = _rec("повысить", 121.4, 21.4)
    out = apply_calibration(rec, ATI_SRC, 100.0, RULES, STATS)
    assert out.action == "повысить"
    assert out.value_rub_per_km == 121   # round по факту
    assert any("АТИ подтверждает" in r for r in out.reasons)


def test_apply_up_without_ati_low_confidence():
    rec = _rec("повысить", 121.4, 21.4)
    out = apply_calibration(rec, NO_ATI, 100.0, RULES, STATS)
    assert out.action == "повысить"
    assert out.confidence == "low"
    assert any("АТИ-подтверждения нет" in r for r in out.reasons)


def test_apply_downgrade_to_observe():
    rec = _rec("повысить", 110.0, 10.0)
    out = apply_calibration(rec, ATI_SRC, 100.0, RULES, STATS)
    assert out.action == "наблюдаем"
    assert out.value_rub_per_km is None
    assert any("порог" in r for r in out.reasons)


def test_apply_down_conservative():
    # бот хочет 110 при эталоне 142 (дельта -22.5%) -> по правилам: 142 - 0.34*(142-110) = 131.1
    rec = _rec("понизить", 110.0, -22.5, current=142.0)
    out = apply_calibration(rec, ATI_SRC, 142.0, RULES, STATS)
    assert out.action == "понизить"
    assert out.value_rub_per_km == pytest.approx(131, abs=1)
    assert any("консервативное" in r for r in out.reasons)


def test_apply_down_without_ati_observe():
    rec = _rec("понизить", 110.0, -22.5, current=142.0)
    out = apply_calibration(rec, NO_ATI, 142.0, RULES, STATS)
    assert out.action == "наблюдаем"
    assert any("АТИ" in r for r in out.reasons)


def test_apply_passthrough():
    for action in ("без изменений", "нет данных", "по АРМ", "установить"):
        rec = _rec(action, 100.0, 0.0)
        out = apply_calibration(rec, ATI_SRC, 100.0, RULES, STATS)
        assert out.action == action


# ---------------------------------------------------------------------- store + collect
def test_collect_examples_from_reports(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    routes = [
        {"from_region": "Кировская область", "from_city": "Мурыгино пгт",
         "to_region": "Республика Марий Эл", "to_city": "Йошкар-Ола г",
         "deviation": -0.174, "trips": 2, "actual_rate": 117.29, "etalon_rate": 142.0,
         "new_etalon_rate": None,
         "analyst_comment": "На АТИ обл-обл 106 руб/км. Оставляю без изменений."},
        {"from_region": "ПФО", "from_city": "Пермь г",
         "to_region": "ПФО", "to_city": "Киров г",
         "deviation": 0.25, "trips": 1, "actual_rate": 125.0, "etalon_rate": 100.0,
         "new_etalon_rate": 125.0, "analyst_comment": ""},
        {"from_region": "X", "from_city": "A", "to_region": "Y", "to_city": "B",
         "deviation": None},   # без отклонения — не пример
    ]
    store.report_add("t.xlsx", {"period": "9 ноября - 7 декабря"}, routes)
    examples = collect_examples(store)
    assert len(examples) == 2
    e1 = examples[0]
    assert e1.deviation_pct == pytest.approx(-17.4)
    assert e1.ati == 106.0        # из комментария «На АТИ обл-обл 106 руб/км»
    assert e1.decision is None
    e2 = examples[1]
    assert e2.decision == 125.0
    st = decision_stats(examples)
    assert st["changed"] == 1 and st["kept"] == 1
    store.close()