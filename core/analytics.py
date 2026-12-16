"""Ядро аналитики: сбор источников ставки, нормализация НДС, рекомендация.

Пайплайн по направлению «область–область» (фура 20т, тент, с НДС 22%):

1. Резолвинг точек через ATI гео-словарь (город + регион).
2. Источники ставки:
   - 1c_3m  — средняя фактическая из 1С за 3 месяца (выгрузки, БХИ/экспедирование);
   - 1c_cur — средняя фактическая из 1С за текущий месяц;
   - ati_region — ATI.SU «API Средних ставок», пара регионов (RegionId);
   - ati_city   — ATI.SU «API Средних ставок», пара крупных городов (CityId);
   - ati_loads  — активные грузы на площадках фирмы (доп. контекст/резерв).
   Платные источники деградируют в «лицензия не подключена», расчёт
   продолжается по доступным.
3. Если по паре регионов нет данных (или грузов мало) — пробуем соседние
   регионы (по расстоянию между центрами), как требует ТЗ.
4. Рекомендация: средневзвешенная доступных источников (веса настраиваются),
   сопоставление с установленной ставкой 1С с порогом допуска.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from .ati_client import AtiClient, AtiError, AtiLicenseRequired, AtiNoData
from .config import Settings
from .geo import GeoResolver, city_key, match_region, normalize
from .models import DirectionAnalytics, RateSource, Recommendation, ResolvedPoint
from .source_1c import aggregate_1c, shipment_matches
from .store import Store

SOURCE_WEIGHTS = ("weight_1c_3m", "weight_1c_cur", "weight_ati_region",
                  "weight_ati_city", "weight_ati_loads")


def today_in_tz(settings: Settings) -> date:
    try:
        return datetime.now(ZoneInfo(settings.timezone)).date()
    except Exception:
        return datetime.now().date()


def normalize_vat(rate: float, vat_included: bool, vat_rate: float) -> float:
    """Приводит ставку к базе 'с НДС'."""
    if vat_included:
        return rate
    return rate * (1.0 + vat_rate)


# ---------------------------------------------------------------------- ATI
def _aggregate_average_prices(data: dict, vat_rate: float) -> dict:
    """Сводит точки Data в одну ставку: средневзвешенная по LoadsCount."""
    points = data.get("Data") or []
    total_loads = 0
    wsum = 0.0
    wden = 0
    for p in points:
        loads = int(p.get("LoadsCount") or 0)
        prices = p.get("Prices") or {}
        avg = prices.get("AveragePrice")
        if avg is None or loads <= 0:
            continue
        wsum += float(avg) * loads
        wden += loads
        total_loads += loads
    rub_per_km = (wsum / wden) if wden else None
    return {
        "rub_per_km": rub_per_km,
        "loads_count": total_loads,
        "distance_km": data.get("Distance"),
        "with_nds": bool(data.get("WithNDS")),
        "points": len(points),
    }


def _fetch_avg_prices(client: AtiClient, settings: Settings,
                      from_loc: dict, to_loc: dict, today: date,
                      kind: str) -> Optional[dict]:
    """Один запрос average_prices со схлопыванием; None если нет лицензии/данных."""
    date_from = (today - timedelta(days=settings.ati_period_days)).isoformat()
    try:
        data = client.average_prices(
            from_loc=from_loc, to_loc=to_loc,
            car_type=settings.car_type, tonnage=settings.tonnage_t,
            with_nds=True, date_from=date_from, date_to=today.isoformat(),
            frequency="month",
        )
    except AtiLicenseRequired:
        raise
    except AtiNoData:
        return None
    agg = _aggregate_average_prices(data, settings.vat_rate)
    agg["kind"] = kind
    return agg


def fetch_ati_region_source(client: AtiClient, geo: GeoResolver,
                            settings: Settings, from_p: ResolvedPoint,
                            to_p: ResolvedPoint, today: date,
                            warnings: list) -> tuple[RateSource, Optional[float]]:
    """ATI область-область (+ подмена соседними регионами по ТЗ).

    Возвращает (источник, distance_km из ATI или None).
    """
    w = getattr(settings, "weight_ati_region")
    src = RateSource(key="ati_region", label="ATI.SU область-область",
                     rub_per_km=None, weight=w, available=False)
    if not from_p.region_id or not to_p.region_id:
        src.note = "не удалось определить регионы точек"
        return src, None

    distance = None
    try:
        agg = _fetch_avg_prices(
            client, settings,
            {"RegionId": from_p.region_id}, {"RegionId": to_p.region_id},
            today, "region")
    except AtiLicenseRequired:
        src.note = "лицензия «API Средних ставок» не подключена (опция 569 на billing.ati.su)"
        return src, None
    except AtiError as exc:
        src.note = f"ошибка ATI: {exc}"
        warnings.append(str(exc))
        return src, None

    if agg and agg["rub_per_km"] is not None:
        distance = agg.get("distance_km")
        total_loads = agg["loads_count"]
        used_from, used_to = from_p, to_p
        if total_loads < settings.min_ati_loads:
            # ТЗ: "Если данных недостаточно, взять для анализа соседние регионы"
            replaced = _try_neighbors(client, geo, settings, from_p, to_p,
                                      today, warnings, total_loads)
            if replaced:
                (used_from, used_to), agg = replaced
        rate = agg["rub_per_km"]
        if not agg.get("with_nds", True):
            rate = normalize_vat(rate, False, settings.vat_rate)
        src.rub_per_km = round(rate, 2)
        src.available = True
        src.sample = f"{agg['loads_count']} грузов за период"
        notes = []
        if used_from is not from_p or used_to is not to_p:
            notes.append(f"взят сосед: {used_from.label()} – {used_to.label()} "
                         f"вместо {from_p.label()} – {to_p.label()} (мало данных)")
        if agg.get("distance_km"):
            notes.append(f"расстояние {agg['distance_km']} км (ATI)")
        src.note = "; ".join(notes)
        return src, distance

    src.note = "нет данных по паре регионов даже с соседями"
    return src, None


def _try_neighbors(client, geo, settings, from_p, to_p, today, warnings,
                   base_loads) -> Optional[tuple]:
    """Пробует замены регионов на соседние (ближайшие по центрам).

    Возвращает ((from_point, to_point), agg) при успехе, иначе None.
    """
    for side in ("to", "from"):
        anchor = to_p if side == "to" else from_p
        if not anchor.region_name:
            continue
        try:
            neighbors = geo.neighboring_regions(anchor.region_name, limit=6)
        except AtiError:
            continue
        for nb in neighbors:
            loc_from = {"RegionId": nb["region_id"]} if side == "to" else {"RegionId": from_p.region_id}
            loc_to = {"RegionId": to_p.region_id} if side == "to" else {"RegionId": nb["region_id"]}
            nb_point = ResolvedPoint(query=nb["region_name"], region_id=nb["region_id"],
                                     region_name=nb["region_name"], city_id=nb.get("city_id"),
                                     city_name=nb.get("city_name"), lat=nb.get("lat"), lon=nb.get("lon"))
            try:
                agg = _fetch_avg_prices(client, settings, loc_from, loc_to, today, "region")
            except (AtiLicenseRequired, AtiNoData, AtiError):
                continue
            if agg and agg["rub_per_km"] is not None and agg["loads_count"] >= settings.min_ati_loads:
                warnings.append(
                    f"по направлению {from_p.label()} – {to_p.label()} данных мало "
                    f"({base_loads} груз.); для анализа взят сосед: "
                    f"{nb_point.label()} ({nb['distance_km']} км от центра)")
                new_from = nb_point if side == "from" else from_p
                new_to = nb_point if side == "to" else to_p
                return (new_from, new_to), agg
    return None


def fetch_ati_city_source(client: AtiClient, settings: Settings,
                          from_p: ResolvedPoint, to_p: ResolvedPoint,
                          today: date) -> tuple[RateSource, Optional[float]]:
    """ATI город-город (крупные города; если заданы области — центры областей)."""
    w = getattr(settings, "weight_ati_city")
    src = RateSource(key="ati_city", label="ATI.SU город-город (крупные города)",
                     rub_per_km=None, weight=w, available=False)
    if not from_p.city_id or not to_p.city_id:
        src.note = "не удалось определить города"
        return src, None
    try:
        agg = _fetch_avg_prices(
            client, settings,
            {"CityId": from_p.city_id}, {"CityId": to_p.city_id},
            today, "city")
    except AtiLicenseRequired:
        src.note = "лицензия «API Средних ставок» не подключена"
        return src, None
    except AtiNoData:
        src.note = f"нет данных по городам {from_p.city_name} – {to_p.city_name}"
        return src, None
    except AtiError as exc:
        src.note = f"ошибка ATI: {exc}"
        return src, None
    if agg and agg["rub_per_km"] is not None:
        rate = agg["rub_per_km"]
        if not agg.get("with_nds", True):
            rate = normalize_vat(rate, False, settings.vat_rate)
        src.rub_per_km = round(rate, 2)
        src.available = True
        src.sample = f"{agg['loads_count']} грузов за период"
        if agg.get("distance_km"):
            src.note = f"расстояние {agg['distance_km']} км (ATI)"
        return src, agg.get("distance_km")
    src.note = "пустой ответ по городам"
    return src, None


def fetch_ati_loads_source(client: AtiClient, settings: Settings,
                           from_p: ResolvedPoint, to_p: ResolvedPoint,
                           distance_km: Optional[float]) -> RateSource:
    """Резервный источник: активные грузы на закрытых площадках фирмы.

    Считает грузы по точному маршруту (города/региона) и, если встречаются
    цены, среднюю ставку руб/км.
    """
    w = getattr(settings, "weight_ati_loads")
    src = RateSource(key="ati_loads", label="ATI.SU активные грузы (площадки фирмы)",
                     rub_per_km=None, weight=w, available=False)
    try:
        cargos = client.loads_by_boards_all(limit=500)
    except AtiError as exc:
        src.note = f"не удалось получить грузы: {exc}"
        return src

    matched = []
    for c in cargos:
        route = c.get("route") or {}
        lo = (route.get("loading") or {})
        un = (route.get("unloading") or {})
        ok = False
        if from_p.city_id and to_p.city_id:
            ok = lo.get("city_id") == from_p.city_id and un.get("city_id") == to_p.city_id
        if not ok and from_p.region_id and to_p.region_id:
            ok = lo.get("region_id") == from_p.region_id and un.get("region_id") == to_p.region_id
        if ok:
            matched.append(c)

    src.sample = f"{len(matched)} из {len(cargos)} грузов на площадках"
    rates = []
    for c in matched:
        price = _extract_cargo_price(c)
        if price and distance_km:
            rates.append(price / distance_km)
    if rates:
        avg = sum(rates) / len(rates)
        src.rub_per_km = round(avg, 2)
        src.available = True
        src.sample += f", {len(rates)} с ценой"
    else:
        src.note = ("цены в грузах не указаны (rate-request)" if matched else
                    "по направлению грузов нет; биржа ATI.SU в API закрытых "
                    "площадок не входит — только грузы ваших площадок")
    return src


def _extract_cargo_price(cargo: dict) -> Optional[float]:
    """Достаёт цену из груза модели вебхука, если она задана (не rate-request)."""
    payment = cargo.get("payment") or {}
    for key in ("price", "amount", "cost", "rate"):
        v = payment.get(key)
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
        if isinstance(v, dict):
            for sub in ("amount", "value", "price"):
                sv = v.get(sub)
                if isinstance(sv, (int, float)) and sv > 0:
                    return float(sv)
    return None


# ---------------------------------------------------------------------- 1С
def build_1c_sources(store: Store, geo: GeoResolver, settings: Settings,
                     from_p: ResolvedPoint, to_p: ResolvedPoint,
                     today: date, warnings: list) -> tuple[dict[str, RateSource], Optional[float]]:
    """Считает 1c_3m и 1c_cur по выгрузкам в хранилище.

    Возвращает (источники, средняя фактическая дистанция по направлению, км)
    — дистанция считается по строкам выгрузки, где она есть или оценена.
    """
    out: dict[str, RateSource] = {}
    shipments = _resolved_shipments(store, geo, settings, warnings)

    def _stats(key: str, label: str, weight: float, stats: dict, period_note: str):
        src = RateSource(key=key, label=label, rub_per_km=None, weight=weight, available=False)
        rate = stats.get("rub_per_km_weighted")
        if rate is not None and stats.get("shipments", 0) > 0:
            src.rub_per_km = round(rate, 2)
            src.available = True
            src.sample = f"{stats['shipments']} отправок"
            notes = [period_note]
            if stats.get("km_estimated_rows"):
                notes.append(f"у {stats['km_estimated_rows']} строк расстояние оценено")
            src.note = "; ".join(notes)
            if stats["shipments"] < settings.min_1c_shipments:
                src.note += f"; мало данных (меньше {settings.min_1c_shipments})"
        else:
            src.note = "нет отгрузок по направлению в выгрузках 1С"
        out[key] = src

    # фильтруем отгрузки именно по этому направлению (регионы)
    matched = [s for s in shipments
               if shipment_matches(s, from_p.region_id, to_p.region_id)]
    if not matched:
        empty = {"shipments": 0, "rub_per_km_weighted": None,
                 "km_estimated_rows": 0, "period": "—"}
        _stats("1c_3m", "Ср. факт из 1С за 3 мес.", settings.weight_1c_3m, empty, "")
        _stats("1c_cur", "Ср. факт из 1С за текущ. мес.", settings.weight_1c_cur, empty, "")
        return out, None

    agg = aggregate_1c(matched, today, settings.vat_rate)
    _stats("1c_3m", "Ср. факт из 1С за 3 мес.", settings.weight_1c_3m,
           agg["three_months"], f"период {agg['three_months']['period']}")
    _stats("1c_cur", "Ср. факт из 1С за текущ. мес.", settings.weight_1c_cur,
           agg["current_month"], f"период {agg['current_month']['period']}")

    dists = [s.distance_km for s in matched if s.distance_km]
    avg_distance = round(sum(dists) / len(dists), 1) if dists else None
    return out, avg_distance


def _region_id_by_name(geo: GeoResolver, region_name: Optional[str]) -> Optional[int]:
    """region_id по названию региона из файла (офлайн match_region + кэш центров)."""
    if not region_name:
        return None
    canon = match_region(region_name)
    if not canon:
        return None
    try:
        center = geo.region_center_point(canon)
    except Exception:
        return None
    return center.region_id if center else None


def _resolved_shipments(store: Store, geo: GeoResolver, settings: Settings,
                        warnings: list) -> list:
    """Отгрузки из хранилища с разрешёнными городами/регионами (кэш в гео)."""
    from .models import Shipment
    raw = store.all_shipments()
    out = []
    unresolved = 0
    for r in raw:
        try:
            s = Shipment(**{k: v for k, v in r.items() if not k.startswith("_")})
        except TypeError:
            continue
        vat = r.get("_vat_included", True)
        s.vat_included = bool(vat)
        if s.from_region_id is None:
            rid = _region_id_by_name(geo, getattr(s, "from_region_name", None))
            if rid:
                s.from_region_id = rid
        if s.from_region_id is None:
            p = geo.resolve(s.from_text)
            s.from_city_id, s.from_region_id = p.city_id, p.region_id
            s.from_lat, s.from_lon = p.lat, p.lon
        if s.to_region_id is None:
            rid = _region_id_by_name(geo, getattr(s, "to_region_name", None))
            if rid:
                s.to_region_id = rid
        if s.to_region_id is None:
            p = geo.resolve(s.to_text)
            s.to_city_id, s.to_region_id = p.city_id, p.region_id
            s.to_lat, s.to_lon = p.lat, p.lon
        if s.distance_km is None and s.from_lat and s.to_lat:
            d = geo.distance_km(
                ResolvedPoint("", s.from_city_id, None, None, None, s.from_lat, s.from_lon),
                ResolvedPoint("", s.to_city_id, None, None, None, s.to_lat, s.to_lon))
            if d:
                s.distance_km = d
                s.distance_estimated = True
        if s.from_region_id is None or s.to_region_id is None:
            unresolved += 1
            continue
        out.append(s)
    if unresolved:
        warnings.append(f"{unresolved} строк выгрузки не удалось привязать к регионам ATI")
    return out


# ---------------------------------------------------------------------- рекомендация
def round_rate(value: float, round_to: int) -> float:
    if round_to and round_to > 1:
        return round(round(value / round_to) * round_to, 2)
    return float(round(value))


def compute_recommendation(sources: dict[str, RateSource],
                           set_rate: Optional[float],
                           settings: Settings,
                           arm_route: Optional[dict] = None) -> Recommendation:
    """Средневзвешенная доступных источников + сравнение с установленной ставкой.

    Если рыночных и фактических источников нет, но есть маршрут в АРМ —
    recommendation берётся из эталонных данных 1С (новый эталон / «Для расчета»).
    """
    available = [(k, s) for k, s in sources.items()
                 if s.available and s.rub_per_km and s.weight > 0]
    if not available:
        # fallback: эталонные данные АРМ
        if arm_route:
            km = arm_route.get("km_total")
            new_rub = arm_route.get("new_etalon_rub")
            calc_vat = arm_route.get("calc_vat")
            if new_rub and km:
                value = round_rate(float(new_rub) / float(km), settings.round_to)
                etalon = calc_vat
                if etalon and abs(value - float(etalon)) / float(etalon) <= settings.recommend_threshold:
                    return Recommendation(
                        action="без изменений", value_rub_per_km=float(round_rate(etalon, settings.round_to)),
                        current_rub_per_km=set_rate, delta_pct=0.0, confidence="low",
                        reasons=[f"фактических и рыночных данных нет; новый эталон в АРМ "
                                 f"({value} руб/км) близок к текущему ({etalon}) — без изменений"],
                    )
                return Recommendation(
                    action="по АРМ", value_rub_per_km=value, current_rub_per_km=set_rate,
                    delta_pct=round((value - float(etalon)) / float(etalon) * 100, 1) if etalon else None,
                    confidence="low",
                    reasons=[f"фактических и рыночных данных нет; новый эталон из АРМ: "
                             f"{new_rub:.0f} руб / {km} км = {value} руб/км"],
                )
            if calc_vat:
                return Recommendation(
                    action="без изменений", value_rub_per_km=float(round_rate(calc_vat, settings.round_to)),
                    current_rub_per_km=set_rate, delta_pct=0.0, confidence="low",
                    reasons=["фактических и рыночных данных нет; держим действующий эталон АРМ "
                             f"({calc_vat} руб/км)"],
                )
        return Recommendation(
            action="нет данных", value_rub_per_km=None, current_rub_per_km=set_rate,
            confidence="low",
            reasons=["не удалось получить ни один источник ставки"],
        )

    wsum = sum(s.weight for _, s in available)
    target = sum(s.weight * s.rub_per_km for _, s in available) / wsum
    target = round_rate(target, settings.round_to)

    reasons = [
        f"{s.label}: {s.rub_per_km} руб/км ({_weight_label(s.weight)})"
        for _, s in available
    ]

    # доверенность
    has_1c = any((k.startswith("1c") or k == "report_fact")
                 and s.sample and _sample_n(s) >= settings.min_1c_shipments
                 for k, s in available)
    has_ati = any(k.startswith("ati_") and k != "ati_loads" for k, s in available)
    if has_1c and has_ati:
        confidence = "high"
        reasons.append("есть и факт 1С, и рыночные данные ATI — уверенность высокая")
    elif has_1c or has_ati:
        confidence = "medium"
        reasons.append("доступен только один класс источников — уверенность средняя")
    else:
        confidence = "low"
        reasons.append("мало данных — уверенность низкая")

    if set_rate and set_rate > 0:
        delta = (target - set_rate) / set_rate
        if abs(delta) <= settings.recommend_threshold:
            return Recommendation(
                action="без изменений", value_rub_per_km=float(round_rate(set_rate, settings.round_to)),
                current_rub_per_km=set_rate, delta_pct=round(delta * 100, 1),
                confidence=confidence,
                reasons=reasons + [f"отклонение {delta*100:+.1f}% в пределах порога "
                                   f"±{settings.recommend_threshold*100:.0f}%"],
            )
        action = "повысить" if delta > 0 else "понизить"
        return Recommendation(
            action=action, value_rub_per_km=target, current_rub_per_km=set_rate,
            delta_pct=round(delta * 100, 1), confidence=confidence,
            reasons=reasons + [f"отклонение {delta*100:+.1f}% от установленной ставки"],
        )
    return Recommendation(
        action="установить", value_rub_per_km=target, current_rub_per_km=None,
        confidence=confidence, reasons=reasons,
    )


def _sample_n(src: RateSource) -> int:
    if not src.sample:
        return 0
    import re
    m = re.search(r"(\d+)", src.sample)
    return int(m.group(1)) if m else 0


def _weight_label(w: float) -> str:
    """Человекочитаемая значимость источника (вместо сырого веса в ответе)."""
    if w >= 0.30:
        return "высокая значимость"
    if w >= 0.15:
        return "средняя значимость"
    return "низкая значимость"


# ---------------------------------------------------------------------- АРМ (1С)
def arm_route_for(store: Store, from_p: ResolvedPoint, to_p: ResolvedPoint) -> Optional[dict]:
    """Ищет маршрут в загруженном АРМ: сначала по городам, затем по регионам."""
    fk = city_key(from_p.city_name or from_p.query or "")
    tk = city_key(to_p.city_name or to_p.query or "")
    if fk and tk:
        r = store.arm_get(f"{fk}|{tk}")
        if r:
            return r
    # fallback: пара регионов (нормализованные имена). Within the region,
    # we take the route with the maximum number of trips — the most representative one,
    # not the first match in the file.
    qfr = match_region(from_p.query or "") or ""
    qtr = match_region(to_p.query or "") or ""
    nf = normalize(qfr or from_p.region_name or "")
    nt = normalize(qtr or to_p.region_name or "")
    if nf and nt:
        best = None
        best_trips = -1.0
        for r in store.arm_all(limit=20000):
            if (normalize(r.get("from_region") or "") == nf
                    and normalize(r.get("to_region") or "") == nt):
                trips = r.get("trips_7m") or 0
                if trips > best_trips:
                    best, best_trips = r, trips
        if best is not None:
            return best
    return None


def bulk_etalon_for(store: Store, from_p: ResolvedPoint, to_p: ResolvedPoint) -> Optional[dict]:
    """Действующий эталон из «Массовой заливки» (руб/км без НДС)."""
    fk = city_key(from_p.city_name or from_p.query or "")
    tk = city_key(to_p.city_name or to_p.query or "")
    if not (fk and tk):
        return None
    return store.bulk_get(f"{fk}|{tk}")


# ---------------------------------------------------------------------- города фирмы
def company_city_pair(store: Store, from_p: ResolvedPoint,
                      to_p: ResolvedPoint) -> Optional[dict]:
    """Фактическая городская пара фирмы для региональной пары направлений.

    Фирма возит не в краевые столицы: для «Ростовская область – Ульяновская
    область» реальный маршрут может быть «Ростов-на-Дону – Димитровград».
    Ищем по заказам 1С (самый свежий для пары регионов), затем по АРМ
    (маршрут с максимумом поездок). Возвращаем {"from_text", "to_text",
    "source"} или None.
    """
    from collections import Counter

    from .models import Shipment

    if not (from_p.region_id and to_p.region_id):
        return None

    # 1) заказы на пару регионов: самая частая городская пара,
    #    при равенстве — более свежая (фирма возит не в столицы)
    counts: Counter = Counter()
    latest: dict = {}
    try:
        for r in store.all_shipments():
            try:
                s = Shipment(**{k: v for k, v in r.items() if not k.startswith("_")})
            except TypeError:
                continue
            if (s.from_region_id == from_p.region_id
                    and s.to_region_id == to_p.region_id
                    and s.from_text and s.to_text):
                key = (s.from_text, s.to_text)
                counts[key] += 1
                if key not in latest or (s.date or "") > (latest[key] or ""):
                    latest[key] = s.date or ""
    except Exception:
        counts = Counter()
    if counts:
        best_key = max(counts, key=lambda k: (counts[k], latest.get(k) or ""))
        return {"from_text": best_key[0], "to_text": best_key[1],
                "source": f"ваша отгрузка: {counts[best_key]} зак. на эту пару регионов"}

    # 2) маршрут из АРМ по паре регионов (максимум поездок)
    try:
        nf = normalize(from_p.region_name or "")
        nt = normalize(to_p.region_name or "")
        best_arm, best_trips = None, -1.0
        if nf and nt:
            for r in store.arm_all(limit=20000):
                if (normalize(r.get("from_region") or "") == nf
                        and normalize(r.get("to_region") or "") == nt):
                    t = r.get("trips_7m") or 0
                    if t > best_trips:
                        best_arm, best_trips = r, t
        if best_arm and best_arm.get("from_city") and best_arm.get("to_city"):
            return {"from_text": best_arm["from_city"], "to_text": best_arm["to_city"],
                    "source": "маршрут из вашего АРМ"}
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------- ручной АТИ
def manual_ati_keys(from_p: ResolvedPoint, to_p: ResolvedPoint) -> list[str]:
    """Ключи поиска ручной ставки АТИ: по регионам, городам и названиям."""
    keys = []
    if from_p.region_id and to_p.region_id:
        keys.append(f"r:{from_p.region_id}|{to_p.region_id}")
    if from_p.city_id and to_p.city_id:
        keys.append(f"c:{from_p.city_id}|{to_p.city_id}")
    nf = normalize(from_p.region_name or from_p.city_name or from_p.query or "")
    nt = normalize(to_p.region_name or to_p.city_name or to_p.query or "")
    if nf and nt:
        keys.append(f"n:{nf}|{nt}")
    # вариант без слов типа населённого пункта и с дефисами в пробелы
    # (так ключи сохраняют ati_export и отчёты с городами «Ростов-на-Дону г»)
    cf = city_key(from_p.city_name or from_p.query or "")
    ct = city_key(to_p.city_name or to_p.query or "")
    if cf and ct:
        ck = f"n:{cf}|{ct}"
        if ck not in keys:
            keys.append(ck)
    # ключ по СЫРОМУ тексту запроса: «Ленинградская область – Московская область»
    # резолвится в столицы (Санкт-Петербург|Москва), и без этого ключа ручная
    # запись теряла региональную идентичность (баг 10.12.2026: два разных
    # направления /ati перезаписывали друг друга под одними городскими ключами)
    qf = normalize(from_p.query or "")
    qt = normalize(to_p.query or "")
    if qf and qt:
        qk = f"n:{qf}|{qt}"
        if qk not in keys:
            keys.append(qk)
    return keys


def manual_ati_save(store: Store, from_p: ResolvedPoint, to_p: ResolvedPoint,
                    region_rate: Optional[float] = None,
                    city_rate: Optional[float] = None,
                    comment: str = "", source: str = "manual") -> list[str]:
    """Сохраняет ручную ставку АТИ по всем ключам разрешённых точек."""
    payload = {
        "region_rate": region_rate,
        "city_rate": city_rate,
        "comment": comment[:300],
        "source": source,
        "from_text": from_p.label(),
        "to_text": to_p.label(),
        "saved_at": datetime.now().isoformat(timespec="seconds"),
    }
    saved = []
    for key in manual_ati_keys(from_p, to_p):
        store.manual_ati_set(key, payload)
        saved.append(key)
    return saved


def manual_ati_sources(store: Store, settings: Settings,
                       sources: dict[str, RateSource],
                       from_p: ResolvedPoint, to_p: ResolvedPoint,
                       warnings: list) -> None:
    """Подставляет ручные ставки АТИ в слоты ati_region/ati_city,
    если лицензированные источники недоступны.

    Поиск — через store.manual_ati_lookup: ручные/файловые записи всегда
    приоритетнее автоматически вытащенных из комментариев отчётов.
    """
    ttl = settings.manual_ati_ttl_days * 86400
    keys = manual_ati_keys(from_p, to_p)
    found = store.manual_ati_lookup(keys)
    if not found:
        return
    payload, ts = found
    age_days = int((time.time() - ts) / 86400)
    for slot, label in (("ati_region", "ATI.SU область-область"),
                        ("ati_city", "ATI.SU город-город (крупные города)")):
        src = sources.get(slot)
        if src and src.available:
            continue  # лицензия есть — ручная не нужна
        rate = payload.get("city_rate") if slot == "ati_city" else payload.get("region_rate")
        if rate is None:
            rate = payload.get("region_rate") if slot == "ati_city" else None
        if rate is None:
            continue
        weight = src.weight if src else (
            settings.weight_ati_region if slot == "ati_region" else settings.weight_ati_city)
        note_parts = []
        if payload.get("source", "").startswith("report"):
            note_parts.append(f"из комментария отчёта ({payload['source']})")
        elif payload.get("comment"):
            note_parts.append(payload["comment"][:100])
        if age_days > settings.manual_ati_ttl_days:
            note_parts.append(f"устарело: {age_days} дн. назад")
        elif payload.get("saved_at"):
            note_parts.append(f"внесено {payload['saved_at'][:10]}")
        sources[slot] = RateSource(
            key=slot,
            label=f"{label} (внесено аналитиком)",
            rub_per_km=float(rate),
            weight=weight,
            sample="ручной ввод",
            note="; ".join(note_parts),
            available=True,
        )


# ---------------------------------------------------------------------- недельный отчёт
def build_report_sources(store: Store, settings: Settings,
                         from_p: ResolvedPoint, to_p: ResolvedPoint,
                         warnings: list) -> tuple[dict[str, RateSource], Optional[float], Optional[dict]]:
    """Ищет направление в последнем недельном отчёте аналитика.

    Возвращает (источник report_fact, эталон из отчёта, найденная строка отчёта).
    """
    latest = store.report_latest()
    if not latest:
        return {}, None, None

    meta = latest.get("meta") or {}
    routes = latest.get("routes") or []
    age_days = int((time.time() - latest.get("uploaded_at", 0)) / 86400)
    if age_days > settings.report_stale_days:
        warnings.append(f"недельный отчёт загружен {age_days} дн. назад — данные могут быть неактуальны")

    # матчинг: сначала регионы, затем города
    q_f_region = match_region(from_p.query or "") or ""
    q_t_region = match_region(to_p.query or "") or ""
    f_reg = normalize(from_p.region_name or q_f_region or from_p.query or "")
    t_reg = normalize(to_p.region_name or q_t_region or to_p.query or "")
    f_city = normalize(from_p.city_name or "")
    t_city = normalize(to_p.city_name or "")

    generic = {"республика", "область", "край", "округ", "автономный", "обл"}

    def _text_match(q_norm: str, name_norm: str) -> bool:
        if not q_norm or not name_norm:
            return False
        if q_norm == name_norm or q_norm in name_norm or name_norm in q_norm:
            return True
        # по значимым словам без родовых слов: "мурыгино" vs "мурыгино пгт";
        # при этом "республика марий эл" ≠ "республика татарстан"
        q_words = {w for w in q_norm.split() if len(w) > 3 and w not in generic}
        n_words = {w for w in name_norm.split() if len(w) > 3 and w not in generic}
        return bool(q_words and n_words and (q_words & n_words))

    region_matches, city_matches = [], []
    for r in routes:
        r_fr = normalize(r.get("from_region") or "")
        r_tr = normalize(r.get("to_region") or "")
        r_fc = normalize(r.get("from_city") or "")
        r_tc = normalize(r.get("to_city") or "")
        from_ok = (_text_match(f_reg, r_fr) or (q_f_region and normalize(q_f_region) == r_fr)
                   or _text_match(normalize(from_p.query or ""), r_fc))
        to_ok = (_text_match(t_reg, r_tr) or (q_t_region and normalize(q_t_region) == r_tr)
                 or _text_match(normalize(to_p.query or ""), r_tc))
        if from_ok and to_ok:
            region_matches.append(r)
            if _text_match(f_city, r_fc) and _text_match(t_city, r_tc):
                city_matches.append(r)

    selected = city_matches or region_matches
    if not selected:
        return {}, None, None

    # агрегация найденных строк (обычно одна)
    rates = [(r["actual_rate"], r.get("trips") or 1)
             for r in selected if r.get("actual_rate") is not None]
    etalon_candidates = [(r.get("etalon_rate") or 0, r.get("trips") or 0, r)
                         for r in selected if r.get("etalon_rate") is not None]
    # key явно по (ставке, поездкам): без него max() при равенстве сравнивает
    # словари маршрутов и падает с TypeError (кейс Ленинградская→Московская,
    # где несколько маршрутов с одинаковыми эталоном и поездками)
    etalon = (max(etalon_candidates, key=lambda x: (x[0], x[1]))[2].get("etalon_rate")
              if etalon_candidates else None)

    sources: dict[str, RateSource] = {}
    if rates:
        num = sum(rt * w for rt, w in rates)
        den = sum(w for _, w in rates)
        rate = round(num / den, 2) if den else None
        trips = sum(r.get("trips") or 0 for r in selected)
        sources["report_fact"] = RateSource(
            key="report_fact",
            label="Факт из недельного отчёта",
            rub_per_km=rate,
            weight=settings.weight_1c_cur,
            sample=f"{trips} поезд.",
            note=f"период отчёта: {meta.get('period', '—')}",
            available=rate is not None,
        )
    best = max(selected, key=lambda r: (r.get("trips") or 0))
    return sources, etalon, best


# ---------------------------------------------------------------------- оркестратор
def run_analytics(client: AtiClient, geo: GeoResolver, store: Store,
                  settings: Settings, from_text: str, to_text: str,
                  set_rate: Optional[float] = None,
                  today: Optional[date] = None,
                  progress=None) -> DirectionAnalytics:
    """Полный расчёт по направлению. Используется ботом и CLI.

    progress — необязательный callback stage(str): вызывается на каждом этапе
    расчёта (для прогресс-индикатора с обновляемыми статусами в Telegram/CLI).
    """
    today = today or today_in_tz(settings)
    warnings: list[str] = []

    def _stage(name: str) -> None:
        if progress:
            try:
                progress(name)
            except Exception:
                pass

    _stage("Определяю точки маршрута…")
    from_p = geo.resolve(from_text)
    to_p = geo.resolve(to_text)

    res = DirectionAnalytics(
        from_query=from_text, to_query=to_text,
        from_point=from_p, to_point=to_p,
        car_type=settings.car_type, tonnage_t=settings.tonnage_t,
        vat_rate=settings.vat_rate,
    )

    if from_p.ambiguous or to_p.ambiguous:
        warnings.append("направление неоднозначно — уточните город/регион (см. варианты)")
    if not from_p.ok or not to_p.ok:
        warnings.append("не удалось распознать одну из точек направления")
        res.warnings = warnings
        return res

    # Региональный запрос («Ростовская область – Ульяновская область»): города
    # берём из фактических маршрутов фирмы (заказы 1С → АРМ), а не только из
    # краевых столиц — фирма возит не во все областные центры.
    if match_region(from_p.query or "") and match_region(to_p.query or ""):
        pair = company_city_pair(store, from_p, to_p)
        if pair and pair.get("from_text") and pair.get("to_text"):
            try:
                fp = geo.resolve(pair["from_text"])
                tp = geo.resolve(pair["to_text"])
            except Exception:
                fp = tp = None
            if fp and tp and fp.ok and tp.ok and fp.city_id and tp.city_id:
                from_p.city_id, from_p.city_name = fp.city_id, fp.city_name
                from_p.lat, from_p.lon = fp.lat, fp.lon
                to_p.city_id, to_p.city_name = tp.city_id, tp.city_name
                to_p.lat, to_p.lon = tp.lat, tp.lon
                res.city_note = (
                    f"Города для «город-город»: {fp.city_name} → {tp.city_name} "
                    f"(по вашим данным: {pair['source']}; уточните город в запросе, "
                    f"если нужен другой)")

    # ATI источники
    _stage("ATI.SU: рыночные ставки по направлению…")
    ati_region_src, ati_distance = fetch_ati_region_source(
        client, geo, settings, from_p, to_p, today, warnings)
    ati_city_src, _ = fetch_ati_city_source(client, settings, from_p, to_p, today)
    res.sources[ati_region_src.key] = ati_region_src
    res.sources[ati_city_src.key] = ati_city_src

    # 1С источники (+ средняя фактическая дистанция по направлению)
    _stage("1С: считаю факт по реальным заказам…")
    c1, avg_1c_distance = build_1c_sources(store, geo, settings, from_p, to_p,
                                           today, warnings)
    res.sources.update(c1)

    # недельный отчёт аналитика: факт за период + эталон + расстояние
    _stage("Недельный отчёт: факт и эталоны…")
    rep_sources, report_etalon, report_route = build_report_sources(
        store, settings, from_p, to_p, warnings)
    res.sources.update(rep_sources)
    res.report_route = report_route

    # АРМ (рабочая выборка 1С): эталон, факт за 3 мес./месяц, расстояние.
    # Важно: колонки O/P АРМ — средние суммы ПОЕЗДКА в руб (без НДС),
    # поэтому руб/км = сумма × (1+НДС) / расстояние.
    _stage("АРМ 1С: эталон, расстояния…")
    arm = arm_route_for(store, from_p, to_p)
    res.arm_route = arm
    if arm:
        vat = settings.vat_rate
        arm_km = float(arm["km_total"]) if arm.get("km_total") else None
        arm_facts = (
            ("1c_3m", "fact_3m_exvat", "Ср. факт из 1С за 3 мес.", settings.weight_1c_3m,
             "факт за 3 мес. из АРМ (руб/поездку без НДС → руб/км с НДС)"),
            ("1c_cur", "fact_1m_exvat", "Ср. факт из 1С за текущ. мес.", settings.weight_1c_cur,
             "факт за месяц из АРМ (руб/поездку без НДС → руб/км с НДС)"),
        )
        for slot, field, label, weight, note in arm_facts:
            src = res.sources.get(slot)
            val = arm.get(field)
            if val and arm_km and (not src or not src.available):
                rate = float(val) * (1 + vat) / arm_km
                res.sources[slot] = RateSource(
                    key=slot, label=label,
                    rub_per_km=round(rate, 2),
                    weight=weight, sample="из АРМ", note=note, available=True,
                )

    # расстояние: ATI > пробеги 1С > АРМ > отчёт > оценка
    report_distance = report_route.get("distance_km") if report_route else None
    arm_distance = arm.get("km_total") if arm else None
    if ati_distance:
        distance, distance_source = ati_distance, "ATI.SU"
    elif avg_1c_distance:
        distance, distance_source = avg_1c_distance, "среднее из выгрузки 1С"
    elif arm_distance:
        distance, distance_source = float(arm_distance), "АРМ (расстояние ВСЕГО)"
    elif report_distance:
        distance, distance_source = float(report_distance), "недельный отчёт аналитика"
    else:
        distance = geo.distance_km(from_p, to_p)
        distance_source = "оценка (гео-координаты × дорожный коэффициент)"
        if distance:
            warnings.append(f"расстояние оценено: ~{distance} км ({distance_source})")
    res.distance_km = distance
    res.distance_source = distance_source

    # активные грузы (резервный источник) — когда уже известно расстояние
    _stage("ATI: активные грузы на площадках…")
    loads_src = fetch_ati_loads_source(client, settings, from_p, to_p, distance)
    res.sources[loads_src.key] = loads_src

    # биржа грузов ATI.SU (loads.ati.su) — публичный поиск, без платного API.
    # Анонимно видны количество/маршруты/даты (цены скрыты); кэш 30 мин.
    if settings.exchange_enabled:
        _stage("Биржа ATI.SU: активные грузы…")
        try:
            from .ati_exchange import AtiExchangeClient
            ex_client = AtiExchangeClient(store, settings)
            try:
                ex_res = ex_client.search(
                    from_p.region_name or "", to_p.region_name or "",
                    truck_type=settings.exchange_truck_type or None)
            finally:
                ex_client.close()
            summary = AtiExchangeClient.summarize(ex_res)
            res.exchange = {
                "ok": ex_res.ok, "total": ex_res.total_items,
                "authorized": ex_res.authorized,
                "priced": len(ex_res.priced),
                "note": summary, "raw_note": ex_res.note,
                "cargos": [c.__dict__ for c in ex_res.cargos[:20]],
            }
            if ex_res.ok:
                priced = ex_res.priced
                if priced and settings.exchange_price_weight > 0:
                    avg = sum(c.price_rub_km for c in priced) / len(priced)
                    rates_s = " / ".join(
                        f"{c.price_rub_km:.1f}"
                        for c in sorted(priced, key=lambda x: x.price_rub_km or 0))
                    res.sources["ati_exchange"] = RateSource(
                        key="ati_exchange",
                        label="Биржа ATI.SU (актуальные предложения)",
                        rub_per_km=round(avg, 2),
                        weight=settings.exchange_price_weight,
                        sample=f"{len(priced)} из {ex_res.total_items} с ценой",
                        note=f"ставки грузов с биржи: {rates_s} руб/км (с НДС)",
                        available=True,
                    )
                else:
                    res.sources["ati_exchange"] = RateSource(
                        key="ati_exchange",
                        label="Биржа ATI.SU (актуальные предложения)",
                        rub_per_km=None, weight=0.0,
                        sample=f"{ex_res.total_items} предл.",
                        note=summary, available=True,
                    )
            elif ex_res.note:
                warnings.append(f"биржа: {ex_res.note}")
        except Exception as exc:
            warnings.append(f"биржа: ошибка ({type(exc).__name__}: {exc})")

    # установленная ставка: явный ввод > эталон отчёта > АРМ «Для расчета» > заливка
    if set_rate is None and report_etalon:
        set_rate = report_etalon
        warnings.append(f"установленная ставка взята из эталона отчёта: {report_etalon} руб/км")
    if set_rate is None and arm and arm.get("calc_vat"):
        set_rate = round(float(arm["calc_vat"]), 2)
        warnings.append(f"установленная ставка взята из АРМ («Для расчета», с НДС): {set_rate} руб/км")
    if set_rate is None:
        bulk = bulk_etalon_for(store, from_p, to_p)
        if bulk and bulk.get("etalon_rub_km_exvat"):
            set_rate = round(float(bulk["etalon_rub_km_exvat"]) * (1 + settings.vat_rate), 2)
            warnings.append(
                f"установленная ставка взята из заливки эталонов (без НДС → с НДС): {set_rate} руб/км")
    res.set_rate = set_rate

    # ручные ставки АТИ (когда лицензия «API Средних ставок» не подключена)
    manual_ati_sources(store, settings, res.sources, from_p, to_p, warnings)

    # рыночный контекст real-time: общий индекс ATI.SU (бесплатно, кэш 1 час)
    _stage("Рыночный индекс ATI.SU…")
    try:
        res.market_index = client.general_index("all")
    except Exception:
        res.market_index = None

    # свежесть данных 1С
    _freshness_warnings(store, settings, warnings)

    # рекомендация
    _stage("Считаю рекомендацию…")
    res.recommendation = compute_recommendation(res.sources, set_rate, settings,
                                                arm_route=res.arm_route)

    # поправка к рекомендации на динамику рынка (индекс ATI за месяц).
    # Dynamic["month"] может быть числом или {"Delta": x} — приводим к числу.
    if res.recommendation and res.market_index:
        dyn = res.market_index.get("Dynamic") or {}
        m_entry = dyn.get("month")
        if isinstance(m_entry, dict):
            m_entry = m_entry.get("Delta")
        m_delta = m_entry
        if isinstance(m_delta, (int, float)) and abs(m_delta) >= settings.market_caution_pct:
            act = res.recommendation.action
            if act == "понизить" and m_delta > 0:
                res.recommendation.reasons.append(
                    f"⚠ индекс ATI растёт: {m_delta:+.1f}% за месяц — снижение ставки "
                    f"сейчас рискованно (недоценка относительно рынка)")
            elif act == "повысить" and m_delta < 0:
                res.recommendation.reasons.append(
                    f"⚠ индекс ATI снижается: {m_delta:+.1f}% за месяц — повышение "
                    f"ставки может превысить рынок")

    # калибровка на решениях аналитика (накопительные недельные отчёты).
    # collect_examples парсит все отчёты из SQLite — при множестве отчётов
    # стоит закэшировать; пока отчёты недельные и их мало.
    if settings.calibration_enabled:
        try:
            from .calibration import (apply_calibration, collect_examples,
                                      decision_stats, suggest_rules)
            _stage("Калибровка на ваших решениях…")
            examples = collect_examples(store)
            if examples:
                stats = decision_stats(examples)
                rules = suggest_rules(stats, settings)
                res.recommendation = apply_calibration(
                    res.recommendation, res.sources, res.set_rate, rules, stats)
                res.calibration = {
                    "rules": rules,
                    "n_examples": len(examples),
                    "n_reports": len({e.report_id for e in examples}),
                }
        except Exception as exc:
            warnings.append(f"калибровка: ошибка ({exc})")
    res.warnings = warnings
    return res


def _freshness_warnings(store: Store, settings: Settings, warnings: list) -> None:
    """Предупреждения о протухших данных 1С (заказы, АРМ, заливка эталонов)."""
    try:
        ds_map = store.dataset_uploaded_at_map()
        if ds_map:
            age = (time.time() - max(ds_map.values())) / 86400
            if age > settings.orders_stale_days:
                warnings.append(
                    f"последним заказам 1С уже {age:.0f} дн. — пришлите свежую выгрузку")
        arm_ts = store.table_last_ts("arm_routes")
        if arm_ts:
            age = (time.time() - arm_ts) / 86400
            if age > settings.arm_stale_days:
                warnings.append(f"АРМ устарел: {age:.0f} дн. — эталоны и факт могли измениться")
        bulk_ts = store.table_last_ts("bulk_etalons")
        if bulk_ts:
            age = (time.time() - bulk_ts) / 86400
            if age > settings.arm_stale_days:
                warnings.append(f"заливке эталонов уже {age:.0f} дн. — проверьте свежий файл")
    except Exception:
        pass