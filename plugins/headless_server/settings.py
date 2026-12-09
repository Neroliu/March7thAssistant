"""Thread-safe JSON settings store with M7A_* / CGM_* environment overrides."""

from __future__ import annotations

import copy
import json
import os
import re
import threading
from pathlib import Path
from typing import Any


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def sanitize_account_tag(tag: str | None) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", (tag or "default").strip()).strip("._-")
    return cleaned or "default"


DEFAULT_SETTINGS: dict[str, Any] = {
    "server": {
        "host": "0.0.0.0",
        "port": 5075,
        "access_token": "",
    },
    "cloud": {
        "url": "https://sr.mihoyo.com/cloud",
        "headless": True,
        "mute_audio": True,
        "account_tag": "default",
        "browser_path": "",
        "driver_path": "",
        "profile_root": "browser_profiles",
        "cdp_url": "",
        "use_paid_time": False,
        "max_queue_time": 60,
        "login_timeout": 20,
    },
    "scheduler": {
        "enabled": False,
        "daily_time": "05:00",
        "tasks": ["main"],
        "exit_browser_after": True,
    },
    "worker": {
        "isolate_worker": True,
        "stop_grace_seconds": 15,
    },
}


class PluginSettingsStore:
    """Persists headless server settings and overlays environment variables."""

    def __init__(self, path: str | Path = "configs/headless_server.json"):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS)
        self._load()

    def _load(self) -> None:
        with self._lock:
            loaded: dict[str, Any] = {}
            if self.path.is_file():
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        loaded = raw
                except Exception:
                    loaded = {}
            self._data = _deep_merge(DEFAULT_SETTINGS, loaded)
            self._apply_env_overrides()

    def _apply_env_overrides(self) -> None:
        srv = self._data.setdefault("server", {})
        if os.environ.get("M7A_HOST"):
            srv["host"] = os.environ["M7A_HOST"].strip()
        if os.environ.get("M7A_PORT", "").strip().isdigit():
            srv["port"] = int(os.environ["M7A_PORT"].strip())
        if os.environ.get("M7A_ACCESS_TOKEN") is not None and os.environ.get("M7A_ACCESS_TOKEN", "").strip():
            srv["access_token"] = os.environ["M7A_ACCESS_TOKEN"].strip()

        cloud = self._data.setdefault("cloud", {})
        if os.environ.get("M7A_CLOUD_URL"):
            cloud["url"] = os.environ["M7A_CLOUD_URL"].strip()
        if os.environ.get("M7A_HEADLESS") is not None:
            cloud["headless"] = _env_bool("M7A_HEADLESS", True)
        elif os.environ.get("MARCH7TH_BROWSER_HEADLESS_ENABLE") is not None:
            cloud["headless"] = _env_bool("MARCH7TH_BROWSER_HEADLESS_ENABLE", True)
        if os.environ.get("M7A_MUTE_AUDIO") is not None:
            cloud["mute_audio"] = _env_bool("M7A_MUTE_AUDIO", True)
        if os.environ.get("M7A_ACCOUNT_TAG"):
            cloud["account_tag"] = sanitize_account_tag(os.environ["M7A_ACCOUNT_TAG"])
        if os.environ.get("M7A_BROWSER_PATH") or os.environ.get("MARCH7TH_BROWSER_PATH"):
            cloud["browser_path"] = (
                os.environ.get("M7A_BROWSER_PATH") or os.environ.get("MARCH7TH_BROWSER_PATH") or ""
            ).strip()
        if os.environ.get("M7A_DRIVER_PATH") or os.environ.get("MARCH7TH_DRIVER_PATH"):
            cloud["driver_path"] = (
                os.environ.get("M7A_DRIVER_PATH") or os.environ.get("MARCH7TH_DRIVER_PATH") or ""
            ).strip()
        if os.environ.get("M7A_PROFILE_ROOT"):
            cloud["profile_root"] = os.environ["M7A_PROFILE_ROOT"].strip()
        cdp = (os.environ.get("M7A_CDP_URL") or os.environ.get("CGM_BROWSER_CDP_URL") or "").strip()
        if cdp:
            cloud["cdp_url"] = cdp
        if os.environ.get("M7A_USE_PAID_TIME") is not None:
            cloud["use_paid_time"] = _env_bool("M7A_USE_PAID_TIME", False)
        elif os.environ.get("MARCH7TH_CLOUD_GAME_USE_PAID_TIME") is not None:
            cloud["use_paid_time"] = _env_bool("MARCH7TH_CLOUD_GAME_USE_PAID_TIME", False)

        sched = self._data.setdefault("scheduler", {})
        if os.environ.get("M7A_DAILY_TIME"):
            sched["enabled"] = True
            sched["daily_time"] = os.environ["M7A_DAILY_TIME"].strip()
        if os.environ.get("M7A_DAILY_TASKS"):
            tasks = [t.strip() for t in os.environ["M7A_DAILY_TASKS"].split(",") if t.strip()]
            if tasks:
                sched["tasks"] = tasks

        worker = self._data.setdefault("worker", {})
        if os.environ.get("M7A_ISOLATE_TASK_WORKER") is not None:
            worker["isolate_worker"] = _env_bool("M7A_ISOLATE_TASK_WORKER", True)

    def get(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

    def public_dict(self) -> dict[str, Any]:
        data = self.get()
        tok = (data.get("server") or {}).get("access_token") or ""
        if tok:
            data["server"]["access_token"] = "***"
        return data

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("settings patch must be an object")
        with self._lock:
            clean_patch = copy.deepcopy(patch)
            srv_patch = clean_patch.get("server")
            if isinstance(srv_patch, dict) and srv_patch.get("access_token") == "***":
                srv_patch.pop("access_token", None)
            cloud_patch = clean_patch.get("cloud")
            if isinstance(cloud_patch, dict) and "account_tag" in cloud_patch:
                cloud_patch["account_tag"] = sanitize_account_tag(str(cloud_patch["account_tag"]))
            self._data = _deep_merge(self._data, clean_patch)
            self._save()
            return self.public_dict()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)
