"""Конфигурация rate-bot: переменные окружения и .env-файл рядом с проектом."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path | None = None) -> None:
    """Загружает простейший .env (KEY=VALUE), не перекрывая env процесса."""
    path = path or PROJECT_ROOT / ".env"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key, value = key.strip(), value.strip().strip("'\"")
                if key and key not in os.environ:
                    os.environ[key] = value
    except FileNotFoundError:
        pass


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def _env_float(key: str, default: float) -> float:
    try:
        return float(_env(key) or default)
    except ValueError:
        return default


def _env_int(key: str, default: int) -> int:
    try:
        return int(_env(key) or default)
    except ValueError:
        return default


@dataclass
class Settings:
    # Telegram
    tg_bot_token: str = ""
    tg_proxy: str = ""                      # socks5://... или http://... (если api.telegram.org недоступен)
    tg_allowed_users: list[int] = field(default_factory=list)  # пусто = разрешить всем

    # ATI.SU
    ati_token: str = ""
    ati_api_base: str = "https://api.ati.su"
    ati_mcp_url: str = "https://api.ati.su/gw/panda-mcp/public/v1/mcp"

    # Локальная LLM (OpenAI-совместимый API: Ollama/LM Studio/vLLM/llama.cpp)
    llm_enabled: bool = False
    llm_base_url: str = "http://host.docker.internal:11434/v1"  # Ollama из контейнера
    llm_model: str = ""
    llm_api_key: str = ""       # обычно не нужен (Ollama/LM Studio), но можно
    llm_timeout: float = 60.0

    # Параметры задачи
    vat_rate: float = 0.22                  # НДС 22% (с 2026 года)
    tonnage_t: int = 20                     # фура 20 т
    car_type: str = "tent"                  # тент
    timezone: str = "Europe/Moscow"

    # Логика рекомендаций
    weight_1c_3m: float = 0.35              # веса источников (нормализуются по доступным)
    weight_1c_cur: float = 0.25
    weight_ati_region: float = 0.20
    weight_ati_city: float = 0.20
    weight_ati_loads: float = 0.15
    recommend_threshold: float = 0.05       # |delta| <= 5% -> "Без изменений"
    round_to: int = 1                       # округление рекомендованной ставки

    # Пороги данных
    min_1c_shipments: int = 5               # меньше -> низкая доверенность к 1С
    min_ati_loads: int = 10                 # меньше -> мало данных, пробуем соседние регионы
    ati_period_days: int = 90               # окно ATI "средние ставки за 3 мес"
    manual_ati_ttl_days: int = 30           # старение ручных ставок АТИ
    report_stale_days: int = 21             # старый отчёт -> предупреждение
    orders_stale_days: int = 10             # возраст заказов 1С -> предупреждение
    arm_stale_days: int = 14                # возраст АРМ/заливки -> предупреждение

    # Аномалии (ежедневная проверка заказов vs эталоны)
    anomaly_enabled: bool = True
    anomaly_hour: int = 9                   # час ежедневной проверки (в TZ_NAME)
    anomaly_threshold_pct: float = 15.0     # |откл| факт от эталона, % -> алерт
    anomaly_max_report: int = 15            # максимум маршрутов в одном алерте

    # Рыножный контекст (бесплатный индекс ATI)
    market_caution_pct: float = 5.0         # |динамика рынка за месяц| -> предупреждение

    # Биржа грузов ATI.SU (шлюз api.ati.su, Bearer-токен; цены — если токен распознан)
    exchange_enabled: bool = True
    exchange_weight_min: int = 16           # фильтр тоннажа из профиля фирмы (20т ±)
    exchange_weight_max: int = 22
    exchange_truck_type: str = ""           # "" = не фильтровать по типу TC
    exchange_cache_minutes: int = 30
    exchange_price_weight: float = 0.10     # вес цен биржи в рекомендации (0 = только показ)

    # Калибровка на решениях аналитика (недельные отчёты «Отклонение_от_Эталонов»)
    calibration_enabled: bool = True
    calibra_up_dev: float = 18.0            # порог повышения эталона, % (из данных: 17.9)
    calibra_down_dev: float = 20.0          # порог снижения, % (из данных: 20.5)
    calibra_down_fraction: float = 0.34     # доля разрыва к факту при снижении (~1/3 по данным)
    calibra_keep_band: float = 5.0          # ниже — «без изменений»

    # Оценка расстояния, когда его нет в выгрузке 1С
    road_factor: float = 1.25               # дорожный коэффициент к геодезическому расстоянию

    # Хранилище и кэш
    db_path: str = str(PROJECT_ROOT / "data" / "ratebot.sqlite3")
    cache_geo_ttl: int = 30 * 86400         # гео-кэш 30 дней
    cache_ati_ttl: int = 12 * 3600          # кэш average_prices 12 часов
    cache_loads_ttl: int = 3600             # кэш активных грузов 1 час

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        users = [int(x) for x in _env("TG_ALLOWED_USERS").replace(";", ",").split(",") if x.strip().lstrip("-").isdigit()]
        return cls(
            tg_bot_token=_env("TG_BOT_TOKEN"),
            tg_proxy=_env("TG_PROXY"),
            tg_allowed_users=users,
            ati_token=_env("ATI_SU_ACCESS_TOKEN"),
            ati_api_base=_env("ATI_API_BASE", "https://api.ati.su"),
            ati_mcp_url=_env("ATI_SU_MCP_URL", "https://api.ati.su/gw/panda-mcp/public/v1/mcp"),
            llm_enabled=_env("LLM_ENABLED", "").lower() in ("1", "true", "yes", "on"),
            llm_base_url=_env("LLM_BASE_URL", "http://host.docker.internal:11434/v1"),
            llm_model=_env("LLM_MODEL"),
            llm_api_key=_env("LLM_API_KEY"),
            llm_timeout=_env_float("LLM_TIMEOUT", 60.0),
            vat_rate=_env_float("VAT_RATE", 0.22),
            tonnage_t=_env_int("TONNAGE_T", 20),
            car_type=_env("CAR_TYPE", "tent"),
            timezone=_env("TZ_NAME", "Europe/Moscow"),
            weight_1c_3m=_env_float("WEIGHT_1C_3M", 0.35),
            weight_1c_cur=_env_float("WEIGHT_1C_CUR", 0.25),
            weight_ati_region=_env_float("WEIGHT_ATI_REGION", 0.20),
            weight_ati_city=_env_float("WEIGHT_ATI_CITY", 0.20),
            weight_ati_loads=_env_float("WEIGHT_ATI_LOADS", 0.15),
            recommend_threshold=_env_float("RECOMMEND_THRESHOLD", 0.05),
            round_to=_env_int("ROUND_TO", 1),
            min_1c_shipments=_env_int("MIN_1C_SHIPMENTS", 5),
            min_ati_loads=_env_int("MIN_ATI_LOADS", 10),
            ati_period_days=_env_int("ATI_PERIOD_DAYS", 90),
            manual_ati_ttl_days=_env_int("MANUAL_ATI_TTL_DAYS", 30),
            report_stale_days=_env_int("REPORT_STALE_DAYS", 21),
            orders_stale_days=_env_int("ORDERS_STALE_DAYS", 10),
            arm_stale_days=_env_int("ARM_STALE_DAYS", 14),
            anomaly_enabled=_env("ANOMALY_ENABLED", "1").lower() in ("1", "true", "yes", "on"),
            anomaly_hour=_env_int("ANOMALY_HOUR", 9),
            anomaly_threshold_pct=_env_float("ANOMALY_THRESHOLD", 15.0),
            anomaly_max_report=_env_int("ANOMALY_MAX_REPORT", 15),
            market_caution_pct=_env_float("MARKET_CAUTION_PCT", 5.0),
            exchange_enabled=_env("EXCHANGE_ENABLED", "1").lower() in ("1", "true", "yes", "on"),
            exchange_weight_min=_env_int("EXCHANGE_WEIGHT_MIN", 16),
            exchange_weight_max=_env_int("EXCHANGE_WEIGHT_MAX", 22),
            exchange_truck_type=_env("EXCHANGE_TRUCK_TYPE"),
            exchange_cache_minutes=_env_int("EXCHANGE_CACHE_MINUTES", 30),
            exchange_price_weight=_env_float("EXCHANGE_PRICE_WEIGHT", 0.10),
            calibration_enabled=_env("CALIBRATION_ENABLED", "1").lower() in ("1", "true", "yes", "on"),
            calibra_up_dev=_env_float("CALIBRA_UP_DEV", 18.0),
            calibra_down_dev=_env_float("CALIBRA_DOWN_DEV", 20.0),
            calibra_down_fraction=_env_float("CALIBRA_DOWN_FRACTION", 0.34),
            calibra_keep_band=_env_float("CALIBRA_KEEP_BAND", 5.0),
            road_factor=_env_float("ROAD_FACTOR", 1.25),
            db_path=_env("DB_PATH", str(PROJECT_ROOT / "data" / "ratebot.sqlite3")),
        )


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.from_env()
    return _settings