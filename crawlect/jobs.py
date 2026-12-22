"""Background jobs for long-running work (crawls, benchmarks, agent pipelines).

Work runs in daemon threads. The UI polls the job record and the store, so a
browser refresh does not lose progress. Job state lives in process memory; the
store holds the durable record (TestRun, PipelineSession, CrawlJob).
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any, Callable

log = logging.getLogger("crawlect")


class JobRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}

    def submit(self, label: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> str:
        """Run ``fn(*args, report=..., **kwargs)`` in a thread. ``report`` merges
        progress fields into the job's ``meta`` dict."""
        job_id = uuid.uuid4().hex
        state: dict[str, Any] = {
            "id": job_id,
            "label": label,
            "status": "running",
            "result": None,
            "error": None,
            "started_at": time.time(),
            "finished_at": None,
            "meta": {},
        }
        with self._lock:
            self._jobs[job_id] = state

        def report(**meta: Any) -> None:
            with self._lock:
                state["meta"].update(meta)

        def runner() -> None:
            try:
                result = fn(*args, report=report, **kwargs)
                with self._lock:
                    state.update(status="completed", result=result)
            except Exception as exc:  # recorded on the job, shown in the UI
                log.exception("Job %s failed", label)
                with self._lock:
                    state.update(status="failed", error=f"{type(exc).__name__}: {exc}")
            finally:
                with self._lock:
                    state["finished_at"] = time.time()

        threading.Thread(target=runner, name=f"crawlect-{label}-{job_id[:8]}", daemon=True).start()
        return job_id

    def get(self, job_id: str | None) -> dict[str, Any] | None:
        if not job_id:
            return None
        with self._lock:
            job = self._jobs.get(job_id)
            return _copy(job) if job else None

    def is_running(self, job_id: str | None) -> bool:
        job = self.get(job_id)
        return bool(job and job["status"] == "running")


def _copy(job: dict[str, Any]) -> dict[str, Any]:
    return {**job, "meta": dict(job["meta"])}
