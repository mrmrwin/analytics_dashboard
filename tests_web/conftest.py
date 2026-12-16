"""Герметичные фикстуры веб-тестов: временная БД, офлайн-гео, без сети.

Реальный .env не читается: get_settings подменяется на Settings с tmp-путём.
GeoResolver.resolve — офлайн-заглушка (регионы через match_region, города —
фиктивные id), AtiClient.license_status — заглушка (без httpx-вызовов).
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from core.ati_client import AtiClient  # noqa: E402
from core.config import Settings  # noqa: E402
from core.geo import match_region  # noqa: E402
from core.models import ResolvedPoint  # noqa: E402


def _offline_resolve(self, text: str) -> ResolvedPoint:
    """GeoResolver.resolve без сети: регионы — match_region, города — заглушка."""
    region = match_region(text)
    if region:
        return ResolvedPoint(query=text, region_name=region,
                             region_id=abs(hash(region)) % 900 + 100,
                             lat=58.0, lon=48.0)
    return ResolvedPoint(query=text, city_name=text,
                         city_id=abs(hash(text)) % 9000 + 1000)


@pytest.fixture()
def app(tmp_path, monkeypatch):
    import web.app as web_app
    monkeypatch.setattr(
        web_app, "get_settings",
        lambda: Settings(db_path=str(tmp_path / "test.sqlite3"),
                         anomaly_enabled=False, ati_token=""))
    monkeypatch.setattr(AtiClient, "license_status",
                        lambda self: {"licensed": False})
    monkeypatch.setattr("core.geo.GeoResolver.resolve", _offline_resolve)
    return web_app.create_app()


@pytest.fixture()
def client(app):
    with TestClient(app) as c:
        yield c


def wait_job(client: TestClient, job_id: str, timeout: float = 10.0) -> dict:
    """Опрашивает статус задачи до завершения (done/error)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        snap = client.get(f"/api/jobs/{job_id}").json()
        if snap["status"] in ("done", "error"):
            return snap
        time.sleep(0.05)
    raise AssertionError(f"задача {job_id} не завершилась за {timeout}с")