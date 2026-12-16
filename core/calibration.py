"""Калибровка рекомендаций на фактических решениях аналитика.

Источник решений — загруженные недельные отчёты: по каждому маршруту есть
отклонение факта от эталона, число поездок, факт, эталон и РЕШЕНИЕ (колонка
«Новый эталон при согласовании», None = сохранён). Комментарий аналитика
объясняет причину («Повышаю по факту», «Предлагаю немного снизить с запасом»,
«Оставляю без изменений, понаблюдаем»).

Правила, выведенные на боевом отчёте (172 маршрута, 5 изменений, 09.12.2026):

1. ПОВЫШЕНИЕ: факт превышает эталон на ≥ up_min_dev (18%) и АТИ подтверждает
   (АТИ не ниже факта) → новый эталон = round(факт). Ложных срабатываний на
   отчёте нет: сохранённых маршрутов с dev ≥ +15% не существует.
2. СНИЖЕНИЕ (консервативное): факт ниже эталона на ≥ down_min_dev (20%),
   АТИ ≈ факт (рынок подтверждает), и аналитик снижает НЕ до факта, а на
   ~1/3 разрыва («немного снизить с запасом»: 162→150 при факте 128.7;
   101→91 при факте 70.6).
3. НАБЛЮДАЕМ: |отклонение| в полосе 5–18%, нет данных АТИ, рынок «в боковике»,
   одиночная старая отгрузка, «эталон установлен с запасом» — решения вне чисел.

Важно: n=5 изменений — правила стартовые; с каждой недели (новым отчётом)
выборка растёт, /calibrate показывает накопленную статистику и совпадение
предсказаний с фактическими решениями.
"""

from __future__ import annotations

# (re больше не нужен — извлечение АТИ живёт в report_parser)
from dataclasses import dataclass
from typing import Optional

from .config import Settings
from .models import Recommendation, RateSource
from .store import Store


@dataclass
class DecisionExample:
    """Один маршрут из одного недельного отчёта: признаки + решение аналитика."""
    report_id: int
    period: str
    route: str
    from_region: str
    to_region: str
    deviation_pct: float
    trips: int
    actual: Optional[float]
    etalon: Optional[float]
    decision: Optional[float]      # новый эталон или None (сохранён)
    ati: Optional[float]           # ставка АТИ из комментария, если есть
    comment: str = ""

    @property
    def changed(self) -> bool:
        return self.decision is not None


def collect_examples(store: Store, limit_reports: int = 50) -> list[DecisionExample]:
    """Собирает примеры решений из всех сохранённых недельных отчётов."""
    examples: list[DecisionExample] = []
    for rep in store.reports_with_routes(limit=limit_reports):
        meta = rep.get("meta") or {}
        period = meta.get("period", "")
        # АТИ по маршруту из ati_mentions (сохраняются в meta отчёта? нет —
        # пересчитаем из комментария при необходимости; here: comment regex)
        for r in rep.get("routes") or []:
            dev = r.get("deviation")
            if dev is None:
                continue
            comment = r.get("analyst_comment") or ""
            ati = _first_ati_rate(comment)
            examples.append(DecisionExample(
                report_id=rep["id"], period=period,
                route=f"{r.get('from_city', '')} → {r.get('to_city', '')}",
                from_region=r.get("from_region", ""), to_region=r.get("to_region", ""),
                deviation_pct=round(dev * 100, 1),
                trips=int(r.get("trips") or 0),
                actual=r.get("actual_rate"), etalon=r.get("etalon_rate"),
                decision=r.get("new_etalon_rate"),
                ati=ati, comment=comment[:200],
            ))
    return examples


def _first_ati_rate(comment: str) -> Optional[float]:
    """Первая ставка АТИ из комментария — той же проверенной логикой,
    что и в report_parser.extract_ati_rates (фильтр исторических отсылок)."""
    from .report_parser import extract_ati_rates
    rates = extract_ati_rates(comment or "")
    return rates[0]["rate"] if rates else None


def decision_stats(examples: list[DecisionExample]) -> dict:
    """Накопленная статистика решений аналитика."""
    changed = [e for e in examples if e.changed and e.etalon]
    kept = [e for e in examples if not e.changed]
    ups = [e for e in changed if e.decision > e.etalon]
    downs = [e for e in changed if e.decision < e.etalon]

    def _med(vals):
        vals = sorted(v for v in vals if v is not None)
        return vals[len(vals) // 2] if vals else None

    up_move = [(e.etalon - e.actual) and (e.etalon - e.decision) / (e.etalon - e.actual)
               for e in ups if e.actual and abs(e.etalon - e.actual) > 1e-9]
    down_move = [(e.etalon - e.decision) / (e.etalon - e.actual)
                 for e in downs if e.actual and abs(e.etalon - e.actual) > 1e-9]

    return {
        "total": len(examples),
        "changed": len(changed),
        "ups": len(ups),
        "downs": len(downs),
        "kept": len(kept),
        "up_min_dev": min((abs(e.deviation_pct) for e in ups), default=None),
        "down_min_dev": min((abs(e.deviation_pct) for e in downs), default=None),
        "up_to_actual_ratio": _med([e.decision / e.actual for e in ups if e.actual]),
        "down_move_fraction": _med(down_move),
        "changed_with_ati": sum(1 for e in changed if e.ati is not None),
        "kept_max_abs_dev": max((abs(e.deviation_pct) for e in kept), default=None),
        "kept_up_dev_max": max((e.deviation_pct for e in kept if e.deviation_pct > 0),
                               default=None),
    }


def suggest_rules(stats: dict, settings: Settings) -> dict:
    """Правила из статистики решений аналитика.

    Пороги = минимальное наблюдаемое отклонение при изменении минус полпроцента
    (запас на пограничные случаи: +17.9% — уже изменение). Если данных нет —
    дефолты из .env (выведены из первого боевого отчёта). Safety-floor:
    пороги не ниже 10%/15%, чтобы маленькая выборка не задавала абсурд.
    """
    up_dev = stats.get("up_min_dev")
    down_dev = stats.get("down_min_dev")
    down_frac = stats.get("down_move_fraction")
    up_min = max(10.0, round(up_dev - 0.5, 1)) if up_dev is not None \
        else settings.calibra_up_dev
    down_min = max(15.0, round(down_dev - 0.5, 1)) if down_dev is not None \
        else settings.calibra_down_dev
    return {
        "up_min_dev": up_min,
        "down_min_dev": down_min,
        "down_move_fraction": settings.calibra_down_fraction if down_frac is None
                              else round(down_frac, 2),
        "raise_to_actual": True,
        "keep_band": settings.calibra_keep_band,
    }


def replay_match(examples: list[DecisionExample], rules: dict) -> dict:
    """Совпадение правил с фактическими решениями (для /calibrate)."""
    tp = fp = tn = fn = 0
    mismatches = []
    for e in examples:
        predicted = predict_decision(e, rules)
        actual_decision = e.decision
        if predicted is None and actual_decision is None:
            tn += 1
        elif predicted is not None and actual_decision is None:
            fp += 1
            mismatches.append((e, predicted, None))
        elif predicted is None and actual_decision is not None:
            fn += 1
            mismatches.append((e, None, actual_decision))
        else:
            if abs(predicted - actual_decision) <= 2.0:
                tp += 1
            else:
                fp += 1
                fn += 1
                mismatches.append((e, predicted, actual_decision))
    total = tp + tn + fp + fn
    return {
        "match_pct": round((tp + tn) / total * 100, 1) if total else None,
        "tp": tp, "tn": tn, "fp": fp, "fn": fn,
        "mismatches": mismatches[:10],
    }


def predict_decision(e: DecisionExample, rules: dict) -> Optional[float]:
    """Прогноз решения аналитика по правилам (для реплея и применений)."""
    dev = e.deviation_pct
    up_dev = rules["up_min_dev"]
    down_dev = rules["down_min_dev"]
    if e.etalon is None or e.actual is None:
        return None
    if dev >= up_dev:
        # повышение по факту (АТИ не обязательно для прогноза — у аналитика было всегда)
        return round(e.actual)
    if dev <= -down_dev:
        # снижение только при подтверждении АТИ, на 1/3 разрыва
        ati = e.ati
        if ati is None:
            return None
        # АТИ должно быть близко к факту (рынок подтверждает снижение)
        if abs(ati - e.actual) / e.actual <= 0.20:
            frac = rules.get("down_move_fraction", 1 / 3)
            return round(e.etalon - frac * (e.etalon - e.actual))
        return None
    return None


def _ati_value(sources: dict[str, RateSource]) -> Optional[float]:
    """Доступная ставка АТИ (ручная/лицензионная) для направления."""
    for key in ("ati_region", "ati_city", "ati_manual_region", "ati_manual_city"):
        src = sources.get(key)
        if src and src.available and src.rub_per_km:
            return float(src.rub_per_km)
    return None


def apply_calibration(rec: Optional[Recommendation], sources: dict[str, RateSource],
                      set_rate: Optional[float], rules: dict,
                      stats: dict) -> Optional[Recommendation]:
    """Приводит рекомендацию бота к правилам аналитика (не меняя сам расчёт).

    Возвращает новую Recommendation: значение/действие по калибровке +
    пояснение в reasons. Действия «нет данных»/«по АРМ»/«установить» —
    пропускаются как есть; «без изменений» сохраняется.
    """
    if rec is None or rec.action not in ("повысить", "понизить"):
        return rec
    delta = rec.delta_pct
    if delta is None or set_rate is None or set_rate <= 0:
        return rec

    up_dev = rules["up_min_dev"]
    down_dev = rules["down_min_dev"]
    keep_band = rules.get("keep_band", 5)
    ati = _ati_value(sources)
    n_note = f"калибровка n={stats.get('changed', 0)}"

    if rec.action == "повысить":
        if delta >= up_dev:
            value = round(rec.value_rub_per_km) if rec.value_rub_per_km else None
            reasons = list(rec.reasons)
            if ati is not None:
                reasons.append(f"✓ АТИ подтверждает рост ({ati} руб/км) — по вашим правилам "
                               f"эталон поднимают по факту (порог +{up_dev}%)")
            else:
                reasons.append(f"⚠ порога +{up_dev}% достигнут, но АТИ-подтверждения нет — "
                               f"по вашей практике без АТИ эталон не меняют")
                rec.confidence = "low"
            return Recommendation(
                action="повысить", value_rub_per_km=value,
                current_rub_per_km=rec.current_rub_per_km, delta_pct=delta,
                confidence=rec.confidence, reasons=reasons,
            )
        # понижаемся в «наблюдаем»
        return Recommendation(
            action="наблюдаем", value_rub_per_km=None,
            current_rub_per_km=rec.current_rub_per_km, delta_pct=delta,
            confidence=rec.confidence,
            reasons=list(rec.reasons) + [
                f"отклонение {delta:+.1f}% ниже порога вашего действия (+{up_dev}% "
                f"на повышениях, {n_note}) — наблюдение"],
        )

    # action == "понизить"
    if delta <= -down_dev and ati is not None:
        frac = rules.get("down_move_fraction", 1 / 3)
        # консервативное снижение на 1/3 разрыва к факту, а не до факта
        target = rec.value_rub_per_km  # взвешенный факт бота
        if target and target < set_rate:
            value = round(set_rate - frac * (set_rate - target))
            reasons = list(rec.reasons) + [
                f"по вашим правилам снижение консервативное: −{int(frac*100)}% разрыва "
                f"к факту ({target:.0f}), АТИ подтверждает ({ati} руб/км), {n_note}"]
            return Recommendation(
                action="понизить", value_rub_per_km=value,
                current_rub_per_km=rec.current_rub_per_km, delta_pct=delta,
                confidence=rec.confidence, reasons=reasons,
            )
    # нет АТИ или маловато — наблюдение
    why = "нет подтверждения АТИ" if ati is None else \
          f"отклонение {delta:+.1f}% мягче порога −{down_dev}%"
    return Recommendation(
        action="наблюдаем", value_rub_per_km=None,
        current_rub_per_km=rec.current_rub_per_km, delta_pct=delta,
        confidence="low",
        reasons=list(rec.reasons) + [
            f"наблюдаем: {why} (по вашей практике эталон не снижают без "
            f"подтверждения рынком; {n_note})"],
    )