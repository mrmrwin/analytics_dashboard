"""JSON API веб-приложения.

Долгие операции (расчёт направления, пакетный расчёт) уходят в JobManager:
POST → job_id, прогресс и результат — через SSE (/api/jobs/{id}/stream)
или опрос (/api/jobs/{id}). Остальные вызовы ядра — синхронно в threadpool.
"""

from __future__ import annotations

import logging
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, UploadFile
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from .services import Services, split_direction

log = logging.getLogger("ratebot.web.api")

router = APIRouter(prefix="/api")

_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_MAX_UPLOAD = 64 * 1024 * 1024  # 64 МБ — книги 1С большие, но не больше


# ---------------------------------------------------------------------- модели входа
class AnalyzeIn(BaseModel):
    direction: Optional[str] = None      # «Киров – Ярославль» одним полем
    from_text: Optional[str] = None
    to_text: Optional[str] = None
    set_rate: Optional[float] = None


class ConfirmIn(BaseModel):
    token: str
    vat_included: bool


class SetRateIn(BaseModel):
    from_text: str
    to_text: str
    rate: float


class AtiIn(BaseModel):
    text: str


class AnomaliesIn(BaseModel):
    full: bool = False


# ---------------------------------------------------------------------- вспомогательное
def _svc(request: Request) -> Services:
    return request.app.state.services


def _jobs(request: Request):
    return request.app.state.jobs


async def _read_upload(file: UploadFile) -> bytes:
    chunks = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > _MAX_UPLOAD:
            raise HTTPException(413, "Файл больше 64 МБ — расчёт по такому объёму "
                                     "выполните через CLI на сервере.")
        chunks.append(chunk)
    return b"".join(chunks)


def _file_response(data: bytes, filename: str) -> Response:
    return Response(content=data, media_type=_XLSX_MIME, headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})


# ---------------------------------------------------------------------- служебное
@router.get("/health")
def health(request: Request) -> dict:
    s = _svc(request).s
    return {"ok": True, "app": "rate-bot web", "db": s.db_path,
            "ati_token": bool(s.ati_token)}


# ---------------------------------------------------------------------- расчёт направления
def _analyze_job(progress, svc: Services, from_text: str, to_text: str,
                 set_rate: Optional[float]) -> dict:
    return svc.analyze(from_text, to_text, set_rate=set_rate, progress=progress)


@router.post("/analyze")
def analyze(payload: AnalyzeIn, request: Request) -> dict:
    from_text = (payload.from_text or "").strip()
    to_text = (payload.to_text or "").strip()
    if not from_text or not to_text:
        if payload.direction:
            d = split_direction(payload.direction)
            if not d:
                raise HTTPException(
                    422, "Не удалось разобрать направление. Формат: "
                         "«Киров – Ярославль» (тире или стрелка между точками).")
            from_text, to_text = d
        else:
            raise HTTPException(422, "Укажите направление: «Откуда» и «Куда».")
    job_id = _jobs(request).submit("analyze", _analyze_job, _svc(request),
                                   from_text, to_text, payload.set_rate)
    return {"job_id": job_id}


# ---------------------------------------------------------------------- фоновые задачи
@router.get("/jobs/{job_id}")
def job_status(job_id: str, request: Request) -> dict:
    snap = _jobs(request).snapshot(job_id)
    if snap is None:
        raise HTTPException(404, "Задача не найдена (возможно, вытеснена из кэша).")
    return snap


@router.get("/jobs/{job_id}/stream")
def job_stream(job_id: str, request: Request) -> StreamingResponse:
    return StreamingResponse(_jobs(request).stream(job_id),
                             media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@router.get("/jobs/{job_id}/files/{name}")
def job_file(job_id: str, name: str, request: Request) -> Response:
    job = _jobs(request).get(job_id)
    if not job or name not in job.get("files", {}):
        raise HTTPException(404, "Файл не найден — задача не завершена или устарела.")
    return _file_response(job["files"][name], job.get("files_name") or name)


# ---------------------------------------------------------------------- загрузка файлов
@router.post("/upload")
async def upload(file: UploadFile, request: Request) -> dict:
    data = await _read_upload(file)
    return await run_in_threadpool(_svc(request).upload_data, data, file.filename or "")


@router.post("/upload/confirm")
async def upload_confirm(payload: ConfirmIn, request: Request) -> dict:
    return await run_in_threadpool(_svc(request).confirm_vat,
                                   payload.token, payload.vat_included)


@router.post("/upload/ati")
async def upload_ati(file: UploadFile, request: Request) -> dict:
    data = await _read_upload(file)
    return await run_in_threadpool(_svc(request).upload_ati_file, data,
                                   file.filename or "")


# ---------------------------------------------------------------------- пакетный расчёт
def _batch_job(progress, svc: Services, data: bytes, filename: str) -> dict:
    return svc.run_batch(data, filename, progress=progress)


@router.post("/batch")
async def batch(file: UploadFile, request: Request) -> dict:
    data = await _read_upload(file)
    job_id = _jobs(request).submit("batch", _batch_job, _svc(request),
                                   data, file.filename or "routes.xlsx")
    return {"job_id": job_id}


# ---------------------------------------------------------------------- отчёты
@router.get("/report.xlsx")
async def report_xlsx(request: Request) -> Response:
    try:
        data, filename = await run_in_threadpool(_svc(request).excel_report)
    except ValueError as exc:  # пустое хранилище
        raise HTTPException(409, str(exc))
    return _file_response(data, filename)


@router.get("/report/latest")
async def report_latest(request: Request) -> dict:
    return await run_in_threadpool(_svc(request).report_latest)


# ---------------------------------------------------------------------- аномалии
@router.post("/anomalies")
async def anomalies(payload: AnomaliesIn, request: Request) -> dict:
    return await run_in_threadpool(_svc(request).anomalies, payload.full)


# ---------------------------------------------------------------------- калибровка
@router.get("/calibration")
async def calibration(request: Request) -> dict:
    return await run_in_threadpool(_svc(request).calibration)


# ---------------------------------------------------------------------- источники
@router.get("/sources")
async def sources(request: Request) -> dict:
    return await run_in_threadpool(_svc(request).sources)


# ---------------------------------------------------------------------- направления и ставки
@router.get("/routes")
async def routes_list(request: Request) -> list:
    return await run_in_threadpool(_svc(request).routes_list)


@router.post("/setrate")
async def set_rate(payload: SetRateIn, request: Request) -> dict:
    return await run_in_threadpool(_svc(request).set_rate,
                                   payload.from_text, payload.to_text, payload.rate)


@router.post("/ati")
async def ati_manual(payload: AtiIn, request: Request) -> dict:
    return await run_in_threadpool(_svc(request).ati_manual, payload.text)