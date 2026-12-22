"""Unit tests for March7thAssistant Native Protocol Mode (cgm-webrtc sidecar + miHoYo Cloud HTTP)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import io
import json
import logging
import os
import socketserver
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from module.automation.input_base import InputBase, limit_input_deadline
from module.game.cloud_errors import (
    CloudGameDisconnectedError,
    CloudGameQueueTimeoutError,
    CloudGameZeroDurationError,
)
from plugins.headless_server.hooks import (
    install_cloud_hooks,
    is_zero_duration_triggered,
    read_quota_file,
    uninstall_cloud_hooks,
)
from plugins.headless_server.native_stream import (
    CGMF_FORMAT_BGR24,
    DEFAULT_SR_APP_KEY,
    MihoyoCloudApiError,
    MihoyoStarRailCloudHttpClient,
    NativeCloudInput,
    NativeStreamClient,
    SdkStartGameParams,
    _encode_varint,
    build_cgmf_frame,
    build_combo_token_header,
    decode_sdk_start_game_params,
    encode_sdk_start_game_params,
    load_native_session,
    parse_cgmf_frame,
    parse_wallet_response_to_cloud_quota,
    probe_sidecar_health,
    resolve_transport_mode,
    save_native_session,
    sign_mihoyo_hmac,
)
from plugins.headless_server.runtime import HeadlessRuntime
from plugins.headless_server.settings import PluginSettingsStore


class _MockSidecarState:
    """In-memory state backing the local mock cgm-webrtc HTTP server."""

    def __init__(self, *, token: str = "test-secret-token", width: int = 8, height: int = 4):
        self.token = token
        self.width = width
        self.height = height
        self.sessions: dict[str, dict] = {}
        self.create_payloads: list[dict] = []
        self.inputs: list[dict] = []
        self.deleted_sessions: list[str] = []
        self.status_sequence: list[str] = ["connecting", "streaming"]
        self.frame_seq = 1
        self.healthy = True
        self.protocols = ["welink", "mihoyo"]
        # Build a distinctive BGR24 test frame: blue=10, green=20, red=30
        self.bgr_frame = bytes([10, 20, 30]) * (width * height)
        img = Image.frombytes("RGB", (width, height), self.bgr_frame, "raw", "BGR")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        self.jpg_frame = buf.getvalue()


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _start_mock_sidecar(state: _MockSidecarState) -> tuple[_ThreadedHTTPServer, str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _check_auth(self) -> bool:
            if not state.token:
                return True
            auth = self.headers.get("Authorization", "")
            return auth == f"Bearer {state.token}"

        def _send_json(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/health":
                if not state.healthy:
                    self._send_json(503, {"status": "error"})
                    return
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "protocols": state.protocols,
                        "codecs": {"h264": True, "opus": True},
                    },
                )
                return
            if not self._check_auth():
                self._send_json(401, {"error": "unauthorized"})
                return
            if path.startswith("/api/sessions/") and path.endswith("/status"):
                sid = path.split("/")[3]
                sess = state.sessions.get(sid)
                if not sess:
                    self._send_json(404, {"error": "not found"})
                    return
                if sess["status_idx"] < len(state.status_sequence):
                    sess["state"] = state.status_sequence[sess["status_idx"]]
                    sess["status_idx"] += 1
                self._send_json(
                    200,
                    {
                        "session_id": sid,
                        "state": sess["state"],
                        "width": state.width,
                        "height": state.height,
                        "frame_seq": state.frame_seq,
                    },
                )
                return
            if path.startswith("/api/sessions/") and path.endswith("/frame.bgr"):
                sid = path.split("/")[3]
                if sid not in state.sessions:
                    self._send_json(404, {"error": "not found"})
                    return
                raw = state.bgr_frame
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("X-Frame-Width", str(state.width))
                self.send_header("X-Frame-Height", str(state.height))
                self.send_header("X-Frame-Seq", str(state.frame_seq))
                self.send_header("X-Frame-ColorSpace", "bt709")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                state.frame_seq += 1
                return
            if path.startswith("/api/sessions/") and path.endswith("/frame.jpg"):
                sid = path.split("/")[3]
                if sid not in state.sessions:
                    self._send_json(404, {"error": "not found"})
                    return
                raw = state.jpg_frame
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self._send_json(404, {"error": "unknown"})

        def do_POST(self):
            if not self._check_auth():
                self._send_json(401, {"error": "unauthorized"})
                return
            path = self.path.split("?", 1)[0]
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            if path == "/api/sessions":
                state.create_payloads.append(body)
                sid = f"sess-{len(state.create_payloads)}"
                state.sessions[sid] = {"state": "connecting", "status_idx": 0}
                self._send_json(200, {"session_id": sid, "protocol": body.get("protocol"), "state": "connecting"})
                return
            if path.startswith("/api/sessions/") and path.endswith("/input"):
                sid = path.split("/")[3]
                if sid not in state.sessions:
                    self._send_json(404, {"error": "not found"})
                    return
                state.inputs.append(body)
                self._send_json(200, {"ok": True})
                return
            self._send_json(404, {"error": "unknown"})

        def do_DELETE(self):
            if not self._check_auth():
                self._send_json(401, {"error": "unauthorized"})
                return
            path = self.path.split("?", 1)[0]
            if path.startswith("/api/sessions/"):
                sid = path.split("/")[3]
                state.sessions.pop(sid, None)
                state.deleted_sessions.append(sid)
                self._send_json(200, {"ok": True})
                return
            self._send_json(404, {"error": "unknown"})

    srv = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


class TestMihoyoSigningAndProtobuf(unittest.TestCase):
    def test_hmac_sha256_and_combo_token_header(self):
        params = {
            "open_id": "100200300",
            "app_id": "11",
            "combo_token": "tok_abc_123",
            "channel_id": "1",
        }
        expected_canonical = "app_id=11&channel_id=1&combo_token=tok_abc_123&open_id=100200300"
        expected_sig = hmac.new(
            DEFAULT_SR_APP_KEY.encode("utf-8"),
            expected_canonical.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        self.assertEqual(sign_mihoyo_hmac(params), expected_sig)

        header = build_combo_token_header(
            app_id="11",
            channel_id="1",
            open_id="100200300",
            combo_token="tok_abc_123",
        )
        self.assertEqual(
            header,
            f"ai=11;ci=1;oi=100200300;ct=tok_abc_123;si={expected_sig};bi=hkrpg_cn",
        )

    def test_sdk_start_game_params_protobuf_roundtrip_and_unknown_fields(self):
        orig = SdkStartGameParams(
            sid="sid-998877",
            ca_id="ca-01",
            pod_id="pod-sh-42",
            game_token="gtoken-xyz",
            resolution="1920x1080",
            target_fps=60,
            cmd_line="lang=zh-CN w=1920 h=1080",
            game_svr_addr="203.0.113.10",
            rtc_udp_port=24680,
            additional_game_svr_addrs=["203.0.113.11"],
            game_server_wss_url="wss://rtc.mihoyo.example/ws",
            big_isp=2,
            game_control_channel_url="wss://ctrl.mihoyo.example/ctrl",
            is_ipv6=True,
            game_svr_addr_ipv6="2001:db8::1",
            rtc_udp_port_ipv6=24681,
        )
        wire = encode_sdk_start_game_params(orig)
        # Append unknown fields of wire types 0 (varint), 1 (64-bit), 2 (bytes), 5 (32-bit),
        # including multi-byte varint field tags (>= 16)
        unknown_extra = (
            _encode_varint((30 << 3) | 0)
            + _encode_varint(7)
            + _encode_varint((31 << 3) | 1)
            + b"\x01\x02\x03\x04\x05\x06\x07\x08"
            + _encode_varint((32 << 3) | 2)
            + _encode_varint(3)
            + b"abc"
            + _encode_varint((33 << 3) | 5)
            + b"\x01\x02\x03\x04"
        )
        raw_b64 = base64.b64encode(wire + unknown_extra).decode("ascii").rstrip("=")
        decoded = decode_sdk_start_game_params(raw_b64)

        self.assertEqual(decoded.sid, "sid-998877")
        self.assertEqual(decoded.ca_id, "ca-01")
        self.assertEqual(decoded.pod_id, "pod-sh-42")
        self.assertEqual(decoded.game_token, "gtoken-xyz")
        self.assertEqual(decoded.resolution, "1920x1080")
        self.assertEqual(decoded.target_fps, 60)
        self.assertEqual(decoded.cmd_line, "lang=zh-CN w=1920 h=1080")
        self.assertEqual(decoded.game_svr_addr, "203.0.113.10")
        self.assertEqual(decoded.rtc_udp_port, 24680)
        self.assertEqual(decoded.additional_game_svr_addrs, ["203.0.113.11"])
        self.assertEqual(decoded.game_server_wss_url, "wss://rtc.mihoyo.example/ws")
        self.assertEqual(decoded.big_isp, 2)
        self.assertEqual(decoded.game_control_channel_url, "wss://ctrl.mihoyo.example/ctrl")
        self.assertTrue(decoded.is_ipv6)
        self.assertEqual(decoded.game_svr_addr_ipv6, "2001:db8::1")
        self.assertEqual(decoded.rtc_udp_port_ipv6, 24681)

        sidecar_dict = decoded.to_sidecar_mihoyo_payload(
            combo_login_result={"open_id": "100200300", "combo_token": "tok"},
            auto_accept_agreement=True,
        )
        self.assertEqual(sidecar_dict["ws_url"], "wss://rtc.mihoyo.example/ws")
        self.assertEqual(sidecar_dict["game_token"], "gtoken-xyz")
        self.assertEqual(sidecar_dict["sid"], "sid-998877")
        self.assertEqual(sidecar_dict["pod_id"], "pod-sh-42")
        self.assertEqual(sidecar_dict["game_svr_addr"], "203.0.113.10")
        self.assertEqual(sidecar_dict["rtc_udp_port"], 24680)
        self.assertEqual(sidecar_dict["control_channel_url"], "wss://ctrl.mihoyo.example/ctrl")
        self.assertEqual(sidecar_dict["combo_login_result"], {"open_id": "100200300", "combo_token": "tok"})
        self.assertTrue(sidecar_dict["auto_accept_agreement"])


class TestMihoyoControlPlaneClient(unittest.TestCase):
    def _sample_sdk_param_b64(self) -> str:
        wire = encode_sdk_start_game_params(
            SdkStartGameParams(
                sid="sid-sr-1",
                pod_id="pod-sr-1",
                game_token="tok-game-1",
                game_svr_addr="198.51.100.20",
                rtc_udp_port=15555,
                game_server_wss_url="wss://sr-rtc.example/ws",
                game_control_channel_url="wss://sr-ctrl.example/ws",
            )
        )
        return base64.b64encode(wire).decode("ascii")

    def test_wallet_parsing_pass_free_paid_and_exhausted(self):
        q_pass = parse_wallet_response_to_cloud_quota(
            {
                "coin": {"coin_num": 0, "exchange": 10},
                "free_time": {"free_time": 0},
                "play_card": {"remaining_sec": 86400 * 12},
            }
        )
        self.assertTrue(q_pass["checked"])
        self.assertTrue(q_pass["has_pass"])
        self.assertEqual(q_pass["pass_days_left"], 12)
        self.assertTrue(q_pass["can_play"])
        self.assertFalse(q_pass["exhausted"])

        q_zero = parse_wallet_response_to_cloud_quota(
            {
                "coin": {"coin_num": 0, "exchange": 10},
                "free_time": {"free_time": 0},
                "play_card": {"remaining_sec": 0},
            }
        )
        self.assertTrue(q_zero["checked"])
        self.assertFalse(q_zero["has_pass"])
        self.assertEqual(q_zero["remaining_minutes"], 0)
        self.assertFalse(q_zero["can_play"])
        self.assertTrue(q_zero["exhausted"])

        q_mix = parse_wallet_response_to_cloud_quota(
            {
                "coin": {"coin_num": 300, "exchange": 10},
                "free_time": {"free_time": 15},
                "play_card": {"remaining_sec": 0},
            }
        )
        self.assertEqual(q_mix["free_minutes"], 15)
        self.assertEqual(q_mix["paid_minutes"], 30)
        self.assertEqual(q_mix["remaining_minutes"], 45)
        self.assertTrue(q_mix["can_play"])
        self.assertFalse(q_mix["exhausted"])

    def test_dispatch_queued_then_success_and_ack(self):
        calls: list[tuple[str, str, dict, dict | None]] = []
        poll_count = {"n": 0}
        sdk_b64 = self._sample_sdk_param_b64()

        def fake_req(method: str, url: str, headers: dict, body: dict | None, timeout: float) -> dict:
            calls.append((method, url, headers, body))
            if url.endswith("/gamer/api/login"):
                return {"retcode": 0, "data": {"ok": True}}
            if url.endswith("/wallet/wallet/get"):
                return {
                    "retcode": 0,
                    "data": {
                        "coin": {"coin_num": 120, "exchange": 10},
                        "free_time": {"free_time": 20},
                        "play_card": {"remaining_sec": 0},
                    },
                }
            if url.endswith("/dispatcher/api/statusCheck"):
                return {"retcode": 0, "data": {"status": "OK"}}
            if url.endswith("/dispatcher/api/getNodesInfo"):
                return {
                    "retcode": 0,
                    "data": {
                        "nodes": [
                            {"node_id": "node-b", "recommend": False, "rtt": 40, "region_ids": [2]},
                            {"node_id": "node-a", "recommend": True, "rtt": 18, "region_ids": [1]},
                        ]
                    },
                }
            if url.endswith("/dispatcher/api/preDispatchVerify"):
                assert body is not None and body["node_id"] == "node-a" and body["sign"]
                return {"retcode": 0, "data": {"maintenance_info": None}}
            if url.endswith("/dispatcher/api/paasDispatch"):
                assert body is not None
                assert body["resolution"] == "1920x1080"
                assert body["codec_type"] == 1
                assert "lang=zh-CN" in body["cmd_line"]
                assert body["sign"]
                return {
                    "retcode": 0,
                    "data": {
                        "result_code": "QUEUED",
                        "ticket": "tkt-77",
                        "queue_info": {"query_interval": 0.05},
                    },
                }
            if url.endswith("/dispatcher/api/getDispatchTicketInfo"):
                poll_count["n"] += 1
                if poll_count["n"] == 1:
                    return {"retcode": 0, "data": {"ticket_status": "QUEUEING", "queue_info": {"query_interval": 0.05}}}
                return {
                    "retcode": 0,
                    "data": {
                        "ticket_status": "SUCCESS",
                        "finish_result": {"sdk_param": sdk_b64},
                    },
                }
            if url.endswith("/dispatcher/api/ackDispatchTicket"):
                assert body is not None and body["ticket"] == "tkt-77"
                return {"retcode": 0, "data": {}}
            raise AssertionError(f"Unexpected URL: {url}")

        client = MihoyoStarRailCloudHttpClient(
            combo_token="ct-999",
            open_id="oi-123",
            device_id="dev-abc",
            http_requester=fake_req,
        )
        observed_quota: list[dict] = []
        sdk_params, quota = client.dispatch_and_wait(
            resolution="1920x1080",
            codec_type=1,
            lang="zh-CN",
            poll_interval=0.05,
            on_quota=observed_quota.append,
        )

        self.assertEqual(sdk_params.sid, "sid-sr-1")
        self.assertEqual(sdk_params.pod_id, "pod-sr-1")
        self.assertEqual(sdk_params.game_token, "tok-game-1")
        self.assertEqual(sdk_params.rtc_udp_port, 15555)
        self.assertEqual(sdk_params.game_server_wss_url, "wss://sr-rtc.example/ws")
        self.assertEqual(quota["remaining_minutes"], 32)
        self.assertEqual(len(observed_quota), 1)
        # Verify signed x-rpc-combo_token header was attached to control-plane calls
        self.assertIn("x-rpc-combo_token", calls[0][2])
        self.assertIn(";bi=hkrpg_cn", calls[0][2]["x-rpc-combo_token"])
        self.assertEqual(poll_count["n"], 2)

    def test_dispatch_aborts_early_on_exhausted_wallet(self):
        endpoints: list[str] = []

        def fake_req(method: str, url: str, headers: dict, body: dict | None, timeout: float) -> dict:
            endpoints.append(url)
            if url.endswith("/gamer/api/login"):
                return {"retcode": 0, "data": {}}
            if url.endswith("/wallet/wallet/get"):
                return {
                    "retcode": 0,
                    "data": {
                        "coin": {"coin_num": 0, "exchange": 10},
                        "free_time": {"free_time": 0},
                        "play_card": {"remaining_sec": 0},
                    },
                }
            raise AssertionError(f"Should have aborted before calling {url}")

        client = MihoyoStarRailCloudHttpClient(
            combo_token="ct-0",
            open_id="oi-0",
            device_id="dev-0",
            http_requester=fake_req,
        )
        with self.assertRaises(CloudGameZeroDurationError):
            client.dispatch_and_wait()
        self.assertEqual(len(endpoints), 2)

    def test_dispatch_queue_timeout_calls_leave_queue(self):
        left_tickets: list[str] = []

        def fake_req(method: str, url: str, headers: dict, body: dict | None, timeout: float) -> dict:
            if url.endswith("/gamer/api/login"):
                return {"retcode": 0, "data": {}}
            if url.endswith("/wallet/wallet/get"):
                return {
                    "retcode": 0,
                    "data": {"coin": {"coin_num": 0}, "free_time": {"free_time": 10}, "play_card": {"remaining_sec": 0}},
                }
            if url.endswith("/dispatcher/api/statusCheck"):
                return {"retcode": 0, "data": {}}
            if url.endswith("/dispatcher/api/getNodesInfo"):
                return {"retcode": 0, "data": {"nodes": [{"node_id": "n1", "recommend": True}]}}
            if url.endswith("/dispatcher/api/preDispatchVerify"):
                return {"retcode": 0, "data": {}}
            if url.endswith("/dispatcher/api/paasDispatch"):
                return {"retcode": 0, "data": {"result_code": "QUEUED", "ticket": "tkt-timeout"}}
            if url.endswith("/dispatcher/api/getDispatchTicketInfo"):
                return {"retcode": 0, "data": {"ticket_status": "QUEUEING"}}
            if url.endswith("/dispatcher/api/leaveDispatchQueue"):
                left_tickets.append(str((body or {}).get("ticket")))
                return {"retcode": 0, "data": {}}
            raise AssertionError(url)

        client = MihoyoStarRailCloudHttpClient(
            combo_token="ct-1",
            open_id="oi-1",
            http_requester=fake_req,
        )
        with self.assertRaises(CloudGameQueueTimeoutError):
            client.dispatch_and_wait(max_queue_seconds=0.1, poll_interval=0.05)
        self.assertEqual(left_tickets, ["tkt-timeout"])

    def test_qr_login_helpers_and_session_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            def fake_req(method: str, url: str, headers: dict, body: dict | None, timeout: float) -> dict:
                if url.endswith("/combo/panda/qrcode/fetch"):
                    return {"retcode": 0, "data": {"url": "https://user.mihoyo.com/qr_code_in_game.html?ticket=qr-555"}}
                if url.endswith("/combo/panda/qrcode/query"):
                    return {
                        "retcode": 0,
                        "data": {
                            "stat": "Confirmed",
                            "payload": {"raw": json.dumps({"uid": "9001", "token": "gt-888"})},
                        },
                    }
                if url.endswith("/combo/granter/login/v2/login"):
                    assert body and body["sign"]
                    return {"retcode": 0, "data": {"open_id": "9001", "combo_token": "combo-fresh"}}
                raise AssertionError(url)

            client = MihoyoStarRailCloudHttpClient(
                profile_root=tmp,
                account_tag="alt-qr",
                http_requester=fake_req,
            )
            fetched = client.qr_login_fetch()
            self.assertEqual(fetched["ticket"], "qr-555")
            queried = client.qr_login_query("qr-555")
            self.assertEqual(queried["stat"], "Confirmed")
            self.assertEqual(queried["payload"]["uid"], "9001")
            res = client.qr_login_exchange(uid="9001", token="gt-888")
            self.assertEqual(res["combo_token"], "combo-fresh")

            reloaded = load_native_session(profile_root=tmp, account_tag="alt-qr")
            self.assertEqual(reloaded["combo_token"], "combo-fresh")
            self.assertEqual(reloaded["open_id"], "9001")

    def test_load_session_falls_back_to_chromium_leveldb(self):
        with tempfile.TemporaryDirectory() as tmp:
            ldb_dir = Path(tmp) / "acc1" / "Default" / "Local Storage" / "leveldb"
            ldb_dir.mkdir(parents=True, exist_ok=True)
            blob = (
                b"\x00\x01combo_login_result"
                + json.dumps({"open_id": "5566", "combo_token": "ldb_tok_77", "app_id": "11", "channel_id": "1"}).encode(
                    "utf-8"
                )
                + b"\x00\xff"
            )
            (ldb_dir / "000005.ldb").write_bytes(blob)
            sess = load_native_session(profile_root=tmp, account_tag="acc1")
            self.assertEqual(sess["open_id"], "5566")
            self.assertEqual(sess["combo_token"], "ldb_tok_77")

    def test_api_nonzero_retcode_raises_error(self):
        def fake_req(method: str, url: str, headers: dict, body: dict | None, timeout: float) -> dict:
            return {"retcode": -100, "message": "token expired"}

        client = MihoyoStarRailCloudHttpClient(combo_token="x", open_id="y", http_requester=fake_req)
        with self.assertRaises(MihoyoCloudApiError) as ctx:
            client.login()
        self.assertEqual(ctx.exception.retcode, -100)


class TestNativeStreamClientAndInput(unittest.TestCase):
    def test_cgmf_binary_frame_pack_and_parse(self):
        bgr = bytes([1, 2, 3, 4, 5, 6])  # 2x1 BGR24
        pkt = build_cgmf_frame(2, 1, 42, bgr, CGMF_FORMAT_BGR24)
        w, h, seq, fmt, payload = parse_cgmf_frame(pkt)
        self.assertEqual((w, h, seq, fmt), (2, 1, 42, CGMF_FORMAT_BGR24))
        self.assertEqual(payload, bgr)

        with self.assertRaises(ValueError):
            parse_cgmf_frame(b"BAD!" + pkt[4:])
        with self.assertRaises(ValueError):
            parse_cgmf_frame(pkt[:-2])

    def test_stream_client_ws_video_cgmf_pull(self):
        bgr = bytes([11, 22, 33]) * (4 * 2)
        pkt = build_cgmf_frame(4, 2, 99, bgr, CGMF_FORMAT_BGR24)

        fake_ws = mock.MagicMock()
        fake_ws.connected = True
        fake_ws.recv.return_value = pkt
        fake_ws_mod = mock.MagicMock()
        fake_ws_mod.create_connection.return_value = fake_ws

        client = NativeStreamClient("http://127.0.0.1:9225", token="ws-tok", width=4, height=2, use_ws_video=True)
        client.session_id = "sess-ws"
        client.state = "streaming"
        with mock.patch.dict(sys.modules, {"websocket": fake_ws_mod}):
            arr = client.capture_frame(wait_seq=5, timeout_ms=1000)

        self.assertIsInstance(arr, np.ndarray)
        self.assertEqual(arr.shape, (2, 4, 3))
        self.assertEqual(tuple(arr[0, 0].tolist()), (11, 22, 33))
        called_url = fake_ws_mod.create_connection.call_args.args[0]
        self.assertIn("ws://127.0.0.1:9225/api/sessions/sess-ws/video?token=ws-tok", called_url)
        fake_ws.send.assert_called_once_with(json.dumps({"op": "req", "min_seq": 5}))

    def test_stream_client_and_native_input_against_mock_sidecar(self):
        state = _MockSidecarState(token="bearer-123", width=8, height=4)
        srv, base_url = _start_mock_sidecar(state)
        try:
            health = probe_sidecar_health(base_url, token="bearer-123")
            self.assertIsNotNone(health)
            self.assertIn("mihoyo", health["protocols"])

            # Wrong token fails authenticated session creation
            bad_client = NativeStreamClient(base_url, token="wrong-token")
            with self.assertRaises(Exception):
                bad_client.start_mihoyo_session(SdkStartGameParams(sid="s1"))

            client = NativeStreamClient(base_url, token="bearer-123", width=8, height=4)
            params = SdkStartGameParams(
                sid="sid-1",
                pod_id="pod-1",
                game_token="gt-1",
                game_svr_addr="198.51.100.1",
                rtc_udp_port=12345,
                game_server_wss_url="wss://example/ws",
                game_control_channel_url="wss://example/ctrl",
            )
            created = client.start_mihoyo_session(
                params,
                account_tag="main-acc",
                combo_login_result={"open_id": "42"},
            )
            self.assertEqual(created["session_id"], "sess-1")
            self.assertEqual(state.create_payloads[0]["game_id"], "m7a")
            self.assertEqual(state.create_payloads[0]["protocol"], "mihoyo")
            self.assertEqual(state.create_payloads[0]["mihoyo"]["rtc_udp_port"], 12345)

            st = client.wait_streaming(timeout=2.0, poll_interval=0.05)
            self.assertEqual(st["state"], "streaming")

            # Capture BGR24 ndarray
            arr = client.capture_frame()
            self.assertIsInstance(arr, np.ndarray)
            self.assertEqual(arr.shape, (4, 8, 3))
            self.assertEqual(tuple(arr[0, 0].tolist()), (10, 20, 30))

            # Capture PNG screenshot (RGB order: 30, 20, 10)
            png_bytes = client.take_screenshot()
            self.assertIsNotNone(png_bytes)
            with Image.open(io.BytesIO(png_bytes)) as im:
                self.assertEqual(im.size, (8, 4))
                self.assertEqual(im.getpixel((0, 0)), (30, 20, 10))

            # Capture JPEG preview
            jpg_bytes = client.capture_jpeg(quality=75, width=8)
            self.assertIsNotNone(jpg_bytes)
            self.assertTrue(jpg_bytes.startswith(b"\xff\xd8"))

            # NativeCloudInput exercises full InputBase interface
            inp = NativeCloudInput(client)
            self.assertIsInstance(inp, InputBase)
            self.assertTrue(inp.mouse_move(100, 200))
            inp.mouse_click(120, 240)
            self.assertTrue(inp.mouse_down(50, 60))
            self.assertTrue(inp.mouse_up())
            self.assertTrue(inp.mouse_move_relative(25.5, -10.0))
            with self.assertRaises(ValueError):
                inp.mouse_move_relative(float("nan"), 0)
            self.assertTrue(inp.mouse_scroll(3, direction=-1))
            self.assertTrue(inp.press_key("escape", wait_time=0.05))
            inp.press_key_down("w")
            inp.press_key_up("w")
            inp.secretly_press_key("return", wait_time=0.02)
            self.assertTrue(inp.press_mouse(wait_time=0.03))
            self.assertTrue(inp.mouse_drag(10, 10, 30, 20, duration=0.02))
            self.assertTrue(inp.secretly_write("Ab1", interval=0.0))
            self.assertFalse(inp.secretly_write("?", interval=0.0))

            # Deadline enforcement returns False without sending
            before_count = len(state.inputs)
            with limit_input_deadline(0.0):
                self.assertFalse(inp.press_key("w"))
            self.assertEqual(len(state.inputs), before_count)

            ops = [ev["op"] for ev in state.inputs]
            self.assertIn("mouse_move", ops)
            self.assertIn("mouse_click", ops)
            self.assertIn("mouse_down", ops)
            self.assertIn("mouse_up", ops)
            self.assertIn("mouse_move_rel", ops)
            self.assertIn("mouse_wheel", ops)
            self.assertIn("key_press", ops)
            self.assertIn("key_down", ops)
            self.assertIn("key_up", ops)
            # Verify alias normalization ("escape" -> "esc", "return" -> "enter")
            key_presses = [ev["key"] for ev in state.inputs if ev["op"] == "key_press"]
            self.assertIn("esc", key_presses)
            self.assertIn("enter", key_presses)

            # Close calls DELETE /api/sessions/{id}
            self.assertTrue(client.close())
            self.assertEqual(state.deleted_sessions, ["sess-1"])
            self.assertFalse(client.is_connected())
        finally:
            srv.shutdown()
            srv.server_close()


class TestHooksSettingsAndRuntimeNativeMode(unittest.TestCase):
    def tearDown(self):
        uninstall_cloud_hooks()

    def test_settings_and_runtime_transport_mode_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "headless_server.json"
            with mock.patch.dict(
                os.environ,
                {
                    "M7A_TRANSPORT_MODE": "native",
                    "CGM_NATIVE_SIDECAR_URL": "http://127.0.0.1:9225",
                    "CGM_NATIVE_SIDECAR_TOKEN": "top-secret-sidecar",
                },
                clear=False,
            ):
                store = PluginSettingsStore(cfg_path)
                data = store.get()
                self.assertEqual(data["cloud"]["transport_mode"], "native")
                self.assertEqual(data["cloud"]["native_sidecar_url"], "http://127.0.0.1:9225")
                self.assertEqual(data["cloud"]["native_sidecar_token"], "top-secret-sidecar")

                pub = store.public_dict()
                self.assertEqual(pub["cloud"]["native_sidecar_token"], "***")

                # Update must not write env-controlled native secret/url/mode to disk
                store.update({"cloud": {"account_tag": "u1", "native_sidecar_token": "***"}})
                on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(on_disk["cloud"]["transport_mode"], "browser")
                self.assertEqual(on_disk["cloud"]["native_sidecar_url"], "")
                self.assertEqual(on_disk["cloud"]["native_sidecar_token"], "")

                rt = HeadlessRuntime(
                    repo_root=REPO_ROOT,
                    data_dir=Path(tmp) / "userdata",
                    configs_dir=Path(tmp) / "configs",
                    logs_dir=Path(tmp) / "logs",
                    settings_path=cfg_path,
                )
                env = rt._build_worker_env(account_tag="u1", control_file=Path(tmp) / "ctl.json")
                self.assertEqual(env["M7A_TRANSPORT_MODE"], "native")
                self.assertEqual(env["CGM_TRANSPORT_MODE"], "native")
                self.assertEqual(env["CGM_NATIVE_SIDECAR_URL"], "http://127.0.0.1:9225")
                self.assertEqual(env["CGM_NATIVE_SIDECAR_TOKEN"], "top-secret-sidecar")
                self.assertEqual(rt.get_system_info()["transport_mode"], "native")

        # Default mode without env is strictly "browser"
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("M7A_TRANSPORT_MODE", None)
            os.environ.pop("CGM_TRANSPORT_MODE", None)
            self.assertEqual(resolve_transport_mode(), "browser")

    def test_hooks_default_browser_mode_untouched(self):
        from module.game.cloud import CloudGameController

        with mock.patch.dict(os.environ, {"M7A_TRANSPORT_MODE": "", "CGM_TRANSPORT_MODE": ""}, clear=False):
            cfg_res = install_cloud_hooks(cdp_url="http://127.0.0.1:9222")
            self.assertEqual(cfg_res["transport_mode"], "browser")
            self.assertEqual(cfg_res["effective_transport_mode"], "browser")
            self.assertFalse(cfg_res["native_active"])

            ctrl = CloudGameController.__new__(CloudGameController)
            ctrl.driver = None
            ctrl._webkit_session = None
            ctrl.cfg = mock.MagicMock(browser_type="chromium")
            ctrl.logger = logging.getLogger("test")
            handler = ctrl.get_input_handler()
            self.assertNotIsInstance(handler, NativeCloudInput)

    def test_hooks_native_mode_falls_back_when_sidecar_unreachable(self):
        with self.assertLogs("headless_server.hooks", level="WARNING") as cm:
            cfg_res = install_cloud_hooks(
                transport_mode="native",
                native_sidecar_url="http://127.0.0.1:1",
                native_sidecar_token="tok",
            )
        self.assertEqual(cfg_res["transport_mode"], "native")
        self.assertEqual(cfg_res["effective_transport_mode"], "browser")
        self.assertFalse(cfg_res["native_active"])
        self.assertTrue(any("falling back to browser mode" in msg for msg in cm.output))

    def test_hooks_native_mode_falls_back_when_credentials_missing(self):
        from module.game.cloud import CloudGameController

        state = _MockSidecarState(token="t-cred")
        srv, sidecar_url = _start_mock_sidecar(state)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                install_cloud_hooks(
                    profile_root=tmp,
                    account_tag="empty-acc",
                    transport_mode="native",
                    native_sidecar_url=sidecar_url,
                    native_sidecar_token="t-cred",
                )
                ctrl = CloudGameController.__new__(CloudGameController)
                ctrl.driver = None
                ctrl._webkit_session = None
                ctrl._exit_cleanup_registered = True
                ctrl.cfg = mock.MagicMock(browser_type="chromium")
                ctrl.logger = logging.getLogger("test.nocreds")
                with mock.patch.object(
                    CloudGameController, "_connect_or_create_browser", return_value=False
                ) as conn_mock, mock.patch.object(
                    CloudGameController, "_confirm_viewport_resolution"
                ):
                    with self.assertLogs("headless_server.hooks", level="WARNING") as cm:
                        ctrl.start_game_process(headless=True)
                self.assertFalse(getattr(ctrl, "_native_mode_active", False))
                self.assertTrue(conn_mock.called)
                self.assertTrue(any("falling back to browser mode" in m for m in cm.output))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_hooks_native_mode_full_lifecycle_browserless(self):
        from module.game.cloud import CloudGameController

        state = _MockSidecarState(token="sidecar-tok", width=16, height=9)
        srv, sidecar_url = _start_mock_sidecar(state)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                save_native_session(
                    {
                        "combo_token": "ct-live",
                        "open_id": "oi-live",
                        "device_id": "dev-live",
                        "combo_login_result": {"open_id": "oi-live", "combo_token": "ct-live"},
                    },
                    profile_root=tmp,
                    account_tag="acc-native",
                )
                quota_file = Path(tmp) / "quota.json"
                cfg_res = install_cloud_hooks(
                    profile_root=tmp,
                    account_tag="acc-native",
                    quota_file=str(quota_file),
                    transport_mode="native",
                    native_sidecar_url=sidecar_url,
                    native_sidecar_token="sidecar-tok",
                )
                self.assertTrue(cfg_res["native_active"])
                self.assertEqual(cfg_res["effective_transport_mode"], "native")

                ctrl = CloudGameController.__new__(CloudGameController)
                ctrl.driver = None
                ctrl._webkit_session = None
                ctrl._exit_cleanup_registered = True
                ctrl.cfg = mock.MagicMock(
                    browser_type="chromium",
                    cloud_game_use_paid_time=False,
                    cloud_game_max_queue_time=5,
                )
                ctrl.logger = logging.getLogger("test.native_hooks")

                # start_game_process must succeed WITHOUT launching Chromium/Selenium
                self.assertTrue(ctrl.start_game_process(headless=True))
                self.assertIsNone(ctrl.driver)
                self.assertTrue(ctrl._native_mode_active)

                # Mock HTTP dispatch on ctrl._native_http_client
                sdk_b64 = base64.b64encode(
                    encode_sdk_start_game_params(
                        SdkStartGameParams(
                            sid="sid-hook",
                            pod_id="pod-hook",
                            game_token="gt-hook",
                            game_svr_addr="198.51.100.99",
                            rtc_udp_port=19999,
                            game_server_wss_url="wss://hook/ws",
                        )
                    )
                ).decode("ascii")

                def fake_mihoyo(method: str, url: str, headers: dict, body: dict | None, timeout: float) -> dict:
                    if url.endswith("/gamer/api/login"):
                        return {"retcode": 0, "data": {}}
                    if url.endswith("/wallet/wallet/get"):
                        return {
                            "retcode": 0,
                            "data": {
                                "coin": {"coin_num": 50, "exchange": 10},
                                "free_time": {"free_time": 15},
                                "play_card": {"remaining_sec": 0},
                            },
                        }
                    if url.endswith("/dispatcher/api/statusCheck"):
                        return {"retcode": 0, "data": {}}
                    if url.endswith("/dispatcher/api/getNodesInfo"):
                        return {"retcode": 0, "data": {"nodes": [{"node_id": "n1", "recommend": True}]}}
                    if url.endswith("/dispatcher/api/preDispatchVerify"):
                        return {"retcode": 0, "data": {}}
                    if url.endswith("/dispatcher/api/paasDispatch"):
                        return {
                            "retcode": 0,
                            "data": {"result_code": "FINISHED", "finish_result": {"sdk_param": sdk_b64}},
                        }
                    raise AssertionError(url)

                ctrl._native_http_client._http_requester = fake_mihoyo

                self.assertTrue(ctrl.enter_cloud_game())
                self.assertTrue(ctrl.is_session_active())
                self.assertTrue(ctrl.is_in_game())
                self.assertEqual(ctrl.enter_cloud_game(), "game_running")

                # Quota file persisted
                persisted_q = read_quota_file(quota_file)
                self.assertIsNotNone(persisted_q)
                self.assertEqual(persisted_q["remaining_minutes"], 20)

                # capture_frame returns upstream FrameCapture (PIL.Image, pos, scale)
                frame_res = ctrl.capture_frame(crop=(0, 0, 1, 1))
                self.assertIsNot(frame_res, False)
                img, pos, scale = frame_res
                self.assertIsInstance(img, Image.Image)
                self.assertEqual(img.size, (1920, 1080))
                self.assertEqual(pos, (0, 0, 1920, 1080))
                self.assertEqual(scale, 1)

                # take_screenshot returns PNG bytes
                shot = ctrl.take_screenshot()
                self.assertIsInstance(shot, bytes)
                self.assertTrue(shot.startswith(b"\x89PNG"))

                # get_input_handler returns NativeCloudInput wired to mock sidecar
                handler = ctrl.get_input_handler()
                self.assertIsInstance(handler, NativeCloudInput)
                handler.mouse_click(640, 360)
                self.assertTrue(any(ev["op"] == "mouse_click" and ev["x"] == 640 for ev in state.inputs))

                # Disconnected state raises CloudGameDisconnectedError
                state.sessions["sess-1"]["state"] = "ended"
                state.status_sequence = ["ended"]
                state.sessions["sess-1"]["status_idx"] = 0
                with self.assertRaises(CloudGameDisconnectedError):
                    ctrl.is_in_game()

                # stop_game closes native session via DELETE
                self.assertTrue(ctrl.stop_game())
                self.assertEqual(state.deleted_sessions, ["sess-1"])
                self.assertFalse(ctrl._native_mode_active)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_hooks_native_mode_zero_playtime_triggers_flag_and_quota_file(self):
        from module.game.cloud import CloudGameController

        state = _MockSidecarState(token="t1")
        srv, sidecar_url = _start_mock_sidecar(state)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                save_native_session(
                    {"combo_token": "ct", "open_id": "oi"},
                    profile_root=tmp,
                    account_tag="zero-acc",
                )
                quota_file = Path(tmp) / "quota.json"
                install_cloud_hooks(
                    profile_root=tmp,
                    account_tag="zero-acc",
                    quota_file=str(quota_file),
                    transport_mode="native",
                    native_sidecar_url=sidecar_url,
                    native_sidecar_token="t1",
                )
                ctrl = CloudGameController.__new__(CloudGameController)
                ctrl.driver = None
                ctrl._webkit_session = None
                ctrl._exit_cleanup_registered = True
                ctrl.cfg = mock.MagicMock(browser_type="chromium", cloud_game_use_paid_time=False, cloud_game_max_queue_time=5)
                ctrl.logger = logging.getLogger("test.zero")
                self.assertTrue(ctrl.start_game_process(headless=True))

                def fake_zero(method, url, headers, body, timeout):
                    if url.endswith("/gamer/api/login"):
                        return {"retcode": 0, "data": {}}
                    if url.endswith("/wallet/wallet/get"):
                        return {
                            "retcode": 0,
                            "data": {"coin": {"coin_num": 0}, "free_time": {"free_time": 0}, "play_card": {"remaining_sec": 0}},
                        }
                    raise AssertionError(url)

                ctrl._native_http_client._http_requester = fake_zero
                with self.assertRaises(CloudGameZeroDurationError):
                    ctrl.enter_cloud_game()
                self.assertTrue(is_zero_duration_triggered())
                q = read_quota_file(quota_file)
                self.assertIsNotNone(q)
                self.assertTrue(q["exhausted"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
