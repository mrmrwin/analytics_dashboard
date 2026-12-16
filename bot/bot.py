"""Telegram-бот аналитики эталонных ставок (aiogram 3, long polling).

Сценарии:
- текст "Кировская область – Ярославская область" (или /rate ...) — расчёт
  таблицы ставок по направлению;
- загрузка XLSX/CSV выгрузки 1С — бот спрашивает "с НДС / без НДС" и сохраняет
  отгрузки для расчёта фактических средних;
- /setrate "Откуда – Куда" 95 — установить текущую ставку 1С для направления;
- /routes — сохранённые направления;
- /sources — статус источников (лицензия ATI, выгрузки 1С).
"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

from core.analytics import manual_ati_save, run_analytics, today_in_tz
from core.ati_client import AtiClient
from core.ati_file import save_ati_from_file
from core.batch_rate import (MAX_BATCH_ROUTES, SOURCE_COLUMNS,
                             build_directions_xlsx, parse_directions_file)
from core.config import Settings, get_settings
from core.geo import GeoResolver, normalize
from core.ingest import ingest_auto, ingest_file, looks_like_report, needs_vat_choice
from core.llm import LLMClient, LLMIntent
from core.report import format_tg_html, set_rate_label
from core.report_parser import parse_report_xlsx, save_report
from core.store import Store

log = logging.getLogger("ratebot")

# тире/стрелка делят направление даже без пробелов; дефис — только с пробелов,
# чтобы не рвать "Ростов-на-Дону" и "Санкт-Петербург"
SPLIT_RE = re.compile(r"\s*(?:–|—|->|→)\s*|\s+-{1,2}\s+")


class UploadStates(StatesGroup):
    waiting_vat = State()


class AtiStates(StatesGroup):
    """/ati без аргументов ждёт файл со ставками АТИ."""
    waiting_file = State()


class RateStates(StatesGroup):
    """/rate без аргументов ждёт файл со списком направлений."""
    waiting_file = State()


class AppContext:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.store = Store(settings.db_path)
        self.client = AtiClient(settings, self.store)
        self.geo = GeoResolver(self.client, settings, self.store)
        self.llm = LLMClient(settings)


def split_direction(text: str) -> tuple[str, str] | None:
    """'Киров – Ярославль' / 'Киров - Ярославль' -> ('Киров', 'Ярославль')."""
    text = text.strip()
    parts = [p.strip(" .,;") for p in SPLIT_RE.split(text) if p.strip(" .,;")]
    if len(parts) == 2:
        return parts[0], parts[1]
    # пары без разделителя не парсим — слишком рискованно
    return None


def route_key(from_text: str, to_text: str) -> str:
    return f"{normalize(from_text)}|{normalize(to_text)}"


def build_bot(ctx: AppContext) -> tuple[Bot, Dispatcher]:
    s = ctx.settings
    session = AiohttpSession(proxy=s.tg_proxy) if s.tg_proxy else AiohttpSession()
    bot = Bot(token=s.tg_bot_token, session=session)
    dp = Dispatcher(storage=MemoryStorage())

    # ------------------------------------------------------------------ доступ
    @dp.update.outer_middleware()
    async def access_guard(handler, event, data):
        # у Update нет effective_user — берём from_user из конкретного типа апдейта
        user = None
        for attr in ("message", "edited_message", "callback_query",
                     "inline_query", "channel_post"):
            sub = getattr(event, attr, None)
            if sub is not None:
                user = getattr(sub, "from_user", None)
                break
        if s.tg_allowed_users and (not user or user.id not in s.tg_allowed_users):
            msg = getattr(event, "message", None) or getattr(event, "edited_message", None)
            if msg is not None:
                try:
                    await msg.answer(
                        "⛔ Доступ к боту закрыт. Попросите администратора добавить "
                        f"ваш ID ({user.id if user else '?'}) в TG_ALLOWED_USERS.")
                except Exception:
                    log.exception("deny message failed")
            return  # не передаём дальше
        return await handler(event, data)

    # ------------------------------------------------------------------ справка
    @dp.message(CommandStart())
    async def cmd_start(message: Message):
        await message.answer(
            "👋 Привет! Я считаю эталонные ставки руб/км для направления "
            "(фура 20т, тент, с НДС).\n\n"
            "<b>Как пользоваться:</b>\n"
            "1️⃣ Пришли свой недельный отчёт <code>Отклонение_от_Эталонов...xlsx</code> "
            "— я разберу направления, факт, эталоны и сам вытащу ставки АТИ из "
            "твоих комментариев.\n"
            "2️⃣ Пришли выгрузку отгрузок из 1С (XLSX/CSV) — посчитаю факт за "
            "3 мес. и текущий месяц.\n"
            "3️⃣ Пришли направление текстом: <code>Кировская область – Ярославская "
            "область</code> (или /rate Киров – Ярославль). Список направлений — "
            "файлом: /rate и файл с колонками «Откуда|Куда» или строками "
            "«Киров – Ярославль» — верну XLSX с расчётом по каждому.\n"
            "4️⃣ /setrate <code>Киров – Ярославль</code> 95 — установленная ставка 1С.\n"
            "5️⃣ /ati <code>Киров – Ярославль</code> 96.5 97.1 — вручную внеси "
            "ставки АТИ; или просто /ati и пришли файл со ставками "
            "(таблица «Откуда|Куда|Ставка» или отчёт) — ручные ставки "
            "приоритетнее автоматически вытащенных из отчётов.\n\n"
            f"Твой Telegram ID: <code>{message.from_user.id if message.from_user else '?'}</code>\n"
            "Команды: /rate, /setrate, /ati, /report, /excel, /anomaly, "
            "/calibrate, /routes, /sources, /help",
            parse_mode="HTML",
        )

    @dp.message(Command("help"))
    async def cmd_help(message: Message):
        await cmd_start(message)

    # ------------------------------------------------------------------ источники
    @dp.message(Command("sources"))
    async def cmd_sources(message: Message):
        def check():
            from core.road_factors import get_road_factors
            lic = ctx.client.license_status()
            datasets = ctx.store.datasets_list(5)
            total_ship = len(ctx.store.all_shipments())
            reports = ctx.store.reports_list(3)
            manual = ctx.store.manual_ati_list(100)
            rf_factors = get_road_factors(ctx.store)
            rf_meta = ctx.store.meta_get("road_factors") or {}
            return (lic, datasets, total_ship, reports, manual,
                    rf_factors, rf_meta)
        (lic, datasets, total_ship, reports, manual,
         rf_factors, rf_meta) = await asyncio.to_thread(check)
        lines = ["<b>Источники данных</b>", ""]
        if lic.get("licensed"):
            usage = lic.get("usage") or {}
            lines.append("🌐 ATI «API Средних ставок»: <b>лицензия активна</b>")
            if usage:
                lines.append(f"   лимит: {usage.get('monthly_limit')}, "
                             f"использовано: {usage.get('current_period_usage')}, "
                             f"остаток: {usage.get('remaining_requests')}")
        else:
            lines.append("🌐 ATI «API Средних ставок»: <b>лицензия НЕ подключена</b> — "
                         "колонки ATI берутся из ручного ввода.\n   Подключение: "
                         "billing.ati.su, опция 569 (API Средних ставок).")
        lines.append("")
        lines.append(f"✍️ Ручные ставки АТИ: {len(manual)} записей")
        if manual:
            from datetime import datetime
            latest = max(m["ts"] for m in manual)
            lines.append(f"   последняя: {datetime.fromtimestamp(latest).strftime('%d.%m.%Y %H:%M')}")
        lines.append("")
        lines.append(f"📋 Недельные отчёты: {len(reports)}")
        for r in reports:
            from datetime import datetime
            meta = r.get("meta") or {}
            lines.append(f"   • #{r['id']} {r['filename']} "
                         f"({datetime.fromtimestamp(r['uploaded_at']).strftime('%d.%m.%Y')}, "
                         f"период: {meta.get('period', '—')})")
        lines.append("")
        lines.append(f"🗄 Выгрузки 1С: {len(datasets)} файл(ов), {total_ship} строк всего")
        for d in datasets:
            vat = "с НДС" if d.get("vat_included") else "без НДС"
            lines.append(f"   • #{d['id']} {d['filename']} ({vat})")
        if not datasets:
            lines.append("   (пока пусто — пришли файл выгрузки из 1С)")
        lines.append("")
        if rf_factors:
            top = sorted(rf_factors.items(), key=lambda kv: -kv[1])[:3]
            low = sorted(rf_factors.items(), key=lambda kv: kv[1])[:3]
            lines.append(f"🛣 Дорожные коэффициенты по регионам: {len(rf_factors)} "
                         f"(калибровка по {rf_meta.get('orders_used', 0)} заказам "
                         f"с дистанциями из 1С)")
            lines.append("   самые «дорожные»: "
                         + ", ".join(f"{r} {v}" for r, v in top))
            lines.append("   самые «прямые»: "
                         + ", ".join(f"{r} {v}" for r, v in low))
            lines.append("   оценка расстояния без дистанции в файле — среднее "
                         "коэффициентов регионов плеча")
        else:
            lines.append("🛣 Дорожные коэффициенты: пока не собраны — мало заказов "
                         "с дистанциями; оценка по глобальному ROAD_FACTOR")
        await message.answer("\n".join(lines), parse_mode="HTML")

    # ------------------------------------------------------------------ ручной АТИ
    @dp.message(Command("ati"))
    async def cmd_ati(message: Message, command: CommandObject, state: FSMContext):
        args = (command.args or "").strip()
        if not args:
            # без аргументов — ждём файл со ставками
            await state.set_state(AtiStates.waiting_file)
            await message.answer(
                "Пришли <b>файл со ставками АТИ</b> — запишу их как РУЧНЫЕ "
                "(они приоритетнее автоматически вытащенных из отчётов):\n"
                "• простая таблица: <code>Откуда | Куда | Ставка</code> "
                "(опционально «Регион отправления/прибытия», «Расстояние», «Дата»), XLSX/CSV;\n"
                "• недельный отчёт «Отклонение_от_Эталонов» — возьму ставки "
                "из твоих комментариев.\n\n"
                "Или введи вручную: <code>/ati Киров – Ярославль 96.5 97.1 "
                "[комментарий]</code>",
                parse_mode="HTML")
            return
        m = re.match(
            r"^(.+?)\s+(?:–|—|->|→|-)\s+(.+?)\s+(\d+(?:[.,]\d+)?)\s*(\d+(?:[.,]\d+)?)?\s*(.*)$",
            args)
        if not m:
            await message.answer(
                "Формат: /ati <b>Киров – Ярославль</b> 96.5 97.1 [комментарий]\n"
                "Где 96.5 — ставка область-область, 97.1 — город-город (вторую "
                "можно не указывать). Бери значения с сайта ATI.SU.\n"
                "Или просто пришли файл со ставками — /ati без аргументов.",
                parse_mode="HTML")
            return
        from_text, to_text, r1, r2, comment = m.groups()

        def save():
            fp = ctx.geo.resolve(from_text)
            tp = ctx.geo.resolve(to_text)
            keys = manual_ati_save(
                ctx.store, fp, tp,
                region_rate=float(r1.replace(",", ".")),
                city_rate=float(r2.replace(",", ".")) if r2 else None,
                comment=comment or "ручной ввод",
                source="manual")
            return fp, tp, keys
        try:
            fp, tp, keys = await asyncio.to_thread(save)
        except Exception as exc:
            log.exception("ati save failed")
            await message.answer(f"⚠️ Ошибка: {exc}")
            return
        from core.geo import normalize as _norm

        def _pt_label(p):
            if p.city_name and p.region_name and p.city_name != p.region_name:
                return f"{p.city_name} ({p.region_name})"
            return p.city_name or p.region_name or p.query

        lines = [
            "✅ <b>Ставки АТИ сохранены</b>",
            f"{from_text} – {to_text}",
        ]
        # «Ленинградская область» резолвится в столицу — показываем, что именно
        # запомнил бот, иначе два разных направления выглядят одинаково
        if _norm(from_text) != _norm(fp.city_name or "") or \
           _norm(to_text) != _norm(tp.city_name or ""):
            lines.append(f"Распознано как: {_pt_label(fp)} → {_pt_label(tp)}")
        if keys:
            r_rate = float(r1.replace(",", "."))
            lines.append(f"обл-обл: <b>{r_rate}</b> руб/км" +
                         (f", город-город: <b>{r2}</b> руб/км" if r2 else ""))
        if comment:
            lines.append(f"💬 {comment[:150]}")
        lines.append("Ручные ставки приоритетнее автоматически извлечённых "
                     "из отчётов; в расчёте используются, пока не подключена "
                     "лицензия API «Средние ставки».")
        await message.answer("\n".join(lines), parse_mode="HTML")

    # ------------------------------------------------------------------ отчёт
    def format_report_summary(s: dict) -> str:
        lines = [
            "📋 <b>Недельный отчёт разобран</b>",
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
            lines.append(f"⚠️ <b>Кандидаты на пересмотр эталона</b> "
                         f"(|откл| ≥ порога, всего {s['dev_candidates_total']}):")
            for c in dc:
                lines.append(
                    f"• {c['route']}: факт <b>{c['actual_rate']:.0f}</b> vs эталон "
                    f"<b>{c['etalon_rate']:.0f}</b> руб/км "
                    f"({c['deviation_pct']:+.0f}%, {c['trips']} поезд.)")
        lines.append("")
        lines.append("Детали по направлению: пришли текст «Откуда – Куда» или /rate")
        return "\n".join(lines)

    def format_ingest_summary(s: dict) -> str:
        """Ответ на приём файла книги 1С или экспорта ставок АТИ."""
        kind = s.get("kind")
        if kind == "1c_workbook":
            o = s.get("orders") or {}
            lines = [
                "✅ <b>Книга 1С разобрана</b>",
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
            lines.append("/excel — скачать черновик недельного отчёта по этим данным")
            return "\n".join(lines)
        if kind == "ati_export":
            return (
                "🌐 <b>Распознан экспорт ставок АТИ</b>\n"
                f"Файл: {s.get('filename')}\n"
                f"Маршрутов: {s.get('routes', 0)} "
                f"(региональных: {s.get('region_level', 0)}, "
                f"городских: {s.get('city_level', 0)})\n"
                f"Сохранено: {s.get('saved', 0)} — существующие не перезаписаны "
                f"(ручной /ati важнее экспорта)\n"
                "\nЭти ставки будут использоваться в расчёте как источник "
                "«ATI.SU» (замена лицензии «API Средних ставок»).\n"
                "Если что-то распознано неверно — пришли файл, подстрою парсер."
            )
        # универсальная выгрузка (на случай, если дошли сюда)
        return (f"✅ <b>Выгрузка сохранена</b>\n"
                f"Строк: {s.get('parsed')}, привязано к регионам: {s.get('resolved')}\n"
                f"Период: {s.get('date_min')} — {s.get('date_max')}")

    # ------------------------------------------------------------------ Excel-отчёт
    @dp.message(Command("excel"))
    async def cmd_excel(message: Message):
        from aiogram.types import BufferedInputFile
        await message.answer("⏳ Собираю финальный отчёт…")

        def build():
            from core.excel_report import build_final_report_xlsx
            return build_final_report_xlsx(ctx.store, ctx.settings)
        try:
            data = await asyncio.to_thread(build)
        except Exception as exc:
            await message.answer(f"⚠️ {exc}")
            return
        from datetime import date as _date
        fname = f"Отклонение_от_Эталонов_черновик_{_date.today():%Y.%m.%d}.xlsx"
        await message.answer_document(
            BufferedInputFile(data, filename=fname),
            caption="Черновик недельного отчёта в твоём формате:\n"
                    "«Форма_1» — маршруты с заказами за период: факт, эталон, "
                    "отклонение, автокомментарий по калибровке и предложение "
                    "нового эталона;\n"
                    "«Аналитика» — все маршруты АРМ с рекомендациями;\n"
                    "«Заливка» — формат загрузки эталонов в 1С (руб/км без НДС + с НДС)")

    @dp.message(Command("report"))
    async def cmd_report(message: Message):
        def latest():
            r = ctx.store.report_latest()
            return r
        rep = await asyncio.to_thread(latest)
        if not rep:
            await message.answer("Отчётов ещё нет — пришли файл «Отклонение_от_Эталонов...xlsx»")
            return
        meta = rep.get("meta") or {}
        routes = rep.get("routes") or []
        from datetime import datetime
        lines = [
            "📋 <b>Последний отчёт</b>",
            f"#{rep['id']} {rep['filename']}",
            f"Загружен: {datetime.fromtimestamp(rep['uploaded_at']).strftime('%d.%m.%Y %H:%M')}",
            f"Период: {meta.get('period', '—')} | эталон на: {meta.get('etalon_month', '—')}",
            f"Направлений: {len(routes)}",
        ]
        devs = [r for r in routes if r.get("deviation") is not None]
        devs.sort(key=lambda r: -abs(r["deviation"]))
        if devs:
            lines.append("")
            lines.append("Топ-5 отклонений факта от эталона:")
            for r in devs[:5]:
                lines.append(
                    f"• {r.get('from_city')} → {r.get('to_city')}: "
                    f"{(r['deviation'] or 0)*100:+.1f}% "
                    f"(факт {r.get('actual_rate') and round(r['actual_rate'],1)} vs "
                    f"эталон {r.get('etalon_rate') and round(r['etalon_rate'])})")
        await message.answer("\n".join(lines), parse_mode="HTML")

    # ------------------------------------------------------------------ калибровка
    @dp.message(Command("calibrate"))
    async def cmd_calibrate(message: Message):
        await message.answer("⏳ Считаю калибровку по вашим решениям в отчётах…")

        def run():
            from core.calibration import (collect_examples, decision_stats,
                                          replay_match, suggest_rules)
            examples = collect_examples(ctx.store)
            stats = decision_stats(examples)
            rules = suggest_rules(stats, ctx.settings)
            match = replay_match(examples, rules)
            return stats, rules, match
        try:
            stats, rules, match = await asyncio.to_thread(run)
        except Exception as exc:
            log.exception("calibrate failed")
            await message.answer(f"⚠️ Ошибка: {exc}")
            return
        if not stats.get("total"):
            await message.answer(
                "Пока не на чем калиброваться: нет загруженных недельных отчётов "
                "«Отклонение_от_Эталонов». Пришли отчёт — и я выучу твои правила "
                "изменения эталонов.")
            return
        lines = [
            "🎯 <b>Калибровка на твоих решениях</b>",
            f"Примеров (маршруты из отчётов): <b>{stats['total']}</b> | "
            f"изменено эталонов: <b>{stats['changed']}</b> "
            f"(повышено {stats['ups']}, снижено {stats['downs']}), "
            f"сохранено: {stats['kept']}",
        ]
        if stats.get("kept_max_abs_dev") is not None:
            lines.append(f"Макс. отклонение среди СОХРАНЁнных: "
                         f"{stats['kept_max_abs_dev']:.0f}% — эталон держится даже при больших отклонениях")
        if stats.get("changed"):
            lines.append(f"Изменений с упоминанием АТИ: "
                         f"{stats.get('changed_with_ati', 0)}/{stats['changed']}")
        lines.append("")
        lines.append(f"Твои пороги (выведены из данных): повышения ≥ <b>+{rules['up_min_dev']:.0f}%</b>, "
                     f"снижения ≤ <b>−{rules['down_min_dev']:.0f}%</b> с подтверждением АТИ, "
                     f"снижение консервативное — ~{int(rules['down_move_fraction']*100)}% "
                     f"разрыва к факту («с запасом»)")
        if match.get("match_pct") is not None:
            lines.append(f"Совпадение правил с твоими решениями: <b>{match['match_pct']}%</b> "
                         f"(совпало {match['tp']+match['tn']}, ложных {match['fp']}, "
                         f"пропущено {match['fn']})")
        mm = match.get("mismatches") or []
        if mm:
            lines.append("")
            lines.append("Расхождения — твоё решение вне чисел (АТИ-контекст, «с запасом», боковик):")
            for e, pred, act in mm[:5]:
                pred_s = f"{pred:.0f}" if pred is not None else "сохранить"
                act_s = f"{act:.0f}" if act is not None else "сохранить"
                cmt = (e.comment or "").replace("\n", " ")[:70]
                lines.append(f"• {e.route}: откл {e.deviation_pct:+.0f}%, "
                             f"{e.trips} поезд. → правило: {pred_s}, ты: {act_s}"
                             + (f". «{cmt}»" if cmt else ""))
        lines.append("")
        lines.append("<i>С каждым новым отчётом калибровка уточняется; рекомендации "
                     "по направлениям уже учитывают эти правила.</i>")
        await message.answer("\n".join(lines), parse_mode="HTML")

    # ------------------------------------------------------------------ аномалии
    @dp.message(Command("anomaly"))
    async def cmd_anomaly(message: Message, command: CommandObject):
        args = (command.args or "").strip().lower()
        full = args in ("all", "все", "полный", "полная")
        await message.answer("⏳ Проверяю заказы против эталонов (АРМ/заливка)…")

        def run():
            from core.anomaly import check_anomalies, format_anomalies
            anomalies, checked = check_anomalies(ctx.store, ctx.settings, full=full)
            text = format_anomalies(anomalies, ctx.settings)
            return text, len(anomalies), checked, full
        try:
            text, n, checked, was_full = await asyncio.to_thread(run)
        except Exception as exc:
            log.exception("anomaly check failed")
            await message.answer(f"⚠️ Ошибка проверки: {exc}")
            return
        note = ("Проверены ВСЕ загруженные заказы." if was_full else
                f"Проверено заказов из свежих загрузок: {checked}. "
                "Полная проверка всех загруженных: /anomaly all")
        await message.answer(f"{text}\n\n<i>{note}</i>", parse_mode="HTML")

    # ------------------------------------------------------------------ установка ставки
    @dp.message(Command("setrate"))
    async def cmd_setrate(message: Message, command: CommandObject):
        args = (command.args or "").strip()
        m = re.match(r"^(.+?)\s+(?:–|—|->|→|-)\s+(.+?)\s+(\d+(?:[.,]\d+)?)\s*$", args)
        if not m:
            await message.answer(
                "Формат: /setrate <b>Киров – Ярославль</b> 95\n"
                "Где 95 — установленная ставка руб/км в 1С.", parse_mode="HTML")
            return
        from_text, to_text, rate_s = m.groups()
        rate = float(rate_s.replace(",", "."))

        def save():
            fp = ctx.geo.resolve(from_text)
            tp = ctx.geo.resolve(to_text)
            ctx.store.route_set(route_key(from_text, to_text), {
                "from_text": fp.label(), "to_text": tp.label(),
                "from_query": from_text, "to_query": to_text,
                "from_region_id": fp.region_id, "to_region_id": tp.region_id,
                "from_city_id": fp.city_id, "to_city_id": tp.city_id,
                "set_rate": rate,
            })
        await asyncio.to_thread(save)
        await message.answer(
            f"✅ Ставка 1С для направления {from_text} – {to_text}: "
            f"<b>{rate:.0f} руб/км</b>", parse_mode="HTML")

    @dp.message(Command("routes"))
    async def cmd_routes(message: Message):
        def lst():
            return ctx.store.routes_list()
        rows = await asyncio.to_thread(lst)
        if not rows:
            await message.answer("Сохранённых направлений нет. Задай ставку: /setrate Киров – Ярославль 95")
            return
        lines = ["<b>Сохранённые направления</b>", ""]
        for key, payload, ts in rows:
            lines.append(f"• {payload.get('from_text')} – {payload.get('to_text')}: "
                         f"ставка 1С {set_rate_label(payload.get('set_rate'))}")
        await message.answer("\n".join(lines), parse_mode="HTML")

    # ------------------------------------------------------------------ расчёт
    async def do_analyze(message: Message, from_text: str, to_text: str):
        key = route_key(from_text, to_text)

        def get_rate():
            r = ctx.store.route_get(key)
            return r.get("set_rate") if r else None
        set_rate = await asyncio.to_thread(get_rate)

        # прогресс-индикатор: одно сообщение, которое обновляется по этапам
        prog: dict = {"stage": "", "done": False}
        wait_msg = await message.answer("⏳ Запускаю расчёт…")

        async def finish(text: str, parse_mode: str = "HTML"):
            """Заменяет прогресс-сообщение результатом (fallback — новое сообщение)."""
            try:
                await wait_msg.edit_text(text, parse_mode=parse_mode,
                                         disable_web_page_preview=True)
            except Exception:
                try:
                    await message.answer(text, parse_mode=parse_mode,
                                         disable_web_page_preview=True)
                except Exception:
                    log.exception("final answer failed")

        def on_stage(stage: str):
            prog["stage"] = stage

        def run():
            try:
                return run_analytics(ctx.client, ctx.geo, ctx.store, ctx.settings,
                                     from_text, to_text, set_rate=set_rate,
                                     today=today_in_tz(ctx.settings),
                                     progress=on_stage)
            except Exception as exc:
                log.exception("analytics failed")
                prog["error"] = exc
                return None
            finally:
                prog["done"] = True

        task = asyncio.create_task(asyncio.to_thread(run))
        # опрос этапов раз в секунду: безопасно для flood-limit Telegram,
        # порядок изменений гарантирован одним worker-потоком
        shown = ""
        while not prog["done"]:
            st = prog["stage"]
            if st and st != shown:
                try:
                    await wait_msg.edit_text(f"⏳ {st}")
                    shown = st
                except Exception:
                    pass
            await asyncio.sleep(1.0)
        res = await task
        if res is None:
            await finish(f"⚠️ Ошибка расчёта: {prog.get('error')}")
            return

        # сохраняем направление с последней-setrate- ставкой
        def remember():
            existing = ctx.store.route_get(key) or {}
            existing.setdefault("from_query", from_text)
            existing.setdefault("to_query", to_text)
            existing["from_text"] = res.from_point.label() if res.from_point else from_text
            existing["to_text"] = res.to_point.label() if res.to_point else to_text
            existing.setdefault("set_rate", set_rate)
            ctx.store.route_set(key, existing)
        await asyncio.to_thread(remember)

        # неоднозначность — показать варианты и попросить уточнить
        amb = [p for p in (res.from_point, res.to_point)
               if p and (p.ambiguous or not p.ok) and p.candidates]
        if amb:
            lines = ["🤔 Не уверен, что понял направление. Уточни точное название:", ""]
            for p in amb:
                lines.append(f"<b>{p.query}</b>:")
                for c in p.candidates[:5]:
                    lines.append(f"   • {c.get('name')} — {c.get('address') or c.get('region')}")
            lines.append("")
            lines.append("Например: <code>Киров, Кировская область – Ярославль, Ярославская область</code>")
            await finish("\n".join(lines))
            return

        await finish(format_tg_html(res, set_rate))

    @dp.message(Command("rate"))
    async def cmd_rate(message: Message, command: CommandObject, state: FSMContext):
        args = (command.args or "").strip()
        if not args:
            # без аргументов — ждём файл со списком направлений
            await state.set_state(RateStates.waiting_file)
            await message.answer(
                "Формат: /rate <b>Кировская область – Ярославская область</b>.\n"
                "Или пришли <b>файл со списком направлений</b> — посчитаю все и "
                "пришлю XLSX-файлом:\n"
                "• таблица с колонками <code>Откуда | Куда</code> (синонимы: "
                "пункт/город/адрес отгрузки, погрузка, получатель…), XLSX/CSV;\n"
                "• строки вида <code>Киров – Ярославль</code> в любой ячейке.",
                parse_mode="HTML")
            return
        d = split_direction(args)
        if not d:
            await message.answer(
                "Формат: /rate <b>Кировская область – Ярославская область</b>. "
                "Или пришли файл со списком направлений — /rate и файл.",
                parse_mode="HTML")
            return
        await do_analyze(message, *d)

    # ------------------------------------------------- пакетный /rate: файл -> XLSX
    async def _doc_bytes(message: Message) -> bytes:
        tg_file = await message.bot.get_file(message.document.file_id)
        return await asyncio.to_thread(_download_bytes, message.bot,
                                       tg_file.file_path)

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
                        str(c.get("name") or "") for c in p.candidates[:4]))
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

    async def run_batch(message: Message, bio: bytes, name: str):
        await message.answer(f"📥 Файл <b>{name}</b> — читаю направления…",
                             parse_mode="HTML")
        try:
            pairs, fsummary = await asyncio.to_thread(
                parse_directions_file, bio, name)
        except Exception as exc:
            log.exception("directions file failed")
            await message.answer(f"⚠️ {exc}")
            return
        total = len(pairs)
        wait = await message.answer(
            f"⏳ Направлений: {total} — считаю по каждому…")
        rows = []
        for i, (f_text, t_text) in enumerate(pairs, 1):
            def one(f=f_text, t=t_text):
                r = ctx.store.route_get(route_key(f, t))
                set_rate = r.get("set_rate") if r else None
                try:
                    return (run_analytics(ctx.client, ctx.geo, ctx.store,
                                          ctx.settings, f, t, set_rate=set_rate,
                                          today=today_in_tz(ctx.settings)), None)
                except Exception as exc:
                    log.exception("batch analytics failed: %s -> %s", f, t)
                    return None, exc
            res, exc = await asyncio.to_thread(one)
            rows.append(_batch_row(i, f_text, t_text, res, exc))
            if i % 5 == 0 or i == total:
                try:
                    await wait.edit_text(f"⏳ Посчитано {i} из {total}…")
                except Exception:
                    pass
        ok = sum(1 for r in rows if r["status"] == "ок")
        err = sum(1 for r in rows if r["status"] == "ошибка")
        unr = sum(1 for r in rows if r["status"] == "уточнить")
        from datetime import date as _date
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
            "Дата расчёта": _date.today().isoformat(),
        }
        xlsx = await asyncio.to_thread(build_directions_xlsx, rows, meta)
        from aiogram.types import BufferedInputFile
        fname = f"Расчёт_направлений_{_date.today():%Y.%m.%d}.xlsx"
        summary_txt = f"✅ Посчитано {ok} из {total}"
        if err:
            summary_txt += f", ошибок {err}"
        if unr:
            summary_txt += f", уточнить {unr}"
        if fsummary["capped"]:
            summary_txt += f"; файл длиннее {MAX_BATCH_ROUTES} — взял первые"
        if fsummary["skipped_samples"]:
            summary_txt += "; пропущенные строки — в листе «Итоги»"
        await message.answer_document(
            BufferedInputFile(xlsx, filename=fname), caption=summary_txt)

    @dp.message(F.document & F.caption & F.caption.startswith("/rate"))
    async def cmd_rate_document(message: Message):
        try:
            bio = await _doc_bytes(message)
        except Exception:
            log.exception("batch doc download failed")
            await message.answer("⚠️ Не удалось скачать файл из Telegram.")
            return
        await run_batch(message, bio, message.document.file_name or "file.xlsx")

    # ------------------------------------------------------------------ LLM-роутер
    async def route_intent(message: Message, p: LLMIntent) -> bool:
        """Маршрутизирует интент, разобранный локальной LLM, по хендлерам команд."""
        if p.intent == "rate":
            if not p.from_text or not p.to_text:
                await message.answer(
                    "Какое направление? Например: <code>Кировская область – Республика Марий Эл</code>",
                    parse_mode="HTML")
                return True
            await do_analyze(message, p.from_text, p.to_text)
            return True
        if p.intent == "set_rate":
            if not p.from_text or not p.to_text or p.rate_value is None:
                await message.answer(
                    "Формат: /setrate <b>Киров – Ярославль</b> 95", parse_mode="HTML")
                return True
            await cmd_setrate(message, CommandObject(
                command="setrate", args=f"{p.from_text} – {p.to_text} {p.rate_value:g}"))
            return True
        if p.intent == "set_ati":
            if not p.from_text or not p.to_text or p.rate_value is None:
                await message.answer(
                    "Формат: /ati <b>Киров – Ярославль</b> 96.5 97.1 [комментарий]",
                    parse_mode="HTML")
                return True
            args = f"{p.from_text} – {p.to_text} {p.rate_value:g}"
            if p.city_rate is not None:
                args += f" {p.city_rate:g}"
            if p.comment:
                args += f" {p.comment}"
            await cmd_ati(message, CommandObject(command="ati", args=args))
            return True
        if p.intent == "report_summary":
            await cmd_report(message)
            return True
        if p.intent == "sources":
            await cmd_sources(message)
            return True
        if p.intent == "routes":
            await cmd_routes(message)
            return True
        if p.intent == "help":
            await cmd_start(message)
            return True
        return False

    @dp.message(F.text & ~F.text.startswith("/"))
    async def on_text(message: Message):
        text = (message.text or "").strip()
        # быстрый путь: направление через тире — без LLM, мгновенно
        d = split_direction(text)
        if d:
            await do_analyze(message, *d)
            return
        # свободный текст — через локальную LLM (если включена)
        if ctx.llm.enabled:
            wait = None
            try:
                wait = await message.answer("🤔 Разбираюсь…")
            except Exception:
                pass
            parsed = await asyncio.to_thread(ctx.llm.parse, text)
            if wait is not None:
                try:
                    await wait.delete()
                except Exception:
                    pass
            if parsed and parsed.intent != "unknown":
                log.info("LLM intent=%s conf=%.2f from=%r to=%r text=%r",
                         parsed.intent, parsed.confidence,
                         parsed.from_text, parsed.to_text, text[:80])
                if await route_intent(message, parsed):
                    return
            else:
                log.info("LLM parse: %s", parsed.raw[:200] if parsed else "недоступна/пусто")
        await message.answer(
            "Не совсем понял 🤔 Попробуй так:\n"
            "• направление через тире: <code>Киров – Ярославль</code>\n"
            "• или свободным текстом: «посчитай ставку из Кирова в Ярославль»\n"
            "• отчёт/выгрузку 1С — файлом\n"
            "• /help — все команды", parse_mode="HTML")

    # ------------------------------------------------------------------ загрузка 1С
    pending_uploads: dict[int, dict] = {}

    @dp.message(F.document)
    async def on_document(message: Message, state: FSMContext):
        doc = message.document
        name = doc.file_name or "upload.xlsx"
        if not name.lower().endswith((".xlsx", ".xlsm", ".csv", ".txt")):
            await message.answer("Пришли XLSX или CSV выгрузку из 1С.")
            return
        tg_file = await message.bot.get_file(doc.file_id)
        bio = await asyncio.to_thread(_download_bytes, message.bot, tg_file.file_path)
        if not bio:
            await message.answer("⚠️ Не удалось скачать файл из Telegram.")
            return

        # /ati без аргументов — ждём файл со ставками АТИ
        if (await state.get_state()) == AtiStates.waiting_file:
            await state.clear()
            await message.answer(f"📥 Файл «{name}» — записываю ставки АТИ…")

            def do_ati_file():
                return save_ati_from_file(ctx.store, bio, name)
            try:
                result = await asyncio.to_thread(do_ati_file)
            except Exception as exc:
                log.exception("ati file failed")
                await message.answer(f"⚠️ {exc}")
                return
            kind_txt = ("из комментариев отчёта" if result["kind"] == "report_comments"
                        else "из таблицы «Откуда/Куда/Ставка»")
            await message.answer(
                f"✅ <b>Записано ставок АТИ: {result['saved']}</b> ({kind_txt}, файл «{name}»)"
                + (f"; пропущено строк: {result['skipped']}" if result.get("skipped") else "")
                + "\nИсточник — ручной: приоритетнее автоматически вытащенных "
                  "из отчётов и участвует в рекомендациях.",
                parse_mode="HTML")
            return

        # /rate без аргументов — ждём файл со списком направлений
        if (await state.get_state()) == RateStates.waiting_file:
            await state.clear()
            await run_batch(message, bio, name)
            return

        # недельный отчёт аналитика — обрабатываем сразу, без вопроса про НДС
        if looks_like_report(bio, name):
            await message.answer("📋 Это похоже на недельный отчёт «Отклонение_от_Эталонов» — разбираю…")

            def do_report():
                report = parse_report_xlsx(bio, name)
                if not report.routes:
                    raise ValueError("в отчёте нет строк направлений")
                return save_report(ctx.store, report)
            try:
                summary = await asyncio.to_thread(do_report)
            except Exception as exc:
                log.exception("report parse failed")
                await message.answer(
                    f"⚠️ Не смог разобрать отчёт: {exc}\n"
                    "Если это выгрузка отгрузок — пришли её ещё раз, обработаю как выгрузку 1С.")
                return
            await message.answer(format_report_summary(summary), parse_mode="HTML")
            return

        # книга 1С / экспорт ставок АТИ — обрабатываем сразу, вопрос про НДС не нужен
        if not needs_vat_choice(bio, name):
            await message.answer(f"📥 Файл <b>{name}</b> — разбираю…",
                                 parse_mode="HTML")

            def do_ingest_auto():
                return ingest_auto(bio, name, True, ctx.geo, ctx.store)
            try:
                summary = await asyncio.to_thread(do_ingest_auto)
            except Exception as exc:
                log.exception("ingest_auto failed")
                await message.answer(f"⚠️ Не смог разобрать файл: {exc}")
                return
            await message.answer(format_ingest_summary(summary), parse_mode="HTML")
            return

        pending_uploads[message.chat.id] = {"name": name, "data": bio}
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="С НДС", callback_data="vat:in"),
            InlineKeyboardButton(text="Без НДС", callback_data="vat:out"),
        ]])
        await message.answer(
            f"Файл <b>{name}</b> получен ({len(bio)//1024} КБ).\n"
            "Суммы в выгрузке — <b>с НДС или без НДС</b>?",
            parse_mode="HTML", reply_markup=kb)
        await state.set_state(UploadStates.waiting_vat)

    @dp.callback_query(F.data.startswith("vat:"))
    async def on_vat_choice(callback: CallbackQuery, state: FSMContext):
        chat_id = callback.message.chat.id
        pending = pending_uploads.pop(chat_id, None)
        if not pending:
            await callback.answer("Файл устарел, пришли его ещё раз.")
            await state.clear()
            return
        vat_included = callback.data == "vat:in"
        await callback.answer("Принято, парсю…")
        await state.clear()

        def do_ingest():
            return ingest_file(pending["data"], pending["name"], vat_included,
                               ctx.geo, ctx.store)
        try:
            summary = await asyncio.to_thread(do_ingest)
        except Exception as exc:
            log.exception("ingest failed")
            await callback.message.answer(f"⚠️ Не смог разобрать файл: {exc}")
            return
        lines = [
            "✅ <b>Выгрузка 1С сохранена</b>",
            f"Файл: {summary['filename']} (dataset #{summary['dataset_id']})",
            f"Строк: {summary['parsed']} из {summary['total_rows']} "
            f"(пропущено: {summary['skipped']})",
        ]
        _skip_reasons = {"no_date": "не распознал дату",
                         "no_city": "не распознал город",
                         "no_amount": "не распознал сумму"}
        for reason, samples in (summary.get("skip_samples") or {}).items():
            lines.append(f"⚠️ {_skip_reasons.get(reason, reason)} — примеры: "
                         + ", ".join(samples))
        if summary.get("dedup_skipped"):
            lines.append(f"♻️ Дубли заказов (уже есть в базе): "
                         f"{summary['dedup_skipped']}")
        lines += [
            f"Период: {summary['date_min']} — {summary['date_max']}",
            f"НДС: {'с НДС' if summary['vat_included'] else 'без НДС'}",
            f"Привязано к регионам ATI: {summary['resolved']} из {summary['parsed']}",
        ]
        if summary.get("unresolved"):
            lines.append(f"⚠️ {summary['unresolved']} строк не распознаны (город/регион)")
        if summary.get("top_directions"):
            lines.append("Топ направлений:")
            for d, n in summary["top_directions"][:5]:
                lines.append(f"   • {d}: {n}")
        await callback.message.answer("\n".join(lines), parse_mode="HTML")

    return bot, dp


def _download_bytes(bot: Bot, file_path: str) -> bytes | None:
    """Синхронное скачивание файла из Telegram (вызывается в thread)."""
    import httpx
    url = f"https://api.telegram.org/file/bot{bot.token}/{file_path}"
    try:
        with httpx.Client(timeout=120) as http:
            r = http.get(url)
            if r.status_code == 200:
                return r.content
    except Exception:
        log.exception("download failed")
    return None


async def anomaly_worker(bot: Bot, ctx: "AppContext") -> None:
    """Ежедневная проверка аномалий: заказы vs эталоны (АРМ/заливка).

    Срабатывает в settings.anomaly_hour по settings.timezone; шлёт алерт
    пользователям из TG_ALLOWED_USERS, если аномалии найдены.
    """
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from core.anomaly import check_anomalies, format_anomalies

    s = ctx.settings
    try:
        tz = ZoneInfo(s.timezone)
    except Exception:
        tz = ZoneInfo("Europe/Moscow")
    while True:
        now = datetime.now(tz)
        target = now.replace(hour=s.anomaly_hour, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        wait_s = (target - now).total_seconds()
        log.info("anomaly check через %.0f мин (в %s, порог ±%.0f%%)",
                 wait_s / 60, target.strftime("%d.%m %H:%M"), s.anomaly_threshold_pct)
        await asyncio.sleep(wait_s)
        try:
            def run():
                return check_anomalies(ctx.store, s)
            anomalies, checked = await asyncio.to_thread(run)
            log.info("anomaly check: %d аномалий из %d проверенных заказов",
                     len(anomalies), checked)
            if anomalies and s.tg_allowed_users:
                text = format_anomalies(anomalies, s)
                for uid in s.tg_allowed_users:
                    try:
                        await bot.send_message(uid, text, parse_mode="HTML")
                    except Exception as exc:
                        log.warning("anomaly alert to %s не отправлен: %s", uid, exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("anomaly check failed")


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    settings = get_settings()
    if not settings.tg_bot_token:
        print("TG_BOT_TOKEN не задан (см. .env.example)", file=sys.stderr)
        sys.exit(1)
    ctx = AppContext(settings)

    # статус лицензии — в лог при старте
    def lic():
        return ctx.client.license_status()
    lic_status = await asyncio.to_thread(lic)
    log.info("ATI average_rates license: %s", "active" if lic_status.get("licensed")
             else "NOT connected (column ATI will be n/d)")
    if settings.tg_proxy:
        log.info("Telegram proxy: %s", settings.tg_proxy)
    if not settings.tg_allowed_users:
        log.warning("TG_ALLOWED_USERS пуст — бот доступен всем, кто найдёт его по токену")
    if ctx.llm.enabled:
        log.info("LLM: %s (model=%s) — свободный текст будет разбирать локальная модель",
                 settings.llm_base_url, settings.llm_model or "(default)")
    else:
        log.info("LLM выключена — свободный текст не разбирается (LLM_ENABLED=1 в .env)")

    bot, dp = build_bot(ctx)
    anomaly_task = None
    if settings.anomaly_enabled:
        anomaly_task = asyncio.create_task(anomaly_worker(bot, ctx))
        log.info("аномалии: ежедневная проверка в %02d:00 (%s), порог ±%.0f%%",
                 settings.anomaly_hour, settings.timezone, settings.anomaly_threshold_pct)
    else:
        log.info("аномалии: выключены (ANOMALY_ENABLED=0)")
    log.info("starting polling…")
    try:
        # устойчивый polling: при сетевых сбоях (недоступный api.telegram.org,
        # смена сети) повторяем подключение вместо падения контейнера
        while True:
            try:
                await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
                break
            except Exception as exc:
                log.warning("polling error: %s — повтор через 10 с", exc)
                await asyncio.sleep(10)
    finally:
        if anomaly_task:
            anomaly_task.cancel()
        ctx.client.close()
        ctx.llm.close()
        ctx.store.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass