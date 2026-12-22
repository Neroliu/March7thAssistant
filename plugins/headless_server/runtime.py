"""Unified lifecycle runtime for March7thAssistant Headless Cloud Server.

Coordinates:
- PluginSettingsStore, M7aTaskCatalog, and CloudBrowserBridge
- Isolated task worker subprocesses (invoking upstream main.py with CDP/profile hooks installed)
- Cooperative pause/resume/stop via M7A's MARCH7TH_CONTROL_FILE protocol
- In-memory LogRingBufferHandler for /api/backend/logs and SSE /api/backend/logs/stream
- Run history inspection from M7A's logs/runs/*.json
"""

from __future__ import annotations

import collections
import json
import logging
import os
import platform
import re
import runpy
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psutil

from plugins.headless_server import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_PARTIAL,
    EXIT_STOPPED,
    EXIT_ZERO_DURATION,
    PLUGIN_VERSION,
)
from plugins.headless_server.cloud_bridge import (
    NO_PLAYTIME_ERROR_MESSAGE,
    CloudBrowserBridge,
    make_exhausted_cloud_quota,
)
from plugins.headless_server.hooks import (
    detect_system_browser_path,
    detect_system_driver_path,
    install_cloud_hooks,
    install_no_notify_hook,
    is_zero_duration_triggered,
    read_quota_file,
    reset_zero_duration_flag,
    write_quota_file,
)
from plugins.headless_server.settings import PluginSettingsStore, sanitize_account_tag
from plugins.headless_server.task_catalog import M7aTaskCatalog

logger = logging.getLogger("headless_server.runtime")

_ZERO_DURATION_REASONS = frozenset(
    {
        "cloud_game_paid_time_exhausted",
        "cloud_game_zero_duration",
        "cloud_time_exhausted",
        "no_playtime",
        "zero_duration",
    }
)
_ZERO_DURATION_ERROR_HINTS = (
    "剩余时长为 0",
    "剩余时长为0",
    "无畅玩卡且可用游戏时长为 0",
    "可用游戏时长为 0",
    "付费时长已耗尽",
    "星云币时长不足",
    "无法消耗免费时长",
    "免费时长已用完且无付费时长",
)


def _session_indicates_zero_duration(record: dict[str, Any] | None) -> bool:
    if not isinstance(record, dict):
        return False
    reason = str(record.get("reason") or "").strip().lower()
    if reason in _ZERO_DURATION_REASONS:
        return True
    err = str(record.get("error") or "")
    return any(hint in err for hint in _ZERO_DURATION_ERROR_HINTS)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_ERROR_MARKER_RE = re.compile(r"\|\s*ERROR\s*\|\s*(.+)$")
_LEVEL_MARKER_RE = re.compile(r"\|\s*(?:WARNING|WARN|INFO|DEBUG|CRITICAL)\s*\|\s*(.+)$")
_GENERIC_PARTIAL_WRAPPERS = frozenset({"日常准备未完成"})


def _summarize_partial_warnings(tail_errors: collections.deque[str] | list[str], *, task_name: str = "") -> str:
    """Build a concise warning summary from worker tail error lines.

    Extracts messages after ``| ERROR |`` when present, deduplicates them, and places
    specific inner sub-step errors ahead of generic wrapper messages (e.g. ``日常准备未完成``).
    """
    error_msgs: list[str] = []
    fallback_msgs: list[str] = []
    for raw in tail_errors:
        clean = _ANSI_ESCAPE_RE.sub("", raw or "").strip()
        if not clean:
            continue
        m_err = _ERROR_MARKER_RE.search(clean)
        if m_err:
            msg = m_err.group(1).strip()
            if msg and msg not in error_msgs:
                error_msgs.append(msg)
            continue
        m_lvl = _LEVEL_MARKER_RE.search(clean)
        msg = m_lvl.group(1).strip() if m_lvl else clean
        if msg and msg not in fallback_msgs:
            fallback_msgs.append(msg)

    msgs = error_msgs or fallback_msgs
    if not msgs:
        return f"任务 {task_name} 部分步骤未完成" if task_name else "部分步骤未完成"

    specific = [m for m in msgs if m not in _GENERIC_PARTIAL_WRAPPERS]
    wrappers = [m for m in msgs if m in _GENERIC_PARTIAL_WRAPPERS]
    ordered = (specific[-3:] + wrappers) if specific else wrappers
    summary = "；".join(ordered)
    if len(summary) > 300:
        summary = summary[:297] + "..."
    return summary


class LogRingBufferHandler(logging.Handler):
    """Captures recent log lines in memory for HTTP /logs and SSE /logs/stream."""

    def __init__(self, maxlen: int = 800):
        super().__init__()
        self._lock = threading.Lock()
        self._entries: collections.deque[dict[str, Any]] = collections.deque(maxlen=maxlen)
        self._seq: int = 0
        self._subscribers: list[collections.deque[dict[str, Any]]] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()
        self._push(msg, level=record.levelname, logger_name=record.name, created=record.created)

    def append_raw(self, message: str, *, level: str = "INFO", logger_name: str = "worker") -> None:
        clean = (message or "").rstrip("\r\n")
        if not clean:
            return
        inferred = level
        upper = clean.upper()
        if " | ERROR " in upper or "[ERROR]" in upper:
            inferred = "ERROR"
        elif " | WARNING " in upper or "[WARNING]" in upper:
            inferred = "WARNING"
        elif " | DEBUG " in upper or "[DEBUG]" in upper:
            inferred = "DEBUG"
        self._push(clean, level=inferred, logger_name=logger_name, created=time.time())

    def _push(self, message: str, *, level: str, logger_name: str, created: float) -> None:
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "time": datetime.fromtimestamp(created).strftime("%Y-%m-%d %H:%M:%S"),
                "level": level,
                "logger": logger_name,
                "message": message,
            }
            self._entries.append(entry)
            for q in list(self._subscribers):
                q.append(entry)

    def recent(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._entries)[-max(1, int(limit)) :]

    def subscribe(self) -> collections.deque[dict[str, Any]]:
        q: collections.deque[dict[str, Any]] = collections.deque(maxlen=300)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: collections.deque[dict[str, Any]]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)


class HeadlessRuntime:
    """Central facade consumed by main_headless.py (CLI/Worker) and server.py (HTTP)."""

    def __init__(
        self,
        *,
        repo_root: str | Path | None = None,
        data_dir: str | Path | None = None,
        configs_dir: str | Path = "configs",
        logs_dir: str | Path = "logs",
        settings_path: str | Path | None = None,
    ):
        self.repo_root = Path(repo_root).resolve() if repo_root else Path(__file__).resolve().parents[2]
        env_data_dir = (os.environ.get("M7A_DATA_DIR") or "").strip()
        if data_dir:
            self.data_dir = Path(data_dir).expanduser().resolve()
        elif env_data_dir:
            self.data_dir = Path(env_data_dir).expanduser().resolve()
        else:
            self.data_dir = (self.repo_root / "userdata").resolve()

        self.configs_dir = Path(configs_dir).expanduser()
        if not self.configs_dir.is_absolute():
            self.configs_dir = (self.repo_root / self.configs_dir).resolve()

        self.logs_dir = Path(logs_dir).expanduser()
        if not self.logs_dir.is_absolute():
            self.logs_dir = (self.repo_root / self.logs_dir).resolve()

        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.configs_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)

        eff_settings = Path(settings_path) if settings_path else (self.configs_dir / "headless_server.json")
        self.settings_store = PluginSettingsStore(eff_settings)
        self.task_catalog = M7aTaskCatalog(self.repo_root, self.data_dir)
        self.task_catalog.ensure_config_exists()
        self.cloud = CloudBrowserBridge(
            self.settings_store,
            repo_root=self.repo_root,
            logs_dir=self.data_dir / "logs",
        )

        self.exit_event = threading.Event()
        self.log_buffer = LogRingBufferHandler(maxlen=800)
        self.log_buffer.setFormatter(logging.Formatter("%(message)s"))
        root_logger = logging.getLogger()
        if self.log_buffer not in root_logger.handlers:
            root_logger.addHandler(self.log_buffer)

        self._task_lock = threading.RLock()
        self._runner_thread: threading.Thread | None = None
        self._active_proc: subprocess.Popen[str] | None = None
        self._stop_requested = threading.Event()
        self._control_file: Path | None = None
        self._preview_file: Path | None = None
        self._quota_file: Path | None = None
        self._task_state: dict[str, Any] = {
            "running": False,
            "paused": False,
            "control_state": "idle",
            "tasks": [],
            "current_task": "",
            "workflow_name": "",
            "account_tag": "default",
            "run_id": "",
            "pid": None,
            "started_at": "",
            "finished_at": "",
            "started_monotonic": 0.0,
            "last_exit_code": None,
            "last_error": "",
            "error": "",
            "last_warning": "",
            "warning": "",
            "last_result": "",
            "cloud_quota": None,
        }

    def get_m7a_version(self) -> str:
        ver_file = self.repo_root / "assets" / "config" / "version.txt"
        if ver_file.is_file():
            try:
                return ver_file.read_text(encoding="utf-8").strip()
            except OSError:
                pass
        return "unknown"

    def get_settings_public(self) -> dict[str, Any]:
        return self.settings_store.public_dict()

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        return self.settings_store.update(patch)

    def get_cloud_status(self, *, live: bool = True) -> dict[str, Any]:
        # Avoid fighting over chromedriver while an isolated task worker owns the same browser
        task_running = self.is_task_running()
        if task_running and not self.cloud.has_dedicated_login_cdp():
            st = self.cloud.get_status(live=False)
            st["worker_active"] = True
            worker_quota = self.get_task_status().get("cloud_quota")
            if isinstance(worker_quota, dict) and worker_quota.get("checked"):
                st["cloud_quota"] = worker_quota
            return st
        st = self.cloud.get_status(live=live)
        st["worker_active"] = task_running
        return st

    def ensure_browser_started(
        self,
        *,
        account_tag: str | None = None,
        purpose: str = "login",
    ) -> dict[str, Any]:
        norm = (purpose or "login").strip().lower()
        if norm not in ("login", "task"):
            raise ValueError(f"Unsupported purpose: {purpose}")
        if self.is_task_running():
            if norm == "task" or not self.cloud.has_dedicated_login_cdp():
                raise RuntimeError("当前有任务正在执行，请等待任务结束或先停止任务后再操作浏览器")
        return self.cloud.start(account_tag=account_tag, purpose=norm)

    def stop_browser(self, *, purpose: str = "all") -> dict[str, Any]:
        """Detach/stop browser for the requested purpose ('login' | 'task' | 'all').

        `purpose="login"` ONLY detaches/stops CloudBrowserBridge (parking :9223 tab on
        about:blank and releasing its chromedriver), never touching running task workers on :9222.
        """
        norm = (purpose or "all").strip().lower()
        if norm not in ("login", "task", "all"):
            raise ValueError(f"Unsupported purpose: {purpose}")
        if norm == "login":
            # Only detach/stop CloudBrowserBridge (login session); never stop running tasks
            if self.is_task_running() and not self.cloud.has_dedicated_login_cdp():
                st = self.cloud.get_status(live=False)
                st["purpose"] = "login"
                return st
            st = self.cloud.stop(navigate_blank=True)
            st["purpose"] = "login"
            return st
        if norm == "task":
            # In dual-browser mode, do not disconnect an active login bridge on :9223 when stopping task browser
            if self.cloud.has_dedicated_login_cdp() and self.cloud._connected_cdp_url != self.cloud._cdp_url():
                st = self.cloud.get_status(live=False)
                st["purpose"] = "task"
                return st
            st = self.cloud.stop(navigate_blank=True)
            st["purpose"] = "task"
            return st
        st = self.cloud.stop(navigate_blank=True)
        st["purpose"] = "all"
        return st

    def restart_browser(self, *, account_tag: str | None = None) -> dict[str, Any]:
        if self.is_task_running() and not self.cloud.has_dedicated_login_cdp():
            raise RuntimeError("当前有任务正在执行，请先停止任务")
        return self.cloud.restart(account_tag=account_tag)

    def is_task_running(self) -> bool:
        with self._task_lock:
            return bool(self._task_state["running"])

    def get_task_status(self) -> dict[str, Any]:
        with self._task_lock:
            st = dict(self._task_state)
            started_mono = float(st.pop("started_monotonic", 0.0) or 0.0)
            st["elapsed_seconds"] = round(time.monotonic() - started_mono, 1) if (st["running"] and started_mono > 0) else 0.0
            if st["running"] and self._control_file is not None:
                state_path = Path(str(self._control_file) + ".state")
                if state_path.is_file():
                    try:
                        raw = json.loads(state_path.read_text(encoding="utf-8"))
                        cstate = str(raw.get("state") or "running")
                        st["control_state"] = cstate
                        st["paused"] = cstate in ("pausing", "paused")
                    except Exception:
                        pass
            if st["running"] and self._quota_file is not None:
                live_quota = read_quota_file(self._quota_file)
                if isinstance(live_quota, dict):
                    self._task_state["cloud_quota"] = live_quota
                    st["cloud_quota"] = live_quota
            st["cdp_mode"] = self.cloud.is_cdp_mode()
            return st

    def get_worker_preview_bytes(self) -> bytes | None:
        with self._task_lock:
            pf = self._preview_file
        if pf and pf.is_file():
            try:
                if (time.time() - pf.stat().st_mtime) < 30.0:
                    return pf.read_bytes()
            except OSError:
                pass
        return None

    def get_qrcode_bytes(self) -> bytes | None:
        data = self.cloud.get_qrcode_image()
        if data:
            return data
        for candidate in (self.data_dir / "logs" / "qrcode_login.png", self.logs_dir / "qrcode_login.png"):
            if candidate.is_file():
                try:
                    return candidate.read_bytes()
                except OSError:
                    pass
        return None

    def get_system_info(self) -> dict[str, Any]:
        vm = psutil.virtual_memory()
        cloud_cfg = self.settings_store.get().get("cloud") or {}
        return {
            "app": "March7thAssistant",
            "version": self.get_m7a_version(),
            "plugin_version": PLUGIN_VERSION,
            "platform": platform.platform(),
            "python_version": sys.version.split()[0],
            "data_dir": str(self.data_dir),
            "configs_dir": str(self.configs_dir),
            "logs_dir": str(self.logs_dir),
            "browser_path": detect_system_browser_path(str(cloud_cfg.get("browser_path") or "")),
            "driver_path": detect_system_driver_path(str(cloud_cfg.get("driver_path") or "")),
            "cdp_mode": self.cloud.is_cdp_mode(),
            "transport_mode": str(cloud_cfg.get("transport_mode") or "browser"),
            "native_sidecar_configured": bool(str(cloud_cfg.get("native_sidecar_url") or "").strip()),
            "cloud": self.get_cloud_status(live=False),
            "task": self.get_task_status(),
            "memory_used_mb": round(vm.used / (1024 * 1024), 1),
            "memory_total_mb": round(vm.total / (1024 * 1024), 1),
            "ts": _utc_now_iso(),
        }

    # ── Task Execution via Isolated Worker Subprocess ───────────────────────

    def run_tasks_async(
        self,
        tasks: list[str] | None = None,
        *,
        workflow_name: str = "",
        workflow_step_path: str = "",
        account_tag: str | None = None,
        exit_browser_after: bool = True,
        notify: bool = True,
    ) -> dict[str, Any]:
        resolved_tasks: list[str] = []
        if workflow_name:
            resolved_tasks = []
        else:
            raw_tasks = tasks or ["main"]
            resolved_tasks = [self.task_catalog.resolve_task_id(t) for t in raw_tasks]

        with self._task_lock:
            if self._task_state["running"]:
                return {
                    "started": False,
                    "message": f"已有任务正在运行 ({self._task_state.get('current_task') or self._task_state.get('tasks')})",
                    "status": self.get_task_status(),
                }

            cloud_cfg = self.settings_store.get().get("cloud") or {}
            eff_tag = sanitize_account_tag(account_tag or cloud_cfg.get("account_tag") or "default")
            run_id = f"m7a-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:4]}"
            self._stop_requested.clear()
            self._control_file = self.logs_dir / f".control_{run_id}.json"
            self._preview_file = self.logs_dir / f".preview_{run_id}.jpg"
            self._quota_file = self.logs_dir / f".quota_{run_id}.json"
            self._task_state.update(
                {
                    "running": True,
                    "paused": False,
                    "control_state": "running",
                    "tasks": resolved_tasks,
                    "current_task": workflow_name or (resolved_tasks[0] if resolved_tasks else "main"),
                    "workflow_name": workflow_name,
                    "account_tag": eff_tag,
                    "run_id": run_id,
                    "pid": None,
                    "started_at": _utc_now_iso(),
                    "finished_at": "",
                    "started_monotonic": time.monotonic(),
                    "last_exit_code": None,
                    "last_error": "",
                    "error": "",
                    "last_warning": "",
                    "warning": "",
                    "last_result": "",
                    "cloud_quota": None,
                }
            )

            # Release server-side chromedriver handle before worker touches the browser
            self.cloud.detach_for_worker()

            t = threading.Thread(
                target=self._run_worker_sequence,
                kwargs={
                    "tasks": resolved_tasks,
                    "workflow_name": workflow_name,
                    "workflow_step_path": workflow_step_path,
                    "account_tag": eff_tag,
                    "exit_browser_after": exit_browser_after,
                    "notify": notify,
                    "run_id": run_id,
                },
                daemon=True,
                name=f"M7aTaskWorker-{run_id}",
            )
            self._runner_thread = t
            t.start()

            return {
                "started": True,
                "message": f"已启动任务: {workflow_name or ', '.join(resolved_tasks)}",
                "run_id": run_id,
                "tasks": resolved_tasks,
                "workflow_name": workflow_name,
                "account_tag": eff_tag,
            }

    def _build_worker_env(
        self,
        *,
        account_tag: str,
        control_file: Path,
        quota_file: Path | None = None,
    ) -> dict[str, str]:
        cloud_cfg = self.settings_store.get().get("cloud") or {}
        env = dict(os.environ)
        env.update(
            {
                "PYTHONUNBUFFERED": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "M7A_DATA_DIR": str(self.data_dir),
                "M7A_ACCOUNT_TAG": account_tag,
                "M7A_PROFILE_ROOT": str(cloud_cfg.get("profile_root") or "browser_profiles"),
                "M7A_CLOUD_URL": str(cloud_cfg.get("url") or "https://sr.mihoyo.com/cloud"),
                "MARCH7TH_DOCKER_STARTED": "true",
                "MARCH7TH_NON_INTERACTIVE": "1",
                "MARCH7TH_CLOUD_GAME_ENABLE": "true",
                "MARCH7TH_BROWSER_HEADLESS_ENABLE": "true" if cloud_cfg.get("headless", True) else "false",
                "MARCH7TH_BROWSER_HEADLESS_RESTART_ON_NOT_LOGGED_IN": "false",
                "MARCH7TH_AFTER_FINISH": "None",
                "MARCH7TH_BROWSER_TYPE": "chromium",
                "MARCH7TH_CONTROL_FILE": str(control_file),
            }
        )
        if quota_file is not None:
            env["M7A_QUOTA_FILE"] = str(quota_file)
        if cloud_cfg.get("use_paid_time") is not None:
            env["MARCH7TH_CLOUD_GAME_USE_PAID_TIME"] = "true" if cloud_cfg.get("use_paid_time") else "false"
        cdp_url = self.cloud._cdp_url()
        if cdp_url:
            env["M7A_CDP_URL"] = cdp_url
            env["CGM_BROWSER_CDP_URL"] = cdp_url
        else:
            # Explicit empty string prevents worker from picking up any stale disk cdp_url
            env["M7A_CDP_URL"] = ""
            env["CGM_BROWSER_CDP_URL"] = ""
        # Task worker must always use task CDP (:9222), never the dedicated login CDP (:9223)
        env["M7A_LOGIN_CDP_URL"] = ""
        env["CGM_LOGIN_BROWSER_CDP_URL"] = ""
        transport_mode = "native" if str(cloud_cfg.get("transport_mode") or "").strip().lower() == "native" else "browser"
        env["M7A_TRANSPORT_MODE"] = transport_mode
        env["CGM_TRANSPORT_MODE"] = transport_mode
        sidecar_url = str(cloud_cfg.get("native_sidecar_url") or "").strip()
        sidecar_token = str(cloud_cfg.get("native_sidecar_token") or "").strip()
        env["M7A_NATIVE_SIDECAR_URL"] = sidecar_url
        env["CGM_NATIVE_SIDECAR_URL"] = sidecar_url
        env["M7A_NATIVE_SIDECAR_TOKEN"] = sidecar_token
        env["CGM_NATIVE_SIDECAR_TOKEN"] = sidecar_token
        b_path = detect_system_browser_path(str(cloud_cfg.get("browser_path") or ""))
        d_path = detect_system_driver_path(str(cloud_cfg.get("driver_path") or ""))
        if b_path:
            env["MARCH7TH_BROWSER_PATH"] = b_path
            env["M7A_BROWSER_PATH"] = b_path
        if d_path:
            env["MARCH7TH_DRIVER_PATH"] = d_path
            env["M7A_DRIVER_PATH"] = d_path
        if any(env.get(k) for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy")):
            existing_no_proxy = [
                part.strip()
                for part in (env.get("NO_PROXY") or env.get("no_proxy") or "").split(",")
                if part.strip()
            ]
            for loopback in ("127.0.0.1", "localhost", "::1"):
                if loopback not in existing_no_proxy:
                    existing_no_proxy.append(loopback)
            joined_no_proxy = ",".join(existing_no_proxy)
            env["NO_PROXY"] = joined_no_proxy
            env["no_proxy"] = joined_no_proxy
        return env

    def _run_worker_sequence(
        self,
        *,
        tasks: list[str],
        workflow_name: str,
        workflow_step_path: str,
        account_tag: str,
        exit_browser_after: bool,
        notify: bool,
        run_id: str,
    ) -> None:
        final_rc = EXIT_OK
        final_error = ""
        final_warning = ""
        final_result = "completed"
        last_quota: dict[str, Any] | None = None
        warnings_accum: list[str] = []
        control_file = self._control_file or (self.logs_dir / f".control_{run_id}.json")
        preview_file = self._preview_file or (self.logs_dir / f".preview_{run_id}.jpg")
        quota_file = self._quota_file or (self.logs_dir / f".quota_{run_id}.json")

        units: list[tuple[str, str]] = (
            [("workflow", workflow_name)] if workflow_name else [("task", t) for t in (tasks or ["main"])]
        )

        try:
            for idx, (kind, name) in enumerate(units):
                if self._stop_requested.is_set() or self.exit_event.is_set():
                    final_rc = EXIT_STOPPED
                    final_error = "任务已被停止"
                    final_result = "stopped"
                    break

                is_last = idx == len(units) - 1
                with self._task_lock:
                    self._task_state["current_task"] = name
                    self._task_state["control_state"] = "running"

                # Reset cooperative control file before each unit
                try:
                    control_file.write_text(json.dumps({"command": "resume"}), encoding="utf-8")
                    st_f = Path(str(control_file) + ".state")
                    if st_f.exists():
                        st_f.unlink()
                except OSError:
                    pass

                cmd = [
                    sys.executable,
                    str(self.repo_root / "main_headless.py"),
                    "--worker",
                    "--data-dir",
                    str(self.data_dir),
                    "--configs-dir",
                    str(self.configs_dir),
                    "--logs-dir",
                    str(self.logs_dir),
                    "--account",
                    account_tag,
                    "--preview-file",
                    str(preview_file),
                    "--quota-file",
                    str(quota_file),
                ]
                if kind == "workflow":
                    cmd.extend(["--workflow-name", name])
                    if workflow_step_path:
                        cmd.extend(["--workflow-step-path", workflow_step_path])
                else:
                    cmd.extend(["--task", name])
                if exit_browser_after and is_last:
                    cmd.append("--exit")
                if not notify:
                    cmd.append("--no-notify")

                env = self._build_worker_env(
                    account_tag=account_tag,
                    control_file=control_file,
                    quota_file=quota_file,
                )
                self.log_buffer.append_raw(
                    f"[headless_server] 启动隔离任务进程: {name} (account={account_tag}, run_id={run_id})",
                    level="INFO",
                    logger_name="headless_server.worker",
                )

                popen_kwargs: dict[str, Any] = {
                    "cwd": str(self.repo_root),
                    "env": env,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.STDOUT,
                    "text": True,
                    "encoding": "utf-8",
                    "errors": "replace",
                    "bufsize": 1,
                }
                if sys.platform != "win32":
                    popen_kwargs["start_new_session"] = True

                proc = subprocess.Popen(cmd, **popen_kwargs)
                with self._task_lock:
                    self._active_proc = proc
                    self._task_state["pid"] = proc.pid

                tail_errors: collections.deque[str] = collections.deque(maxlen=15)
                assert proc.stdout is not None
                for line in proc.stdout:
                    clean = line.rstrip("\r\n")
                    if clean:
                        self.log_buffer.append_raw(clean, logger_name=f"m7a.{name}")
                        if "ERROR" in clean or "Exception" in clean or "失败" in clean:
                            tail_errors.append(clean)

                rc = proc.wait()
                observed_quota = read_quota_file(quota_file)
                if isinstance(observed_quota, dict):
                    last_quota = observed_quota
                with self._task_lock:
                    self._active_proc = None
                    self._task_state["pid"] = None
                    if last_quota is not None:
                        self._task_state["cloud_quota"] = last_quota

                if rc == EXIT_OK:
                    self.log_buffer.append_raw(
                        f"[headless_server] 任务 {name} 结束 (exit_code={rc})",
                        level="INFO",
                        logger_name="headless_server.worker",
                    )
                    logger.info("Worker finished: task=%s run_id=%s exit_code=%d", name, run_id, rc)
                    if final_result != "completed_with_warnings":
                        final_result = "completed"
                elif rc == EXIT_STOPPED or self._stop_requested.is_set():
                    self.log_buffer.append_raw(
                        f"[headless_server] 任务 {name} 结束 (exit_code={rc})",
                        level="WARNING",
                        logger_name="headless_server.worker",
                    )
                    logger.warning("Worker stopped: task=%s run_id=%s exit_code=%d", name, run_id, rc)
                    final_rc = EXIT_STOPPED if rc == EXIT_PARTIAL else rc
                    final_error = "任务已被停止"
                    final_result = "stopped"
                    break
                elif rc == EXIT_ZERO_DURATION:
                    final_rc = EXIT_ZERO_DURATION
                    final_error = NO_PLAYTIME_ERROR_MESSAGE
                    final_result = "no_playtime"
                    if last_quota is None:
                        last_quota = make_exhausted_cloud_quota(NO_PLAYTIME_ERROR_MESSAGE)
                    elif last_quota.get("exhausted") is not True:
                        last_quota = {
                            **last_quota,
                            "checked": True,
                            "has_pass": False,
                            "remaining_minutes": 0,
                            "remaining_text": "0分钟",
                            "can_play": False,
                            "exhausted": True,
                        }
                    self.log_buffer.append_raw(
                        f"[headless_server] 任务 {name} 提前停止：{NO_PLAYTIME_ERROR_MESSAGE}",
                        level="WARNING",
                        logger_name="headless_server.worker",
                    )
                    logger.warning("Worker aborted (no playtime): task=%s run_id=%s exit_code=%d", name, run_id, rc)
                    break
                elif rc == EXIT_PARTIAL:
                    step_warning = _summarize_partial_warnings(tail_errors, task_name=name)
                    if step_warning and step_warning not in warnings_accum:
                        warnings_accum.append(step_warning)
                    final_warning = "；".join(warnings_accum)
                    final_result = "completed_with_warnings"
                    self.log_buffer.append_raw(
                        f"[headless_server] 任务 {name} 结束（存在非致命步骤警告: {step_warning}）",
                        level="WARNING",
                        logger_name="headless_server.worker",
                    )
                    logger.warning(
                        "Worker finished with non-fatal step warnings: task=%s run_id=%s warning=%s",
                        name,
                        run_id,
                        step_warning,
                    )
                else:
                    self.log_buffer.append_raw(
                        f"[headless_server] 任务 {name} 结束 (exit_code={rc})",
                        level="ERROR",
                        logger_name="headless_server.worker",
                    )
                    logger.error(
                        "Worker failed: task=%s run_id=%s exit_code=%d last_error=%s",
                        name,
                        run_id,
                        rc,
                        tail_errors[-1] if tail_errors else "",
                    )
                    final_rc = rc
                    final_error = tail_errors[-1] if tail_errors else f"任务 {name} 执行失败 (exit_code={rc})"
                    final_result = "failed"
                    break
        except Exception as exc:
            logger.exception("Worker orchestration error")
            final_rc = EXIT_ERROR
            final_error = str(exc)
            final_result = "failed"
        finally:
            if last_quota is None:
                final_q = read_quota_file(quota_file)
                if isinstance(final_q, dict):
                    last_quota = final_q
            for cleanup in (control_file, Path(str(control_file) + ".state"), preview_file, quota_file):
                try:
                    if cleanup.exists():
                        cleanup.unlink()
                except OSError:
                    pass
            with self._task_lock:
                self._active_proc = None
                self._control_file = None
                self._preview_file = None
                self._quota_file = None
                self._task_state.update(
                    {
                        "running": False,
                        "paused": False,
                        "control_state": "idle",
                        "pid": None,
                        "finished_at": _utc_now_iso(),
                        "last_exit_code": final_rc,
                        "last_error": final_error,
                        "error": final_error,
                        "last_warning": final_warning,
                        "warning": final_warning,
                        "last_result": final_result,
                        "cloud_quota": last_quota,
                    }
                )

    def _write_control_command(self, command: str) -> bool:
        with self._task_lock:
            cf = self._control_file
        if cf is None:
            return False
        try:
            tmp = cf.with_suffix(".tmp")
            tmp.write_text(json.dumps({"command": command}), encoding="utf-8")
            os.replace(tmp, cf)
            return True
        except OSError:
            return False

    def pause_tasks(self) -> dict[str, Any]:
        if not self.is_task_running():
            return {"ok": False, "message": "当前没有运行中的任务"}
        ok = self._write_control_command("pause")
        with self._task_lock:
            if ok:
                self._task_state["paused"] = True
                self._task_state["control_state"] = "pausing"
        return {"ok": ok, "message": "已发送暂停指令" if ok else "发送暂停指令失败", "status": self.get_task_status()}

    def resume_tasks(self) -> dict[str, Any]:
        if not self.is_task_running():
            return {"ok": False, "message": "当前没有运行中的任务"}
        ok = self._write_control_command("resume")
        with self._task_lock:
            if ok:
                self._task_state["paused"] = False
                self._task_state["control_state"] = "running"
        return {"ok": ok, "message": "已发送继续指令" if ok else "发送继续指令失败", "status": self.get_task_status()}

    def stop_tasks(self, *, grace_seconds: float | None = None) -> dict[str, Any]:
        self._stop_requested.set()
        with self._task_lock:
            proc = self._active_proc
            runner = self._runner_thread
            running = self._task_state["running"]

        if not running and proc is None:
            return {"stopped": False, "message": "当前没有运行中的任务", "status": self.get_task_status()}

        # Step 1: Cooperative stop via M7A native control file
        self._write_control_command("stop")
        worker_cfg = self.settings_store.get().get("worker") or {}
        grace = float(grace_seconds if grace_seconds is not None else worker_cfg.get("stop_grace_seconds", 4.0))
        grace = max(0.5, min(grace, 5.0))

        if proc is not None and proc.poll() is None:
            deadline = time.monotonic() + grace
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.15)

            if proc.poll() is None:
                logger.warning("Worker pid=%d did not stop cooperatively within %.1fs; terminating", proc.pid, grace)
                try:
                    if sys.platform != "win32":
                        os.killpg(proc.pid, signal.SIGTERM)
                    else:
                        proc.terminate()
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    try:
                        if sys.platform != "win32":
                            os.killpg(proc.pid, signal.SIGKILL)
                        else:
                            proc.kill()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass

        # Wait briefly for worker orchestration thread to finish cleanup & flip running=False
        if runner is not None and runner.is_alive() and runner is not threading.current_thread():
            runner.join(timeout=1.5)

        return {"stopped": True, "message": "已停止当前任务", "status": self.get_task_status()}

    # ── Blocking Worker Execution (invoked by main_headless.py --worker) ────

    def run_tasks_blocking(
        self,
        tasks: list[str] | None = None,
        *,
        workflow_name: str = "",
        workflow_step_path: str = "",
        account_tag: str | None = None,
        exit_browser_after: bool = True,
        notify: bool = True,
        preview_file: str | None = None,
        quota_file: str | None = None,
    ) -> int:
        """Execute a task/workflow inside the current worker process using upstream main.py."""
        cloud_cfg = self.settings_store.get().get("cloud") or {}
        eff_tag = sanitize_account_tag(account_tag or cloud_cfg.get("account_tag") or "default")
        cdp_url = self.cloud._cdp_url()
        eff_quota_file = (quota_file or os.environ.get("M7A_QUOTA_FILE") or "").strip()

        os.environ["M7A_DATA_DIR"] = str(self.data_dir)
        os.environ["MARCH7TH_DOCKER_STARTED"] = "true"
        os.environ["MARCH7TH_NON_INTERACTIVE"] = "1"
        os.environ["MARCH7TH_CLOUD_GAME_ENABLE"] = "true"
        os.environ["MARCH7TH_BROWSER_HEADLESS_ENABLE"] = "true" if cloud_cfg.get("headless", True) else "false"
        os.environ["MARCH7TH_BROWSER_HEADLESS_RESTART_ON_NOT_LOGGED_IN"] = "false"
        os.environ["MARCH7TH_AFTER_FINISH"] = "None"
        os.environ["MARCH7TH_BROWSER_TYPE"] = "chromium"
        os.environ["M7A_CDP_URL"] = cdp_url
        os.environ["CGM_BROWSER_CDP_URL"] = cdp_url
        if eff_quota_file:
            os.environ["M7A_QUOTA_FILE"] = eff_quota_file

        reset_zero_duration_flag()
        # Install zero-invasion CloudGameController hooks BEFORE importing module.game or main.py
        install_cloud_hooks(
            cdp_url=cdp_url,
            profile_root=str(cloud_cfg.get("profile_root") or "browser_profiles"),
            account_tag=eff_tag,
            browser_path=str(cloud_cfg.get("browser_path") or ""),
            driver_path=str(cloud_cfg.get("driver_path") or ""),
            cloud_url=str(cloud_cfg.get("url") or "https://sr.mihoyo.com/cloud"),
            headless=bool(cloud_cfg.get("headless", True)),
            quota_file=eff_quota_file,
            transport_mode=str(cloud_cfg.get("transport_mode") or "browser"),
            native_sidecar_url=str(cloud_cfg.get("native_sidecar_url") or ""),
            native_sidecar_token=str(cloud_cfg.get("native_sidecar_token") or ""),
        )
        if not notify:
            install_no_notify_hook()

        # Optional background preview writer so /api/backend/screenshot works during task execution
        preview_stop = threading.Event()
        preview_thread: threading.Thread | None = None
        if preview_file:
            preview_thread = threading.Thread(
                target=self._worker_preview_loop,
                args=(Path(preview_file), preview_stop),
                daemon=True,
                name="WorkerPreviewLoop",
            )
            preview_thread.start()

        argv = [str(self.repo_root / "main.py"), "--non-interactive", "--after-finish", "None"]
        if workflow_name:
            argv.extend(["--workflow-name", workflow_name])
            if workflow_step_path:
                argv.extend(["--workflow-step-path", workflow_step_path])
        else:
            task_id = self.task_catalog.resolve_task_id((tasks or ["main"])[0])
            argv.insert(1, task_id)

        from module.game.cloud_errors import CloudGamePaidTimeExhaustedError, CloudGameZeroDurationError

        old_argv = list(sys.argv)
        exit_code = EXIT_OK
        try:
            sys.argv = argv
            runpy.run_path(str(self.repo_root / "main.py"), run_name="__main__")
        except (CloudGamePaidTimeExhaustedError, CloudGameZeroDurationError) as exc:
            logger.warning("Worker stopped due to zero cloud playtime: %s", exc)
            if eff_quota_file:
                existing_q = read_quota_file(eff_quota_file)
                if not (isinstance(existing_q, dict) and existing_q.get("exhausted") is True):
                    write_quota_file(eff_quota_file, make_exhausted_cloud_quota(str(exc) or NO_PLAYTIME_ERROR_MESSAGE))
            exit_code = EXIT_ZERO_DURATION
        except SystemExit as exc:
            code = exc.code
            if code is None:
                exit_code = EXIT_OK
            elif isinstance(code, bool):
                exit_code = EXIT_ERROR if code else EXIT_OK
            elif isinstance(code, int):
                exit_code = code
            else:
                logger.error("Worker exited with message: %s", code)
                exit_code = EXIT_ERROR
            if exit_code != EXIT_OK and exit_code != EXIT_ZERO_DURATION:
                mod_runs = sys.modules.get("utils.runs")
                sess = getattr(mod_runs, "_current_session", None)
                rec = getattr(sess, "record", None) or {}
                persisted_q = read_quota_file(eff_quota_file) if eff_quota_file else None
                if (
                    is_zero_duration_triggered()
                    or (isinstance(persisted_q, dict) and persisted_q.get("exhausted") is True)
                    or _session_indicates_zero_duration(rec)
                ):
                    if eff_quota_file and not (isinstance(persisted_q, dict) and persisted_q.get("exhausted") is True):
                        write_quota_file(
                            eff_quota_file,
                            make_exhausted_cloud_quota(str(rec.get("error") or NO_PLAYTIME_ERROR_MESSAGE)),
                        )
                    exit_code = EXIT_ZERO_DURATION
                elif exit_code == EXIT_ERROR and type(code) is int and bool(rec.get("steps_finished")):
                    exit_code = EXIT_PARTIAL
        except Exception:
            logger.exception("Unhandled worker exception")
            exit_code = EXIT_ERROR
        finally:
            sys.argv = old_argv
            preview_stop.set()
            if preview_thread is not None:
                preview_thread.join(timeout=1.5)
            if exit_browser_after:
                try:
                    mod_game = sys.modules.get("module.game")
                    cg = getattr(mod_game, "cloud_game", None)
                    if cg is not None:
                        cg.stop_game()
                except Exception as exc:
                    logger.debug("Worker cleanup stop_game ignored error: %s", exc)

        return exit_code

    @staticmethod
    def _worker_preview_loop(preview_path: Path, stop_event: threading.Event) -> None:
        import base64

        while not stop_event.is_set():
            try:
                mod_game = sys.modules.get("module.game")
                cg = getattr(mod_game, "cloud_game", None)
                if getattr(cg, "_native_mode_active", False):
                    stream = getattr(cg, "_native_stream_client", None)
                    if stream is not None and stream.is_connected():
                        jpg = stream.capture_jpeg(quality=65, width=1280)
                        if jpg:
                            tmp = preview_path.with_suffix(".tmp")
                            tmp.write_bytes(jpg)
                            os.replace(tmp, preview_path)
                    stop_event.wait(timeout=3.0)
                    continue
                drv = getattr(cg, "driver", None)
                if drv is not None:
                    io_lock = getattr(drv, "_m7a_io_lock", None)
                    acquired = False
                    if io_lock is not None:
                        acquired = io_lock.acquire(blocking=False)
                        if not acquired:
                            stop_event.wait(timeout=3.0)
                            continue
                    try:
                        res = drv.execute_cdp_cmd("Page.captureScreenshot", {"format": "jpeg", "quality": 65})
                    finally:
                        if acquired and io_lock is not None:
                            io_lock.release()
                    b64 = res.get("data") if isinstance(res, dict) else None
                    if b64:
                        tmp = preview_path.with_suffix(".tmp")
                        tmp.write_bytes(base64.b64decode(b64))
                        os.replace(tmp, preview_path)
            except Exception:
                pass
            stop_event.wait(timeout=3.0)

    # ── M7A Run Records & Notification Helpers ──────────────────────────────

    def list_runs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        runs_path = self.data_dir / "logs" / "runs"
        if not runs_path.is_dir():
            return []
        files = sorted(runs_path.glob("*.json"), key=lambda p: p.name, reverse=True)
        out: list[dict[str, Any]] = []
        for f in files:
            if f.name == "active.json":
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    out.append(data)
            except Exception:
                continue
            if len(out) >= max(1, int(limit)):
                break
        return out

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        safe = os.path.basename(run_id)
        f = self.data_dir / "logs" / "runs" / f"{safe}.json"
        if not f.is_file():
            return None
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            log_file = self.data_dir / "logs" / "runs" / f"{safe}.log"
            if isinstance(data, dict) and log_file.is_file():
                lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
                data["log_tail"] = lines[-200:]
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def send_test_notification(self) -> dict[str, Any]:
        return self.run_tasks_async(["notify"], exit_browser_after=False, notify=True)

    # ── Remote Operator Helpers ─────────────────────────────────────────────

    def operator_list(self) -> list[dict[str, Any]]:
        return self.cloud.operator_methods()

    def operator_help(self, method: str) -> dict[str, Any] | None:
        for item in self.cloud.operator_methods():
            if item["name"] == method:
                return item
        return None

    def operator_call(self, method: str, params: dict[str, Any] | None = None) -> tuple[bool, str, Any]:
        if self.is_task_running() and not self.cloud.has_dedicated_login_cdp():
            return False, "Task worker is running; stop or wait before invoking remote operator", None
        return self.cloud.operator_call(method, params)

    def shutdown(self) -> None:
        self.exit_event.set()
        try:
            # Keep total shutdown strictly under ProcessManager's 10s SIGKILL window
            self.stop_tasks(grace_seconds=3.0)
        except Exception:
            pass
        try:
            self.cloud.stop(navigate_blank=True)
        except Exception:
            pass
