"""Приём выгрузки 1С: парсинг + гео-резолвинг строк + сохранение в хранилище."""

from __future__ import annotations

from dataclasses import asdict
from typing import Optional

from .geo import GeoResolver, city_key, match_region
from .report_parser import parse_report_xlsx, save_report
from .source_1c import ParseError, parse_file
from .sources_1c_wb import looks_like_1c_workbook, parse_1c_workbook
from .store import Store


def resolve_order_regions(shipments: list, geo: Optional[GeoResolver]) -> int:
    """Проставляет region_id заказам из их региональных колонок файла 1С.

    match_region работает офлайн; region_id берётся из кэша центров регионов
    (сеть дёргается только на новые центры, кэшируются на 30 дней).
    """
    if geo is None:
        return 0
    resolved = 0
    for s in shipments:
        for side in ("from", "to"):
            rname = getattr(s, f"{side}_region_name", None)
            attr = f"{side}_region_id"
            if getattr(s, attr) is None and rname:
                canon = match_region(rname)
                if canon:
                    center = geo.region_center_point(canon)
                    if center and center.region_id:
                        setattr(s, attr, center.region_id)
                        resolved += 1
    return resolved


def save_1c_workbook(store: Store, parsed: dict, vat_included: bool = True,
                     geo: Optional[GeoResolver] = None) -> dict:
    """Сохраняет разобранные части книги 1С: заказы, АРМ, заливку эталонов."""
    summary: dict = {"kind": "1c_workbook", "filename": parsed.get("filename", ""),
                     "sheets": parsed.get("sheets", [])}

    # 1) заказы → в datasets (те же Shipment, что и из универсального парсера).
    #   Дедупликация по номеру заказа («Заказ на ТС.Номер», УЛТИ…): повторная
    #   загрузка того же/пересекающегося периода не задваивает факт.
    orders = parsed.get("orders") or []
    if orders:
        existing_numbers = store.dataset_existing_order_numbers()
        seen: set = set()
        dedup_skipped = 0
        unique_orders = []
        for s in orders:
            if s.order_number:
                if s.order_number in existing_numbers or s.order_number in seen:
                    dedup_skipped += 1
                    continue
                seen.add(s.order_number)
            unique_orders.append(s)
        os_ = parsed.get("orders_summary") or {}
        os_["parsed"] = len(unique_orders)
        os_["dedup_skipped"] = dedup_skipped
        if unique_orders:
            os_["regions_resolved"] = resolve_order_regions(unique_orders, geo)
            store.dataset_add(parsed.get("filename", "1c_orders"), True,
                              {**os_, "source": "1c_orders"},
                              [asdict(s) for s in unique_orders])
        else:
            os_["note"] = "все заказы уже загружены ранее — датасет не добавлен"
        summary["orders"] = os_

    # 2) АРМ → arm_routes (полный снапшот)
    arm = parsed.get("arm") or []
    if arm:
        for r in arm:
            r["key"] = f"{city_key(r['from_city'])}|{city_key(r['to_city'])}"
        n = store.arm_replace_all(arm)
        summary["arm"] = {"routes": n, **(parsed.get("arm_summary") or {})}

    # 3) заливка эталонов → bulk_etalons
    bulk = parsed.get("bulk") or []
    if bulk:
        for r in bulk:
            r["key"] = f"{city_key(r['from_city'])}|{city_key(r['to_city'])}"
        n = store.bulk_replace_all(bulk)
        summary["bulk"] = {"routes": n, **(parsed.get("bulk_summary") or {})}

    if not (orders or arm or bulk):
        raise ValueError("в книге 1С не найдено ни заказов, ни АРМ, ни заливки")
    return summary


def looks_like_report(data: bytes, filename: str) -> bool:
    """Быстрая проверка: это недельный отчёт «Отклонение_от_Эталонов» или выгрузка отгрузок."""
    name = (filename or "").lower()
    if not name.endswith((".xlsx", ".xlsm")):
        return False
    try:
        import openpyxl
        import io
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
        names = [n.lower() for n in wb.sheetnames]
        wb.close()
        if any("форма_1" in n for n in names):
            return True
    except Exception:
        pass
    return "отклонение" in name or "эталон" in name


def is_ati_export(data: bytes, filename: str = "") -> bool:
    """Файл — экспорт ставок АТИ.SU (откуда/куда/ставка)?"""
    from .ati_export import detect_ati_export
    from .source_1c import read_table
    try:
        rows = read_table(data, filename)
        return detect_ati_export(rows) is not None
    except Exception:
        return False


def needs_vat_choice(data: bytes, filename: str = "") -> bool:
    """Вопрос «с НДС / без НДС» нужен только универсальной выгрузке отгрузок.

    Отчёт, книга 1С и экспорт АТИ обрабатываются без него.
    """
    if looks_like_report(data, filename):
        return False
    if looks_like_1c_workbook(data, filename):
        return False
    if is_ati_export(data, filename):
        return False
    return True


def ingest_auto(data: bytes, filename: str, vat_included: bool,
                geo: GeoResolver, store: Store) -> dict:
    """Определяет формат файла и принимает его.

    Приоритет: книга 1С (Заказ/АРМ/Заливка) → недельный отчёт аналитика
    (Форма_1) → экспорт ставок АТИ → универсальная выгрузка отгрузок.
    """
    if looks_like_1c_workbook(data, filename):
        try:
            parsed = parse_1c_workbook(data, filename)
            return save_1c_workbook(store, parsed, vat_included, geo=geo)
        except (ValueError, RuntimeError):
            pass  # не книга 1С — пробуем другие форматы
    if looks_like_report(data, filename):
        try:
            report = parse_report_xlsx(data, filename)
            if report.routes:
                return save_report(store, report)
        except (ValueError, RuntimeError):
            pass  # файл похож на отчёт, но не парсится — пробуем как выгрузку
    if is_ati_export(data, filename):
        try:
            from .ati_export import detect_ati_export, parse_ati_export, save_ati_export
            from .source_1c import read_table
            rows = read_table(data, filename)
            colmap = detect_ati_export(rows)
            if colmap is not None:
                entries, psummary = parse_ati_export(rows, colmap)
                if entries:
                    result = save_ati_export(store, entries, filename)
                    result["parsed"] = psummary["rows"]
                    result["skipped_rows"] = psummary["skipped"]
                    return result
        except Exception:
            pass  # не парсится как экспорт АТИ — пробуем универсальный парсер
    return ingest_file(data, filename, vat_included, geo, store)


def ingest_file(data: bytes, filename: str, vat_included: bool,
                geo: GeoResolver, store: Store) -> dict:
    """Парсит файл, разрешает города/регионы строк, сохраняет выгрузку.

    Возвращает summary + resolved-статистику + топ направлений.
    """
    shipments, summary = parse_file(data, filename, vat_included=vat_included)

    # дедуп по номеру заказа («Заказ на ТС.Номер», УЛТИ…) — как в
    # save_1c_workbook: повторная/пересекающаяся выгрузка не задваивает факт
    existing_numbers = store.dataset_existing_order_numbers()
    seen_numbers: set = set()
    dedup_skipped = 0
    unique: list = []
    for s in shipments:
        if s.order_number:
            if s.order_number in existing_numbers or s.order_number in seen_numbers:
                dedup_skipped += 1
                continue
            seen_numbers.add(s.order_number)
        unique.append(s)
    shipments = unique
    summary["dedup_skipped"] = dedup_skipped
    summary["parsed"] = len(shipments)
    if not shipments:
        raise ParseError(
            f"все заказы ({dedup_skipped} шт.) уже есть в базе — датасет "
            "не добавлялся; если это новая выгрузка, проверь колонку "
            "«Заказ на ТС.Номер»")

    resolved = 0
    direction_counts: dict[str, int] = {}
    for s in shipments:
        pf = geo.resolve(s.from_text)
        s.from_city_id, s.from_region_id = pf.city_id, pf.region_id
        s.from_lat, s.from_lon = pf.lat, pf.lon
        pt = geo.resolve(s.to_text)
        s.to_city_id, s.to_region_id = pt.city_id, pt.region_id
        s.to_lat, s.to_lon = pt.lat, pt.lon
        # имена регионов — для калибровки дорожных коэффициентов
        # (core/road_factors.py); из файла они могут не приходить
        s.from_region_name = s.from_region_name or pf.region_name
        s.to_region_name = s.to_region_name or pt.region_name
        if s.distance_km is None and s.from_lat is not None and s.to_lat is not None:
            d = geo.distance_km(pf, pt)
            if d:
                s.distance_km = d
                s.distance_estimated = True
        if s.from_region_id is not None and s.to_region_id is not None:
            resolved += 1
            key = f"{pf.region_name or pf.city_name or s.from_text} → " \
                  f"{pt.region_name or pt.city_name or s.to_text}"
            direction_counts[key] = direction_counts.get(key, 0) + 1

    summary["resolved"] = resolved
    summary["unresolved"] = len(shipments) - resolved
    summary["top_directions"] = sorted(direction_counts.items(),
                                       key=lambda kv: -kv[1])[:10]
    summary["vat_included"] = vat_included

    dataset_id = store.dataset_add(filename, vat_included, summary,
                                   [asdict(s) for s in shipments])
    summary["dataset_id"] = dataset_id
    return summary