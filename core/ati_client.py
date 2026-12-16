"""Клиент ATI.SU.

Доступ к API через тот же Bearer-токен, что и у MCP-коннектора ati-su-mcp.
Основные методы:
- autocomplete   — гео-словарь (город + регион + координаты), бесплатно;
- average_prices — «API Средних ставок» (платная лицензия, опция 569):
                   средние цены руб/км по направлению город-город или регион-регион,
                   с НДС, с расстоянием и количеством грузов;
- loads_by_boards — активные грузы на закрытых площадках фирмы;
- usage_statistics — статус лицензии «API Средних ставок» и лимиты;
- mcp_call — произвольный вызов официального MCP-сервера panda-mcp (tools/call),
             чтобы при необходимости использовать workflow-инструменты
             (estimate_rate, get_market_snapshot и т.п.).

Все платные методы gracefully деградируют: бросают типизированные исключения,
зависимый код показывает «лицензия не подключена» и продолжает расчёт по другим источникам.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Optional

import httpx

from .config import Settings
from .store import Store


class AtiError(Exception):
    """Базовая ошибка ATI API."""

    def __init__(self, message: str, status: int = 0, details: Any = None):
        super().__init__(message)
        self.status = status
        self.details = details


class AtiLicenseRequired(AtiError):
    """Нет лицензии на платный метод (HTTP 402/403)."""


class AtiNoData(AtiError):
    """Нет данных по заданному сочетанию направление/кузов/тоннаж (HTTP 404)."""


class AtiClient:
    def __init__(self, settings: Settings, store: Store):
        self.s = settings
        self.store = store
        self._http = httpx.Client(
            timeout=httpx.Timeout(60.0, connect=15.0),
            headers={"Authorization": f"Bearer {settings.ati_token}"},
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "AtiClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------ helpers
    def _request(self, method: str, path: str, *, params: dict | None = None,
                 body: Any = None, cache_key: str | None = None,
                 cache_ttl: int = 0) -> Any:
        url = self.s.ati_api_base.rstrip("/") + path
        if cache_key:
            cached = self.store.cache_get("ati_cache", cache_key, cache_ttl)
            if cached is not None:
                return cached
        try:
            resp = self._http.request(method, url, params=params, json=body)
        except httpx.HTTPError as exc:
            raise AtiError(f"сеть/API недоступны: {exc}") from exc
        ctype = resp.headers.get("content-type", "")
        if "application/json" not in ctype:
            # HTML-заглушки/шлюзы
            if resp.status_code >= 400:
                raise AtiError(f"HTTP {resp.status_code}: не-JSON ответ", resp.status_code)
            raise AtiError("неожиданный не-JSON ответ", resp.status_code)
        data = resp.json()
        if resp.status_code in (402, 403):
            reason = ""
            if isinstance(data, dict):
                reason = str(data.get("reason") or data.get("error") or "")
            raise AtiLicenseRequired(
                f"нет доступа (HTTP {resp.status_code}): {reason or 'нужна лицензия'}",
                resp.status_code, data,
            )
        if resp.status_code == 404:
            code = data.get("error", "") if isinstance(data, dict) else ""
            raise AtiNoData(str(code or "нет данных"), 404, data)
        if resp.status_code >= 400:
            raise AtiError(f"HTTP {resp.status_code}: {json.dumps(data, ensure_ascii=False)[:300]}",
                           resp.status_code, data)
        if cache_key:
            self.store.cache_set("ati_cache", cache_key, data)
        return data

    # ------------------------------------------------------------------ гео-словарь
    def autocomplete(self, prefix: str, country_id: int = 1) -> list[dict]:
        """Автокомплит до населённого пункта: город + регион + geo_point."""
        key = f"autocomplete:{country_id}:{prefix.strip().lower()}"
        cached = self.store.cache_get("geo_cache", key, self.s.cache_geo_ttl)
        if cached is not None:
            return cached
        data = self._request(
            "POST", "/gw/gis-dict/v1/autocomplete/suggestions",
            body={"prefix": prefix, "country_id": country_id},
        )
        suggestions = data.get("suggestions", []) if isinstance(data, dict) else []
        self.store.cache_set("geo_cache", key, suggestions)
        return suggestions

    # ------------------------------------------------------------------ средние ставки
    def average_prices(self, *, from_loc: dict, to_loc: dict,
                       car_type: str = "tent", tonnage: int = 20,
                       with_nds: bool = True, date_from: str | None = None,
                       date_to: str | None = None, frequency: str = "month",
                       demo: bool = False) -> dict:
        """POST /priceline/license/v1/average_prices.

        from_loc/to_loc: {"CityId": int} или {"RegionId": int}.
        Возврат: {"Data": [{DateFrom, DateTo, LoadsCount,
                            Prices: {AveragePrice, BottomPrice, UpperPrice} (руб/км),
                            PricesInRub: {...}}], "Distance": км, "WithNDS": bool}.
        """
        body: dict[str, Any] = {
            "From": from_loc,
            "To": to_loc,
            "CarType": car_type,
            "WithNds": with_nds,
            "RoundTrip": False,
            "Tonnage": tonnage,
        }
        if date_from:
            body["DateFrom"] = date_from
        if date_to:
            body["DateTo"] = date_to
        if frequency:
            body["Frequency"] = frequency
        params = {"demo": "true"} if demo else None
        ck = json.dumps([from_loc, to_loc, car_type, tonnage, with_nds,
                         date_from, date_to, frequency, demo], sort_keys=True)
        ck = f"avg_prices:{ck}"
        data = self._request(
            "POST", "/priceline/license/v1/average_prices",
            params=params, body=body,
            cache_key=ck, cache_ttl=self.s.cache_ati_ttl if not demo else 0,
        )
        return data

    # ------------------------------------------------------------------ активные грузы
    def loads_by_boards(self, take: int = 100, skip: int = 0) -> list[dict]:
        """Грузы с закрытых площадок фирмы (модель вебхука cargoes.on_boards).

        ATI валидирует take строго в диапазоне 1..100 (иначе HTTP 400
        invalid_take) — значение обрезаем, а не падаем.
        """
        take = max(1, min(int(take), 100))
        data = self._request(
            "GET", "/gw/search_loads/integration/v1/loads/search/by-boards",
            params={"take": take, "skip": skip},
            cache_key=f"loads_by_boards:{take}:{skip}",
            cache_ttl=self.s.cache_loads_ttl,
        )
        return data.get("cargos", []) if isinstance(data, dict) else []

    def loads_by_boards_all(self, limit: int = 500) -> list[dict]:
        """Все активные грузы с площадок с пагинацией (API: take <= 100)."""
        cargos: list[dict] = []
        page, take = 0, 100
        while len(cargos) < min(limit, 500):
            batch = self.loads_by_boards(take=take, skip=page * take)
            if not batch:
                break
            cargos.extend(batch)
            if len(batch) < take:
                break
            page += 1
        return cargos[:limit]

    # ------------------------------------------------------------------ индекс рынка
    def general_index(self, car_type: str = "all") -> Optional[dict]:
        """Общий индекс ATI.SU — бесплатно, real-time (обновляется ежедневно).

        CarType поддерживает только all/close/open/ref (не tent/tral/docker).
        Возвращает {"Index": 2327, "IndexMovingUp": bool, "Dynamic": {day,
        week, month, 3m, 6m, ytd, 1y, 3y, alltime: delta_%}} или None.
        """
        key = f"index:current:{car_type}"
        cached = self.store.cache_get("ati_cache", key, 3600)
        if cached is not None:
            return cached
        try:
            data = self._request("POST", "/index/license/v1/current_index",
                                 body={"CarType": car_type})
        except AtiError:
            return None
        if isinstance(data, dict) and "Index" in data:
            self.store.cache_set("ati_cache", key, data)
            return data
        return None

    # ------------------------------------------------------------------ лицензия
    def usage_statistics(self) -> dict:
        """Статус 'API Средних ставок': лимиты/остаток. 403 => лицензии нет."""
        return self._request("GET", "/priceline/license/v1/usage-statistics")

    def license_status(self) -> dict:
        """Удобная проверка: подключена ли лицензия average_rates_api."""
        try:
            stats = self.usage_statistics()
            return {"licensed": True, "usage": stats}
        except AtiLicenseRequired:
            return {"licensed": False, "usage": None}
        except AtiError as exc:
            return {"licensed": False, "error": str(exc), "usage": None}

    # ------------------------------------------------------------------ MCP
    def mcp_call(self, tool: str, arguments: dict, timeout: float = 120.0) -> Any:
        """Вызов инструмента официального MCP-сервера panda-mcp (tools/call).

        Мост не требует сессии: каждый запрос — отдельный JSON-RPC POST
        (то же, что делает stdio-коннектор ati-su-mcp/server.py).
        """
        payload = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        try:
            resp = self._http.post(
                self.s.ati_mcp_url, json=payload, timeout=timeout,
                headers={"Accept": "application/json, text/event-stream"},
            )
        except httpx.HTTPError as exc:
            raise AtiError(f"MCP недоступен: {exc}") from exc
        body = resp.text
        # SSE или чистый JSON
        msg = None
        for line in body.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                chunk = line[5:].strip()
                if chunk and chunk != "[DONE]":
                    try:
                        msg = json.loads(chunk)
                        break
                    except json.JSONDecodeError:
                        continue
        if msg is None:
            try:
                msg = json.loads(body)
            except json.JSONDecodeError:
                raise AtiError(f"MCP: не-JSON ответ HTTP {resp.status_code}: {body[:200]}")
        if "error" in msg:
            raise AtiError(f"MCP error: {msg['error']}", -32603, msg["error"])
        result = msg.get("result", {})
        sc = result.get("structuredContent")
        if sc:
            return sc
        texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
        joined = "\n".join(texts)
        try:
            return json.loads(joined)
        except json.JSONDecodeError:
            return joined