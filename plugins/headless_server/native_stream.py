"""Native Protocol Mode (browserless) client for Cloud Honkai: Star Rail (m7a).

Implements:
1. ``MihoyoStarRailCloudHttpClient``: Pure-HTTP miHoYo Cloud Star Rail control plane
   (``https://cg-hkrpg-api.mihoyo.com/hkrpg_cn/cg``) with ``x-rpc-combo_token``
   HMAC-SHA256 signing, wallet/quota inspection, node discovery, dispatch/queue polling,
   ``SdkStartGameParams`` Protobuf wire decoding, and optional pure-HTTP QR login helpers.
2. ``NativeStreamClient``: HTTP + optional ``CGMF`` WebSocket client for CloudGameManager's
   ``cgm-webrtc`` Go sidecar (BGR24 frame capture, PIL/PNG/JPEG screenshots, input dispatch,
   session lifecycle).
3. ``NativeCloudInput(InputBase)``: Full drop-in replacement for ``CdpInput(InputBase)``
   translating mouse/keyboard/relative-camera/drag/scroll/typing operations directly to
   ``POST /api/sessions/{id}/input``.
"""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import hmac
import http.cookies
import io
import json
import logging
import math
import os
import re
import secrets
import shutil
import socket
import sqlite3
import struct
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from module.automation.input_base import (
    InputBase,
    begin_input_dispatch,
    input_deadline_reached,
)
from module.game.cloud_errors import (
    CloudGameDisconnectedError,
    CloudGameQueueTimeoutError,
    CloudGameZeroDurationError,
)
from plugins.headless_server.cloud_bridge import (
    NO_PLAYTIME_ERROR_MESSAGE,
    format_remaining_minutes,
    make_empty_cloud_quota,
)
from plugins.headless_server.settings import sanitize_account_tag
from utils.pause import pause_ctl

logger = logging.getLogger("headless_server.native_stream")

# ── miHoYo Cloud Star Rail Constants ────────────────────────────────────────

DEFAULT_SR_API_BASE = "https://cg-hkrpg-api.mihoyo.com/hkrpg_cn/cg"
DEFAULT_SR_SDK_BASE = "https://hkrpg-sdk.mihoyo.com/hkrpg_cn"
DEFAULT_SR_PASSPORT_API_BASE = "https://passport-api.mihoyo.com"
DEFAULT_SR_PASSPORT_APP_ID = "c90mr1bwo2rk"
DEFAULT_SR_DISPATCHER_APP_KEY = "1fbf60a3582bf2ed05810954ee2349b9"
DEFAULT_SR_COMBO_APP_KEY = "4650f3a396d34d576c3d65df26415394"
# Backward-compatible alias for dispatcher appEnv.appKey
DEFAULT_SR_APP_KEY = DEFAULT_SR_DISPATCHER_APP_KEY
DEFAULT_SR_GAME_BIZ = "hkrpg_cn"
DEFAULT_SR_OP_BIZ = "clgm_hkrpg-cn"
DEFAULT_SR_APP_ID = "8"
DEFAULT_SR_CHANNEL_ID = "1"
DEFAULT_SR_CLIENT_TYPE = "16"
DEFAULT_SR_PASSPORT_CLIENT_TYPE = "22"
DEFAULT_SR_PASSPORT_SDK_VERSION = "2.60.0"
DEFAULT_SR_COMBO_MDK_VERSION = "2.54.0"
DEFAULT_SR_APP_VERSION = "4.7.0"
DEFAULT_SR_SYS_VERSION = "Windows 10"
DEFAULT_SR_CPS = "pc_mihoyo"
DEFAULT_SR_VENDOR_ID = "2"
DEFAULT_SR_CG_SDK_VERSION = "6.2.0.25"
DEFAULT_SR_TERMINAL_TYPE = 5  # proto.enumerate.ClientTerminalType.CTT_WEB_PC
DEFAULT_SR_BIT_RATE = 5120000
DEFAULT_SR_BITRATE_MULTIPLIER = 1.875
DEFAULT_SR_NET_STATE = 4
DEFAULT_SR_SPEED_CLIENT_TYPE = 7
DEFAULT_SR_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def resolve_native_bit_rate(explicit: int | None = None) -> int:
    """Resolve configurable miHoYo native video bit_rate (defaults to DEFAULT_SR_BIT_RATE)."""
    for raw in (explicit, os.environ.get("M7A_NATIVE_BIT_RATE"), os.environ.get("CGM_NATIVE_BIT_RATE")):
        if raw is not None and str(raw).strip():
            try:
                val = int(str(raw).strip())
                return max(2_000_000, min(val, 20_000_000))
            except ValueError:
                continue
    return DEFAULT_SR_BIT_RATE


def resolve_native_bitrate_multiplier(explicit: float | None = None) -> float:
    """Resolve configurable miHoYo Cmd=20039 bitrate multiplier (default 1.875)."""
    for raw in (
        explicit,
        os.environ.get("M7A_NATIVE_BITRATE_MULTIPLIER"),
        os.environ.get("CGM_NATIVE_BITRATE_MULTIPLIER"),
    ):
        if raw is not None and str(raw).strip():
            try:
                val = float(str(raw).strip())
                return max(0.5, min(val, 4.0))
            except ValueError:
                continue
    return DEFAULT_SR_BITRATE_MULTIPLIER

# cgm-webrtc binary frame magic: "CGMF" (0x43 0x47 0x4D 0x46)
CGMF_MAGIC_BE = b"CGMF"
CGMF_MAGIC_LE = b"FMGC"
CGMF_HEADER_SIZE = 20
CGMF_FORMAT_BGR24 = 1

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class NativeStreamError(RuntimeError):
    """Base error raised by native transport / cgm-webrtc sidecar operations."""


class MihoyoCloudApiError(NativeStreamError):
    """Raised when a miHoYo Cloud HTTP API returns a non-zero retcode."""

    def __init__(self, retcode: int, message: str = "", endpoint: str = "", response: dict[str, Any] | None = None):
        self.retcode = int(retcode)
        self.api_message = str(message or "")
        self.endpoint = str(endpoint or "")
        self.response = response if isinstance(response, dict) else {}
        detail = f"miHoYo Cloud API {self.endpoint} failed (retcode={self.retcode}): {self.api_message}"
        super().__init__(detail.strip())


class MihoyoCredentialsMissingError(NativeStreamError):
    """Raised when persisted combo_token/open_id credentials are not available for native mode."""


# ── Transport & Sidecar Discovery Helpers ───────────────────────────────────


def resolve_transport_mode(explicit: str | None = None) -> str:
    """Resolve effective transport mode ('browser' default, 'native' opt-in)."""
    candidates = (
        explicit,
        os.environ.get("M7A_TRANSPORT_MODE"),
        os.environ.get("CGM_TRANSPORT_MODE"),
    )
    for raw in candidates:
        if raw is not None and str(raw).strip():
            return "native" if str(raw).strip().lower() == "native" else "browser"
    return "browser"


def resolve_sidecar_config(
    sidecar_url: str | None = None,
    sidecar_token: str | None = None,
) -> tuple[str, str]:
    """Resolve cgm-webrtc sidecar base URL and bearer token from explicit args or env."""
    if sidecar_url is not None:
        eff_url = str(sidecar_url).strip()
    elif "M7A_NATIVE_SIDECAR_URL" in os.environ:
        eff_url = os.environ["M7A_NATIVE_SIDECAR_URL"].strip()
    elif "CGM_NATIVE_SIDECAR_URL" in os.environ:
        eff_url = os.environ["CGM_NATIVE_SIDECAR_URL"].strip()
    else:
        eff_url = ""

    if sidecar_token is not None:
        eff_token = str(sidecar_token).strip()
    elif "M7A_NATIVE_SIDECAR_TOKEN" in os.environ:
        eff_token = os.environ["M7A_NATIVE_SIDECAR_TOKEN"].strip()
    elif "CGM_NATIVE_SIDECAR_TOKEN" in os.environ:
        eff_token = os.environ["CGM_NATIVE_SIDECAR_TOKEN"].strip()
    else:
        eff_token = ""

    return eff_url.rstrip("/"), eff_token


def _build_urllib_opener(url: str) -> urllib.request.OpenerDirector:
    """Bypass HTTP(S) proxy for loopback sidecar URLs; respect env proxy for external APIs."""
    host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    if host in _LOOPBACK_HOSTS:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def probe_sidecar_health(
    sidecar_url: str,
    *,
    token: str = "",
    timeout: float = 2.0,
) -> dict[str, Any] | None:
    """Probe ``GET /health`` on cgm-webrtc sidecar and verify ``mihoyo`` protocol support."""
    base = (sidecar_url or "").strip().rstrip("/")
    if not base:
        return None
    if "://" not in base:
        base = f"http://{base}"
    url = f"{base}/health"
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = _build_urllib_opener(url)
    try:
        with opener.open(req, timeout=max(0.2, float(timeout))) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get("status") != "ok":
                return None
            protocols = data.get("protocols")
            if isinstance(protocols, list) and protocols and "mihoyo" not in [str(p).lower() for p in protocols]:
                logger.warning("cgm-webrtc sidecar at %s does not advertise 'mihoyo' protocol: %s", base, protocols)
                return None
            return data
    except Exception as exc:
        logger.debug("probe_sidecar_health(%s) failed: %s", url, exc)
        return None


def is_sidecar_healthy(sidecar_url: str, *, token: str = "", timeout: float = 2.0) -> bool:
    return probe_sidecar_health(sidecar_url, token=token, timeout=timeout) is not None


# ── miHoYo HMAC-SHA256 Signing ──────────────────────────────────────────────


def _stringify_sign_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if value is None:
        return ""
    return str(value)


def sign_mihoyo_hmac(params: dict[str, Any], app_key: str = DEFAULT_SR_DISPATCHER_APP_KEY) -> str:
    """Compute miHoYo Cloud HMAC-SHA256 lowercase hex signature over sorted ``k=v&...``."""
    canonical = "&".join(f"{k}={_stringify_sign_value(params[k])}" for k in sorted(params.keys()))
    return hmac.new(app_key.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def build_combo_token_header(
    *,
    app_id: str = DEFAULT_SR_APP_ID,
    channel_id: str = DEFAULT_SR_CHANNEL_ID,
    open_id: str,
    combo_token: str,
    app_key: str = DEFAULT_SR_COMBO_APP_KEY,
    game_biz: str = DEFAULT_SR_GAME_BIZ,
) -> str:
    """Build signed ``x-rpc-combo_token`` header value: ``ai=...;ci=...;oi=...;ct=...;si=...;bi=...``.

    Live ``web.js`` (mod 82236) signs ``x-rpc-combo_token`` with ``combo-web`` ``app_key``
    (``DEFAULT_SR_COMBO_APP_KEY``), NOT the dispatcher ``appEnv.appKey``.
    """
    sign_fields = {
        "app_id": str(app_id),
        "channel_id": str(channel_id),
        "open_id": str(open_id),
        "combo_token": str(combo_token),
    }
    sig = sign_mihoyo_hmac(sign_fields, app_key=app_key)
    return ";".join(
        [
            f"ai={sign_fields['app_id']}",
            f"ci={sign_fields['channel_id']}",
            f"oi={sign_fields['open_id']}",
            f"ct={sign_fields['combo_token']}",
            f"si={sig}",
            f"bi={game_biz}",
        ]
    )


# ── Lightweight Stdlib Protobuf Wire Parser (SdkStartGameParams) ────────────


def _read_varint(buf: bytes, offset: int) -> tuple[int, int]:
    result = 0
    shift = 0
    length = len(buf)
    pos = offset
    while pos < length:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("Invalid protobuf varint: exceeds 10 bytes")
    raise ValueError("Truncated protobuf varint")


def _encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            break
    return bytes(out)


def _encode_pb_string(field_num: int, text: str) -> bytes:
    if not text:
        return b""
    raw = text.encode("utf-8")
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(raw)) + raw


def _encode_pb_varint_field(field_num: int, value: int) -> bytes:
    if not value:
        return b""
    return _encode_varint((field_num << 3) | 0) + _encode_varint(int(value))


@dataclass
class SdkStartGameParams:
    """Decoded ``proto.paas.SdkStartGameParams`` from ``finish_result.sdk_param``."""

    sid: str = ""
    ca_id: str = ""
    pod_id: str = ""
    game_token: str = ""
    resolution: str = ""
    target_fps: int = 0
    cmd_line: str = ""
    game_svr_addr: str = ""
    rtc_udp_port: int = 0
    additional_game_svr_addrs: list[str] = field(default_factory=list)
    game_server_wss_url: str = ""
    additional_game_server_wss_urls: list[str] = field(default_factory=list)
    big_isp: int = 0
    game_control_channel_url: str = ""
    additional_game_control_channel_urls: list[str] = field(default_factory=list)
    is_ipv6: bool = False
    game_svr_addr_ipv6: str = ""
    rtc_udp_port_ipv6: int = 0
    additional_game_svr_addrs_ipv6: list[str] = field(default_factory=list)
    game_server_wss_url_ipv6: str = ""
    additional_game_server_wss_urls_ipv6: list[str] = field(default_factory=list)
    game_control_channel_url_ipv6: str = ""
    additional_game_control_channel_urls_ipv6: list[str] = field(default_factory=list)

    def to_sidecar_mihoyo_payload(
        self,
        *,
        combo_login_result: dict[str, Any] | None = None,
        aid: str = "",
        sdk_version: str = DEFAULT_SR_CG_SDK_VERSION,
        terminal_type: int = DEFAULT_SR_TERMINAL_TYPE,
        device_id: str = "",
        app_id: str = "",
        channel_id: str = "",
        open_id: str = "",
        combo_token: str = "",
        auto_accept_agreement: bool = True,
        cloud_data_path: str = "",
        auto_enable_battle: bool = False,
        bitrate_multiplier: float | None = None,
    ) -> dict[str, Any]:
        """Serialize into the exact ``mihoyo`` section expected by ``cgm-webrtc`` ``POST /api/sessions``."""
        ws_url = self.game_server_wss_url or (
            self.additional_game_server_wss_urls[0] if self.additional_game_server_wss_urls else ""
        )
        svr_addr = self.game_svr_addr or (
            self.additional_game_svr_addrs[0] if self.additional_game_svr_addrs else ""
        )
        ctrl_url = self.game_control_channel_url or (
            self.additional_game_control_channel_urls[0] if self.additional_game_control_channel_urls else ""
        )
        extra_ctrl_urls = [
            u for u in self.additional_game_control_channel_urls if u and u != ctrl_url
        ]
        combo_dict = dict(combo_login_result) if isinstance(combo_login_result, dict) else {}
        eff_open_id = str(open_id or combo_dict.get("open_id") or "")
        eff_aid = str(aid or combo_dict.get("aid") or eff_open_id or "")
        eff_device_id = str(device_id or combo_dict.get("device_id") or "")
        eff_app_id = str(app_id or combo_dict.get("app_id") or "")
        eff_channel_id = str(channel_id or combo_dict.get("channel_id") or "")
        eff_combo_token = str(combo_token or combo_dict.get("combo_token") or "")

        payload: dict[str, Any] = {
            "ws_url": ws_url,
            "game_token": self.game_token,
            "aid": eff_aid,
            "sdk_version": str(sdk_version or DEFAULT_SR_CG_SDK_VERSION),
            "terminal_type": int(terminal_type if terminal_type is not None else DEFAULT_SR_TERMINAL_TYPE),
            "sid": self.sid,
            "pod_id": self.pod_id,
            "game_svr_addr": svr_addr,
            "rtc_udp_port": int(self.rtc_udp_port),
            "control_channel_url": ctrl_url,
            "combo_login_result": combo_dict,
            "auto_accept_agreement": bool(auto_accept_agreement),
        }
        if extra_ctrl_urls:
            payload["additional_control_channel_urls"] = extra_ctrl_urls
        if eff_device_id:
            payload["device_id"] = eff_device_id
        if eff_app_id:
            payload["app_id"] = eff_app_id
        if eff_channel_id:
            payload["channel_id"] = eff_channel_id
        if eff_open_id:
            payload["open_id"] = eff_open_id
        if eff_combo_token:
            payload["combo_token"] = eff_combo_token
        if cloud_data_path:
            payload["cloud_data_path"] = str(cloud_data_path)
        if auto_enable_battle:
            payload["auto_enable_battle"] = True
        eff_mul = resolve_native_bitrate_multiplier(bitrate_multiplier)
        if eff_mul > 0:
            payload["bitrate_multiplier"] = eff_mul
        return payload


def decode_sdk_start_game_params(raw: bytes | bytearray | str) -> SdkStartGameParams:
    """Decode ``proto.paas.SdkStartGameParams`` from raw protobuf bytes or base64 string."""
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return SdkStartGameParams()
        pad = "=" * ((4 - len(cleaned) % 4) % 4)
        buf = base64.b64decode(cleaned + pad)
    elif isinstance(raw, (bytes, bytearray)):
        buf = bytes(raw)
    else:
        raise TypeError(f"sdk_param must be bytes or base64 str, got {type(raw).__name__}")

    params = SdkStartGameParams()
    pos = 0
    length = len(buf)
    while pos < length:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07

        if wire_type == 0:  # varint
            val, pos = _read_varint(buf, pos)
            if field_num == 6:
                # int32 two's complement
                params.target_fps = val - (1 << 32) if (val & (1 << 31)) else (val & 0xFFFFFFFF)
            elif field_num == 9:
                params.rtc_udp_port = int(val)
            elif field_num == 13:
                params.big_isp = int(val)
            elif field_num == 16:
                params.is_ipv6 = bool(val)
            elif field_num == 18:
                params.rtc_udp_port_ipv6 = int(val)
        elif wire_type == 1:  # 64-bit fixed
            if pos + 8 > length:
                raise ValueError("Truncated 64-bit protobuf field")
            pos += 8
        elif wire_type == 2:  # length-delimited
            size, pos = _read_varint(buf, pos)
            end = pos + size
            if end > length:
                raise ValueError(f"Truncated length-delimited field {field_num}: need {size}, have {length - pos}")
            chunk = buf[pos:end]
            pos = end
            if field_num in (1, 2, 3, 4, 5, 7, 8, 10, 11, 12, 14, 15, 17, 19, 20, 21, 22, 23):
                text = chunk.decode("utf-8", errors="replace")
                if field_num == 1:
                    params.sid = text
                elif field_num == 2:
                    params.ca_id = text
                elif field_num == 3:
                    params.pod_id = text
                elif field_num == 4:
                    params.game_token = text
                elif field_num == 5:
                    params.resolution = text
                elif field_num == 7:
                    params.cmd_line = text
                elif field_num == 8:
                    params.game_svr_addr = text
                elif field_num == 10:
                    params.additional_game_svr_addrs.append(text)
                elif field_num == 11:
                    params.game_server_wss_url = text
                elif field_num == 12:
                    params.additional_game_server_wss_urls.append(text)
                elif field_num == 14:
                    params.game_control_channel_url = text
                elif field_num == 15:
                    params.additional_game_control_channel_urls.append(text)
                elif field_num == 17:
                    params.game_svr_addr_ipv6 = text
                elif field_num == 19:
                    params.additional_game_svr_addrs_ipv6.append(text)
                elif field_num == 20:
                    params.game_server_wss_url_ipv6 = text
                elif field_num == 21:
                    params.additional_game_server_wss_urls_ipv6.append(text)
                elif field_num == 22:
                    params.game_control_channel_url_ipv6 = text
                elif field_num == 23:
                    params.additional_game_control_channel_urls_ipv6.append(text)
        elif wire_type == 5:  # 32-bit fixed
            if pos + 4 > length:
                raise ValueError("Truncated 32-bit protobuf field")
            pos += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire_type} on field {field_num}")
    return params


def encode_sdk_start_game_params(params: SdkStartGameParams) -> bytes:
    """Serialize ``SdkStartGameParams`` into protobuf wire bytes."""
    chunks = [
        _encode_pb_string(1, params.sid),
        _encode_pb_string(2, params.ca_id),
        _encode_pb_string(3, params.pod_id),
        _encode_pb_string(4, params.game_token),
        _encode_pb_string(5, params.resolution),
        _encode_pb_varint_field(6, params.target_fps),
        _encode_pb_string(7, params.cmd_line),
        _encode_pb_string(8, params.game_svr_addr),
        _encode_pb_varint_field(9, params.rtc_udp_port),
        *(_encode_pb_string(10, s) for s in params.additional_game_svr_addrs),
        _encode_pb_string(11, params.game_server_wss_url),
        *(_encode_pb_string(12, s) for s in params.additional_game_server_wss_urls),
        _encode_pb_varint_field(13, params.big_isp),
        _encode_pb_string(14, params.game_control_channel_url),
        *(_encode_pb_string(15, s) for s in params.additional_game_control_channel_urls),
        _encode_pb_varint_field(16, 1 if params.is_ipv6 else 0),
        _encode_pb_string(17, params.game_svr_addr_ipv6),
        _encode_pb_varint_field(18, params.rtc_udp_port_ipv6),
        *(_encode_pb_string(19, s) for s in params.additional_game_svr_addrs_ipv6),
        _encode_pb_string(20, params.game_server_wss_url_ipv6),
        *(_encode_pb_string(21, s) for s in params.additional_game_server_wss_urls_ipv6),
        _encode_pb_string(22, params.game_control_channel_url_ipv6),
        *(_encode_pb_string(23, s) for s in params.additional_game_control_channel_urls_ipv6),
    ]
    return b"".join(chunks)


@dataclass
class PingServerInfo:
    """Decoded ``proto.common.PingSvrInfo`` from ``/dispatcher/api/listPingServer``."""

    ping_server_id: int = 0
    addr: str = ""
    display_name: str = ""
    region_id: str = ""
    province_id: int = 0
    isp_type: int = 0
    node_id: str = ""
    wss_url: str = ""
    is_ipv6: bool = False


def _decode_ping_svr_info_bytes(buf: bytes) -> PingServerInfo:
    info = PingServerInfo()
    pos = 0
    length = len(buf)
    while pos < length:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _read_varint(buf, pos)
            if field_num == 1:
                info.ping_server_id = int(val)
            elif field_num == 5:
                info.province_id = val - (1 << 64) if (val & (1 << 63)) else int(val)
            elif field_num == 6:
                info.isp_type = int(val)
            elif field_num == 9:
                info.is_ipv6 = bool(val)
        elif wire_type == 1:
            if pos + 8 > length:
                raise ValueError("Truncated 64-bit protobuf field in PingSvrInfo")
            pos += 8
        elif wire_type == 2:
            size, pos = _read_varint(buf, pos)
            end = pos + size
            if end > length:
                raise ValueError(f"Truncated PingSvrInfo field {field_num}")
            text = buf[pos:end].decode("utf-8", errors="replace")
            pos = end
            if field_num == 2:
                info.addr = text
            elif field_num == 3:
                info.display_name = text
            elif field_num == 4:
                info.region_id = text
            elif field_num == 7:
                info.node_id = text
            elif field_num == 8:
                info.wss_url = text
        elif wire_type == 5:
            if pos + 4 > length:
                raise ValueError("Truncated 32-bit protobuf field in PingSvrInfo")
            pos += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire_type} on PingSvrInfo field {field_num}")
    return info


def decode_list_ping_svr_rsp(raw: bytes | bytearray | str) -> list[PingServerInfo]:
    """Decode ``proto.msg.ListPingSvrRsp`` (repeated field 1: ``PingSvrInfo``) from bytes or base64 str."""
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return []
        cleaned = cleaned.replace("-", "+").replace("_", "/")
        pad = "=" * ((4 - len(cleaned) % 4) % 4)
        buf = base64.b64decode(cleaned + pad)
    elif isinstance(raw, (bytes, bytearray)):
        buf = bytes(raw)
    else:
        raise TypeError(f"sdk_param must be bytes or base64 str, got {type(raw).__name__}")

    items: list[PingServerInfo] = []
    pos = 0
    length = len(buf)
    while pos < length:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            _, pos = _read_varint(buf, pos)
        elif wire_type == 1:
            if pos + 8 > length:
                raise ValueError("Truncated 64-bit protobuf field in ListPingSvrRsp")
            pos += 8
        elif wire_type == 2:
            size, pos = _read_varint(buf, pos)
            end = pos + size
            if end > length:
                raise ValueError(f"Truncated ListPingSvrRsp field {field_num}")
            chunk = buf[pos:end]
            pos = end
            if field_num == 1:
                items.append(_decode_ping_svr_info_bytes(chunk))
        elif wire_type == 5:
            if pos + 4 > length:
                raise ValueError("Truncated 32-bit protobuf field in ListPingSvrRsp")
            pos += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire_type} on ListPingSvrRsp field {field_num}")
    return items


def encode_list_ping_svr_rsp(items: list[PingServerInfo]) -> bytes:
    """Serialize ``proto.msg.ListPingSvrRsp`` into protobuf wire bytes."""
    out: list[bytes] = []
    for item in items:
        inner = b"".join(
            [
                _encode_pb_varint_field(1, item.ping_server_id),
                _encode_pb_string(2, item.addr),
                _encode_pb_string(3, item.display_name),
                _encode_pb_string(4, item.region_id),
                _encode_pb_varint_field(5, item.province_id),
                _encode_pb_varint_field(6, item.isp_type),
                _encode_pb_string(7, item.node_id),
                _encode_pb_string(8, item.wss_url),
                _encode_pb_varint_field(9, 1 if item.is_ipv6 else 0),
            ]
        )
        out.append(_encode_varint((1 << 3) | 2) + _encode_varint(len(inner)) + inner)
    return b"".join(out)


def _extract_ping_server_host_port(svr: PingServerInfo) -> tuple[str, int] | None:
    if svr.wss_url:
        parsed = urllib.parse.urlparse(svr.wss_url.strip())
        if parsed.hostname:
            port = parsed.port or (80 if parsed.scheme.lower() in ("ws", "http") else 443)
            return parsed.hostname, int(port)
    if svr.addr:
        parsed = urllib.parse.urlparse(f"tcp://{svr.addr.strip()}")
        if parsed.hostname:
            port = parsed.port or 443
            return parsed.hostname, int(port)
    return None


def measure_ping_server_rtt_ms(
    svr: PingServerInfo,
    *,
    fallback_rtt_ms: int = 20,
    timeout: float = 1.5,
) -> int:
    """Measure quick TCP connect RTT (ms) to a ping server, falling back to ``fallback_rtt_ms``."""
    target = _extract_ping_server_host_port(svr)
    if target is None:
        return int(fallback_rtt_ms)
    host, port = target
    start = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=max(0.2, float(timeout))):
            elapsed_ms = int(round((time.monotonic() - start) * 1000.0))
            return max(1, min(elapsed_ms, 5000))
    except OSError:
        return int(fallback_rtt_ms)


def build_nodes_info_ping_payload(
    ping_servers: list[PingServerInfo],
    *,
    rtt_by_server_id: dict[int, int] | None = None,
    bandwidth: float | int = 50,
    default_rtt_ms: int = 20,
) -> dict[str, Any]:
    """Build exact ``getNodesInfo`` ``node`` JSON object matching live ``sr web.js`` + ``cg-sdk``."""
    results: list[dict[str, Any]] = []
    for svr in ping_servers:
        rtt_val = (
            rtt_by_server_id[svr.ping_server_id]
            if (rtt_by_server_id is not None and svr.ping_server_id in rtt_by_server_id and rtt_by_server_id[svr.ping_server_id] >= 0)
            else int(default_rtt_ms)
        )
        results.append(
            {
                "ping_server_id": int(svr.ping_server_id),
                "node_id": str(svr.node_id or ""),
                "display_name": str(svr.display_name or ""),
                "region_id": str(svr.region_id or ""),
                "province_id": str(svr.province_id),
                "isp_type": int(svr.isp_type),
                "rtt": int(rtt_val),
                "loss_rate": 0,
                "jitter": 0,
                "out_of_order": 0,
            }
        )
    return {
        "bandwidth": bandwidth,
        "ping_results": results,
    }


# ── Wallet -> Unified cloud_quota Schema ────────────────────────────────────


def _safe_int(val: Any, default: int | None = None) -> int | None:
    if val is None or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def parse_wallet_response_to_cloud_quota(wallet_data: dict[str, Any] | None) -> dict[str, Any]:
    """Convert ``/wallet/wallet/get`` ``data`` payload into the unified ``cloud_quota`` schema."""
    if not isinstance(wallet_data, dict) or not wallet_data:
        return make_empty_cloud_quota(supported=True)

    coin_obj = wallet_data.get("coin") if isinstance(wallet_data.get("coin"), dict) else {}
    free_obj = wallet_data.get("free_time") if isinstance(wallet_data.get("free_time"), dict) else {}
    card_obj = wallet_data.get("play_card") if isinstance(wallet_data.get("play_card"), dict) else {}
    status_obj = wallet_data.get("status") if isinstance(wallet_data.get("status"), dict) else {}
    wallet_status = _safe_int(status_obj.get("status"))

    # Play card (畅玩卡)
    has_pass: bool | None = None
    pass_name = "畅玩卡"
    pass_days_left: int | None = None
    pass_expire_text = ""

    if card_obj:
        rem_sec = _safe_int(card_obj.get("remaining_sec"))
        card_type = _safe_int(card_obj.get("play_card_type"))
        short_msg = str(card_obj.get("short_msg") or "").strip()
        if rem_sec is not None and rem_sec > 0:
            has_pass = True
            pass_days_left = rem_sec // 86400
            if pass_days_left > 0:
                pass_expire_text = f"剩余{pass_days_left}天"
            else:
                hours = max(1, rem_sec // 3600)
                pass_expire_text = f"剩余{hours}小时"
        elif card_type in (1, 2) and rem_sec is None:
            has_pass = True
            pass_expire_text = short_msg or "生效中"
        else:
            has_pass = False

    # Free time (minutes in miHoYo Cloud wallet API)
    free_minutes = _safe_int(free_obj.get("free_time"))

    # Paid time from coins (星云币: coin_num // exchange, default 10 coins/min; < exchange yields 0 min per live N())
    paid_minutes: int | None = None
    if coin_obj:
        coin_num = _safe_int(coin_obj.get("coin_num"))
        exchange = _safe_int(coin_obj.get("exchange"), 10) or 10
        if coin_num is not None:
            paid_minutes = 0 if coin_num < max(1, exchange) else (coin_num // max(1, exchange))

    total_time_raw = _safe_int(wallet_data.get("total_time"))
    if free_minutes is not None and paid_minutes is not None:
        remaining_minutes: int | None = free_minutes + paid_minutes
    elif total_time_raw is not None:
        remaining_minutes = max(0, total_time_raw)
    elif free_minutes is not None:
        remaining_minutes = max(0, free_minutes)
    elif paid_minutes is not None:
        remaining_minutes = max(0, paid_minutes)
    else:
        remaining_minutes = None

    # Live mod 80120: status.status == 4 (INSUFFICIENTCOIN)
    insufficient_status = wallet_status == 4
    checked = has_pass is not None or remaining_minutes is not None or wallet_status is not None
    exhausted = bool(
        checked
        and has_pass is not True
        and (insufficient_status or (has_pass is False and remaining_minutes == 0))
    )
    if exhausted:
        can_play: bool | None = False
    elif has_pass is True or (remaining_minutes is not None and remaining_minutes > 0):
        can_play = True
    else:
        can_play = None

    remaining_text = format_remaining_minutes(remaining_minutes)
    summary_parts: list[str] = []
    if has_pass is True:
        summary_parts.append(f"{pass_name} {pass_expire_text}".strip())
    elif has_pass is False:
        summary_parts.append(f"未开通{pass_name}")
    if remaining_minutes is not None:
        detail_bits: list[str] = []
        if free_minutes is not None:
            detail_bits.append(f"免费 {free_minutes}分钟")
        if paid_minutes is not None:
            detail_bits.append(f"付费 {paid_minutes}分钟")
        detail = f"（{' / '.join(detail_bits)}）" if detail_bits else ""
        summary_parts.append(f"剩余时长 {remaining_text}{detail}")

    return {
        "supported": True,
        "checked": bool(checked),
        "has_pass": has_pass,
        "pass_name": pass_name if has_pass is not None else "",
        "pass_days_left": pass_days_left,
        "pass_expire_text": pass_expire_text,
        "remaining_minutes": remaining_minutes,
        "free_minutes": free_minutes,
        "paid_minutes": paid_minutes,
        "remaining_text": remaining_text,
        "can_play": can_play,
        "exhausted": exhausted,
        "raw_summary": " | ".join(summary_parts),
    }


# ── Chromium Default/Cookies SQLite Reader & Linux v10 AES-128-CBC ──────────

_AES_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)

_AES_INV_SBOX = (
    0x52, 0x09, 0x6A, 0xD5, 0x30, 0x36, 0xA5, 0x38, 0xBF, 0x40, 0xA3, 0x9E, 0x81, 0xF3, 0xD7, 0xFB,
    0x7C, 0xE3, 0x39, 0x82, 0x9B, 0x2F, 0xFF, 0x87, 0x34, 0x8E, 0x43, 0x44, 0xC4, 0xDE, 0xE9, 0xCB,
    0x54, 0x7B, 0x94, 0x32, 0xA6, 0xC2, 0x23, 0x3D, 0xEE, 0x4C, 0x95, 0x0B, 0x42, 0xFA, 0xC3, 0x4E,
    0x08, 0x2E, 0xA1, 0x66, 0x28, 0xD9, 0x24, 0xB2, 0x76, 0x5B, 0xA2, 0x49, 0x6D, 0x8B, 0xD1, 0x25,
    0x72, 0xF8, 0xF6, 0x64, 0x86, 0x68, 0x98, 0x16, 0xD4, 0xA4, 0x5C, 0xCC, 0x5D, 0x65, 0xB6, 0x92,
    0x6C, 0x70, 0x48, 0x50, 0xFD, 0xED, 0xB9, 0xDA, 0x5E, 0x15, 0x46, 0x57, 0xA7, 0x8D, 0x9D, 0x84,
    0x90, 0xD8, 0xAB, 0x00, 0x8C, 0xBC, 0xD3, 0x0A, 0xF7, 0xE4, 0x58, 0x05, 0xB8, 0xB3, 0x45, 0x06,
    0xD0, 0x2C, 0x1E, 0x8F, 0xCA, 0x3F, 0x0F, 0x02, 0xC1, 0xAF, 0xBD, 0x03, 0x01, 0x13, 0x8A, 0x6B,
    0x3A, 0x91, 0x11, 0x41, 0x4F, 0x67, 0xDC, 0xEA, 0x97, 0xF2, 0xCF, 0xCE, 0xF0, 0xB4, 0xE6, 0x73,
    0x96, 0xAC, 0x74, 0x22, 0xE7, 0xAD, 0x35, 0x85, 0xE2, 0xF9, 0x37, 0xE8, 0x1C, 0x75, 0xDF, 0x6E,
    0x47, 0xF1, 0x1A, 0x71, 0x1D, 0x29, 0xC5, 0x89, 0x6F, 0xB7, 0x62, 0x0E, 0xAA, 0x18, 0xBE, 0x1B,
    0xFC, 0x56, 0x3E, 0x4B, 0xC6, 0xD2, 0x79, 0x20, 0x9A, 0xDB, 0xC0, 0xFE, 0x78, 0xCD, 0x5A, 0xF4,
    0x1F, 0xDD, 0xA8, 0x33, 0x88, 0x07, 0xC7, 0x31, 0xB1, 0x12, 0x10, 0x59, 0x27, 0x80, 0xEC, 0x5F,
    0x60, 0x51, 0x7F, 0xA9, 0x19, 0xB5, 0x4A, 0x0D, 0x2D, 0xE5, 0x7A, 0x9F, 0x93, 0xC9, 0x9C, 0xEF,
    0xA0, 0xE0, 0x3B, 0x4D, 0xAE, 0x2A, 0xF5, 0xB0, 0xC8, 0xEB, 0xBB, 0x3C, 0x83, 0x53, 0x99, 0x61,
    0x17, 0x2B, 0x04, 0x7E, 0xBA, 0x77, 0xD6, 0x26, 0xE1, 0x69, 0x14, 0x63, 0x55, 0x21, 0x0C, 0x7D,
)

_AES_RCON = (0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _gf_mul(a: int, b: int) -> int:
    res = 0
    while b:
        if b & 1:
            res ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return res


def _aes128_expand_key(key: bytes) -> list[list[int]]:
    if len(key) != 16:
        raise ValueError(f"AES-128 key must be 16 bytes, got {len(key)}")
    rk = list(key)
    for r in range(1, 11):
        t = [rk[-4], rk[-3], rk[-2], rk[-1]]
        t = [_AES_SBOX[t[1]] ^ _AES_RCON[r], _AES_SBOX[t[2]], _AES_SBOX[t[3]], _AES_SBOX[t[0]]]
        for i in range(4):
            rk.append(rk[-16] ^ t[i])
        for _ in range(3):
            for _j in range(4):
                rk.append(rk[-16] ^ rk[-4])
    return [rk[i : i + 16] for i in range(0, 176, 16)]


def _aes128_encrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    s = [block[i] ^ round_keys[0][i] for i in range(16)]
    for rnd in range(1, 11):
        s = [_AES_SBOX[b] for b in s]
        # ShiftRows (column-major state)
        s = [
            s[0], s[5], s[10], s[15],
            s[4], s[9], s[14], s[3],
            s[8], s[13], s[2], s[7],
            s[12], s[1], s[6], s[11],
        ]
        if rnd < 10:
            out = [0] * 16
            for c in range(4):
                i = c * 4
                a0, a1, a2, a3 = s[i], s[i + 1], s[i + 2], s[i + 3]
                out[i] = _gf_mul(a0, 2) ^ _gf_mul(a1, 3) ^ a2 ^ a3
                out[i + 1] = a0 ^ _gf_mul(a1, 2) ^ _gf_mul(a2, 3) ^ a3
                out[i + 2] = a0 ^ a1 ^ _gf_mul(a2, 2) ^ _gf_mul(a3, 3)
                out[i + 3] = _gf_mul(a0, 3) ^ a1 ^ a2 ^ _gf_mul(a3, 2)
            s = out
        rk = round_keys[rnd]
        s = [s[i] ^ rk[i] for i in range(16)]
    return bytes(s)


def _aes128_decrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    s = [block[i] ^ round_keys[10][i] for i in range(16)]
    for rnd in range(9, -1, -1):
        # InvShiftRows (column-major state)
        s = [
            s[0], s[13], s[10], s[7],
            s[4], s[1], s[14], s[11],
            s[8], s[5], s[2], s[15],
            s[12], s[9], s[6], s[3],
        ]
        s = [_AES_INV_SBOX[b] for b in s]
        rk = round_keys[rnd]
        s = [s[i] ^ rk[i] for i in range(16)]
        if rnd > 0:
            out = [0] * 16
            for c in range(4):
                i = c * 4
                a0, a1, a2, a3 = s[i], s[i + 1], s[i + 2], s[i + 3]
                out[i] = _gf_mul(a0, 14) ^ _gf_mul(a1, 11) ^ _gf_mul(a2, 13) ^ _gf_mul(a3, 9)
                out[i + 1] = _gf_mul(a0, 9) ^ _gf_mul(a1, 14) ^ _gf_mul(a2, 11) ^ _gf_mul(a3, 13)
                out[i + 2] = _gf_mul(a0, 13) ^ _gf_mul(a1, 9) ^ _gf_mul(a2, 14) ^ _gf_mul(a3, 11)
                out[i + 3] = _gf_mul(a0, 11) ^ _gf_mul(a1, 13) ^ _gf_mul(a2, 9) ^ _gf_mul(a3, 14)
            s = out
    return bytes(s)


def _aes128_cbc_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    """AES-128-CBC encrypt with PKCS#7 padding (uses C crypto if installed, pure-Python fallback)."""
    pad_len = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad_len]) * pad_len
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        return enc.update(padded) + enc.finalize()
    except Exception:
        pass
    try:
        from Crypto.Cipher import AES  # type: ignore[import-not-found]

        return AES.new(key, AES.MODE_CBC, iv).encrypt(padded)
    except Exception:
        pass
    rks = _aes128_expand_key(key)
    out = bytearray()
    prev = iv
    for offset in range(0, len(padded), 16):
        blk = bytes(padded[offset + i] ^ prev[i] for i in range(16))
        ct = _aes128_encrypt_block(blk, rks)
        out.extend(ct)
        prev = ct
    return bytes(out)


def _aes128_cbc_decrypt(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    """AES-128-CBC decrypt with PKCS#7 unpadding (uses C crypto if installed, pure-Python fallback)."""
    if not ciphertext or (len(ciphertext) % 16) != 0:
        raise ValueError(f"Invalid AES-CBC ciphertext length: {len(ciphertext)}")
    decrypted: bytes | None = None
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        decrypted = dec.update(ciphertext) + dec.finalize()
    except Exception:
        decrypted = None
    if decrypted is None:
        try:
            from Crypto.Cipher import AES  # type: ignore[import-not-found]

            decrypted = AES.new(key, AES.MODE_CBC, iv).decrypt(ciphertext)
        except Exception:
            decrypted = None
    if decrypted is None:
        rks = _aes128_expand_key(key)
        out = bytearray()
        prev = iv
        for offset in range(0, len(ciphertext), 16):
            ct = ciphertext[offset : offset + 16]
            pt = _aes128_decrypt_block(ct, rks)
            out.extend(pt[i] ^ prev[i] for i in range(16))
            prev = ct
        decrypted = bytes(out)
    pad_len = decrypted[-1]
    if pad_len < 1 or pad_len > 16 or decrypted[-pad_len:] != bytes([pad_len]) * pad_len:
        raise ValueError("Invalid PKCS#7 padding in decrypted Chromium cookie")
    return decrypted[:-pad_len]


def encrypt_chromium_v10_cookie(
    value: str,
    *,
    host_key: str = "",
    include_host_hash: bool = False,
    password: bytes = b"peanuts",
) -> bytes:
    """Encrypt a cookie value in Linux Chromium ``v10`` AES-128-CBC format (helper for tests & tools)."""
    key = hashlib.pbkdf2_hmac("sha1", password, b"saltysalt", 1, 16)
    iv = b" " * 16
    raw = value.encode("utf-8")
    if include_host_hash and host_key:
        raw = hashlib.sha256(host_key.encode("utf-8")).digest() + raw
    return b"v10" + _aes128_cbc_encrypt(key, iv, raw)


def decrypt_chromium_cookie_value(
    encrypted_value: bytes | bytearray | memoryview | str | None,
    *,
    host_key: str = "",
    password: bytes = b"peanuts",
) -> str:
    """Decrypt a Linux Chromium ``v10`` (or plaintext) cookie value from ``Default/Cookies``.

    Supports:
    - Linux Chromium ``v10`` (and ``v11`` basic-store fallback) AES-128-CBC with
      PBKDF2-HMAC-SHA1(``"peanuts"``, ``"saltysalt"``, 1 iteration, 16 bytes) and IV ``b" " * 16``.
    - Chromium 130+ (DB version >= 24) 32-byte ``SHA256(host_key)`` prefix stripping.
    - Plaintext UTF-8 cookie bytes.
    """
    if encrypted_value is None:
        return ""
    if isinstance(encrypted_value, str):
        return encrypted_value
    raw = bytes(encrypted_value)
    if not raw:
        return ""
    prefix = raw[:3]
    if prefix in (b"v10", b"v11"):
        ciphertext = raw[3:]
        if not ciphertext or (len(ciphertext) % 16) != 0:
            return ""
        key = hashlib.pbkdf2_hmac("sha1", password, b"saltysalt", 1, 16)
        iv = b" " * 16
        try:
            plain = _aes128_cbc_decrypt(key, iv, ciphertext)
        except Exception:
            return ""
        if host_key and len(plain) >= 32:
            host_digest = hashlib.sha256(host_key.encode("utf-8")).digest()
            if plain[:32] == host_digest:
                plain = plain[32:]
        try:
            return plain.decode("utf-8")
        except UnicodeDecodeError:
            return ""
    if prefix == b"v20":
        return ""
    try:
        decoded = raw.decode("utf-8")
        if any(ord(ch) < 32 and ch not in ("\t",) for ch in decoded):
            return ""
        return decoded
    except UnicodeDecodeError:
        return ""


_MIHOYO_COOKIE_HOSTS = frozenset(
    {
        "mihoyo.com",
        "passport-api.mihoyo.com",
        "hkrpg-sdk.mihoyo.com",
        "sr.mihoyo.com",
        "cg-hkrpg-api.mihoyo.com",
    }
)

_MIHOYO_PASSPORT_SESSION_COOKIE_NAMES = frozenset(
    {
        "cookie_token_v2",
        "cookie_token",
        "ltoken_v2",
        "ltoken",
        "stoken",
        "stoken_v2",
        "account_id_v2",
        "account_id",
        "ltuid_v2",
        "ltuid",
        "account_mid_v2",
        "ltmid_v2",
        "login_ticket",
    }
)


def _has_passport_session_cookies(cookies: dict[str, str]) -> bool:
    return any(bool(cookies.get(name)) for name in _MIHOYO_PASSPORT_SESSION_COOKIE_NAMES)


def format_cookie_header(cookies: dict[str, str]) -> str:
    """Serialize a cookie dict into an HTTP ``Cookie`` header string."""
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v)


def _resolve_chromium_cookies_db(profile_dir: str | Path) -> Path | None:
    base = Path(profile_dir).expanduser()
    for candidate in (base / "Default" / "Cookies", base / "Default" / "Network" / "Cookies", base / "Cookies"):
        if candidate.is_file():
            return candidate
    return None


def _cookie_host_priority(host_key: str) -> int:
    norm = (host_key or "").strip().lower().lstrip(".")
    if norm == "passport-api.mihoyo.com":
        return 3
    if norm == "mihoyo.com":
        return 2
    if norm in ("hkrpg-sdk.mihoyo.com", "sr.mihoyo.com", "cg-hkrpg-api.mihoyo.com"):
        return 1
    return 0


def read_chromium_mihoyo_cookies(
    profile_dir: str | Path,
    *,
    password: bytes = b"peanuts",
) -> dict[str, str]:
    """Read ``.mihoyo.com`` cookies from Chromium's ``Default/Cookies`` SQLite DB.

    Copies the DB (and WAL/SHM sidecars if present) to a temp directory so a running
    Chromium browser locking ``Default/Cookies`` does not block reads.
    """
    db_path = _resolve_chromium_cookies_db(profile_dir)
    if db_path is None:
        return {}

    now_unix = time.time()
    # Chrome epoch: microseconds since 1601-01-01 00:00:00 UTC
    chrome_epoch_offset = 11644473600.0
    cookies: dict[str, str] = {}
    priorities: dict[str, tuple[int, int]] = {}

    try:
        with tempfile.TemporaryDirectory(prefix="m7a_cookies_") as tmp_dir:
            tmp_db = Path(tmp_dir) / "Cookies"
            shutil.copy2(db_path, tmp_db)
            for suffix in ("-wal", "-shm"):
                sidecar = db_path.parent / (db_path.name + suffix)
                if sidecar.is_file():
                    try:
                        shutil.copy2(sidecar, Path(tmp_dir) / (tmp_db.name + suffix))
                    except OSError:
                        pass

            conn = sqlite3.connect(f"file:{tmp_db}?mode=ro", uri=True)
            try:
                cur = conn.cursor()
                cols = {row[1] for row in cur.execute("PRAGMA table_info(cookies)").fetchall()}
                if "name" not in cols or "host_key" not in cols:
                    return {}
                has_value = "value" in cols
                has_enc = "encrypted_value" in cols
                has_expires = "expires_utc" in cols
                has_last_access = "last_access_utc" in cols

                select_cols = [
                    "host_key",
                    "name",
                    "value" if has_value else "''",
                    "encrypted_value" if has_enc else "X''",
                    "expires_utc" if has_expires else "0",
                    "last_access_utc" if has_last_access else "0",
                ]
                sql = (
                    f"SELECT {', '.join(select_cols)} FROM cookies "
                    "WHERE host_key = 'mihoyo.com' OR host_key = '.mihoyo.com' OR host_key LIKE '%.mihoyo.com'"
                )
                for host_key, name, plain_val, enc_val, expires_utc, last_access_utc in cur.execute(sql).fetchall():
                    host_str = str(host_key or "").strip()
                    norm_host = host_str.lower().lstrip(".")
                    if norm_host not in _MIHOYO_COOKIE_HOSTS:
                        continue
                    name_str = str(name or "").strip()
                    if not name_str:
                        continue
                    if expires_utc:
                        try:
                            exp_unix = (int(expires_utc) / 1_000_000.0) - chrome_epoch_offset
                            if exp_unix < now_unix:
                                continue
                        except (TypeError, ValueError):
                            pass

                    val = str(plain_val or "")
                    if not val and enc_val:
                        val = decrypt_chromium_cookie_value(enc_val, host_key=host_str, password=password)
                    if not val:
                        continue

                    rank = (_cookie_host_priority(host_str), int(last_access_utc or 0))
                    prev_rank = priorities.get(name_str)
                    if prev_rank is None or rank >= prev_rank:
                        cookies[name_str] = val
                        priorities[name_str] = rank
            finally:
                conn.close()
    except Exception as exc:
        logger.debug("Failed reading Chromium Cookies DB %s: %s", db_path, exc)
        return {}

    return cookies


# ── Persisted Account Session Store ─────────────────────────────────────────


def _scan_chromium_profile_for_combo_session(profile_dir: Path) -> dict[str, Any]:
    """Legacy best-effort stdlib scan of Chromium Local Storage LevelDB files for combo_login_result."""
    ldb_dir = profile_dir / "Default" / "Local Storage" / "leveldb"
    if not ldb_dir.is_dir():
        return {}
    candidates = sorted(
        list(ldb_dir.glob("*.ldb")) + list(ldb_dir.glob("*.log")),
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )
    combo_pat = re.compile(rb'\{[^{}]{0,400}"combo_token"\s*:\s*"([^"]+)"[^{}]{0,400}\}')
    for fpath in candidates[:12]:
        try:
            blob = fpath.read_bytes()
        except OSError:
            continue
        for match in combo_pat.finditer(blob):
            try:
                obj = json.loads(match.group(0).decode("utf-8", errors="ignore"))
                if isinstance(obj, dict) and obj.get("combo_token") and obj.get("open_id"):
                    return {
                        "combo_token": str(obj.get("combo_token") or ""),
                        "open_id": str(obj.get("open_id") or ""),
                        "app_id": str(obj.get("app_id") or DEFAULT_SR_APP_ID),
                        "channel_id": str(obj.get("channel_id") or DEFAULT_SR_CHANNEL_ID),
                        "combo_login_result": obj,
                    }
            except Exception:
                continue
    return {}


def load_native_session(
    *,
    profile_root: str | Path = "",
    account_tag: str = "default",
    session_file: str | Path | None = None,
) -> dict[str, Any]:
    """Load persisted miHoYo Cloud credentials from session JSON, env, or Chromium profile."""
    session: dict[str, Any] = {}
    eff_tag = sanitize_account_tag(account_tag)
    prof_dir: Path | None = None

    file_candidates: list[Path] = []
    if session_file:
        file_candidates.append(Path(session_file).expanduser())
    if profile_root:
        root = Path(profile_root).expanduser()
        if not root.is_absolute():
            root = (Path.cwd() / root).resolve()
        prof_dir = root / eff_tag
        file_candidates.append(prof_dir / "native_session.json")
        file_candidates.append(root / f"{eff_tag}_native_session.json")

    for path in file_candidates:
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    session.update(raw)
                    break
            except Exception as exc:
                logger.debug("Failed to read native session file %s: %s", path, exc)

    # Unwrap nested combo_login_result / loginRes if top-level keys are absent
    nested = session.get("combo_login_result") or session.get("loginRes")
    if isinstance(nested, dict):
        for k in ("combo_token", "open_id", "app_id", "channel_id", "device_id", "aid", "channel_token"):
            if not session.get(k) and nested.get(k):
                session[k] = str(nested[k])

    # Read _MHYUUID / DEVICEFP from Chromium Default/Cookies if present
    if prof_dir is not None:
        chrome_cookies = read_chromium_mihoyo_cookies(prof_dir)
        if chrome_cookies:
            if not session.get("device_id") and chrome_cookies.get("_MHYUUID"):
                session["device_id"] = chrome_cookies["_MHYUUID"]
            if not session.get("device_fp") and chrome_cookies.get("DEVICEFP"):
                session["device_fp"] = chrome_cookies["DEVICEFP"]
            if not session.get("aid"):
                cookie_aid = chrome_cookies.get("account_id_v2") or chrome_cookies.get("account_id") or chrome_cookies.get("ltuid_v2") or chrome_cookies.get("ltuid")
                if cookie_aid:
                    session["aid"] = str(cookie_aid)

    # Legacy fallback: scan Chromium Local Storage in the same account profile dir
    if (not session.get("combo_token") or not session.get("open_id")) and prof_dir is not None:
        scanned = _scan_chromium_profile_for_combo_session(prof_dir)
        if scanned:
            for k, v in scanned.items():
                if not session.get(k):
                    session[k] = v

    # Environment overrides (useful for headless CI/automation)
    if os.environ.get("M7A_COMBO_TOKEN"):
        session["combo_token"] = os.environ["M7A_COMBO_TOKEN"].strip()
    if os.environ.get("M7A_OPEN_ID"):
        session["open_id"] = os.environ["M7A_OPEN_ID"].strip()
    if os.environ.get("M7A_DEVICE_ID"):
        session["device_id"] = os.environ["M7A_DEVICE_ID"].strip()
    if os.environ.get("M7A_APP_ID"):
        session["app_id"] = os.environ["M7A_APP_ID"].strip()
    if os.environ.get("M7A_CHANNEL_ID"):
        session["channel_id"] = os.environ["M7A_CHANNEL_ID"].strip()

    session.setdefault("app_id", DEFAULT_SR_APP_ID)
    session.setdefault("channel_id", DEFAULT_SR_CHANNEL_ID)
    if not session.get("device_id"):
        session["device_id"] = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"m7a-cloud-{eff_tag}"))
    if not session.get("aid") and session.get("open_id"):
        session["aid"] = str(session["open_id"])
    if not isinstance(session.get("combo_login_result"), dict):
        session["combo_login_result"] = {
            "app_id": str(session["app_id"]),
            "channel_id": str(session["channel_id"]),
            "open_id": str(session.get("open_id") or ""),
            "combo_token": str(session.get("combo_token") or ""),
            "device_id": str(session.get("device_id") or ""),
        }
    return session


def save_native_session(
    session: dict[str, Any],
    *,
    profile_root: str | Path = "",
    account_tag: str = "default",
    session_file: str | Path | None = None,
) -> Path | None:
    """Atomically persist miHoYo Cloud native credentials to disk."""
    target: Path | None = None
    if session_file:
        target = Path(session_file).expanduser()
    elif profile_root:
        root = Path(profile_root).expanduser()
        if not root.is_absolute():
            root = (Path.cwd() / root).resolve()
        target = root / sanitize_account_tag(account_tag) / "native_session.json"
    if target is None:
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(session, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return target


# ── Pure-HTTP miHoYo Cloud Star Rail Control Plane ──────────────────────────


class MihoyoStarRailCloudHttpClient:
    """Pure-HTTP miHoYo Cloud Star Rail control plane client (``sr.mihoyo.com/cloud``)."""

    def __init__(
        self,
        *,
        combo_token: str = "",
        open_id: str = "",
        aid: str = "",
        device_id: str = "",
        device_fp: str = "",
        app_id: str | None = None,
        channel_id: str | None = None,
        app_key: str = DEFAULT_SR_DISPATCHER_APP_KEY,
        combo_app_key: str = DEFAULT_SR_COMBO_APP_KEY,
        game_biz: str = DEFAULT_SR_GAME_BIZ,
        op_biz: str = DEFAULT_SR_OP_BIZ,
        api_base: str = DEFAULT_SR_API_BASE,
        sdk_base: str = DEFAULT_SR_SDK_BASE,
        passport_api_base: str = DEFAULT_SR_PASSPORT_API_BASE,
        passport_app_id: str = DEFAULT_SR_PASSPORT_APP_ID,
        sys_version: str = DEFAULT_SR_SYS_VERSION,
        client_type: str = DEFAULT_SR_CLIENT_TYPE,
        cps: str = DEFAULT_SR_CPS,
        combo_login_result: dict[str, Any] | None = None,
        profile_root: str | Path = "",
        account_tag: str = "default",
        session_file: str | Path | None = None,
        timeout: float = 15.0,
        http_requester: Callable[[str, str, dict[str, str], dict[str, Any] | None, float], dict[str, Any]] | None = None,
    ):
        self.profile_root = profile_root
        self.account_tag = sanitize_account_tag(account_tag)
        self.session_file = session_file
        self.api_base = api_base.rstrip("/")
        self.sdk_base = sdk_base.rstrip("/")
        self.passport_api_base = passport_api_base.rstrip("/")
        self.passport_app_id = str(passport_app_id or DEFAULT_SR_PASSPORT_APP_ID).strip()
        # Dispatcher appEnv.appKey (preDispatchVerify, paasDispatch, getDispatchTicketInfo, ackDispatchTicket, leaveDispatchQueue)
        self.dispatcher_app_key = str(app_key or DEFAULT_SR_DISPATCHER_APP_KEY)
        self.app_key = self.dispatcher_app_key
        # combo-web static app_key (x-rpc-combo_token HMAC & combo/granter/login/v2/login)
        self.combo_app_key = str(combo_app_key or DEFAULT_SR_COMBO_APP_KEY)
        self.game_biz = game_biz
        self.op_biz = op_biz
        self.sys_version = str(sys_version or DEFAULT_SR_SYS_VERSION)
        self.client_type = str(client_type or DEFAULT_SR_CLIENT_TYPE)
        self.cps = str(cps or DEFAULT_SR_CPS)
        self.timeout = max(1.0, float(timeout))
        self._http_requester = http_requester
        self._last_response_cookies: dict[str, str] = {}

        loaded = load_native_session(
            profile_root=profile_root,
            account_tag=self.account_tag,
            session_file=session_file,
        )
        self.combo_token = (combo_token or str(loaded.get("combo_token") or "")).strip()
        self.open_id = (open_id or str(loaded.get("open_id") or "")).strip()
        self.aid = (aid or str(loaded.get("aid") or "") or self.open_id).strip()
        self.device_id = (device_id or str(loaded.get("device_id") or "")).strip() or str(uuid.uuid4())
        self.device_fp = (device_fp or str(loaded.get("device_fp") or "")).strip()
        self.channel_token = str(loaded.get("channel_token") or "").strip()
        raw_passport_cookies = loaded.get("passport_cookies")
        self.passport_cookies: dict[str, str] = (
            {str(k): str(v) for k, v in raw_passport_cookies.items() if k and v}
            if isinstance(raw_passport_cookies, dict)
            else {}
        )
        eff_app_id = app_id if (app_id is not None and str(app_id).strip()) else loaded.get("app_id")
        self.app_id = str(eff_app_id or DEFAULT_SR_APP_ID).strip()
        eff_ch_id = channel_id if (channel_id is not None and str(channel_id).strip()) else loaded.get("channel_id")
        self.channel_id = str(eff_ch_id or DEFAULT_SR_CHANNEL_ID).strip()
        if isinstance(combo_login_result, dict) and combo_login_result:
            self.combo_login_result = dict(combo_login_result)
        elif isinstance(loaded.get("combo_login_result"), dict) and loaded["combo_login_result"]:
            self.combo_login_result = dict(loaded["combo_login_result"])
        else:
            self.combo_login_result = {
                "app_id": self.app_id,
                "channel_id": self.channel_id,
                "open_id": self.open_id,
                "combo_token": self.combo_token,
                "device_id": self.device_id,
            }

        self.active_ticket: str = ""
        self.last_wallet: dict[str, Any] = {}
        self.last_cloud_quota: dict[str, Any] = make_empty_cloud_quota(supported=True)
        self.last_queue_estimate: dict[str, Any] = {}
        self._qr_ticket: str = ""
        self._qr_url: str = ""
        self._qr_lifecycle_id: str = ""
        self._qr_cookies: dict[str, str] = {}
        self._qr_png: bytes = b""
        self._qr_status: str = ""
        self._qr_created_at: float = 0.0

    def has_credentials(self) -> bool:
        return bool(self.combo_token and self.open_id)

    def _profile_dir(self) -> Path | None:
        if not self.profile_root:
            return None
        root = Path(self.profile_root).expanduser()
        if not root.is_absolute():
            root = (Path.cwd() / root).resolve()
        return root / self.account_tag

    def save_session(self) -> Path | None:
        payload: dict[str, Any] = {
            "combo_token": self.combo_token,
            "open_id": self.open_id,
            "aid": self.aid or self.open_id,
            "device_id": self.device_id,
            "device_fp": self.device_fp,
            "app_id": self.app_id,
            "channel_id": self.channel_id,
            "channel_token": self.channel_token,
            "combo_login_result": self.combo_login_result,
        }
        if self.passport_cookies:
            payload["passport_cookies"] = dict(self.passport_cookies)
        return save_native_session(
            payload,
            profile_root=self.profile_root,
            account_tag=self.account_tag,
            session_file=self.session_file,
        )

    def build_combo_token_header(self) -> str:
        return build_combo_token_header(
            app_id=self.app_id,
            channel_id=self.channel_id,
            open_id=self.open_id,
            combo_token=self.combo_token,
            app_key=self.combo_app_key,
            game_biz=self.game_biz,
        )

    def build_headers(self, *, include_auth: bool = True) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Origin": "https://sr.mihoyo.com",
            "Referer": "https://sr.mihoyo.com/",
            "User-Agent": DEFAULT_SR_USER_AGENT,
            "x-rpc-app_id": self.app_id,
            "x-rpc-client_type": self.client_type,
            "x-rpc-app_version": DEFAULT_SR_APP_VERSION,
            "x-rpc-sys_version": self.sys_version,
            "x-rpc-channel": "mihoyo",
            "x-rpc-device_id": self.device_id,
            "x-rpc-device_name": "Chrome",
            "x-rpc-device_model": "Chrome",
            "x-rpc-vendor_id": DEFAULT_SR_VENDOR_ID,
            "x-rpc-cg_game_biz": self.game_biz,
            "x-rpc-op_biz": self.op_biz,
            "x-rpc-language": "zh-cn",
            "x-rpc-cps": self.cps,
        }
        if self.device_fp:
            headers["x-rpc-device_fp"] = self.device_fp
        if include_auth:
            if not self.has_credentials():
                raise MihoyoCredentialsMissingError(
                    f"账号 {self.account_tag} 缺少原生模式所需的 combo_token/open_id 凭据"
                )
            headers["x-rpc-combo_token"] = self.build_combo_token_header()
        return headers

    def _default_http_request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any] | None,
        timeout: float,
    ) -> dict[str, Any]:
        data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
        opener = _build_urllib_opener(url)
        self._last_response_cookies = {}
        with opener.open(req, timeout=timeout) as resp:
            try:
                set_cookies = resp.headers.get_all("Set-Cookie") or []
            except Exception:
                sc = resp.headers.get("Set-Cookie")
                set_cookies = [sc] if sc else []
            for raw_sc in set_cookies:
                jar = http.cookies.SimpleCookie()
                try:
                    jar.load(raw_sc)
                    for k, morsel in jar.items():
                        if k and morsel.value:
                            self._last_response_cookies[k] = morsel.value
                except Exception:
                    first = str(raw_sc).split(";", 1)[0]
                    if "=" in first:
                        ck, cv = first.split("=", 1)
                        if ck.strip() and cv.strip():
                            self._last_response_cookies[ck.strip()] = cv.strip()
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            if not isinstance(parsed, dict):
                raise NativeStreamError(f"Unexpected non-object JSON from {url}")
            return parsed

    def _build_passport_headers(self, *, cookie_header: str = "") -> dict[str, str]:
        """Build headers matching live ``mihoyo-account-sdk`` v2.60.0 ``ah()`` for ``webVerifyForGame``."""
        headers: dict[str, str] = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Origin": "https://sr.mihoyo.com",
            "Referer": "https://sr.mihoyo.com/",
            "User-Agent": DEFAULT_SR_USER_AGENT,
            "x-rpc-app_id": self.passport_app_id,
            "x-rpc-app_version": "",
            "x-rpc-game_biz": self.game_biz,
            "x-rpc-sdk_version": DEFAULT_SR_PASSPORT_SDK_VERSION,
            "x-rpc-client_type": DEFAULT_SR_PASSPORT_CLIENT_TYPE,
            "x-rpc-device_id": self.device_id,
            "x-rpc-device_name": "Chrome",
            "x-rpc-device_model": "Chrome",
            "x-rpc-device_os": self.sys_version,
        }
        if self.device_fp:
            headers["x-rpc-device_fp"] = self.device_fp
        if cookie_header:
            headers["Cookie"] = cookie_header
        return headers

    def _build_combo_headers(self, *, cookie_header: str = "") -> dict[str, str]:
        """Build headers matching live ``combo-web`` ``$e`` interceptor for ``webLogin`` / ``v2/login``."""
        headers: dict[str, str] = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Origin": "https://sr.mihoyo.com",
            "Referer": "https://sr.mihoyo.com/",
            "User-Agent": DEFAULT_SR_USER_AGENT,
            "x-rpc-device_id": self.device_id,
            "x-rpc-language": "zh-cn",
            "x-rpc-client_type": DEFAULT_SR_PASSPORT_CLIENT_TYPE,
            "x-rpc-game_biz": self.game_biz,
            "x-rpc-device_model": "Chrome",
            "x-rpc-device_name": "Chrome",
            "x-rpc-device_os": self.sys_version,
            "x-rpc-mdk_version": DEFAULT_SR_COMBO_MDK_VERSION,
            "x-rpc-channel_id": self.channel_id,
        }
        if self.device_fp:
            headers["x-rpc-device_fp"] = self.device_fp
        if cookie_header:
            headers["Cookie"] = cookie_header
        return headers

    def _build_combo_v2_login_body(self, *, uid: str, token: str) -> dict[str, Any]:
        """Build signed ``combo/granter/login/v2/login`` body (int ``app_id``/``channel_id``, JSON-str ``data``)."""
        data_json = json.dumps({"uid": str(uid), "token": str(token), "guest": False}, separators=(",", ":"))
        sign_fields = {
            "app_id": str(self.app_id),
            "channel_id": str(self.channel_id),
            "data": data_json,
            "device": self.device_id,
        }
        return {
            "app_id": int(self.app_id),
            "channel_id": int(self.channel_id),
            "data": data_json,
            "device": self.device_id,
            "sign": sign_mihoyo_hmac(sign_fields, app_key=self.combo_app_key),
        }

    def _api_call(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        base_url: str | None = None,
        include_auth: bool = True,
        extra_headers: dict[str, str] | None = None,
        base_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        base = (base_url or self.api_base).rstrip("/")
        url = f"{base}/{path.lstrip('/')}"
        headers = dict(base_headers) if base_headers is not None else self.build_headers(include_auth=include_auth)
        if extra_headers:
            headers.update(extra_headers)
        requester = self._http_requester or self._default_http_request
        resp = requester(method.upper(), url, headers, body, self.timeout)
        retcode = int(resp.get("retcode", 0))
        if retcode != 0:
            raise MihoyoCloudApiError(retcode, str(resp.get("message") or ""), endpoint=path, response=resp)
        data = resp.get("data")
        return data if isinstance(data, dict) else {}

    def _apply_combo_login_response(
        self,
        res: dict[str, Any],
        *,
        aid: str = "",
        channel_token: str = "",
        persist: bool = True,
    ) -> dict[str, Any]:
        if res.get("combo_token"):
            self.combo_token = str(res["combo_token"])
        if res.get("open_id"):
            self.open_id = str(res["open_id"])
        if aid:
            self.aid = str(aid)
        elif not self.aid and self.open_id:
            self.aid = self.open_id
        if channel_token:
            self.channel_token = str(channel_token)

        merged: dict[str, Any] = {
            **res,
            "app_id": self.app_id,
            "channel_id": self.channel_id,
            "open_id": self.open_id,
            "combo_token": self.combo_token,
            "device_id": self.device_id,
        }
        if self.aid:
            merged["aid"] = self.aid
        if self.channel_token:
            merged.setdefault("channel_token", self.channel_token)
        self.combo_login_result = merged
        if persist:
            self.save_session()
        return self.combo_login_result

    def bootstrap_from_browser_cookies(
        self,
        cookies: dict[str, str] | None = None,
        *,
        profile_dir: str | Path | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Bootstrap ``combo_login_result`` from Chromium's ``Default/Cookies`` without re-login.

        Mirrors live ``sr.mihoyo.com/cloud`` page reload:
        1. Read ``.mihoyo.com`` cookies (passport session + ``_MHYUUID`` + ``DEVICEFP``).
        2. ``POST https://passport-api.mihoyo.com/account/ma-cn-session/web/webVerifyForGame``
           with ``x-rpc-app_id: "c90mr1bwo2rk"``, ``x-rpc-client_type: "22"``, ``x-rpc-device_id: _MHYUUID``.
        3. Exchange via ``POST /combo/granter/login/webLogin`` first (matching live ``combo-web`` ``Dn()``),
           falling back to ``POST /combo/granter/login/v2/login`` (signed with ``combo-web`` ``app_key``)
           when ``webLogin`` does not yield a ``combo_token`` and ``(aid, token)`` are available.
        """
        eff_cookies: dict[str, str]
        if cookies is not None:
            eff_cookies = {str(k): str(v) for k, v in cookies.items() if k and v}
        elif self.passport_cookies and _has_passport_session_cookies(self.passport_cookies):
            eff_cookies = dict(self.passport_cookies)
        else:
            pdir = Path(profile_dir).expanduser() if profile_dir else self._profile_dir()
            if pdir is None:
                return {}
            eff_cookies = read_chromium_mihoyo_cookies(pdir)

        if not eff_cookies or not _has_passport_session_cookies(eff_cookies):
            return {}

        if eff_cookies.get("_MHYUUID"):
            self.device_id = eff_cookies["_MHYUUID"]
        if eff_cookies.get("DEVICEFP"):
            self.device_fp = eff_cookies["DEVICEFP"]

        cookie_header = format_cookie_header(eff_cookies)
        verify_headers = self._build_passport_headers(cookie_header=cookie_header)

        verify_data = self._api_call(
            "POST",
            "/account/ma-cn-session/web/webVerifyForGame",
            body={},
            base_url=self.passport_api_base,
            include_auth=False,
            base_headers=verify_headers,
        )

        # Merge any Set-Cookie tokens issued by webVerifyForGame
        if self._last_response_cookies:
            eff_cookies.update(self._last_response_cookies)
            cookie_header = format_cookie_header(eff_cookies)
        if _has_passport_session_cookies(eff_cookies):
            self.passport_cookies = dict(eff_cookies)

        user_info = verify_data.get("user_info") or verify_data.get("userInfo") or {}
        if not isinstance(user_info, dict):
            user_info = {}
        aid = str(
            user_info.get("aid")
            or verify_data.get("aid")
            or verify_data.get("uid")
            or eff_cookies.get("account_id_v2")
            or eff_cookies.get("account_id")
            or eff_cookies.get("ltuid_v2")
            or eff_cookies.get("ltuid")
            or ""
        ).strip()

        token_field = verify_data.get("token")
        token_str = ""
        if isinstance(token_field, dict):
            token_str = str(token_field.get("token") or "").strip()
        elif isinstance(token_field, str):
            token_str = token_field.strip()
        if not token_str:
            token_str = str(verify_data.get("game_token") or verify_data.get("stoken") or "").strip()

        combo_headers = self._build_combo_headers(cookie_header=cookie_header)

        combo_res: dict[str, Any] = {}
        web_login_error: MihoyoCloudApiError | None = None
        try:
            combo_res = self._api_call(
                "POST",
                "/combo/granter/login/webLogin",
                body={"app_id": int(self.app_id), "channel_id": int(self.channel_id)},
                base_url=self.sdk_base,
                include_auth=False,
                base_headers=combo_headers,
            )
        except MihoyoCloudApiError as exc:
            web_login_error = exc
            logger.debug(
                "combo/granter/login/webLogin failed during cookie bootstrap (retcode=%s); "
                "checking fallback to combo/granter/login/v2/login",
                exc.retcode,
            )

        if (not combo_res.get("combo_token") or not combo_res.get("open_id")) and aid and token_str:
            v2_body = self._build_combo_v2_login_body(uid=aid, token=token_str)
            combo_res = self._api_call(
                "POST",
                "/combo/granter/login/v2/login",
                body=v2_body,
                base_url=self.sdk_base,
                include_auth=False,
                base_headers=combo_headers,
            )
        elif web_login_error is not None and (not combo_res.get("combo_token") or not combo_res.get("open_id")):
            raise web_login_error

        if not combo_res.get("combo_token") or not combo_res.get("open_id"):
            return {}

        return self._apply_combo_login_response(
            combo_res,
            aid=aid,
            channel_token=token_str,
            persist=persist,
        )

    def ensure_credentials(self, *, persist: bool = True) -> bool:
        """Ensure valid ``combo_token``/``open_id`` exist, bootstrapping from Chromium cookies if needed."""
        if self.has_credentials():
            return True
        self.bootstrap_from_browser_cookies(persist=persist)
        return self.has_credentials()

    # ── Control Plane Endpoints ─────────────────────────────────────────────

    def login(self) -> dict[str, Any]:
        """``POST /gamer/api/login``."""
        return self._api_call("POST", "/gamer/api/login", body={})

    def claim_reward_notifications(self) -> int:
        """Auto-ACK unread popup free-playtime rewards (type=2, func_type=9, e.g. 600m version / 15m daily).

        Non-fatal helper; returns total claimed free minutes (0 when none found or API unavailable).
        """
        claimed_minutes = 0
        try:
            data = self._api_call(
                "GET",
                "/gamer/api/listNotifications?status=NotificationStatusUnread&type=NotificationTypePopup&is_sort=true",
            )
        except Exception as exc:
            logger.debug("listNotifications skipped: %s", exc)
            return 0
        items = data.get("list") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return 0
        for item in items:
            if not isinstance(item, dict):
                continue
            notif_id = str(item.get("id") or "").strip()
            if (
                not notif_id
                or item.get("status") != "NotificationStatusUnread"
                or item.get("type") != "NotificationTypePopup"
            ):
                continue
            try:
                msg_obj = json.loads(str(item.get("msg") or ""))
            except (TypeError, ValueError):
                continue
            if not isinstance(msg_obj, dict):
                continue
            num = _safe_int(msg_obj.get("num"), 0) or 0
            msg_type = _safe_int(msg_obj.get("type"))
            func_type = _safe_int(msg_obj.get("func_type"))
            if msg_type == 2 and func_type == 9 and num > 0:
                try:
                    self._api_call("POST", "/gamer/api/ackNotification", body={"id": notif_id})
                    claimed_minutes += num
                    logger.info(
                        "已自动领取云·星穹铁道免费时长通知: +%d分钟 (id=%s, msg=%s)",
                        num,
                        notif_id,
                        str(msg_obj.get("msg") or ""),
                    )
                except Exception as exc:
                    logger.debug("ackNotification(%s) failed: %s", notif_id, exc)
        return claimed_minutes

    @staticmethod
    def parse_queue_estimate(verify_data: dict[str, Any] | None) -> dict[str, Any]:
        """Extract normal & coin priority queue estimates from ``preDispatchVerify`` response."""
        if not isinstance(verify_data, dict):
            return {}

        def _extract(q: Any) -> dict[str, Any] | None:
            if not isinstance(q, dict):
                return None
            return {
                "queue_type": q.get("queue_type"),
                "queue_length": q.get("queue_length") if q.get("queue_length") is not None else q.get("queue_len"),
                "queue_rank": q.get("queue_rank"),
                "branch_queue_len": q.get("branch_queue_len"),
                "waiting_time_min": q.get("waiting_time_min"),
                "query_interval": q.get("query_interval"),
            }

        out: dict[str, Any] = {}
        normal = _extract(verify_data.get("queue_info"))
        coin = _extract(verify_data.get("prior_queue_info"))
        if normal is not None:
            out["normal"] = normal
        if coin is not None:
            out["coin"] = coin
        return out

    def get_wallet(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """``GET /wallet/wallet/get`` -> returns ``(raw_wallet_data, cloud_quota)``."""
        data = self._api_call("GET", "/wallet/wallet/get")
        quota = parse_wallet_response_to_cloud_quota(data)
        self.last_wallet = data
        self.last_cloud_quota = quota
        return data, quota

    def status_check(self) -> dict[str, Any]:
        """``POST /dispatcher/api/statusCheck``."""
        return self._api_call("POST", "/dispatcher/api/statusCheck", body={"biz_key": self.game_biz})

    def list_ping_server(self) -> list[PingServerInfo]:
        """``POST /dispatcher/api/listPingServer`` matching live ``sr web.js`` ``ee()``."""
        try:
            platform = int(self.client_type)
        except (TypeError, ValueError):
            platform = int(DEFAULT_SR_CLIENT_TYPE)
        data = self._api_call(
            "POST",
            "/dispatcher/api/listPingServer",
            body={
                "biz_key": self.game_biz,
                "ext_data": json.dumps({"platform": platform}, ensure_ascii=False, separators=(",", ":")),
            },
        )
        return self.parse_ping_servers_response(data)

    @staticmethod
    def parse_ping_servers_response(data: dict[str, Any] | None) -> list[PingServerInfo]:
        """Extract ``PingServerInfo`` list from ``sdk_param`` protobuf or JSON ``ping_svr`` array."""
        if not isinstance(data, dict):
            return []
        sdk_param = data.get("sdk_param")
        if isinstance(sdk_param, str) and sdk_param.strip():
            try:
                decoded = decode_list_ping_svr_rsp(sdk_param)
                if decoded:
                    return decoded
            except Exception as exc:
                logger.debug("Failed decoding listPingServer sdk_param protobuf: %s", exc)

        raw_list = data.get("ping_svr") or data.get("ping_svr_infos") or data.get("list")
        if not isinstance(raw_list, list):
            return []
        items: list[PingServerInfo] = []
        for entry in raw_list:
            if not isinstance(entry, dict):
                continue
            info = PingServerInfo(
                ping_server_id=int(_safe_int(entry.get("ping_server_id"), 0) or 0),
                addr=str(entry.get("addr") or ""),
                display_name=str(entry.get("display_name") or ""),
                region_id=str(entry.get("region_id") or ""),
                province_id=int(_safe_int(entry.get("province_id"), 0) or 0),
                isp_type=int(_safe_int(entry.get("isp_type"), 0) or 0),
                node_id=str(entry.get("node_id") or ""),
                wss_url=str(entry.get("wss_url") or ""),
                is_ipv6=bool(entry.get("is_ipv6", False)),
            )
            if info.node_id or info.ping_server_id or info.wss_url:
                items.append(info)
        return items

    def measure_ping_servers(
        self,
        ping_servers: list[PingServerInfo],
        *,
        measure_rtt: bool | None = None,
        fallback_rtt_ms: int = 20,
        timeout: float = 1.5,
    ) -> dict[int, int]:
        """Measure RTT for each ping server concurrently; defaults to offline fallback under mock http_requester."""
        if not ping_servers:
            return {}
        do_measure = (self._http_requester is None) if measure_rtt is None else bool(measure_rtt)
        if not do_measure:
            return {s.ping_server_id: int(fallback_rtt_ms) for s in ping_servers}

        results: dict[int, int] = {}
        max_workers = min(8, max(1, len(ping_servers)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            fut_map = {
                pool.submit(
                    measure_ping_server_rtt_ms,
                    svr,
                    fallback_rtt_ms=fallback_rtt_ms,
                    timeout=timeout,
                ): svr.ping_server_id
                for svr in ping_servers
            }
            for fut, svr_id in fut_map.items():
                try:
                    results[svr_id] = int(fut.result(timeout=timeout + 1.0))
                except Exception:
                    results[svr_id] = int(fallback_rtt_ms)
        return results

    @staticmethod
    def select_fallback_node_from_ping_servers(
        ping_servers: list[PingServerInfo],
        rtt_by_server_id: dict[int, int] | None = None,
        *,
        default_rtt_ms: int = 20,
    ) -> dict[str, Any] | None:
        """Select lowest-RTT ping server with non-empty ``node_id`` when ``getNodesInfo`` fails or returns empty."""
        candidates = [s for s in ping_servers if str(s.node_id or "").strip()]
        if not candidates:
            return None

        def _rtt(s: PingServerInfo) -> int:
            if rtt_by_server_id is not None and s.ping_server_id in rtt_by_server_id and rtt_by_server_id[s.ping_server_id] >= 0:
                return int(rtt_by_server_id[s.ping_server_id])
            return int(default_rtt_ms)

        best = min(candidates, key=_rtt)
        best_node_id = str(best.node_id).strip()
        region_ids: list[str] = []
        for s in ping_servers:
            if str(s.node_id or "").strip() == best_node_id:
                rid = str(s.region_id or "").strip()
                if rid and rid not in region_ids:
                    region_ids.append(rid)
        return {
            "node_id": best_node_id,
            "region_ids": region_ids,
            "rtt": _rtt(best),
        }

    def get_nodes_info(
        self,
        nodes: str | dict[str, Any] | None = None,
        *,
        speed_client_type: int = DEFAULT_SR_SPEED_CLIENT_TYPE,
    ) -> list[dict[str, Any]]:
        """``POST /dispatcher/api/getNodesInfo`` (live ``mod 50757`` sends ``node`` as ``""`` or JSON ping string)."""
        if nodes is None:
            node_str = ""
        elif isinstance(nodes, str):
            node_str = nodes
        elif isinstance(nodes, dict):
            node_str = json.dumps(nodes, ensure_ascii=False, separators=(",", ":"))
        else:
            node_str = ""
        data = self._api_call(
            "POST",
            "/dispatcher/api/getNodesInfo",
            body={
                "biz_key": self.game_biz,
                "node": node_str,
                "speed_client_type": int(speed_client_type),
            },
        )
        raw_nodes = data.get("nodes")
        return [n for n in raw_nodes if isinstance(n, dict)] if isinstance(raw_nodes, list) else []

    @staticmethod
    def select_best_node(nodes: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Select recommended node, falling back to lowest RTT or first available node."""
        if not nodes:
            return None
        for node in nodes:
            if node.get("recommend"):
                return node
        with_rtt = [n for n in nodes if isinstance(n.get("rtt"), (int, float)) and n["rtt"] >= 0]
        if with_rtt:
            return min(with_rtt, key=lambda n: float(n["rtt"]))
        return nodes[0]

    def pre_dispatch_verify(
        self,
        node_id: str,
        regions: list[Any] | None = None,
    ) -> dict[str, Any]:
        """HMAC-signed ``POST /dispatcher/api/preDispatchVerify`` (signed with dispatcher ``appEnv.appKey``)."""
        region_list = list(regions or [])
        sign_payload: dict[str, Any] = {
            "biz_key": self.game_biz,
            "node_id": str(node_id),
        }
        if region_list:
            sign_payload["regions"] = json.dumps(region_list, ensure_ascii=False, separators=(",", ":"))
        body: dict[str, Any] = {
            "biz_key": self.game_biz,
            "node_id": str(node_id),
            "regions": region_list,
            "sign": sign_mihoyo_hmac(sign_payload, app_key=self.dispatcher_app_key),
        }
        return self._api_call("POST", "/dispatcher/api/preDispatchVerify", body=body)

    def _build_device_info_payload(self) -> dict[str, Any]:
        """Build ``hkrpg_cn`` device info object matching live ``web.js`` ``s()`` for ``user_data.di``."""
        cpu_count = os.cpu_count() or 4
        return {
            "operationSystem": self.sys_version,
            "deviceModel": "unknown",
            "processorCount": cpu_count,
            "processorFrequency": cpu_count,
            "processorType": "unknown",
            "systemMemorySize": 8,
            "DeviceSoC": "unknown",
            "serial_number": f"{self.device_id}_{self.aid or self.open_id}",
        }

    @staticmethod
    def _normalize_queue_type(queue_type: str | int | None) -> str:
        """Normalize ``queue_type`` to live ``web.js`` string enum: ``""`` (NORMAL) or ``"coin"`` (COIN)."""
        if queue_type is None or queue_type == "" or queue_type == 0:
            return ""
        if isinstance(queue_type, int):
            return "coin" if queue_type == 1 else ""
        norm = str(queue_type).strip().lower()
        if norm in ("coin", "1", "paid", "prior"):
            return "coin"
        if norm in ("", "0", "normal", "free"):
            return ""
        return norm

    @staticmethod
    def _normalize_game_lang(lang: str | None) -> str:
        """Normalize ``user_data.lang`` to live ``sr_web.js`` mod 51117 casing (e.g. ``"zh-CN"``)."""
        raw = str(lang or "").strip()
        if not raw:
            return "zh-CN"
        low = raw.lower()
        lang_map = {
            "zh": "zh-CN",
            "zh-cn": "zh-CN",
            "zh_cn": "zh-CN",
            "zh-tw": "zh-TW",
            "zh_tw": "zh-TW",
            "en": "en-US",
            "en-us": "en-US",
            "ja": "ja-JP",
            "ja-jp": "ja-JP",
            "ko": "ko-KR",
            "ko-kr": "ko-KR",
        }
        return lang_map.get(low, raw)

    def paas_dispatch(
        self,
        node_id: str,
        *,
        regions: list[Any] | None = None,
        resolution: str = "1920x1080",
        fps: int = 30,
        codec_type: int = 1,
        bit_rate: int = DEFAULT_SR_BIT_RATE,
        lang: str = "zh-CN",
        env: str = "2",
        ext_data: str = "",
        queue_type: str | int = "",
        queue_switch: bool = False,
        cmd_line: str = "",
        hint: Any = None,
        net_state: int = DEFAULT_SR_NET_STATE,
        dpi: int = 96,
        device_info: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """HMAC-signed ``POST /dispatcher/api/paasDispatch`` matching live ``web.js`` (mod 50757 + mod 37598)."""
        region_list = list(regions or [])
        parts = str(resolution or "1920x1080").lower().split("x", 1)
        try:
            width_int = int(parts[0]) if parts and parts[0] else 1920
            height_int = int(parts[1]) if len(parts) > 1 and parts[1] else 1080
        except ValueError:
            width_int, height_int = 1920, 1080

        norm_lang = self._normalize_game_lang(lang)
        di_obj = dict(device_info) if isinstance(device_info, dict) else self._build_device_info_payload()
        di_b64 = base64.b64encode(
            json.dumps(di_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        user_data_str = json.dumps(
            {
                "dpi": int(dpi),
                "w": width_int,
                "h": height_int,
                "lang": norm_lang,
                "di": di_b64,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        eff_queue_type = self._normalize_queue_type(queue_type)

        sign_payload: dict[str, Any] = {
            "bit_rate": int(bit_rate),
            "biz_key": self.game_biz,
            "cmd_line": str(cmd_line),
            "codec_type": int(codec_type),
            "env": str(env),
            "ext_data": str(ext_data),
            "fps": int(fps),
            "node_id": str(node_id),
            "resolution": str(resolution),
            "user_data": user_data_str,
        }
        if region_list:
            sign_payload["regions"] = json.dumps(region_list, ensure_ascii=False, separators=(",", ":"))
        sig = sign_mihoyo_hmac(sign_payload, app_key=self.dispatcher_app_key)
        body: dict[str, Any] = {
            "hint": hint,
            "net_state": int(net_state),
            "queue_type": eff_queue_type,
            "sign": sig,
            "using_new_cmd_line": True,
            "queue_switch": bool(queue_switch),
            "bit_rate": int(bit_rate),
            "biz_key": self.game_biz,
            "cmd_line": str(cmd_line),
            "codec_type": int(codec_type),
            "env": str(env),
            "ext_data": str(ext_data),
            "fps": int(fps),
            "node_id": str(node_id),
            "resolution": str(resolution),
            "user_data": user_data_str,
            "regions": region_list,
        }
        return self._api_call("POST", "/dispatcher/api/paasDispatch", body=body)

    def get_dispatch_ticket_info(self, ticket: str) -> dict[str, Any]:
        """HMAC-signed ``POST /dispatcher/api/getDispatchTicketInfo``."""
        sign_payload = {"biz_key": self.game_biz, "ticket": str(ticket)}
        body = {
            **sign_payload,
            "sign": sign_mihoyo_hmac(sign_payload, app_key=self.dispatcher_app_key),
        }
        return self._api_call("POST", "/dispatcher/api/getDispatchTicketInfo", body=body)

    def ack_dispatch_ticket(self, ticket: str) -> dict[str, Any]:
        """HMAC-signed ``POST /dispatcher/api/ackDispatchTicket``."""
        sign_payload = {"biz_key": self.game_biz, "ticket": str(ticket)}
        body = {
            **sign_payload,
            "sign": sign_mihoyo_hmac(sign_payload, app_key=self.dispatcher_app_key),
        }
        return self._api_call("POST", "/dispatcher/api/ackDispatchTicket", body=body)

    def leave_dispatch_queue(self, ticket: str = "", *, leave_type: int = 0) -> dict[str, Any]:
        """HMAC-signed ``POST /dispatcher/api/leaveDispatchQueue``."""
        eff_ticket = str(ticket or self.active_ticket or "")
        if not eff_ticket:
            return {}
        sign_payload = {"biz_key": self.game_biz, "ticket": eff_ticket}
        body = {
            **sign_payload,
            "sign": sign_mihoyo_hmac(sign_payload, app_key=self.dispatcher_app_key),
            "leave_type": int(leave_type),
        }
        try:
            return self._api_call(
                "POST",
                "/dispatcher/api/leaveDispatchQueue",
                body=body,
            )
        finally:
            if eff_ticket == self.active_ticket:
                self.active_ticket = ""

    def dispatch_and_wait(
        self,
        *,
        resolution: str = "1920x1080",
        fps: int = 30,
        codec_type: int = 1,
        lang: str = "zh-CN",
        use_paid_time: bool = False,
        max_queue_seconds: float = 3600.0,
        poll_interval: float = 5.0,
        stop_check: Callable[[], None] | None = None,
        on_quota: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[SdkStartGameParams, dict[str, Any]]:
        """Execute full login -> wallet -> status -> nodes -> preVerify -> dispatch -> queue -> ack flow."""
        if stop_check:
            stop_check()
        if not self.has_credentials():
            self.bootstrap_from_browser_cookies(persist=True)
        try:
            self.login()
        except MihoyoCloudApiError as exc:
            if exc.retcode == -100 and self.bootstrap_from_browser_cookies(persist=True):
                self.login()
            else:
                raise

        if stop_check:
            stop_check()
        self.claim_reward_notifications()

        if stop_check:
            stop_check()
        _, quota = self.get_wallet()
        if on_quota is not None:
            on_quota(quota)
        if quota.get("exhausted") is True:
            raise CloudGameZeroDurationError(NO_PLAYTIME_ERROR_MESSAGE)

        if stop_check:
            stop_check()
        self.status_check()

        ping_servers: list[PingServerInfo] = []
        rtt_by_server_id: dict[int, int] = {}
        node_payload: dict[str, Any] | str = ""
        try:
            ping_servers = self.list_ping_server()
            if ping_servers:
                rtt_by_server_id = self.measure_ping_servers(ping_servers)
                node_payload = build_nodes_info_ping_payload(
                    ping_servers,
                    rtt_by_server_id=rtt_by_server_id,
                    bandwidth=50,
                    default_rtt_ms=20,
                )
        except Exception as exc:
            logger.debug("listPingServer non-fatal failure, proceeding to getNodesInfo: %s", exc)

        best: dict[str, Any] | None = None
        try:
            nodes = self.get_nodes_info(node_payload)
            best = self.select_best_node(nodes)
        except Exception as exc:
            logger.warning("getNodesInfo failed (%s), falling back to listPingServer node", exc)

        if not best or not str(best.get("node_id") or "").strip():
            best = self.select_fallback_node_from_ping_servers(ping_servers, rtt_by_server_id)

        node_id = str((best or {}).get("node_id") or "")
        regions = list((best or {}).get("region_ids") or [])

        if stop_check:
            stop_check()
        verify_data = self.pre_dispatch_verify(node_id=node_id, regions=regions)
        if verify_data.get("maintenance_info"):
            raise NativeStreamError(f"云·星穹铁道维护中: {verify_data.get('maintenance_info')}")
        self.last_queue_estimate = self.parse_queue_estimate(verify_data)
        if self.last_queue_estimate:
            n_est = self.last_queue_estimate.get("normal") or {}
            c_est = self.last_queue_estimate.get("coin") or {}
            logger.info(
                "云·星穹铁道队列预估: 普通队列人数=%s/预计%s分钟, 星云币优先队列人数=%s/预计%s分钟",
                n_est.get("queue_length", "?"),
                n_est.get("waiting_time_min", "?"),
                c_est.get("queue_length", "?"),
                c_est.get("waiting_time_min", "?"),
            )

        # queue_type: "coin" = paid/priority queue when enabled and user has paid minutes; "" = standard
        has_paid = bool((quota.get("paid_minutes") or 0) > 0)
        queue_type = "coin" if (use_paid_time and has_paid) else ""

        if stop_check:
            stop_check()
        dispatch_data = self.paas_dispatch(
            node_id=node_id,
            regions=regions,
            resolution=resolution,
            fps=fps,
            codec_type=codec_type,
            bit_rate=resolve_native_bit_rate(),
            lang=lang,
            queue_type=queue_type,
        )

        result_code = str(dispatch_data.get("result_code") or "").upper()
        finish_result: dict[str, Any] = {}

        if result_code == "FINISHED" or (not result_code and isinstance(dispatch_data.get("finish_result"), dict)):
            finish_result = dispatch_data.get("finish_result") or {}
        elif result_code == "QUEUED":
            queue_info = dispatch_data.get("queue_info") if isinstance(dispatch_data.get("queue_info"), dict) else {}
            ticket = str(dispatch_data.get("ticket") or queue_info.get("ticket") or "")
            if not ticket:
                raise NativeStreamError(f"paasDispatch returned QUEUED without ticket: {dispatch_data}")
            self.active_ticket = ticket
            interval = float(queue_info.get("query_interval") or poll_interval or 5.0)
            interval = max(0.05, min(interval, 30.0))
            deadline = time.monotonic() + max(1.0, float(max_queue_seconds))
            try:
                while True:
                    if stop_check:
                        stop_check()
                    if time.monotonic() >= deadline:
                        try:
                            self.leave_dispatch_queue(ticket)
                        except Exception:
                            pass
                        raise CloudGameQueueTimeoutError(
                            f"云游戏原生排队超时（超过 {int(max_queue_seconds)} 秒）"
                        )
                    info = self.get_dispatch_ticket_info(ticket)
                    t_status = str(info.get("ticket_status") or "").upper()
                    if t_status == "SUCCESS":
                        finish_result = info.get("finish_result") or {}
                        self.ack_dispatch_ticket(ticket)
                        self.active_ticket = ""
                        break
                    if t_status in ("FAILED", "GAME_MAINTENANCE", "OP_KICK_OUT", "DEVICE_CONFLICT", "TIMEOUT"):
                        self.active_ticket = ""
                        raise NativeStreamError(f"云游戏排队失败: ticket_status={t_status}")
                    next_interval = float(
                        (info.get("queue_info") or {}).get("query_interval")
                        if isinstance(info.get("queue_info"), dict)
                        else interval
                    )
                    time.sleep(max(0.05, min(next_interval or interval, 30.0)))
            except BaseException:
                if self.active_ticket:
                    try:
                        self.leave_dispatch_queue(self.active_ticket)
                    except Exception:
                        pass
                raise
        elif result_code == "MAINTENANCE":
            raise NativeStreamError("云·星穹铁道维护中")
        else:
            raise NativeStreamError(f"云游戏调度失败: result_code={result_code or 'UNKNOWN'} ({dispatch_data})")

        raw_sdk_param = finish_result.get("sdk_param") if isinstance(finish_result, dict) else None
        if not raw_sdk_param:
            raise NativeStreamError(f"paasDispatch 响应缺少 finish_result.sdk_param: {finish_result}")
        sdk_params = decode_sdk_start_game_params(raw_sdk_param)
        return sdk_params, quota

    # ── Optional Pure-HTTP Passport Web QR Login (Zero-Chromium) ────────────

    def _build_passport_qr_headers(self, *, lifecycle_id: str, cookie_header: str = "") -> dict[str, str]:
        headers = {
            "User-Agent": DEFAULT_SR_USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Origin": "https://user.mihoyo.com",
            "Referer": "https://user.mihoyo.com/",
            "x-rpc-app_id": self.passport_app_id,
            "x-rpc-client_type": DEFAULT_SR_PASSPORT_CLIENT_TYPE,
            "x-rpc-device_id": self.device_id,
            "x-rpc-device_fp": self.device_fp,
            "x-rpc-device_model": "Chrome%20131.0.0.0",
            "x-rpc-device_name": "Chrome",
            "x-rpc-device_os": "Windows%2010%2064-bit",
            "x-rpc-game_biz": self.game_biz,
            "x-rpc-language": "zh-cn",
            "x-rpc-lifecycle_id": lifecycle_id,
            "x-rpc-sdk_version": DEFAULT_SR_PASSPORT_SDK_VERSION,
        }
        if cookie_header:
            headers["Cookie"] = cookie_header
        return headers

    @staticmethod
    def render_qr_png(qr_url: str) -> bytes:
        """Render a QR code URL into PNG bytes using ``qrcode`` + ``Pillow``."""
        import qrcode

        qr = qrcode.QRCode(border=2, box_size=10)
        qr.add_data(qr_url)
        qr.make(fit=True)
        buf = io.BytesIO()
        qr.make_image(fill_color="black", back_color="white").save(buf, format="PNG")
        return buf.getvalue()

    def passport_qr_create(self) -> dict[str, Any]:
        """Create a pure-HTTP miHoYo Passport Web QR login ticket & PNG (no Chromium)."""
        if not self.device_id:
            self.device_id = str(uuid.uuid4())
        if not self.device_fp:
            self.device_fp = secrets.token_hex(7)[:13]
        lifecycle_id = secrets.token_hex(5)
        bootstrap_cookies = {
            "_MHYUUID": self.device_id,
            "DEVICEFP": self.device_fp,
            "MIHOYO_LOGIN_PLATFORM_LIFECYCLE_ID": lifecycle_id,
        }
        headers = self._build_passport_qr_headers(
            lifecycle_id=lifecycle_id,
            cookie_header=format_cookie_header(bootstrap_cookies),
        )
        data = self._api_call(
            "POST",
            "/account/ma-cn-passport/web/createQRLogin",
            body={},
            base_url=self.passport_api_base,
            include_auth=False,
            base_headers=headers,
        )
        qr_url = str(data.get("url") or "").strip()
        ticket = str(data.get("ticket") or "").strip()
        if not qr_url or not ticket:
            raise NativeStreamError(f"createQRLogin missing url/ticket: {data}")
        if self._last_response_cookies:
            bootstrap_cookies.update(self._last_response_cookies)
        png_bytes = b""
        try:
            png_bytes = self.render_qr_png(qr_url)
        except Exception as exc:
            logger.warning("render_qr_png failed: %s", exc)
        self._qr_ticket = ticket
        self._qr_url = qr_url
        self._qr_lifecycle_id = lifecycle_id
        self._qr_cookies = bootstrap_cookies
        self._qr_png = png_bytes
        self._qr_status = "Created"
        self._qr_created_at = time.time()
        return {
            "url": qr_url,
            "ticket": ticket,
            "status": "Created",
            "png_bytes": png_bytes,
        }

    def passport_qr_poll(self, *, persist: bool = True) -> dict[str, Any]:
        """Poll Passport Web QR status; on ``Confirmed``, bootstrap combo credentials & persist."""
        if not self._qr_ticket:
            return {"status": "None", "logged_in": False}
        headers = self._build_passport_qr_headers(
            lifecycle_id=self._qr_lifecycle_id or secrets.token_hex(5),
            cookie_header=format_cookie_header(self._qr_cookies),
        )
        data = self._api_call(
            "POST",
            "/account/ma-cn-passport/web/queryQRLoginStatus",
            body={"ticket": self._qr_ticket},
            base_url=self.passport_api_base,
            include_auth=False,
            base_headers=headers,
        )
        if self._last_response_cookies:
            self._qr_cookies.update(self._last_response_cookies)
        status = str(data.get("status") or "Created")
        self._qr_status = status
        if status == "Confirmed":
            self.bootstrap_from_browser_cookies(cookies=dict(self._qr_cookies), persist=persist)
            if self.has_credentials():
                try:
                    self.login()
                    self.claim_reward_notifications()
                    self.get_wallet()
                except Exception as exc:
                    logger.debug("Post-QR login wallet refresh failed: %s", exc)
            self._qr_ticket = ""
            return {
                "status": "Confirmed",
                "logged_in": self.has_credentials(),
                "aid": self.aid or self.open_id,
                "cloud_quota": dict(self.last_cloud_quota),
            }
        return {"status": status, "logged_in": False}

    def verify_native_login(self) -> tuple[bool, dict[str, Any]]:
        """Check whether persisted native credentials or passport/Chromium cookies are currently valid."""
        try:
            if not self.has_credentials():
                self.bootstrap_from_browser_cookies(persist=True)
            if not self.has_credentials():
                return False, make_empty_cloud_quota(supported=True)
            try:
                self.login()
            except MihoyoCloudApiError as exc:
                if exc.retcode == -100 and self.bootstrap_from_browser_cookies(persist=True):
                    self.login()
                else:
                    return False, make_empty_cloud_quota(supported=True)
            self.claim_reward_notifications()
            _, quota = self.get_wallet()
            return True, quota
        except Exception as exc:
            logger.debug("verify_native_login failed: %s", exc)
            return False, make_empty_cloud_quota(supported=True)

    def qr_login_fetch(self) -> dict[str, Any]:
        """``POST /combo/panda/qrcode/fetch`` -> returns ``{"url", "ticket"}``."""
        data = self._api_call(
            "POST",
            "/combo/panda/qrcode/fetch",
            body={"app_id": self.app_id, "device": self.device_id},
            base_url=self.sdk_base,
            include_auth=False,
        )
        qr_url = str(data.get("url") or "")
        parsed = urllib.parse.parse_qs(urllib.parse.urlparse(qr_url).query)
        ticket = (parsed.get("ticket") or [""])[0]
        return {"url": qr_url, "ticket": ticket, "raw": data}

    def qr_login_query(self, ticket: str) -> dict[str, Any]:
        """``POST /combo/panda/qrcode/query`` -> returns ``{"stat", "payload", "raw"}``."""
        data = self._api_call(
            "POST",
            "/combo/panda/qrcode/query",
            body={"app_id": self.app_id, "device": self.device_id, "ticket": str(ticket)},
            base_url=self.sdk_base,
            include_auth=False,
        )
        stat = str(data.get("stat") or "Init")
        payload_obj = data.get("payload") if isinstance(data.get("payload"), dict) else {}
        parsed_raw: dict[str, Any] = {}
        raw_str = payload_obj.get("raw")
        if isinstance(raw_str, str) and raw_str.strip():
            try:
                loaded = json.loads(raw_str)
                if isinstance(loaded, dict):
                    parsed_raw = loaded
            except json.JSONDecodeError:
                pass
        return {"stat": stat, "payload": parsed_raw, "raw": data}

    def qr_login_exchange(self, *, uid: str, token: str, persist: bool = True) -> dict[str, Any]:
        """Exchange confirmed QR ``(uid, token)`` for ``combo_token`` via ``combo/granter/login/v2/login``."""
        body = self._build_combo_v2_login_body(uid=str(uid), token=str(token))
        res = self._api_call(
            "POST",
            "/combo/granter/login/v2/login",
            body=body,
            base_url=self.sdk_base,
            include_auth=False,
            base_headers=self._build_combo_headers(),
        )
        return self._apply_combo_login_response(
            res,
            aid=str(uid),
            channel_token=str(token),
            persist=persist,
        )


# ── CGMF Binary Video Frame Parser ──────────────────────────────────────────


def parse_cgmf_frame(packet: bytes | bytearray) -> tuple[int, int, int, int, bytes]:
    """Unpack a ``CGMF`` binary frame: ``[4B magic][4B w LE][4B h LE][4B seq LE][4B fmt LE][BGR24]``."""
    if not isinstance(packet, (bytes, bytearray)):
        raise ValueError(f"Expected bytes for CGMF frame, got {type(packet).__name__}")
    raw = bytes(packet)
    if len(raw) < CGMF_HEADER_SIZE:
        raise ValueError(f"CGMF packet too short: {len(raw)} < {CGMF_HEADER_SIZE}")
    magic = raw[:4]
    if magic not in (CGMF_MAGIC_BE, CGMF_MAGIC_LE):
        raise ValueError(f"Invalid CGMF magic: {magic!r}")
    width, height, seq, fmt = struct.unpack_from("<IIII", raw, 4)
    payload = raw[CGMF_HEADER_SIZE:]
    if fmt == CGMF_FORMAT_BGR24:
        expected = width * height * 3
        if width <= 0 or height <= 0 or len(payload) < expected:
            raise ValueError(
                f"Truncated CGMF BGR24 payload: expected {expected} bytes for {width}x{height}, got {len(payload)}"
            )
        payload = payload[:expected]
    return width, height, seq, fmt, payload


def build_cgmf_frame(width: int, height: int, seq: int, bgr_bytes: bytes, fmt: int = CGMF_FORMAT_BGR24) -> bytes:
    """Pack a ``CGMF`` binary frame (helper for tests & tooling)."""
    header = CGMF_MAGIC_BE + struct.pack("<IIII", int(width), int(height), int(seq), int(fmt))
    return header + bytes(bgr_bytes)


# ── cgm-webrtc Sidecar Client ───────────────────────────────────────────────


class NativeStreamClient:
    """Client for CloudGameManager's Go ``cgm-webrtc`` native WebRTC sidecar."""

    def __init__(
        self,
        sidecar_url: str,
        token: str = "",
        *,
        width: int = 1920,
        height: int = 1080,
        timeout: float = 10.0,
        use_ws_video: bool = False,
    ):
        base = (sidecar_url or "").strip().rstrip("/")
        if base and "://" not in base:
            base = f"http://{base}"
        self.sidecar_url = base
        self.token = (token or "").strip()
        self.width = int(width or 1920)
        self.height = int(height or 1080)
        self.timeout = max(0.5, float(timeout))
        self.use_ws_video = bool(use_ws_video)

        self._lock = threading.RLock()
        self.session_id: str = ""
        self.state: str = "idle"
        self._last_seq: int = 0
        self._last_width: int = self.width
        self._last_height: int = self.height
        self._ws_video: Any = None
        self._opener = _build_urllib_opener(self.sidecar_url or "http://127.0.0.1")

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if extra:
            headers.update(extra)
        return headers

    def _ws_url(self, path: str) -> str:
        parsed = urllib.parse.urlparse(self.sidecar_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        base = f"{scheme}://{parsed.netloc}{path}"
        if self.token:
            sep = "&" if "?" in base else "?"
            base = f"{base}{sep}token={urllib.parse.quote(self.token, safe='')}"
        return base

    def _http_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        url = f"{self.sidecar_url}{path}"
        headers = self._auth_headers({"Accept": "application/json"})
        data_bytes: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
        with self._opener.open(req, timeout=timeout or self.timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if not raw.strip():
                return {}
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"data": parsed}

    def health(self, *, timeout: float = 2.0) -> dict[str, Any] | None:
        return probe_sidecar_health(self.sidecar_url, token=self.token, timeout=timeout)

    def start_mihoyo_session(
        self,
        sdk_params: SdkStartGameParams | dict[str, Any],
        *,
        account_tag: str = "default",
        game_id: str = "m7a",
        width: int | None = None,
        height: int | None = None,
        enable_audio: bool = False,
        combo_login_result: dict[str, Any] | None = None,
        aid: str = "",
        sdk_version: str = DEFAULT_SR_CG_SDK_VERSION,
        terminal_type: int = DEFAULT_SR_TERMINAL_TYPE,
        device_id: str = "",
        app_id: str = "",
        channel_id: str = "",
        open_id: str = "",
        combo_token: str = "",
        auto_accept_agreement: bool = True,
        cloud_data_path: str = "",
        auto_enable_battle: bool = False,
        bitrate_multiplier: float | None = None,
    ) -> dict[str, Any]:
        """Call ``POST /api/sessions`` to start a miHoYo Cloud WebRTC session."""
        if isinstance(sdk_params, SdkStartGameParams):
            mihoyo_cfg = sdk_params.to_sidecar_mihoyo_payload(
                combo_login_result=combo_login_result,
                aid=aid,
                sdk_version=sdk_version,
                terminal_type=terminal_type,
                device_id=device_id,
                app_id=app_id,
                channel_id=channel_id,
                open_id=open_id,
                combo_token=combo_token,
                auto_accept_agreement=auto_accept_agreement,
                cloud_data_path=cloud_data_path,
                auto_enable_battle=auto_enable_battle,
                bitrate_multiplier=bitrate_multiplier,
            )
        elif isinstance(sdk_params, dict):
            mihoyo_cfg = dict(sdk_params)
            if combo_login_result is not None and "combo_login_result" not in mihoyo_cfg:
                mihoyo_cfg["combo_login_result"] = dict(combo_login_result)
            combo_dict = mihoyo_cfg.get("combo_login_result")
            combo_map = combo_dict if isinstance(combo_dict, dict) else {}
            eff_open_id = str(open_id or mihoyo_cfg.get("open_id") or combo_map.get("open_id") or "")
            eff_aid = str(aid or mihoyo_cfg.get("aid") or combo_map.get("aid") or eff_open_id or "")
            mihoyo_cfg.setdefault("aid", eff_aid)
            mihoyo_cfg.setdefault("sdk_version", str(sdk_version or DEFAULT_SR_CG_SDK_VERSION))
            mihoyo_cfg.setdefault(
                "terminal_type", int(terminal_type if terminal_type is not None else DEFAULT_SR_TERMINAL_TYPE)
            )
            eff_device_id = str(device_id or combo_map.get("device_id") or "")
            eff_app_id = str(app_id or combo_map.get("app_id") or "")
            eff_channel_id = str(channel_id or combo_map.get("channel_id") or "")
            eff_combo_token = str(combo_token or combo_map.get("combo_token") or "")
            if eff_device_id:
                mihoyo_cfg.setdefault("device_id", eff_device_id)
            if eff_app_id:
                mihoyo_cfg.setdefault("app_id", eff_app_id)
            if eff_channel_id:
                mihoyo_cfg.setdefault("channel_id", eff_channel_id)
            if eff_open_id:
                mihoyo_cfg.setdefault("open_id", eff_open_id)
            if eff_combo_token:
                mihoyo_cfg.setdefault("combo_token", eff_combo_token)
            mihoyo_cfg.setdefault("auto_accept_agreement", bool(auto_accept_agreement))
            if cloud_data_path:
                mihoyo_cfg.setdefault("cloud_data_path", str(cloud_data_path))
            if auto_enable_battle:
                mihoyo_cfg.setdefault("auto_enable_battle", True)
            eff_mul = resolve_native_bitrate_multiplier(bitrate_multiplier)
            if eff_mul > 0:
                mihoyo_cfg.setdefault("bitrate_multiplier", eff_mul)
        else:
            raise TypeError("sdk_params must be SdkStartGameParams or dict")

        w = int(width or self.width)
        h = int(height or self.height)
        payload = {
            "game_id": str(game_id),
            "account_tag": sanitize_account_tag(account_tag),
            "protocol": "mihoyo",
            "width": w,
            "height": h,
            "enable_audio": bool(enable_audio),
            "mihoyo": mihoyo_cfg,
        }
        res = self._http_json("POST", "/api/sessions", body=payload)
        sid = str(res.get("session_id") or "")
        if not sid:
            raise NativeStreamError(f"cgm-webrtc POST /api/sessions returned no session_id: {res}")
        with self._lock:
            self.session_id = sid
            self.state = str(res.get("state") or "connecting")
            self.width = w
            self.height = h
            self._last_width = w
            self._last_height = h
            self._last_seq = 0
        return res

    def get_status(self) -> dict[str, Any]:
        """Call ``GET /api/sessions/{id}/status``."""
        sid = self.session_id
        if not sid:
            return {"session_id": "", "state": "idle"}
        res = self._http_json("GET", f"/api/sessions/{urllib.parse.quote(sid, safe='')}/status")
        with self._lock:
            if res.get("state"):
                self.state = str(res["state"])
            if res.get("width"):
                self._last_width = int(res["width"])
            if res.get("height"):
                self._last_height = int(res["height"])
        return res

    def is_connected(self) -> bool:
        return bool(self.session_id) and self.state not in ("idle", "ended", "error", "closed")

    def wait_streaming(
        self,
        *,
        timeout: float = 60.0,
        poll_interval: float = 0.5,
        stop_check: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Poll ``GET /api/sessions/{id}/status`` until ``state == 'streaming'``."""
        deadline = time.monotonic() + max(0.5, float(timeout))
        while True:
            if stop_check:
                stop_check()
            st = self.get_status()
            state = str(st.get("state") or "").lower()
            if state == "streaming":
                return st
            if state in ("ended", "error"):
                detail = st.get("last_error") or st.get("ended_reason") or state
                raise CloudGameDisconnectedError(f"原生云游戏会话中断: {detail}")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"等待原生云游戏视频流就绪超时 (last_state={state or 'unknown'})")
            time.sleep(max(0.05, float(poll_interval)))

    def _capture_bgr_ws_locked(self, *, min_seq: int = 0, timeout_ms: int = 2000) -> tuple[bytes, int, int, int] | None:
        """Pull a single CGMF BGR24 frame over ``WS /api/sessions/{id}/video``."""
        try:
            import websocket as ws_client  # websocket-client (already in requirements.txt)
        except ImportError:
            return None

        sid = self.session_id
        if not sid:
            return None
        ws_url = self._ws_url(f"/api/sessions/{urllib.parse.quote(sid, safe='')}/video")
        try:
            if self._ws_video is None or not getattr(self._ws_video, "connected", False):
                self._ws_video = ws_client.create_connection(
                    ws_url,
                    timeout=max(0.5, timeout_ms / 1000.0),
                    header=[f"Authorization: Bearer {self.token}"] if self.token else None,
                )
            self._ws_video.settimeout(max(0.2, timeout_ms / 1000.0))
            if min_seq > 0:
                self._ws_video.send(json.dumps({"op": "req", "min_seq": int(min_seq)}))
            else:
                self._ws_video.send("REQ")
            packet = self._ws_video.recv()
            if isinstance(packet, (bytes, bytearray)) and len(packet) >= CGMF_HEADER_SIZE:
                w, h, seq, fmt, bgr = parse_cgmf_frame(packet)
                if fmt == CGMF_FORMAT_BGR24:
                    self._last_width = w
                    self._last_height = h
                    self._last_seq = seq
                    return bgr, w, h, seq
        except Exception as exc:
            logger.debug("WS video frame pull failed (falling back to HTTP frame.bgr): %s", exc)
            self._close_ws_locked()
        return None

    def _close_ws_locked(self) -> None:
        ws = self._ws_video
        self._ws_video = None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def capture_bgr_raw(
        self,
        *,
        wait_seq: int = 0,
        timeout_ms: int = 2000,
    ) -> tuple[bytes, int, int, int] | None:
        """Fetch raw BGR24 bytes + ``(width, height, seq)`` via WS (if enabled) or ``GET /frame.bgr``."""
        with self._lock:
            sid = self.session_id
            if not sid:
                return None
            if self.use_ws_video:
                ws_res = self._capture_bgr_ws_locked(min_seq=wait_seq, timeout_ms=timeout_ms)
                if ws_res is not None:
                    return ws_res

        qs = urllib.parse.urlencode({"wait_seq": int(wait_seq), "timeout_ms": int(timeout_ms)})
        url = f"{self.sidecar_url}/api/sessions/{urllib.parse.quote(sid, safe='')}/frame.bgr?{qs}"
        req = urllib.request.Request(url, headers=self._auth_headers(), method="GET")
        req_timeout = max(self.timeout, (timeout_ms / 1000.0) + 2.0)
        try:
            with self._opener.open(req, timeout=req_timeout) as resp:
                status = getattr(resp, "status", 200)
                if status == 204:
                    return None
                raw = resp.read()
                if not raw:
                    return None
                hdrs = resp.headers
                w = int(hdrs.get("X-Frame-Width") or self._last_width or self.width)
                h = int(hdrs.get("X-Frame-Height") or self._last_height or self.height)
                seq = int(hdrs.get("X-Frame-Seq") or (self._last_seq + 1))
                expected = w * h * 3
                if len(raw) < expected:
                    logger.warning("Short BGR24 frame from sidecar: got %d bytes, need %d (%dx%d)", len(raw), expected, w, h)
                    return None
                with self._lock:
                    self._last_width = w
                    self._last_height = h
                    self._last_seq = seq
                return raw[:expected], w, h, seq
        except urllib.error.HTTPError as err:
            if err.code == 204:
                return None
            logger.debug("GET frame.bgr failed (HTTP %s): %s", err.code, err)
            return None
        except Exception as exc:
            logger.debug("GET frame.bgr failed: %s", exc)
            return None

    def capture_frame(self, *, wait_seq: int = 0, timeout_ms: int = 2000) -> Any:
        """Capture latest frame as a BGR24 ``numpy.ndarray`` of shape ``(H, W, 3)``."""
        raw_res = self.capture_bgr_raw(wait_seq=wait_seq, timeout_ms=timeout_ms)
        if raw_res is None:
            return None
        bgr_bytes, w, h, _ = raw_res
        import numpy as np

        return np.frombuffer(bgr_bytes, dtype=np.uint8).reshape((h, w, 3)).copy()

    def capture_pil_image(
        self,
        crop: tuple[float, float, float, float] = (0, 0, 1, 1),
        *,
        wait_seq: int = 0,
        timeout_ms: int = 2000,
    ) -> tuple[Any, tuple[int, int]] | None:
        """Capture frame as an RGB ``PIL.Image`` + ``(source_width, source_height)``."""
        raw_res = self.capture_bgr_raw(wait_seq=wait_seq, timeout_ms=timeout_ms)
        if raw_res is None:
            return None
        bgr_bytes, w, h, _ = raw_res
        from PIL import Image

        img = Image.frombytes("RGB", (w, h), bgr_bytes, "raw", "BGR")
        if crop != (0, 0, 1, 1):
            left = max(0, min(w - 1, int(w * crop[0])))
            top = max(0, min(h - 1, int(h * crop[1])))
            cw = max(1, min(w - left, int(w * crop[2])))
            ch = max(1, min(h - top, int(h * crop[3])))
            img = img.crop((left, top, left + cw, top + ch))
        return img, (w, h)

    def take_screenshot(
        self,
        crop: tuple[float, float, float, float] = (0, 0, 1, 1),
        *,
        wait_seq: int = 0,
        timeout_ms: int = 2000,
    ) -> bytes | None:
        """Capture frame and encode as PNG bytes (compatible with ``CloudGameController.take_screenshot``)."""
        res = self.capture_pil_image(crop=crop, wait_seq=wait_seq, timeout_ms=timeout_ms)
        if res is None:
            return None
        img, _ = res
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    def capture_jpeg(self, *, quality: int = 75, width: int | None = 1280) -> bytes | None:
        """Fetch JPEG preview via ``GET /api/sessions/{id}/frame.jpg`` (with local PIL fallback)."""
        sid = self.session_id
        if not sid:
            return None
        params: dict[str, Any] = {"quality": max(10, min(100, int(quality)))}
        if width and int(width) > 0:
            params["width"] = int(width)
        url = f"{self.sidecar_url}/api/sessions/{urllib.parse.quote(sid, safe='')}/frame.jpg?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers=self._auth_headers(), method="GET")
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                if getattr(resp, "status", 200) == 200:
                    data = resp.read()
                    if data:
                        return data
        except Exception as exc:
            logger.debug("GET frame.jpg failed, falling back to BGR->JPEG: %s", exc)

        # Fallback: convert raw BGR24 frame locally
        res = self.capture_pil_image()
        if res is None:
            return None
        img, _ = res
        if width and int(width) > 0 and img.width > int(width):
            from PIL import Image

            new_h = max(1, int(round(img.height * (int(width) / img.width))))
            img = img.resize((int(width), new_h), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=max(10, min(100, int(quality))))
        return buf.getvalue()

    def send_input(self, payload: dict[str, Any]) -> bool:
        """Send an input event JSON payload to ``POST /api/sessions/{id}/input``."""
        sid = self.session_id
        if not sid:
            return False
        try:
            self._http_json(
                "POST",
                f"/api/sessions/{urllib.parse.quote(sid, safe='')}/input",
                body=payload,
                timeout=min(self.timeout, 5.0),
            )
            return True
        except Exception as exc:
            logger.debug("POST /input (%s) failed: %s", payload.get("op"), exc)
            return False

    def close(self) -> bool:
        """Gracefully close sidecar session via ``DELETE /api/sessions/{id}``."""
        with self._lock:
            self._close_ws_locked()
            sid = self.session_id
            self.session_id = ""
            self.state = "closed"
        if not sid:
            return True
        try:
            self._http_json(
                "DELETE",
                f"/api/sessions/{urllib.parse.quote(sid, safe='')}",
                timeout=min(self.timeout, 5.0),
            )
            return True
        except Exception as exc:
            logger.debug("DELETE /api/sessions/%s failed: %s", sid, exc)
            return False


# ── NativeCloudInput(InputBase) ─────────────────────────────────────────────


class NativeCloudInput(InputBase):
    """Drop-in replacement for ``CdpInput(InputBase)`` backed by ``NativeStreamClient``."""

    reports_dispatch = True

    KEY_ALIAS_MAP: dict[str, str] = {
        "escape": "esc",
        "return": "enter",
        "control": "ctrl",
        "option": "alt",
        "win": "windows",
        "command": "windows",
        "left shift": "lshift",
        "right shift": "rshift",
        "shiftleft": "lshift",
        "shiftright": "rshift",
        "left ctrl": "lctrl",
        "right ctrl": "rctrl",
        "left control": "lctrl",
        "right control": "rctrl",
        "ctrlleft": "lctrl",
        "ctrlright": "rctrl",
        "left alt": "lalt",
        "right alt": "ralt",
        "altleft": "lalt",
        "altright": "ralt",
        "left win": "windowsleft",
        "right win": "windowsright",
        "left windows": "windowsleft",
        "right windows": "windowsright",
        "arrowup": "up",
        "arrowdown": "down",
        "arrowleft": "left",
        "arrowright": "right",
        " ": "space",
    }

    VALID_SPECIAL_KEYS = frozenset(
        {
            "esc",
            "enter",
            "space",
            "tab",
            "backspace",
            "delete",
            "shift",
            "lshift",
            "rshift",
            "ctrl",
            "lctrl",
            "rctrl",
            "alt",
            "lalt",
            "ralt",
            "windows",
            "windowsleft",
            "windowsright",
            "up",
            "down",
            "left",
            "right",
            "~",
            "backquote",
            *(f"f{i}" for i in range(1, 13)),
        }
    )

    VALID_CHAR_KEYS = frozenset(
        {*(chr(i) for i in range(97, 123)), *(str(i) for i in range(10))}
    )

    def __init__(self, stream_client: NativeStreamClient, logger_obj: Any = None):
        self.stream_client = stream_client
        self.logger = logger_obj or logger
        self.last_x: float = 0
        self.last_y: float = 0
        self._held_keys: set[str] = set()
        self._mouse_pressed: bool = False

    def _has_session(self) -> bool:
        return self.stream_client is not None and self.stream_client.is_connected()

    def _begin_dispatch(self) -> bool:
        pause_ctl.check_stop()
        return self._has_session() and begin_input_dispatch(time.monotonic())

    def _normalize_key(self, key: Any) -> str | None:
        raw = str(key or "").strip().lower()
        if not raw and str(key or "") == " ":
            raw = "space"
        norm = self.KEY_ALIAS_MAP.get(raw, raw)
        if norm in self.VALID_SPECIAL_KEYS or norm in self.VALID_CHAR_KEYS:
            return norm
        return None

    def release_all(self) -> None:
        if not self._has_session():
            self._held_keys.clear()
            self._mouse_pressed = False
            return
        for key in list(self._held_keys):
            try:
                self.stream_client.send_input({"op": "key_up", "key": key})
            except Exception:
                pass
        self._held_keys.clear()
        if self._mouse_pressed:
            try:
                self.stream_client.send_input(
                    {
                        "op": "mouse_up",
                        "button": "left",
                        "x": int(round(self.last_x)),
                        "y": int(round(self.last_y)),
                    }
                )
            except Exception:
                pass
            self._mouse_pressed = False

    # ── Mouse ───────────────────────────────────────────────────────────────

    def mouse_move(self, x, y):
        self.last_x, self.last_y = float(x), float(y)
        if not self._has_session():
            return False
        ok = self.stream_client.send_input(
            {"op": "mouse_move", "x": int(round(self.last_x)), "y": int(round(self.last_y))}
        )
        if ok:
            self.logger.debug(f"原生鼠标移动 ({self.last_x}, {self.last_y})")
        return ok

    def mouse_move_relative(self, dx, dy=0):
        dx_f, dy_f = float(dx), float(dy)
        if not math.isfinite(dx_f) or not math.isfinite(dy_f):
            raise ValueError("相对鼠标位移必须为有限数值")
        if not self._begin_dispatch():
            return False
        return self.stream_client.send_input({"op": "mouse_move_rel", "dx": dx_f, "dy": dy_f})

    def mouse_down(self, x, y):
        if not self._begin_dispatch():
            return False
        self.last_x, self.last_y = float(x), float(y)
        ok = self.stream_client.send_input(
            {
                "op": "mouse_down",
                "button": "left",
                "x": int(round(self.last_x)),
                "y": int(round(self.last_y)),
            }
        )
        if ok:
            self._mouse_pressed = True
            self.logger.debug(f"原生鼠标按下 ({self.last_x}, {self.last_y})")
        return ok

    def mouse_up(self):
        if not self._has_session():
            self._mouse_pressed = False
            return False
        ok = self.stream_client.send_input(
            {
                "op": "mouse_up",
                "button": "left",
                "x": int(round(self.last_x)),
                "y": int(round(self.last_y)),
            }
        )
        self._mouse_pressed = False
        if ok:
            self.logger.debug(f"原生鼠标释放 ({self.last_x}, {self.last_y})")
        return ok

    def mouse_click(self, x, y):
        if not self._begin_dispatch():
            return False
        self.last_x, self.last_y = float(x), float(y)
        self.stream_client.send_input(
            {
                "op": "mouse_click",
                "button": "left",
                "x": int(round(self.last_x)),
                "y": int(round(self.last_y)),
                "hold_ms": 40,
            }
        )
        self.logger.debug(f"原生鼠标点击 ({self.last_x}, {self.last_y})")

    def mouse_drag(self, start_x, start_y, end_x, end_y, duration=0.5, end_pause=0.0, repeats=1):
        duration = max(0.0, float(duration or 0.0))
        self.last_x, self.last_y = float(start_x), float(start_y)
        for index in range(max(1, int(repeats))):
            pause_ctl.check_stop()
            if not self._has_session() or input_deadline_reached(time.monotonic()):
                return False
            self.mouse_move(start_x, start_y)
            if not self._begin_dispatch():
                return False
            try:
                self.stream_client.send_input(
                    {
                        "op": "mouse_down",
                        "button": "left",
                        "x": int(round(start_x)),
                        "y": int(round(start_y)),
                    }
                )
                self._mouse_pressed = True
                started = time.monotonic()
                while True:
                    pause_ctl.check_stop()
                    elapsed = time.monotonic() - started
                    if elapsed < duration:
                        time.sleep(min(1 / 60, duration - elapsed))
                        pause_ctl.check_stop()
                    progress = min(1.0, (time.monotonic() - started) / duration) if duration else 1.0
                    cur_x = round(start_x + (end_x - start_x) * progress)
                    cur_y = round(start_y + (end_y - start_y) * progress)
                    self.last_x, self.last_y = float(cur_x), float(cur_y)
                    self.stream_client.send_input({"op": "mouse_move", "x": int(cur_x), "y": int(cur_y)})
                    if progress >= 1.0:
                        break
                if end_pause and index == repeats - 1:
                    pause_ctl.check_stop()
                    time.sleep(float(end_pause))
            finally:
                self.mouse_up()
            pause_ctl.check_stop()
        return True

    def mouse_scroll(self, count, direction=-1, pause=True):
        if not self._has_session():
            return False
        step_dir = 1 if float(direction) > 0 else -1
        ticks = max(1, int(abs(count)))
        delta = 120 * step_dir
        ok = self.stream_client.send_input(
            {
                "op": "mouse_wheel",
                "delta": delta,
                "ticks": ticks,
                "x": int(round(self.last_x)),
                "y": int(round(self.last_y)),
            }
        )
        self.logger.debug(f"原生滚轮滚动 count={count} direction={direction}")
        return ok

    def press_mouse(self, wait_time=0.2):
        if not self._begin_dispatch():
            return False
        hold_ms = max(10, int(round(max(0.01, float(wait_time)) * 1000)))
        ok = self.stream_client.send_input(
            {
                "op": "mouse_click",
                "button": "left",
                "x": int(round(self.last_x)),
                "y": int(round(self.last_y)),
                "hold_ms": hold_ms,
            }
        )
        self.logger.debug(f"原生按下鼠标左键 ({self.last_x}, {self.last_y}), hold={hold_ms}ms")
        return ok

    # ── Keyboard ────────────────────────────────────────────────────────────

    def press_key(self, key, wait_time=0.2):
        if not self._has_session() or input_deadline_reached(time.monotonic()):
            return False
        pause_ctl.check_stop()
        norm = self._normalize_key(key)
        if norm is None:
            self.logger.error(f"未知按键：{key}")
            return False
        if not self._begin_dispatch():
            return False
        hold_ms = max(10, int(round(max(0.01, float(wait_time)) * 1000)))
        ok = self.stream_client.send_input({"op": "key_press", "key": norm, "hold_ms": hold_ms})
        if ok:
            self.logger.debug(f"原生按键：{norm}, 持续 {wait_time}s")
        return ok

    def press_key_down(self, key):
        norm = self._normalize_key(key)
        if norm is None:
            self.logger.error(f"未知按键：{key}")
            return
        if not self._begin_dispatch():
            return
        if self.stream_client.send_input({"op": "key_down", "key": norm}):
            self._held_keys.add(norm)
            self.logger.debug(f"原生按键按下：{norm}")

    def press_key_up(self, key):
        norm = self._normalize_key(key)
        if norm is None:
            self.logger.error(f"未知按键：{key}")
            return
        if not self._has_session():
            self._held_keys.discard(norm)
            return
        self.stream_client.send_input({"op": "key_up", "key": norm})
        self._held_keys.discard(norm)
        self.logger.debug(f"原生按键释放：{norm}")

    def secretly_press_key(self, key, wait_time=0.2):
        if not self._has_session() or input_deadline_reached(time.monotonic()):
            return
        norm = self._normalize_key(key)
        if norm is None:
            self.logger.error("未知按键")
            return
        if not self._begin_dispatch():
            return
        hold_ms = max(10, int(round(max(0.01, float(wait_time)) * 1000)))
        self.stream_client.send_input({"op": "key_press", "key": norm, "hold_ms": hold_ms})
        self.logger.debug(f"原生按键按下, 持续 {wait_time}s")

    def secretly_write(self, text, interval=0.1):
        pause_ctl.check_stop()
        if not self._has_session() or input_deadline_reached(time.monotonic()):
            return False
        try:
            for ch in str(text or ""):
                pause_ctl.check_stop()
                low = ch.lower()
                if low not in self.VALID_CHAR_KEYS:
                    self.logger.error("云游戏不支持自动输入此字符，已停止填写")
                    return False
                release_shift = False
                try:
                    if ch.isupper():
                        if not self._begin_dispatch():
                            return False
                        release_shift = True
                        self.stream_client.send_input({"op": "key_down", "key": "shift"})
                    if not self._begin_dispatch():
                        return False
                    self.stream_client.send_input({"op": "key_press", "key": low, "hold_ms": 30})
                finally:
                    if release_shift:
                        self.stream_client.send_input({"op": "key_up", "key": "shift"})
                if interval and float(interval) > 0:
                    time.sleep(float(interval))
            pause_ctl.check_stop()
            self.logger.debug("原生键盘输入 ***")
            return True
        except Exception:
            pause_ctl.check_stop()
            self.logger.error("原生键盘输入 *** 出错")
            return False
