"""Интеграция с коробочным Битрикс24: доступ и доставка алертов.

Настройка через переменные окружения (.env):
  B24_ALLOWED_USERS  — id пользователей портала через запятую; пусто =
                       приложение доступно всем в интранете (как был
                       TG_ALLOWED_USERS у Telegram-бота);
  B24_WEBHOOK_URL    — URL входящего webhookа портала (…/rest/<hook>/);
  B24_ALERT_CHAT_ID  — id чата (число) для ежедневных алертов аномалий.

Авторизация: при открытом whitelist-е запрос без user_id (который портал
передаёт размещению при открытии приложения из меню) отклоняется с просьбой
открыть приложение из Битрикс24. Точное имя параметра зависит от версии
портала, поэтому user_id принимается и из query, и из заголовка X-User-Id.
"""

from __future__ import annotations

import logging
import os
from typing import Optional

import httpx

log = logging.getLogger("ratebot.web.b24")


def allowed_users() -> set:
    """Whitelist из B24_ALLOWED_USERS (id пользователей портала)."""
    raw = (os.environ.get("B24_ALLOWED_USERS") or "").replace(";", ",")
    out = set()
    for part in raw.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.add(int(part))
    return out


def extract_user_id(query_user_id: Optional[str], header_user_id: Optional[str]) -> Optional[int]:
    for raw in (query_user_id, header_user_id):
        raw = (raw or "").strip()
        if raw.lstrip("-").isdigit():
            return int(raw)
    return None


def check_access(user_id: Optional[int], allowed: set) -> bool:
    """Пустой whitelist = доступ всем (интранет); иначе — только список."""
    if not allowed:
        return True
    return user_id is not None and user_id in allowed


def alerts_configured() -> bool:
    return bool(os.environ.get("B24_WEBHOOK_URL")
                and os.environ.get("B24_ALERT_CHAT_ID"))


def send_alert(text: str) -> bool:
    """Доставка сообщения в чат портала через входящий webhook (im.notify).

    Вызывается из фонового потока/потока пула — синхронный httpx.
    При ненастроенном webhook или ошибке — только лог, без исключения.
    """
    webhook = (os.environ.get("B24_WEBHOOK_URL") or "").strip().rstrip("/")
    chat_id = (os.environ.get("B24_ALERT_CHAT_ID") or "").strip()
    if not webhook or not chat_id:
        log.info("B24-алерт не отправлен: B24_WEBHOOK_URL/B24_ALERT_CHAT_ID не заданы")
        return False
    url = f"{webhook}/im.notify.json"
    try:
        with httpx.Client(timeout=30) as http:
            r = http.post(url, data={"DIALOG_ID": f"chat{chat_id}",
                                     "MESSAGE": text[:60000]})
        if r.status_code == 200:
            log.info("B24-алерт доставлен в чат %s", chat_id)
            return True
        log.warning("B24-алерт: HTTP %s: %s", r.status_code, r.text[:300])
    except Exception:
        log.exception("B24-алерт: ошибка отправки")
    return False