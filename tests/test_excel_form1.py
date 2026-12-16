"""Тесты листа «Форма_1» — черновика недельного отчёта в формате аналитика."""

import io
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

openpyxl = pytest.importorskip("openpyxl")

from core.config import Settings
from core.excel_report import build_final_report_xlsx, collect_route_facts
from core.geo import city_key
from core.models import Shipment
from core.store import Store


def _settings(**kw):
    defaults = dict(tg_bot_token="", ati_token="")
    defaults.update(kw)
    return Settings(**defaults)


def _shipment(num, amount, km=644, date="2026-12-02", vat_incl=True,
              from_text="Пермь г", to_text="Стерлитамак г",
              from_region="Пермский край", to_region="Республика Башкортостан",
              order_type="БХИ"):
    return Shipment(
        date=date, from_text=from_text, to_text=to_text,
        from_region_name=from_region, to_region_name=to_region,
        amount_rub=amount, distance_km=km, order_type=order_type,
        vat_included=vat_incl, order_number=num, vat_rate_row=0.22,
    )


def _arm_route(calc_vat=100.0, km_total=644.0):
    return {
        "key": f"{city_key('Пермь г')}|{city_key('Стерлитамак г')}",
        "from_fd": "ПФО", "from_region": "Пермский край", "from_city": "Пермь г",
        "to_fd": "ПФО", "to_region": "Республика Башкортостан", "to_city": "Стерлитамак г",
        "km_total": km_total, "calc_vat": calc_vat, "etalon_date": "2026-11-20",
        "overpost_km": 0, "overbuy_km": 0, "km": km_total,
    }


def _build(store) -> bytes:
    return build_final_report_xlsx(store, _settings())


def _find_row(wb, needle: str) -> int:
    ws = wb["Форма_1"]
    for r in range(1, ws.max_row + 1):
        for c in range(1, ws.max_column + 1):
            if needle in str(ws.cell(row=r, column=c).value or ""):
                return r
    raise AssertionError(f"не найдено: {needle}")


def _data_row(wb, from_city_sub: str) -> dict:
    ws = wb["Форма_1"]
    hdr_row = _find_row(wb, "Кол-во поездок")
    hdr = [ws.cell(row=hdr_row, column=c).value for c in range(1, ws.max_column + 1)]
    for r in range(hdr_row + 1, ws.max_row + 1):
        vals = [ws.cell(row=r, column=c).value for c in range(1, ws.max_column + 1)]
        row = dict(zip([h for h in hdr if h], vals))
        if from_city_sub in str(row.get("Город отправления") or ""):
            return row
    raise AssertionError(f"маршрут не найден: {from_city_sub}")


# ---------------------------------------------------------------------- collect
def test_collect_route_facts(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    store.dataset_add("t.xlsx", True, {}, [
        asdict(_shipment("УЛТИ1", 64400, date="2026-12-01")),
        asdict(_shipment("УЛТИ2", 80000, date="2026-12-02")),
        asdict(_shipment("УЛТИ3", 999999, date="2020-01-01")),   # вне окна — игнор
    ])
    rows, window = collect_route_facts(store, _settings())
    assert window is not None
    assert len(rows) == 1
    p = rows[0]
    assert p["trips"] == 2
    assert abs(p["amount_vat"] - 144400) < 1
    assert abs(p["km"] - 1288) < 1
    assert p["last_date"] == "2026-12-02"
    store.close()


# ---------------------------------------------------------------------- Forma_1
def test_form1_hold_case(tmp_path):
    """Отклонение +12% < порога → «без изменений», без предложения."""
    store = Store(str(tmp_path / "t.sqlite3"))
    store.dataset_add("t.xlsx", True, {}, [
        asdict(_shipment("УЛТИ1", 64400)),    # 100 руб/км
        asdict(_shipment("УЛТИ2", 72100)),    # 112 руб/км -> итог ~106 (+6%)
    ])
    store.arm_replace_all([_arm_route(100.0)])
    store.manual_ati_set("n:пермский край|республика башкортостан",
                         {"region_rate": 105.0, "source": "manual"})
    data = _build(store)
    wb = openpyxl.load_workbook(io.BytesIO(data))
    assert wb.sheetnames[0] == "Форма_1"
    row = _data_row(wb, "Пермь")
    assert row["Кол-во поездок"] == 2
    assert row["Руб/км"] == 100
    assert abs(row["Руб/км2"] - 106.0) < 0.5
    comment = str(row["Комментарии Аналитика"])
    assert "На АТИ 105" in comment
    assert "без изменений" in comment or "допуску" in comment
    assert row["Руб/км. (новый эталон)"] is None
    wb.close()
    store.close()


def test_form1_raise_proposal(tmp_path):
    """Отклонение ≥ +17.4% → предложение raise до round(факта)."""
    store = Store(str(tmp_path / "t.sqlite3"))
    store.dataset_add("t.xlsx", True, {}, [
        asdict(_shipment("УЛТИ1", 80000)),    # 124.2 руб/км vs эталон 100 = +24%
    ])
    store.arm_replace_all([_arm_route(100.0)])
    store.manual_ati_set("n:пермский край|республика башкортостан",
                         {"region_rate": 120.0, "source": "manual"})
    data = _build(store)
    wb = openpyxl.load_workbook(io.BytesIO(data))
    row = _data_row(wb, "Пермь")
    assert row["Руб/км. (новый эталон)"] == 124     # round(124.2)
    assert row["Руб. (новый эталон)"] == 124 * 644
    comment = str(row["Комментарии Аналитика"])
    assert "повышаю по факту" in comment
    assert "калибровка" in comment
    wb.close()
    store.close()


def test_form1_conservative_lower(tmp_path):
    """Отклонение ≤ −20% и АТИ≈факт → предложение снизить на ~1/3 разрыва."""
    store = Store(str(tmp_path / "t.sqlite3"))
    # факт 70 руб/км при эталоне 100 → −30%
    store.dataset_add("t.xlsx", True, {}, [asdict(_shipment("УЛТИ1", 45080))])
    store.arm_replace_all([_arm_route(100.0)])
    store.manual_ati_set("n:пермский край|республика башкортостан",
                         {"region_rate": 71.0, "source": "manual"})
    data = _build(store)
    wb = openpyxl.load_workbook(io.BytesIO(data))
    row = _data_row(wb, "Пермь")
    # 100 − 0.34×(100−70) = 89.8 → 90
    assert row["Руб/км. (новый эталон)"] == 90
    comment = str(row["Комментарии Аналитика"])
    assert "консервативно" in comment or "с запасом" in comment
    wb.close()
    store.close()


def test_form1_no_ati_observe(tmp_path):
    """Большое отрицательное отклонение без АТИ → «понаблюдаем», без предложения."""
    store = Store(str(tmp_path / "t.sqlite3"))
    store.dataset_add("t.xlsx", True, {}, [asdict(_shipment("УЛТИ1", 45080))])
    store.arm_replace_all([_arm_route(100.0)])
    data = _build(store)
    wb = openpyxl.load_workbook(io.BytesIO(data))
    row = _data_row(wb, "Пермь")
    assert row["Руб/км. (новый эталон)"] is None
    assert "понаблюдаем" in str(row["Комментарии Аналитика"])
    wb.close()
    store.close()


def test_form1_title_and_groups(tmp_path):
    store = Store(str(tmp_path / "t.sqlite3"))
    store.dataset_add("t.xlsx", True, {}, [asdict(_shipment("УЛТИ1", 64400))])
    store.arm_replace_all([_arm_route(100.0)])
    data = _build(store)
    wb = openpyxl.load_workbook(io.BytesIO(data))
    ws = wb["Форма_1"]
    assert "Отклонение среднего факта за" in str(ws["A1"].value)
    assert "черновик" in str(ws["A1"].value)
    assert ws.freeze_panes.startswith("A")
    wb.close()
    store.close()


def test_build_without_arm_but_with_orders(tmp_path):
    """Без АРМ, но с заказами — черновик Форма_1 всё равно строится."""
    store = Store(str(tmp_path / "t.sqlite3"))
    store.dataset_add("t.xlsx", True, {}, [asdict(_shipment("УЛТИ1", 64400))])
    data = _build(store)
    wb = openpyxl.load_workbook(io.BytesIO(data))
    assert wb.sheetnames == ["Форма_1"]
    row = _data_row(wb, "Пермь")
    assert row["Руб/км"] is None       # нет эталона в АРМ
    assert "Эталона в АРМ нет" in str(row["Комментарии Аналитика"])
    wb.close()
    store.close()