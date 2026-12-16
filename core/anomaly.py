"""Ежедневная проверка аномалий: факт заказов 1С vs эталоны (АРМ/заливка).

Логика:
- берутся заказы из датасетов, загруженных после водяной метки последней
  проверки (meta «anomaly_watermark»); при full=True — все загруженные;
- ставка строки считается только на сопоставимой базе: НДС строки == НДС
  эталона (по умолчанию 22%); строки с 0%/5%/неизвестным НДС пропускаются —
  сравнивать их с эталоном с НДС некорректно;
- эталон ищется: АРМ по паре городов → АРМ по паре регионов → заливка
  (руб/км без НДС × (1+НДС));
- |отклонение| >= порога (ANOMALY_THRESHOLD, по умолчанию 15%) → аномалия.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

from .config import Settings
from .geo import city_key
from .models import Shipment
from .store import Store


@dataclass
class Anomaly:
    date: str
    order_number: Optional[str]
    route: str                 # "Пермь г → Стерлитамак г"
    from_region: str
    to_region: str
    actual_rub_km: float       # с НДС строки
    etalon_rub_km: float
    deviation_pct: float
    etalon_source: str         # "АРМ" | "АРМ (регион)" | "заливка"
    order_type: str = ""


def shipment_rate(s: Shipment, vat_rate: float) -> Optional[float]:
    """Ставка руб/км на сопоставимой с эталоном базе; None — не считаем.

    Сравниваем только строки, где НДС равен НДС эталона (по умолчанию 22%):
    колонка AE (с НДС) — как есть; колонка AD (без НДС) — ×(1+НДС строки).
    Строки с 0%/5%/неизвестным НДС отсеиваются — база несопоставима.
    """
    # not …: защита и от None (старые строки в датасетах), и от 0/отрицательных
    if not s.distance_km or s.distance_km <= 0 or not s.amount_rub or s.amount_rub <= 0:
        return None
    vr = s.vat_rate_row
    if vr is None:
        # в файле нет ставки НДС строки: берём только уже «с НДС» (AE)
        return s.amount_rub / s.distance_km if s.vat_included else None
    if abs(vr - vat_rate) >= 0.005:
        return None
    if s.vat_included:
        return s.amount_rub / s.distance_km
    return s.amount_rub * (1 + vr) / s.distance_km


def _etalon_for(store: Store, s: Shipment, settings: Settings,
                arm_cache: dict, bulk_cache: dict) -> tuple[Optional[float], str]:
    """Эталон для заказа — СТРОГО по паре городов (АРМ → заливка).

    Региональный fallback здесь сознательно НЕ используется: в алертах
    ошибочный эталон (например, эталон короткого внутрегоночного маршрута
    для магистрального заказа) хуже, чем отсутствие сравнения.
    """
    ck = f"{city_key(s.from_text)}|{city_key(s.to_text)}"
    if ck not in arm_cache:
        arm_cache[ck] = store.arm_get(ck)
    arm = arm_cache[ck]
    if arm and arm.get("calc_vat"):
        return float(arm["calc_vat"]), "АРМ"

    if ck not in bulk_cache:
        bulk_cache[ck] = store.bulk_get(ck)
    bulk = bulk_cache[ck]
    if bulk and bulk.get("etalon_rub_km_exvat"):
        return (float(bulk["etalon_rub_km_exvat"]) * (1 + settings.vat_rate),
                "заливка")
    return None, ""


def check_anomalies(store: Store, settings: Settings,
                    full: bool = False) -> tuple[list[Anomaly], int]:
    """Проверяет заказы из свежих загрузок. Возвращает (аномалии, проверено).

    Водяная метка хранится в meta; при full=True водяная метка не обновляется
    (полная проверка всех загруженных заказов).
    """
    wm = 0 if full else (store.meta_get("anomaly_watermark") or 0)
    ds_map = store.dataset_uploaded_at_map()
    target_ds = {did for did, ts in ds_map.items() if ts > wm}
    if not target_ds and not full:
        return [], 0

    arm_cache: dict = {}
    bulk_cache: dict = {}
    anomalies: list[Anomaly] = []
    checked = 0

    for r in store.all_shipments():
        did = r.get("_dataset_id")
        if not full and did not in target_ds:
            continue
        try:
            s = Shipment(**{k: v for k, v in r.items() if not k.startswith("_")})
        except TypeError:
            continue
        rate = shipment_rate(s, settings.vat_rate)
        if rate is None:
            continue
        checked += 1
        etalon, source = _etalon_for(store, s, settings, arm_cache, bulk_cache)
        if not etalon:
            continue
        dev = (rate - etalon) / etalon * 100
        if abs(dev) >= settings.anomaly_threshold_pct:
            anomalies.append(Anomaly(
                date=s.date,
                order_number=s.order_number,
                route=f"{s.from_text} → {s.to_text}",
                from_region=s.from_region_name or "",
                to_region=s.to_region_name or "",
                actual_rub_km=round(rate, 2),
                etalon_rub_km=round(etalon, 2),
                deviation_pct=round(dev, 1),
                etalon_source=source,
                order_type=s.order_type,
            ))

    if not full:
        store.meta_set("anomaly_watermark", int(time.time()))
    anomalies.sort(key=lambda a: -abs(a.deviation_pct))
    return anomalies, checked


def group_anomalies(anomalies: list[Anomaly]) -> list[dict]:
    """Группирует аномалии по маршрутам: аналитик думает маршрутами, а не заказами."""
    groups: dict[str, dict] = {}
    for a in anomalies:
        key = f"{a.from_region}|{a.to_region}|{a.route}"
        g = groups.setdefault(key, {
            "route": a.route, "from_region": a.from_region, "to_region": a.to_region,
            "etalon_rub_km": a.etalon_rub_km, "etalon_source": a.etalon_source,
            "orders": 0, "devs": [], "actuals": [], "numbers": [], "dates": [],
        })
        g["orders"] += 1
        g["devs"].append(a.deviation_pct)
        g["actuals"].append(a.actual_rub_km)
        if a.order_number:
            g["numbers"].append(a.order_number)
        if a.date:
            g["dates"].append(a.date)
    out = []
    for g in groups.values():
        g["avg_dev"] = round(sum(g["devs"]) / len(g["devs"]), 1)
        g["max_dev"] = round(max(g["devs"], key=abs), 1)
        g["min_actual"] = min(g["actuals"])
        g["max_actual"] = max(g["actuals"])
        out.append(g)
    out.sort(key=lambda g: -abs(g["avg_dev"]))
    return out


def format_anomalies(anomalies: list[Anomaly], settings: Settings,
                     limit: Optional[int] = None, plain: bool = False) -> str:
    """Текст сообщения (HTML для Telegram или plain для CLI), сгруппированный по маршрутам."""
    limit = limit or settings.anomaly_max_report
    if not anomalies:
        base = ("✅ Аномалий нет: ставки новых заказов в пределах ±"
                f"{settings.anomaly_threshold_pct:.0f}% от эталонов.")
        return base if plain else f"<b>{base}</b>"

    groups = group_anomalies(anomalies)
    head = (f"⚠️ Аномалии ставок: {len(groups)} маршрутов, {len(anomalies)} заказов "
            f"(порог ±{settings.anomaly_threshold_pct:.0f}% к эталону)")
    lines = [f"<b>{head}</b>" if not plain else head, ""]
    for g in groups[:limit]:
        actuals = (f"{g['min_actual']}–{g['max_actual']}"
                   if g["max_actual"] != g["min_actual"] else f"{g['min_actual']}")
        nums = ""
        if g["numbers"]:
            shown = ", ".join(g["numbers"][:2])
            more = len(g["numbers"]) - 2
            nums = f" [{shown}" + (f" +{more}]" if more > 0 else "]")
        item = (f"• {g['route']}{nums}: {g['orders']} зак., факт {actuals} "
                f"vs эталон {g['etalon_rub_km']} "
                f"(в среднем {g['avg_dev']:+.1f}%, {g['etalon_source']})")
        lines.append(item)
    if len(groups) > limit:
        lines.append(f"… и ещё {len(groups) - limit} маршрутов")
    return "\n".join(lines)