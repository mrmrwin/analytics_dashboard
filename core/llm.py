"""Локальная LLM для понимания произвольного текста пользователя.

Роль LLM строго ограничена: извлечь из свободной фразы интент и параметры
(направление, числа). Все расчёты, справочники и ответы делает
детерминированное ядро — LLM не выдумывает ставки и не комментирует рынок.

Поддерживается любой OpenAI-совместимый сервер: Ollama
(http://host.docker.internal:11434/v1 из контейнера), LM Studio,
vLLM, llama.cpp, LocalAI — локально или на другой машине в сети.
Адрес и модель — в .env (LLM_BASE_URL, LLM_MODEL).

При любой ошибке (сервер не поднят, таймаут, мусор в ответе) parse()
возвращает None — бот деградирует к прежнему разбору по тире.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Optional

import httpx

from .config import Settings

VALID_INTENTS = {
    "rate", "set_rate", "set_ati", "report_summary",
    "sources", "routes", "help", "unknown",
}

SYSTEM_PROMPT = """Ты — парсер сообщений бота аналитики ставок на грузоперевозки (фура 20т, тент, НДС 22%).
ТВОЯ единственная задача — извлечь из текста пользователя интент и параметры.

ПРАВИЛА:
- НИКОГДА не выдумывай числа, города, регионы и ставки — только то, что явно есть в тексте.
- Не отвечай на вопросы по существу (ставки, рынки, отчёты) — ты только парсер.
- Ответ — СТРОГО один JSON-объект без пояснений и без markdown-обёртки.

СХЕМА JSON:
{"intent": "...", "from_text": "...", "to_text": "...", "rate_value": число|null,
 "city_rate": число|null, "comment": "...", "confidence": 0.0..1.0}

ЗНАЧЕНИЯ intent:
- "rate" — посчитать/узнать ставку по направлению (нужны from_text и to_text).
  Примеры: "посчитай ставку Киров Ярославль", "сколько стоит фура из Кирова в Ярославль",
  "Киров – Ярославль", "витебск москва", "сравни по Марий Эл".
- "set_rate" — установить ставку, стоящую в 1С (from_text, to_text, rate_value).
  Примеры: "поставь ставку 95 Киров Ярославль", "эталон в 1С по Киров – Ярославль 95".
- "set_ati" — записать ставку с сайта АТИ (from_text, to_text, rate_value — область-область,
  city_rate — город-город, если пользователь дал две цифры; comment — дословный фрагмент).
  Примеры: "ати Киров Ярославль 96.5 97.1", "по АТИ Киров – Ярославль 96.5".
- "report_summary" — сводка последнего отчёта: "что с отчётом", "покажи отклонения", "/report".
- "sources" — статус источников: "источники", "что загружено", "статус".
- "routes" — список направлений: "мои направления", "список направлений".
- "help" — помощь: "что ты умеешь", "помощь", "help", приветствия.
- "unknown" — всё остальное.

ПРИМЕРЫ:
Вход: "посчитай ставку из Кирова в Ярославль"
{"intent": "rate", "from_text": "Киров", "to_text": "Ярославль", "rate_value": null, "city_rate": null, "comment": "", "confidence": 0.95}

Вход: "Кировская область – Республика Марий Эл"
{"intent": "rate", "from_text": "Кировская область", "to_text": "Республика Марий Эл", "rate_value": null, "city_rate": null, "comment": "", "confidence": 1.0}

Вход: "ставь 107 эталоном Гродно Ярославль"
{"intent": "set_rate", "from_text": "Гродно", "to_text": "Ярославль", "rate_value": 107, "city_rate": null, "comment": "", "confidence": 0.9}

Вход: "на АТИ Добруш Ессентуки 147 руб/км, повышение по факту"
{"intent": "set_ati", "from_text": "Добруш", "to_text": "Ессентуки", "rate_value": 147, "city_rate": null, "comment": "повышение по факту", "confidence": 0.9}

Вход: "привет, как дела"
{"intent": "help", "from_text": "", "to_text": "", "rate_value": null, "city_rate": null, "comment": "", "confidence": 0.6}

Вход: "когда мне платить зарплата"
{"intent": "unknown", "from_text": "", "to_text": "", "rate_value": null, "city_rate": null, "comment": "", "confidence": 0.9}"""

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.S)


@dataclass
class LLMIntent:
    intent: str = "unknown"
    from_text: str = ""
    to_text: str = ""
    rate_value: Optional[float] = None
    city_rate: Optional[float] = None
    comment: str = ""
    confidence: float = 0.0
    raw: str = ""


class LLMClient:
    def __init__(self, settings: Settings):
        self.s = settings
        self._http: Optional[httpx.Client] = None

    @property
    def enabled(self) -> bool:
        return bool(self.s.llm_enabled and self.s.llm_base_url)

    def _client(self) -> httpx.Client:
        if self._http is None:
            self._http = httpx.Client(timeout=self.s.llm_timeout)
        return self._http

    def close(self) -> None:
        if self._http is not None:
            self._http.close()
            self._http = None

    # ------------------------------------------------------------------ публичное API
    def parse(self, text: str) -> Optional[LLMIntent]:
        """Свободный текст → LLMIntent или None (сервер недоступен/мусор)."""
        if not self.enabled or not (text or "").strip():
            return None
        try:
            content = self._chat(text)
        except Exception as exc:
            logging.getLogger("ratebot.llm").warning("LLM недоступна: %s", exc)
            return None
        if not content:
            return None
        return self.parse_completion(content)

    @staticmethod
    def parse_completion(content: str) -> Optional[LLMIntent]:
        """Разбирает JSON из ответа модели; валидирует интент и числа."""
        if not content:
            return None
        m = _JSON_BLOCK_RE.search(content)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None

        intent = str(data.get("intent") or "unknown").strip().lower()
        if intent not in VALID_INTENTS:
            intent = "unknown"

        def _opt_float(v) -> Optional[float]:
            if v is None or v == "":
                return None
            try:
                f = float(str(v).replace(",", "."))
                return f if 0 < f < 100000 else None
            except (TypeError, ValueError):
                return None

        def _opt_str(v) -> str:
            s = str(v or "").strip()
            return s[:120] if s and s.lower() not in ("null", "none", "") else ""

        try:
            conf = float(data.get("confidence") or 0)
        except (TypeError, ValueError):
            conf = 0.0
        conf = min(max(conf, 0.0), 1.0)

        return LLMIntent(
            intent=intent,
            from_text=_opt_str(data.get("from_text")),
            to_text=_opt_str(data.get("to_text")),
            rate_value=_opt_float(data.get("rate_value")),
            city_rate=_opt_float(data.get("city_rate")),
            comment=_opt_str(data.get("comment")),
            confidence=conf,
            raw=content[:500],
        )

    # ------------------------------------------------------------------ HTTP
    def _chat(self, user_text: str) -> str:
        url = self.s.llm_base_url.rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.s.llm_api_key:
            headers["Authorization"] = f"Bearer {self.s.llm_api_key}"
        payload = {
            "model": self.s.llm_model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_text[:1000]},
            ],
            "temperature": 0,
            "max_tokens": 300,
            "stream": False,
            # Ollama: держать модель в памяти 30 мин после запроса,
            # иначе каждый «холодный» старт = +5-10 с на загрузку
            "keep_alive": "30m",
        }
        # Ollama не требует ключ; некоторые серверы (LM Studio/vLLM) принимают любой
        if not self.s.llm_api_key:
            headers["Authorization"] = "Bearer not-needed"
        resp = self._client().post(url, json=payload, headers=headers)
        if resp.status_code >= 400:
            return ""
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            return ""
        msg = choices[0].get("message") or {}
        return str(msg.get("content") or "")