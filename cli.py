#!/usr/bin/env python3
"""CLI для расчёта эталонной ставки без Telegram.

Примеры:
  python3 cli.py "Кировская область" "Ярославская область"
  python3 cli.py "Киров – Ярославль" --set-rate 95
  python3 cli.py "Кировская обл" "Ярославская обл" --file export_1c.xlsx
  python3 cli.py "Киров – Ярославль" --json
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.analytics import run_analytics, today_in_tz
from core.ati_client import AtiClient
from core.config import get_settings
from core.geo import GeoResolver
from core.ingest import ingest_auto
from core.report import format_table_cli
from core.store import Store


def main() -> int:
    ap = argparse.ArgumentParser(description="Эталонная ставка руб/км по направлению")
    ap.add_argument("direction", nargs="?", help='"Откуда – Куда" одним аргументом')
    ap.add_argument("to", nargs="?", help="пункт назначения (если from/to раздельно)")
    ap.add_argument("--file", "-f", help="выгрузка 1С (XLSX/CSV) — загрузить перед расчётом")
    ap.add_argument("--vat-off", action="store_true", help="суммы в файле без НДС")
    ap.add_argument("--set-rate", type=float, help="установленная ставка 1С, руб/км")
    ap.add_argument("--json", action="store_true", help="вывести результат в JSON")
    ap.add_argument("--excel", metavar="PATH",
                    help="сформировать финальный Excel-отчёт в PATH и выйти")
    ap.add_argument("--anomaly", nargs="?", const="incr", default=None,
                    choices=["incr", "all"],
                    help="проверить аномалии заказов vs эталоны и выйти "
                         "(all — полная проверка всех загруженных заказов)")
    args = ap.parse_args()

    from_text = to_text = None
    if args.direction and args.to:
        from_text, to_text = args.direction, args.to
    elif args.direction:
        import re
        # дефис внутри названий городов ("Ростов-на-Дону") не считаем разделителем
        parts = [p.strip() for p in re.split(r"\s*(?:–|—|->|→)\s*|\s+-{1,2}\s+", args.direction) if p.strip()]
        if len(parts) == 2:
            from_text, to_text = parts
        elif not args.excel:
            print('Направление нужно задать как "Откуда – Куда"', file=sys.stderr)
            return 2
    if from_text is None and not args.excel and not args.anomaly:
        ap.print_help()
        return 2

    settings = get_settings()
    if not settings.ati_token:
        print("ВНИМАНИЕ: ATI_SU_ACCESS_TOKEN не задан — ATI-источники недоступны", file=sys.stderr)

    store = Store(settings.db_path)
    client = AtiClient(settings, store)
    geo = GeoResolver(client, settings, store)

    try:
        if args.file:
            data = Path(args.file).read_bytes()
            summary = ingest_auto(data, Path(args.file).name,
                                  vat_included=not args.vat_off, geo=geo, store=store)
            if summary.get("kind") == "1c_workbook":
                print(f"Книга 1С: заказы={summary.get('orders', {}).get('parsed', 0)}, "
                      f"АРМ={summary.get('arm', {}).get('routes', 0)}, "
                      f"заливка={summary.get('bulk', {}).get('routes', 0)}", file=sys.stderr)
            elif "parsed" in summary:
                print(f"Загружено: {summary['parsed']} строк, "
                      f"привязано к регионам: {summary['resolved']}", file=sys.stderr)
            else:
                print(f"Отчёт: {summary['routes_total']} направлений, "
                      f"АТИ из комментариев: {summary['ati_filled']}, "
                      f"кандидатов на пересмотр: {summary['dev_candidates_total']}",
                      file=sys.stderr)

        if args.excel:
            from core.excel_report import build_final_report_xlsx
            data = build_final_report_xlsx(store, settings)
            Path(args.excel).write_bytes(data)
            print(f"Excel-отчёт: {args.excel} ({len(data) // 1024} КБ)", file=sys.stderr)
            return 0

        if args.anomaly:
            from core.anomaly import check_anomalies, format_anomalies
            full = args.anomaly == "all"
            anomalies, checked = check_anomalies(store, settings, full=full)
            print(format_anomalies(anomalies, settings, plain=True))
            print(f"(проверено заказов: {checked}; "
                  f"{'полная проверка' if full else 'свежие загрузки'})",
                  file=sys.stderr)
            return 0

        if from_text is None:
            print("Для расчёта задайте направление", file=sys.stderr)
            return 2

        res = run_analytics(client, geo, store, settings, from_text, to_text,
                            set_rate=args.set_rate, today=today_in_tz(settings),
                            progress=lambda s: print(f"  … {s}", file=sys.stderr))
        if args.json:
            d = res.to_dict()
            print(json.dumps(d, ensure_ascii=False, indent=1, default=str))
        else:
            print(format_table_cli(res, args.set_rate))
        return 0
    finally:
        client.close()
        store.close()


if __name__ == "__main__":
    sys.exit(main())