"""Zero-invasion Headless Cloud Gaming HTTP Server plugin for March7thAssistant.

Aligns with ok-wuthering-waves (OK-WW) headless_cloud & StarRailAssistant (SRAServer)
so March7thAssistant can run standalone in Docker or managed by CloudGameManager
with shared Chromium CDP, per-account profile isolation, QR/SMS login, and Web Console.
"""

from __future__ import annotations

PLUGIN_VERSION = "1.0.0"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_STOPPED = 6
EXIT_PARTIAL = 10
EXIT_LOGIN_REQUIRED = 21
EXIT_ZERO_DURATION = 22


class HeadlessServerError(RuntimeError):
    """Base error raised by the headless server plugin."""


class CloudLoginRequiredError(HeadlessServerError):
    """Raised when cloud game session is not logged in."""


class CloudBrowserUnavailableError(HeadlessServerError):
    """Raised when browser or external CDP endpoint is unavailable."""
