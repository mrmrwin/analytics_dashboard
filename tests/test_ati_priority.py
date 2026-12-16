"""Приоритет ставок АТИ: ручные/файловые всегда побеждают извлечённые из отчётов.

Регрессия бага 10.12.2026: /rate «Ленинградская область – Московская область»
показывал ставку 105.0, автовытащенную из комментария «Отклонение_от_Эталонов»,
хотя аналитик вручную вносил свежую 106.8 (под другими ключами). Поиск брал
ПЕРВЫЙ найденный ключ вместо приоритета по источнику.
"""

import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import openpyxl
import pytest

from core.analytics import manual_ati_keys, manual_ati_sources
from core.ati_file import save_ati_from_file
from core.config import Settings
from core.excel_report import _arm_ati_rate
from core.models import ResolvedPoint
from core.store import Store

from tests.test_report_parser import ROW_MURYOGINO, make_report_xlsx


def _store(tmp_path):
    return Store(str(tmp_path / "t.sqlite3"))


def _settings():
    return Settings(tg_bot_token="", ati_token="")


# ---------------------------------------------------------------------- lookup
def test_manual_beats_report_even_if_older(tmp_path):
    """Ручная запись старше отчётной — но всё равно побеждает (приоритет > свежести)."""
    store = _store(tmp_path)
    store.manual_ati_set("n:ручной|ключ", {
        "region_rate": 106.8, "source": "manual", "saved_at": "2026-12-10T15:05:00"})
    store.manual_ati_set("n:из|отчёта", {
        "region_rate": 105.0, "source": "report:Отклонение.xlsx", "saved_at": "2026-12-09T18:01:00"})
    found = store.manual_ati_lookup(["n:из|отчёта", "n:ручной|ключ"])
    assert found is not None
    assert found[0]["region_rate"] == 106.8
    assert found[0]["source"] == "manual"
    store.close()


def test_same_priority_newer_wins(tmp_path):
    import time as _time
    store = _store(tmp_path)
    store.manual_ati_set("n:старый|ключ", {"region_rate": 10.0, "source": "manual"})
    _time.sleep(1.1)  # ts в базе — целые секунды; без паузы записи «сливаются»
    store.manual_ati_set("n:новый|ключ", {"region_rate": 20.0, "source": "manual"})
    found = store.manual_ati_lookup(["n:старый|ключ", "n:новый|ключ"])
    assert found[0]["region_rate"] == 20.0  # свежее
    store.close()


def test_report_only_still_works(tmp_path):
    store = _store(tmp_path)
    store.manual_ati_set("n:a|b", {"region_rate": 105.0, "source": "report:x.xlsx"})
    found = store.manual_ati_lookup(["n:a|b"])
    assert found[0]["region_rate"] == 105.0
    store.close()


# ---------------------------------------------------------------------- ключи запроса
def test_keys_keep_query_region_identity():
    """«Ленинградская область» резолвится в столицу (СПб) — но ключ запроса
    должен сохранять региональную идентичность (иначе Лен.обл-МО и
    Питер-Москва перезаписывали друг друга под одними ключами)."""
    from_p = ResolvedPoint(query="Ленинградская область", region_id=39,
                           region_name="Санкт-Петербург", city_id=1,
                           city_name="Санкт-Петербург")
    to_p = ResolvedPoint(query="Московская область", region_id=1,
                         region_name="Москва", city_id=3611, city_name="Москва")
    keys = manual_ati_keys(from_p, to_p)
    assert "n:ленинградская область|московская область" in keys


# ---------------------------------------------------------------------- excel
def test_arm_ati_rate_priority(tmp_path):
    """Excel-лист «Аналитика»: ручная ставка города побеждает отчётную регионов."""
    store = _store(tmp_path)
    arm = {"from_region": "Ленинградская область", "to_region": "Московская область",
           "from_city": "Гатчина г", "to_city": "Москва г"}
    store.manual_ati_set("n:ленинградская область|московская область",
                         {"region_rate": 105.0, "source": "report:отчёт.xlsx"})
    assert _arm_ati_rate(store, arm) == 105.0  # пока есть только отчётная
    store.manual_ati_set("n:гатчина г|москва г",
                         {"region_rate": 106.8, "source": "manual"})
    assert _arm_ati_rate(store, arm) == 106.8  # ручная победила
    store.close()


def test_form1_comment_ati_priority(tmp_path):
    """Лист «Форма_1» (автокомментарий «На АТИ …»): отчётная 105 под
    регион-ключом не должна заслонять ручную 106.8 под городским ключом."""
    from core.excel_report import _manual_ati_for
    from core.geo import city_key

    store = _store(tmp_path)
    store.manual_ati_set("n:ленинградская область|московская область",
                         {"region_rate": 105.0, "source": "report:отчёт.xlsx"})
    assert _manual_ati_for(store, "Ленинградская область", "Московская область",
                           "Санкт-Петербург", "Москва") == 105.0  # только отчёт
    store.manual_ati_set(f"n:{city_key('Санкт-Петербург')}|{city_key('Москва')}",
                         {"region_rate": 106.8, "source": "manual"})
    assert _manual_ati_for(store, "Ленинградская область", "Московская область",
                           "Санкт-Петербург", "Москва") == 106.8  # ручная победила
    store.close()


def test_ati_export_overrides_report_keeps_manual(tmp_path):
    """Экспорт АТИ, присланный обычным файлом: перезаписывает отчётные записи,
    но не трогает явные ручные (/ati, ati_file)."""
    from core.ati_export import save_ati_export
    from core.geo import normalize

    store = _store(tmp_path)
    rkey = f"n:{normalize('Кировская область')}|{normalize('Республика Марий Эл')}"
    store.manual_ati_set(rkey, {"region_rate": 99.0, "source": "report:отчёт.xlsx"})
    entries = [{"from_region": "Кировская область", "to_region": "Республика Марий Эл",
                "from_text": "Киров", "to_text": "Йошкар-Ола", "rate": 108.0}]
    res = save_ati_export(store, entries, "ставки_ати.xlsx")
    assert res["saved"] == 1
    got = store.manual_ati_get(rkey)
    assert got[0]["source"] == "ati_export"   # отчётная перезаписана экспортом
    assert got[0]["region_rate"] == 108.0
    # повторный импорт не затирает уже явную запись
    res2 = save_ati_export(store, entries, "ставки_ати_2.xlsx")
    assert res2["saved"] == 0
    assert store.manual_ati_get(rkey)[0]["region_rate"] == 108.0
    store.close()


# ---------------------------------------------------------------------- файл /ati
def test_save_ati_from_report_file(tmp_path):
    """Отчёт, присланный в /ati: ставки из комментариев → source='manual',
    ПЕРЕЗАПИСЫвают прежние (в т.ч. отчётные) записи."""
    store = _store(tmp_path)
    # старая отчётная запись под тем же ключом
    store.manual_ati_set("n:кировская область|республика марий эл",
                         {"region_rate": 99.0, "source": "report:старый.xlsx"})
    data = make_report_xlsx([ROW_MURYOGINO])
    result = save_ati_from_file(store, data, "Отклонение_от_Эталонов.xlsx")
    assert result["kind"] == "report_comments"
    assert result["saved"] >= 1
    got = store.manual_ati_get("n:кировская область|республика марий эл")
    assert got[0]["source"] == "manual"          # перезаписано файлом
    assert got[0]["region_rate"] == 106.0        # «На АТИ обл-обл 106 руб/км»
    store.close()


def test_report_without_ati_comments_rejected(tmp_path):
    """Баг 14.12.2026: отчёт без АТИ-комментариев, присланный в /ati, падал
    в парсер простой таблицы и писал эталоны (колонка «Руб/км») как ручные
    ставки АТИ (172 направления). Теперь отчёт — авторитетный формат:
    отказ с понятным сообщением, в manual_ati ничего не пишется."""
    store = _store(tmp_path)
    row = list(ROW_MURYOGINO)
    row[22] = None  # комментариев аналитика (и ставок АТИ в них) нет
    data = make_report_xlsx([row])
    with pytest.raises(ValueError, match="нет ставок АТИ"):
        save_ati_from_file(store, data, "Отклонение_от_Эталонов.xlsx")
    # эталон 142 из колонки «Руб/км» НЕ стал ставкой АТИ
    assert store.manual_ati_lookup(["n:кировская область|республика марий эл"]) is None
    store.close()


def test_save_ati_from_table_file(tmp_path):
    """Простая таблица «Откуда|Куда|Ставка» → source='manual', ставка в оба слота."""
    store = _store(tmp_path)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Откуда", "Куда", "Ставка, руб/км", "Расстояние, км"])
    ws.append(["Ростов-на-Дону", "Ульяновск", 96.5, 1341])
    ws.append(["Пермь", "Казань", "88,90", 644])
    buf = io.BytesIO()
    wb.save(buf)
    result = save_ati_from_file(store, buf.getvalue(), "ставки.xlsx")
    assert result["kind"] == "table"
    assert result["saved"] == 2
    got = store.manual_ati_get("n:ростов-на-дону|ульяновск")
    assert got[0]["source"] == "manual"
    assert got[0]["region_rate"] == 96.5
    assert got[0]["city_rate"] == 96.5           # одно число → в оба слота
    got2 = store.manual_ati_get("n:пермь|казань")
    assert got2[0]["region_rate"] == 88.9        # запятая-разделитель
    store.close()


def test_save_ati_from_garbage_file(tmp_path):
    store = _store(tmp_path)
    wb = openpyxl.Workbook()
    wb.active.append(["№", "Наименование", "Ед."])
    wb.active.append([1, "Что-то", "шт"])
    buf = io.BytesIO()
    wb.save(buf)
    with pytest.raises(ValueError):
        save_ati_from_file(store, buf.getvalue(), "мусор.xlsx")
    store.close()


# ---------------------------------------------------------------------- слоты аналитики
def test_manual_ati_sources_prefers_manual(tmp_path):
    """Сквозной кейс: отчётная 105 под регион-ключом, ручная 106.8 под
    ключом запроса — в слоты попадает РУЧНАЯ (баг пользователя)."""
    store = _store(tmp_path)
    store.manual_ati_set("n:ленинградская область|московская область",
                         {"region_rate": 105.0, "source": "report:отчёт.xlsx"})
    store.manual_ati_set("n:санкт-петербург|москва",
                         {"region_rate": 106.8, "city_rate": 106.1,
                          "source": "manual", "saved_at": "2026-12-10T15:05:00"})
    from_p = ResolvedPoint(query="Ленинградская область", region_id=39,
                           region_name="Санкт-Петербург", city_id=1,
                           city_name="Санкт-Петербург")
    to_p = ResolvedPoint(query="Московская область", region_id=1,
                         region_name="Москва", city_id=3611, city_name="Москва")
    sources = {}
    manual_ati_sources(store, _settings(), sources, from_p, to_p, [])
    assert sources["ati_region"].rub_per_km == 106.8
    assert sources["ati_city"].rub_per_km == 106.1
    assert "ручной ввод" in (sources["ati_region"].note or "") or \
           "внесено" in (sources["ati_region"].note or "")
    store.close()