"""Headless Chromium & CDP bridge for Cloud Honkai: Star Rail (sr.mihoyo.com/cloud).

Used by the HTTP server while idle for:
- Live CDP preview screenshots (JPEG/PNG)
- Cloud game state & remaining playtime inspection
- MiHoYo QR Code login (aligned with StarRailAssistant)
- Stepwise phone SMS & captcha interaction (aligned with OK-WW)
- Remote CDP mouse/keyboard operator calls
- Clean handoff (detaching chromedriver without killing shared BrowserHub Chromium)
  when an isolated task worker subprocess starts.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Any

from plugins.headless_server import CloudBrowserUnavailableError
from plugins.headless_server.hooks import (
    cleanup_webdriver_service,
    detect_system_browser_path,
    detect_system_driver_path,
    parse_cdp_debugger_address,
    probe_cdp_endpoint,
    resolve_account_profile_dir,
    url_matches_target,
)
from plugins.headless_server.settings import PluginSettingsStore, sanitize_account_tag

logger = logging.getLogger("headless_server.cloud_bridge")

NO_PLAYTIME_ERROR_MESSAGE = "云游戏无畅玩卡且可用游戏时长为 0，已自动停止任务"

_ENTRY_STATE_JS = """
const visible = el => el && el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
const hasVisible = selector => Array.from(document.querySelectorAll(selector)).some(visible);
const disconnected = Array.from(document.querySelectorAll('*')).some(
  el => visible(el) && (el.textContent || '').trim() === '连接中断'
);
if (disconnected) return { state: 'disconnected', logged_in: true };
if (hasVisible('.game-loading')) return { state: 'game_loading', logged_in: true };
if (hasVisible('.game-player')) return { state: 'game_running', logged_in: true };
if (hasVisible("[aria-labelledby*='请选择排队队列']")) return { state: 'select_queue', logged_in: true };
if (hasVisible("[class*='waiting-in-queue']")) return { state: 'in_queue', logged_in: true };
if (hasVisible('#mihoyo-login-platform-iframe')) return { state: 'login', logged_in: false };
const signedIn = hasVisible('div.user-aid.wel-card__aid');
const enterAvailable = hasVisible('div.wel-card__content--start');
if (signedIn && enterAvailable) return { state: 'signed_in_lobby', logged_in: true };
if (signedIn) return { state: 'lobby', logged_in: true };
if (enterAvailable) return { state: 'lobby', logged_in: false };
return { state: 'loading', logged_in: false };
"""

_WALLET_JS = """
const visible = el => {
  if (!el) return false;
  const rects = el.getClientRects();
  if (!rects || !rects.length) return false;
  const st = getComputedStyle(el);
  return st.visibility !== 'hidden' && st.display !== 'none' && Number(st.opacity || '1') > 0;
};
const textOf = sel => {
  const el = document.querySelector(sel);
  return el ? (el.textContent || '').trim() : '';
};
const firstVisibleText = sels => {
  for (const sel of sels) {
    try {
      for (const el of document.querySelectorAll(sel)) {
        if (visible(el)) {
          const t = (el.innerText || el.textContent || '').trim();
          if (t) return t;
        }
      }
    } catch (_) {}
  }
  return '';
};
const paidExact = textOf("#app > div.home-wrapper > div.welcome > div.welcome-wrapper > div > div.wel-card__content > div.wel-card__content--wallet > div.wallet-item.coin > div.left > span:nth-child(1) > span.left__value > span:nth-child(1)");
const freeExact = textOf("#app > div.home-wrapper > div.welcome > div.welcome-wrapper > div > div.wel-card__content > div.wel-card__content--wallet > div.wallet-item.ft > div.left > span > span:nth-child(2)");
const paidRaw = paidExact || firstVisibleText(["div.wel-card__content--wallet div.wallet-item.coin .left__value", "div.wallet-item.coin"]);
const freeRaw = freeExact || firstVisibleText(["div.wel-card__content--wallet div.wallet-item.ft", "div.wallet-item.ft"]);
const passRaw = firstVisibleText([
  "div.wel-card__content--wallet div.wallet-item.card",
  "div.wel-card__content--wallet div.wallet-item.pass",
  "div.wel-card__content--wallet div.wallet-item.vip",
  "div.wel-card__content--wallet [class*='pass']",
  "div.wel-card__content--wallet [class*='card']",
  "div.welcome-wrapper [class*='changwan']",
  "div.welcome-wrapper [class*='pass']"
]);
const walletEl = document.querySelector("div.wel-card__content--wallet");
const walletRendered = Boolean(walletEl && visible(walletEl) && (walletEl.innerText || walletEl.textContent || '').trim());
const walletText = walletRendered
  ? (walletEl.innerText || walletEl.textContent || '').trim().slice(0, 1200)
  : firstVisibleText(["div.welcome-wrapper", "div.wel-card__content"]).slice(0, 1200);
const dialogTexts = [];
for (const sel of ["[aria-labelledby='温馨提示']", ".el-dialog", ".mhy-dialog", "[role='dialog']", ".el-message-box"]) {
  try {
    for (const el of document.querySelectorAll(sel)) {
      if (visible(el)) {
        const t = (el.innerText || el.textContent || '').trim();
        if (t && !dialogTexts.includes(t)) dialogTexts.push(t.slice(0, 600));
      }
    }
  } catch (_) {}
}
const aidRaw = textOf("div.user-aid.wel-card__aid");
const bodyText = document.body ? (document.body.innerText || '').trim().slice(0, 2000) : '';
return {
  paid_raw: paidRaw,
  free_raw: freeRaw,
  pass_raw: passRaw,
  wallet_text: walletText,
  wallet_rendered: walletRendered,
  dialog_text: dialogTexts.join('\\n'),
  body_text: bodyText,
  aid: aidRaw
};
"""

_DIALOG_ONLY_JS = """
const visible = el => {
  if (!el) return false;
  const rects = el.getClientRects();
  if (!rects || !rects.length) return false;
  const st = getComputedStyle(el);
  return st.visibility !== 'hidden' && st.display !== 'none' && Number(st.opacity || '1') > 0;
};
const dialogTexts = [];
for (const sel of ["[aria-labelledby='温馨提示']", ".el-dialog", ".mhy-dialog", "[role='dialog']", ".el-message-box"]) {
  try {
    for (const el of document.querySelectorAll(sel)) {
      if (visible(el)) {
        const t = (el.innerText || el.textContent || '').trim();
        if (t && !dialogTexts.includes(t)) dialogTexts.push(t.slice(0, 600));
      }
    }
  } catch (_) {}
}
return { dialog_text: dialogTexts.join('\\n') };
"""

_DISABLE_POINTER_LOCK_JS = """
(() => {
  if (window[Symbol.for('March7thAssistant.relativeMouse')]) return;
  const blocked = () => Promise.reject(new DOMException('Pointer Lock disabled in headless mode.', 'NotAllowedError'));
  Object.defineProperty(Element.prototype, 'requestPointerLock', { configurable: true, writable: true, value: blocked });
})();
"""

_KEY_DEFINITIONS: dict[str, tuple[str, str, int]] = {
    "enter": ("Enter", "Enter", 13),
    "return": ("Enter", "Enter", 13),
    "esc": ("Escape", "Escape", 27),
    "escape": ("Escape", "Escape", 27),
    "space": (" ", "Space", 32),
    "tab": ("Tab", "Tab", 9),
    "backspace": ("Backspace", "Backspace", 8),
    "delete": ("Delete", "Delete", 46),
    "arrowup": ("ArrowUp", "ArrowUp", 38),
    "arrowdown": ("ArrowDown", "ArrowDown", 40),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37),
    "arrowright": ("ArrowRight", "ArrowRight", 39),
}


def _parse_minutes(raw: str) -> int | None:
    if not raw:
        return None
    m = re.search(r"(\d+)", raw.replace(",", ""))
    return int(m.group(1)) if m else None


def make_empty_cloud_quota(*, supported: bool = True) -> dict[str, Any]:
    """Return a default unchecked cloud_quota dict matching the unified 5-game schema."""
    return {
        "supported": bool(supported),
        "checked": False,
        "has_pass": None,
        "pass_name": "",
        "pass_days_left": None,
        "pass_expire_text": "",
        "remaining_minutes": None,
        "free_minutes": None,
        "paid_minutes": None,
        "remaining_text": "",
        "can_play": None,
        "exhausted": False,
        "raw_summary": "",
    }


def make_exhausted_cloud_quota(raw_summary: str = NO_PLAYTIME_ERROR_MESSAGE) -> dict[str, Any]:
    """Return a positively confirmed zero-playtime cloud_quota dict."""
    q = make_empty_cloud_quota(supported=True)
    q.update(
        {
            "checked": True,
            "has_pass": False,
            "pass_name": "畅玩卡",
            "remaining_minutes": 0,
            "remaining_text": "0分钟",
            "can_play": False,
            "exhausted": True,
            "raw_summary": raw_summary,
        }
    )
    return q


def format_remaining_minutes(minutes: int | None) -> str:
    if minutes is None:
        return ""
    total = max(0, int(minutes))
    if total == 0:
        return "0分钟"
    hours, mins = divmod(total, 60)
    if hours > 0 and mins > 0:
        return f"{hours}小时{mins}分钟"
    if hours > 0:
        return f"{hours}小时"
    return f"{mins}分钟"


def _parse_duration_expr(raw: str, *, allow_bare_number: bool = False) -> int | None:
    if not raw:
        return None
    s = raw.replace(",", "").strip()
    if not s:
        return None
    m_hm = re.search(r"(\d+)\s*(?:小时|时)\s*(\d+)\s*分(?:钟)?", s)
    if m_hm:
        return int(m_hm.group(1)) * 60 + int(m_hm.group(2))
    m_hms = re.search(r"\b(\d{1,3}):(\d{2}):(\d{2})\b", s)
    if m_hms:
        h, m, sec = int(m_hms.group(1)), int(m_hms.group(2)), int(m_hms.group(3))
        total = h * 60 + m
        return 1 if (total == 0 and sec > 0) else total
    m_h = re.search(r"(\d+)\s*小时", s)
    if m_h:
        return int(m_h.group(1)) * 60
    m_m = re.search(r"(\d+)\s*分(?:钟)?", s)
    if m_m:
        return int(m_m.group(1))
    if allow_bare_number:
        m_num = re.fullmatch(r"\s*(\d+)\s*", s)
        if m_num:
            return int(m_num.group(1))
    return None


def _extract_labeled_minutes(text: str, label_pattern: str) -> int | None:
    if not text:
        return None
    pat = re.compile(
        rf"(?:{label_pattern})[^\n\d]{{0,16}}"
        r"(?:(?:可兑换|约)\s*)?"
        r"(?:"
        r"(?P<hm_h>\d+)\s*(?:小时|时)\s*(?P<hm_m>\d+)\s*分(?:钟)?|"
        r"(?P<hms_h>\d{1,3}):(?P<hms_m>\d{2}):(?P<hms_s>\d{2})|"
        r"(?P<h>\d+)\s*小时|"
        r"(?P<m>\d[\d,]*)\s*分(?:钟)?"
        r")"
    )
    m = pat.search(text)
    if not m:
        return None
    if m.group("hm_h") is not None:
        return int(m.group("hm_h")) * 60 + int(m.group("hm_m"))
    if m.group("hms_h") is not None:
        h, mins, sec = int(m.group("hms_h")), int(m.group("hms_m")), int(m.group("hms_s"))
        total = h * 60 + mins
        return 1 if (total == 0 and sec > 0) else total
    if m.group("h") is not None:
        return int(m.group("h")) * 60
    if m.group("m") is not None:
        return int(m.group("m").replace(",", ""))
    return None


def _parse_expire_days_left(date_str: str) -> int | None:
    m = re.search(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", date_str or "")
    if not m:
        return None
    try:
        exp = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        today = datetime.now().date()
        return max(0, (exp - today).days)
    except ValueError:
        return None


_PASS_ACTIVE_DAYS_RE = re.compile(
    r"(?P<name>尊享畅玩卡|畅玩卡|无限畅玩|畅玩会员|月卡)\s*[:：]?\s*"
    r"(?:有效期内|生效中|已开通)?\s*剩余\s*(?P<days>\d+)\s*天"
)
_PASS_ACTIVE_DAYS_REV_RE = re.compile(
    r"剩余\s*(?P<days>\d+)\s*天[^\n]{0,12}(?P<name>尊享畅玩卡|畅玩卡|畅玩会员)"
)
_PASS_ACTIVE_HOURS_RE = re.compile(
    r"(?P<name>尊享畅玩卡|畅玩卡|无限畅玩|畅玩会员|月卡)\s*[:：]?\s*剩余\s*(?P<hours>\d+)\s*小时"
)
_PASS_ACTIVE_EXPIRE_RE = re.compile(
    r"(?P<name>尊享畅玩卡|畅玩卡|无限畅玩|畅玩会员|月卡)[^\n]{0,16}"
    r"(?:有效期(?:至|到)\s*(?P<dt1>\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?)|(?P<dt2>\d{4}[-/.]\d{1,2}[-/.]\d{1,2})\s*到期)"
)
_PASS_ACTIVE_STATUS_RE = re.compile(
    r"(?P<name>尊享畅玩卡|畅玩卡|无限畅玩|畅玩会员)\s*[:：]?\s*(?P<status>已开通|生效中|无限畅玩中|畅玩中|有效期内)"
)
_PASS_INACTIVE_AFTER_RE = re.compile(
    r"(?P<name>尊享畅玩卡|畅玩卡|畅玩会员)[^\n]{0,16}(?:未开通|未生效|已过期|已到期|已失效|立即开通|去开通|立即购买|去购买)"
)
_PASS_INACTIVE_BEFORE_RE = re.compile(
    r"(?:未开通|无|立即开通|去开通|开通|购买)\s*(?P<name>尊享畅玩卡|畅玩卡|畅玩会员)"
)
_COIN_RAW_RE = re.compile(
    r"(?:星云币|米云币)\s*[:：]?\s*(\d[\d,]*)(?:\s*(?:币|个))?(?!\s*(?:小时|分|天|元|¥))"
)
_HARD_ZERO_DURATION_RE = re.compile(
    r"星云币时长不足|米云币时长不足|无法消耗免费时长|免费时长已用完且无付费时长|"
    r"付费时长已耗尽|剩余时长为\s*0|可用(?:游戏)?时长为\s*0|暂无可用时长|"
    r"时长已用尽|时长已耗尽|游戏时间已耗尽|(?:云游戏|游戏|可用|剩余)?时长不足|请购买时长"
)


def parse_cloud_quota_from_text(text: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Parse miHoYo Cloud (sr.mihoyo.com/cloud) pass & playtime quota into the unified schema.

    Follows the strict zero-false-positive rule: ``exhausted`` is True ONLY when
    positively confirmed (``checked == True and has_pass is False and remaining_minutes == 0``,
    or an explicit zero-duration error/prompt is detected while not holding an active pass).
    """
    info = extra if isinstance(extra, dict) else {}
    paid_raw = str(info.get("paid_raw") or "").strip()
    free_raw = str(info.get("free_raw") or "").strip()
    pass_raw = str(info.get("pass_raw") or "").strip()
    wallet_text = str(info.get("wallet_text") or "").strip()
    dialog_text = str(info.get("dialog_text") or "").strip()
    wallet_rendered = bool(info.get("wallet_rendered", False))
    explicit_zero_flag = bool(info.get("explicit_zero_error", False))

    body_text = str(text or "").strip()
    pass_pool = "\n".join(p for p in (pass_raw, wallet_text, body_text) if p)
    duration_pool = "\n".join(p for p in (wallet_text, body_text) if p)
    prompt_pool = "\n".join(p for p in (dialog_text, body_text) if p)

    has_pass: bool | None = None
    pass_name = ""
    pass_days_left: int | None = None
    pass_expire_text = ""

    # 1. Detect active pass first (avoiding marketing copy like "开通畅玩卡")
    if pass_pool:
        m_days = _PASS_ACTIVE_DAYS_RE.search(pass_pool) or _PASS_ACTIVE_DAYS_REV_RE.search(pass_pool)
        if m_days:
            has_pass = True
            pass_name = m_days.group("name")
            pass_days_left = int(m_days.group("days"))
            pass_expire_text = f"剩余{pass_days_left}天"
        elif (m_hours := _PASS_ACTIVE_HOURS_RE.search(pass_pool)) is not None:
            has_pass = True
            pass_name = m_hours.group("name")
            pass_days_left = 0
            pass_expire_text = f"剩余{int(m_hours.group('hours'))}小时"
        elif (m_exp := _PASS_ACTIVE_EXPIRE_RE.search(pass_pool)) is not None:
            has_pass = True
            pass_name = m_exp.group("name")
            dt_str = m_exp.group("dt1") or m_exp.group("dt2") or ""
            pass_expire_text = f"有效期至{dt_str}" if dt_str else "生效中"
            pass_days_left = _parse_expire_days_left(dt_str)
        elif (m_st := _PASS_ACTIVE_STATUS_RE.search(pass_pool)) is not None:
            has_pass = True
            pass_name = m_st.group("name")
            pass_expire_text = m_st.group("status")
        elif "本次游戏将使用畅玩卡无限畅玩" in pass_pool:
            has_pass = True
            pass_name = "畅玩卡"
            pass_expire_text = "生效中"
        else:
            m_inact = _PASS_INACTIVE_AFTER_RE.search(pass_pool) or _PASS_INACTIVE_BEFORE_RE.search(pass_pool)
            if m_inact:
                has_pass = False
                pass_name = m_inact.group("name")
            elif "无畅玩卡" in pass_pool:
                has_pass = False
                pass_name = "畅玩卡"

    # 2. Parse free & paid minutes (dedicated DOM selectors take priority, then labeled text)
    free_minutes = _parse_duration_expr(free_raw, allow_bare_number=True)
    paid_minutes = _parse_duration_expr(paid_raw, allow_bare_number=True)

    if free_minutes is None and duration_pool:
        free_minutes = _extract_labeled_minutes(duration_pool, r"剩余免费时长|今日免费时长|免费时长")
    if paid_minutes is None and duration_pool:
        paid_minutes = _extract_labeled_minutes(
            duration_pool,
            r"星云币时长|米云币时长|付费时长|云币时长|星云币|米云币",
        )
    if paid_minutes is None and duration_pool:
        m_coin = _COIN_RAW_RE.search(duration_pool)
        if m_coin:
            coins = int(m_coin.group(1).replace(",", ""))
            paid_minutes = 0 if coins == 0 else max(1, coins // 10)

    generic_total = _extract_labeled_minutes(
        duration_pool,
        r"剩余可用时长|可用游戏时长|可用时长|剩余游戏时长|剩余时长|游戏时长",
    )

    # When the full wallet container is visibly rendered with both free & paid values
    # and no active pass indicator exists, positively confirm has_pass = False.
    if has_pass is None and wallet_rendered and free_minutes is not None and paid_minutes is not None:
        has_pass = False
        if not pass_name:
            pass_name = "畅玩卡"

    # 3. Detect explicit zero-duration / insufficient playtime dialogs or error strings
    explicit_zero_match = _HARD_ZERO_DURATION_RE.search(prompt_pool) if prompt_pool else None
    explicit_zero = explicit_zero_flag or bool(explicit_zero_match)
    if (
        not explicit_zero
        and prompt_pool
        and "免费时长已用完" in prompt_pool
        and has_pass is not True
        and (paid_minutes == 0 or (paid_minutes is None and bool(dialog_text)))
    ):
        explicit_zero = True

    # 4. Compute remaining_minutes safely (never treat partial free=0 with unknown paid as total=0)
    remaining_minutes: int | None
    if free_minutes is not None and paid_minutes is not None:
        remaining_minutes = free_minutes + paid_minutes
    elif free_minutes is not None and free_minutes > 0:
        remaining_minutes = free_minutes
    elif paid_minutes is not None and paid_minutes > 0:
        remaining_minutes = paid_minutes
    elif generic_total is not None:
        remaining_minutes = generic_total
    elif explicit_zero and has_pass is not True:
        remaining_minutes = 0
    else:
        remaining_minutes = None

    checked = (
        has_pass is not None
        or free_minutes is not None
        or paid_minutes is not None
        or remaining_minutes is not None
        or explicit_zero
    )

    exhausted = False
    if explicit_zero and has_pass is not True:
        exhausted = True
        if has_pass is None:
            has_pass = False
            if not pass_name:
                pass_name = "畅玩卡"
        if remaining_minutes is None:
            remaining_minutes = 0
    elif checked and has_pass is False and remaining_minutes == 0:
        exhausted = True

    can_play: bool | None
    if exhausted:
        can_play = False
    elif has_pass is True or (remaining_minutes is not None and remaining_minutes > 0):
        can_play = True
    else:
        can_play = None

    remaining_text = format_remaining_minutes(remaining_minutes)

    summary_parts: list[str] = []
    if has_pass is True:
        p_label = pass_name or "畅玩卡"
        summary_parts.append(f"{p_label} {pass_expire_text}".strip())
    elif has_pass is False:
        summary_parts.append(f"未开通{pass_name or '畅玩卡'}")
    if remaining_minutes is not None:
        detail_bits: list[str] = []
        if free_minutes is not None:
            detail_bits.append(f"免费 {free_minutes}分钟")
        if paid_minutes is not None:
            detail_bits.append(f"付费 {paid_minutes}分钟")
        detail = f"（{' / '.join(detail_bits)}）" if detail_bits else ""
        summary_parts.append(f"剩余时长 {remaining_text}{detail}")
    elif free_minutes is not None:
        summary_parts.append(f"免费时长 {free_minutes}分钟")
    elif paid_minutes is not None:
        summary_parts.append(f"付费时长 {paid_minutes}分钟")
    if explicit_zero_match:
        summary_parts.append(explicit_zero_match.group(0))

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
        "exhausted": bool(exhausted),
        "raw_summary": " | ".join(summary_parts),
    }


def probe_cloud_quota(driver: Any, *, dialog_only: bool = False) -> tuple[dict[str, Any], str]:
    """Probe the active sr.mihoyo.com/cloud DOM and return ``(cloud_quota, aid)``."""
    if driver is None:
        return make_empty_cloud_quota(), ""
    try:
        if dialog_only:
            raw = driver.execute_script(_DIALOG_ONLY_JS) or {}
            dlg = str(raw.get("dialog_text") or "")
            if not dlg:
                return make_empty_cloud_quota(), ""
            return parse_cloud_quota_from_text("", {"dialog_text": dlg}), ""
        raw = driver.execute_script(_WALLET_JS) or {}
        if not isinstance(raw, dict):
            return make_empty_cloud_quota(), ""
        quota = parse_cloud_quota_from_text(str(raw.get("body_text") or ""), raw)
        return quota, str(raw.get("aid") or "")
    except Exception as exc:
        logger.debug("probe_cloud_quota failed: %s", exc)
        return make_empty_cloud_quota(), ""


def _decode_qr_url(png_bytes: bytes) -> str:
    if not png_bytes:
        return ""
    try:
        import cv2
        import numpy as np

        arr = np.frombuffer(png_bytes, np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
        if img is None:
            return ""
        h, w = img.shape[:2]
        pad = max(10, min(h, w) // 10)
        img = cv2.copyMakeBorder(img, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=255)
        data, _, _ = cv2.QRCodeDetector().detectAndDecode(img)
        return str(data or "")
    except Exception:
        return ""


class CloudBrowserBridge:
    """Manages an on-demand Selenium+CDP connection for preview, login, and operator APIs."""

    VIEWPORT_WIDTH = 1920
    VIEWPORT_HEIGHT = 1080

    def __init__(
        self,
        settings_store: PluginSettingsStore,
        *,
        repo_root: Path,
        logs_dir: Path,
    ):
        self.settings_store = settings_store
        self.repo_root = Path(repo_root).resolve()
        self.logs_dir = Path(logs_dir).resolve()
        self._lock = threading.RLock()
        self._driver: Any = None
        self._owns_browser: bool = False
        self._connected_cdp_url: str = ""
        self._account_tag: str = "default"
        self._last_error: str = ""
        self._last_state: str = "stopped"
        self._last_logged_in: bool = False
        self._qr_bytes: bytes = b""
        self._qr_link: str = ""
        self._qr_updated_at: float = 0.0
        self._new_doc_script_ids: list[str] = []
        self._last_cloud_quota: dict[str, Any] | None = None
        self._native_qr_client: Any = None
        self._native_qr_account_tag: str = ""
        self._native_qr_last_poll_at: float = 0.0
        self._native_qr_last_status: str = ""
        self._native_aid: str = ""

    def _cloud_cfg(self) -> dict[str, Any]:
        return dict(self.settings_store.get().get("cloud") or {})

    def is_native_transport_mode(self) -> bool:
        cfg = self._cloud_cfg()
        raw = str(cfg.get("transport_mode") or os.environ.get("M7A_TRANSPORT_MODE") or os.environ.get("CGM_TRANSPORT_MODE") or "").strip().lower()
        return raw == "native"

    def _get_native_login_client_locked(self, account_tag: str | None = None) -> Any:
        from plugins.headless_server.native_stream import MihoyoStarRailCloudHttpClient

        cfg = self._cloud_cfg()
        tag = sanitize_account_tag(account_tag or self._native_qr_account_tag or cfg.get("account_tag") or "default")
        prof_root = str(cfg.get("profile_root") or "browser_profiles")
        if self._native_qr_client is None or self._native_qr_account_tag != tag:
            self._native_qr_client = MihoyoStarRailCloudHttpClient(
                profile_root=prof_root,
                account_tag=tag,
            )
            self._native_qr_account_tag = tag
            self._account_tag = tag
            self._native_qr_last_poll_at = 0.0
            self._native_qr_last_status = ""
        return self._native_qr_client

    def _cdp_url(self) -> str:
        """Return the task/primary shared browser CDP URL (e.g. :9222)."""
        cfg = self._cloud_cfg()
        return str(cfg.get("cdp_url") or "").strip()

    def _login_cdp_url(self) -> str:
        """Return the dedicated login shared browser CDP URL (e.g. :9223), or ''."""
        cfg = self._cloud_cfg()
        return str(cfg.get("login_cdp_url") or "").strip()

    def has_dedicated_login_cdp(self) -> bool:
        """True when a separate login Chromium CDP endpoint is configured (distinct from task CDP)."""
        login_cdp = self._login_cdp_url()
        task_cdp = self._cdp_url()
        return bool(login_cdp and login_cdp != task_cdp)

    def resolve_cdp_url(self, *, purpose: str = "login") -> str:
        """Resolve effective CDP URL for CloudBrowserBridge operations.

        Login operations prefer `login_cdp_url` (:9223) and fall back to `cdp_url` (:9222).
        Explicit `purpose="task"` targets `cdp_url` (:9222).
        """
        norm = (purpose or "login").strip().lower()
        if norm == "task":
            return self._cdp_url()
        return self._login_cdp_url() or self._cdp_url()

    def is_cdp_mode(self) -> bool:
        return bool(self._cdp_url() or self._login_cdp_url())

    def is_connected(self) -> bool:
        with self._lock:
            if self._driver is None:
                return False
            try:
                _ = self._driver.current_url
                return True
            except Exception:
                self._release_driver_locked(close_browser=self._owns_browser)
                return False

    def _probe_cdp_endpoint(self, cdp_url: str) -> bool:
        return probe_cdp_endpoint(cdp_url, timeout=2.0)

    def start(
        self,
        *,
        account_tag: str | None = None,
        navigate: bool = True,
        purpose: str = "login",
    ) -> dict[str, Any]:
        """Connect to shared CDP browser (preferring login_cdp_url for login) or launch standalone Chromium."""
        with self._lock:
            if self.is_native_transport_mode() and str(purpose or "login").strip().lower() == "login":
                return self.login_open(force=False, account_tag=account_tag)
            cfg = self._cloud_cfg()
            tag = sanitize_account_tag(account_tag or cfg.get("account_tag") or "default")
            cdp_url = self.resolve_cdp_url(purpose=purpose)
            target_url = (cfg.get("url") or "https://sr.mihoyo.com/cloud").strip()

            if self.is_connected() and (
                (cdp_url and self._connected_cdp_url == cdp_url)
                or (not cdp_url and not self._connected_cdp_url and self._account_tag == tag)
            ):
                if navigate:
                    self._ensure_cloud_tab_locked(target_url)
                return self.get_status(live=True)

            if self._driver is not None:
                if not self._owns_browser:
                    self._remove_new_doc_scripts_locked()
                self._release_driver_locked(close_browser=self._owns_browser)

            from selenium import webdriver
            from selenium.webdriver.chrome.options import Options as ChromeOptions
            from selenium.webdriver.chrome.service import Service as ChromeService

            driver_path = detect_system_driver_path(str(cfg.get("driver_path") or ""))
            browser_path = detect_system_browser_path(str(cfg.get("browser_path") or ""))
            options = ChromeOptions()
            owns_browser = False

            if cdp_url:
                if not self._probe_cdp_endpoint(cdp_url):
                    self._last_error = f"共享浏览器 CDP 未就绪 ({cdp_url})，请在 CloudGameManager 启动共享浏览器或登录会话"
                    raise CloudBrowserUnavailableError(self._last_error)
                dbg_addr = parse_cdp_debugger_address(cdp_url)
                options.debugger_address = dbg_addr
                owns_browser = False
                logger.info("Connecting CloudBrowserBridge to shared CDP %s", dbg_addr)
            else:
                if not browser_path:
                    self._last_error = "未找到可用的 Chromium/Chrome 可执行文件，请配置 M7A_BROWSER_PATH"
                    raise CloudBrowserUnavailableError(self._last_error)
                options.binary_location = browser_path
                profile_dir = resolve_account_profile_dir(cfg.get("profile_root") or "browser_profiles", tag)
                profile_dir.mkdir(parents=True, exist_ok=True)
                for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile"):
                    lp = profile_dir / lock_name
                    if lp.exists() or lp.is_symlink():
                        try:
                            lp.unlink()
                        except OSError:
                            pass
                options.add_argument(f"--user-data-dir={profile_dir}")
                options.add_argument("--profile-directory=Default")
                options.add_argument("--lang=zh-CN")
                options.add_argument("--disable-infobars")
                options.add_argument("--disable-blink-features=AutomationControlled")
                options.add_argument("--window-size=1920,1080")
                options.add_argument("--force-device-scale-factor=1")
                options.add_argument("--autoplay-policy=no-user-gesture-required")
                if bool(cfg.get("headless", True)):
                    options.add_argument("--headless=new")
                if bool(cfg.get("mute_audio", True)):
                    options.add_argument("--mute-audio")
                if sys.platform != "win32":
                    options.add_argument("--no-sandbox")
                    options.add_argument("--disable-setuid-sandbox")
                    options.add_argument("--disable-dev-shm-usage")
                owns_browser = True
                logger.info("Launching standalone Chromium (%s) for account=%s", browser_path, tag)

            service = (
                ChromeService(executable_path=driver_path, log_output=os.devnull)
                if driver_path
                else ChromeService(log_output=os.devnull)
            )
            try:
                self._driver = webdriver.Chrome(service=service, options=options)
            except Exception as exc:
                cleanup_webdriver_service(service)
                self._last_error = f"浏览器启动/连接失败: {exc}"
                self._driver = None
                self._owns_browser = False
                raise CloudBrowserUnavailableError(self._last_error) from exc

            self._owns_browser = owns_browser
            self._account_tag = tag
            self._connected_cdp_url = cdp_url
            self._last_error = ""
            self._new_doc_script_ids.clear()
            try:
                res = self._driver.execute_cdp_cmd(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {"source": _DISABLE_POINTER_LOCK_JS, "runImmediately": True},
                )
                if isinstance(res, dict) and res.get("identifier"):
                    self._new_doc_script_ids.append(str(res["identifier"]))
            except Exception:
                pass
            if navigate:
                self._ensure_cloud_tab_locked(target_url)
            self._apply_viewport_locked()
            self._inject_initial_local_storage_locked()
            return self.get_status(live=True)

    def _ensure_cloud_tab_locked(self, target_url: str) -> None:
        if self._driver is None:
            return
        try:
            handles = list(self._driver.window_handles or [])
            matched = None
            for h in handles:
                self._driver.switch_to.window(h)
                if url_matches_target(self._driver.current_url or "", target_url):
                    matched = h
                    break
            if matched is None and handles:
                self._driver.switch_to.window(handles[0])
            if not url_matches_target(self._driver.current_url or "", target_url):
                self._driver.get(target_url)
        except Exception as exc:
            logger.warning("Failed to navigate cloud tab: %s", exc)

    def _apply_viewport_locked(self) -> None:
        if self._driver is None:
            return
        try:
            self._driver.execute_cdp_cmd(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": self.VIEWPORT_WIDTH,
                    "height": self.VIEWPORT_HEIGHT,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
            )
        except Exception as exc:
            logger.debug("setDeviceMetricsOverride failed: %s", exc)

    def _inject_initial_local_storage_locked(self) -> None:
        if self._driver is None:
            return
        init_file = self.repo_root / "assets" / "config" / "initial_local_storage.json"
        if not init_file.is_file():
            return
        try:
            already = self._driver.execute_script(
                "return !!window.localStorage.getItem('clgm_web_app_settings_hkrpg_cn');"
            )
            if already:
                return
            data = json.loads(init_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in data.items():
                    self._driver.execute_script("window.localStorage.setItem(arguments[0], arguments[1]);", k, v)
        except Exception:
            pass

    def _remove_new_doc_scripts_locked(self) -> None:
        ids = list(self._new_doc_script_ids)
        self._new_doc_script_ids.clear()
        if not ids or self._driver is None:
            return
        for sid in ids:
            try:
                self._driver.execute_cdp_cmd(
                    "Page.removeScriptToEvaluateOnNewDocument",
                    {"identifier": sid},
                )
            except Exception:
                pass

    def _release_driver_locked(self, *, close_browser: bool) -> None:
        drv, self._driver = self._driver, None
        owns = self._owns_browser
        self._owns_browser = False
        self._connected_cdp_url = ""
        self._new_doc_script_ids.clear()
        if drv is None:
            return
        executor = getattr(drv, "command_executor", None)
        if close_browser and owns:
            try:
                drv.quit()
            except Exception:
                cleanup_webdriver_service(getattr(drv, "service", None))
            finally:
                if executor is not None and hasattr(executor, "close"):
                    try:
                        executor.close()
                    except Exception:
                        pass
            return
        # Detach without closing external shared Chromium: close urllib3 pool and
        # terminate/reap only our chromedriver service process.
        if executor is not None and hasattr(executor, "close"):
            try:
                executor.close()
            except Exception:
                pass
        cleanup_webdriver_service(getattr(drv, "service", None))

    def detach_for_worker(self) -> None:
        """Release chromedriver handle before launching an isolated task worker subprocess.

        When a dedicated login CDP browser (:9223) is active and CloudBrowserBridge is attached
        to it (not the task CDP :9222), keep the login bridge intact so concurrent login works.
        """
        with self._lock:
            if self._driver is None:
                return
            if not self._owns_browser and self.has_dedicated_login_cdp():
                task_cdp = self._cdp_url()
                if self._connected_cdp_url and self._connected_cdp_url != task_cdp:
                    logger.info(
                        "Keeping dedicated login CDP bridge (%s) alive while task worker uses %s",
                        self._connected_cdp_url,
                        task_cdp or "standalone",
                    )
                    return
            # In standalone mode, close the browser so the worker can lock the same profile cleanly.
            # In shared single-CDP mode, remove injected scripts and detach chromedriver while keeping Chromium alive.
            if not self._owns_browser:
                self._remove_new_doc_scripts_locked()
            self._release_driver_locked(close_browser=self._owns_browser)

    def stop(self, *, navigate_blank: bool = True) -> dict[str, Any]:
        with self._lock:
            if self._driver is not None:
                if not self._owns_browser:
                    self._remove_new_doc_scripts_locked()
                if not self._owns_browser and navigate_blank:
                    try:
                        self._driver.execute_cdp_cmd("Emulation.clearDeviceMetricsOverride", {})
                    except Exception:
                        pass
                    try:
                        handles = list(self._driver.window_handles or [])
                        if len(handles) > 1:
                            keep = handles[0]
                            for extra in handles[1:]:
                                try:
                                    self._driver.switch_to.window(extra)
                                    self._driver.close()
                                except Exception:
                                    pass
                            try:
                                self._driver.switch_to.window(keep)
                            except Exception:
                                pass
                        elif handles:
                            try:
                                self._driver.switch_to.window(handles[0])
                            except Exception:
                                pass
                    except Exception:
                        pass
                    try:
                        self._driver.get("about:blank")
                    except Exception:
                        pass
                self._release_driver_locked(close_browser=self._owns_browser)
            self._qr_bytes = b""
            self._qr_link = ""
            self._qr_updated_at = 0.0
            self._native_qr_last_status = ""
            if self._native_qr_client is not None:
                try:
                    self._native_qr_client._qr_ticket = ""
                except Exception:
                    pass
            self._last_state = "stopped"
            self._last_cloud_quota = None
            return self.get_status(live=False)

    def restart(self, *, account_tag: str | None = None) -> dict[str, Any]:
        self.stop(navigate_blank=True)
        return self.start(account_tag=account_tag)

    def get_status(self, *, live: bool = True) -> dict[str, Any]:
        with self._lock:
            task_cdp_url = self._cdp_url()
            login_cdp_url = self._login_cdp_url()
            cdp_url = self._connected_cdp_url or login_cdp_url or task_cdp_url
            connected = self.is_connected()
            state = self._last_state if not connected else "unknown"
            logged_in = self._last_logged_in if not connected else False
            paid_min: int | None = None
            free_min: int | None = None
            aid = ""
            url = ""
            cloud_quota = (
                dict(self._last_cloud_quota)
                if (connected and not live and isinstance(self._last_cloud_quota, dict))
                else make_empty_cloud_quota()
            )

            if connected and live:
                try:
                    self._driver.switch_to.default_content()
                except Exception:
                    pass
                try:
                    url = str(self._driver.current_url or "")
                    info = self._driver.execute_script(_ENTRY_STATE_JS) or {}
                    state = str(info.get("state") or "unknown")
                    logged_in = bool(info.get("logged_in", False))
                    self._last_state = state
                    self._last_logged_in = logged_in
                    if not logged_in or state == "login":
                        self._last_cloud_quota = None
                        cloud_quota = make_empty_cloud_quota()
                    elif state in ("signed_in_lobby", "lobby", "select_queue"):
                        probed, aid = probe_cloud_quota(self._driver)
                        if probed.get("checked"):
                            self._last_cloud_quota = dict(probed)
                            cloud_quota = probed
                        elif isinstance(self._last_cloud_quota, dict):
                            cloud_quota = dict(self._last_cloud_quota)
                        paid_min = cloud_quota.get("paid_minutes")
                        free_min = cloud_quota.get("free_minutes")
                    else:
                        dlg_quota, _ = probe_cloud_quota(self._driver, dialog_only=True)
                        if dlg_quota.get("exhausted") is True:
                            self._last_cloud_quota = dict(dlg_quota)
                            cloud_quota = dlg_quota
                        elif isinstance(self._last_cloud_quota, dict):
                            cloud_quota = dict(self._last_cloud_quota)
                        paid_min = cloud_quota.get("paid_minutes")
                        free_min = cloud_quota.get("free_minutes")
                    self._last_error = ""
                except Exception as exc:
                    self._last_error = str(exc)

            qr_file = self.logs_dir / "qrcode_login.png"
            qr_available = bool(self._qr_bytes) or qr_file.is_file()
            return {
                "connected": connected,
                "cdp_mode": bool(cdp_url),
                "cdp_url": cdp_url,
                "task_cdp_url": task_cdp_url,
                "login_cdp_url": login_cdp_url,
                "dual_browser": self.has_dedicated_login_cdp(),
                "cdp_reachable": self._probe_cdp_endpoint(cdp_url) if cdp_url else False,
                "account_tag": self._account_tag,
                "url": url,
                "state": state,
                "logged_in": logged_in,
                "aid": aid,
                "remaining_paid_minutes": paid_min,
                "remaining_free_minutes": free_min,
                "remaining_total_minutes": (
                    cloud_quota.get("remaining_minutes")
                    if cloud_quota.get("remaining_minutes") is not None
                    else (
                        (paid_min or 0) + (free_min or 0)
                        if (paid_min is not None or free_min is not None)
                        else None
                    )
                ),
                "cloud_quota": cloud_quota,
                "qr_available": qr_available,
                "qr_link": self._qr_link,
                "last_error": self._last_error,
            }

    def capture_png(self) -> bytes | None:
        with self._lock:
            if not self.is_connected():
                return None
            try:
                res = self._driver.execute_cdp_cmd("Page.captureScreenshot", {"format": "png"})
                data = res.get("data") if isinstance(res, dict) else None
                return base64.b64decode(data) if data else None
            except Exception as exc:
                logger.debug("capture_png failed: %s", exc)
                return None

    def capture_jpeg(self, *, quality: int = 75, width: int | None = None) -> bytes | None:
        with self._lock:
            if not self.is_connected():
                return None
            try:
                q = max(20, min(100, int(quality)))
                res = self._driver.execute_cdp_cmd("Page.captureScreenshot", {"format": "jpeg", "quality": q})
                raw_b64 = res.get("data") if isinstance(res, dict) else None
                if not raw_b64:
                    return None
                raw = base64.b64decode(raw_b64)
                if width and width > 0 and width < self.VIEWPORT_WIDTH:
                    from PIL import Image

                    with Image.open(io.BytesIO(raw)) as im:
                        ratio = width / float(im.width)
                        new_h = max(1, int(im.height * ratio))
                        with im.resize((width, new_h), Image.Resampling.BILINEAR) as resized:
                            buf = io.BytesIO()
                            resized.save(buf, format="JPEG", quality=q)
                            return buf.getvalue()
                return raw
            except Exception as exc:
                logger.debug("capture_jpeg failed: %s", exc)
                return None

    # ── Cloud Game Login (QR Code + Stepwise Phone/Captcha) ─────────────────

    def _merge_login_result(self, *, ok: bool, message: str) -> dict[str, Any]:
        res = self.login_status()
        res["ok"] = bool(ok)
        res["message"] = message
        return res

    def login_open(self, *, force: bool = False, timeout: float = 10.0, account_tag: str | None = None) -> dict[str, Any]:
        with self._lock:
            if self.is_native_transport_mode():
                client = self._get_native_login_client_locked(account_tag)
                if force:
                    client._qr_ticket = ""
                    self._native_qr_last_status = ""
                logged_in, quota = client.verify_native_login()
                self._last_logged_in = bool(logged_in)
                self._last_state = "signed_in_lobby" if logged_in else "login"
                self._last_cloud_quota = dict(quota) if logged_in else None
                self._native_aid = str(client.aid or client.open_id or "") if logged_in else ""
                return self._merge_login_result(
                    ok=True,
                    message="已登录云·星穹铁道（原生协议）" if logged_in else "原生协议登录就绪，请扫码登录",
                )
            self.start(account_tag=account_tag, navigate=True)
            if force:
                try:
                    self._driver.refresh()
                except Exception:
                    pass
            deadline = time.monotonic() + max(1.0, float(timeout))
            status = self.get_status(live=True)
            while time.monotonic() < deadline:
                if status["state"] in ("login", "signed_in_lobby", "game_running", "in_queue", "game_loading"):
                    break
                time.sleep(0.4)
                status = self.get_status(live=True)
            return self._merge_login_result(
                ok=True,
                message="已登录云·星穹铁道" if status["logged_in"] else f"当前状态: {status['state']}",
            )

    def login_status(self) -> dict[str, Any]:
        with self._lock:
            if self.is_native_transport_mode() and not self.is_connected():
                client = self._get_native_login_client_locked()
                error_message = ""
                qr_expired = False
                qr_scanned = False
                qr_visible = bool(getattr(client, "_qr_ticket", ""))
                logged_in = bool(self._last_logged_in)
                quota = dict(self._last_cloud_quota) if isinstance(self._last_cloud_quota, dict) else make_empty_cloud_quota()

                if getattr(client, "_qr_ticket", ""):
                    now = time.monotonic()
                    if now - self._native_qr_last_poll_at >= 1.5:
                        self._native_qr_last_poll_at = now
                        try:
                            poll = client.passport_qr_poll(persist=True)
                            self._native_qr_last_status = str(poll.get("status") or "")
                            if poll.get("logged_in"):
                                logged_in = True
                                self._last_logged_in = True
                                self._last_state = "signed_in_lobby"
                                self._native_aid = str(poll.get("aid") or client.aid or client.open_id or "")
                                if isinstance(poll.get("cloud_quota"), dict):
                                    quota = dict(poll["cloud_quota"])
                                    self._last_cloud_quota = dict(quota)
                                qr_visible = False
                        except Exception as exc:
                            error_message = str(exc)
                    if not logged_in:
                        st_code = self._native_qr_last_status
                        qr_scanned = st_code == "Scanned"
                        qr_expired = st_code in ("Expired", "Failed", "Disabled", "Cancel", "Cancelled")
                elif not logged_in:
                    logged_in, quota = client.verify_native_login()
                    self._last_logged_in = bool(logged_in)
                    self._last_state = "signed_in_lobby" if logged_in else "login"
                    self._last_cloud_quota = dict(quota) if logged_in else None
                    self._native_aid = str(client.aid or client.open_id or "") if logged_in else ""

                stage = (
                    "logged_in"
                    if logged_in
                    else ("qr_scanned" if qr_scanned else ("qr_expired" if qr_expired else ("qr_ready" if qr_visible else "login")))
                )
                return {
                    "ok": True,
                    "logged_in": logged_in,
                    "stage": stage,
                    "state": "signed_in_lobby" if logged_in else "login",
                    "account_tag": self._account_tag,
                    "aid": self._native_aid,
                    "iframe_present": False,
                    "qr_visible": qr_visible,
                    "qr_expired": qr_expired,
                    "qr_scanned": qr_scanned,
                    "qr_available": bool(self._qr_bytes),
                    "qr_link": self._qr_link,
                    "captcha_required": False,
                    "captcha": {"active": False, "box": None, "hint": ""},
                    "cloud_quota": quota,
                    "native_qr": True,
                    "error_message": error_message or self._last_error,
                }

            base = self.get_status(live=True)
            iframe_present = False
            qr_visible = False
            qr_expired = False
            qr_scanned = False
            captcha_required = False
            captcha_box: dict[str, float] | None = None
            error_message = ""

            if base["connected"]:
                try:
                    from selenium.webdriver.common.by import By

                    self._driver.switch_to.default_content()
                    iframes = self._driver.find_elements(By.ID, "mihoyo-login-platform-iframe")
                    if iframes:
                        iframe_present = True
                        self._driver.switch_to.frame(iframes[0])
                        try:
                            qr_imgs = self._driver.find_elements(By.CSS_SELECTOR, "img.qr-loaded")
                            qr_visible = any(el.is_displayed() for el in qr_imgs)
                            exp = self._driver.find_elements(By.CSS_SELECTOR, "div.qr-expired")
                            qr_expired = any(el.is_displayed() for el in exp)
                            scanned = self._driver.find_elements(By.XPATH, "//*[contains(text(), '扫码成功')]")
                            qr_scanned = any(el.is_displayed() for el in scanned)
                            err_els = self._driver.find_elements(By.CSS_SELECTOR, ".error-tip, .mhy-toast, .el-message__content")
                            for el in err_els:
                                txt = (el.text or "").strip()
                                if txt:
                                    error_message = txt
                                    break
                        finally:
                            self._driver.switch_to.default_content()

                    # Check Geetest / miHoYo captcha overlay on top document
                    cap_info = self._driver.execute_script(
                        """
                        const sels = ['.geetest_panel_box', '.geetest_box', '.geetest_popup_box', '.mhy-captcha'];
                        for (const s of sels) {
                          const el = document.querySelector(s);
                          if (el && el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden') {
                            const r = el.getBoundingClientRect();
                            return { active: true, box: { x: r.x, y: r.y, width: r.width, height: r.height } };
                          }
                        }
                        return { active: false, box: null };
                        """
                    )
                    if isinstance(cap_info, dict) and cap_info.get("active"):
                        captcha_required = True
                        captcha_box = cap_info.get("box")
                except Exception as exc:
                    error_message = str(exc)
                    try:
                        self._driver.switch_to.default_content()
                    except Exception:
                        pass

            stage = (
                "logged_in"
                if base["logged_in"]
                else (
                    "captcha"
                    if captcha_required
                    else (
                        "qr_scanned"
                        if qr_scanned
                        else (
                            "qr_expired"
                            if qr_expired
                            else ("qr_ready" if qr_visible else ("login_dialog" if iframe_present else base["state"]))
                        )
                    )
                )
            )
            return {
                "ok": True,
                "logged_in": base["logged_in"],
                "stage": stage,
                "state": base["state"],
                "account_tag": base["account_tag"],
                "aid": base.get("aid", ""),
                "iframe_present": iframe_present,
                "qr_visible": qr_visible,
                "qr_expired": qr_expired,
                "qr_scanned": qr_scanned,
                "qr_available": base["qr_available"],
                "qr_link": self._qr_link,
                "captcha_required": captcha_required,
                "captcha": {"active": captcha_required, "box": captcha_box, "hint": "请在画面中完成滑块/点选验证" if captcha_required else ""},
                "cloud_quota": base.get("cloud_quota") or make_empty_cloud_quota(),
                "error_message": error_message or base.get("last_error", ""),
            }

    def login_qrcode_start(self, *, timeout: float = 12.0, account_tag: str | None = None) -> dict[str, Any]:
        with self._lock:
            if self.is_native_transport_mode():
                client = self._get_native_login_client_locked(account_tag)
                logged_in, quota = client.verify_native_login()
                if logged_in:
                    self._last_logged_in = True
                    self._last_state = "signed_in_lobby"
                    self._last_cloud_quota = dict(quota)
                    self._native_aid = str(client.aid or client.open_id or "")
                    st = self.login_status()
                    return {"ok": True, "message": "账号已登录，无需扫码", **st}
                try:
                    qr = client.passport_qr_create()
                    png_bytes = bytes(qr.get("png_bytes") or b"")
                    if png_bytes:
                        self._store_qr_bytes_locked(png_bytes)
                    self._qr_link = str(qr.get("url") or self._qr_link or "")
                    self._native_qr_last_status = "Created"
                    self._native_qr_last_poll_at = time.monotonic()
                    self._last_logged_in = False
                    self._last_state = "login"
                    self._last_error = ""
                except Exception as exc:
                    self._last_error = f"原生协议获取二维码失败: {exc}"
                    return self._merge_login_result(ok=False, message=self._last_error)
                res = self.login_status()
                res["message"] = "原生协议二维码已就绪，请使用米游社 APP 扫描登录"
                return res

            self.login_open(force=False, timeout=timeout, account_tag=account_tag)
            st = self.login_status()
            if st["logged_in"]:
                return {"ok": True, "message": "账号已登录，无需扫码", **st}

            from selenium.webdriver.common.by import By
            from selenium.webdriver.support import expected_conditions as EC
            from selenium.webdriver.support.ui import WebDriverWait

            try:
                self._driver.switch_to.default_content()
                iframe = WebDriverWait(self._driver, timeout).until(
                    EC.presence_of_element_located((By.ID, "mihoyo-login-platform-iframe"))
                )
                self._driver.switch_to.frame(iframe)
                # Switch to QR tab if qr image is not yet visible
                existing_qr = self._driver.find_elements(By.CSS_SELECTOR, "img.qr-loaded")
                if not any(el.is_displayed() for el in existing_qr):
                    btn = WebDriverWait(self._driver, 5).until(
                        EC.element_to_be_clickable((By.CSS_SELECTOR, "div.qr-login-btn"))
                    )
                    btn.click()
                    time.sleep(0.5)

                qr_img = WebDriverWait(self._driver, 10).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "img.qr-loaded"))
                )
                time.sleep(0.6)
                png_bytes = self._extract_qr_png_locked(qr_img)
                self._store_qr_bytes_locked(png_bytes)
            except Exception as exc:
                self._last_error = f"获取二维码失败: {exc}"
                return self._merge_login_result(ok=False, message=self._last_error)
            finally:
                try:
                    self._driver.switch_to.default_content()
                except Exception:
                    pass

            res = self.login_status()
            res["message"] = "二维码已就绪，请使用米游社 APP 扫描登录"
            return res

    def login_qrcode_refresh(self) -> dict[str, Any]:
        with self._lock:
            if self.is_native_transport_mode():
                client = self._get_native_login_client_locked()
                client._qr_ticket = ""
                self._native_qr_last_status = ""
                return self.login_qrcode_start(account_tag=self._native_qr_account_tag or None)
            if not self.is_connected():
                return self.login_qrcode_start()
            from selenium.webdriver.common.by import By
            from selenium.webdriver.support import expected_conditions as EC
            from selenium.webdriver.support.ui import WebDriverWait

            try:
                self._driver.switch_to.default_content()
                iframe = WebDriverWait(self._driver, 5).until(
                    EC.presence_of_element_located((By.ID, "mihoyo-login-platform-iframe"))
                )
                self._driver.switch_to.frame(iframe)
                wraps = self._driver.find_elements(By.CSS_SELECTOR, "div.qr-wrap")
                if wraps:
                    wraps[0].click()
                    time.sleep(1.0)
                qr_img = WebDriverWait(self._driver, 10).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "img.qr-loaded"))
                )
                png_bytes = self._extract_qr_png_locked(qr_img)
                self._store_qr_bytes_locked(png_bytes)
            except Exception:
                try:
                    self._driver.switch_to.default_content()
                except Exception:
                    pass
                return self.login_qrcode_start()
            finally:
                try:
                    self._driver.switch_to.default_content()
                except Exception:
                    pass
            res = self.login_status()
            res["message"] = "二维码已刷新"
            return res

    def _extract_qr_png_locked(self, qr_img: Any) -> bytes:
        src = qr_img.get_attribute("src") or ""
        if src.startswith("data:image") and "," in src:
            return base64.b64decode(src.split(",", 1)[1])
        if src.startswith("http"):
            with urllib.request.urlopen(src, timeout=10) as resp:
                return resp.read()
        return bytes(qr_img.screenshot_as_png)

    def _store_qr_bytes_locked(self, png_bytes: bytes) -> None:
        self._qr_bytes = png_bytes
        self._qr_updated_at = time.time()
        self._qr_link = _decode_qr_url(png_bytes)
        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            (self.logs_dir / "qrcode_login.png").write_bytes(png_bytes)
        except Exception as exc:
            logger.debug("Failed to persist qrcode_login.png: %s", exc)

    def get_qrcode_image(self) -> bytes | None:
        with self._lock:
            qr_file = self.logs_dir / "qrcode_login.png"
            if qr_file.is_file():
                try:
                    mtime = qr_file.stat().st_mtime
                    if mtime >= self._qr_updated_at or not self._qr_bytes:
                        return qr_file.read_bytes()
                except OSError:
                    pass
            if self._qr_bytes:
                return self._qr_bytes
            return None

    def login_input_phone(self, phone: str, *, agree: bool = True) -> dict[str, Any]:
        cleaned = re.sub(r"\D+", "", phone or "")
        if len(cleaned) < 6:
            return {"ok": False, "message": "请输入有效的手机号"}
        with self._lock:
            if not self.is_connected():
                self.login_open()
            from selenium.webdriver.common.by import By

            try:
                self._driver.switch_to.default_content()
                iframe = self._driver.find_element(By.ID, "mihoyo-login-platform-iframe")
                self._driver.switch_to.frame(iframe)
                # Ensure SMS login tab is active
                for tab in self._driver.find_elements(By.CSS_SELECTOR, ".tab-item, .login-tab-item"):
                    if "短信" in (tab.text or ""):
                        tab.click()
                        time.sleep(0.3)
                        break
                inp = self._driver.find_element(By.CSS_SELECTOR, "input[type='tel'], input[placeholder*='手机']")
                inp.clear()
                inp.send_keys(cleaned)
                if agree:
                    checks = self._driver.find_elements(By.CSS_SELECTOR, ".el-checkbox__input:not(.is-checked), input[type='checkbox']")
                    for cb in checks:
                        if cb.is_displayed():
                            try:
                                if cb.tag_name.lower() == "input" and cb.is_selected():
                                    continue
                                cb.click()
                            except Exception:
                                pass
                return self._merge_login_result(ok=True, message="已填入手机号")
            except Exception as exc:
                return self._merge_login_result(ok=False, message=f"填入手机号失败: {exc}")
            finally:
                try:
                    self._driver.switch_to.default_content()
                except Exception:
                    pass

    def login_send_code(self, *, timeout: float = 4.0) -> dict[str, Any]:
        with self._lock:
            if not self.is_connected():
                return {"ok": False, "message": "浏览器未启动"}
            from selenium.webdriver.common.by import By

            try:
                self._driver.switch_to.default_content()
                iframe = self._driver.find_element(By.ID, "mihoyo-login-platform-iframe")
                self._driver.switch_to.frame(iframe)
                btn = None
                for el in self._driver.find_elements(By.XPATH, "//*[contains(text(), '获取验证码') or contains(text(), '发送验证码')]"):
                    if el.is_displayed():
                        btn = el
                        break
                if btn is None:
                    return self._merge_login_result(ok=False, message="未找到获取验证码按钮")
                btn.click()
                time.sleep(min(timeout, 2.0))
                return self._merge_login_result(ok=True, message="已触发获取验证码（若弹出滑块请在画面中完成）")
            except Exception as exc:
                return self._merge_login_result(ok=False, message=f"发送验证码失败: {exc}")
            finally:
                try:
                    self._driver.switch_to.default_content()
                except Exception:
                    pass

    def login_input_code(self, code: str) -> dict[str, Any]:
        cleaned = re.sub(r"\s+", "", code or "")
        if not cleaned:
            return {"ok": False, "message": "验证码不能为空"}
        with self._lock:
            if not self.is_connected():
                return {"ok": False, "message": "浏览器未启动"}
            from selenium.webdriver.common.by import By

            try:
                self._driver.switch_to.default_content()
                iframe = self._driver.find_element(By.ID, "mihoyo-login-platform-iframe")
                self._driver.switch_to.frame(iframe)
                inp = self._driver.find_element(By.CSS_SELECTOR, "input[placeholder*='验证码'], input[maxlength='6']")
                inp.clear()
                inp.send_keys(cleaned)
                return self._merge_login_result(ok=True, message="已填入短信验证码")
            except Exception as exc:
                return self._merge_login_result(ok=False, message=f"填入验证码失败: {exc}")
            finally:
                try:
                    self._driver.switch_to.default_content()
                except Exception:
                    pass

    def login_submit(self, *, account_tag: str = "default", timeout: float = 15.0) -> dict[str, Any]:
        with self._lock:
            if not self.is_connected():
                return {"ok": False, "logged_in": False, "message": "浏览器未启动"}
            from selenium.webdriver.common.by import By

            try:
                self._driver.switch_to.default_content()
                iframes = self._driver.find_elements(By.ID, "mihoyo-login-platform-iframe")
                if iframes:
                    self._driver.switch_to.frame(iframes[0])
                    for el in self._driver.find_elements(By.CSS_SELECTOR, "button[type='submit'], .mhy-button, .login-btn"):
                        if el.is_displayed():
                            el.click()
                            break
                    self._driver.switch_to.default_content()
            except Exception:
                try:
                    self._driver.switch_to.default_content()
                except Exception:
                    pass

            deadline = time.monotonic() + max(1.0, float(timeout))
            while time.monotonic() < deadline:
                st = self.login_status()
                if st.get("logged_in"):
                    st["message"] = "云·星穹铁道登录成功"
                    return st
                time.sleep(0.5)
            st = self.login_status()
            st["ok"] = False
            st["message"] = st.get("error_message") or "登录尚未生效，请检查扫码/验证码或完成滑块验证"
            return st

    def login_get_captcha_image(self) -> bytes | None:
        with self._lock:
            st = self.login_status()
            if not st.get("captcha_required"):
                return None
            png = self.capture_png()
            if not png:
                return None
            box = (st.get("captcha") or {}).get("box")
            if isinstance(box, dict) and box.get("width", 0) > 10 and box.get("height", 0) > 10:
                try:
                    from PIL import Image

                    with Image.open(io.BytesIO(png)) as im:
                        left = max(0, int(box["x"]))
                        top = max(0, int(box["y"]))
                        right = min(im.width, int(box["x"] + box["width"]))
                        bottom = min(im.height, int(box["y"] + box["height"]))
                        if right > left and bottom > top:
                            with im.crop((left, top, right, bottom)) as cropped:
                                buf = io.BytesIO()
                                cropped.save(buf, format="PNG")
                                return buf.getvalue()
                except Exception:
                    pass
            return png

    def login_interact_captcha(self, action: str, params: dict[str, Any], *, wait_after: float = 1.2) -> dict[str, Any]:
        act = (action or "").strip().lower()
        if act == "refresh":
            ok, msg, _ = self.operator_call("reload", {})
            time.sleep(min(wait_after, 2.0))
            return self._merge_login_result(ok=ok, message=msg)
        st = self.login_status()
        box = (st.get("captcha") or {}).get("box") or {}
        rel = bool(params.get("relative_to_box", False))
        ox = float(box.get("x", 0.0)) if rel else 0.0
        oy = float(box.get("y", 0.0)) if rel else 0.0
        if act == "click":
            ok, msg, _ = self.operator_call(
                "click", {"x": ox + float(params.get("x", 0)), "y": oy + float(params.get("y", 0))}
            )
        elif act == "drag":
            ok, msg, _ = self.operator_call(
                "drag",
                {
                    "x1": ox + float(params.get("x1", 0)),
                    "y1": oy + float(params.get("y1", 0)),
                    "x2": ox + float(params.get("x2", 0)),
                    "y2": oy + float(params.get("y2", 0)),
                    "steps": int(params.get("steps", 14)),
                },
            )
        else:
            return {"ok": False, "message": f"不支持的验证码交互动作: {action}"}
        time.sleep(max(0.1, min(wait_after, 3.0)))
        return self._merge_login_result(ok=ok, message=msg)

    def enter_game(self, *, timeout: float = 120.0, use_paid_time: bool = False) -> dict[str, Any]:
        with self._lock:
            if not self.is_connected():
                self.start()
            st = self.get_status(live=True)
            if not st["logged_in"]:
                return {"ok": False, "message": "云游戏尚未登录，请先扫码或手机号登录", "status": st}
            if (st.get("cloud_quota") or {}).get("exhausted") is True:
                return {
                    "ok": False,
                    "result": "no_playtime",
                    "message": NO_PLAYTIME_ERROR_MESSAGE,
                    "cloud_quota": st.get("cloud_quota"),
                    "status": st,
                }
            if st["state"] == "game_running":
                return {"ok": True, "message": "已在云游戏画面中", "status": st}
            try:
                self._driver.execute_script(
                    """
                    const closeBtn = document.querySelector('div.guide-close-btn__x');
                    if (closeBtn) closeBtn.click();
                    const startBtn = document.querySelector('div.wel-card__content--start');
                    if (startBtn) startBtn.click();
                    """
                )
            except Exception as exc:
                return {"ok": False, "message": f"点击进入游戏失败: {exc}", "status": self.get_status(live=True)}

            deadline = time.monotonic() + max(5.0, float(timeout))
            while time.monotonic() < deadline:
                cur = self.get_status(live=True)
                if (cur.get("cloud_quota") or {}).get("exhausted") is True:
                    return {
                        "ok": False,
                        "result": "no_playtime",
                        "message": NO_PLAYTIME_ERROR_MESSAGE,
                        "cloud_quota": cur.get("cloud_quota"),
                        "status": cur,
                    }
                if cur["state"] == "select_queue":
                    q_idx = 0 if use_paid_time and (cur.get("remaining_paid_minutes") or 0) > 0 else 1
                    try:
                        self._driver.execute_script(
                            """
                            const dialog = Array.from(document.querySelectorAll("[aria-labelledby*='请选择排队队列']"))
                              .find(el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible');
                            dialog?.getElementsByClassName("coin-prior-choose-item-include-info")[arguments[0]]?.click();
                            """,
                            q_idx,
                        )
                    except Exception:
                        pass
                if cur["state"] == "game_running":
                    self._apply_viewport_locked()
                    return {"ok": True, "message": "已成功进入云·星穹铁道", "status": cur}
                time.sleep(1.5)
            return {"ok": False, "message": "等待进入游戏超时", "status": self.get_status(live=True)}

    # ── Remote CDP Operator (aligned with SRA & OK-WW) ──────────────────────

    @staticmethod
    def operator_methods() -> list[dict[str, Any]]:
        return [
            {"name": "click", "params": {"x": "float", "y": "float", "button": "left|right|middle"}},
            {"name": "double_click", "params": {"x": "float", "y": "float"}},
            {"name": "move", "params": {"x": "float", "y": "float"}},
            {"name": "drag", "params": {"x1": "float", "y1": "float", "x2": "float", "y2": "float", "steps": "int"}},
            {"name": "scroll", "params": {"x": "float", "y": "float", "delta_y": "float"}},
            {"name": "key_press", "params": {"key": "string"}},
            {"name": "type_text", "params": {"text": "string"}},
            {"name": "reload", "params": {}},
            {"name": "navigate", "params": {"url": "string"}},
        ]

    def operator_call(self, method: str, params: dict[str, Any] | None = None) -> tuple[bool, str, Any]:
        p = params if isinstance(params, dict) else {}
        m = (method or "").strip().lower()
        with self._lock:
            if not self.is_connected():
                return False, "Browser is not connected", None
            try:
                if m == "click":
                    x, y = float(p.get("x", 0)), float(p.get("y", 0))
                    btn = str(p.get("button", "left"))
                    self._cdp_mouse("mouseMoved", x, y, "none", 0)
                    self._cdp_mouse("mousePressed", x, y, btn, 1)
                    time.sleep(0.04)
                    self._cdp_mouse("mouseReleased", x, y, btn, 1)
                    return True, f"clicked ({x:.0f}, {y:.0f})", {"x": x, "y": y}
                if m == "double_click":
                    x, y = float(p.get("x", 0)), float(p.get("y", 0))
                    self._cdp_mouse("mouseMoved", x, y, "none", 0)
                    for count in (1, 2):
                        self._cdp_mouse("mousePressed", x, y, "left", count)
                        self._cdp_mouse("mouseReleased", x, y, "left", count)
                        time.sleep(0.05)
                    return True, f"double clicked ({x:.0f}, {y:.0f})", {"x": x, "y": y}
                if m == "move":
                    x, y = float(p.get("x", 0)), float(p.get("y", 0))
                    self._cdp_mouse("mouseMoved", x, y, "none", 0)
                    return True, "moved", {"x": x, "y": y}
                if m == "drag":
                    x1, y1 = float(p.get("x1", 0)), float(p.get("y1", 0))
                    x2, y2 = float(p.get("x2", 0)), float(p.get("y2", 0))
                    steps = max(2, min(40, int(p.get("steps", 12))))
                    self._cdp_mouse("mouseMoved", x1, y1, "none", 0)
                    self._cdp_mouse("mousePressed", x1, y1, "left", 1)
                    for i in range(1, steps + 1):
                        nx = x1 + (x2 - x1) * (i / steps)
                        ny = y1 + (y2 - y1) * (i / steps)
                        self._cdp_mouse("mouseMoved", nx, ny, "left", 1)
                        time.sleep(0.015)
                    self._cdp_mouse("mouseReleased", x2, y2, "left", 1)
                    return True, "dragged", {"x1": x1, "y1": y1, "x2": x2, "y2": y2}
                if m == "scroll":
                    x, y = float(p.get("x", 960)), float(p.get("y", 540))
                    dy = float(p.get("delta_y", 120))
                    self._driver.execute_cdp_cmd(
                        "Input.dispatchMouseEvent",
                        {"type": "mouseWheel", "x": x, "y": y, "deltaX": 0, "deltaY": dy},
                    )
                    return True, "scrolled", {"delta_y": dy}
                if m == "key_press":
                    key = str(p.get("key", "")).strip()
                    if not key:
                        return False, "key is required", None
                    low = key.lower()
                    if low in _KEY_DEFINITIONS:
                        k_name, code, vk = _KEY_DEFINITIONS[low]
                        self._driver.execute_cdp_cmd(
                            "Input.dispatchKeyEvent",
                            {"type": "rawKeyDown", "key": k_name, "code": code, "windowsVirtualKeyCode": vk},
                        )
                        time.sleep(0.03)
                        self._driver.execute_cdp_cmd(
                            "Input.dispatchKeyEvent",
                            {"type": "keyUp", "key": k_name, "code": code, "windowsVirtualKeyCode": vk},
                        )
                    else:
                        self._driver.execute_cdp_cmd("Input.insertText", {"text": key})
                    return True, f"pressed {key}", {"key": key}
                if m == "type_text":
                    txt = str(p.get("text", ""))
                    self._driver.execute_cdp_cmd("Input.insertText", {"text": txt})
                    return True, "typed text", {"length": len(txt)}
                if m == "reload":
                    self._driver.refresh()
                    self._apply_viewport_locked()
                    return True, "reloaded", {"url": self._driver.current_url}
                if m == "navigate":
                    url = str(p.get("url", "")).strip()
                    if not url:
                        return False, "url is required", None
                    self._driver.get(url)
                    self._apply_viewport_locked()
                    return True, f"navigated to {url}", {"url": url}
                return False, f"Unknown operator method: {method}", None
            except Exception as exc:
                return False, str(exc), None

    def _cdp_mouse(self, event_type: str, x: float, y: float, button: str, click_count: int) -> None:
        self._driver.execute_cdp_cmd(
            "Input.dispatchMouseEvent",
            {
                "type": event_type,
                "x": x,
                "y": y,
                "button": button,
                "clickCount": click_count,
            },
        )
