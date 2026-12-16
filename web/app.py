"""FastAPI-приложение: веб-интерфейс аналитики ставок для Битрикс24.

Запуск: python -m web (HOST/PORT из окружения, по умолчанию 0.0.0.0:8050).
Ядро инициализируется один раз в lifespan; фоновая задача аномалий —
аналог anomaly_worker Telegram-бота, доставка алертов через webhook Битрикс24.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.middleware.base import BaseHTTPMiddleware

from core.anomaly import check_anomalies, format_anomalies
from core.ati_client import AtiError
from core.config import get_settings
from core.source_1c import ParseError

from . import b24
from .context import AppContext
from .jobs import JobManager, PendingUploads
from .routes_api import router as api_router
from .routes_ui import router as ui_router
from .services import Services

log = logging.getLogger("ratebot.web")

_WEB_DIR = Path(__file__).resolve().parent


# ---------------------------------------------------------------------- фон: аномалии
async def _anomaly_worker(ctx: AppContext) -> None:
    """Ежедневная проверка аномалий в settings.anomaly_hour по settings.timezone.

    Порт anomaly_worker из Telegram-бота: инкрементальный check_anomalies;
    доставка алертов — в чат Битрикс24 (webhook), если алерты не настроены —
    только лог.
    """
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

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
            anomalies, checked = await asyncio.to_thread(check_anomalies, ctx.store, s)
            log.info("anomaly check: %d аномалий из %d проверенных заказов",
                     len(anomalies), checked)
            if anomalies and b24.alerts_configured():
                text = format_anomalies(anomalies, s, plain=True)
                await asyncio.to_thread(b24.send_alert, text)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("anomaly check failed")


# ---------------------------------------------------------------------- доступ (Битрикс24)
class AccessMiddleware(BaseHTTPMiddleware):
    """Whitelist пользователей портала (B24_ALLOWED_USERS).

    Пустой список = открытая интранет-доступность (семантика TG_ALLOWED_USERS).
    При заданном whitelistе user_id берётся из query-параметра (портал передаёт
    его размещению при открытии из меню) или заголовка X-User-Id.
    """

    async def dispatch(self, request: Request, call_next):
        allowed = b24.allowed_users()
        path = request.url.path
        if allowed and not path.startswith("/static"):
            user_id = b24.extract_user_id(
                request.query_params.get("user_id"),
                request.headers.get("x-user-id"))
            if not b24.check_access(user_id, allowed):
                if path.startswith("/api/"):
                    return JSONResponse(
                        {"detail": "Доступ закрыт: откройте приложение из меню Битрикс24."},
                        status_code=403)
                return HTMLResponse(_DENIED_PAGE, status_code=403)
        return await call_next(request)


_DENIED_PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<title>Доступ закрыт</title>
<body style="font-family:system-ui;display:grid;place-items:center;height:100vh;margin:0">
<div style="max-width:420px;text-align:center">
<h2>⛔ Доступ закрыт</h2>
<p>Откройте приложение из меню Битрикс24 — портал передаёт ваш ID автоматически.</p>
<p style="color:#666">Если ошибка повторяется, попросите администратора добавить ваш
ID пользователей портала в B24_ALLOWED_USERS.</p>
</div></html>"""


# ---------------------------------------------------------------------- lifespan
@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    ctx = AppContext(settings)
    app.state.ctx = ctx
    app.state.services = Services(ctx, PendingUploads())
    app.state.jobs = JobManager()

    try:
        lic = await asyncio.to_thread(ctx.client.license_status)
        log.info("ATI average_rates license: %s", "active" if lic.get("licensed")
                 else "NOT connected (колонки ATI — из ручного ввода)")
    except Exception:
        log.warning("license_status недоступен при старте (продолжаем без него)")
    if not b24.allowed_users():
        log.warning("B24_ALLOWED_USERS пуст — приложение доступно всем в интранете")
    if not b24.alerts_configured():
        log.info("B24-алерты не настроены (B24_WEBHOOK_URL/B24_ALERT_CHAT_ID) — "
                 "аномалии только в лог")

    task = None
    if settings.anomaly_enabled:
        task = asyncio.create_task(_anomaly_worker(ctx))
        log.info("аномалии: ежедневная проверка в %02d:00 (%s), порог ±%.0f%%",
                 settings.anomaly_hour, settings.timezone, settings.anomaly_threshold_pct)
    else:
        log.info("аномалии: выключены (ANOMALY_ENABLED=0)")
    try:
        yield
    finally:
        if task:
            task.cancel()
        app.state.jobs.shutdown()
        ctx.close()


# ---------------------------------------------------------------------- фабрика
def create_app() -> FastAPI:
    app = FastAPI(title="Аналитика эталонных ставок", lifespan=lifespan)

    app.add_middleware(AccessMiddleware)
    app.include_router(api_router)
    app.include_router(ui_router)
    app.mount("/static", StaticFiles(directory=str(_WEB_DIR / "static")),
              name="static")
    app.state.templates = Jinja2Templates(directory=str(_WEB_DIR / "templates"))

    @app.exception_handler(ParseError)
    async def _parse_error(request: Request, exc: ParseError):
        return JSONResponse({"detail": f"Не смог разобрать файл: {exc}"},
                            status_code=422)

    @app.exception_handler(ValidationError)
    async def _pydantic_error(request: Request, exc: ValidationError):
        # ValidationError — подкласс ValueError; регистрируем явно, чтобы
        # битое тело запроса не превращалось в 400 с текстом pydantic
        return JSONResponse({"detail": "Некорректные данные запроса"},
                            status_code=422)

    @app.exception_handler(ValueError)
    async def _value_error(request: Request, exc: ValueError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(AtiError)
    async def _ati_error(request: Request, exc: AtiError):
        # AtiLicenseRequired/AtiNoData — подклассы AtiError, ловятся здесь же
        return JSONResponse({"detail": f"ATI: {exc}"}, status_code=502)

    return app