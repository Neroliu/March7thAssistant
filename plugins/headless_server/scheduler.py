"""Lightweight daily task scheduler for standalone headless server mode."""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Any

logger = logging.getLogger("headless_server.scheduler")


class DailyScheduler:
    """Runs configured M7A tasks once per day at ``scheduler.daily_time`` (HH:MM)."""

    def __init__(self, runtime: Any):
        self.runtime = runtime
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_run_date: str = ""

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="M7aDailyScheduler")
        self._thread.start()
        logger.info("M7A DailyScheduler thread started.")

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def _loop(self) -> None:
        while not self._stop.is_set() and not self.runtime.exit_event.is_set():
            try:
                self.tick(datetime.now())
            except Exception as exc:
                logger.warning("Scheduler tick error: %s", exc)
            self._stop.wait(timeout=20.0)

    def tick(self, now: datetime) -> bool:
        cfg = self.runtime.settings_store.get().get("scheduler") or {}
        if not cfg.get("enabled", False):
            return False
        target = (cfg.get("daily_time") or "05:00").strip()
        today = now.strftime("%Y-%m-%d")
        if self._last_run_date == today:
            return False
        if now.strftime("%H:%M") != target:
            return False

        tasks = list(cfg.get("tasks") or ["main"])
        exit_after = bool(cfg.get("exit_browser_after", True))
        self._last_run_date = today
        logger.info("DailyScheduler triggering tasks %s at %s", tasks, target)
        res = self.runtime.run_tasks_async(tasks, exit_browser_after=exit_after, notify=True)
        return bool(res.get("started"))
