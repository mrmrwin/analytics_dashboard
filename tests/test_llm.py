"""Тесты LLM-слоя понимания (без сети): разбор ответов модели."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import Settings
from core.llm import LLMClient, LLMIntent


def _parse(content: str):
    return LLMClient.parse_completion(content)


def test_parse_valid_rate():
    p = _parse('{"intent": "rate", "from_text": "Киров", "to_text": "Ярославль", '
               '"rate_value": null, "city_rate": null, "comment": "", "confidence": 0.95}')
    assert p is not None
    assert p.intent == "rate"
    assert p.from_text == "Киров"
    assert p.to_text == "Ярославль"
    assert p.confidence == 0.95


def test_parse_json_in_markdown_fence():
    content = '```json\n{"intent": "set_rate", "from_text": "Киров", "to_text": "Ярославль", ' \
              '"rate_value": 95, "city_rate": null, "comment": "", "confidence": 0.9}\n```'
    p = _parse(content)
    assert p is not None and p.intent == "set_rate" and p.rate_value == 95


def test_parse_set_ati_two_rates():
    p = _parse('{"intent": "set_ati", "from_text": "Киров", "to_text": "Ярославль", '
               '"rate_value": 96.5, "city_rate": 97.1, "comment": "рост ставки", "confidence": 0.9}')
    assert p.rate_value == 96.5 and p.city_rate == 97.1
    assert p.comment == "рост ставки"


def test_parse_garbage_returns_none():
    assert _parse("модель ответила текстом без json") is None
    assert _parse("") is None
    assert _parse("[1, 2, 3]") is None
    assert _parse("{сломанный json}") is None


def test_parse_invalid_intent_becomes_unknown():
    p = _parse('{"intent": "delete_everything", "from_text": "", "to_text": "", '
               '"rate_value": null, "city_rate": null, "comment": "", "confidence": 0.5}')
    assert p is not None and p.intent == "unknown"


def test_parse_bad_numbers_rejected():
    p = _parse('{"intent": "set_rate", "from_text": "Киров", "to_text": "Ярославль", '
               '"rate_value": "много", "city_rate": null, "comment": "", "confidence": 0.5}')
    assert p.rate_value is None
    # запятая-разделитель чинится
    p2 = _parse('{"intent": "set_rate", "from_text": "К", "to_text": "Я", '
                '"rate_value": "96,5", "city_rate": null, "comment": "", "confidence": 0.5}')
    assert p2.rate_value == 96.5
    # абсурдные значения отсекаются
    p3 = _parse('{"intent": "set_rate", "from_text": "К", "to_text": "Я", '
                '"rate_value": 999999, "city_rate": null, "comment": "", "confidence": 0.5}')
    assert p3.rate_value is None


def test_parse_confidence_clamped():
    p = _parse('{"intent": "rate", "from_text": "A", "to_text": "B", "confidence": 5.0}')
    assert p.confidence == 1.0
    p2 = _parse('{"intent": "rate", "from_text": "A", "to_text": "B", "confidence": -1}')
    assert p2.confidence == 0.0


def test_parse_null_strings_in_fields():
    p = _parse('{"intent": "rate", "from_text": "null", "to_text": "None", "confidence": 0.5}')
    assert p.from_text == "" and p.to_text == ""


def test_client_enabled_flag():
    s_off = Settings(tg_bot_token="", ati_token="")
    assert LLMClient(s_off).enabled is False
    s_on = Settings(tg_bot_token="", ati_token="", llm_enabled=True,
                    llm_base_url="http://localhost:11434/v1", llm_model="qwen2.5:7b")
    c = LLMClient(s_on)
    assert c.enabled is True
    # выключенная — parse сразу None без сети
    assert LLMClient(s_off).parse("что угодно") is None


def test_chat_uses_lazy_client(monkeypatch):
    """Регрессия: _chat обязан инициализировать клиент через _client(),
    а не обращаться к self._http напрямую (был AttributeError на None)."""
    import core.llm as llm_module

    s_on = Settings(tg_bot_token="", ati_token="", llm_enabled=True,
                    llm_base_url="http://localhost:11434/v1", llm_model="m")
    c = LLMClient(s_on)
    assert c._http is None

    calls = []

    class FakeResp:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "ок"}}]}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def post(self, url, json=None, headers=None):
            calls.append(url)
            return FakeResp()

    monkeypatch.setattr(llm_module.httpx, "Client", FakeClient)
    content = c._chat("привет")
    assert content == "ок"
    assert calls and calls[0] == "http://localhost:11434/v1/chat/completions"
    # после первого вызова клиент закэширован
    assert c._http is not None