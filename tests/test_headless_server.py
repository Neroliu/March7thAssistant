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

from plugins.headless_server import CloudBrowserUnavailableError, EXIT_ERROR, EXIT_OK, EXIT_PARTIAL
from plugins.headless_server.hooks import (
    install_cloud_hooks,
    install_no_notify_hook,
    parse_cdp_debugger_address,
    probe_cdp_endpoint,
    resolve_account_profile_dir,
    uninstall_cloud_hooks,
    uninstall_no_notify_hook,
    url_matches_target,
    wrap_driver_with_io_lock,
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


if __name__ == "__main__":
    unittest.main()
