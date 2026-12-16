"""SQLite-хранилище: гео-кэш, кэш ATI, направления, ставки 1С, выгрузки 1С."""

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS geo_cache (
    key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ati_cache (
    key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS routes (
    key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS datasets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    uploaded_at INTEGER NOT NULL,
    vat_included INTEGER NOT NULL,
    summary TEXT NOT NULL,
    shipments TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    uploaded_at INTEGER NOT NULL,
    meta TEXT NOT NULL,
    routes TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS manual_ati (
    key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS arm_routes (
    key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS bulk_etalons (
    key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    # --- generic cache ---
    def cache_get(self, table: str, key: str, ttl: int):
        assert table in ("geo_cache", "ati_cache")
        with self._lock:
            row = self._conn.execute(
                f"SELECT payload, ts FROM {table} WHERE key = ?", (key,)
            ).fetchone()
        if not row:
            return None
        if ttl > 0 and time.time() - row["ts"] > ttl:
            return None
        try:
            return json.loads(row["payload"])
        except json.JSONDecodeError:
            return None

    def cache_set(self, table: str, key: str, payload) -> None:
        assert table in ("geo_cache", "ati_cache")
        with self._lock:
            self._conn.execute(
                f"INSERT OR REPLACE INTO {table} (key, payload, ts) VALUES (?, ?, ?)",
                (key, json.dumps(payload, ensure_ascii=False), int(time.time())),
            )
            self._conn.commit()

    # --- routes (направления + установленная ставка 1С) ---
    def route_get(self, key: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM routes WHERE key = ?", (key,)
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def route_set(self, key: str, payload: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO routes (key, payload, updated_at) VALUES (?, ?, ?)",
                (key, json.dumps(payload, ensure_ascii=False), int(time.time())),
            )
            self._conn.commit()

    def routes_list(self):
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, payload, updated_at FROM routes ORDER BY updated_at DESC"
            ).fetchall()
        out = []
        for r in rows:
            try:
                out.append((r["key"], json.loads(r["payload"]), r["updated_at"]))
            except json.JSONDecodeError:
                continue
        return out

    # --- datasets (выгрузки 1С) ---
    def dataset_add(self, filename: str, vat_included: bool, summary: dict, shipments: list) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO datasets (filename, uploaded_at, vat_included, summary, shipments) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    filename,
                    int(time.time()),
                    1 if vat_included else 0,
                    json.dumps(summary, ensure_ascii=False),
                    json.dumps(shipments, ensure_ascii=False),
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def datasets_list(self, limit: int = 20):
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, filename, uploaded_at, vat_included, summary FROM datasets "
                "ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def dataset_existing_order_numbers(self) -> set:
        """Номера заказов («Заказ на ТС.Номер») из всех загруженных датасетов."""
        out: set = set()
        with self._lock:
            rows = self._conn.execute("SELECT shipments FROM datasets").fetchall()
        for r in rows:
            try:
                for s in json.loads(r["shipments"]):
                    n = s.get("order_number")
                    if n:
                        out.add(str(n))
            except json.JSONDecodeError:
                continue
        return out

    def dataset_uploaded_at_map(self) -> dict:
        """{dataset_id: uploaded_at} — для водяных меток плановых проверок."""
        with self._lock:
            rows = self._conn.execute("SELECT id, uploaded_at FROM datasets").fetchall()
        return {r["id"]: r["uploaded_at"] for r in rows}

    def dataset_delete_all(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM datasets")
            self._conn.commit()
            return cur.rowcount

    def table_last_ts(self, table: str) -> Optional[int]:
        """Метка времени последней записи в таблице (для проверки свежести)."""
        col = {"datasets": "uploaded_at", "reports": "uploaded_at",
               "arm_routes": "ts", "bulk_etalons": "ts"}.get(table)
        if col is None:
            raise ValueError(f"неизвестная таблица: {table}")
        with self._lock:
            row = self._conn.execute(f"SELECT MAX({col}) AS t FROM {table}").fetchone()
        return row["t"] if row and row["t"] else None

    def meta_set(self, key: str, value) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (key, json.dumps(value, ensure_ascii=False)),
            )
            self._conn.commit()

    def meta_get(self, key: str, default=None):
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return default

    def dataset_shipments(self, dataset_id: int):
        with self._lock:
            row = self._conn.execute(
                "SELECT shipments, vat_included FROM datasets WHERE id = ?", (dataset_id,)
            ).fetchone()
        if not row:
            return None, None
        return json.loads(row["shipments"]), bool(row["vat_included"])

    def all_shipments(self):
        """Все отгрузки из всех выгрузок (для агрегации по направлению)."""
        out = []
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, vat_included, shipments FROM datasets ORDER BY id"
            ).fetchall()
        for r in rows:
            vat = bool(r["vat_included"])
            for s in json.loads(r["shipments"]):
                s["_dataset_id"] = r["id"]
                s["_vat_included"] = vat
                out.append(s)
        return out

    # --- отчёты аналитика («Отклонение_от_Эталонов...xlsx») ---
    def report_add(self, filename: str, meta: dict, routes: list) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO reports (filename, uploaded_at, meta, routes) VALUES (?, ?, ?, ?)",
                (filename, int(time.time()),
                 json.dumps(meta, ensure_ascii=False),
                 json.dumps(routes, ensure_ascii=False)),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def report_latest(self):
        """(id, filename, uploaded_at, meta, routes) последнего отчёта или None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT id, filename, uploaded_at, meta, routes FROM reports "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"], "filename": row["filename"],
            "uploaded_at": row["uploaded_at"],
            "meta": json.loads(row["meta"]),
            "routes": json.loads(row["routes"]),
        }

    def reports_with_routes(self, limit: int = 50):
        """Полные отчёты с маршрутами (для калибровки по решениям аналитика)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, filename, uploaded_at, meta, routes FROM reports "
                "ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for r in rows:
            try:
                out.append({
                    "id": r["id"], "filename": r["filename"],
                    "uploaded_at": r["uploaded_at"],
                    "meta": json.loads(r["meta"]),
                    "routes": json.loads(r["routes"]),
                })
            except json.JSONDecodeError:
                continue
        return out

    def reports_list(self, limit: int = 10):
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, filename, uploaded_at, meta FROM reports "
                "ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for r in rows:
            try:
                out.append({"id": r["id"], "filename": r["filename"],
                            "uploaded_at": r["uploaded_at"],
                            "meta": json.loads(r["meta"])})
            except json.JSONDecodeError:
                continue
        return out

    # --- ручные ставки АТИ (ввод аналитиком с сайта) ---
    def manual_ati_set(self, key: str, payload: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO manual_ati (key, payload, ts) VALUES (?, ?, ?)",
                (key, json.dumps(payload, ensure_ascii=False), int(time.time())),
            )
            self._conn.commit()

    def manual_ati_get(self, key: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT payload, ts FROM manual_ati WHERE key = ?", (key,)
            ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["payload"]), row["ts"]
        except json.JSONDecodeError:
            return None

    def manual_ati_lookup(self, keys: list) -> Optional[tuple]:
        """Лучшая запись АТИ по списку ключей — с приоритетом источников.

        Приоритет: всё, что НЕ из автозаполнения отчётов (source != "report:*")
        — т.е. ручной /ati, файл /ati, экспорт — всегда побеждает значения,
        автоматически вытащенные из комментариев «Отклонение_от_Эталонов».
        Среди равных по приоритету — самая свежая по ts.
        (Баг 10.12.2026: первый найденный ключ отдавал ставку из отчёта,
        хотя аналитик вручную вносил свежую — Ленинградская→Московская.)
        """
        best = None  # (prio, -ts, payload, ts)
        for k in keys:
            got = self.manual_ati_get(k)
            if not got:
                continue
            payload, ts = got
            src = str((payload or {}).get("source") or "")
            prio = 1 if src.startswith("report") else 0
            cand = (prio, -ts, payload, ts)
            if best is None or (cand[0], cand[1]) < (best[0], best[1]):
                best = cand
        return (best[2], best[3]) if best else None

    def manual_ati_list(self, limit: int = 50):
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, payload, ts FROM manual_ati ORDER BY ts DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            try:
                out.append({"key": r["key"], "payload": json.loads(r["payload"]),
                            "ts": r["ts"]})
            except json.JSONDecodeError:
                continue
        return out

    # --- АРМ и заливка эталонов (полные снапшоты: заменяются целиком) ---
    def arm_replace_all(self, routes: list) -> int:
        now = int(time.time())
        with self._lock:
            self._conn.execute("DELETE FROM arm_routes")
            self._conn.executemany(
                "INSERT OR REPLACE INTO arm_routes (key, payload, ts) VALUES (?, ?, ?)",
                [(r["key"], json.dumps(r, ensure_ascii=False), now) for r in routes],
            )
            self._conn.commit()
        return len(routes)

    def arm_get(self, key: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM arm_routes WHERE key = ?", (key,)
            ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["payload"])
        except json.JSONDecodeError:
            return None

    def arm_all(self, limit: int = 20000):
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload FROM arm_routes LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for r in rows:
            try:
                out.append(json.loads(r["payload"]))
            except json.JSONDecodeError:
                continue
        return out

    def bulk_replace_all(self, rows_list: list) -> int:
        now = int(time.time())
        with self._lock:
            self._conn.execute("DELETE FROM bulk_etalons")
            self._conn.executemany(
                "INSERT OR REPLACE INTO bulk_etalons (key, payload, ts) VALUES (?, ?, ?)",
                [(r["key"], json.dumps(r, ensure_ascii=False), now) for r in rows_list],
            )
            self._conn.commit()
        return len(rows_list)

    def bulk_get(self, key: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM bulk_etalons WHERE key = ?", (key,)
            ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["payload"])
        except json.JSONDecodeError:
            return None

    def bulk_all(self, limit: int = 20000):
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload FROM bulk_etalons LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for r in rows:
            try:
                out.append(json.loads(r["payload"]))
            except json.JSONDecodeError:
                continue
        return out

    def close(self) -> None:
        with self._lock:
            self._conn.close()