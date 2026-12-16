"""Сервисный слой веб-приложения: оркестрация ядра без Telegram.

Логика перенесена из bot/bot.py (команды → чистые функции): расчёт
направления, дерево разбора загруженных файлов, пакетный расчёт, XLSX-отчёт,
аномалии, калибровка, дашборд источников, ручные ставки.

Все функции синхронные (ядро синхронное) — веб-слой вызывает их в пуле
потоков (run_in_threadpool) или из фоновых задач (JobManager).
"""

from __future__ import annotations

import logging
import re
from dataclasses import asdict
from datetime import date, datetime
from typing import Callable, Optional

from core.analytics import manual_ati_save, run_analytics, today_in_tz
from core.anomaly import check_anomalies, format_anomalies, group_anomalies
from core.ati_file import save_ati_from_file
from core.batch_rate import (MAX_BATCH_ROUTES, SOURCE_COLUMNS,
                             build_directions_xlsx, parse_directions_file)
from core.calibration import (collect_examples, decision_stats, replay_match,
                              suggest_rules)
from core.excel_report import build_final_report_xlsx
from core.geo import normalize
from core.ingest import ingest_auto, ingest_file, looks_like_report, needs_vat_choice
from core.report import COLUMNS, format_table_cli, recommendation_label, table_row
from core.report_parser import parse_report_xlsx, save_report
from core.road_factors import get_road_factors

from .jobs import PendingUploads

log = logging.getLogger("ratebot.web.services")

# тире/стрелка делят направление даже без пробелов; дефис — только с пробелов,
# чтобы не рвать "Ростов-на-Дону" и "Санкт-Петербург"
SPLIT_RE = re.compile(r"\s*(?:–|—|->|→)\s*|\s+-{1,2}\s+")

ALLOWED_EXTENSIONS = (".xlsx", ".xlsm", ".csv", ".txt")

# формат ручной команды АТИ: «Киров – Ярославль 96.5 97.1 [комментарий]»
ATI_ARGS_RE = re.compile(
    r"^(.+?)\s+(?:–|—|->|→|-)\s+(.+?)\s+(\d+(?:[.,]\d+)?)\s*(\d+(?:[.,]\d+)?)?\s*(.*)$")


def split_direction(text: str) -> Optional[tuple]:
    """'Киров – Ярославль' / 'Киров - Ярославль' -> ('Киров', 'Ярославль')."""
    text = text.strip()
    parts = [p.strip(" .,;") for p in SPLIT_RE.split(text) if p.strip(" .,;")]
    if len(parts) == 2:
        return parts[0], parts[1]
    # пары без разделителя не парсим — слишком рискованно
    return None


def route_key(from_text: str, to_text: str) -> str:
    return f"{normalize(from_text)}|{normalize(to_text)}"


def _candidate_info(c) -> dict:
    """Кандидат гео-резолвинга → плоский dict (бывает dict и tuple)."""
    if isinstance(c, dict):
        return {"name": str(c.get("name") or ""),
                "sub": str(c.get("address") or c.get("region") or "")}
    try:
        return {"name": str(c[1] or ""), "sub": str(c[2] or c[3] or "")}
    except Exception:  # noqa: BLE001
        return {"name": str(c), "sub": ""}


def _point_label(p) -> str:
    if p.city_name and p.region_name and p.city_name != p.region_name:
        return f"{p.city_name} ({p.region_name})"
    return p.city_name or p.region_name or p.query


def _fmt_ts(ts: Optional[float]) -> str:
    if not ts:
        return "—"
    try:
        return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M")
    except (TypeError, ValueError, OSError):
        return "—"


class Services:
    def __init__(self, ctx, pending: PendingUploads):
        self.ctx = ctx
        self.s = ctx.settings
        self.store = ctx.store
        self.client = ctx.client
        self.geo = ctx.geo
        self.pending = pending

    # ------------------------------------------------------------------ расчёт
    def analyze(self, from_text: str, to_text: str,
                set_rate: Optional[float] = None,
                progress: Optional[Callable[[str], None]] = None) -> dict:
        """Расчёт направления (аналог do_analyze Telegram-бота).

        Возвращает {"kind": "result"|"clarify", ...}; исключения (ATI/парсинг)
        пробрасываются наверх — API слой маппит их в коды ответов.
        """
        key = route_key(from_text, to_text)
        existing = self.store.route_get(key) or {}
        if set_rate is None:
            set_rate = existing.get("set_rate")

        res = run_analytics(self.client, self.geo, self.store, self.s,
                            from_text, to_text, set_rate=set_rate,
                            today=today_in_tz(self.s), progress=progress)

        # сохраняем направление с последней setrate-ставкой (как в боте)
        existing.setdefault("from_query", from_text)
        existing.setdefault("to_query", to_text)
        existing["from_text"] = res.from_point.label() if res.from_point else from_text
        existing["to_text"] = res.to_point.label() if res.to_point else to_text
        existing.setdefault("set_rate", set_rate)
        self.store.route_set(key, existing)

        # неоднозначность — показать варианты и попросить уточнить
        amb = [p for p in (res.from_point, res.to_point)
               if p and (p.ambiguous or not p.ok) and p.candidates]
        if amb:
            return {"kind": "clarify",
                    "points": [{"query": p.query,
                                "candidates": [_candidate_info(c)
                                               for c in p.candidates[:5]]}
                               for p in amb],
                    "hint": "Уточните название, например: "
                            "«Киров, Кировская область – Ярославль, Ярославская область»"}

        effective_rate = res.set_rate if res.set_rate is not None else set_rate
        return {
            "kind": "result",
            "direction": _direction_title(res),
            "headers": [label for _, label in COLUMNS]
                       + ["Установленная ставка в 1С", "Рекоменд. ставка"],
            "row": table_row(res, effective_rate),
            "recommendation": recommendation_label(res),
            "set_rate": effective_rate,
            "text": format_table_cli(res, effective_rate),
            "warnings": list(res.warnings),
            "result": res.to_dict(),
        }

    # ------------------------------------------------------------------ загрузка файлов
    def upload_data(self, data: bytes, filename: str) -> dict:
        """Разбор файла данных (аналог ветвей on_document без FSM).

        Недельный отчёт → сохраняется сразу; книга 1С / экспорт АТИ → сразу;
        универсальная выгрузка → токен ожидания ответа «с НДС?».
        """
        name = filename or "upload.xlsx"
        if not name.lower().endswith(ALLOWED_EXTENSIONS):
            raise ValueError("Пришлите выгрузку XLSX или CSV (также принимаются .xlsm/.txt).")
        if not data:
            raise ValueError("Файл пустой.")

        if looks_like_report(data, name):
            report = parse_report_xlsx(data, name)
            if not report.routes:
                raise ValueError("В отчёте нет строк направлений.")
            summary = save_report(self.store, report)
            return {"type": "report", "summary": _jsonable(summary),
                    "text": render_report_summary(summary)}

        if not needs_vat_choice(data, name):
            summary = ingest_auto(data, name, True, self.geo, self.store)
            return {"type": "ingest", "summary": _jsonable(summary),
                    "text": render_ingest_summary(summary)}

        token = self.pending.put(data, name)
        return {"type": "vat_required", "token": token, "filename": name,
                "size_kb": len(data) // 1024}

    def confirm_vat(self, token: str, vat_included: bool) -> dict:
        """Ответ на «с НДС?» для универсальной выгрузки (аналог on_vat_choice)."""
        pending = self.pending.pop(token)
        if not pending:
            raise ValueError("Файл устарел — загрузите его ещё раз.")
        data, name = pending
        summary = ingest_file(data, name, vat_included, self.geo, self.store)
        return {"type": "ingest_universal", "summary": _jsonable(summary),
                "text": render_universal_summary(summary)}

    def upload_ati_file(self, data: bytes, filename: str) -> dict:
        """Файл со ставками АТИ → ручные ставки (аналог ветки AtiStates)."""
        name = filename or "ati.xlsx"
        if not data:
            raise ValueError("Файл пустой.")
        result = save_ati_from_file(self.store, data, name)
        kind_txt = ("из комментариев отчёта" if result.get("kind") == "report_comments"
                    else "из таблицы «Откуда/Куда/Ставка»")
        text = (f"Записано ставок АТИ: {result.get('saved', 0)} ({kind_txt}, файл «{name}»)"
                + (f"; пропущено строк: {result['skipped']}" if result.get("skipped") else "")
                + "\nИсточник — ручной: приоритетнее автоматически извлечённых "
                  "из отчётов и участвует в рекомендациях.")
        return {"saved": result.get("saved", 0), "kind": result.get("kind", ""),
                "skipped": result.get("skipped", 0), "text": text}

    # ------------------------------------------------------------------ пакетный расчёт
    def run_batch(self, data: bytes, filename: str,
                  progress: Optional[Callable[[str], None]] = None) -> dict:
        """Файл направлений → расчёт по каждому → XLSX (аналог run_batch бота)."""
        name = filename or "routes.xlsx"
        pairs, fsummary = parse_directions_file(data, name)
        total = len(pairs)
        rows = []
        for i, (f_text, t_text) in enumerate(pairs, 1):
            r = self.store.route_get(route_key(f_text, t_text))
            set_rate = r.get("set_rate") if r else None
            try:
                res = run_analytics(self.client, self.geo, self.store, self.s,
                                    f_text, t_text, set_rate=set_rate,
                                    today=today_in_tz(self.s))
                exc = None
            except Exception as exc:  # noqa: BLE001 — одна ошибка не валит пакет
                log.exception("batch analytics failed: %s -> %s", f_text, t_text)
                res = None
            rows.append(_batch_row(i, f_text, t_text, res, exc))
            if progress and (i % 5 == 0 or i == total):
                progress(f"Посчитано {i} из {total}…")

        ok = sum(1 for r in rows if r["status"] == "ок")
        err = sum(1 for r in rows if r["status"] == "ошибка")
        unr = sum(1 for r in rows if r["status"] == "уточнить")
        meta = {
            "Файл": name,
            "Направлений (уникальных)": fsummary["pairs"],
            "Строк обработано": fsummary["total_rows"],
            "Посчитано": ok,
            "Ошибок расчёта": err,
            "Уточнить название": unr,
            "Ограничение": (f"взяты первые {MAX_BATCH_ROUTES} направлений — "
                            f"в файле их больше") if fsummary["capped"] else "—",
            "Пропущенные строки (примеры)": ", ".join(fsummary["skipped_samples"]) or "—",
            "Дата расчёта": date.today().isoformat(),
        }
        xlsx = build_directions_xlsx(rows, meta)
        summary_txt = f"Посчитано {ok} из {total}"
        if err:
            summary_txt += f", ошибок {err}"
        if unr:
            summary_txt += f", уточнить {unr}"
        if fsummary["capped"]:
            summary_txt += f"; файл длиннее {MAX_BATCH_ROUTES} — взял первые"
        if fsummary["skipped_samples"]:
            summary_txt += "; пропущенные строки — в листе «Итоги»"
        return {"summary_text": summary_txt, "ok": ok, "err": err, "unr": unr,
                "total": total, "meta": meta, "rows": rows,
                "_files": {"xlsx": xlsx},
                "_files_name": f"Расчёт_направлений_{date.today():%Y.%m.%d}.xlsx"}

    # ------------------------------------------------------------------ отчёты
    def excel_report(self) -> tuple:
        """Финальный черновик недельного отчёта (аналог /excel). (bytes, filename)"""
        data = build_final_report_xlsx(self.store, self.s)
        return data, f"Отклонение_от_Эталонов_черновик_{date.today():%Y.%m.%d}.xlsx"

    def report_latest(self) -> dict:
        """Сводка последнего недельного отчёта (аналог /report)."""
        rep = self.store.report_latest()
        if not rep:
            return {"empty": True,
                    "text": "Отчётов ещё нет — загрузите файл "
                            "«Отклонение_от_Эталонов...xlsx» на вкладке «Файлы»."}
        meta = rep.get("meta") or {}
        routes = rep.get("routes") or []
        lines = [
            "Последний отчёт",
            f"#{rep['id']} {rep['filename']}",
            f"Загружен: {_fmt_ts(rep.get('uploaded_at'))}",
            f"Период: {meta.get('period') or '—'} | эталон на: {meta.get('etalon_month') or '—'}",
            f"Направлений: {len(routes)}",
        ]
        devs = [r for r in routes if r.get("deviation") is not None]
        devs.sort(key=lambda r: -abs(r["deviation"]))
        top = []
        if devs:
            lines.append("")
            lines.append("Топ-5 отклонений факта от эталона:")
            for r in devs[:5]:
                dev = r.get("deviation") or 0
                actual = r.get("actual_rate")
                etalon = r.get("etalon_rate")
                lines.append(
                    f"• {r.get('from_city')} → {r.get('to_city')}: {dev * 100:+.1f}% "
                    f"(факт {round(actual, 1) if actual else '—'} vs "
                    f"эталон {round(etalon) if etalon else '—'})")
                top.append({"from_city": r.get("from_city"), "to_city": r.get("to_city"),
                            "deviation_pct": round(dev * 100, 1),
                            "actual": round(actual, 1) if actual else None,
                            "etalon": round(etalon) if etalon else None})
        return {"empty": False, "text": "\n".join(lines), "top": top,
                "report": {"id": rep["id"], "filename": rep["filename"],
                           "uploaded_at": rep.get("uploaded_at"),
                           "period": meta.get("period"),
                           "etalon_month": meta.get("etalon_month"),
                           "routes_total": len(routes)}}

    # ------------------------------------------------------------------ аномалии
    def anomalies(self, full: bool = False) -> dict:
        """Проверка заказов vs эталоны (аналог /anomaly).

        Инкрементальная проверка двигает водяную метку — как в боте.
        """
        anomalies, checked = check_anomalies(self.store, self.s, full=full)
        text = format_anomalies(anomalies, self.s, plain=True)
        note = ("Проверены ВСЕ загруженные заказы." if full else
                f"Проверено заказов из свежих загрузок: {checked}. "
                "Полная проверка всех загруженных — кнопка «Полная».")
        return {"text": text + "\n\n" + note, "count": len(anomalies),
                "checked": checked, "full": full,
                "items": [asdict(a) for a in anomalies[:200]],
                "groups": group_anomalies(anomalies)}

    # ------------------------------------------------------------------ калибровка
    def calibration(self) -> dict:
        """Калибровка на решениях аналитика (аналог /calibrate)."""
        examples = collect_examples(self.store)
        stats = decision_stats(examples)
        rules = suggest_rules(stats, self.s)
        match = replay_match(examples, rules)
        if not stats.get("total"):
            return {"empty": True,
                    "text": "Пока не на чем калиброваться: нет загруженных "
                            "недельных отчётов «Отклонение_от_Эталонов»."}
        mismatches = []
        for e, pred, act in (match.get("mismatches") or [])[:10]:
            mismatches.append({"route": e.route, "deviation_pct": e.deviation_pct,
                               "trips": e.trips,
                               "comment": (e.comment or "").replace("\n", " ")[:70],
                               "pred": pred, "actual": act})
        match_out = {k: v for k, v in match.items() if k != "mismatches"}
        match_out["mismatches"] = mismatches
        return {"empty": False, "stats": stats, "rules": rules, "match": match_out,
                "text": render_calibration(stats, rules, match_out)}

    # ------------------------------------------------------------------ источники
    def sources(self) -> dict:
        """Дашборд источников данных (аналог /sources)."""
        lic = self.client.license_status() or {}
        datasets = self.store.datasets_list(5)
        total_ship = len(self.store.all_shipments())
        reports = self.store.reports_list(3)
        manual = self.store.manual_ati_list(100)
        rf_factors = get_road_factors(self.store)
        rf_meta = self.store.meta_get("road_factors") or {}
        top = sorted(rf_factors.items(), key=lambda kv: -kv[1])[:3] if rf_factors else []
        low = sorted(rf_factors.items(), key=lambda kv: kv[1])[:3] if rf_factors else []
        usage = lic.get("usage") or {}
        return {
            "license": {"licensed": bool(lic.get("licensed")),
                        "monthly_limit": usage.get("monthly_limit"),
                        "current_period_usage": usage.get("current_period_usage"),
                        "remaining_requests": usage.get("remaining_requests")},
            "manual_count": len(manual),
            "manual_latest": max((m.get("ts") or 0 for m in manual), default=None) or None,
            "reports": [{"id": r["id"], "filename": r["filename"],
                         "uploaded_at": r.get("uploaded_at"),
                         "period": (r.get("meta") or {}).get("period")}
                        for r in reports],
            "datasets": [{"id": d["id"], "filename": d["filename"],
                          "vat_included": d.get("vat_included")}
                         for d in datasets],
            "total_shipments": total_ship,
            "road_factors": {"count": len(rf_factors),
                             "orders_used": rf_meta.get("orders_used", 0),
                             "top": [{"region": r, "factor": v} for r, v in top],
                             "low": [{"region": r, "factor": v} for r, v in low]},
            "text": render_sources(self, lic, datasets, total_ship, reports,
                                   manual, rf_factors, rf_meta, top, low),
        }

    # ------------------------------------------------------------------ направления и ставки
    def routes_list(self) -> list:
        rows = self.store.routes_list()
        return [{"key": key,
                 "from_text": (payload or {}).get("from_text"),
                 "to_text": (payload or {}).get("to_text"),
                 "set_rate": (payload or {}).get("set_rate")}
                for key, payload, ts in rows]

    def set_rate(self, from_text: str, to_text: str, rate: float) -> dict:
        """Установленная ставка 1С для направления (аналог /setrate)."""
        if not from_text or not to_text:
            raise ValueError("Укажите обе точки направления.")
        rate = float(rate)
        fp = self.geo.resolve(from_text)
        tp = self.geo.resolve(to_text)
        self.store.route_set(route_key(from_text, to_text), {
            "from_text": fp.label(), "to_text": tp.label(),
            "from_query": from_text, "to_query": to_text,
            "from_region_id": fp.region_id, "to_region_id": tp.region_id,
            "from_city_id": fp.city_id, "to_city_id": tp.city_id,
            "set_rate": rate,
        })
        return {"ok": True,
                "text": f"Ставка 1С для направления {from_text} – {to_text}: "
                        f"{rate:.0f} руб/км ({fp.label()} → {tp.label()})"}

    def ati_manual(self, text: str) -> dict:
        """Ручной ввод ставок АТИ строкой (аналог /ati с аргументами).

        Формат: «Киров – Ярославль 96.5 97.1 [комментарий]».
        """
        m = ATI_ARGS_RE.match((text or "").strip())
        if not m:
            raise ValueError(
                "Формат: Киров – Ярославль 96.5 97.1 [комментарий]\n"
                "Где 96.5 — ставка область-область, 97.1 — город-город "
                "(вторую можно не указывать). Бери значения с сайта ATI.SU.")
        from_text, to_text, r1, r2, comment = m.groups()
        fp = self.geo.resolve(from_text)
        tp = self.geo.resolve(to_text)
        keys = manual_ati_save(
            self.store, fp, tp,
            region_rate=float(r1.replace(",", ".")),
            city_rate=float(r2.replace(",", ".")) if r2 else None,
            comment=comment or "ручной ввод",
            source="manual")
        lines = ["Ставки АТИ сохранены", f"{from_text} – {to_text}"]
        # «Ленинградская область» резолвится в столицу — показываем, что именно
        # запомнили, иначе два разных направления выглядят одинаково
        if normalize(from_text) != normalize(fp.city_name or "") or \
           normalize(to_text) != normalize(tp.city_name or ""):
            lines.append(f"Распознано как: {_point_label(fp)} → {_point_label(tp)}")
        if keys:
            lines.append(f"обл-обл: {r1} руб/км" + (f", город-город: {r2} руб/км" if r2 else ""))
        if comment:
            lines.append(f"Комментарий: {comment[:150]}")
        lines.append("Ручные ставки приоритетнее автоматически извлечённых "
                     "из отчётов; в расчёте используются, пока не подключена "
                     "лицензия API «Средние ставки».")
        return {"ok": True, "keys": keys, "text": "\n".join(lines)}


# ---------------------------------------------------------------------- пакетная строка
def _batch_row(n: int, f_text: str, t_text: str, res, exc) -> dict:
    row = {"n": n, "from": f_text, "to": t_text, "status": "ок",
           "resolved": "", "distance": None, "distance_source": "",
           "action": "", "value": None, "current": None, "delta": None,
           "sources": {}, "warnings": [], "error": ""}
    if exc is not None or res is None:
        row["status"] = "ошибка"
        row["error"] = str(exc)[:200] if exc else "расчёт не вернул результат"
        return row
    fp, tp = res.from_point, res.to_point
    if fp is None or tp is None or fp.ambiguous or tp.ambiguous \
            or not fp.ok or not tp.ok:
        row["status"] = "уточнить"
        hints = []
        for p in (fp, tp):
            if p is not None and p.candidates:
                hints.append(f"{p.query}: " + ", ".join(
                    str(_candidate_info(c)["name"]) for c in p.candidates[:4]))
        row["error"] = "; ".join(hints)[:300]
    else:
        row["resolved"] = f"{fp.label()} → {tp.label()}"
    row["distance"] = res.distance_km
    row["distance_source"] = res.distance_source
    rec = res.recommendation
    if rec is not None:
        row["action"] = rec.action
        row["value"] = rec.value_rub_per_km
        row["current"] = rec.current_rub_per_km
        row["delta"] = rec.delta_pct
    row["current"] = row["current"] if row["current"] is not None else res.set_rate
    for key, _label in SOURCE_COLUMNS:
        src = res.sources.get(key)
        row["sources"][key] = (src.rub_per_km, src.sample or "") if src else None
    row["warnings"] = list(res.warnings)
    return row


def _direction_title(res) -> str:
    f = res.from_point.label() if res.from_point else res.from_query
    t = res.to_point.label() if res.to_point else res.to_query
    return f"{f} – {t}"


def _jsonable(obj):
    """Тuple/datetime → JSON-совместимые структуры (для ответов API)."""
    import json
    return json.loads(json.dumps(obj, ensure_ascii=False, default=str))


# ---------------------------------------------------------------------- plain-рендереры
def render_report_summary(s: dict) -> str:
    """Сводка разбора недельного отчёта (порт format_report_summary, plain)."""
    lines = [
        "Недельный отчёт разобран",
        f"Файл: {s['filename']}",
        f"Период факта: {s['period'] or '—'} | эталон на: {s['etalon_month'] or '—'}",
        f"Направлений: {s['routes_total']}",
        f"Ставок АТИ из комментариев: сохранено {s['ati_filled']}",
    ]
    if s.get("new_etalons"):
        lines.append(f"Записей в «Новые_эталоны»: {s['new_etalons']}")
    dc = s.get("dev_candidates") or []
    if dc:
        lines.append("")
        lines.append(f"Кандидаты на пересмотр эталона "
                     f"(|откл| ≥ порога, всего {s['dev_candidates_total']}):")
        for c in dc:
            lines.append(
                f"• {c['route']}: факт {c['actual_rate']:.0f} vs эталон "
                f"{c['etalon_rate']:.0f} руб/км "
                f"({c['deviation_pct']:+.0f}%, {c['trips']} поезд.)")
    lines.append("")
    lines.append("Детали по направлению: укажите «Откуда – Куда» на главной.")
    return "\n".join(lines)


def render_ingest_summary(s: dict) -> str:
    """Сводка разбора книги 1С / экспорта ставок АТИ (порт format_ingest_summary)."""
    kind = s.get("kind")
    if kind == "1c_workbook":
        o = s.get("orders") or {}
        lines = [
            "Книга 1С разобрана",
            f"Файл: {s.get('filename')}",
            f"Заказы: {o.get('parsed', 0)} "
            f"(дубли пропущено: {o.get('dedup_skipped', 0)})",
        ]
        if o.get("note"):
            lines.append(f"   {o['note']}")
        if o.get("date_min"):
            lines.append(f"Период заказов: {o['date_min']} — {o['date_max']}")
        arm = s.get("arm") or {}
        if arm:
            lines.append(f"АРМ: {arm.get('routes', 0)} маршрутов "
                         f"(с новым эталоном: {arm.get('with_new_etalon', 0)})")
        bulk = s.get("bulk") or {}
        if bulk:
            lines.append(f"Заливка эталонов: {bulk.get('routes', 0)} записей")
        lines.append("")
        lines.append("Вкладка «Отчёт» — скачать черновик недельного отчёта "
                     "по этим данным.")
        return "\n".join(lines)
    if kind == "ati_export":
        return (
            "Распознан экспорт ставок АТИ\n"
            f"Файл: {s.get('filename')}\n"
            f"Маршрутов: {s.get('routes', 0)} "
            f"(региональных: {s.get('region_level', 0)}, "
            f"городских: {s.get('city_level', 0)})\n"
            f"Сохранено: {s.get('saved', 0)} — существующие не перезаписаны "
            f"(ручной ввод важнее экспорта)\n"
            "\nЭти ставки будут использоваться в расчёте как источник "
            "«ATI.SU» (замена лицензии «API Средних ставок»)."
        )
    return (f"Выгрузка сохранена\n"
            f"Строк: {s.get('parsed')}, привязано к регионам: {s.get('resolved')}\n"
            f"Период: {s.get('date_min')} — {s.get('date_max')}")


def render_universal_summary(summary: dict) -> str:
    """Детальная сводка универсальной выгрузки (порт on_vat_choice)."""
    lines = [
        "Выгрузка 1С сохранена",
        f"Файл: {summary['filename']} (dataset #{summary['dataset_id']})",
        f"Строк: {summary['parsed']} из {summary['total_rows']} "
        f"(пропущено: {summary['skipped']})",
    ]
    _skip_reasons = {"no_date": "не распознал дату",
                     "no_city": "не распознал город",
                     "no_amount": "не распознал сумму"}
    for reason, samples in (summary.get("skip_samples") or {}).items():
        lines.append(f"⚠ {_skip_reasons.get(reason, reason)} — примеры: "
                     + ", ".join(samples))
    if summary.get("dedup_skipped"):
        lines.append(f"Дубли заказов (уже есть в базе): {summary['dedup_skipped']}")
    lines += [
        f"Период: {summary['date_min']} — {summary['date_max']}",
        f"НДС: {'с НДС' if summary['vat_included'] else 'без НДС'}",
        f"Привязано к регионам ATI: {summary['resolved']} из {summary['parsed']}",
    ]
    if summary.get("unresolved"):
        lines.append(f"⚠ {summary['unresolved']} строк не распознаны (город/регион)")
    if summary.get("top_directions"):
        lines.append("Топ направлений:")
        for d, n in summary["top_directions"][:5]:
            lines.append(f"   • {d}: {n}")
    return "\n".join(lines)


def render_calibration(stats: dict, rules: dict, match: dict) -> str:
    lines = [
        "Калибровка на ваших решениях",
        f"Примеров (маршруты из отчётов): {stats['total']} | "
        f"изменено эталонов: {stats['changed']} "
        f"(повышено {stats['ups']}, снижено {stats['downs']}), "
        f"сохранено: {stats['kept']}",
    ]
    if stats.get("kept_max_abs_dev") is not None:
        lines.append(f"Макс. отклонение среди СОХРАНЁнных: "
                     f"{stats['kept_max_abs_dev']:.0f}% — эталон держится даже "
                     f"при больших отклонениях")
    if stats.get("changed"):
        lines.append(f"Изменений с упоминанием АТИ: "
                     f"{stats.get('changed_with_ati', 0)}/{stats['changed']}")
    lines.append("")
    lines.append(f"Пороги (выведены из данных): повышения ≥ +{rules['up_min_dev']:.0f}%, "
                 f"снижения ≤ −{rules['down_min_dev']:.0f}% с подтверждением АТИ, "
                 f"снижение консервативное — ~{int(rules['down_move_fraction'] * 100)}% "
                 f"разрыва к факту («с запасом»)")
    if match.get("match_pct") is not None:
        lines.append(f"Совпадение правил с решениями: {match['match_pct']}% "
                     f"(совпало {match['tp'] + match['tn']}, ложных {match['fp']}, "
                     f"пропущено {match['fn']})")
    mm = match.get("mismatches") or []
    if mm:
        lines.append("")
        lines.append("Расхождения — решение вне чисел (АТИ-контекст, «с запасом», боковик):")
        for e in mm[:5]:
            pred_s = f"{e['pred']:.0f}" if e["pred"] is not None else "сохранить"
            act_s = f"{e['actual']:.0f}" if e["actual"] is not None else "сохранить"
            lines.append(f"• {e['route']}: откл {e['deviation_pct']:+.0f}%, "
                         f"{e['trips']} поезд. → правило: {pred_s}, решение: {act_s}"
                         + (f". «{e['comment']}»" if e["comment"] else ""))
    lines.append("")
    lines.append("С каждым новым отчётом калибровка уточняется; рекомендации "
                 "по направлениям уже учитывают эти правила.")
    return "\n".join(lines)


def render_sources(svc, lic, datasets, total_ship, reports, manual,
                   rf_factors, rf_meta, top, low) -> str:
    lines = ["Источники данных", ""]
    if lic.get("licensed"):
        usage = lic.get("usage") or {}
        lines.append("ATI «API Средних ставок»: лицензия активна")
        if usage:
            lines.append(f"   лимит: {usage.get('monthly_limit')}, "
                         f"использовано: {usage.get('current_period_usage')}, "
                         f"остаток: {usage.get('remaining_requests')}")
    else:
        lines.append("ATI «API Средних ставок»: лицензия НЕ подключена — "
                     "колонки ATI берутся из ручного ввода.\n   Подключение: "
                     "billing.ati.su, опция 569 (API Средних ставок).")
    lines.append("")
    lines.append(f"Ручные ставки АТИ: {len(manual)} записей")
    if manual:
        latest = max(m["ts"] for m in manual)
        lines.append(f"   последняя: {_fmt_ts(latest)}")
    lines.append("")
    lines.append(f"Недельные отчёты: {len(reports)}")
    for r in reports:
        meta = r.get("meta") or {}
        lines.append(f"   • #{r['id']} {r['filename']} "
                     f"({_fmt_ts(r['uploaded_at'])}, период: {meta.get('period', '—')})")
    lines.append("")
    lines.append(f"Выгрузки 1С: {len(datasets)} файл(ов), {total_ship} строк всего")
    for d in datasets:
        vat = "с НДС" if d.get("vat_included") else "без НДС"
        lines.append(f"   • #{d['id']} {d['filename']} ({vat})")
    if not datasets:
        lines.append("   (пока пусто — загрузите выгрузку из 1С на вкладке «Файлы»)")
    lines.append("")
    if rf_factors:
        lines.append(f"Дорожные коэффициенты по регионам: {len(rf_factors)} "
                     f"(калибровка по {rf_meta.get('orders_used', 0)} заказам "
                     f"с дистанциями из 1С)")
        lines.append("   самые «дорожные»: "
                     + ", ".join(f"{r} {v}" for r, v in top))
        lines.append("   самые «прямые»: "
                     + ", ".join(f"{r} {v}" for r, v in low))
        lines.append("   оценка расстояния без дистанции в файле — среднее "
                     "коэффициентов регионов плеча")
    else:
        lines.append("Дорожные коэффициенты: пока не собраны — мало заказов "
                     "с дистанциями; оценка по глобальному ROAD_FACTOR")
    return "\n".join(lines)