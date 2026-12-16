#!/usr/bin/env python3
"""Генерирует тестовую выгрузку отгрузок 1С (XLSX + CSV) для примера
Кировская обл. – Ярославская обл. (фура 20т, тент).

Ставки вокруг 83 руб/км — как в примере из ТЗ.
Запуск:  python3 scripts/make_sample_1c.py [--out data/]
"""

import argparse
import random
from datetime import date, timedelta
from pathlib import Path

random.seed(42)

# города Кировской области (откуда) и Ярославской области (куда)
FROM_CITIES = ["г. Киров", "г. Кирово-Чепецк", "г. Кирс", "п. Кумены", "г. Вятские Поляны"]
TO_CITIES = ["г. Ярославль", "г. Рыбинск", "г. Тутаев", "г. Переславль-Залесский"]
BASE_RUB_PER_KM = 83.0
DISTANCES = {  # приблизительные дорожные расстояния, км
    ("г. Киров", "г. Ярославль"): 620,
    ("г. Киров", "г. Рыбинск"): 640,
    ("г. Киров", "г. Тутаев"): 600,
    ("г. Киров", "г. Переславль-Залесский"): 560,
    ("г. Кирово-Чепецк", "г. Ярославль"): 640,
    ("г. Кирово-Чепецк", "г. Рыбинск"): 660,
    ("г. Кирс", "г. Ярославль"): 700,
    ("п. Кумены", "г. Ярославль"): 610,
    ("г. Вятские Поляны", "г. Ярославль"): 650,
}
DEFAULT_DISTANCE = 620


def gen_rows(today: date):
    rows = []
    d = today - timedelta(days=95)
    while d <= today:
        # 1-3 отгрузки в день с вероятностью
        for _ in range(random.choices([0, 1, 2, 3], weights=[10, 50, 30, 10])[0]):
            f = random.choice(FROM_CITIES)
            t = random.choice(TO_CITIES)
            km = DISTANCES.get((f, t), DEFAULT_DISTANCE)
            rate = BASE_RUB_PER_KM * random.uniform(0.92, 1.08)
            amount = round(km * rate, 2)
            order_type = random.choices(
                ["БХИ", "Экспедирование", "Сборный груз"], weights=[70, 25, 5])[0]
            rows.append([d.strftime("%d.%m.%Y"), order_type, f, t, amount, km, 20])
        d += timedelta(days=1)
    return rows


HEADER = ["Дата", "Вид заказа", "Откуда", "Куда", "Сумма, руб", "Пробег, км", "Вес, т"]


def write_xlsx(path: Path, rows):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Заказы на ТС"
    ws.append(["Отчет по фактическим отгрузкам (УАТ — Заказы на ТС)"])
    ws.append([])
    ws.append(HEADER)
    for r in rows:
        ws.append(r)
    wb.save(path)


def write_csv(path: Path, rows):
    import csv
    with open(path, "w", encoding="cp1251", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(HEADER)
        for r in rows:
            w.writerow(r)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "data"))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    today = date.today()
    rows = gen_rows(today)
    xlsx = out / "sample_1c.xlsx"
    csv_path = out / "sample_1c.csv"
    write_xlsx(xlsx, rows)
    write_csv(csv_path, rows)
    print(f"OK: {xlsx} ({len(rows)} строк), {csv_path}")


if __name__ == "__main__":
    main()