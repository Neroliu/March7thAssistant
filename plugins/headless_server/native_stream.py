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
import hashlib
import hmac
import io
import json
import logging
import math
import os
import re
import struct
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
DEFAULT_SR_APP_KEY = "1fbf60a3582bf2ed05810954ee2349b9"
DEFAULT_SR_GAME_BIZ = "hkrpg_cn"
DEFAULT_SR_OP_BIZ = "clgm_hkrpg-cn"
DEFAULT_SR_APP_ID = "11"
DEFAULT_SR_CHANNEL_ID = "1"
DEFAULT_SR_CLIENT_TYPE = "16"
DEFAULT_SR_APP_VERSION = "4.7.0"
DEFAULT_SR_SYS_VERSION = "Linux"
DEFAULT_SR_VENDOR_ID = "2"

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


def sign_mihoyo_hmac(params: dict[str, Any], app_key: str = DEFAULT_SR_APP_KEY) -> str:
    """Compute miHoYo Cloud HMAC-SHA256 lowercase hex signature over sorted ``k=v&...``."""
    canonical = "&".join(f"{k}={_stringify_sign_value(params[k])}" for k in sorted(params.keys()))
    return hmac.new(app_key.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def build_combo_token_header(
    *,
    app_id: str,
    channel_id: str,
    open_id: str,
    combo_token: str,
    app_key: str = DEFAULT_SR_APP_KEY,
    game_biz: str = DEFAULT_SR_GAME_BIZ,
) -> str:
    """Build signed ``x-rpc-combo_token`` header value: ``ai=...;ci=...;oi=...;ct=...;si=...;bi=...``."""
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
        auto_accept_agreement: bool = True,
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
        return {
            "ws_url": ws_url,
            "game_token": self.game_token,
            "sid": self.sid,
            "pod_id": self.pod_id,
            "game_svr_addr": svr_addr,
            "rtc_udp_port": int(self.rtc_udp_port),
            "control_channel_url": ctrl_url,
            "combo_login_result": dict(combo_login_result) if isinstance(combo_login_result, dict) else {},
            "auto_accept_agreement": bool(auto_accept_agreement),
        }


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

    # Paid time from coins (星云币: coin_num // exchange, default 10 coins/min)
    paid_minutes: int | None = None
    if coin_obj:
        coin_num = _safe_int(coin_obj.get("coin_num"))
        exchange = _safe_int(coin_obj.get("exchange"), 10) or 10
        if coin_num is not None:
            paid_minutes = 0 if coin_num <= 0 else max(1, coin_num // max(1, exchange))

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

    checked = has_pass is not None or remaining_minutes is not None
    exhausted = bool(checked and has_pass is False and remaining_minutes == 0)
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


# ── Persisted Account Session Store ─────────────────────────────────────────


def _scan_chromium_profile_for_combo_session(profile_dir: Path) -> dict[str, Any]:
    """Best-effort stdlib scan of Chromium Local Storage LevelDB files for combo_login_result."""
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
        for k in ("combo_token", "open_id", "app_id", "channel_id", "device_id"):
            if not session.get(k) and nested.get(k):
                session[k] = str(nested[k])

    # Fallback: scan Chromium Local Storage in the same account profile dir
    if (not session.get("combo_token") or not session.get("open_id")) and profile_root:
        root = Path(profile_root).expanduser()
        if not root.is_absolute():
            root = (Path.cwd() / root).resolve()
        scanned = _scan_chromium_profile_for_combo_session(root / eff_tag)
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
    if not isinstance(session.get("combo_login_result"), dict):
        session["combo_login_result"] = {
            "app_id": str(session["app_id"]),
            "channel_id": str(session["channel_id"]),
            "open_id": str(session.get("open_id") or ""),
            "combo_token": str(session.get("combo_token") or ""),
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
        device_id: str = "",
        app_id: str = DEFAULT_SR_APP_ID,
        channel_id: str = DEFAULT_SR_CHANNEL_ID,
        app_key: str = DEFAULT_SR_APP_KEY,
        game_biz: str = DEFAULT_SR_GAME_BIZ,
        op_biz: str = DEFAULT_SR_OP_BIZ,
        api_base: str = DEFAULT_SR_API_BASE,
        sdk_base: str = DEFAULT_SR_SDK_BASE,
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
        self.app_key = app_key
        self.game_biz = game_biz
        self.op_biz = op_biz
        self.timeout = max(1.0, float(timeout))
        self._http_requester = http_requester

        loaded = load_native_session(
            profile_root=profile_root,
            account_tag=self.account_tag,
            session_file=session_file,
        )
        self.combo_token = (combo_token or str(loaded.get("combo_token") or "")).strip()
        self.open_id = (open_id or str(loaded.get("open_id") or "")).strip()
        self.device_id = (device_id or str(loaded.get("device_id") or "")).strip() or str(uuid.uuid4())
        self.app_id = str(app_id or loaded.get("app_id") or DEFAULT_SR_APP_ID).strip()
        self.channel_id = str(channel_id or loaded.get("channel_id") or DEFAULT_SR_CHANNEL_ID).strip()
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
            }

        self.active_ticket: str = ""
        self.last_wallet: dict[str, Any] = {}
        self.last_cloud_quota: dict[str, Any] = make_empty_cloud_quota(supported=True)

    def has_credentials(self) -> bool:
        return bool(self.combo_token and self.open_id)

    def save_session(self) -> Path | None:
        payload = {
            "combo_token": self.combo_token,
            "open_id": self.open_id,
            "device_id": self.device_id,
            "app_id": self.app_id,
            "channel_id": self.channel_id,
            "combo_login_result": self.combo_login_result,
        }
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
            app_key=self.app_key,
            game_biz=self.game_biz,
        )

    def build_headers(self, *, include_auth: bool = True) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Origin": "https://sr.mihoyo.com",
            "Referer": "https://sr.mihoyo.com/",
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "x-rpc-app_id": self.app_id,
            "x-rpc-client_type": DEFAULT_SR_CLIENT_TYPE,
            "x-rpc-app_version": DEFAULT_SR_APP_VERSION,
            "x-rpc-sys_version": DEFAULT_SR_SYS_VERSION,
            "x-rpc-channel": "mihoyo",
            "x-rpc-device_id": self.device_id,
            "x-rpc-device_name": "Chrome",
            "x-rpc-device_model": "Chrome",
            "x-rpc-vendor_id": DEFAULT_SR_VENDOR_ID,
            "x-rpc-cg_game_biz": self.game_biz,
            "x-rpc-op_biz": self.op_biz,
            "x-rpc-language": "zh-cn",
            "x-rpc-cps": "mihoyo",
        }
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
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            if not isinstance(parsed, dict):
                raise NativeStreamError(f"Unexpected non-object JSON from {url}")
            return parsed

    def _api_call(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        base_url: str | None = None,
        include_auth: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        base = (base_url or self.api_base).rstrip("/")
        url = f"{base}/{path.lstrip('/')}"
        headers = self.build_headers(include_auth=include_auth)
        if extra_headers:
            headers.update(extra_headers)
        requester = self._http_requester or self._default_http_request
        resp = requester(method.upper(), url, headers, body, self.timeout)
        retcode = int(resp.get("retcode", 0))
        if retcode != 0:
            raise MihoyoCloudApiError(retcode, str(resp.get("message") or ""), endpoint=path, response=resp)
        data = resp.get("data")
        return data if isinstance(data, dict) else {}

    # ── Control Plane Endpoints ─────────────────────────────────────────────

    def login(self) -> dict[str, Any]:
        """``POST /gamer/api/login``."""
        return self._api_call("POST", "/gamer/api/login", body={})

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

    def get_nodes_info(
        self,
        nodes: list[dict[str, Any]] | None = None,
        *,
        speed_client_type: int = 2,
    ) -> list[dict[str, Any]]:
        """``POST /dispatcher/api/getNodesInfo``."""
        data = self._api_call(
            "POST",
            "/dispatcher/api/getNodesInfo",
            body={
                "biz_key": self.game_biz,
                "node": list(nodes or []),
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
        """HMAC-signed ``POST /dispatcher/api/preDispatchVerify``."""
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
            "sign": sign_mihoyo_hmac(sign_payload, app_key=self.app_key),
        }
        return self._api_call("POST", "/dispatcher/api/preDispatchVerify", body=body)

    def paas_dispatch(
        self,
        node_id: str,
        *,
        regions: list[Any] | None = None,
        resolution: str = "1920x1080",
        fps: int = 30,
        codec_type: int = 1,
        lang: str = "zh-CN",
        env: str = "2",
        queue_type: int = 0,
        queue_switch: bool = False,
        cmd_line: str = "",
    ) -> dict[str, Any]:
        """HMAC-signed ``POST /dispatcher/api/paasDispatch``."""
        region_list = list(regions or [])
        width_str, height_str = (resolution.split("x", 1) + ["1080"])[:2]
        eff_cmd = cmd_line or f"lang={lang} w={width_str} h={height_str}"
        sign_payload: dict[str, Any] = {
            "biz_key": self.game_biz,
            "cmd_line": eff_cmd,
            "codec_type": int(codec_type),
            "env": str(env),
            "fps": int(fps),
            "node_id": str(node_id),
            "resolution": str(resolution),
        }
        if region_list:
            sign_payload["regions"] = json.dumps(region_list, ensure_ascii=False, separators=(",", ":"))
        sig = sign_mihoyo_hmac(sign_payload, app_key=self.app_key)
        body: dict[str, Any] = {
            "biz_key": self.game_biz,
            "cmd_line": eff_cmd,
            "codec_type": int(codec_type),
            "env": str(env),
            "fps": int(fps),
            "node_id": str(node_id),
            "resolution": str(resolution),
            "regions": region_list,
            "queue_type": int(queue_type),
            "queue_switch": bool(queue_switch),
            "sign": sig,
        }
        return self._api_call("POST", "/dispatcher/api/paasDispatch", body=body)

    def get_dispatch_ticket_info(self, ticket: str) -> dict[str, Any]:
        """HMAC-signed ``POST /dispatcher/api/getDispatchTicketInfo``."""
        sign_payload = {"biz_key": self.game_biz, "ticket": str(ticket)}
        body = {
            **sign_payload,
            "sign": sign_mihoyo_hmac(sign_payload, app_key=self.app_key),
        }
        return self._api_call("POST", "/dispatcher/api/getDispatchTicketInfo", body=body)

    def ack_dispatch_ticket(self, ticket: str) -> dict[str, Any]:
        """HMAC-signed ``POST /dispatcher/api/ackDispatchTicket``."""
        sign_payload = {"biz_key": self.game_biz, "ticket": str(ticket)}
        body = {
            **sign_payload,
            "sign": sign_mihoyo_hmac(sign_payload, app_key=self.app_key),
        }
        return self._api_call("POST", "/dispatcher/api/ackDispatchTicket", body=body)

    def leave_dispatch_queue(self, ticket: str = "") -> dict[str, Any]:
        """``POST /dispatcher/api/leaveDispatchQueue``."""
        eff_ticket = str(ticket or self.active_ticket or "")
        if not eff_ticket:
            return {}
        try:
            return self._api_call(
                "POST",
                "/dispatcher/api/leaveDispatchQueue",
                body={"biz_key": self.game_biz, "ticket": eff_ticket},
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
        self.login()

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

        nodes = self.get_nodes_info()
        best = self.select_best_node(nodes)
        node_id = str((best or {}).get("node_id") or "")
        regions = list((best or {}).get("region_ids") or [])

        if stop_check:
            stop_check()
        verify_data = self.pre_dispatch_verify(node_id=node_id, regions=regions)
        if verify_data.get("maintenance_info"):
            raise NativeStreamError(f"云·星穹铁道维护中: {verify_data.get('maintenance_info')}")

        # queue_type: 1 = paid/priority queue when enabled and user has paid minutes; 0 = standard
        has_paid = bool((quota.get("paid_minutes") or 0) > 0)
        queue_type = 1 if (use_paid_time and has_paid) else 0

        if stop_check:
            stop_check()
        dispatch_data = self.paas_dispatch(
            node_id=node_id,
            regions=regions,
            resolution=resolution,
            fps=fps,
            codec_type=codec_type,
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

    # ── Optional Pure-HTTP QR Login Helpers ─────────────────────────────────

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
        data_json = json.dumps({"uid": str(uid), "token": str(token), "guest": False}, separators=(",", ":"))
        sign_fields = {
            "app_id": self.app_id,
            "channel_id": self.channel_id,
            "data": data_json,
            "device": self.device_id,
        }
        body = {
            **sign_fields,
            "sign": sign_mihoyo_hmac(sign_fields, app_key=self.app_key),
        }
        res = self._api_call(
            "POST",
            "/combo/granter/login/v2/login",
            body=body,
            base_url=self.sdk_base,
            include_auth=False,
        )
        if res.get("combo_token"):
            self.combo_token = str(res["combo_token"])
        if res.get("open_id"):
            self.open_id = str(res["open_id"])
        self.combo_login_result = {
            **res,
            "app_id": self.app_id,
            "channel_id": self.channel_id,
            "open_id": self.open_id,
            "combo_token": self.combo_token,
        }
        if persist:
            self.save_session()
        return self.combo_login_result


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
        auto_accept_agreement: bool = True,
    ) -> dict[str, Any]:
        """Call ``POST /api/sessions`` to start a miHoYo Cloud WebRTC session."""
        if isinstance(sdk_params, SdkStartGameParams):
            mihoyo_cfg = sdk_params.to_sidecar_mihoyo_payload(
                combo_login_result=combo_login_result,
                auto_accept_agreement=auto_accept_agreement,
            )
        elif isinstance(sdk_params, dict):
            mihoyo_cfg = dict(sdk_params)
            if combo_login_result is not None and "combo_login_result" not in mihoyo_cfg:
                mihoyo_cfg["combo_login_result"] = dict(combo_login_result)
            mihoyo_cfg.setdefault("auto_accept_agreement", bool(auto_accept_agreement))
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
