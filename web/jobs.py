"""Фоновые задачи и отложенные загрузки.

Ядро синхронное (sqlite/httpx) — долгие операции (расчёт направления,
пакетный расчёт) исполняются в пуле потоков; прогресс и результат отдаются
клиенту через очередь событий (SSE) или опрос статуса (GET /api/jobs/{id}).
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterator, Optional

log = logging.getLogger("ratebot.web.jobs")


class JobManager:
    """Реестр фоновых задач: submit(fn) -> job_id; fn(progress) в своём потоке.

    События задачи: {"type": "stage"|"done"|"error", ...}. События копятся
    в job["events"] (позволяют подписаться после завершения) и дублируются
    в очередь job["queue"] (для стриминга в реальном времени).
    """

    def __init__(self, max_workers: int = 4, max_jobs: int = 100):
        self._pool = ThreadPoolExecutor(max_workers=max_workers,
                                        thread_name_prefix="job")
        self._jobs: dict[str, dict] = {}
        self._order: list[str] = []
        self._lock = threading.Lock()
        self._max_jobs = max_jobs

    def submit(self, kind: str, fn: Callable[..., Any], *args: Any,
               **kwargs: Any) -> str:
        job_id = uuid.uuid4().hex[:12]
        job = {"id": job_id, "kind": kind, "status": "running",
               "events": [], "queue": queue.Queue(), "payload": None,
               "error": None, "files": {}, "created": time.time()}
        with self._lock:
            self._jobs[job_id] = job
            self._order.append(job_id)
            self._evict_overflow()

        def runner() -> None:
            def progress(text: str) -> None:
                self._put(job_id, {"type": "stage", "text": str(text)})
            try:
                payload = fn(progress, *args, **kwargs)
                # «файлы» результата (байты XLSX) не гоняем через JSON-SSE —
                # убираем из payload и кладём в job["files"] (скачивание эндпоинтом)
                files: dict = {}
                files_name: Optional[str] = None
                if isinstance(payload, dict):
                    files = payload.pop("_files", None) or {}
                    files_name = payload.pop("_files_name", None)
                job["files"] = files
                job["files_name"] = files_name
                job["status"] = "done"
                job["payload"] = payload
                self._put(job_id, {"type": "done", "payload": payload,
                                   "has_file": bool(files)})
            except Exception as exc:  # noqa: BLE001 — ошибка уходит клиенту
                log.exception("job %s failed", job_id)
                job["status"] = "error"
                job["error"] = str(exc)[:500]
                self._put(job_id, {"type": "error", "message": job["error"]})

        self._pool.submit(runner)
        return job_id

    def _put(self, job_id: str, event: dict) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                job["events"].append(event)
        job_queue = self._jobs.get(job_id, {}).get("queue")
        if job_queue is not None:
            job_queue.put(event)

    def _evict_overflow(self) -> None:
        while len(self._order) > self._max_jobs:
            old = self._order.pop(0)
            job = self._jobs.pop(old, None)
            if job is not None and job["status"] != "running":
                job["payload"] = None
                job["files"] = {}

    def get(self, job_id: str) -> Optional[dict]:
        return self._jobs.get(job_id)

    def snapshot(self, job_id: str) -> Optional[dict]:
        """Снимок для GET /api/jobs/{id} (без байтов файлов)."""
        job = self._jobs.get(job_id)
        if job is None:
            return None
        return {"id": job["id"], "kind": job["kind"], "status": job["status"],
                "payload": job["payload"], "error": job["error"],
                "stages": [e["text"] for e in job["events"]
                           if e["type"] == "stage"],
                "files": sorted(job["files"].keys())}

    def stream(self, job_id: str, ping_timeout: float = 15.0) -> Iterator[str]:
        """SSE-генератор: сначала все накопленные события, затем live-хвост.

        Синхронный — StreamingResponse исполняет его в threadpool.
        Завершается событием done/error или после ping_timeout*4 тишины.
        """
        job = self._jobs.get(job_id)
        if job is None:
            yield _sse({"type": "error", "message": "задача не найдена"})
            return
        q: "queue.Queue[dict]" = job["queue"]
        # догоняем накопленное (подписка могла открыться позже старта)
        for event in list(job["events"]):
            yield _sse(event)
            if event["type"] in ("done", "error"):
                return
        silence = 0.0
        while silence < ping_timeout * 4:
            try:
                event = q.get(timeout=ping_timeout)
                silence = 0.0
            except queue.Empty:
                silence += ping_timeout
                yield ": ping\n\n"
                continue
            yield _sse(event)
            if event["type"] in ("done", "error"):
                return

    def shutdown(self, wait: bool = False) -> None:
        self._pool.shutdown(wait=wait, cancel_futures=True)


class PendingUploads:
    """Байты, ожидающие ответа на вопрос «с НДС?» (аналог pending_uploads бота).

    Ключ — токен загрузки; TTL 10 минут, просроченные записи удаляются
    при каждом обращении. Хранение в памяти процесса — для двух аналитиков
    и файлов до нескольких десятков МБ этого достаточно.
    """

    TTL_S = 600

    def __init__(self) -> None:
        self._items: dict[str, tuple[bytes, str, float]] = {}
        self._lock = threading.Lock()

    def put(self, data: bytes, filename: str) -> str:
        token = uuid.uuid4().hex[:12]
        with self._lock:
            self._purge()
            self._items[token] = (data, filename, time.time())
        return token

    def pop(self, token: str) -> Optional[tuple[bytes, str]]:
        with self._lock:
            self._purge()
            item = self._items.pop(token, None)
        return (item[0], item[1]) if item else None

    def _purge(self) -> None:
        cutoff = time.time() - self.TTL_S
        for token in [t for t, (_, _, ts) in self._items.items() if ts < cutoff]:
            self._items.pop(token, None)


def _sse(event: dict) -> str:
    import json
    return f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"