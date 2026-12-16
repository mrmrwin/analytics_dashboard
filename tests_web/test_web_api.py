"""Тесты веб-API: health, страницы, расчёт (mock ядра), загрузки, пакетный
расчёт, отчёт, аномалии, калибровка, направления, whitelist Битрикс24.

Всё без сети: run_analytics подменяется заглушкой, гео — офлайн-заглушкой
(conftest), БД — временная.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from conftest import wait_job

from core.models import (DirectionAnalytics, RateSource, Recommendation,
                         ResolvedPoint)

CSV_UNIVERSAL = ("Дата;Откуда;Куда;Сумма\n"
                 "01.10.2026;Кировская область;Ярославская область;100000\n"
                 "02.10.2026;Кировская область;Ярославская область;120000\n")

CSV_ROUTES = ("Откуда;Куда\n"
              "Кировская область;Ярославская область\n"
              "Москва;Санкт-Петербург\n")


# ---------------------------------------------------------------------- заглушки ядра
def _fake_res(ambiguous: bool = False) -> DirectionAnalytics:
    fp_kw = dict(query="Кировская область", ambiguous=ambiguous,
                 candidates=[{"name": "Киров", "address": "Кировская обл."}]
                 if ambiguous else [])
    tp_kw = dict(query="Ярославская область", ambiguous=ambiguous,
                 candidates=[{"name": "Ярославль", "address": "Ярославская обл."}]
                 if ambiguous else [])
    if not ambiguous:
        fp_kw.update(region_name="Кировская область", region_id=38)
        tp_kw.update(region_name="Ярославская область", region_id=76)
    sources = {k: RateSource(key=k, label=k, rub_per_km=80.0 + i,
                             sample=f"{10 + i} отправок")
               for i, k in enumerate(["1c_3m", "1c_cur", "ati_region", "ati_city"])}
    return DirectionAnalytics(
        from_query="Кировская область", to_query="Ярославская область",
        from_point=ResolvedPoint(**fp_kw), to_point=ResolvedPoint(**tp_kw),
        sources=sources,
        recommendation=Recommendation(action="без изменений",
                                      value_rub_per_km=95.0,
                                      current_rub_per_km=95.0, delta_pct=0.0,
                                      confidence="high", reasons=["тест"]),
        set_rate=95.0, distance_km=650.0, distance_source="расчёт",
        warnings=[])


def _mock_analytics(monkeypatch, res_factory=_fake_res):
    """Подменяет run_analytics в web.services (используется и в run_batch)."""
    import web.services as ws

    def fake(client, geo, store, settings, from_text, to_text,
             set_rate=None, today=None, progress=None):
        if progress:
            progress("Тестовый этап")
        return res_factory()

    monkeypatch.setattr(ws, "run_analytics", fake)


def _upload_universal(client, csv_text=CSV_UNIVERSAL, name="ship.csv"):
    """Загрузка универсальной выгрузки + ответ на «с НДС?» → summary."""
    r = client.post("/api/upload",
                    files={"file": (name, csv_text.encode("utf-8"), "text/csv")})
    assert r.status_code == 200
    j = r.json()
    assert j["type"] == "vat_required", j
    r2 = client.post("/api/upload/confirm",
                     json={"token": j["token"], "vat_included": True})
    assert r2.status_code == 200
    return r2.json()


# ---------------------------------------------------------------------- health и страницы
class TestBasics:
    def test_health(self, client):
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.json()["ok"] is True

    @pytest.mark.parametrize("path", ["/", "/files", "/report", "/anomalies",
                                      "/calibration", "/sources", "/routes"])
    def test_pages_render(self, client, path):
        r = client.get(path)
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]


# ---------------------------------------------------------------------- расчёт направления
class TestAnalyze:
    def test_analyze_result(self, client, monkeypatch):
        _mock_analytics(monkeypatch)
        r = client.post("/api/analyze",
                        json={"direction": "Кировская область – Ярославская область"})
        assert r.status_code == 200
        snap = wait_job(client, r.json()["job_id"])
        assert snap["status"] == "done", snap.get("error")
        payload = snap["payload"]
        assert payload["kind"] == "result"
        assert len(payload["headers"]) == 6
        assert len(payload["row"]) == 6
        assert payload["result"]["from_query"] == "Кировская область"
        assert "Тестовый этап" in snap["stages"]

    def test_analyze_clarify(self, client, monkeypatch):
        _mock_analytics(monkeypatch, lambda: _fake_res(ambiguous=True))
        r = client.post("/api/analyze", json={"direction": "Киров – Ярославль"})
        snap = wait_job(client, r.json()["job_id"])
        payload = snap["payload"]
        assert payload["kind"] == "clarify"
        assert payload["points"]
        assert payload["points"][0]["candidates"]

    def test_analyze_from_to_fields(self, client, monkeypatch):
        _mock_analytics(monkeypatch)
        r = client.post("/api/analyze",
                        json={"from_text": "Киров", "to_text": "Ярославль"})
        snap = wait_job(client, r.json()["job_id"])
        assert snap["status"] == "done"

    def test_analyze_unparseable(self, client):
        r = client.post("/api/analyze", json={"direction": "просто текст"})
        assert r.status_code == 422

    def test_analyze_empty(self, client):
        r = client.post("/api/analyze", json={})
        assert r.status_code == 422


# ---------------------------------------------------------------------- загрузка файлов
class TestUpload:
    def test_universal_vat_flow(self, client):
        j2 = _upload_universal(client)
        assert j2["type"] == "ingest_universal"
        assert j2["summary"]["parsed"] == 2
        assert j2["summary"]["vat_included"] is True

    def test_upload_bad_extension(self, client):
        r = client.post("/api/upload",
                        files={"file": ("program.exe", b"MZ...",
                                        "application/octet-stream")})
        assert r.status_code == 400

    def test_upload_empty_file(self, client):
        r = client.post("/api/upload", files={"file": ("empty.csv", b"", "text/csv")})
        assert r.status_code == 400

    def test_confirm_expired_token(self, client):
        r = client.post("/api/upload/confirm",
                        json={"token": "ffffffffffff", "vat_included": True})
        assert r.status_code == 400
        assert "устарел" in r.json()["detail"].lower()

    def test_ati_file_unrecognized(self, client):
        # save_ati_from_file для нераспознанного файла бросает ValueError → 400
        r = client.post("/api/upload/ati",
                        files={"file": ("bad.csv",
                                        "нет тут ставок\n".encode("utf-8"), "text/csv")})
        assert r.status_code == 400


# ---------------------------------------------------------------------- пакетный расчёт
class TestBatch:
    def test_batch_xlsx(self, client, monkeypatch):
        _mock_analytics(monkeypatch)
        r = client.post("/api/batch",
                        files={"file": ("routes.csv", CSV_ROUTES.encode("utf-8"),
                                        "text/csv")})
        assert r.status_code == 200
        job_id = r.json()["job_id"]
        snap = wait_job(client, job_id)
        assert snap["status"] == "done", snap.get("error")
        assert snap["payload"]["ok"] == 2
        assert "Посчитано 2 из 2" in snap["payload"]["summary_text"]

        dl = client.get(f"/api/jobs/{job_id}/files/xlsx")
        assert dl.status_code == 200
        assert dl.content[:2] == b"PK"

    def test_batch_garbage_file(self, client, monkeypatch):
        _mock_analytics(monkeypatch)
        r = client.post("/api/batch",
                        files={"file": ("bad.txt",
                                        "совершенно не то\n".encode("utf-8"),
                                        "text/plain")})
        job_id = r.json()["job_id"]
        snap = wait_job(client, job_id)
        assert snap["status"] == "error"


# ---------------------------------------------------------------------- отчёт, аномалии, калибровка
class TestReportAndExtras:
    def test_excel_empty_store_409(self, client):
        r = client.get("/api/report.xlsx")
        assert r.status_code == 409

    def test_excel_after_upload_200(self, client):
        _upload_universal(client)
        r = client.get("/api/report.xlsx")
        assert r.status_code == 200
        assert r.content[:2] == b"PK"

    def test_report_latest_empty(self, client):
        r = client.get("/api/report/latest")
        assert r.status_code == 200
        assert r.json()["empty"] is True

    def test_anomalies_empty(self, client):
        r = client.post("/api/anomalies", json={"full": False})
        assert r.status_code == 200
        j = r.json()
        assert j["count"] == 0
        assert j["checked"] == 0

    def test_anomalies_full(self, client):
        r = client.post("/api/anomalies", json={"full": True})
        assert r.status_code == 200
        assert r.json()["full"] is True

    def test_calibration_empty(self, client):
        r = client.get("/api/calibration")
        assert r.status_code == 200
        assert r.json()["empty"] is True

    def test_sources(self, client):
        r = client.get("/api/sources")
        assert r.status_code == 200
        j = r.json()
        assert j["license"]["licensed"] is False
        assert j["total_shipments"] == 0


# ---------------------------------------------------------------------- направления и ставки
class TestRoutes:
    def test_setrate_and_list(self, client):
        r = client.post("/api/setrate",
                        json={"from_text": "Киров", "to_text": "Ярославль", "rate": 95})
        assert r.status_code == 200
        assert r.json()["ok"] is True

        rows = client.get("/api/routes").json()
        assert len(rows) == 1
        assert rows[0]["set_rate"] == 95

    def test_setrate_empty_point(self, client):
        r = client.post("/api/setrate",
                        json={"from_text": "Киров", "to_text": "", "rate": 95})
        assert r.status_code == 400

    def test_setrate_missing_fields(self, client):
        r = client.post("/api/setrate", json={"from_text": "Киров"})
        assert r.status_code == 422

    def test_ati_manual_ok(self, client):
        r = client.post("/api/ati",
                        json={"text": "Киров – Ярославль 96.5 97.1 тест"})
        assert r.status_code == 200
        j = r.json()
        assert j["ok"] is True
        assert j["keys"]

    def test_ati_manual_bad_format(self, client):
        r = client.post("/api/ati", json={"text": "просто текст"})
        assert r.status_code == 400
        assert "Формат" in r.json()["detail"]


# ---------------------------------------------------------------------- доступ (Битрикс24)
class TestAccess:
    def test_whitelist_enforced(self, app, monkeypatch):
        monkeypatch.setenv("B24_ALLOWED_USERS", "42")
        with TestClient(app) as c:
            assert c.get("/").status_code == 403
            assert c.get("/?user_id=42").status_code == 200
            assert c.get("/?user_id=7").status_code == 403
            assert c.get("/api/health").status_code == 403
            assert c.get("/api/health?user_id=42").status_code == 200
            assert c.get("/api/health", headers={"X-User-Id": "42"}).status_code == 200

    def test_open_when_whitelist_empty(self, client):
        assert client.get("/").status_code == 200
        assert client.get("/api/health").status_code == 200