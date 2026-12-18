"""Unit tests for March7thAssistant zero-invasion Headless Cloud HTTP Server plugin."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from plugins.headless_server import (
    CloudBrowserUnavailableError,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_PARTIAL,
    EXIT_ZERO_DURATION,
)
from plugins.headless_server.cloud_bridge import (
    NO_PLAYTIME_ERROR_MESSAGE,
    parse_cloud_quota_from_text,
)
from plugins.headless_server.hooks import (
    install_cloud_hooks,
    install_no_notify_hook,
    is_zero_duration_triggered,
    parse_cdp_debugger_address,
    probe_cdp_endpoint,
    read_quota_file,
    resolve_account_profile_dir,
    uninstall_cloud_hooks,
    uninstall_no_notify_hook,
    url_matches_target,
    wrap_driver_with_io_lock,
    write_quota_file,
)
from plugins.headless_server.runtime import HeadlessRuntime
from plugins.headless_server.scheduler import DailyScheduler
from plugins.headless_server.server import HeadlessApiService, build_openapi_spec, create_starlette_app
from plugins.headless_server.settings import PluginSettingsStore, sanitize_account_tag


class TestSettingsAndHooks(unittest.TestCase):
    def test_sanitize_account_tag(self):
        self.assertEqual(sanitize_account_tag("default"), "default")
        self.assertEqual(sanitize_account_tag(" user/123 @ test "), "user_123_test")
        self.assertEqual(sanitize_account_tag("user.1"), "user_1")
        self.assertEqual(sanitize_account_tag("小号-01"), "-01")
        self.assertEqual(sanitize_account_tag("..."), "default")
        self.assertEqual(sanitize_account_tag("___"), "default")

    def test_parse_cdp_debugger_address(self):
        self.assertEqual(parse_cdp_debugger_address("http://127.0.0.1:9222"), "127.0.0.1:9222")
        self.assertEqual(parse_cdp_debugger_address("127.0.0.1:9222/"), "127.0.0.1:9222")
        self.assertEqual(parse_cdp_debugger_address(""), "")

    def test_url_matches_target(self):
        self.assertTrue(url_matches_target("https://sr.mihoyo.com/cloud/#/home", "https://sr.mihoyo.com/cloud"))
        self.assertFalse(url_matches_target("about:blank", "https://sr.mihoyo.com/cloud"))
        self.assertTrue(url_matches_target("https://custom.example.com/game/play", "https://custom.example.com/game"))
        self.assertFalse(url_matches_target("https://sr.mihoyo.com/cloud", "https://custom.example.com/game"))

    def test_settings_env_overrides_not_persisted_and_empty_cdp_disables(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "headless_server.json"
            with mock.patch.dict(
                os.environ,
                {
                    "M7A_PORT": "15075",
                    "M7A_ACCESS_TOKEN": "super-secret-token",
                    "M7A_CDP_URL": "http://127.0.0.1:9222",
                    "M7A_DAILY_TIME": "06:15",
                },
                clear=False,
            ):
                store = PluginSettingsStore(cfg_path)
                data = store.get()
                self.assertEqual(data["server"]["port"], 15075)
                self.assertEqual(data["server"]["access_token"], "super-secret-token")
                self.assertEqual(data["cloud"]["cdp_url"], "http://127.0.0.1:9222")
                self.assertTrue(data["scheduler"]["enabled"])
                self.assertEqual(data["scheduler"]["daily_time"], "06:15")

                pub = store.public_dict()
                self.assertEqual(pub["server"]["access_token"], "***")

                # Updating with masked "***" must preserve the env secret in memory
                # and NEVER persist env-injected token or cdp_url to disk.
                store.update({"server": {"access_token": "***"}, "cloud": {"account_tag": "alt-1"}})
                self.assertEqual(store.get()["server"]["access_token"], "super-secret-token")
                self.assertEqual(store.get()["cloud"]["account_tag"], "alt-1")

                on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(on_disk["server"]["access_token"], "")
                self.assertEqual(on_disk["cloud"]["cdp_url"], "")
                self.assertEqual(on_disk["server"]["port"], 5075)
                self.assertEqual(on_disk["cloud"]["account_tag"], "alt-1")

            # Even if an old disk file had a stale cdp_url, explicit M7A_CDP_URL="" must disable CDP.
            stale = json.loads(cfg_path.read_text(encoding="utf-8"))
            stale["cloud"]["cdp_url"] = "http://127.0.0.1:9222"
            cfg_path.write_text(json.dumps(stale), encoding="utf-8")
            with mock.patch.dict(os.environ, {"M7A_CDP_URL": "", "CGM_BROWSER_CDP_URL": ""}, clear=False):
                store2 = PluginSettingsStore(cfg_path)
                self.assertEqual(store2.get()["cloud"]["cdp_url"], "")

    def test_probe_cdp_endpoint_bypasses_http_proxy(self):
        fake_resp = mock.MagicMock()
        fake_resp.status = 200
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False
        fake_opener = mock.MagicMock()
        fake_opener.open.return_value = fake_resp
        with mock.patch("urllib.request.build_opener", return_value=fake_opener) as build_mock:
            ok = probe_cdp_endpoint("http://127.0.0.1:9222", timeout=1.5)
            self.assertTrue(ok)
            # Ensure ProxyHandler({}) was passed to build_opener
            handler = build_mock.call_args[0][0]
            self.assertEqual(getattr(handler, "proxies", None), {})
            fake_opener.open.assert_called_once_with("http://127.0.0.1:9222/json/version", timeout=1.5)

    def test_resolve_account_profile_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = resolve_account_profile_dir(tmp, "acct 01")
            self.assertEqual(p, Path(tmp).resolve() / "acct_01")

    def test_cloud_hooks_cdp_stop_and_atexit_never_kill_shared_browser(self):
        """When M7A_CDP_URL is active, stop_game() & _clean_at_exit() must detach driver only."""
        from module.game.cloud import CloudGameController

        with tempfile.TemporaryDirectory() as tmp:
            install_cloud_hooks(
                cdp_url="http://127.0.0.1:9222",
                profile_root=tmp,
                account_tag="acc1",
            )
            try:
                fake_ctrl = object.__new__(CloudGameController)
                fake_ctrl._attached_external_cdp = True
                fake_ctrl._preserve_browser_on_exit = False
                fake_ctrl.driver = mock.MagicMock()
                fake_ctrl._release_attached_driver = mock.MagicMock()

                # close_all_m7a_browser must be a safe no-op in CDP mode
                self.assertFalse(fake_ctrl.close_all_m7a_browser())

                ok = fake_ctrl.stop_game()
                self.assertTrue(ok)
                fake_ctrl.driver.execute_cdp_cmd.assert_any_call("Emulation.clearDeviceMetricsOverride", {})
                fake_ctrl.driver.get.assert_called_once_with("about:blank")
                fake_ctrl.driver.quit.assert_not_called()
                fake_ctrl._release_attached_driver.assert_called_once()

                # _clean_at_exit must release driver even when _preserve_browser_on_exit is False
                fake_ctrl._release_attached_driver.reset_mock()
                fake_ctrl._preserve_browser_on_exit = False
                fake_ctrl._clean_at_exit()
                fake_ctrl._release_attached_driver.assert_called_once()

                # Fail fast if CDP endpoint is unreachable on connect (called with upstream keyword arg `headless=`)
                with mock.patch("plugins.headless_server.hooks.probe_cdp_endpoint", return_value=False):
                    with self.assertRaises(CloudBrowserUnavailableError):
                        fake_ctrl._connect_or_create_browser(headless=True)
            finally:
                uninstall_cloud_hooks()

    def test_start_game_process_cdp_attach_keyword_args_and_error_propagation(self):
        """Regression test for Docker failure: start_game_process(headless=...) -> hooked_connect(headless=...)
        and _get_browser_arguments(headless=...) must accept upstream keyword arg `headless`,
        attach via debugger_address without launching a second browser, and preserve root-cause errors."""
        from types import SimpleNamespace
        from module.game.cloud import CloudGameController

        with tempfile.TemporaryDirectory() as tmp:
            install_cloud_hooks(
                cdp_url="http://127.0.0.1:9222",
                profile_root=tmp,
                account_tag="acc1",
                driver_path="/usr/bin/chromedriver",
            )
            try:
                fake_cfg = SimpleNamespace(
                    browser_headless_enable=True,
                    browser_type="chromium",
                    browser_scale_factor=1.0,
                    browser_persistent_enable=True,
                    cloud_game_fullscreen_enable=False,
                    browser_launch_argument=[],
                    auto_battle_detect_enable=False,
                )
                ctrl = object.__new__(CloudGameController)
                ctrl.driver = None
                ctrl.cfg = fake_cfg
                ctrl.logger = mock.MagicMock()
                ctrl._headless_override = None
                ctrl._preserve_browser_on_exit = True
                ctrl._exit_cleanup_registered = True
                ctrl.last_start_error = ""
                ctrl.user_profile_path = tmp
                ctrl._wait_game_page_loaded = mock.MagicMock()
                ctrl._confirm_viewport_resolution = mock.MagicMock()
                ctrl._load_initial_local_storage = mock.MagicMock(return_value=False)
                ctrl._refresh_page = mock.MagicMock()

                # 1. _get_browser_arguments(headless=True) must accept keyword arg `headless`
                args = ctrl._get_browser_arguments(headless=True)
                self.assertIn("--headless=new", args)
                if sys.platform != "win32":
                    self.assertIn("--no-sandbox", args)

                # 2. start_game_process(headless=True) must succeed via hooked_connect(headless=True)
                fake_driver = mock.MagicMock()
                fake_driver.window_handles = ["h1"]
                fake_driver.current_url = "https://sr.mihoyo.com/cloud/#/home"
                fake_driver.service.process.pid = 43210
                fake_driver.execute_script.return_value = True
                fake_driver.execute_cdp_cmd.return_value = {"result": {"value": False}}
                captured: dict = {}

                def fake_chrome(*, service, options):
                    captured["service"] = service
                    captured["options"] = options
                    return fake_driver

                with (
                    mock.patch("plugins.headless_server.hooks.probe_cdp_endpoint", return_value=True),
                    mock.patch("plugins.headless_server.hooks.detect_system_driver_path", return_value="/usr/bin/chromedriver"),
                    mock.patch("selenium.webdriver.Chrome", side_effect=fake_chrome),
                ):
                    ok = ctrl.start_game_process(headless=True)
                    self.assertTrue(ok)
                    self.assertEqual(ctrl.last_start_error, "")
                    self.assertEqual(captured["options"].debugger_address, "127.0.0.1:9222")
                    self.assertFalse(getattr(captured["options"], "binary_location", ""))
                    self.assertEqual(captured["options"].arguments, [])
                    self.assertTrue(ctrl._attached_external_cdp)

                # 3. When CDP probe fails, start_game_process returns False AND preserves last_start_error
                with mock.patch("plugins.headless_server.hooks.probe_cdp_endpoint", return_value=False):
                    ok_fail = ctrl.start_game_process(headless=True)
                    self.assertFalse(ok_fail)
                    self.assertIn("CloudBrowserUnavailableError", ctrl.last_start_error)
                    self.assertIn("127.0.0.1:9222", ctrl.last_start_error)
            finally:
                uninstall_cloud_hooks()

    def test_wrap_driver_with_io_lock_skips_preview_when_busy(self):
        import threading

        fake_drv = mock.MagicMock()
        fake_drv.execute_cdp_cmd.return_value = {"data": ""}
        lock = wrap_driver_with_io_lock(fake_drv)
        self.assertIs(getattr(fake_drv, "_m7a_io_lock", None), lock)

        # Simulate another thread holding the IO lock; non-blocking acquire must fail cleanly
        held = threading.Event()
        release = threading.Event()

        def holder():
            with lock:
                held.set()
                release.wait(timeout=2.0)

        t = threading.Thread(target=holder)
        t.start()
        try:
            self.assertTrue(held.wait(timeout=2.0))
            self.assertFalse(lock.acquire(blocking=False))
        finally:
            release.set()
            t.join(timeout=2.0)

    def test_no_notify_hook_suppresses_notifications(self):
        from module.notification.notification import Notification

        install_no_notify_hook()
        try:
            n = object.__new__(Notification)
            n._batch_mode = True
            n._batch_messages = ["msg"]
            n._batch_images = []
            n._batch_has_error = True
            n.notifiers = {"mock": mock.MagicMock()}
            n.notify(content="hello")
            n.flush_batch()
            n.notifiers["mock"].send.assert_not_called()
            self.assertFalse(n._batch_mode)
            self.assertEqual(n._batch_messages, [])
        finally:
            uninstall_no_notify_hook()

    def test_main_headless_worker_respects_exit_and_no_notify_flags(self):
        import main_headless

        with mock.patch("plugins.headless_server.runtime.HeadlessRuntime") as rt_cls:
            rt_inst = rt_cls.return_value
            rt_inst.run_tasks_blocking.return_value = 0

            rc = main_headless.main(["--worker", "--task", "daily", "--no-notify"])
            self.assertEqual(rc, 0)
            call_kwargs = rt_inst.run_tasks_blocking.call_args.kwargs
            self.assertFalse(call_kwargs["exit_browser_after"])
            self.assertFalse(call_kwargs["notify"])

            rt_inst.run_tasks_blocking.reset_mock()
            rc2 = main_headless.main(["--worker", "--task", "power", "--exit"])
            self.assertEqual(rc2, 0)
            call_kwargs2 = rt_inst.run_tasks_blocking.call_args.kwargs
            self.assertTrue(call_kwargs2["exit_browser_after"])
            self.assertTrue(call_kwargs2["notify"])


class TestHeadlessApiService(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.runtime = HeadlessRuntime(
            repo_root=REPO_ROOT,
            data_dir=root / "userdata",
            configs_dir=root / "configs",
            logs_dir=root / "logs",
        )
        self.service = HeadlessApiService(self.runtime, access_token="test-token-123")

    def tearDown(self):
        self.runtime.shutdown()
        self._tmp.cleanup()

    def test_health_and_openapi_unauthenticated(self):
        st, body = self.service.handle_json("GET", "/api/health")
        self.assertEqual(st, 200)
        self.assertTrue(body["success"])
        self.assertEqual(body["data"]["status"], "ok")

        st, spec = self.service.handle_json("GET", "/openapi.json")
        self.assertEqual(st, 200)
        self.assertEqual(spec["openapi"], "3.0.3")
        self.assertIn("/api/cloudgame/qrcode", spec["paths"])
        self.assertEqual(spec, build_openapi_spec())

    def test_auth_bearer_x_token_and_query(self):
        st, _ = self.service.handle_json("GET", "/api/tasks")
        self.assertEqual(st, 401)

        st, _ = self.service.handle_json("POST", "/api/auth", body={"token": "wrong"})
        self.assertEqual(st, 401)

        st, body = self.service.handle_json("POST", "/api/auth", body={"token": "test-token-123"})
        self.assertEqual(st, 200)
        self.assertTrue(body["success"])

        st, _ = self.service.handle_json("GET", "/api/tasks", auth_header="Bearer test-token-123")
        self.assertEqual(st, 200)

        st, _ = self.service.handle_json("GET", "/api/tasks", x_token_header="test-token-123")
        self.assertEqual(st, 200)

        st, _ = self.service.handle_json("GET", "/api/tasks", query={"token": "test-token-123"})
        self.assertEqual(st, 200)

    def test_tasks_and_config_roundtrip(self):
        auth = "Bearer test-token-123"
        st, body = self.service.handle_json("GET", "/api/tasks", auth_header=auth)
        self.assertEqual(st, 200)
        ids = [t["id"] for t in body["data"]]
        self.assertIn("main", ids)
        self.assertIn("daily", ids)
        self.assertIn("power", ids)

        # Resolve Chinese task name in /api/tasks/{name}/config
        st, cfg_resp = self.service.handle_json("GET", "/api/tasks/清体力/config", auth_header=auth)
        self.assertEqual(st, 200)
        self.assertEqual(cfg_resp["data"]["id"], "power")

        st, upd = self.service.handle_json(
            "PUT",
            "/api/tasks/power/config",
            body={"power_enable": False},
            auth_header=auth,
        )
        self.assertEqual(st, 200)
        self.assertFalse(upd["data"]["values"]["power_enable"])

        # Direct config.yaml endpoint should reflect the persisted update
        st, raw_cfg = self.service.handle_json("GET", "/api/configs/default", auth_header=auth)
        self.assertEqual(st, 200)
        self.assertFalse(raw_cfg["data"]["power_enable"])

    def test_task_run_dispatch_and_conflict(self):
        auth = "Bearer test-token-123"
        with mock.patch.object(
            self.runtime,
            "run_tasks_async",
            return_value={"started": True, "message": "ok", "run_id": "m7a-1", "tasks": ["daily"]},
        ) as run_mock:
            st, body = self.service.handle_json(
                "POST",
                "/api/task/single",
                body={"task": "每日实训", "account_tag": "u1"},
                auth_header=auth,
            )
            self.assertEqual(st, 200)
            self.assertTrue(body["success"])
            run_mock.assert_called_once()

    def test_qrcode_binary_endpoint(self):
        st, _, _ = self.service.get_qrcode_bytes()
        self.assertEqual(st, 404)

        qr_path = self.runtime.data_dir / "logs" / "qrcode_login.png"
        qr_path.parent.mkdir(parents=True, exist_ok=True)
        qr_path.write_bytes(b"\x89PNG\r\n\x1a\nFAKEQR")

        st, data, media = self.service.get_qrcode_bytes()
        self.assertEqual(st, 200)
        self.assertEqual(media, "image/png")
        self.assertEqual(data, b"\x89PNG\r\n\x1a\nFAKEQR")

    def test_login_failure_never_overwritten_by_login_status(self):
        auth = "Bearer test-token-123"
        with mock.patch.object(
            self.runtime.cloud,
            "login_status",
            return_value={"ok": True, "logged_in": False, "stage": "login_dialog"},
        ):
            res = self.runtime.cloud._merge_login_result(ok=False, message="二维码加载超时")
            self.assertFalse(res["ok"])
            self.assertEqual(res["message"], "二维码加载超时")
            self.assertEqual(res["stage"], "login_dialog")

            # Verify HTTP API returns 400 and success=False on captcha interact error
            with mock.patch.object(
                self.runtime.cloud,
                "operator_call",
                return_value=(False, "Browser is not connected", None),
            ):
                st, body = self.service.handle_json(
                    "POST",
                    "/api/cloudgame/login/captcha/interact",
                    body={"action": "click", "x": 10, "y": 20, "wait_after": 0.1},
                    auth_header=auth,
                )
                self.assertEqual(st, 400)
                self.assertFalse(body["success"])

    def test_screenshot_invalid_quality_returns_400(self):
        from starlette.testclient import TestClient

        app = create_starlette_app(self.runtime, access_token="test-token-123")
        client = TestClient(app)
        resp = client.get(
            "/api/backend/screenshot?quality=notanint",
            headers={"Authorization": "Bearer test-token-123"},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.json()["success"])

    def test_login_cdp_url_env_overlay_memory_only_and_explicit_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "headless_server.json"
            # CGM_LOGIN_BROWSER_CDP_URL fallback when M7A_LOGIN_CDP_URL is unset
            with mock.patch.dict(
                os.environ,
                {
                    "M7A_CDP_URL": "http://127.0.0.1:9222",
                    "CGM_LOGIN_BROWSER_CDP_URL": "http://127.0.0.1:9223",
                },
                clear=False,
            ):
                os.environ.pop("M7A_LOGIN_CDP_URL", None)
                store = PluginSettingsStore(cfg_path)
                self.assertEqual(store.get()["cloud"]["cdp_url"], "http://127.0.0.1:9222")
                self.assertEqual(store.get()["cloud"]["login_cdp_url"], "http://127.0.0.1:9223")

                # Saving another setting must NEVER persist login_cdp_url to disk
                store.update({"cloud": {"account_tag": "login-acc", "login_cdp_url": "http://127.0.0.1:9999"}})
                on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(on_disk["cloud"]["login_cdp_url"], "")
                self.assertEqual(on_disk["cloud"]["cdp_url"], "")
                self.assertEqual(on_disk["cloud"]["account_tag"], "login-acc")

            # M7A_LOGIN_CDP_URL takes precedence over CGM_LOGIN_BROWSER_CDP_URL
            with mock.patch.dict(
                os.environ,
                {
                    "M7A_LOGIN_CDP_URL": "http://127.0.0.1:9333",
                    "CGM_LOGIN_BROWSER_CDP_URL": "http://127.0.0.1:9223",
                },
                clear=False,
            ):
                store2 = PluginSettingsStore(cfg_path)
                self.assertEqual(store2.get()["cloud"]["login_cdp_url"], "http://127.0.0.1:9333")

            # Explicit empty M7A_LOGIN_CDP_URL="" disables login_cdp_url even if disk has a stale value
            stale = json.loads(cfg_path.read_text(encoding="utf-8"))
            stale["cloud"]["login_cdp_url"] = "http://127.0.0.1:9223"
            cfg_path.write_text(json.dumps(stale), encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {"M7A_LOGIN_CDP_URL": "", "CGM_LOGIN_BROWSER_CDP_URL": "http://127.0.0.1:9223"},
                clear=False,
            ):
                store3 = PluginSettingsStore(cfg_path)
                self.assertEqual(store3.get()["cloud"]["login_cdp_url"], "")

    def test_dual_browser_login_bridge_vs_task_worker_and_stop_purpose(self):
        auth = "Bearer test-token-123"
        with mock.patch.dict(
            os.environ,
            {
                "M7A_CDP_URL": "http://127.0.0.1:9222",
                "M7A_LOGIN_CDP_URL": "http://127.0.0.1:9223",
            },
            clear=False,
        ):
            # CloudBrowserBridge resolves :9223 for login and :9222 for task
            self.assertTrue(self.runtime.cloud.has_dedicated_login_cdp())
            self.assertEqual(self.runtime.cloud.resolve_cdp_url(purpose="login"), "http://127.0.0.1:9223")
            self.assertEqual(self.runtime.cloud.resolve_cdp_url(purpose="task"), "http://127.0.0.1:9222")

            # Task worker env must target :9222 and clear login CDP env vars
            worker_env = self.runtime._build_worker_env(
                account_tag="acc1",
                control_file=self.runtime.logs_dir / ".ctrl.json",
            )
            self.assertEqual(worker_env["M7A_CDP_URL"], "http://127.0.0.1:9222")
            self.assertEqual(worker_env["CGM_BROWSER_CDP_URL"], "http://127.0.0.1:9222")
            self.assertEqual(worker_env["M7A_LOGIN_CDP_URL"], "")
            self.assertEqual(worker_env["CGM_LOGIN_BROWSER_CDP_URL"], "")

            # Simulate an active task worker running on :9222 AND a connected login bridge on :9223
            fake_login_drv = mock.MagicMock()
            fake_login_drv.current_url = "https://sr.mihoyo.com/cloud"
            fake_login_proc = fake_login_drv.service.process
            fake_login_proc.poll.return_value = None
            self.runtime.cloud._driver = fake_login_drv
            self.runtime.cloud._owns_browser = False
            self.runtime.cloud._connected_cdp_url = "http://127.0.0.1:9223"
            self.runtime._task_state["running"] = True

            # Launching a task worker on :9222 must NOT detach the dedicated login bridge on :9223
            self.runtime.cloud.detach_for_worker()
            self.assertIs(self.runtime.cloud._driver, fake_login_drv)

            # POST /api/cloudgame/start with purpose="login" is allowed while task is running,
            # whereas purpose="task" is rejected with 409
            with mock.patch.object(self.runtime.cloud, "start", return_value={"connected": True, "cdp_url": "http://127.0.0.1:9223"}) as start_mock:
                st_ok, body_ok = self.service.handle_json(
                    "POST", "/api/cloudgame/start", body={"purpose": "login", "account_tag": "u2"}, auth_header=auth
                )
                self.assertEqual(st_ok, 200)
                self.assertTrue(body_ok["success"])
                start_mock.assert_called_once_with(account_tag="u2", purpose="login")

            st_busy, _ = self.service.handle_json(
                "POST", "/api/cloudgame/start", body={"purpose": "task"}, auth_header=auth
            )
            self.assertEqual(st_busy, 409)

            # POST /api/cloudgame/stop {"purpose": "login"} parks :9223 on about:blank & releases chromedriver,
            # while NEVER calling stop_tasks() or stopping the running task worker on :9222
            with mock.patch.object(self.runtime, "stop_tasks") as stop_tasks_mock:
                st_stop, body_stop = self.service.handle_json(
                    "POST", "/api/cloudgame/stop", body={"purpose": "login"}, auth_header=auth
                )
                self.assertEqual(st_stop, 200)
                self.assertTrue(body_stop["success"])
                self.assertEqual(body_stop["data"]["purpose"], "login")
                stop_tasks_mock.assert_not_called()
                self.assertTrue(self.runtime.is_task_running())
                fake_login_drv.execute_cdp_cmd.assert_any_call("Emulation.clearDeviceMetricsOverride", {})
                fake_login_drv.get.assert_called_once_with("about:blank")
                fake_login_drv.quit.assert_not_called()
                fake_login_drv.command_executor.close.assert_called_once()
                fake_login_proc.terminate.assert_called_once()
                self.assertIsNone(fake_login_drv.service.process)
                self.assertIsNone(self.runtime.cloud._driver)

            # Invalid purpose returns 400
            st_bad, _ = self.service.handle_json(
                "POST", "/api/cloudgame/stop", body={"purpose": "invalid"}, auth_header=auth
            )
            self.assertEqual(st_bad, 400)
            self.runtime._task_state["running"] = False

        # Fallback to single CDP (:9222) when login_cdp_url is empty
        with mock.patch.dict(
            os.environ,
            {"M7A_CDP_URL": "http://127.0.0.1:9222", "M7A_LOGIN_CDP_URL": ""},
            clear=False,
        ):
            self.assertFalse(self.runtime.cloud.has_dedicated_login_cdp())
            self.assertEqual(self.runtime.cloud.resolve_cdp_url(purpose="login"), "http://127.0.0.1:9222")

    def test_scheduler_tick(self):
        from datetime import datetime

        self.runtime.update_settings({"scheduler": {"enabled": True, "daily_time": "05:30", "tasks": ["daily"]}})
        sched = DailyScheduler(self.runtime)
        with mock.patch.object(self.runtime, "run_tasks_async", return_value={"started": True}) as run_mock:
            self.assertFalse(sched.tick(datetime(2026, 12, 9, 5, 29)))
            self.assertTrue(sched.tick(datetime(2026, 12, 9, 5, 30)))
            # Must not fire twice on the same date
            self.assertFalse(sched.tick(datetime(2026, 12, 9, 5, 30)))
            run_mock.assert_called_once()

    def test_concurrent_task_config_reads_thread_safe(self):
        from concurrent.futures import ThreadPoolExecutor

        task_ids = ["main", "daily", "power", "currencywarstemp", "universe", "unknowable"]

        def _read(idx: int) -> str:
            tid = task_ids[idx % len(task_ids)]
            cfg = self.runtime.task_catalog.get_task_config(tid)
            return cfg["id"]

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_read, range(24)))
        self.assertEqual(len(results), 24)

    def test_run_tasks_blocking_exit_codes(self):
        with (
            mock.patch("plugins.headless_server.runtime.install_cloud_hooks"),
            mock.patch("plugins.headless_server.runtime.install_no_notify_hook"),
        ):
            for side_effect, expected_rc in (
                (SystemExit(0), 0),
                (SystemExit(None), 0),
                (SystemExit(False), 0),
                (SystemExit(1), 1),
                (SystemExit(True), 1),
                (SystemExit("fatal message"), 1),
                (RuntimeError("boom"), 1),
            ):
                with mock.patch("plugins.headless_server.runtime.runpy.run_path", side_effect=side_effect):
                    rc = self.runtime.run_tasks_blocking(["main"], exit_browser_after=False, notify=False)
                self.assertEqual(rc, expected_rc, f"side_effect={side_effect!r}")

    def test_run_tasks_blocking_partial_vs_fatal_exit_code(self):
        from types import SimpleNamespace

        with (
            mock.patch("plugins.headless_server.runtime.install_cloud_hooks"),
            mock.patch("plugins.headless_server.runtime.install_no_notify_hook"),
        ):
            # steps_finished=True + SystemExit(1) => EXIT_PARTIAL
            fake_runs_partial = SimpleNamespace(_current_session=SimpleNamespace(record={"steps_finished": True}))
            with (
                mock.patch.dict(sys.modules, {"utils.runs": fake_runs_partial}),
                mock.patch("plugins.headless_server.runtime.runpy.run_path", side_effect=SystemExit(1)),
            ):
                rc = self.runtime.run_tasks_blocking(["main"], exit_browser_after=False, notify=False)
            self.assertEqual(rc, EXIT_PARTIAL)

            # steps_finished=False + SystemExit(1) => EXIT_ERROR
            fake_runs_fatal = SimpleNamespace(_current_session=SimpleNamespace(record={"steps_finished": False}))
            with (
                mock.patch.dict(sys.modules, {"utils.runs": fake_runs_fatal}),
                mock.patch("plugins.headless_server.runtime.runpy.run_path", side_effect=SystemExit(1)),
            ):
                rc = self.runtime.run_tasks_blocking(["main"], exit_browser_after=False, notify=False)
            self.assertEqual(rc, EXIT_ERROR)

            # Unhandled Exception must stay EXIT_ERROR even if a session exists
            with (
                mock.patch.dict(sys.modules, {"utils.runs": fake_runs_partial}),
                mock.patch("plugins.headless_server.runtime.runpy.run_path", side_effect=RuntimeError("crash")),
            ):
                rc = self.runtime.run_tasks_blocking(["main"], exit_browser_after=False, notify=False)
            self.assertEqual(rc, EXIT_ERROR)

    def test_worker_sequence_partial_completion_and_warning_summary(self):
        def _make_proc(lines: list[str], rc: int) -> mock.MagicMock:
            proc = mock.MagicMock()
            proc.pid = 12345
            proc.stdout = iter([ln + "\n" for ln in lines])
            proc.wait.return_value = rc
            return proc

        # 1. Single task returning EXIT_PARTIAL with inner sub-step errors + generic wrapper
        partial_proc = _make_proc(
            [
                "2026-12-18 04:21:20,000 | INFO | 开始执行日常准备",
                "2026-12-18 04:21:28,100 | ERROR | 兑换码失败：网络超时",
                "2026-12-18 04:21:29,200 | ERROR | 兑换码失败：网络超时",
                "2026-12-18 04:21:30,300 | ERROR | 历战余响未完成",
                "2026-12-18 04:21:32,154 | ERROR | 日常准备未完成",
            ],
            EXIT_PARTIAL,
        )
        with mock.patch("plugins.headless_server.runtime.subprocess.Popen", return_value=partial_proc):
            self.runtime._run_worker_sequence(
                tasks=["main"],
                workflow_name="",
                workflow_step_path="",
                account_tag="default",
                exit_browser_after=True,
                notify=False,
                run_id="test-partial-1",
            )
        st = self.runtime.get_task_status()
        self.assertEqual(st["last_exit_code"], EXIT_OK)
        self.assertEqual(st["last_error"], "")
        self.assertEqual(st["error"], "")
        self.assertEqual(st["last_result"], "completed_with_warnings")
        self.assertEqual(st["warning"], st["last_warning"])
        self.assertEqual(st["warning"], "兑换码失败：网络超时；历战余响未完成；日常准备未完成")

        # 2. Multi-task run: EXIT_PARTIAL followed by EXIT_OK must continue and keep completed_with_warnings
        procs = [
            _make_proc(
                [
                    "2026-12-18 04:21:30,100 | ERROR | 清体力未完成",
                    "2026-12-18 04:21:32,154 | ERROR | 日常准备未完成",
                ],
                EXIT_PARTIAL,
            ),
            _make_proc(["2026-12-18 04:22:00,000 | INFO | 任务完成"], EXIT_OK),
        ]
        with mock.patch("plugins.headless_server.runtime.subprocess.Popen", side_effect=procs) as popen_mock:
            self.runtime._run_worker_sequence(
                tasks=["daily", "power"],
                workflow_name="",
                workflow_step_path="",
                account_tag="default",
                exit_browser_after=True,
                notify=False,
                run_id="test-partial-2",
            )
        self.assertEqual(popen_mock.call_count, 2)
        st2 = self.runtime.get_task_status()
        self.assertEqual(st2["last_exit_code"], EXIT_OK)
        self.assertEqual(st2["last_error"], "")
        self.assertEqual(st2["last_result"], "completed_with_warnings")
        self.assertEqual(st2["warning"], "清体力未完成；日常准备未完成")

        # 3. Fatal failure (EXIT_ERROR) must still fail the run
        fatal_proc = _make_proc(["2026-12-18 04:25:00,000 | ERROR | 启动或连接浏览器失败"], EXIT_ERROR)
        with mock.patch("plugins.headless_server.runtime.subprocess.Popen", return_value=fatal_proc):
            self.runtime._run_worker_sequence(
                tasks=["main"],
                workflow_name="",
                workflow_step_path="",
                account_tag="default",
                exit_browser_after=True,
                notify=False,
                run_id="test-fatal-1",
            )
        st3 = self.runtime.get_task_status()
        self.assertEqual(st3["last_exit_code"], EXIT_ERROR)
        self.assertEqual(st3["last_result"], "failed")
        self.assertIn("启动或连接浏览器失败", st3["last_error"])
        self.assertEqual(st3["warning"], "")

        # 4. Clean success (EXIT_OK) sets last_result="completed" and clears warning/error
        ok_proc = _make_proc(["2026-12-18 04:30:00,000 | INFO | 全部完成"], EXIT_OK)
        with mock.patch("plugins.headless_server.runtime.subprocess.Popen", return_value=ok_proc):
            self.runtime._run_worker_sequence(
                tasks=["main"],
                workflow_name="",
                workflow_step_path="",
                account_tag="default",
                exit_browser_after=True,
                notify=False,
                run_id="test-ok-1",
            )
        st4 = self.runtime.get_task_status()
        self.assertEqual(st4["last_exit_code"], EXIT_OK)
        self.assertEqual(st4["last_result"], "completed")
        self.assertEqual(st4["last_error"], "")
        self.assertEqual(st4["warning"], "")


class TestCloudBridgeMemoryLeakFixes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.runtime = HeadlessRuntime(
            repo_root=REPO_ROOT,
            data_dir=root / "userdata",
            configs_dir=root / "configs",
            logs_dir=root / "logs",
        )
        self.bridge = self.runtime.cloud

    def tearDown(self):
        self.runtime.shutdown()
        self._tmp.cleanup()

    def test_new_doc_script_tracked_and_removed_on_stop_and_detach(self):
        with mock.patch.dict(
            os.environ,
            {"M7A_CDP_URL": "http://127.0.0.1:9222", "M7A_LOGIN_CDP_URL": ""},
            clear=False,
        ):
            fake_drv = mock.MagicMock()
            fake_drv.current_url = "https://sr.mihoyo.com/cloud"
            fake_drv.window_handles = ["tab-1"]
            fake_drv.execute_script.return_value = {"state": "login", "logged_in": False}
            fake_drv.execute_cdp_cmd.return_value = {"identifier": "script-42"}
            fake_proc = fake_drv.service.process
            fake_proc.poll.return_value = None

            with (
                mock.patch.object(self.bridge, "_probe_cdp_endpoint", return_value=True),
                mock.patch("selenium.webdriver.Chrome", return_value=fake_drv),
            ):
                self.bridge.start(navigate=False)
                self.assertEqual(self.bridge._new_doc_script_ids, ["script-42"])

                self.bridge.stop(navigate_blank=True)
                fake_drv.execute_cdp_cmd.assert_any_call(
                    "Page.removeScriptToEvaluateOnNewDocument",
                    {"identifier": "script-42"},
                )
                self.assertEqual(self.bridge._new_doc_script_ids, [])

            # Also verify detach_for_worker() removes tracked script before releasing
            fake_drv2 = mock.MagicMock()
            fake_drv2.current_url = "https://sr.mihoyo.com/cloud"
            fake_drv2.window_handles = ["tab-1"]
            fake_drv2.execute_script.return_value = {"state": "login", "logged_in": False}
            fake_drv2.execute_cdp_cmd.return_value = {"identifier": "script-99"}
            fake_drv2.service.process.poll.return_value = None

            with (
                mock.patch.object(self.bridge, "_probe_cdp_endpoint", return_value=True),
                mock.patch("selenium.webdriver.Chrome", return_value=fake_drv2),
            ):
                self.bridge.start(navigate=False)
                self.assertEqual(self.bridge._new_doc_script_ids, ["script-99"])
                self.bridge.detach_for_worker()
                fake_drv2.execute_cdp_cmd.assert_any_call(
                    "Page.removeScriptToEvaluateOnNewDocument",
                    {"identifier": "script-99"},
                )
                self.assertEqual(self.bridge._new_doc_script_ids, [])
                self.assertIsNone(self.bridge._driver)

    def test_start_defers_chrome_service_and_cleans_up_on_webdriver_failure(self):
        # 1. CDP probe fails -> ChromeService must NOT be instantiated
        with mock.patch.dict(
            os.environ,
            {"M7A_CDP_URL": "http://127.0.0.1:9222", "M7A_LOGIN_CDP_URL": ""},
            clear=False,
        ):
            with (
                mock.patch.object(self.bridge, "_probe_cdp_endpoint", return_value=False),
                mock.patch("selenium.webdriver.chrome.service.Service") as svc_cls,
            ):
                with self.assertRaises(CloudBrowserUnavailableError):
                    self.bridge.start(navigate=False)
                svc_cls.assert_not_called()

        # 2. Standalone browser_path missing -> ChromeService must NOT be instantiated
        with mock.patch.dict(
            os.environ,
            {"M7A_CDP_URL": "", "CGM_BROWSER_CDP_URL": "", "M7A_LOGIN_CDP_URL": "", "CGM_LOGIN_BROWSER_CDP_URL": ""},
            clear=False,
        ):
            with (
                mock.patch("plugins.headless_server.cloud_bridge.detect_system_browser_path", return_value=""),
                mock.patch("selenium.webdriver.chrome.service.Service") as svc_cls,
            ):
                with self.assertRaises(CloudBrowserUnavailableError):
                    self.bridge.start(navigate=False)
                svc_cls.assert_not_called()

        # 3. webdriver.Chrome raises -> service.process terminated+killed+reaped, pipes & log_output closed, process=None
        with mock.patch.dict(
            os.environ,
            {"M7A_CDP_URL": "http://127.0.0.1:9222", "M7A_LOGIN_CDP_URL": ""},
            clear=False,
        ):
            fake_service = mock.MagicMock()
            fake_proc = mock.MagicMock()
            fake_proc.poll.return_value = None
            fake_proc.wait.side_effect = [TimeoutError("hang"), 0]
            fake_log = mock.MagicMock()
            fake_service.process = fake_proc
            fake_service.log_output = fake_log

            with (
                mock.patch.object(self.bridge, "_probe_cdp_endpoint", return_value=True),
                mock.patch("selenium.webdriver.chrome.service.Service", return_value=fake_service),
                mock.patch("selenium.webdriver.Chrome", side_effect=RuntimeError("session failed")),
            ):
                with self.assertRaises(CloudBrowserUnavailableError):
                    self.bridge.start(navigate=False)

            fake_proc.terminate.assert_called_once()
            fake_proc.kill.assert_called_once()
            self.assertEqual(fake_proc.wait.call_count, 2)
            fake_proc.stdin.close.assert_called_once()
            fake_proc.stdout.close.assert_called_once()
            fake_proc.stderr.close.assert_called_once()
            fake_log.close.assert_called_once()
            self.assertIsNone(fake_service.process)

    def test_release_driver_closes_executor_reaps_kill_and_clears_service_process(self):
        fake_drv = mock.MagicMock()
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.wait.side_effect = [TimeoutError("stuck"), 0]
        fake_log = mock.MagicMock()
        fake_drv.service.process = fake_proc
        fake_drv.service.log_output = fake_log

        self.bridge._driver = fake_drv
        self.bridge._owns_browser = False
        self.bridge._release_driver_locked(close_browser=False)

        fake_drv.quit.assert_not_called()
        fake_drv.command_executor.close.assert_called_once()
        fake_proc.terminate.assert_called_once()
        fake_proc.kill.assert_called_once()
        self.assertEqual(fake_proc.wait.call_args_list, [mock.call(timeout=2), mock.call(timeout=1)])
        fake_proc.stdin.close.assert_called_once()
        fake_proc.stdout.close.assert_called_once()
        fake_proc.stderr.close.assert_called_once()
        fake_log.close.assert_called_once()
        self.assertIsNone(fake_drv.service.process)

    def test_is_connected_closes_owned_browser_on_disconnect(self):
        # Owned standalone browser -> must call drv.quit() on error so Chromium is not orphaned
        owned_drv = mock.MagicMock()
        type(owned_drv).current_url = mock.PropertyMock(side_effect=RuntimeError("disconnected"))
        self.bridge._driver = owned_drv
        self.bridge._owns_browser = True

        self.assertFalse(self.bridge.is_connected())
        owned_drv.quit.assert_called_once()
        owned_drv.command_executor.close.assert_called_once()
        self.assertIsNone(self.bridge._driver)

        # Shared CDP browser -> must NOT call drv.quit(), only detach chromedriver
        shared_drv = mock.MagicMock()
        type(shared_drv).current_url = mock.PropertyMock(side_effect=RuntimeError("disconnected"))
        shared_proc = shared_drv.service.process
        shared_proc.poll.return_value = None
        self.bridge._driver = shared_drv
        self.bridge._owns_browser = False

        self.assertFalse(self.bridge.is_connected())
        shared_drv.quit.assert_not_called()
        shared_drv.command_executor.close.assert_called_once()
        shared_proc.terminate.assert_called_once()
        self.assertIsNone(shared_drv.service.process)

    def test_stop_closes_extra_window_handles_and_clears_qr_cache(self):
        fake_drv = mock.MagicMock()
        fake_drv.window_handles = ["h1", "h2", "h3"]
        fake_drv.service.process.poll.return_value = None
        self.bridge._driver = fake_drv
        self.bridge._owns_browser = False
        self.bridge._qr_bytes = b"fake-qr-bytes"
        self.bridge._qr_link = "https://user.mihoyo.com/qr"
        self.bridge._qr_updated_at = 12345.0

        self.bridge.stop(navigate_blank=True)

        self.assertEqual(
            fake_drv.switch_to.window.call_args_list,
            [mock.call("h2"), mock.call("h3"), mock.call("h1")],
        )
        self.assertEqual(fake_drv.close.call_count, 2)
        fake_drv.get.assert_called_once_with("about:blank")
        self.assertEqual(self.bridge._qr_bytes, b"")
        self.assertEqual(self.bridge._qr_link, "")
        self.assertEqual(self.bridge._qr_updated_at, 0.0)

    def test_hooks_new_doc_script_tracked_and_removed_on_stop_and_failure_cleanup(self):
        from types import SimpleNamespace
        from module.game.cloud import CloudGameController

        with tempfile.TemporaryDirectory() as tmp:
            install_cloud_hooks(
                cdp_url="http://127.0.0.1:9222",
                profile_root=tmp,
                account_tag="acc1",
                driver_path="/usr/bin/chromedriver",
            )
            try:
                fake_cfg = SimpleNamespace(
                    browser_headless_enable=True,
                    browser_type="chromium",
                    browser_scale_factor=1.0,
                    browser_persistent_enable=True,
                    cloud_game_fullscreen_enable=False,
                    browser_launch_argument=[],
                    auto_battle_detect_enable=False,
                )
                ctrl = object.__new__(CloudGameController)
                ctrl.driver = None
                ctrl.cfg = fake_cfg
                ctrl.logger = mock.MagicMock()
                ctrl._headless_override = None
                ctrl._preserve_browser_on_exit = True
                ctrl._exit_cleanup_registered = True
                ctrl.last_start_error = ""
                ctrl.user_profile_path = tmp
                ctrl._wait_game_page_loaded = mock.MagicMock()
                ctrl._confirm_viewport_resolution = mock.MagicMock()
                ctrl._load_initial_local_storage = mock.MagicMock(return_value=False)
                ctrl._refresh_page = mock.MagicMock()

                fake_drv = mock.MagicMock()
                fake_drv.window_handles = ["h1"]
                fake_drv.current_url = "https://sr.mihoyo.com/cloud/#/home"
                fake_proc = fake_drv.service.process
                fake_proc.pid = 54321
                fake_proc.poll.return_value = None
                fake_drv.execute_script.return_value = True

                def cdp_side_effect(cmd, params):
                    if cmd == "Page.addScriptToEvaluateOnNewDocument":
                        return {"identifier": "hook-script-7"}
                    if cmd == "Runtime.evaluate":
                        return {"result": {"value": False}}
                    return {}

                fake_drv.execute_cdp_cmd.side_effect = cdp_side_effect

                with (
                    mock.patch("plugins.headless_server.hooks.probe_cdp_endpoint", return_value=True),
                    mock.patch("plugins.headless_server.hooks.detect_system_driver_path", return_value="/usr/bin/chromedriver"),
                    mock.patch("selenium.webdriver.Chrome", return_value=fake_drv),
                ):
                    self.assertTrue(ctrl.start_game_process(headless=True))
                    self.assertEqual(ctrl._new_doc_script_ids, ["hook-script-7"])

                self.assertTrue(ctrl.stop_game())
                fake_drv.execute_cdp_cmd.assert_any_call(
                    "Page.removeScriptToEvaluateOnNewDocument",
                    {"identifier": "hook-script-7"},
                )
                self.assertEqual(ctrl._new_doc_script_ids, [])
                fake_drv.command_executor.close.assert_called_once()
                fake_proc.terminate.assert_called_once()
                self.assertIsNone(fake_drv.service.process)
            finally:
                uninstall_cloud_hooks()

    def test_pil_context_managers_for_jpeg_resize_and_captcha_crop(self):
        import base64
        import io
        from PIL import Image

        # Create a small in-memory 200x100 PNG/JPEG test image
        with Image.new("RGB", (200, 100), color=(10, 20, 30)) as sample:
            jpg_buf = io.BytesIO()
            sample.save(jpg_buf, format="JPEG")
            raw_jpg_b64 = base64.b64encode(jpg_buf.getvalue()).decode("ascii")
            png_buf = io.BytesIO()
            sample.save(png_buf, format="PNG")
            raw_png = png_buf.getvalue()

        fake_drv = mock.MagicMock()
        fake_drv.current_url = "https://sr.mihoyo.com/cloud"
        fake_drv.execute_cdp_cmd.return_value = {"data": raw_jpg_b64}
        self.bridge._driver = fake_drv

        resized_bytes = self.bridge.capture_jpeg(quality=80, width=100)
        self.assertIsNotNone(resized_bytes)
        with Image.open(io.BytesIO(resized_bytes)) as out_jpg:
            self.assertEqual(out_jpg.size, (100, 50))

        with (
            mock.patch.object(
                self.bridge,
                "login_status",
                return_value={"captcha_required": True, "captcha": {"box": {"x": 10, "y": 10, "width": 60, "height": 40}}},
            ),
            mock.patch.object(self.bridge, "capture_png", return_value=raw_png),
        ):
            cropped_bytes = self.bridge.login_get_captcha_image()
            self.assertIsNotNone(cropped_bytes)
            with Image.open(io.BytesIO(cropped_bytes)) as out_png:
                self.assertEqual(out_png.size, (60, 40))


class TestCloudQuotaAndZeroPlaytime(unittest.TestCase):
    EXPECTED_KEYS = {
        "supported",
        "checked",
        "has_pass",
        "pass_name",
        "pass_days_left",
        "pass_expire_text",
        "remaining_minutes",
        "free_minutes",
        "paid_minutes",
        "remaining_text",
        "can_play",
        "exhausted",
        "raw_summary",
    }

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.runtime = HeadlessRuntime(
            repo_root=REPO_ROOT,
            data_dir=root / "userdata",
            configs_dir=root / "configs",
            logs_dir=root / "logs",
        )
        self.service = HeadlessApiService(self.runtime, access_token="quota-tok")

    def tearDown(self):
        self.runtime.shutdown()
        self._tmp.cleanup()

    def test_parse_cloud_quota_unified_schema_and_zero_false_positive(self):
        # 1. Active pass + free/paid playtime
        q1 = parse_cloud_quota_from_text("畅玩卡 剩余18天\n免费时长 120分钟\n星云币 5分钟")
        self.assertEqual(set(q1.keys()), self.EXPECTED_KEYS)
        self.assertTrue(q1["supported"])
        self.assertTrue(q1["checked"])
        self.assertTrue(q1["has_pass"])
        self.assertEqual(q1["pass_name"], "畅玩卡")
        self.assertEqual(q1["pass_days_left"], 18)
        self.assertEqual(q1["pass_expire_text"], "剩余18天")
        self.assertEqual(q1["free_minutes"], 120)
        self.assertEqual(q1["paid_minutes"], 5)
        self.assertEqual(q1["remaining_minutes"], 125)
        self.assertEqual(q1["remaining_text"], "2小时5分钟")
        self.assertTrue(q1["can_play"])
        self.assertFalse(q1["exhausted"])

        # 2. Active pass with 0 free & 0 paid MUST NOT be exhausted
        q2 = parse_cloud_quota_from_text("畅玩卡 剩余7天\n免费时长 0分钟\n星云币 0分钟")
        self.assertTrue(q2["has_pass"])
        self.assertTrue(q2["can_play"])
        self.assertFalse(q2["exhausted"])

        # 3. No pass + 0 free + 0 paid => exhausted=True
        q3 = parse_cloud_quota_from_text("畅玩卡 未开通\n免费时长 0分钟\n星云币时长 0分钟")
        self.assertTrue(q3["checked"])
        self.assertIs(q3["has_pass"], False)
        self.assertEqual(q3["remaining_minutes"], 0)
        self.assertEqual(q3["remaining_text"], "0分钟")
        self.assertIs(q3["can_play"], False)
        self.assertTrue(q3["exhausted"])

        # 4. Rendered DOM wallet with 0/0 and no active pass => exhausted=True
        q4 = parse_cloud_quota_from_text(
            "欢迎来到云·星穹铁道",
            {"paid_raw": "0", "free_raw": "0", "wallet_rendered": True},
        )
        self.assertTrue(q4["checked"])
        self.assertIs(q4["has_pass"], False)
        self.assertEqual(q4["remaining_minutes"], 0)
        self.assertTrue(q4["exhausted"])

        # 5. Unrendered / empty / partial text MUST NOT be exhausted (zero false positive!)
        q_empty = parse_cloud_quota_from_text("")
        self.assertFalse(q_empty["checked"])
        self.assertFalse(q_empty["exhausted"])
        self.assertIsNone(q_empty["has_pass"])

        q_partial = parse_cloud_quota_from_text("畅玩卡 未开通\n免费时长 0分钟")
        self.assertTrue(q_partial["checked"])
        self.assertEqual(q_partial["free_minutes"], 0)
        self.assertIsNone(q_partial["paid_minutes"])
        self.assertIsNone(q_partial["remaining_minutes"])
        self.assertFalse(q_partial["exhausted"])

        # 6. Explicit zero-duration prompt => exhausted=True
        q_dlg = parse_cloud_quota_from_text("", {"dialog_text": "温馨提示：星云币时长不足，无法消耗免费时长"})
        self.assertTrue(q_dlg["checked"])
        self.assertIs(q_dlg["can_play"], False)
        self.assertTrue(q_dlg["exhausted"])

    def test_status_and_login_status_expose_cloud_quota_and_enter_game_aborts_early(self):
        fake_drv = mock.MagicMock()
        fake_drv.current_url = "https://sr.mihoyo.com/cloud/#/home"
        fake_drv.find_elements.return_value = []

        def fake_exec(script, *args):
            if "entryState" in script or "signed_in_lobby" in script:
                return {"state": "signed_in_lobby", "logged_in": True}
            if "wallet_rendered" in script:
                return {
                    "paid_raw": "0",
                    "free_raw": "0",
                    "pass_raw": "畅玩卡 未开通",
                    "wallet_text": "畅玩卡 未开通 免费时长 0分钟 星云币 0分钟",
                    "wallet_rendered": True,
                    "dialog_text": "",
                    "body_text": "畅玩卡 未开通 免费时长 0分钟 星云币 0分钟",
                    "aid": "10001",
                }
            if "geetest_panel_box" in script:
                return {"active": False, "box": None}
            return {}

        fake_drv.execute_script.side_effect = fake_exec
        self.runtime.cloud._driver = fake_drv

        auth = "Bearer quota-tok"
        st1, body1 = self.service.handle_json("GET", "/api/cloudgame/status", auth_header=auth)
        self.assertEqual(st1, 200)
        q1 = body1["data"]["cloud_quota"]
        self.assertTrue(q1["checked"])
        self.assertTrue(q1["exhausted"])
        self.assertEqual(q1["remaining_minutes"], 0)

        st2, body2 = self.service.handle_json("GET", "/api/cloudgame/login/status", auth_header=auth)
        self.assertEqual(st2, 200)
        self.assertTrue(body2["data"]["cloud_quota"]["exhausted"])

        # enter_game must immediately abort without clicking start button
        enter_res = self.runtime.cloud.enter_game(timeout=5.0)
        self.assertFalse(enter_res["ok"])
        self.assertEqual(enter_res["result"], "no_playtime")
        self.assertEqual(enter_res["message"], NO_PLAYTIME_ERROR_MESSAGE)
        self.assertTrue(enter_res["cloud_quota"]["exhausted"])

    def test_worker_hooks_probe_quota_file_and_abort_or_allow_pass(self):
        from module.game.cloud import CloudGameController
        from module.game.cloud_errors import CloudGameZeroDurationError

        with tempfile.TemporaryDirectory() as tmp:
            q_file = Path(tmp) / "quota.json"
            install_cloud_hooks(cdp_url="http://127.0.0.1:9222", quota_file=str(q_file))
            try:
                ctrl = object.__new__(CloudGameController)
                ctrl.logger = mock.MagicMock()
                ctrl._read_entry_state = mock.MagicMock(return_value="signed_in_lobby")

                # Case A: active pass with 0/0 minutes -> writes quota_file and returns (None, None)
                pass_drv = mock.MagicMock()
                pass_drv.execute_script.return_value = {
                    "paid_raw": "0",
                    "free_raw": "0",
                    "pass_raw": "畅玩卡 剩余18天",
                    "wallet_text": "畅玩卡 剩余18天 免费时长 0分钟 星云币 0分钟",
                    "wallet_rendered": True,
                    "dialog_text": "",
                    "body_text": "",
                    "aid": "10001",
                }
                ctrl.driver = pass_drv
                self.assertEqual(ctrl._get_remaining_playtime(), (None, None))
                written = read_quota_file(q_file)
                self.assertIsNotNone(written)
                self.assertTrue(written["has_pass"])
                self.assertEqual(written["pass_days_left"], 18)
                self.assertFalse(written["exhausted"])
                self.assertFalse(is_zero_duration_triggered())

                # Case B: no pass + 0/0 -> writes exhausted quota_file and raises CloudGameZeroDurationError
                zero_drv = mock.MagicMock()
                zero_drv.execute_script.return_value = {
                    "paid_raw": "0",
                    "free_raw": "0",
                    "pass_raw": "畅玩卡 未开通",
                    "wallet_text": "畅玩卡 未开通 免费时长 0分钟 星云币 0分钟",
                    "wallet_rendered": True,
                    "dialog_text": "",
                    "body_text": "",
                    "aid": "10001",
                }
                ctrl.driver = zero_drv
                with self.assertRaises(CloudGameZeroDurationError):
                    ctrl.enter_cloud_game()
                self.assertTrue(is_zero_duration_triggered())
                written2 = read_quota_file(q_file)
                self.assertIsNotNone(written2)
                self.assertTrue(written2["exhausted"])
            finally:
                uninstall_cloud_hooks()

    def test_run_tasks_blocking_returns_exit_zero_duration(self):
        from types import SimpleNamespace
        from module.game.cloud_errors import CloudGamePaidTimeExhaustedError, CloudGameZeroDurationError

        with tempfile.TemporaryDirectory() as tmp:
            q_file = Path(tmp) / "worker_quota.json"
            with (
                mock.patch("plugins.headless_server.runtime.install_cloud_hooks"),
                mock.patch("plugins.headless_server.runtime.install_no_notify_hook"),
            ):
                # 1. Direct CloudGameZeroDurationError
                with mock.patch(
                    "plugins.headless_server.runtime.runpy.run_path",
                    side_effect=CloudGameZeroDurationError("云游戏剩余时长为 0，停止运行"),
                ):
                    rc1 = self.runtime.run_tasks_blocking(
                        ["main"], exit_browser_after=False, notify=False, quota_file=str(q_file)
                    )
                self.assertEqual(rc1, EXIT_ZERO_DURATION)
                self.assertTrue((read_quota_file(q_file) or {}).get("exhausted"))
                q_file.unlink(missing_ok=True)

                # 2. Direct CloudGamePaidTimeExhaustedError (subclasses SystemExit)
                with mock.patch(
                    "plugins.headless_server.runtime.runpy.run_path",
                    side_effect=CloudGamePaidTimeExhaustedError("云游戏付费时长已耗尽，游戏中断"),
                ):
                    rc2 = self.runtime.run_tasks_blocking(
                        ["main"], exit_browser_after=False, notify=False, quota_file=str(q_file)
                    )
                self.assertEqual(rc2, EXIT_ZERO_DURATION)
                q_file.unlink(missing_ok=True)

                # 3. SystemExit(1) with run_session.record reason="cloud_game_paid_time_exhausted"
                fake_runs = SimpleNamespace(
                    _current_session=SimpleNamespace(
                        record={"reason": "cloud_game_paid_time_exhausted", "error": "付费时长已耗尽"}
                    )
                )
                with (
                    mock.patch.dict(sys.modules, {"utils.runs": fake_runs}),
                    mock.patch("plugins.headless_server.runtime.runpy.run_path", side_effect=SystemExit(1)),
                ):
                    rc3 = self.runtime.run_tasks_blocking(
                        ["main"], exit_browser_after=False, notify=False, quota_file=str(q_file)
                    )
                self.assertEqual(rc3, EXIT_ZERO_DURATION)

    def test_worker_sequence_live_quota_and_no_playtime_result(self):
        import main_headless

        # Verify CLI --quota-file forwarding
        with mock.patch("plugins.headless_server.runtime.HeadlessRuntime") as rt_cls:
            rt_inst = rt_cls.return_value
            rt_inst.run_tasks_blocking.return_value = EXIT_ZERO_DURATION
            rc_cli = main_headless.main(["--worker", "--task", "main", "--quota-file", "/tmp/q_test.json"])
            self.assertEqual(rc_cli, EXIT_ZERO_DURATION)
            self.assertEqual(rt_inst.run_tasks_blocking.call_args.kwargs["quota_file"], "/tmp/q_test.json")

        # Verify live quota streaming during running + clean no_playtime on EXIT_ZERO_DURATION
        live_seen: list[dict] = []

        def fake_popen(cmd, **kwargs):
            q_idx = cmd.index("--quota-file") + 1
            q_path = Path(cmd[q_idx])
            self.assertEqual(kwargs["env"]["M7A_QUOTA_FILE"], str(q_path))
            self.runtime._quota_file = q_path
            self.runtime._task_state["running"] = True

            quota_payload = parse_cloud_quota_from_text("畅玩卡 未开通\n免费时长 0分钟\n星云币 0分钟")

            def _lines():
                yield "2026-12-18 07:00:00 | INFO | 正在检测云游戏剩余时长...\n"
                write_quota_file(q_path, quota_payload)
                # Poll get_task_status while worker is still running -> must see cloud_quota LIVE!
                st_live = self.runtime.get_task_status()
                live_seen.append(st_live["cloud_quota"])
                yield f"2026-12-18 07:00:01 | ERROR | {NO_PLAYTIME_ERROR_MESSAGE}\n"

            proc = mock.MagicMock()
            proc.pid = 22222
            proc.stdout = _lines()
            proc.wait.return_value = EXIT_ZERO_DURATION
            return proc

        with mock.patch("plugins.headless_server.runtime.subprocess.Popen", side_effect=fake_popen) as popen_mock:
            self.runtime._run_worker_sequence(
                tasks=["daily", "power"],
                workflow_name="",
                workflow_step_path="",
                account_tag="default",
                exit_browser_after=True,
                notify=False,
                run_id="test-zero-1",
            )

        # Must abort immediately after first unit (never launch second unit "power")
        self.assertEqual(popen_mock.call_count, 1)
        self.assertEqual(len(live_seen), 1)
        self.assertTrue(live_seen[0]["exhausted"])

        final_st = self.runtime.get_task_status()
        self.assertFalse(final_st["running"])
        self.assertEqual(final_st["last_exit_code"], EXIT_ZERO_DURATION)
        self.assertEqual(final_st["last_result"], "no_playtime")
        self.assertEqual(final_st["last_error"], NO_PLAYTIME_ERROR_MESSAGE)
        self.assertIsNotNone(final_st["cloud_quota"])
        self.assertTrue(final_st["cloud_quota"]["exhausted"])
        self.assertEqual(final_st["cloud_quota"]["remaining_minutes"], 0)


class TestTaskCatalogSchemaAndI18n(unittest.TestCase):
    WHITELISTED_TASKS = (
        "main",
        "routine",
        "daily",
        "power",
        "universe",
        "divergent",
        "currencywars",
        "unknowable",
        "forgottenhall",
        "purefiction",
        "apocalyptic",
    )

    FORBIDDEN_STATE_OR_DESKTOP_KEYS = {
        "scheduled_tasks",
        "last_run_timestamp",
        "overview_daily_activity",
        "overview_power",
        "weekly_divergent_timestamp",
        "currencywars_timestamp",
        "universe_timestamp",
        "forgottenhall_timestamp",
        "purefiction_timestamp",
        "apocalyptic_timestamp",
        "unknowable_done_at",
        "divergent_universe_daily_completed_count",
        "divergent_universe_daily_completed_timestamp",
        "divergent_universe_weekly_completed_count",
        "divergent_universe_weekly_completed_timestamp",
        "asset_lc3_star_superimpose_enable",
    }

    def setUp(self):
        from plugins.headless_server.task_catalog import M7aTaskCatalog

        self._tmp = tempfile.TemporaryDirectory()
        self.catalog = M7aTaskCatalog(REPO_ROOT, Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_all_whitelisted_tasks_chinese_schema_no_state_leaks_no_object_options(self):
        import re

        zh_re = re.compile(r"[\u4e00-\u9fff]")
        listed = {t["id"]: t for t in self.catalog.list_tasks()}

        for tid in self.WHITELISTED_TASKS:
            self.assertIn(tid, listed)
            self.assertTrue(zh_re.search(listed[tid]["name"]), f"task {tid} name not Chinese: {listed[tid]['name']!r}")
            self.assertTrue(
                zh_re.search(listed[tid]["description"]),
                f"task {tid} description not Chinese: {listed[tid]['description']!r}",
            )

            cfg = self.catalog.get_task_config(tid)
            fields = cfg["fields"]
            self.assertGreater(len(fields), 0, f"task {tid} unexpectedly has 0 fields")
            self.assertEqual(
                listed[tid]["config_count"],
                len(fields),
                f"task {tid} list_tasks config_count mismatch",
            )

            seen_keys: set[str] = set()
            seen_labels: set[str] = set()
            for f in fields:
                key = f["key"]
                self.assertNotIn(key, seen_keys, f"duplicate key {key} in {tid}")
                seen_keys.add(key)
                self.assertNotIn(
                    key,
                    self.FORBIDDEN_STATE_OR_DESKTOP_KEYS,
                    f"forbidden state/desktop key {key} leaked into {tid}",
                )

                label = f["label"]
                self.assertEqual(label, f["title"])
                self.assertNotEqual(label, key, f"raw key label for {tid}.{key}")
                self.assertTrue(zh_re.search(label), f"non-Chinese label for {tid}.{key}: {label!r}")
                self.assertNotIn(label, seen_labels, f"duplicate ambiguous label {label!r} in {tid}")
                seen_labels.add(label)

                desc = f["description"]
                self.assertTrue(zh_re.search(desc), f"missing/non-Chinese description for {tid}.{key}: {desc!r}")

                if "options" in f:
                    opts = f["options"]
                    opt_labels = f.get("option_labels", {})
                    self.assertIsInstance(opts, list)
                    self.assertGreater(len(opts), 0)
                    seen_opt_keys: set[tuple[bool, object]] = set()
                    for opt in opts:
                        self.assertNotIsInstance(opt, (dict, list), f"nested object option in {tid}.{key}: {opt!r}")
                        dedup = (isinstance(opt, bool), opt)
                        self.assertNotIn(dedup, seen_opt_keys, f"duplicate option {opt!r} in {tid}.{key}")
                        seen_opt_keys.add(dedup)
                        lkey = ("true" if opt else "false") if isinstance(opt, bool) else str(opt)
                        self.assertIn(lkey, opt_labels, f"missing option_label for {tid}.{key}={opt!r}")
                        self.assertTrue(
                            zh_re.search(opt_labels[lkey]),
                            f"non-Chinese option label for {tid}.{key}={opt!r}: {opt_labels[lkey]!r}",
                        )
                    if f["kind"] == "select" and f["value"] not in (None, ""):
                        self.assertTrue(
                            any(isinstance(o, bool) == isinstance(f["value"], bool) and o == f["value"] for o in opts),
                            f"current value {f['value']!r} not in options for {tid}.{key}",
                        )

    def test_task_isolation_and_field_kinds(self):
        # unknowable must map to unknowable_* fields, NOT universe_*
        unk_keys = [f["key"] for f in self.catalog.get_task_config("unknowable")["fields"]]
        self.assertTrue(all(k.startswith("unknowable_") for k in unk_keys), unk_keys)
        self.assertIn("unknowable_mode", unk_keys)
        self.assertIn("unknowable_tendency", unk_keys)

        # divergent vs universe separation
        div_fields = {f["key"]: f for f in self.catalog.get_task_config("divergent")["fields"]}
        self.assertNotIn("universe_enable", div_fields)
        self.assertEqual(div_fields["weekly_divergent_type"]["kind"], "select")
        self.assertEqual(div_fields["weekly_divergent_level"]["kind"], "select")
        self.assertEqual(div_fields["weekly_divergent_level"]["option_labels"]["6"], "难度 Ⅹ（星阶模式）")
        self.assertEqual(div_fields["divergent_station_priority"]["kind"], "json")
        self.assertEqual(div_fields["divergent_station_disabled"]["kind"], "multi_selection")
        self.assertEqual(len(div_fields["divergent_station_disabled"]["options"]), 9)

        uni_fields = {f["key"]: f for f in self.catalog.get_task_config("universe")["fields"]}
        self.assertNotIn("weekly_divergent_enable", uni_fields)
        self.assertEqual(uni_fields["universe_category"]["kind"], "select")
        self.assertEqual(uni_fields["universe_frequency"]["kind"], "select")
        self.assertEqual(uni_fields["universe_operation_mode"]["kind"], "select")
        self.assertEqual(uni_fields["universe_fate"]["kind"], "select")

        # Challenge tasks must each expose ONLY their own 6 fields with kind=json for level/teams
        for prefix in ("forgottenhall", "purefiction", "apocalyptic"):
            c_fields = {f["key"]: f for f in self.catalog.get_task_config(prefix)["fields"]}
            self.assertEqual(len(c_fields), 6)
            self.assertTrue(all(k.startswith(f"{prefix}_") for k in c_fields), list(c_fields))
            self.assertEqual(c_fields[f"{prefix}_level"]["kind"], "json")
            self.assertEqual(c_fields[f"{prefix}_team1"]["kind"], "json")

        # Power structured lists & dicts must use kind=json even when default is []
        pwr_fields = {f["key"]: f for f in self.catalog.get_task_config("power")["fields"]}
        for jk in ("power_plan", "instance_teams", "instance_names", "instance_names_challenge_count", "borrow_friends"):
            self.assertEqual(pwr_fields[jk]["kind"], "json", f"power.{jk} must be json")
        self.assertEqual(pwr_fields["instance_type"]["kind"], "select")
        self.assertEqual(pwr_fields["build_target_scheme"]["kind"], "select")
        self.assertEqual(pwr_fields["instance_team_number"]["kind"], "select")
        self.assertEqual(pwr_fields["instance_team_number"]["option_labels"]["6"], "6 号队")
        self.assertEqual(pwr_fields["borrow_scroll_times"]["minimum"], 1)
        self.assertEqual(pwr_fields["borrow_scroll_times"]["maximum"], 10)

        # Currency wars enums must all be Chinese selects
        cw_fields = {f["key"]: f for f in self.catalog.get_task_config("currencywars")["fields"]}
        for sk in (
            "currencywars_type",
            "currencywars_rank_difficulty",
            "currencywars_strategy",
            "currencywars_investment_priority",
            "currencywars_unfinished_match",
        ):
            self.assertEqual(cw_fields[sk]["kind"], "select", f"currencywars.{sk} must be select")

    def test_update_and_reset_task_config_roundtrip_preserves_yaml_types(self):
        # 1. Nested dicts, list-of-lists, list-of-dicts, stringified JSON, scalar coercion
        updated = self.catalog.update_task_config(
            "power",
            {
                "instance_type": "侵蚀隧洞",
                "instance_team_number": 4,
                "power_plan": '[["拟造花萼（金）", "回忆之蕾", 6]]',
                "instance_teams": [{"instance_name": "睿治之径", "team_number": 2}],
                "instance_names": {"侵蚀隧洞": "幽冥之径"},
            },
        )
        vals = updated["values"]
        self.assertEqual(vals["instance_type"], "侵蚀隧洞")
        self.assertEqual(vals["instance_team_number"], "4")
        self.assertIs(type(vals["instance_team_number"]), str)
        self.assertEqual(vals["power_plan"], [["拟造花萼（金）", "回忆之蕾", 6]])
        self.assertEqual(vals["instance_teams"], [{"instance_name": "睿治之径", "team_number": 2}])
        self.assertEqual(vals["instance_names"]["侵蚀隧洞"], "幽冥之径")
        self.assertEqual(vals["instance_names"]["历战余响"], "毁灭的开端")

        # Re-reading must not introduce duplicate options for quoted YAML strings
        pwr_fields = {f["key"]: f for f in self.catalog.get_task_config("power")["fields"]}
        self.assertEqual(len(pwr_fields["instance_team_number"]["options"]), 12)
        self.assertEqual(pwr_fields["instance_team_number"]["option_labels"]["4"], "4 号队")

        # 2. Challenge integer-list coercion protects against legacy comma-split string lists
        fh = self.catalog.update_task_config(
            "forgottenhall",
            {
                "forgottenhall_enable": True,
                "forgottenhall_level": ["9", "12"],
                "forgottenhall_team1": [["Asta", -1], ["Huohuo", 1]],
            },
        )
        self.assertTrue(fh["values"]["forgottenhall_enable"])
        self.assertEqual(fh["values"]["forgottenhall_level"], [9, 12])
        self.assertTrue(all(type(x) is int for x in fh["values"]["forgottenhall_level"]))

        # 3. Divergent multi-selection & integer select
        div = self.catalog.update_task_config(
            "divergent",
            {
                "weekly_divergent_type": "normal",
                "weekly_divergent_level": "6",
                "divergent_station_disabled": ["战斗", "异常"],
            },
        )
        self.assertEqual(div["values"]["weekly_divergent_type"], "normal")
        self.assertEqual(div["values"]["weekly_divergent_level"], 6)
        self.assertIs(type(div["values"]["weekly_divergent_level"]), int)
        self.assertEqual(div["values"]["divergent_station_disabled"], ["战斗", "异常"])

        # 4. Reset restores defaults cleanly
        reset = self.catalog.reset_task_config("divergent")
        self.assertEqual(reset["values"]["weekly_divergent_type"], "cycle")
        self.assertEqual(reset["values"]["weekly_divergent_level"], 5)
        self.assertEqual(reset["values"]["divergent_station_disabled"], [])


if __name__ == "__main__":
    unittest.main()
