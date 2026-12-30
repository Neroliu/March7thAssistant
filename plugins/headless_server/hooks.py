"""Zero-invasion runtime hooks for March7thAssistant CloudGameController.

Enables:
1. Attaching Selenium to an external shared Chromium managed by CloudGameManager
   (via M7A_CDP_URL / CGM_BROWSER_CDP_URL) without spawning a second browser or killing
   the shared browser on exit.
2. Per-account browser profile isolation via M7A_PROFILE_ROOT/<account_tag>.
3. Automatic detection of system Chromium & chromedriver on Linux/Docker so
   SeleniumManager never blocks downloading Chrome for Testing at runtime.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from plugins.headless_server import CloudBrowserUnavailableError
from plugins.headless_server.settings import sanitize_account_tag

logger = logging.getLogger("headless_server.hooks")

_HOOK_LOCK_STATE: dict[str, Any] = {
    "installed": False,
    "originals": {},
    "config": {},
    "notify_installed": False,
    "notify_originals": {},
    "zero_duration_triggered": False,
}


def write_quota_file(quota_file: str | Path | None, quota: dict[str, Any]) -> bool:
    """Atomically persist a cloud_quota dict to the sidecar JSON file."""
    if not quota_file or not isinstance(quota, dict):
        return False
    try:
        target = Path(quota_file)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(json.dumps(quota, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, target)
        return True
    except OSError as exc:
        logger.debug("write_quota_file(%s) failed: %s", quota_file, exc)
        return False


def read_quota_file(quota_file: str | Path | None) -> dict[str, Any] | None:
    """Read a cloud_quota dict from the sidecar JSON file if present and valid."""
    if not quota_file:
        return None
    try:
        p = Path(quota_file)
        if not p.is_file():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def is_zero_duration_triggered() -> bool:
    return bool(_HOOK_LOCK_STATE.get("zero_duration_triggered", False))


def reset_zero_duration_flag() -> None:
    _HOOK_LOCK_STATE["zero_duration_triggered"] = False


def parse_cdp_debugger_address(cdp_url: str) -> str:
    """Convert 'http://127.0.0.1:9222' or '127.0.0.1:9222' into Selenium debugger_address 'host:port'."""
    raw = (cdp_url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        return raw.rstrip("/")
    parsed = urlparse(raw)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme in ("https", "wss") else 80)
    return f"{host}:{port}"


def probe_cdp_endpoint(cdp_url: str, *, timeout: float = 2.0) -> bool:
    """Probe a localhost CDP endpoint directly, bypassing HTTP_PROXY/HTTPS_PROXY."""
    raw = (cdp_url or "").strip()
    if not raw:
        return False
    base = raw if "://" in raw else f"http://{raw}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"{base.rstrip('/')}/json/version", timeout=timeout) as resp:
            return getattr(resp, "status", 200) == 200
    except Exception:
        return False


def url_matches_target(current_url: str, target_url: str) -> bool:
    """Return True when current_url belongs to the configured cloud gaming target URL."""
    cur = (current_url or "").strip().lower()
    if not cur or cur.startswith("about:") or cur.startswith("chrome:"):
        return False
    parsed_target = urlparse((target_url or "https://sr.mihoyo.com/cloud").strip())
    parsed_cur = urlparse(cur)
    target_host = (parsed_target.hostname or "sr.mihoyo.com").lower()
    target_path = (parsed_target.path or "/").rstrip("/").lower()
    if (parsed_cur.hostname or "").lower() != target_host:
        return False
    if target_path and target_path != "/":
        return (parsed_cur.path or "").lower().startswith(target_path)
    return True


def cleanup_webdriver_service(service: Any) -> None:
    """Terminate/reap a Selenium Service's chromedriver subprocess and close pipes/log_output.

    Does NOT touch any external Chromium process attached via debugger_address.
    Sets ``service.process = None`` so ``Service.__del__()`` never issues a shutdown probe
    against an already-reaped driver.
    """
    if service is None:
        return
    proc = getattr(service, "process", None)
    if proc is not None:
        try:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=1)
                    except Exception:
                        pass
            else:
                try:
                    proc.wait(timeout=0)
                except Exception:
                    pass
        except Exception:
            pass
        for stream_name in ("stdin", "stdout", "stderr"):
            stream = getattr(proc, stream_name, None)
            if stream is not None and hasattr(stream, "close"):
                try:
                    stream.close()
                except Exception:
                    pass
        try:
            service.process = None
        except Exception:
            pass

    log_out = getattr(service, "log_output", None)
    if log_out is not None and log_out not in (subprocess.PIPE, subprocess.DEVNULL):
        try:
            if isinstance(log_out, int) and not isinstance(log_out, bool):
                os.close(log_out)
            elif hasattr(log_out, "close"):
                log_out.close()
        except Exception:
            pass
        try:
            service.log_output = subprocess.DEVNULL
            service._owns_log_output = False
        except Exception:
            pass


def _remove_hooked_new_doc_scripts(ctrl: Any) -> None:
    ids = list(getattr(ctrl, "_new_doc_script_ids", None) or [])
    if hasattr(ctrl, "_new_doc_script_ids"):
        ctrl._new_doc_script_ids = []
    driver = getattr(ctrl, "driver", None)
    if not ids or driver is None:
        return
    for sid in ids:
        try:
            driver.execute_cdp_cmd(
                "Page.removeScriptToEvaluateOnNewDocument",
                {"identifier": sid},
            )
        except Exception:
            pass


def wrap_driver_with_io_lock(driver: Any) -> threading.RLock:
    """Wrap Selenium WebDriver.execute() with a per-driver RLock for thread-safe preview capture."""
    existing = getattr(driver, "__dict__", {}).get("_m7a_io_lock")
    if existing is not None and hasattr(existing, "acquire") and hasattr(existing, "release"):
        return existing
    lock = threading.RLock()
    driver._m7a_io_lock = lock
    orig_execute = getattr(driver, "execute", None)
    if callable(orig_execute):

        def _locked_execute(driver_command: str, params: dict | None = None):
            with lock:
                return orig_execute(driver_command, params)

        driver.execute = _locked_execute
    return lock


def detect_system_browser_path(preferred: str = "") -> str:
    """Locate Chromium/Chrome executable across Docker, Linux, macOS, and Windows."""
    candidates = [
        preferred,
        os.environ.get("M7A_BROWSER_PATH", ""),
        os.environ.get("MARCH7TH_BROWSER_PATH", ""),
        os.environ.get("CGM_BROWSER_PATH", ""),
        "/usr/local/bin/chromium-container",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
    ]
    for item in candidates:
        c = (item or "").strip()
        if not c:
            continue
        if Path(c).is_file():
            return c
        found = shutil.which(c)
        if found:
            return found
    for name in ("chromium", "chromium-browser", "google-chrome", "msedge", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def detect_system_driver_path(preferred: str = "") -> str:
    """Locate chromedriver executable across Docker and Linux/desktop environments."""
    candidates = [
        preferred,
        os.environ.get("M7A_DRIVER_PATH", ""),
        os.environ.get("MARCH7TH_DRIVER_PATH", ""),
        "/usr/bin/chromedriver",
        "/usr/local/bin/chromedriver",
        "/usr/lib/chromium/chromedriver",
        "/usr/lib/chromium-browser/chromedriver",
    ]
    for item in candidates:
        c = (item or "").strip()
        if not c:
            continue
        if Path(c).is_file():
            return c
        found = shutil.which(c)
        if found:
            return found
    found = shutil.which("chromedriver")
    return found or ""


def resolve_account_profile_dir(profile_root: str | Path, account_tag: str = "default") -> Path:
    root = Path(profile_root).expanduser()
    if not root.is_absolute():
        root = (Path.cwd() / root).resolve()
    return root / sanitize_account_tag(account_tag)


def install_cloud_hooks(
    *,
    cdp_url: str | None = None,
    profile_root: str = "",
    account_tag: str = "default",
    browser_path: str = "",
    driver_path: str = "",
    cloud_url: str = "",
    headless: bool = True,
    quota_file: str = "",
    transport_mode: str | None = None,
    native_sidecar_url: str | None = None,
    native_sidecar_token: str | None = None,
) -> dict[str, Any]:
    """Patch CloudGameController in memory without modifying upstream module/game/cloud.py."""
    from module.game.cloud import CloudGameController
    from plugins.headless_server.native_stream import (
        DEFAULT_SR_CG_SDK_VERSION,
        DEFAULT_SR_TERMINAL_TYPE,
        MihoyoStarRailCloudHttpClient,
        NativeCloudInput,
        NativeStreamClient,
        probe_sidecar_health,
        resolve_sidecar_config,
        resolve_transport_mode,
    )

    if cdp_url is not None:
        eff_cdp = cdp_url.strip()
    elif "M7A_CDP_URL" in os.environ:
        eff_cdp = os.environ["M7A_CDP_URL"].strip()
    elif "CGM_BROWSER_CDP_URL" in os.environ:
        eff_cdp = os.environ["CGM_BROWSER_CDP_URL"].strip()
    else:
        eff_cdp = ""
    eff_profile_root = (profile_root or os.environ.get("M7A_PROFILE_ROOT") or "").strip()
    eff_account = sanitize_account_tag(account_tag or os.environ.get("M7A_ACCOUNT_TAG") or "default")
    eff_browser = detect_system_browser_path(browser_path)
    eff_driver = detect_system_driver_path(driver_path)
    eff_cloud_url = (cloud_url or os.environ.get("M7A_CLOUD_URL") or CloudGameController.GAME_URL).strip()
    eff_quota_file = (quota_file or os.environ.get("M7A_QUOTA_FILE") or "").strip()

    requested_transport = resolve_transport_mode(transport_mode)
    eff_sidecar_url, eff_sidecar_token = resolve_sidecar_config(native_sidecar_url, native_sidecar_token)
    native_active = False
    native_fallback_reason = ""
    effective_transport = "browser"
    sidecar_health: dict[str, Any] | None = None

    if requested_transport == "native":
        if not eff_sidecar_url:
            native_fallback_reason = "CGM_NATIVE_SIDECAR_URL 未配置"
            logger.warning(
                "Native transport mode requested, but CGM_NATIVE_SIDECAR_URL is empty; falling back to browser mode"
            )
        else:
            sidecar_health = probe_sidecar_health(eff_sidecar_url, token=eff_sidecar_token, timeout=2.0)
            if sidecar_health is None:
                native_fallback_reason = f"cgm-webrtc sidecar 不可达 ({eff_sidecar_url}/health)"
                logger.warning(
                    "Native transport mode requested, but cgm-webrtc sidecar at %s/health is unreachable; "
                    "falling back to browser mode",
                    eff_sidecar_url,
                )
            else:
                native_active = True
                effective_transport = "native"

    _HOOK_LOCK_STATE["zero_duration_triggered"] = False
    _HOOK_LOCK_STATE["config"] = {
        "cdp_url": eff_cdp,
        "debugger_address": parse_cdp_debugger_address(eff_cdp),
        "profile_root": eff_profile_root,
        "account_tag": eff_account,
        "browser_path": eff_browser,
        "driver_path": eff_driver,
        "cloud_url": eff_cloud_url,
        "headless": bool(headless),
        "quota_file": eff_quota_file,
        "transport_mode": requested_transport,
        "effective_transport_mode": effective_transport,
        "native_active": native_active,
        "native_fallback_reason": native_fallback_reason,
        "native_sidecar_url": eff_sidecar_url,
        "native_sidecar_token": eff_sidecar_token,
        "native_sidecar_health": sidecar_health or {},
    }

    if eff_cloud_url:
        CloudGameController.GAME_URL = eff_cloud_url

    if _HOOK_LOCK_STATE["installed"]:
        return dict(_HOOK_LOCK_STATE["config"])

    orig_prepare = CloudGameController._prepare_browser_and_driver
    orig_connect = CloudGameController._connect_or_create_browser
    orig_start_process = CloudGameController.start_game_process
    orig_connect_running = CloudGameController.connect_to_running_game
    orig_is_session_active = CloudGameController.is_session_active
    orig_is_in_game = CloudGameController.is_in_game
    orig_stop = CloudGameController.stop_game
    orig_close_all = CloudGameController.close_all_m7a_browser
    orig_get_args = CloudGameController._get_browser_arguments
    orig_clean_at_exit = CloudGameController._clean_at_exit
    orig_release_attached = CloudGameController._release_attached_driver
    orig_get_playtime = CloudGameController._get_remaining_playtime
    orig_enter_cloud = CloudGameController.enter_cloud_game
    orig_take_screenshot = CloudGameController.take_screenshot
    orig_capture_frame = CloudGameController.capture_frame
    orig_get_input_handler = CloudGameController.get_input_handler
    orig_copy = CloudGameController.copy
    orig_change_auto_battle = CloudGameController.change_auto_battle
    orig_dismiss_overlays = CloudGameController.dismiss_web_overlays

    _HOOK_LOCK_STATE["originals"] = {
        "_prepare_browser_and_driver": orig_prepare,
        "_connect_or_create_browser": orig_connect,
        "start_game_process": orig_start_process,
        "connect_to_running_game": orig_connect_running,
        "is_session_active": orig_is_session_active,
        "is_in_game": orig_is_in_game,
        "stop_game": orig_stop,
        "close_all_m7a_browser": orig_close_all,
        "_get_browser_arguments": orig_get_args,
        "_clean_at_exit": orig_clean_at_exit,
        "_release_attached_driver": orig_release_attached,
        "_get_remaining_playtime": orig_get_playtime,
        "enter_cloud_game": orig_enter_cloud,
        "take_screenshot": orig_take_screenshot,
        "capture_frame": orig_capture_frame,
        "get_input_handler": orig_get_input_handler,
        "copy": orig_copy,
        "change_auto_battle": orig_change_auto_battle,
        "dismiss_web_overlays": orig_dismiss_overlays,
    }

    def _is_native_configured() -> bool:
        cfg_map = _HOOK_LOCK_STATE["config"]
        return bool(cfg_map.get("native_active")) and bool(cfg_map.get("native_sidecar_url"))

    def _is_ctrl_native(ctrl: Any) -> bool:
        return bool(getattr(ctrl, "_native_mode_active", False))

    def _init_native_clients(ctrl: Any) -> bool:
        cfg_map = _HOOK_LOCK_STATE["config"]
        if not _is_native_configured():
            return False
        http_client = getattr(ctrl, "_native_http_client", None)
        if http_client is None:
            http_client = MihoyoStarRailCloudHttpClient(
                profile_root=cfg_map.get("profile_root", ""),
                account_tag=cfg_map.get("account_tag", "default"),
            )
            ctrl._native_http_client = http_client
        if not http_client.has_credentials():
            try:
                http_client.ensure_credentials(persist=True)
            except Exception as exc:
                logger.warning(
                    "Native auth bootstrap from Chromium cookies failed for account '%s': %s",
                    cfg_map.get("account_tag", "default"),
                    exc,
                )
        if not http_client.has_credentials():
            logger.warning(
                "Native transport mode requested for account '%s', but no persisted miHoYo combo_token/open_id "
                "or valid browser cookies were found; falling back to browser mode",
                cfg_map.get("account_tag", "default"),
            )
            ctrl._native_mode_active = False
            return False
        stream_client = getattr(ctrl, "_native_stream_client", None)
        if stream_client is None:
            stream_client = NativeStreamClient(
                cfg_map["native_sidecar_url"],
                token=cfg_map.get("native_sidecar_token", ""),
                width=1920,
                height=1080,
            )
            ctrl._native_stream_client = stream_client
        if stream_client.health(timeout=2.0) is None:
            logger.warning(
                "cgm-webrtc sidecar at %s/health became unreachable; falling back to browser mode",
                cfg_map["native_sidecar_url"],
            )
            ctrl._native_mode_active = False
            return False
        ctrl._native_mode_active = True
        if not getattr(ctrl, "_exit_cleanup_registered", False):
            atexit.register(ctrl._clean_at_exit)
            ctrl._exit_cleanup_registered = True
        return True

    def _close_native_session(ctrl: Any) -> None:
        http_client = getattr(ctrl, "_native_http_client", None)
        if http_client is not None and getattr(http_client, "active_ticket", ""):
            try:
                http_client.leave_dispatch_queue()
            except Exception as exc:
                logger.debug("leave_dispatch_queue during native cleanup failed: %s", exc)
        stream_client = getattr(ctrl, "_native_stream_client", None)
        if stream_client is not None:
            try:
                stream_client.close()
            except Exception as exc:
                logger.debug("NativeStreamClient.close() failed: %s", exc)
        ctrl._native_stream_client = None
        ctrl._native_http_client = None
        ctrl._native_input_handler = None
        ctrl._native_mode_active = False

    def hooked_prepare(self, browser_type: str, integrated: bool) -> tuple[str, str]:
        cfg_map = _HOOK_LOCK_STATE["config"]
        b_path = detect_system_browser_path(cfg_map.get("browser_path", ""))
        d_path = detect_system_driver_path(cfg_map.get("driver_path", ""))
        if cfg_map.get("profile_root"):
            prof_dir = resolve_account_profile_dir(cfg_map["profile_root"], cfg_map.get("account_tag", "default"))
            prof_dir.mkdir(parents=True, exist_ok=True)
            self.user_profile_path = str(prof_dir)
        # In external CDP mode, only chromedriver is required (browser binary is managed by BrowserHub).
        if cfg_map.get("debugger_address") and d_path:
            return b_path or "", d_path
        if b_path and d_path:
            if not getattr(self, "user_profile_path", None):
                orig_root = os.path.abspath(self.BROWSER_INSTALL_PATH)
                from utils import paths

                self.user_profile_path = os.path.join(
                    paths.browser_profile_dir(orig_root), self.cfg.browser_type.capitalize()
                )
            return b_path, d_path
        res_browser, res_driver = orig_prepare(self, browser_type, integrated)
        if cfg_map.get("profile_root"):
            prof_dir = resolve_account_profile_dir(cfg_map["profile_root"], cfg_map.get("account_tag", "default"))
            prof_dir.mkdir(parents=True, exist_ok=True)
            self.user_profile_path = str(prof_dir)
        return res_browser, res_driver

    def hooked_get_args(self, headless: bool = False) -> list[str]:
        args = list(orig_get_args(self, headless))
        if sys.platform != "win32":
            for extra in ("--no-sandbox", "--disable-dev-shm-usage", "--disable-setuid-sandbox"):
                if extra not in args:
                    args.append(extra)
        return args

    def hooked_connect(self, headless=False, *, connect_only=False, preserve_existing=False) -> bool:
        cfg_map = _HOOK_LOCK_STATE["config"]
        dbg_addr = cfg_map.get("debugger_address", "")
        if not dbg_addr:
            attached = orig_connect(self, headless, connect_only=connect_only, preserve_existing=preserve_existing)
            if self.driver is not None:
                wrap_driver_with_io_lock(self.driver)
            return attached

        cdp_probe_target = cfg_map.get("cdp_url") or dbg_addr
        if not probe_cdp_endpoint(cdp_probe_target, timeout=2.0):
            raise CloudBrowserUnavailableError(
                f"共享浏览器 CDP 未就绪 ({cdp_probe_target})，请确认 BrowserHub 已启动"
            )

        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options as ChromeOptions
        from selenium.webdriver.chrome.service import Service as ChromeService
        from utils.game_options import game_option_enabled
        from utils.pause import pause_ctl

        _, driver_path = self._prepare_browser_and_driver("chromium", False)
        options = ChromeOptions()
        options.debugger_address = dbg_addr
        service = (
            ChromeService(executable_path=driver_path, log_output=os.devnull)
            if driver_path
            else ChromeService(log_output=os.devnull)
        )

        self.driver_path = driver_path
        self._webdriver_service = service
        self._preserve_browser_on_exit = True
        self._attached_external_cdp = True

        if not self._exit_cleanup_registered:
            atexit.register(self._clean_at_exit)
            self._exit_cleanup_registered = True

        self.log_info(f"正在通过共享 CDP 连接外部浏览器: {dbg_addr} (driver={driver_path or 'auto'})")
        pause_ctl.checkpoint()
        try:
            self.driver = webdriver.Chrome(service=service, options=options)
        except Exception as exc:
            cleanup_webdriver_service(service)
            self._webdriver_service = None
            raise CloudBrowserUnavailableError(
                f"共享 CDP ({dbg_addr}, driver={driver_path or 'auto'}) 连接失败: {type(exc).__name__}: {exc}"
            ) from exc
        wrap_driver_with_io_lock(self.driver)
        try:
            self._driver_pid = self.driver.service.process.pid
        except Exception:
            self._driver_pid = None

        target_url = cfg_map.get("cloud_url") or self.GAME_URL
        self._new_doc_script_ids = []
        try:
            ptr_res = self.driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": self.DISABLE_POINTER_LOCK_SCRIPT,
                    "runImmediately": True,
                },
            )
            if isinstance(ptr_res, dict) and ptr_res.get("identifier"):
                self._new_doc_script_ids.append(str(ptr_res["identifier"]))
            self.log_debug("无窗口模式已禁用 Pointer Lock")
        except Exception as exc:
            self.log_warning(f"无窗口模式禁用 Pointer Lock 失败: {exc}")

        # Reuse an existing cloud-game tab if present; otherwise navigate active tab to target_url
        try:
            handles = list(self.driver.window_handles or [])
            if not handles:
                self.driver.switch_to.new_window("tab")
                handles = list(self.driver.window_handles or [])
            matched_handle = None
            for h in handles:
                self.driver.switch_to.window(h)
                if url_matches_target(self.driver.current_url or "", target_url):
                    matched_handle = h
                    break
            if matched_handle is None and handles:
                self.driver.switch_to.window(handles[0])
            if not url_matches_target(self.driver.current_url or "", target_url):
                self.driver.get(target_url)
                self._wait_game_page_loaded()
        except Exception as nav_err:
            self.log_warning(f"共享 CDP 浏览器打开云游戏页面异常，尝试直接导航: {nav_err}")
            self.driver.get(target_url)
            self._wait_game_page_loaded()

        self._confirm_viewport_resolution()

        try:
            has_settings = self.driver.execute_script(
                "return !!window.localStorage.getItem('clgm_web_app_settings_hkrpg_cn');"
            )
            if not has_settings:
                if self._load_initial_local_storage():
                    self._refresh_page()
        except Exception:
            pass

        try:
            if game_option_enabled(self.cfg, "auto_battle_detect_enable"):
                self.change_auto_battle(True)
        except Exception:
            pass

        try:
            result = self.driver.execute_cdp_cmd(
                "Runtime.evaluate",
                {
                    "expression": "!!window[Symbol.for('March7thAssistant.relativeMouse')]",
                    "returnByValue": True,
                },
            )
            self._relative_mouse_active = result.get("result", {}).get("value") is True
        except Exception:
            self._relative_mouse_active = False

        self.log_info("已通过共享 CDP 接入云游戏浏览器")
        return True

    def hooked_release_attached_driver(self) -> None:
        driver, self.driver = self.driver, None
        if driver is None:
            return
        executor = getattr(driver, "command_executor", None)
        if executor is not None and hasattr(executor, "close"):
            try:
                executor.close()
            except Exception:
                pass
        cleanup_webdriver_service(getattr(driver, "service", None))

    def hooked_clean_at_exit(self) -> None:
        if _is_ctrl_native(self):
            _close_native_session(self)
            return
        cfg_map = _HOOK_LOCK_STATE["config"]
        if getattr(self, "_attached_external_cdp", False) or cfg_map.get("debugger_address"):
            # Always release chromedriver on process exit without killing BrowserHub's shared Chromium
            _remove_hooked_new_doc_scripts(self)
            self._release_attached_driver()
            return
        orig_clean_at_exit(self)

    def hooked_stop(self) -> bool:
        if _is_ctrl_native(self):
            _close_native_session(self)
            self._preserve_browser_on_exit = True
            return True
        cfg_map = _HOOK_LOCK_STATE["config"]
        if getattr(self, "_attached_external_cdp", False) or cfg_map.get("debugger_address"):
            from utils import paths

            try:
                qr_filename = paths.qr_login_path()
                if os.path.exists(qr_filename):
                    os.remove(qr_filename)
            except Exception:
                pass
            if self.driver is not None:
                _remove_hooked_new_doc_scripts(self)
                try:
                    self.driver.execute_cdp_cmd("Emulation.clearDeviceMetricsOverride", {})
                except Exception:
                    pass
                try:
                    # Navigate away from cloud game to stop cloud playtime billing/session without killing BrowserHub
                    self.driver.get("about:blank")
                except Exception:
                    pass
                self._release_attached_driver()
            self._preserve_browser_on_exit = True
            return True
        return orig_stop(self)

    def hooked_start_game_process(self, headless=None, *, preserve_existing: bool = False) -> bool:
        if _is_native_configured():
            if _is_ctrl_native(self) and getattr(self, "_native_stream_client", None) is not None:
                return True
            if _init_native_clients(self):
                self._headless_override = True if headless is None else bool(headless)
                self._preserve_browser_on_exit = True
                self.last_start_error = ""
                if hasattr(self, "log_info"):
                    self.log_info(
                        f"已启用原生协议模式 (cgm-webrtc={_HOOK_LOCK_STATE['config'].get('native_sidecar_url')})，跳过浏览器启动"
                    )
                return True
        return orig_start_process(self, headless=headless, preserve_existing=preserve_existing)

    def hooked_connect_running(self) -> bool:
        if _is_ctrl_native(self):
            try:
                return self.is_in_game()
            except Exception:
                return False
        return orig_connect_running(self)

    def hooked_is_session_active(self) -> bool:
        if _is_ctrl_native(self):
            stream = getattr(self, "_native_stream_client", None)
            return bool(stream is not None and stream.is_connected())
        return orig_is_session_active(self)

    def hooked_is_in_game(self) -> bool:
        if _is_ctrl_native(self):
            from module.game.cloud_errors import CloudGameDisconnectedError

            stream = getattr(self, "_native_stream_client", None)
            if stream is None or not stream.session_id:
                return False
            st = stream.get_status()
            state = str(st.get("state") or "").lower()
            if state in ("ended", "error"):
                detail = st.get("last_error") or st.get("ended_reason") or state
                raise CloudGameDisconnectedError(f"原生云游戏会话已断开: {detail}")
            return state == "streaming"
        return orig_is_in_game(self)

    def hooked_take_screenshot(self, crop=(0, 0, 1, 1), prefer_frame=True):
        if _is_ctrl_native(self):
            stream = getattr(self, "_native_stream_client", None)
            if stream is None or not stream.is_connected():
                return None
            return stream.take_screenshot(crop=crop)
        return orig_take_screenshot(self, crop=crop, prefer_frame=prefer_frame)

    def hooked_capture_frame(self, crop=(0, 0, 1, 1), *, prefer_frame=True):
        if _is_ctrl_native(self):
            stream = getattr(self, "_native_stream_client", None)
            if stream is None or not stream.is_connected():
                return False
            res = stream.capture_pil_image(crop=crop)
            if res is None:
                return False
            img, (src_w, src_h) = res
            if img.mode != "RGB":
                img = img.convert("RGB")
            expected_w = max(1, int(round(1920 * crop[2])))
            expected_h = max(1, int(round(1080 * crop[3])))
            if (src_w, src_h) != (1920, 1080) and (
                abs(img.width - expected_w) > 2 or abs(img.height - expected_h) > 2
            ):
                from PIL import Image

                img = img.resize((expected_w, expected_h), Image.Resampling.BILINEAR)
                left = int(1920 * crop[0])
                top = int(1080 * crop[1])
            else:
                left = int(src_w * crop[0])
                top = int(src_h * crop[1])
            return img, (left, top, img.width, img.height), 1
        return orig_capture_frame(self, crop=crop, prefer_frame=prefer_frame)

    def hooked_get_input_handler(self):
        if _is_ctrl_native(self):
            handler = getattr(self, "_native_input_handler", None)
            stream = getattr(self, "_native_stream_client", None)
            if handler is None or getattr(handler, "stream_client", None) is not stream:
                handler = NativeCloudInput(stream, logger_obj=getattr(self, "logger", None))
                self._native_input_handler = handler
            return handler
        return orig_get_input_handler(self)

    def hooked_copy(self, text: str) -> None:
        if _is_ctrl_native(self):
            self._native_clipboard = str(text or "")
            return
        return orig_copy(self, text)

    def hooked_change_auto_battle(self, status: bool, **kwargs: Any) -> None:
        if _is_ctrl_native(self):
            return
        return orig_change_auto_battle(self, status, **kwargs)

    def hooked_dismiss_overlays(self) -> bool:
        if _is_ctrl_native(self):
            return False
        return orig_dismiss_overlays(self)

    def hooked_close_all(self, *args: Any, **kwargs: Any) -> bool:
        if _HOOK_LOCK_STATE["config"].get("debugger_address"):
            return False
        return orig_close_all(self, *args, **kwargs)

    def _probe_and_persist_quota(ctrl: Any) -> dict[str, Any] | None:
        driver = getattr(ctrl, "driver", None)
        if driver is None:
            return None
        from plugins.headless_server.cloud_bridge import probe_cloud_quota

        quota, _ = probe_cloud_quota(driver)
        if quota.get("checked"):
            ctrl._last_cloud_quota = dict(quota)
            q_file = _HOOK_LOCK_STATE["config"].get("quota_file") or os.environ.get("M7A_QUOTA_FILE") or ""
            if q_file:
                write_quota_file(q_file, quota)
        return quota

    def _abort_if_exhausted(ctrl: Any, quota: dict[str, Any] | None) -> None:
        if not quota or quota.get("exhausted") is not True:
            return
        from module.game.cloud_errors import CloudGameZeroDurationError
        from plugins.headless_server.cloud_bridge import NO_PLAYTIME_ERROR_MESSAGE

        _HOOK_LOCK_STATE["zero_duration_triggered"] = True
        q_file = _HOOK_LOCK_STATE["config"].get("quota_file") or os.environ.get("M7A_QUOTA_FILE") or ""
        if q_file:
            write_quota_file(q_file, quota)
        if hasattr(ctrl, "log_error"):
            ctrl.log_error(NO_PLAYTIME_ERROR_MESSAGE)
        raise CloudGameZeroDurationError(NO_PLAYTIME_ERROR_MESSAGE)

    def hooked_get_remaining_playtime(self) -> tuple[int | None, int | None]:
        quota = _probe_and_persist_quota(self)
        if quota and quota.get("checked"):
            _abort_if_exhausted(self, quota)
            paid = quota.get("paid_minutes")
            free = quota.get("free_minutes")
            # Active pass users can play even if free/paid wallet counters are 0;
            # never let upstream raise CloudGameZeroDurationError on a valid pass!
            if quota.get("has_pass") is True and (paid or 0) + (free or 0) == 0:
                return None, None
            if paid is not None or free is not None:
                return paid, free
        return orig_get_playtime(self)

    def hooked_enter_cloud_game(self, *args: Any, **kwargs: Any):
        from module.game.cloud_errors import (
            CloudGameQueueTimeoutError,
            CloudGameZeroDurationError,
        )
        from plugins.headless_server.cloud_bridge import make_exhausted_cloud_quota

        if _is_native_configured() and not _is_ctrl_native(self) and getattr(self, "driver", None) is None:
            _init_native_clients(self)

        if _is_ctrl_native(self):
            from utils.pause import pause_ctl

            stream = getattr(self, "_native_stream_client", None)
            http_client = getattr(self, "_native_http_client", None)
            if stream is not None and stream.is_connected():
                try:
                    cur_st = stream.get_status()
                    if str(cur_st.get("state") or "").lower() == "streaming":
                        return "game_running"
                except Exception:
                    pass

            if http_client is None or stream is None:
                return False

            q_file = _HOOK_LOCK_STATE["config"].get("quota_file") or os.environ.get("M7A_QUOTA_FILE") or ""

            def _persist_native_quota(quota: dict[str, Any]) -> None:
                self._last_cloud_quota = dict(quota)
                if q_file:
                    write_quota_file(q_file, quota)

            cfg_obj = getattr(self, "cfg", None)
            use_paid = bool(getattr(cfg_obj, "cloud_game_use_paid_time", False))
            max_queue_min = int(getattr(cfg_obj, "cloud_game_max_queue_time", 60) or 60)
            auto_battle_opt = True
            try:
                from utils.game_options import game_option_enabled

                auto_battle_opt = bool(game_option_enabled(cfg_obj, "auto_battle_detect_enable"))
            except Exception:
                auto_battle_opt = True
            cloud_data_path = ""
            prof_root = _HOOK_LOCK_STATE["config"].get("profile_root", "")
            acct_tag = _HOOK_LOCK_STATE["config"].get("account_tag", "default")
            if prof_root:
                cloud_data_path = str(resolve_account_profile_dir(prof_root, acct_tag) / "mihoyo_cloud_data.json")

            try:
                sdk_params, _ = http_client.dispatch_and_wait(
                    resolution="1920x1080",
                    fps=30,
                    codec_type=1,
                    lang="zh-cn",
                    use_paid_time=use_paid,
                    max_queue_seconds=max_queue_min * 60,
                    stop_check=pause_ctl.checkpoint,
                    on_quota=_persist_native_quota,
                )
                stream.start_mihoyo_session(
                    sdk_params,
                    account_tag=acct_tag,
                    game_id="m7a",
                    width=1920,
                    height=1080,
                    enable_audio=False,
                    combo_login_result=http_client.combo_login_result,
                    aid=http_client.aid or http_client.open_id,
                    sdk_version=DEFAULT_SR_CG_SDK_VERSION,
                    terminal_type=DEFAULT_SR_TERMINAL_TYPE,
                    device_id=http_client.device_id,
                    app_id=http_client.app_id,
                    channel_id=http_client.channel_id,
                    open_id=http_client.open_id,
                    combo_token=http_client.combo_token,
                    auto_accept_agreement=True,
                    cloud_data_path=cloud_data_path,
                    auto_enable_battle=auto_battle_opt,
                )
                stream.wait_streaming(timeout=60.0, stop_check=pause_ctl.checkpoint)
                if hasattr(self, "log_info"):
                    self.log_info("原生协议模式进入云游戏成功")
                return True
            except CloudGameZeroDurationError as exc:
                _HOOK_LOCK_STATE["zero_duration_triggered"] = True
                last_q = getattr(self, "_last_cloud_quota", None)
                final_q = dict(last_q) if isinstance(last_q, dict) else make_exhausted_cloud_quota(str(exc))
                final_q.update(
                    {
                        "checked": True,
                        "has_pass": False,
                        "remaining_minutes": 0,
                        "remaining_text": "0分钟",
                        "can_play": False,
                        "exhausted": True,
                    }
                )
                if q_file:
                    write_quota_file(q_file, final_q)
                raise
            except CloudGameQueueTimeoutError:
                raise
            except Exception as exc:
                if hasattr(self, "log_error"):
                    self.log_error(f"原生协议模式进入云游戏失败: {exc}")
                return False

        if getattr(self, "driver", None) is not None:
            try:
                entry_state = self._read_entry_state()
            except Exception:
                entry_state = None
            if entry_state in ("signed_in_lobby", "lobby", "select_queue"):
                quota = _probe_and_persist_quota(self)
                _abort_if_exhausted(self, quota)

        try:
            return orig_enter_cloud(self, *args, **kwargs)
        except CloudGameZeroDurationError as exc:
            _HOOK_LOCK_STATE["zero_duration_triggered"] = True
            q_file = _HOOK_LOCK_STATE["config"].get("quota_file") or os.environ.get("M7A_QUOTA_FILE") or ""
            last_q = getattr(self, "_last_cloud_quota", None)
            if isinstance(last_q, dict):
                final_q = dict(last_q)
                final_q["checked"] = True
                final_q["has_pass"] = False
                final_q["remaining_minutes"] = 0
                final_q["remaining_text"] = "0分钟"
                final_q["can_play"] = False
                final_q["exhausted"] = True
            else:
                final_q = make_exhausted_cloud_quota(str(exc))
            if q_file:
                write_quota_file(q_file, final_q)
            raise

    CloudGameController._prepare_browser_and_driver = hooked_prepare
    CloudGameController._connect_or_create_browser = hooked_connect
    CloudGameController.start_game_process = hooked_start_game_process
    CloudGameController.connect_to_running_game = hooked_connect_running
    CloudGameController.is_session_active = hooked_is_session_active
    CloudGameController.is_in_game = hooked_is_in_game
    CloudGameController.stop_game = hooked_stop
    CloudGameController.close_all_m7a_browser = hooked_close_all
    CloudGameController._get_browser_arguments = hooked_get_args
    CloudGameController._clean_at_exit = hooked_clean_at_exit
    CloudGameController._release_attached_driver = hooked_release_attached_driver
    CloudGameController._get_remaining_playtime = hooked_get_remaining_playtime
    CloudGameController.enter_cloud_game = hooked_enter_cloud_game
    CloudGameController.take_screenshot = hooked_take_screenshot
    CloudGameController.capture_frame = hooked_capture_frame
    CloudGameController.get_input_handler = hooked_get_input_handler
    CloudGameController.copy = hooked_copy
    CloudGameController.change_auto_battle = hooked_change_auto_battle
    CloudGameController.dismiss_web_overlays = hooked_dismiss_overlays

    _HOOK_LOCK_STATE["installed"] = True
    logger.info(
        "Installed CloudGameController hooks (transport=%s->%s, sidecar=%s, cdp=%s, profile_root=%s, account=%s)",
        requested_transport,
        effective_transport,
        eff_sidecar_url or "disabled",
        eff_cdp or "disabled",
        eff_profile_root or "default",
        eff_account,
    )
    return dict(_HOOK_LOCK_STATE["config"])


def install_no_notify_hook() -> None:
    """Suppress external notifications in memory when --no-notify is requested."""
    if _HOOK_LOCK_STATE["notify_installed"]:
        return
    from module.notification.notification import Notification

    _HOOK_LOCK_STATE["notify_originals"] = {
        "notify": Notification.notify,
        "flush_batch": Notification.flush_batch,
    }

    def _noop_notify(self, content: str = "", image: Any = None, level: str = "all", _image_already_processed: bool = False):
        logger.debug("Notification suppressed (--no-notify): %s", (content or "")[:80])

    def _noop_flush_batch(self, extra_content: str = "", level: str = "all"):
        self._batch_mode = False
        self._batch_messages.clear()
        self._batch_images.clear()
        self._batch_has_error = False
        logger.debug("Batch notification flush suppressed (--no-notify)")

    Notification.notify = _noop_notify
    Notification.flush_batch = _noop_flush_batch
    _HOOK_LOCK_STATE["notify_installed"] = True


def uninstall_no_notify_hook() -> None:
    """Restore original Notification methods."""
    if not _HOOK_LOCK_STATE["notify_installed"]:
        return
    from module.notification.notification import Notification

    for name, fn in _HOOK_LOCK_STATE["notify_originals"].items():
        setattr(Notification, name, fn)
    _HOOK_LOCK_STATE["notify_originals"] = {}
    _HOOK_LOCK_STATE["notify_installed"] = False


def uninstall_cloud_hooks() -> None:
    """Restore original CloudGameController methods (useful for unit tests)."""
    uninstall_no_notify_hook()
    _HOOK_LOCK_STATE["zero_duration_triggered"] = False
    if not _HOOK_LOCK_STATE["installed"]:
        return
    from module.game.cloud import CloudGameController

    for name, fn in _HOOK_LOCK_STATE["originals"].items():
        setattr(CloudGameController, name, fn)
    _HOOK_LOCK_STATE["originals"] = {}
    _HOOK_LOCK_STATE["installed"] = False
