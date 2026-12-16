"""Общий контекст приложения: настройки + ядро (Store/ATI/гео).

Аналог AppContext из Telegram-бота, но без LLM: в веб-интерфейсе явные
формы, свободный текст разбирается регуляркой split_direction.
Экземпляр создаётся один раз на старте приложения (Store потокобезопасен).
"""

from __future__ import annotations

from core.ati_client import AtiClient
from core.config import Settings
from core.geo import GeoResolver
from core.store import Store


class AppContext:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.store = Store(settings.db_path)
        self.client = AtiClient(settings, self.store)
        self.geo = GeoResolver(self.client, settings, self.store)

    def close(self) -> None:
        self.client.close()
        self.store.close()