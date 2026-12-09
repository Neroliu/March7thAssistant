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

import logging
import os
import shutil
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from plugins.headless_server.settings import sanitize_account_tag

logger = logging.getLogger("headless_server.hooks")

_HOOK_LOCK_STATE: dict[str, Any] = {
    "installed": False,
    "originals": {},
    "config": {},
}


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


def detect_system_browser_path(preferred: str = "") -> str:
    """Locate Chromium/Chrome executable across Docker, Linux, macOS, and Windows."""
    candidates = [
        preferred,
        os.environ.get("M7A_BROWSER_PATH", ""),
        os.environ.get("MARCH7TH_BROWSER_PATH", ""),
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
    cdp_url: str = "",
    profile_root: str = "",
    account_tag: str = "default",
    browser_path: str = "",
    driver_path: str = "",
    cloud_url: str = "",
    headless: bool = True,
) -> dict[str, Any]:
    """Patch CloudGameController in memory without modifying upstream module/game/cloud.py."""
    from module.game.cloud import CloudGameController

    eff_cdp = (cdp_url or os.environ.get("M7A_CDP_URL") or os.environ.get("CGM_BROWSER_CDP_URL") or "").strip()
    eff_profile_root = (profile_root or os.environ.get("M7A_PROFILE_ROOT") or "").strip()
    eff_account = sanitize_account_tag(account_tag or os.environ.get("M7A_ACCOUNT_TAG") or "default")
    eff_browser = detect_system_browser_path(browser_path)
    eff_driver = detect_system_driver_path(driver_path)
    eff_cloud_url = (cloud_url or os.environ.get("M7A_CLOUD_URL") or CloudGameController.GAME_URL).strip()

    _HOOK_LOCK_STATE["config"] = {
        "cdp_url": eff_cdp,
        "debugger_address": parse_cdp_debugger_address(eff_cdp),
        "profile_root": eff_profile_root,
        "account_tag": eff_account,
        "browser_path": eff_browser,
        "driver_path": eff_driver,
        "cloud_url": eff_cloud_url,
        "headless": bool(headless),
    }

    if eff_cloud_url:
        CloudGameController.GAME_URL = eff_cloud_url

    if _HOOK_LOCK_STATE["installed"]:
        return dict(_HOOK_LOCK_STATE["config"])

    orig_prepare = CloudGameController._prepare_browser_and_driver
    orig_connect = CloudGameController._connect_or_create_browser
    orig_stop = CloudGameController.stop_game
    orig_close_all = CloudGameController.close_all_m7a_browser
    orig_get_args = CloudGameController._get_browser_arguments

    _HOOK_LOCK_STATE["originals"] = {
        "_prepare_browser_and_driver": orig_prepare,
        "_connect_or_create_browser": orig_connect,
        "stop_game": orig_stop,
        "close_all_m7a_browser": orig_close_all,
        "_get_browser_arguments": orig_get_args,
    }

    def hooked_prepare(self, browser_type: str, integrated: bool) -> tuple[str, str]:
        cfg_map = _HOOK_LOCK_STATE["config"]
        b_path = detect_system_browser_path(cfg_map.get("browser_path", ""))
        d_path = detect_system_driver_path(cfg_map.get("driver_path", ""))
        if cfg_map.get("profile_root"):
            prof_dir = resolve_account_profile_dir(cfg_map["profile_root"], cfg_map.get("account_tag", "default"))
            prof_dir.mkdir(parents=True, exist_ok=True)
            self.user_profile_path = str(prof_dir)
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

    def hooked_get_args(self, headless_flag: bool) -> list[str]:
        args = list(orig_get_args(self, headless_flag))
        if sys.platform != "win32":
            for extra in ("--no-sandbox", "--disable-dev-shm-usage", "--disable-setuid-sandbox"):
                if extra not in args:
                    args.append(extra)
        return args

    def hooked_connect(self, headless_flag=False, *, connect_only=False, preserve_existing=False) -> bool:
        cfg_map = _HOOK_LOCK_STATE["config"]
        dbg_addr = cfg_map.get("debugger_address", "")
        if not dbg_addr:
            return orig_connect(self, headless_flag, connect_only=connect_only, preserve_existing=preserve_existing)

        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options as ChromeOptions
        from selenium.webdriver.chrome.service import Service as ChromeService
        from utils.game_options import game_option_enabled
        from utils.pause import pause_ctl

        _, driver_path = self._prepare_browser_and_driver("chromium", False)
        options = ChromeOptions()
        options.debugger_address = dbg_addr
        service = ChromeService(executable_path=driver_path, log_path=os.devnull) if driver_path else ChromeService(
            log_path=os.devnull
        )

        self.driver_path = driver_path
        self._webdriver_service = service
        self._preserve_browser_on_exit = True
        self._attached_external_cdp = True

        self.log_info(f"正在通过共享 CDP 连接外部浏览器: {dbg_addr}")
        pause_ctl.checkpoint()
        self.driver = webdriver.Chrome(service=service, options=options)
        try:
            self._driver_pid = self.driver.service.process.pid
        except Exception:
            self._driver_pid = None

        target_url = cfg_map.get("cloud_url") or self.GAME_URL
        self._configure_pointer_lock(True)

        # Reuse an existing cloud-game tab if present; otherwise navigate active tab to target_url
        try:
            handles = list(self.driver.window_handles or [])
            matched_handle = None
            for h in handles:
                self.driver.switch_to.window(h)
                cur = (self.driver.current_url or "").lower()
                if "sr.mihoyo.com/cloud" in cur:
                    matched_handle = h
                    break
            if matched_handle is None and handles:
                self.driver.switch_to.window(handles[0])
            cur_url = (self.driver.current_url or "").lower()
            if "sr.mihoyo.com/cloud" not in cur_url:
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
                self._load_initial_local_storage()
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

    def hooked_stop(self) -> bool:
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
                try:
                    # Navigate away from cloud game to stop cloud playtime billing/session without killing BrowserHub
                    self.driver.get("about:blank")
                except Exception:
                    pass
                self._release_attached_driver()
            self._preserve_browser_on_exit = True
            return True
        return orig_stop(self)

    def hooked_close_all(self, *args: Any, **kwargs: Any) -> bool:
        if _HOOK_LOCK_STATE["config"].get("debugger_address"):
            return False
        return orig_close_all(self, *args, **kwargs)

    CloudGameController._prepare_browser_and_driver = hooked_prepare
    CloudGameController._connect_or_create_browser = hooked_connect
    CloudGameController.stop_game = hooked_stop
    CloudGameController.close_all_m7a_browser = hooked_close_all
    CloudGameController._get_browser_arguments = hooked_get_args

    _HOOK_LOCK_STATE["installed"] = True
    logger.info(
        "Installed CloudGameController hooks (cdp=%s, profile_root=%s, account=%s)",
        eff_cdp or "disabled",
        eff_profile_root or "default",
        eff_account,
    )
    return dict(_HOOK_LOCK_STATE["config"])


def uninstall_cloud_hooks() -> None:
    """Restore original CloudGameController methods (useful for unit tests)."""
    if not _HOOK_LOCK_STATE["installed"]:
        return
    from module.game.cloud import CloudGameController

    for name, fn in _HOOK_LOCK_STATE["originals"].items():
        setattr(CloudGameController, name, fn)
    _HOOK_LOCK_STATE["originals"] = {}
    _HOOK_LOCK_STATE["installed"] = False
