"""Гео-резолвинг: текст -> город/регион ATI.SU, расстояния, соседние регионы.

Использует бесплатный ATI autocomplete (город + регион + координаты)
с кэшем в SQLite.
"""

from __future__ import annotations

import math
import re
from typing import Optional

from .ati_client import AtiClient
from .config import Settings
from .geo_data import BELARUS_REGIONS, REGION_ALIASES, REGION_CAPITALS
from .models import ResolvedPoint
from .store import Store


def _country_for_region(region_name: Optional[str]) -> int:
    """country_id в гео-словаре ATI: 1 — Россия, 2 — Беларусь."""
    return 2 if region_name in BELARUS_REGIONS else 1

_REGION_MARKERS = {"обл", "область", "области", "край", "края", "крае",
                   "респ", "республика", "республики", "республике",
                   "округ", "округа", "округе"}
_CITY_TYPE_CITY = 6  # city_type_id "Город" в справочнике ATI.SU


def normalize(text: str) -> str:
    s = text.lower().replace("ё", "е").replace("—", "-").replace("–", "-")
    s = re.sub(r"[\"'«»,.;:()!?]", " ", s)
    return " ".join(s.split())


# Слова типа населённого пункта и рода в названиях из 1С («Пермь г», «Купанское с», «Мурыгино пгт»)
_SETTLEMENT_WORDS = {
    "г", "гор", "город", "д", "дер", "деревня", "п", "пос", "поселок",
    "пгт", "рп", "рабочий", "с", "село", "ст", "ца", "станица",
    "аг", "починок", "х", "хутор", "обл", "область", "край", "респ",
    "республика", "округ", "автономный",
}


def city_key(name: str) -> str:
    """Ключ города для матчинга источников 1С и ATI: 'Пермь г' -> 'пермь'.

    Убирает слова типа населённого пункта, регистр и точки; дефисы
    схлопываются в пробелы, чтобы 'Ростов-на-Дону' и 'Ростов-на-Дону г' совпали.
    """
    s = normalize(name).replace(".", " ").replace("-", " ")
    toks = [t for t in s.split() if t and t not in _SETTLEMENT_WORDS]
    return " ".join(toks)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _region_signature(canon: str) -> str:
    """Отличительное слово региона: 'Кировская область' -> 'кировская'."""
    norm = normalize(canon)
    tokens = norm.split()
    for skip in ("республика", "область", "край", "округ", "автономный", "г"):
        if tokens and tokens[0] == skip:
            tokens = tokens[1:]
            break
    return tokens[0] if tokens else norm


# сигнатуры: каноническое имя -> отличительное токен
_SIGNATURES: dict[str, str] = {}
for _c in REGION_CAPITALS:
    _sig = _region_signature(_c)
    # коллизии (например 'алтайский' vs 'алтай') разрешаем более длинной сигнатурой
    if _sig not in _SIGNATURES or len(_sig) > len(_SIGNATURES[_sig]):
        _SIGNATURES[_sig] = _c


def match_region(text: str) -> Optional[str]:
    """Опознаёт субъект РФ в произвольном тексте.

    Понимает: 'Кировская область', 'Кировская обл', 'Кировская',
    'из Пермского края', 'Респ. Татарстан' и т.п. (склонения — по основе).
    Возвращает каноническое имя из REGION_CAPITALS или None.
    """
    norm = normalize(text)
    if not norm:
        return None
    # 1) точное совпадение алиаса
    if norm in REGION_ALIASES:
        return REGION_ALIASES[norm]
    # 2) вхождение полного алиаса (самый длинный)
    best_alias, best_canon = None, None
    for alias, canon in REGION_ALIASES.items():
        if len(alias) < 5:
            continue
        if alias in norm and (best_alias is None or len(alias) > len(best_alias)):
            best_alias, best_canon = alias, canon
    if best_canon:
        return best_canon

    tokens = set(norm.split())
    # 3) точное совпадение сигнатуры с токеном ('кировская', 'алтайский')
    exact = [(sig, canon) for sig, canon in _SIGNATURES.items() if sig in tokens]
    if exact:
        exact.sort(key=lambda x: -len(x[0]))
        return exact[0][1]

    # 4) склонённые формы: токен похож на сигнатуру общим префиксом (LCP).
    # Голая основа — слабое evidence: «красногорск» одинаково похож и на
    # «краснодарский», и на «красноярский» (LCP=6). Принимаем регион, только
    # если он единственный ближайший и совпадение уверенное (LCP>=7 или есть
    # маркер региона в тексте).
    has_marker = bool(tokens & _REGION_MARKERS)
    best_lcp = 0
    best_canons: set[str] = set()
    for sig, canon in _SIGNATURES.items():
        if len(sig) < 5:
            continue
        for t in tokens:
            if len(t) < 6:
                continue
            lcp = 0
            for a, b in zip(t, sig):
                if a != b:
                    break
                lcp += 1
            if lcp < 6:
                continue
            if lcp > best_lcp:
                best_lcp = lcp
                best_canons = {canon}
            elif lcp == best_lcp:
                best_canons.add(canon)
    if len(best_canons) == 1 and (best_lcp >= 7 or has_marker):
        return next(iter(best_canons))
    return None


def _score_suggestion(sug: dict, name: str, region_id: Optional[int]) -> int:
    """Оценка подходящего варианта из autocomplete; < -50 означает 'исключить'."""
    # ATI autocomplete игнорирует country_id из запроса: для префикса «РИМА»
    # отдаёт Словакию (Банскобистрицкий край), для «Нурек» — Таджикистан
    # (Хатлонская область). Чужие страны отсекаем по country в ОТВЕТЕ:
    # 1 — Россия, 3 — Беларусь (нумерация ответа свои: там 2 — Украина).
    # Без поля country вариант не проверяем.
    country = sug.get("country") or {}
    country_id = country.get("id")
    country_name = normalize(country.get("name") or "")
    if country_id is not None and country_id not in (1, 3) \
            and country_name not in ("россия", "беларусь"):
        return -100
    city = sug.get("city") or {}
    city_name = (city.get("name") or "").lower()
    target = normalize(name)
    score = 0
    if city_name == target:
        score += 10
    elif city_name.startswith(target):
        score += 4
    ct = (city.get("city_type") or {}).get("city_type_id")
    if ct == _CITY_TYPE_CITY:
        score += 5
    addr = (sug.get("address") or "").lower()
    if addr == f"{target}, россия":
        score += 3
    if region_id is not None:
        reg = sug.get("region") or {}
        if reg.get("id") == region_id:
            score += 8
        else:
            score -= 100
    return score


class GeoResolver:
    def __init__(self, client: AtiClient, settings: Settings, store: Store):
        self.client = client
        self.s = settings
        self.store = store
        self._road_cache = None

    # ------------------------------------------------------------------ точки
    def resolve(self, text: str) -> ResolvedPoint:
        """Разрешает текст точки маршрута в город+регион ATI.

        Поддерживает: 'Киров', 'Кировская область', 'Кировская обл',
        'Мурыгино, Кировская обл.', 'пос. Купанское, Ярославская область'.
        """
        text = (text or "").strip()
        point = ResolvedPoint(query=text)
        if not text:
            return point

        # разбор "город, регион" / "индекс, город, улица..."
        city_part, region_part = text, None
        if "," in text:
            parts = [p.strip() for p in text.split(",") if p.strip()]
            region_idx = None
            for i, p in enumerate(parts):
                if match_region(p):
                    region_idx = i
                    break
            if region_idx is not None:
                region_part = parts[region_idx]
                rest = [p for i, p in enumerate(parts) if i != region_idx]
                city_part = _pick_city_candidate(rest) or parts[0]
            else:
                city_part = _pick_city_candidate(parts) or parts[0]

        region_name: Optional[str] = None
        capital: Optional[str] = None
        # явно указанный регион («город, область») надёжнее догадки по городу
        canon = match_region(region_part) if region_part else None
        if not canon:
            canon = match_region(city_part if region_part else text)
        if canon:
            region_name = canon
        if region_name:
            capital = REGION_CAPITALS.get(region_name)

        # 1) регион распознан: берём его центр (крупный город) как опору
        if region_name and capital:
            country_id = _country_for_region(region_name)
            center = self._resolve_center(capital, region_name=region_name)
            if center:
                point.region_id = center.region_id
                point.region_name = center.region_name
                # если указан отдельный город (не столица) — ищем его внутри региона
                city_is_center = (
                    not city_part
                    or match_region(city_part) == region_name
                    or normalize(city_part) in (normalize(capital), normalize(region_name))
                    or normalize(center.city_name or "") == normalize(city_part)
                )
                if not city_is_center:
                    city_point = self._resolve_city(city_part, region_id=center.region_id,
                                                    country_id=country_id)
                    if city_point and city_point.ok:
                        city_point.region_id = center.region_id
                        city_point.region_name = center.region_name
                        city_point.query = text
                        return city_point
                point.city_id = center.city_id
                point.city_name = center.city_name
                point.lat, point.lon = center.lat, center.lon
                point.is_regional_center = True
                point.ambiguous = center.ambiguous
                point.candidates = center.candidates
                return point

        # 2) только город
        if not match_region(city_part):
            city_point = self._resolve_city(city_part, region_id=None)
            if city_point and city_point.ok:
                city_point.query = text
                return city_point

        # 3) не распознали — возвращаем варианты из autocomplete как подсказку
        point.query = text
        first = re.split(r"[,]", text)[0].strip()
        try:
            sug = self.client.autocomplete(first)[:5]
        except Exception:
            sug = []
        point.candidates = [
            {
                "city_id": (s.get("city") or {}).get("id"),
                "name": (s.get("city") or {}).get("name"),
                "address": s.get("address"),
                "region": (s.get("region") or {}).get("name"),
            }
            for s in sug
        ]
        return point

    def _resolve_center(self, capital: str, region_name: Optional[str]) -> Optional[ResolvedPoint]:
        country_id = _country_for_region(region_name)
        key = f"center:{country_id}:{normalize(capital)}"
        cached = self.store.cache_get("geo_cache", key, self.s.cache_geo_ttl)
        if cached is not None:
            return ResolvedPoint(query=capital, **cached)
        sug = self.client.autocomplete(capital, country_id=country_id)
        best = self._pick_best(sug, capital)
        if best is None:
            return None
        point = self._to_point(best, capital)
        self.store.cache_set("geo_cache", key, {
            "city_id": point.city_id, "city_name": point.city_name,
            "region_id": point.region_id, "region_name": point.region_name,
            "lat": point.lat, "lon": point.lon,
            "is_regional_center": True, "ambiguous": point.ambiguous,
            "candidates": point.candidates,
        })
        return point

    def _resolve_city(self, name: str, region_id: Optional[int],
                      country_id: int = 1) -> Optional[ResolvedPoint]:
        original = name
        # префиксы типа («г. Киров», «аг. Заполье») и суффиксы («Пермь г», «Купанское с»)
        name = re.sub(r"^(г\.|д\.|п\.|пос\.|с\.|село|деревня|город|пос[ée]лок|аг\.|рп\.|пгт\.)\s*",
                      "", name.strip(), flags=re.I)
        name = re.sub(r"\s+(г|гор|д|п|с|пгт|рп|ст-ца|ст|ца|аг|пос|село|деревня|город|починок|хутор)\.?$",
                      "", name.strip(), flags=re.I).strip() or name
        if not name:
            return None
        sug = self.client.autocomplete(name, country_id=country_id)
        if not sug and country_id == 1:
            # fallback: города Беларуси ищутся в стране country_id=2
            sug = self.client.autocomplete(name, country_id=2)
        if not sug:
            # fallback: ключ без слов типа населённого пункта («Пермь г» -> «Пермь»)
            ck = city_key(original)
            if ck and normalize(ck) != normalize(name):
                sug = self.client.autocomplete(ck, country_id=country_id)
                if not sug and country_id == 1:
                    sug = self.client.autocomplete(ck, country_id=2)
        if not sug:
            return None
        best = self._pick_best(sug, name, region_id)
        if best is None:
            return None
        point = self._to_point(best, name)
        if region_id is not None and point.region_id != region_id:
            return None
        return point

    def _pick_best(self, suggestions: list[dict], name: str,
                   region_id: Optional[int] = None) -> Optional[dict]:
        scored = []
        for s in suggestions:
            sc = _score_suggestion(s, name, region_id)
            if sc > -50:
                scored.append((sc, s))
        if not scored:
            return None
        scored.sort(key=lambda x: -x[0])
        if len(scored) > 1 and scored[0][0] - scored[1][0] <= 1:
            top = dict(scored[0][1])
            top["_ambiguous"] = True
            top["_candidates"] = [s for _, s in scored[:4]]
            return top
        return scored[0][1]

    def _to_point(self, sug: dict, query: str) -> ResolvedPoint:
        city = sug.get("city") or {}
        region = sug.get("region") or {}
        geo = sug.get("geo_point") or {}
        ct = (city.get("city_type") or {}).get("city_type_id")
        return ResolvedPoint(
            query=query,
            city_id=city.get("id"),
            city_name=city.get("name"),
            region_id=region.get("id"),
            region_name=region.get("name"),
            lat=geo.get("lat"),
            lon=geo.get("lon"),
            is_regional_center=(ct == _CITY_TYPE_CITY),
            ambiguous=bool(sug.get("_ambiguous")),
            candidates=[
                {
                    "city_id": (c.get("city") or {}).get("id"),
                    "name": (c.get("city") or {}).get("name"),
                    "address": c.get("address"),
                    "region": (c.get("region") or {}).get("name"),
                }
                for c in sug.get("_candidates", [])
            ],
        )

    # ------------------------------------------------------------------ расстояния
    def distance_km(self, a: ResolvedPoint, b: ResolvedPoint,
                    road_factor: Optional[float] = None) -> Optional[float]:
        """Оценка дорожного расстояния: геодезическое * дорожный коэффициент.

        road_factor=None — коэффициент по регионам точек из калибровки по
        собственным выгрузкам (core/road_factors.py): для плеча берутся
        регионы обеих точек, без данных — глобальный ROAD_FACTOR настроек.
        """
        if a.lat is None or a.lon is None or b.lat is None or b.lon is None:
            return None
        if road_factor is None:
            from .road_factors import RoadFactorCache
            if self._road_cache is None:
                self._road_cache = RoadFactorCache(self.store)
            road_factor = self._road_cache.for_points(a, b, self.s.road_factor)
        return round(haversine_km(a.lat, a.lon, b.lat, b.lon) * road_factor, 1)

    # ------------------------------------------------------------------ соседние регионы
    def region_center_point(self, region_name: str) -> Optional[ResolvedPoint]:
        capital = REGION_CAPITALS.get(region_name)
        if not capital:
            return None
        return self._resolve_center(capital, region_name=region_name)

    def neighboring_regions(self, region_name: str, limit: int = 8) -> list[dict]:
        """Соседние регионы, отсортированные по расстоянию между центрами.

        Центры резолвятся лениво и кэшируются. Для MVP closest-by-centroid —
        рабочая замена полной таблицы границ: ближайшие по прямой субъекты
        почти всегда являются соседями (Адыгея -> Краснодарский край и т.п.).
        """
        base = self.region_center_point(region_name)
        if not base or base.lat is None:
            return []
        out = []
        for other_name in REGION_CAPITALS:
            if other_name == region_name:
                continue
            other = self.region_center_point(other_name)
            if not other or other.lat is None or not other.region_id:
                continue
            d = haversine_km(base.lat, base.lon, other.lat, other.lon)
            out.append({
                "region_name": other_name,
                "region_id": other.region_id,
                "city_id": other.city_id,
                "city_name": other.city_name,
                "lat": other.lat,
                "lon": other.lon,
                "distance_km": round(d, 1),
            })
        out.sort(key=lambda x: x["distance_km"])
        return out[:limit]


def _pick_city_candidate(parts: list[str]) -> Optional[str]:
    """Выбирает из частей адреса правдоподобный город (не индекс, не улицу)."""
    for p in parts:
        t = p.strip()
        if not t:
            continue
        if re.fullmatch(r"\d{4,6}", t):          # почтовый индекс
            continue
        if re.match(r"^(ул\.|улица|ш\.|шоссе|пер\.|переулок|д\.|дом|корп\.|стр\.|оф\.)",
                    t, re.I):                     # улица/дом
            continue
        if len(t) < 2:
            continue
        return t
    return None