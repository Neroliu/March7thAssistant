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

from plugins.headless_server.hooks import (
    install_cloud_hooks,
    parse_cdp_debugger_address,
    resolve_account_profile_dir,
    uninstall_cloud_hooks,
)
from plugins.headless_server.runtime import HeadlessRuntime
from plugins.headless_server.scheduler import DailyScheduler
from plugins.headless_server.server import HeadlessApiService, build_openapi_spec
from plugins.headless_server.settings import PluginSettingsStore, sanitize_account_tag


class TestSettingsAndHooks(unittest.TestCase):
    def test_sanitize_account_tag(self):
        self.assertEqual(sanitize_account_tag("default"), "default")
        self.assertEqual(sanitize_account_tag(" user/123 @ test "), "user_123_test")
        self.assertEqual(sanitize_account_tag("..."), "default")

    def test_parse_cdp_debugger_address(self):
        self.assertEqual(parse_cdp_debugger_address("http://127.0.0.1:9222"), "127.0.0.1:9222")
        self.assertEqual(parse_cdp_debugger_address("127.0.0.1:9222/"), "127.0.0.1:9222")
        self.assertEqual(parse_cdp_debugger_address(""), "")

    def test_settings_env_overrides_and_masking(self):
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

                # Updating with masked "***" must preserve the real secret
                store.update({"server": {"access_token": "***"}, "cloud": {"account_tag": "alt-1"}})
                self.assertEqual(store.get()["server"]["access_token"], "super-secret-token")
                self.assertEqual(store.get()["cloud"]["account_tag"], "alt-1")

    def test_resolve_account_profile_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = resolve_account_profile_dir(tmp, "acct 01")
            self.assertEqual(p, Path(tmp).resolve() / "acct_01")

    def test_cloud_hooks_cdp_stop_never_kills_shared_browser(self):
        """When M7A_CDP_URL is active, stop_game() must navigate to about:blank & release driver only."""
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
                fake_ctrl.driver.get.assert_called_once_with("about:blank")
                fake_ctrl.driver.quit.assert_not_called()
                fake_ctrl._release_attached_driver.assert_called_once()
            finally:
                uninstall_cloud_hooks()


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


if __name__ == "__main__":
    unittest.main()
