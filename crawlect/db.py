"""SQLite-backed record store that replaces the hosted entity API.

Every entity lives in one table as a JSON document. Each record gets an id and
created/updated timestamps, mirroring the shape the old entity API returned.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PIPELINE_SESSION = "PipelineSession"
AGENT_RUN = "AgentRun"
CRAWL_JOB = "CrawlJob"
CRAWLED_DOCUMENT = "CrawledDocument"
TEST_RUN = "TestRun"
QUERY_BENCHMARK = "QueryBenchmark"
CHAT_SESSION = "ChatSession"
CHAT_MESSAGE = "ChatMessage"

ENTITIES = (
    PIPELINE_SESSION,
    AGENT_RUN,
    CRAWL_JOB,
    CRAWLED_DOCUMENT,
    TEST_RUN,
    QUERY_BENCHMARK,
    CHAT_SESSION,
    CHAT_MESSAGE,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    entity TEXT NOT NULL,
    id TEXT NOT NULL,
    created_date TEXT NOT NULL,
    updated_date TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (entity, id)
);
CREATE INDEX IF NOT EXISTS idx_records_entity_created ON records (entity, created_date);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        # One shared connection guarded by a lock: Streamlit reruns and worker
        # threads both touch the store.
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> dict[str, Any]:
        record = json.loads(row["data"])
        record["id"] = row["id"]
        record["created_date"] = row["created_date"]
        record["updated_date"] = row["updated_date"]
        return record

    @staticmethod
    def _order_clause(order: str | None) -> str:
        descending = bool(order) and order.startswith("-")
        # Ordering is by creation time only; unknown sort keys fall back to it.
        direction = "DESC" if descending else "ASC"
        return f"ORDER BY created_date {direction}, rowid {direction}"

    # -- public API --------------------------------------------------------

    def create(self, entity: str, data: dict[str, Any]) -> dict[str, Any]:
        record_id = uuid.uuid4().hex
        stamp = now_iso()
        payload = dict(data)
        with self._lock:
            self._conn.execute(
                "INSERT INTO records (entity, id, created_date, updated_date, data) VALUES (?, ?, ?, ?, ?)",
                (entity, record_id, stamp, stamp, json.dumps(payload, default=str)),
            )
            self._conn.commit()
        return self.get(entity, record_id)  # type: ignore[return-value]

    def get(self, entity: str, record_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM records WHERE entity = ? AND id = ?", (entity, record_id)
            ).fetchone()
        return self._row_to_record(row) if row else None

    def update(self, entity: str, record_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        """Merge ``patch`` into the stored record. Returns None if it does not exist."""
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM records WHERE entity = ? AND id = ?", (entity, record_id)
            ).fetchone()
            if row is None:
                return None
            merged = json.loads(row["data"])
            merged.update(patch)
            self._conn.execute(
                "UPDATE records SET data = ?, updated_date = ? WHERE entity = ? AND id = ?",
                (json.dumps(merged, default=str), now_iso(), entity, record_id),
            )
            self._conn.commit()
        return self.get(entity, record_id)

    def delete(self, entity: str, record_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM records WHERE entity = ? AND id = ?", (entity, record_id))
            self._conn.commit()

    def list(
        self,
        entity: str,
        order: str | None = "-created_date",
        limit: int | None = None,
        where: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM records WHERE entity = ?"
        params: list[Any] = [entity]
        for key, value in (where or {}).items():
            if not key.replace("_", "").isalnum():
                raise ValueError(f"Unsafe field name: {key!r}")
            if value is None:
                sql += f" AND json_extract(data, '$.{key}') IS NULL"
            else:
                sql += f" AND json_extract(data, '$.{key}') = ?"
                params.append(value)
        sql += " " + self._order_clause(order)
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_record(r) for r in rows]

    def count(self, entity: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM records WHERE entity = ?", (entity,)
            ).fetchone()
        return int(row["n"])

    def close(self) -> None:
        with self._lock:
            self._conn.close()
