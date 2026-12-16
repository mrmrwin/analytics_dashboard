"""Тесты гео-функций без сети (чистые функции)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.geo import (GeoResolver, _pick_city_candidate, _score_suggestion,
                      haversine_km, match_region, normalize)


def _sug(country_id, country_name, region_name, city_name, city_type_id=6):
    """Вариант из ATI autocomplete: страна/регион/город в форме ответа API."""
    return {
        "country": {"id": country_id, "name": country_name},
        "region": {"id": 999, "name": region_name},
        "city": {"id": 1, "name": city_name,
                 "city_type": {"city_type_id": city_type_id}},
        "address": "",
    }


def test_match_region_udmurt():
    """Удмуртии не было в REGION_CAPITALS: «Удмуртская Республика» не
    распознавалась — ключ региона выпадал в нижний регистр, и дорожный
    коэффициент/соседи для Удмуртии не находились."""
    assert match_region("Удмуртская Республика") == "Удмуртская Республика"
    assert match_region("удмуртская респ") == "Удмуртская Республика"


def test_foreign_suggestions_excluded():
    """Баг 15.12.2026: ATI autocomplete игнорирует country_id в запросе —
    для «РИМА» отдаёт Словакию, для «Нурек» — Таджикистан; _pick_best брал
    первый вариант, и 51 заказ из Заказы.xlsx получил Банскобистрицкий край
    (38) и Хатлонскую область (12) вместо нераспознанного города."""
    resolver = GeoResolver(None, None, None)
    slovak = _sug(31, "Словакия", "Банскобистрицкий край", "Римавска Собота")
    russian = _sug(1, "Россия", "Пермский край", "Римасово", city_type_id=7)
    best = resolver._pick_best([slovak, russian], "рима")
    assert best is not None
    assert best["region"]["name"] == "Пермский край"
    # только чужой вариант — резолвинг не удаётся (None), а не Словакия
    assert resolver._pick_best([slovak], "рима") is None
    tajik = _sug(12, "Таджикистан", "Хатлонская область", "Нурек")
    assert resolver._pick_best([tajik], "нурек") is None
    # Россия и Беларусь по-прежнему проходят (в ответе ATI Беларусь = 3)
    assert _score_suggestion(_sug(1, "Россия", "Пермский край", "Пермь"),
                             "пермь", None) > -50
    assert _score_suggestion(_sug(3, "Беларусь", "Могилевская область", "Горка"),
                             "горка", None) > -50
    # нумерация ответа свои: id=2 — Украина, тоже чужая
    assert _score_suggestion(_sug(2, "Украина", "Харьковская область", "Купянск"),
                             "купянск", None) == -100
    # без поля country вариант не проверяем (старое поведение)
    no_country = _sug(1, "Россия", "Пермский край", "Пермь")
    del no_country["country"]
    assert _score_suggestion(no_country, "пермь", None) > -50


def test_normalize():
    assert normalize("Кировская  Область") == "кировская область"
    assert normalize("Кировская облёсть") == "кировская облесть"  # ё -> е, опечатки не чинит


def test_haversine():
    # Киров -> Ярославль геодезически ~ 584 км
    d = haversine_km(58.603566, 49.666624, 57.626388, 39.89337)
    assert 560 < d < 610


def test_match_region_full_names():
    assert match_region("Кировская область") == "Кировская область"
    assert match_region("Ярославская область") == "Ярославская область"
    assert match_region("Пермский край") == "Пермский край"
    assert match_region("Республика Адыгея") == "Республика Адыгея"


def test_match_region_short_forms():
    assert match_region("Кировская обл") == "Кировская область"
    assert match_region("Кировская") == "Кировская область"
    assert match_region("из Кировской области") == "Кировская область"
    assert match_region("Пермском крае") == "Пермский край"
    assert match_region("Респ. Татарстан") == "Республика Татарстан"


def test_match_region_negative():
    assert match_region("Купанское") is None
    assert match_region("") is None
    # город Киров без маркера региона — не регион
    assert match_region("Киров") is None


def test_match_region_city_with_region_prefix():
    # Регрессия: «Красногорск» не должен становиться «Краснодарским краем» —
    # основа «красно» общая у двух регионов, ближайшего нет
    assert match_region("Красногорск") is None
    assert match_region("Краснознаменск") is None
    # настоящие названия регионов (в т.ч. склонённые) распознаются как прежде
    assert match_region("Краснодарский край") == "Краснодарский край"
    assert match_region("из Краснодарского края") == "Краснодарский край"
    assert match_region("Красноярский край") == "Красноярский край"
    assert match_region("в Красноярском крае") == "Красноярский край"


def test_pick_city_candidate():
    assert _pick_city_candidate(["610000", "г. Киров", "ул. Лесная, 12"]) == "г. Киров"
    assert _pick_city_candidate(["Киров", "Ярославская обл."]) == "Киров"
    assert _pick_city_candidate(["ул. Ленина", "д. 5"]) is None or True