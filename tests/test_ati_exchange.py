"""Тесты клиента биржи ATI.SU (шлюз api.ati.su) — без сети, на фикстурах."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.ati_exchange import AtiExchangeClient, ExchangeCargo, ExchangeResult
from core.config import Settings
from core.store import Store


def _settings(**kw):
    defaults = dict(tg_bot_token="", ati_token="")
    defaults.update(kw)
    return Settings(**defaults)


CITIES = {
    "200": {"id": 200, "name": "Ростов-на-Дону", "region_id": 7},
    "283": {"id": 283, "name": "Ульяновск", "region_id": 25},
    "1092": {"id": 1092, "name": "Миллерово", "region_id": 7},
}
REGIONS = {"7": {"name": "Ростовская область"}, "25": {"name": "Ульяновская область"}}


def _cargo(number="PCJ926518", load_id="abc", dist=1317, sum_vat=110000.0,
           vat=22, money_type=1, weight=21, from_city_id=200,
           avg_min=52.1, avg_max=81.0, first="2026-11-05"):
    return {
        "load_id": load_id, "load_number": number,
        "route": {"distance": dist},
        "loading": {"city_id": from_city_id, "first_date": f"{first}T00:00:00Z"},
        "unloading": {"city_id": 283},
        "cargo": {"weight": weight, "volume": 82, "cargo_type": "ТНП"},
        "payment": {
            "money_type_id": money_type,
            "sum_with_nds": sum_vat or 0,
            "sum_without_nds": (sum_vat / 1.22) if sum_vat else 0,
            "rates_with_vat": ([{"rate_with_vat": sum_vat, "vat_percent": vat}]
                               if sum_vat else []),
        },
        "average_rate": {"type": "with-vat", "min_avg_price_per_km": avg_min,
                         "max_avg_price_per_km": avg_max},
        "added_at": "2026-11-05T12:28:11Z", "offers_count": 0,
    }


# ---------------------------------------------------------------------- парсинг
def test_parse_cargo_with_price():
    c = AtiExchangeClient._parse_cargo(_cargo(), CITIES, REGIONS)
    assert c.load_number == "PCJ926518"
    assert c.from_city == "Ростов-на-Дону"
    assert c.from_region == "Ростовская область"
    assert c.to_city == "Ульяновск"
    assert c.weight_t == 21
    assert c.distance_km == 1317
    assert c.price_rub == 110000.0
    assert c.price_rub_km == 83.52          # 110000/1317
    assert c.vat_percent == 22
    assert c.avg_km_min == 52.1 and c.avg_km_max == 81.0
    assert c.first_date == "2026-11-05"


def test_parse_cargo_no_price():
    c = AtiExchangeClient._parse_cargo(
        _cargo(money_type=22, sum_vat=0), CITIES, REGIONS)
    assert c.price_rub is None and c.price_rub_km is None


def test_parse_cargo_millerov():
    c = AtiExchangeClient._parse_cargo(_cargo(from_city_id=1092), CITIES, REGIONS)
    assert c.from_city == "Миллерово"


# ---------------------------------------------------------------------- сводка
def test_summarize_with_prices():
    cargos = [AtiExchangeClient._parse_cargo(_cargo(sum_vat=110000.0), CITIES, REGIONS),
              AtiExchangeClient._parse_cargo(_cargo(number="X2", load_id="x",
                                                    sum_vat=120000.0), CITIES, REGIONS),
              AtiExchangeClient._parse_cargo(_cargo(money_type=22, sum_vat=0),
                                             CITIES, REGIONS)]
    res = ExchangeResult(ok=True, total_items=3, cargos=cargos, authorized=True)
    s = AtiExchangeClient.summarize(res)
    assert "2 с ценой" in s
    assert "83.5" in s and "91.1" in s
    assert "ср. 87.3" in s
    assert "Ростов-на-Дону" in s


def test_summarize_unauthorized_with_token():
    res = ExchangeResult(ok=True, total_items=5, cargos=[], authorized=False,
                         token_present=True)
    s = AtiExchangeClient.summarize(res)
    assert "токен не распознан" in s


def test_summarize_anonymous():
    res = ExchangeResult(ok=True, total_items=5, cargos=[], authorized=False,
                         token_present=False)
    assert "анонимно" in AtiExchangeClient.summarize(res)


def test_summarize_empty():
    res = ExchangeResult(ok=True, total_items=0, cargos=[])
    assert "нет" in AtiExchangeClient.summarize(res)
    res2 = ExchangeResult(ok=False, note="биржа недоступна: ConnectTimeout")
    assert "недоступна" in AtiExchangeClient.summarize(res2)


# ---------------------------------------------------------------------- регионы
def test_region_id_fuzzy(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    store.cache_set("geo_cache", "exchange:regions", {
        "московская область": 1, "ростовская область": 7,
        "ульяновская область": 25, "кемеровская область": 60,
    })
    client = AtiExchangeClient(store, _settings())
    assert client.region_id("Ростовская область") == 7
    assert client.region_id("Ульяновская область") == 25
    # «Кемеровская область — Кузбасс» (наше имя) → биржевое «Кемеровская область»
    assert client.region_id("Кемеровская область — Кузбасс") == 60
    assert client.region_id("Атлантическая область") is None
    assert client.region_id("") is None
    client.close()
    store.close()


# ---------------------------------------------------------------------- кэш/ошибки
def test_search_uses_cache(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    store.cache_set("geo_cache", "exchange:regions",
                    {"ростовская область": 7, "ульяновская область": 25})
    cargo = AtiExchangeClient._parse_cargo(_cargo(), CITIES, REGIONS)
    store.cache_set("ati_cache", "exchange:7:25:16:22:today-plus::auth",
                    {"total": 5, "authorized": True, "cargos": [cargo.__dict__]})
    client = AtiExchangeClient(store, _settings(ati_token="t"))
    res = client.search("Ростовская область", "Ульяновская область")
    assert res.ok and res.total_items == 5
    assert len(res.cargos) == 1 and res.cargos[0].price_rub_km == 83.52
    client.close()
    store.close()


def test_search_no_regions(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    store.cache_set("geo_cache", "exchange:regions", {"ульяновская область": 25})
    client = AtiExchangeClient(store, _settings())
    res = client.search("", "Ульяновская область")
    assert not res.ok and "нет имён" in res.note
    res2 = client.search("Где-то", "Ульяновская область")
    assert not res2.ok and "не найден" in res2.note
    client.close()
    store.close()