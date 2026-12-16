"""Биржа грузов ATI.SU через шлюз api.ati.su (Bearer-токен фирмы).

Разведка 10.12.2026. Два рабочих транспорта:

1. ОСНОВНОЙ: `POST {ati_api_base}/gw/search_loads/public/v1/loads/search`
   с Bearer-токенем (тот же ATI_SU_ACCESS_TOKEN, что и у всего бота).
   Тело: {"filter": {...}} — тот же формат, что у веб-версии:
   from/to {id, type:1 (регион), exactOnly}, dates {dateOption},
   weight {min,max}, опционально truckType/sortingType.
   Ответ (snake_case): total_count, is_user_authorized, loads[],
   cities{id→{name,full_name,region_id}}, regions{id→name}.
   Груз: load_number, route.distance, loading/unloading.city_id,
   cargo.weight, payment{sum_with_nds, sum_without_nds,
   rates_with_vat[{rate_with_vat, vat_percent}]}, average_rate
   {type, min_avg_price_per_km, max_avg_price_per_km}, first_date.
   ✅ С токеном is_user_authorized=true и ВИДНЫ ЦЕНЫ
   (фикс. ставка sum_with_nds + диапазон средних ATI по грузу).
   Анонимно (без токена) — поиск работает, но цены скрыты.

2. КАРТА РЕГИОНОВ биржи: `POST /gw/gis-dict/public/v1/geo/regions/by-ids`
   {"ids":[1..159]} — гео-система биржи НЕ совпадает с api.ati.su
   (Ростовская=7, Ульяновская=25, Московская=1…). Основной путь —
   api.ati.su, запасной — loads.ati.su (оба анонимные).

Цены в recommendation: source "ati_exchange" с весом
EXCHANGE_PRICE_WEIGHT (по умолчанию 0.10), если у ≥1 груза есть
фикс. цена и расстояние; руб/км = sum_with_nds / distance (уже с НДС).

Раньше был веб-эндпоинт loads.ati.su + cookies-сессия — НЕ нужен:
токен работает лучше (cookies не восстанавливались, токен — да).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Optional

import httpx

from .config import Settings
from .geo import normalize
from .store import Store

WEB_BASE_FALLBACK = "https://loads.ati.su"
SEARCH_PATH = "/gw/search_loads/public/v1/loads/search"
REGIONS_PATH = "/gw/gis-dict/public/v1/geo/regions/by-ids"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

_REGIONS_CACHE_KEY = "exchange:regions"
_REGIONS_TTL = 30 * 86400
_REGION_ID_SCAN = list(range(1, 160))


@dataclass
class ExchangeCargo:
    cargo_id: str = ""
    load_number: str = ""
    from_city: str = ""
    from_region: str = ""
    to_city: str = ""
    to_region: str = ""
    weight_t: Optional[float] = None
    distance_km: Optional[float] = None
    first_date: str = ""
    last_date: str = ""
    add_date: str = ""
    price_rub: Optional[float] = None       # фикс. ставка всего, с НДС
    price_rub_km: Optional[float] = None    # = price_rub / distance
    vat_percent: Optional[float] = None     # из rates_with_vat
    avg_km_min: Optional[float] = None      # average_rate.min_avg_price_per_km
    avg_km_max: Optional[float] = None      # average_rate.max_avg_price_per_km
    offers_count: int = 0


@dataclass
class ExchangeResult:
    ok: bool = False
    total_items: int = 0
    cargos: list = field(default_factory=list)
    authorized: bool = False       # is_user_authorized (токен распознан биржей)
    token_present: bool = False    # токен вообще передавался
    captcha: bool = False
    from_name: str = ""
    to_name: str = ""
    note: str = ""
    from_region_id: Optional[int] = None
    to_region_id: Optional[int] = None

    @property
    def priced(self) -> list:
        return [c for c in self.cargos if c.price_rub_km]


class AtiExchangeError(Exception):
    pass


class AtiExchangeClient:
    def __init__(self, store: Store, settings: Settings):
        self.store = store
        self.s = settings
        self._http: Optional[httpx.Client] = None

    def _client(self, auth: bool = True) -> httpx.Client:
        if self._http is None:
            headers = {"User-Agent": UA, "Accept": "application/json",
                       "Content-Type": "application/json"}
            if auth and self.s.ati_token:
                headers["Authorization"] = f"Bearer {self.s.ati_token}"
            self._http = httpx.Client(timeout=25.0, headers=headers)
        return self._http

    def close(self) -> None:
        if self._http is not None:
            self._http.close()
            self._http = None

    @property
    def has_token(self) -> bool:
        return bool(self.s.ati_token)

    # ------------------------------------------------------------------ регионы
    def region_map(self) -> dict:
        """Карта регионов биржи: нормализованное имя -> region_id (кэш 30 дней).

        Основной путь — api.ati.su (с токеном), запасной — loads.ati.su.
        """
        cached = self.store.cache_get("geo_cache", _REGIONS_CACHE_KEY, _REGIONS_TTL)
        if cached:
            return cached
        last_err = None
        for base in (self.s.ati_api_base.rstrip("/"), WEB_BASE_FALLBACK):
            for auth in ((True, False) if base == self.s.ati_api_base.rstrip("/") else (False,)):
                try:
                    headers = {}
                    client = self._client(auth=auth)
                    r = client.post(base + REGIONS_PATH, json={"ids": _REGION_ID_SCAN})
                    if r.status_code != 200:
                        last_err = f"HTTP {r.status_code}"
                        continue
                    data = r.json()
                    items = data if isinstance(data, list) else (
                        data.get("regions") or data.get("items") or [])
                    rmap = {}
                    for it in items:
                        name = str(it.get("name") or "")
                        rid = it.get("region_id")
                        if name and rid is not None:
                            rmap[normalize(name)] = int(rid)
                    if rmap:
                        self.store.cache_set("geo_cache", _REGIONS_CACHE_KEY, rmap)
                        return rmap
                    last_err = "пустой словарь"
                except Exception as exc:
                    last_err = f"{type(exc).__name__}: {exc}"
        raise AtiExchangeError(f"биржа: карта регионов недоступна ({last_err})")

    def region_id(self, region_name: str) -> Optional[int]:
        if not region_name:
            return None
        rmap = self.region_map()
        norm = normalize(region_name)
        if norm in rmap:
            return rmap[norm]
        from .geo import match_region
        canon = match_region(region_name)
        if canon and normalize(canon) in rmap:
            return rmap[normalize(canon)]
        best = None
        for name, rid in rmap.items():
            if len(name) > 5 and (name in norm or norm in name):
                if best is None or len(name) > len(best[0]):
                    best = (name, rid)
        return best[1] if best else None

    # ------------------------------------------------------------------ поиск
    def search(self, from_region_name: str, to_region_name: str,
               weight_min: Optional[int] = None, weight_max: Optional[int] = None,
               date_option: str = "today-plus", truck_type: Optional[str] = None,
               cache_minutes: Optional[int] = None) -> ExchangeResult:
        """Поиск грузов биржи по паре регионов (цены — если токены распознан)."""
        res = ExchangeResult(from_name=from_region_name, to_name=to_region_name,
                             token_present=self.has_token)
        if not (from_region_name and to_region_name):
            res.note = "нет имён регионов для поиска на бирже"
            return res
        w_min = self.s.exchange_weight_min if weight_min is None else weight_min
        w_max = self.s.exchange_weight_max if weight_max is None else weight_max
        cache_min = self.s.exchange_cache_minutes if cache_minutes is None else cache_minutes

        try:
            rid_from = self.region_id(from_region_name)
            rid_to = self.region_id(to_region_name)
        except AtiExchangeError as exc:
            res.note = str(exc)
            return res
        if rid_from is None or rid_to is None:
            miss = [n for n, rid in ((from_region_name, rid_from), (to_region_name, rid_to))
                    if rid is None]
            res.note = f"регион не найден на бирже: {', '.join(miss)}"
            return res
        res.from_region_id, res.to_region_id = rid_from, rid_to

        cache_key = (f"exchange:{rid_from}:{rid_to}:{w_min}:{w_max}:"
                     f"{date_option}:{truck_type or ''}:{'auth' if self.has_token else 'anon'}")
        cached = self.store.cache_get("ati_cache", cache_key, cache_min * 60)
        if cached is not None:
            return self._from_cached(cached, res)

        flt: dict = {
            "from": {"id": rid_from, "type": 1, "exactOnly": True},
            "to": {"id": rid_to, "type": 1, "exactOnly": True},
            "dates": {"dateOption": date_option},
        }
        if w_min or w_max:
            flt["weight"] = {"min": w_min or 0, "max": w_max or 100}
        if truck_type:
            flt["truckType"] = str(truck_type)
        try:
            r = self._client(auth=self.has_token).post(
                self.s.ati_api_base.rstrip("/") + SEARCH_PATH, json={"filter": flt})
        except Exception as exc:
            res.note = f"биржа недоступна: {type(exc).__name__}"
            return res
        if r.status_code in (403, 429):
            res.note = f"биржа ограничивает запросы (HTTP {r.status_code}) — подождите"
            return res
        if r.status_code != 200:
            res.note = f"биржа: HTTP {r.status_code}"
            return res
        try:
            data = r.json()
        except ValueError:
            res.note = "биржа: не-JSON ответ"
            return res

        cities = data.get("cities") or {}
        regions = data.get("regions") or {}
        res.ok = True
        res.authorized = bool(data.get("is_user_authorized"))
        res.total_items = int(data.get("total_count") or 0)
        res.cargos = [self._parse_cargo(l, cities, regions)
                      for l in (data.get("loads") or [])]
        self.store.cache_set("ati_cache", cache_key, {
            "total": res.total_items, "authorized": res.authorized,
            "cargos": [c.__dict__ for c in res.cargos],
        })
        return res

    def _from_cached(self, cached: dict, res: ExchangeResult) -> ExchangeResult:
        res.ok = True
        res.authorized = bool(cached.get("authorized"))
        res.total_items = int(cached.get("total") or 0)
        res.cargos = [ExchangeCargo(**c) for c in (cached.get("cargos") or [])]
        return res

    @staticmethod
    def _parse_cargo(l: dict, cities: dict, regions: dict) -> ExchangeCargo:
        def city_name(side: str) -> str:
            cid = (l.get(side) or {}).get("city_id")
            info = cities.get(str(cid)) if cid is not None else None
            if info:
                return str(info.get("name") or "")
            return ""

        def region_name(side: str) -> str:
            cid = (l.get(side) or {}).get("city_id")
            info = cities.get(str(cid)) if cid is not None else None
            rid = (info or {}).get("region_id")
            rinfo = regions.get(str(rid)) if rid is not None else None
            return str((rinfo or {}).get("name") or "")

        route = l.get("route") or {}
        dist = route.get("distance")
        cargo = l.get("cargo") or {}
        payment = l.get("payment") or {}
        avg = l.get("average_rate") or {}

        price = payment.get("sum_with_nds") or 0
        vat_pct = None
        rates = payment.get("rates_with_vat") or []
        if rates and isinstance(rates[0], dict):
            price = rates[0].get("rate_with_vat") or price
            vat_pct = rates[0].get("vat_percent")
        if not price:
            price = None
        price_km = None
        if price and dist and float(dist) > 0:
            price_km = round(float(price) / float(dist), 2)

        return ExchangeCargo(
            cargo_id=str(l.get("load_id") or ""),
            load_number=str(l.get("load_number") or ""),
            from_city=city_name("loading"),
            from_region=region_name("loading"),
            to_city=city_name("unloading"),
            to_region=region_name("unloading"),
            weight_t=float(cargo["weight"]) if cargo.get("weight") else None,
            distance_km=float(dist) if dist else None,
            first_date=str((l.get("loading") or {}).get("first_date") or "")[:10],
            last_date=str((l.get("loading") or {}).get("last_date") or "")[:10],
            add_date=str(l.get("added_at") or "")[:10],
            price_rub=float(price) if price else None,
            price_rub_km=price_km,
            vat_percent=float(vat_pct) if vat_pct is not None else None,
            avg_km_min=float(avg["min_avg_price_per_km"]) if avg.get("min_avg_price_per_km") else None,
            avg_km_max=float(avg["max_avg_price_per_km"]) if avg.get("max_avg_price_per_km") else None,
            offers_count=int(l.get("offers_count") or 0),
        )

    # ------------------------------------------------------------------ сводка
    @staticmethod
    def summarize(res: ExchangeResult, top: int = 4) -> str:
        """Человекочитаемая сводка с ценами, когда они видны."""
        if not res.ok:
            return res.note or "поиск не выполнен"
        if res.total_items == 0:
            base = "активных грузов нет"
        else:
            pairs: dict[str, int] = {}
            for c in res.cargos:
                key = f"{c.from_city or c.from_region} → {c.to_city or c.to_region}"
                pairs[key] = pairs.get(key, 0) + 1
            ordered = sorted(pairs.items(), key=lambda kv: -kv[1])
            parts = [f"{k} ×{n}" if n > 1 else k for k, n in ordered[:top]]
            base = ", ".join(parts)
            if len(ordered) > top:
                base += f" (+{len(ordered) - top})"
            if res.total_items > len(res.cargos):
                base += f" — всего {res.total_items}"
            weights = sorted({c.weight_t for c in res.cargos if c.weight_t})
            if weights:
                base += (f", {weights[0]:g}т" +
                         (f"–{weights[-1]:g}т" if len(weights) > 1 else ""))
        priced = res.priced
        if priced:
            rates = sorted(c.price_rub_km for c in priced)
            avg = sum(rates) / len(rates)
            base += (f"; {len(priced)} с ценой: {' / '.join(f'{r:.1f}' for r in rates)}"
                     f" → ср. {avg:.1f} руб/км")
        if not res.authorized:
            base += (" (ATI-токен не распознан биржей — цены скрыты; проверьте срок "
                     "токена)" if res.token_present else
                     " (анонимно: цены скрыты — нужен ATI_SU_ACCESS_TOKEN)")
        return base