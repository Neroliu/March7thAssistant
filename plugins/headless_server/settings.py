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
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", (tag or "default").strip()).strip("_")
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
        "login_cdp_url": "",
        "transport_mode": "browser",
        "native_sidecar_url": "",
        "native_sidecar_token": "",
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
        "stop_grace_seconds": 4,
    },
}

# Orchestration fields injected via environment variables must stay memory-only
# and never be written back to headless_server.json on save().
_ORCHESTRATION_ENV_KEYS: tuple[tuple[str, str], ...] = (
    ("server", "host"),
    ("server", "port"),
    ("server", "access_token"),
    ("cloud", "cdp_url"),
    ("cloud", "login_cdp_url"),
    ("cloud", "transport_mode"),
    ("cloud", "native_sidecar_url"),
    ("cloud", "native_sidecar_token"),
    ("cloud", "profile_root"),
    ("cloud", "browser_path"),
    ("cloud", "driver_path"),
)


class PluginSettingsStore:
    """Persists headless server settings and overlays environment variables in memory only."""

    def __init__(self, path: str | Path = "configs/headless_server.json"):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._persisted: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS)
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
            self._persisted = _deep_merge(DEFAULT_SETTINGS, loaded)

    def _apply_env_overrides(self, data: dict[str, Any]) -> dict[str, Any]:
        srv = data.setdefault("server", {})
        if os.environ.get("M7A_HOST"):
            srv["host"] = os.environ["M7A_HOST"].strip()
        if os.environ.get("M7A_PORT", "").strip().isdigit():
            srv["port"] = int(os.environ["M7A_PORT"].strip())
        if "M7A_ACCESS_TOKEN" in os.environ:
            srv["access_token"] = os.environ["M7A_ACCESS_TOKEN"].strip()

        cloud = data.setdefault("cloud", {})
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
        browser_env = (
            os.environ.get("M7A_BROWSER_PATH")
            or os.environ.get("MARCH7TH_BROWSER_PATH")
            or os.environ.get("CGM_BROWSER_PATH")
            or ""
        ).strip()
        if browser_env:
            cloud["browser_path"] = browser_env
        driver_env = (os.environ.get("M7A_DRIVER_PATH") or os.environ.get("MARCH7TH_DRIVER_PATH") or "").strip()
        if driver_env:
            cloud["driver_path"] = driver_env
        if os.environ.get("M7A_PROFILE_ROOT"):
            cloud["profile_root"] = os.environ["M7A_PROFILE_ROOT"].strip()
        # Explicit empty M7A_CDP_URL="" or CGM_BROWSER_CDP_URL="" disables CDP even if disk has a stale value.
        if "M7A_CDP_URL" in os.environ or "CGM_BROWSER_CDP_URL" in os.environ:
            raw_cdp = os.environ.get("M7A_CDP_URL")
            if raw_cdp is None:
                raw_cdp = os.environ.get("CGM_BROWSER_CDP_URL", "")
            cloud["cdp_url"] = raw_cdp.strip()
        # Explicit empty M7A_LOGIN_CDP_URL="" or CGM_LOGIN_BROWSER_CDP_URL="" disables dedicated login CDP.
        if "M7A_LOGIN_CDP_URL" in os.environ or "CGM_LOGIN_BROWSER_CDP_URL" in os.environ:
            raw_login_cdp = os.environ.get("M7A_LOGIN_CDP_URL")
            if raw_login_cdp is None:
                raw_login_cdp = os.environ.get("CGM_LOGIN_BROWSER_CDP_URL", "")
            cloud["login_cdp_url"] = raw_login_cdp.strip()
        if "M7A_TRANSPORT_MODE" in os.environ or "CGM_TRANSPORT_MODE" in os.environ:
            raw_mode = os.environ.get("M7A_TRANSPORT_MODE")
            if raw_mode is None or not raw_mode.strip():
                raw_mode = os.environ.get("CGM_TRANSPORT_MODE", "")
            norm_mode = raw_mode.strip().lower()
            cloud["transport_mode"] = "native" if norm_mode == "native" else "browser"
        if "M7A_NATIVE_SIDECAR_URL" in os.environ or "CGM_NATIVE_SIDECAR_URL" in os.environ:
            raw_sidecar_url = os.environ.get("M7A_NATIVE_SIDECAR_URL")
            if raw_sidecar_url is None:
                raw_sidecar_url = os.environ.get("CGM_NATIVE_SIDECAR_URL", "")
            cloud["native_sidecar_url"] = raw_sidecar_url.strip()
        if "M7A_NATIVE_SIDECAR_TOKEN" in os.environ or "CGM_NATIVE_SIDECAR_TOKEN" in os.environ:
            raw_sidecar_tok = os.environ.get("M7A_NATIVE_SIDECAR_TOKEN")
            if raw_sidecar_tok is None:
                raw_sidecar_tok = os.environ.get("CGM_NATIVE_SIDECAR_TOKEN", "")
            cloud["native_sidecar_token"] = raw_sidecar_tok.strip()
        if os.environ.get("M7A_USE_PAID_TIME") is not None:
            cloud["use_paid_time"] = _env_bool("M7A_USE_PAID_TIME", False)
        elif os.environ.get("MARCH7TH_CLOUD_GAME_USE_PAID_TIME") is not None:
            cloud["use_paid_time"] = _env_bool("MARCH7TH_CLOUD_GAME_USE_PAID_TIME", False)

        sched = data.setdefault("scheduler", {})
        if os.environ.get("M7A_DAILY_TIME"):
            sched["enabled"] = True
            sched["daily_time"] = os.environ["M7A_DAILY_TIME"].strip()
        if os.environ.get("M7A_DAILY_TASKS"):
            tasks = [t.strip() for t in os.environ["M7A_DAILY_TASKS"].split(",") if t.strip()]
            if tasks:
                sched["tasks"] = tasks

        worker = data.setdefault("worker", {})
        if os.environ.get("M7A_ISOLATE_TASK_WORKER") is not None:
            worker["isolate_worker"] = _env_bool("M7A_ISOLATE_TASK_WORKER", True)
        return data

    def get(self) -> dict[str, Any]:
        with self._lock:
            return self._apply_env_overrides(copy.deepcopy(self._persisted))

    def public_dict(self) -> dict[str, Any]:
        data = self.get()
        tok = (data.get("server") or {}).get("access_token") or ""
        if tok:
            data["server"]["access_token"] = "***"
        sidecar_tok = (data.get("cloud") or {}).get("native_sidecar_token") or ""
        if sidecar_tok:
            data["cloud"]["native_sidecar_token"] = "***"
        return data

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("settings patch must be an object")
        with self._lock:
            clean_patch = copy.deepcopy(patch)
            srv_patch = clean_patch.get("server")
            if isinstance(srv_patch, dict):
                if srv_patch.get("access_token") == "***" or "M7A_ACCESS_TOKEN" in os.environ:
                    srv_patch.pop("access_token", None)
                if os.environ.get("M7A_HOST"):
                    srv_patch.pop("host", None)
                if os.environ.get("M7A_PORT", "").strip().isdigit():
                    srv_patch.pop("port", None)
            cloud_patch = clean_patch.get("cloud")
            if isinstance(cloud_patch, dict):
                if "account_tag" in cloud_patch:
                    cloud_patch["account_tag"] = sanitize_account_tag(str(cloud_patch["account_tag"]))
                if "M7A_CDP_URL" in os.environ or "CGM_BROWSER_CDP_URL" in os.environ:
                    cloud_patch.pop("cdp_url", None)
                if "M7A_LOGIN_CDP_URL" in os.environ or "CGM_LOGIN_BROWSER_CDP_URL" in os.environ:
                    cloud_patch.pop("login_cdp_url", None)
                if "M7A_TRANSPORT_MODE" in os.environ or "CGM_TRANSPORT_MODE" in os.environ:
                    cloud_patch.pop("transport_mode", None)
                elif "transport_mode" in cloud_patch:
                    raw_tm = str(cloud_patch.get("transport_mode") or "").strip().lower()
                    cloud_patch["transport_mode"] = "native" if raw_tm == "native" else "browser"
                if "M7A_NATIVE_SIDECAR_URL" in os.environ or "CGM_NATIVE_SIDECAR_URL" in os.environ:
                    cloud_patch.pop("native_sidecar_url", None)
                if (
                    cloud_patch.get("native_sidecar_token") == "***"
                    or "M7A_NATIVE_SIDECAR_TOKEN" in os.environ
                    or "CGM_NATIVE_SIDECAR_TOKEN" in os.environ
                ):
                    cloud_patch.pop("native_sidecar_token", None)
                if os.environ.get("M7A_PROFILE_ROOT"):
                    cloud_patch.pop("profile_root", None)
                if os.environ.get("M7A_BROWSER_PATH") or os.environ.get("MARCH7TH_BROWSER_PATH") or os.environ.get("CGM_BROWSER_PATH"):
                    cloud_patch.pop("browser_path", None)
                if os.environ.get("M7A_DRIVER_PATH") or os.environ.get("MARCH7TH_DRIVER_PATH"):
                    cloud_patch.pop("driver_path", None)
            self._persisted = _deep_merge(self._persisted, clean_patch)
            self._save()
            return self.public_dict()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        to_write = copy.deepcopy(self._persisted)
        # Never persist env-controlled orchestration secrets/endpoints to disk
        if "M7A_ACCESS_TOKEN" in os.environ:
            to_write.setdefault("server", {})["access_token"] = ""
        if "M7A_CDP_URL" in os.environ or "CGM_BROWSER_CDP_URL" in os.environ:
            to_write.setdefault("cloud", {})["cdp_url"] = ""
        if "M7A_LOGIN_CDP_URL" in os.environ or "CGM_LOGIN_BROWSER_CDP_URL" in os.environ:
            to_write.setdefault("cloud", {})["login_cdp_url"] = ""
        if "M7A_TRANSPORT_MODE" in os.environ or "CGM_TRANSPORT_MODE" in os.environ:
            to_write.setdefault("cloud", {})["transport_mode"] = DEFAULT_SETTINGS["cloud"]["transport_mode"]
        if "M7A_NATIVE_SIDECAR_URL" in os.environ or "CGM_NATIVE_SIDECAR_URL" in os.environ:
            to_write.setdefault("cloud", {})["native_sidecar_url"] = ""
        if "M7A_NATIVE_SIDECAR_TOKEN" in os.environ or "CGM_NATIVE_SIDECAR_TOKEN" in os.environ:
            to_write.setdefault("cloud", {})["native_sidecar_token"] = ""
        if os.environ.get("M7A_PROFILE_ROOT"):
            to_write.setdefault("cloud", {})["profile_root"] = DEFAULT_SETTINGS["cloud"]["profile_root"]
        if os.environ.get("M7A_BROWSER_PATH") or os.environ.get("MARCH7TH_BROWSER_PATH") or os.environ.get("CGM_BROWSER_PATH"):
            to_write.setdefault("cloud", {})["browser_path"] = ""
        if os.environ.get("M7A_DRIVER_PATH") or os.environ.get("MARCH7TH_DRIVER_PATH"):
            to_write.setdefault("cloud", {})["driver_path"] = ""
        if os.environ.get("M7A_HOST"):
            to_write.setdefault("server", {})["host"] = DEFAULT_SETTINGS["server"]["host"]
        if os.environ.get("M7A_PORT", "").strip().isdigit():
            to_write.setdefault("server", {})["port"] = DEFAULT_SETTINGS["server"]["port"]
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(to_write, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)
