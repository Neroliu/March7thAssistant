"""OK-WW & SRAServer aligned external HTTP API & Web Console server for March7thAssistant.

Separates pure-Python request dispatch (``HeadlessApiService``) from ASGI transport
(Starlette + Uvicorn, with stdlib ThreadingHTTPServer fallback) for clean testing and
seamless CloudGameManager gateway / reverse-proxy integration.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from plugins.headless_server import CloudBrowserUnavailableError, PLUGIN_VERSION
from plugins.headless_server.runtime import HeadlessRuntime

logger = logging.getLogger("headless_server.server")

STATIC_INDEX_PATH = Path(__file__).resolve().parent / "static" / "index.html"


def envelope(success: bool, message: str = "ok", data: Any = None) -> dict[str, Any]:
    """Standard SRAServer / OK-WW JSON response envelope."""
    return {"success": bool(success), "message": message, "data": data}


def build_openapi_spec() -> dict[str, Any]:
    """OpenAPI 3.0 spec exposed at /openapi.json."""
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "March7thAssistant Headless Cloud API",
            "version": PLUGIN_VERSION,
            "description": (
                "External HTTP API & Web Console for March7thAssistant Cloud Gaming "
                "(aligned with OK-WW Headless, SRAServer, and CloudGameManager)."
            ),
        },
        "paths": {
            "/api/health": {"get": {"summary": "Health check (unauthenticated)"}},
            "/api/auth": {"post": {"summary": "Verify access token"}},
            "/api/app/system-info": {"get": {"summary": "System, cloud game, and task status"}},
            "/api/tasks": {"get": {"summary": "List cloud-compatible March7thAssistant tasks"}},
            "/api/workflows": {"get": {"summary": "List saved custom workflows"}},
            "/api/tasks/{task_id}/config": {
                "get": {"summary": "Get task configuration schema & values"},
                "put": {"summary": "Update task configuration keys in config.yaml"},
            },
            "/api/tasks/{task_id}/config/reset": {"post": {"summary": "Reset a task's config keys to defaults"}},
            "/api/configs": {"get": {"summary": "List available March7thAssistant config profiles"}},
            "/api/configs/{name}": {
                "get": {"summary": "Read config.yaml (with secret fields masked)"},
                "put": {"summary": "Update config.yaml keys atomically"},
            },
            "/api/task/run": {"post": {"summary": "Run one or more tasks (or workflow) asynchronously"}},
            "/api/task/single": {"post": {"summary": "Run a single task (English ID or Chinese name)"}},
            "/api/task/stop": {"post": {"summary": "Stop running task cooperatively (with fallback kill)"}},
            "/api/task/pause": {"post": {"summary": "Pause running task via M7A pause_ctl"}},
            "/api/task/resume": {"post": {"summary": "Resume paused task via M7A pause_ctl"}},
            "/api/task/status": {"get": {"summary": "Get active/last task status"}},
            "/api/runs": {"get": {"summary": "List recent March7thAssistant run records"}},
            "/api/runs/{run_id}": {"get": {"summary": "Get run details and log tail"}},
            "/api/backend/restart": {"post": {"summary": "Restart cloud browser session"}},
            "/api/backend/stop": {"post": {"summary": "Stop tasks and detach/close browser"}},
            "/api/backend/logs": {"get": {"summary": "Fetch recent server & worker logs"}},
            "/api/backend/logs/stream": {"get": {"summary": "SSE real-time log stream"}},
            "/api/backend/screenshot": {"get": {"summary": "Capture current browser screen (JPEG/PNG)"}},
            "/api/cloudgame/status": {"get": {"summary": "Cloud HSR state & remaining playtime"}},
            "/api/cloudgame/start": {"post": {"summary": "Connect or start headless browser"}},
            "/api/cloudgame/stop": {"post": {"summary": "Leave cloud game and detach/close browser"}},
            "/api/cloudgame/enter": {"post": {"summary": "Click enter game and poll queue"}},
            "/api/cloudgame/reload": {"post": {"summary": "Reload cloud HSR page"}},
            "/api/cloudgame/qrcode": {"get": {"summary": "Fetch miHoYo QR login PNG (SRA-aligned)"}},
            "/api/cloudgame/login/status": {"get": {"summary": "Get cloud login stage, QR & captcha status"}},
            "/api/cloudgame/login/open": {"post": {"summary": "Open cloud HSR login page"}},
            "/api/cloudgame/login/qrcode/start": {"post": {"summary": "Switch to QR login and capture PNG"}},
            "/api/cloudgame/login/qrcode/image": {"get": {"summary": "Fetch latest QR login PNG"}},
            "/api/cloudgame/login/qrcode/refresh": {"post": {"summary": "Refresh expired QR login code"}},
            "/api/cloudgame/login/phone": {"post": {"summary": "Input phone number in SMS login tab"}},
            "/api/cloudgame/login/code/send": {"post": {"summary": "Trigger SMS login code"}},
            "/api/cloudgame/login/code/input": {"post": {"summary": "Input SMS verification code"}},
            "/api/cloudgame/login/submit": {"post": {"summary": "Submit login and verify signed-in state"}},
            "/api/cloudgame/login/captcha": {"get": {"summary": "Check active captcha state"}},
            "/api/cloudgame/login/captcha/image": {"get": {"summary": "Fetch active captcha PNG"}},
            "/api/cloudgame/login/captcha/interact": {"post": {"summary": "Forward click/drag/refresh to captcha"}},
            "/api/settings": {"get": {"summary": "Read headless server settings"}, "put": {"summary": "Update headless server settings"}},
            "/api/notify/test": {"post": {"summary": "Trigger March7thAssistant test notification task"}},
            "/api/operator/list": {"get": {"summary": "List remote CDP operator methods"}},
            "/api/operator/help/{method}": {"get": {"summary": "Describe an operator method"}},
            "/api/operator/call": {"post": {"summary": "Invoke a remote CDP operator method"}},
        },
    }


class HeadlessApiService:
    """Framework-agnostic API controller backing Starlette and stdlib HTTP servers."""

    def __init__(self, runtime: HeadlessRuntime, access_token: str | None = None):
        self.runtime = runtime
        if access_token is not None:
            self.access_token = access_token.strip()
        elif "M7A_ACCESS_TOKEN" in os.environ:
            self.access_token = os.environ["M7A_ACCESS_TOKEN"].strip()
        else:
            cfg_token = str((runtime.settings_store.get().get("server") or {}).get("access_token") or "").strip()
            self.access_token = cfg_token

    def is_authorized(
        self,
        *,
        auth_header: str = "",
        x_token_header: str = "",
        query_token: str = "",
    ) -> bool:
        if not self.access_token:
            return True
        candidate = ""
        if auth_header:
            parts = auth_header.strip().split(" ", 1)
            candidate = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else auth_header.strip()
        if not candidate and x_token_header:
            candidate = x_token_header.strip()
        if not candidate and query_token:
            candidate = query_token.strip()
        return bool(candidate) and secrets.compare_digest(candidate, self.access_token)

    def handle_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
        auth_header: str = "",
        x_token_header: str = "",
    ) -> tuple[int, dict[str, Any]]:
        m = method.upper()
        q = query or {}
        p = path.rstrip("/") or "/"
        payload = body if isinstance(body, dict) else {}

        # Unauthenticated endpoints
        if m == "GET" and p == "/api/health":
            return 200, envelope(
                True,
                "healthy",
                {
                    "status": "ok",
                    "app": "March7thAssistant",
                    "version": self.runtime.get_m7a_version(),
                    "plugin_version": PLUGIN_VERSION,
                },
            )
        if m == "GET" and p == "/openapi.json":
            return 200, build_openapi_spec()

        # Token verification endpoint (supports Bearer, X-Access-Token, body.token, ?token=)
        if m == "POST" and p == "/api/auth":
            tok = str(payload.get("token", ""))
            ok = self.is_authorized(
                auth_header=auth_header,
                x_token_header=x_token_header,
                query_token=tok or q.get("token", ""),
            )
            return (
                (200, envelope(True, "authorized", {"auth_required": bool(self.access_token)}))
                if ok
                else (401, envelope(False, "Invalid access token"))
            )

        if not self.is_authorized(
            auth_header=auth_header,
            x_token_header=x_token_header,
            query_token=q.get("token", ""),
        ):
            return 401, envelope(False, "Unauthorized: invalid or missing access token")

        try:
            # App / system info
            if m == "GET" and p == "/api/app/system-info":
                return 200, envelope(True, "ok", self.runtime.get_system_info())

            # Tasks & workflows
            if m == "GET" and p == "/api/tasks":
                return 200, envelope(True, "ok", self.runtime.task_catalog.list_tasks())
            if m == "GET" and p == "/api/workflows":
                return 200, envelope(True, "ok", self.runtime.task_catalog.list_workflows())
            if p.startswith("/api/tasks/"):
                rest = p[len("/api/tasks/") :]
                if m == "POST" and rest.endswith("/config/reset"):
                    task_id = unquote(rest[: -len("/config/reset")])
                    data = self.runtime.task_catalog.reset_task_config(task_id)
                    return 200, envelope(True, f"已重置任务配置：{data['name']}", data)
                if rest.endswith("/config"):
                    task_id = unquote(rest[: -len("/config")])
                    if m == "GET":
                        data = self.runtime.task_catalog.get_task_config(task_id)
                        return 200, envelope(True, "ok", data)
                    if m == "PUT":
                        data = self.runtime.task_catalog.update_task_config(task_id, payload)
                        return 200, envelope(True, f"已保存任务配置：{data['name']}", data)

            # Task execution & control
            if m == "GET" and p == "/api/task/status":
                return 200, envelope(True, "ok", self.runtime.get_task_status())
            if m == "POST" and p == "/api/task/run":
                workflow_name = str(payload.get("workflow_name") or "").strip()
                workflow_step_path = str(payload.get("workflow_step_path") or "").strip()
                tasks = payload.get("tasks") or (["main"] if not workflow_name else [])
                if not workflow_name and (not isinstance(tasks, list) or not tasks):
                    return 400, envelope(False, "tasks must be a non-empty list")
                res = self.runtime.run_tasks_async(
                    tasks,
                    workflow_name=workflow_name,
                    workflow_step_path=workflow_step_path,
                    account_tag=payload.get("account_tag"),
                    exit_browser_after=bool(payload.get("exit_browser_after", True)),
                    notify=bool(payload.get("notify", True)),
                )
                return (200 if res.get("started") else 409), envelope(
                    bool(res.get("started")), res.get("message", "tasks started"), res
                )
            if m == "POST" and p == "/api/task/single":
                task = payload.get("task")
                if not task:
                    return 400, envelope(False, "task is required")
                res = self.runtime.run_tasks_async(
                    [str(task)],
                    account_tag=payload.get("account_tag"),
                    exit_browser_after=bool(payload.get("exit_browser_after", True)),
                    notify=bool(payload.get("notify", True)),
                )
                return (200 if res.get("started") else 409), envelope(
                    bool(res.get("started")), res.get("message", "task started"), res
                )
            if m == "POST" and p == "/api/task/stop":
                return 200, envelope(True, "task stop requested", self.runtime.stop_tasks())
            if m == "POST" and p == "/api/task/pause":
                res = self.runtime.pause_tasks()
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/task/resume":
                res = self.runtime.resume_tasks()
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)

            # Run history
            if m == "GET" and p == "/api/runs":
                limit = int(q.get("limit", "20"))
                return 200, envelope(True, "ok", self.runtime.list_runs(limit=limit))
            if m == "GET" and p.startswith("/api/runs/"):
                run_id = unquote(p[len("/api/runs/") :])
                rec = self.runtime.get_run(run_id)
                if rec is None:
                    return 404, envelope(False, f"Run '{run_id}' not found")
                return 200, envelope(True, "ok", rec)

            # Configs (config.yaml)
            if m == "GET" and p == "/api/configs":
                return 200, envelope(True, "ok", ["default"])
            if p.startswith("/api/configs/"):
                cfg_name = unquote(p[len("/api/configs/") :])
                if cfg_name not in ("default", "Default", "config"):
                    return 404, envelope(False, f"Config '{cfg_name}' not found")
                if m == "GET":
                    return 200, envelope(True, "ok", self.runtime.task_catalog.read_config(mask_secrets=True))
                if m == "PUT":
                    updated = self.runtime.task_catalog.update_config(payload)
                    return 200, envelope(True, "config updated", updated)

            # Backend lifecycle & logs
            if m == "POST" and p == "/api/backend/restart":
                st = self.runtime.restart_browser(account_tag=payload.get("account_tag"))
                return 200, envelope(True, "browser restarted", st)
            if m == "POST" and p == "/api/backend/stop":
                self.runtime.stop_tasks()
                st = self.runtime.stop_browser()
                return 200, envelope(True, "backend stopped", st)
            if m == "GET" and p == "/api/backend/logs":
                limit = int(q.get("limit", "200"))
                return 200, envelope(True, "ok", self.runtime.log_buffer.recent(limit=limit))

            # Cloud game control & login
            if m == "GET" and p == "/api/cloudgame/status":
                live = q.get("inspect", "true").lower() in ("1", "true", "yes")
                return 200, envelope(True, "ok", self.runtime.get_cloud_status(live=live))
            if m == "POST" and p == "/api/cloudgame/start":
                purpose = str(payload.get("purpose") or "login").strip().lower()
                st = self.runtime.ensure_browser_started(
                    account_tag=payload.get("account_tag"),
                    purpose=purpose,
                )
                return 200, envelope(True, "browser started", st)
            if m == "POST" and p == "/api/cloudgame/stop":
                purpose = str(payload.get("purpose") or "all").strip().lower()
                st = self.runtime.stop_browser(purpose=purpose)
                return 200, envelope(True, "browser stopped", st)
            if m == "POST" and p == "/api/cloudgame/enter":
                timeout = float(payload.get("timeout", 120))
                use_paid = bool(
                    payload.get(
                        "use_paid_time",
                        (self.runtime.settings_store.get().get("cloud") or {}).get("use_paid_time", False),
                    )
                )
                res = self.runtime.cloud.enter_game(timeout=timeout, use_paid_time=use_paid)
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/reload":
                ok, msg, data = self.runtime.operator_call("reload", {})
                return (200 if ok else 400), envelope(ok, msg, data)

            if m == "GET" and p == "/api/cloudgame/login/status":
                res = self.runtime.cloud.login_status()
                return 200, envelope(True, "ok", res)
            if m == "POST" and p == "/api/cloudgame/login/open":
                res = self.runtime.cloud.login_open(
                    force=bool(payload.get("force", False)),
                    timeout=float(payload.get("timeout", 10.0)),
                    account_tag=payload.get("account_tag"),
                )
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/login/qrcode/start":
                res = self.runtime.cloud.login_qrcode_start(
                    timeout=float(payload.get("timeout", 12.0)),
                    account_tag=payload.get("account_tag"),
                )
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/login/qrcode/refresh":
                res = self.runtime.cloud.login_qrcode_refresh()
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/login/phone":
                res = self.runtime.cloud.login_input_phone(
                    str(payload.get("phone", "")),
                    agree=bool(payload.get("agree", True)),
                )
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/login/code/send":
                res = self.runtime.cloud.login_send_code(timeout=float(payload.get("timeout", 4.0)))
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/login/code/input":
                res = self.runtime.cloud.login_input_code(str(payload.get("code", "")))
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/login/submit":
                tag = payload.get("account_tag") or (self.runtime.settings_store.get().get("cloud") or {}).get(
                    "account_tag", "default"
                )
                res = self.runtime.cloud.login_submit(account_tag=str(tag), timeout=float(payload.get("timeout", 15.0)))
                ok = bool(res.get("ok")) and bool(res.get("logged_in"))
                return (200 if ok else 400), envelope(ok, res.get("message", ""), res)
            if m == "GET" and p == "/api/cloudgame/login/captcha":
                res = self.runtime.cloud.login_status()
                return 200, envelope(True, "ok", {"captcha_required": res["captcha_required"], "captcha": res["captcha"]})
            if m == "POST" and p == "/api/cloudgame/login/captcha/interact":
                action = str(payload.get("action", ""))
                wait_after = float(payload.get("wait_after", 1.2))
                params = payload.get("params") if isinstance(payload.get("params"), dict) else {
                    k: v for k, v in payload.items() if k not in ("action", "wait_after")
                }
                res = self.runtime.cloud.login_interact_captcha(action, params, wait_after=wait_after)
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)

            # Settings & notifications
            if m == "GET" and p == "/api/settings":
                return 200, envelope(True, "ok", self.runtime.get_settings_public())
            if m == "PUT" and p == "/api/settings":
                updated = self.runtime.update_settings(payload)
                return 200, envelope(True, "settings updated", updated)
            if m == "POST" and p == "/api/notify/test":
                res = self.runtime.send_test_notification()
                return (200 if res.get("started") else 409), envelope(
                    bool(res.get("started")), res.get("message", "test notification started"), res
                )

            # Remote operator
            if m == "GET" and p == "/api/operator/list":
                return 200, envelope(True, "Operator methods", self.runtime.operator_list())
            if m == "GET" and p.startswith("/api/operator/help/"):
                op_name = unquote(p[len("/api/operator/help/") :])
                info = self.runtime.operator_help(op_name)
                if info is None:
                    return 404, envelope(False, f"Method '{op_name}' not found")
                return 200, envelope(True, op_name, info)
            if m == "POST" and p == "/api/operator/call":
                op_method = str(payload.get("method", "")).strip()
                if not op_method:
                    return 400, envelope(False, "method is required")
                ok, msg, res = self.runtime.operator_call(op_method, payload.get("params"))
                return (200 if ok else 400), envelope(ok, msg, res)

            return 404, envelope(False, f"Endpoint not found: {m} {p}")
        except CloudBrowserUnavailableError as err:
            return 503, envelope(False, str(err))
        except ValueError as err:
            return 400, envelope(False, str(err))
        except RuntimeError as err:
            return 409, envelope(False, str(err))
        except Exception as err:
            logger.exception("API error on %s %s", m, p)
            return 500, envelope(False, str(err))

    def get_screenshot_bytes(
        self, *, fmt: str = "jpeg", quality: int = 75, width: int | None = None, purpose: str = ""
    ) -> tuple[int, bytes, str]:
        norm_purpose = (purpose or "").strip().lower()
        if self.runtime.is_task_running() and norm_purpose != "login":
            worker_jpg = self.runtime.get_worker_preview_bytes()
            if worker_jpg:
                return 200, worker_jpg, "image/jpeg"
            if norm_purpose == "task" or not (self.runtime.cloud.has_dedicated_login_cdp() and self.runtime.cloud.is_connected()):
                return 404, json.dumps(envelope(False, "Worker preview unavailable")).encode("utf-8"), "application/json"
        if not self.runtime.cloud.is_connected():
            return 404, json.dumps(envelope(False, "Browser not running")).encode("utf-8"), "application/json"
        if fmt.lower() == "png":
            data = self.runtime.cloud.capture_png()
            media = "image/png"
        else:
            data = self.runtime.cloud.capture_jpeg(quality=quality, width=width)
            media = "image/jpeg"
        if not data:
            return 503, json.dumps(envelope(False, "Screenshot unavailable")).encode("utf-8"), "application/json"
        return 200, data, media

    def get_qrcode_bytes(self) -> tuple[int, bytes, str]:
        data = self.runtime.get_qrcode_bytes()
        if data:
            return 200, data, "image/png"
        return 404, json.dumps(envelope(False, "No QR code image available")).encode("utf-8"), "application/json"

    def get_captcha_image_bytes(self) -> tuple[int, bytes, str]:
        data = self.runtime.cloud.login_get_captcha_image()
        if data:
            return 200, data, "image/png"
        return 404, json.dumps(envelope(False, "No active captcha")).encode("utf-8"), "application/json"


def create_starlette_app(runtime: HeadlessRuntime, access_token: str | None = None):
    """Build Starlette ASGI application hosting REST API, SSE logs, and Web Console."""
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
    from starlette.routing import Route

    service = HeadlessApiService(runtime, access_token=access_token)

    def _check_auth(request: Request) -> bool:
        return service.is_authorized(
            auth_header=request.headers.get("authorization", ""),
            x_token_header=request.headers.get("x-access-token", ""),
            query_token=request.query_params.get("token", ""),
        )

    async def index_page(_request: Request) -> Response:
        if STATIC_INDEX_PATH.is_file():
            return HTMLResponse(STATIC_INDEX_PATH.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>March7thAssistant Headless Cloud Server</h1><p>UI file missing.</p>")

    async def screenshot_endpoint(request: Request) -> Response:
        if not _check_auth(request):
            return JSONResponse(envelope(False, "Unauthorized"), status_code=401)
        fmt = request.query_params.get("format", "jpeg")
        try:
            quality = int(request.query_params.get("quality", "75"))
        except ValueError:
            return JSONResponse(envelope(False, "Invalid quality parameter"), status_code=400)
        width_raw = request.query_params.get("width")
        width = int(width_raw) if (width_raw and width_raw.isdigit()) else None
        purpose = request.query_params.get("purpose", "")
        status, data, media = await asyncio.to_thread(
            service.get_screenshot_bytes, fmt=fmt, quality=quality, width=width, purpose=purpose
        )
        return Response(content=data, status_code=status, media_type=media, headers={"Cache-Control": "no-store"})

    async def qrcode_endpoint(request: Request) -> Response:
        if not _check_auth(request):
            return JSONResponse(envelope(False, "Unauthorized"), status_code=401)
        status, data, media = await asyncio.to_thread(service.get_qrcode_bytes)
        return Response(content=data, status_code=status, media_type=media, headers={"Cache-Control": "no-store"})

    async def captcha_image_endpoint(request: Request) -> Response:
        if not _check_auth(request):
            return JSONResponse(envelope(False, "Unauthorized"), status_code=401)
        status, data, media = await asyncio.to_thread(service.get_captcha_image_bytes)
        return Response(content=data, status_code=status, media_type=media, headers={"Cache-Control": "no-store"})

    async def logs_stream_endpoint(request: Request) -> Response:
        if not _check_auth(request):
            return JSONResponse(envelope(False, "Unauthorized"), status_code=401)

        async def event_gen():
            q = runtime.log_buffer.subscribe()
            keepalive_interval = 15.0
            last_emit = time.monotonic()
            try:
                for entry in runtime.log_buffer.recent(limit=80):
                    yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
                    last_emit = time.monotonic()
                while not runtime.exit_event.is_set():
                    if await request.is_disconnected():
                        break
                    if q:
                        while q:
                            entry = q.popleft()
                            yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
                        last_emit = time.monotonic()
                    else:
                        if (time.monotonic() - last_emit) >= keepalive_interval:
                            yield ": keepalive\n\n"
                            last_emit = time.monotonic()
                        await asyncio.sleep(0.3)
            finally:
                runtime.log_buffer.unsubscribe(q)

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def api_catchall(request: Request) -> Response:
        body: dict[str, Any] = {}
        if request.method in ("POST", "PUT", "PATCH"):
            raw = await request.body()
            if raw:
                try:
                    body = json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError:
                    return JSONResponse(envelope(False, "Invalid JSON body"), status_code=400)
        status, resp_data = await asyncio.to_thread(
            service.handle_json,
            request.method,
            request.url.path,
            body=body,
            query=dict(request.query_params),
            auth_header=request.headers.get("authorization", ""),
            x_token_header=request.headers.get("x-access-token", ""),
        )
        return JSONResponse(resp_data, status_code=status)

    routes = [
        Route("/", index_page, methods=["GET"]),
        Route("/openapi.json", api_catchall, methods=["GET"]),
        Route("/api/backend/screenshot", screenshot_endpoint, methods=["GET"]),
        Route("/api/cloudgame/qrcode", qrcode_endpoint, methods=["GET"]),
        Route("/api/cloudgame/login/qrcode/image", qrcode_endpoint, methods=["GET"]),
        Route("/api/cloudgame/login/captcha/image", captcha_image_endpoint, methods=["GET"]),
        Route("/api/backend/logs/stream", logs_stream_endpoint, methods=["GET"]),
        Route("/api/{rest:path}", api_catchall, methods=["GET", "POST", "PUT", "PATCH", "DELETE"]),
    ]
    return Starlette(routes=routes)


def run_server(runtime: HeadlessRuntime, host: str = "0.0.0.0", port: int = 5075) -> None:
    """Start HTTP server (Starlette + Uvicorn, with stdlib ThreadingHTTPServer fallback)."""
    try:
        import uvicorn

        app = create_starlette_app(runtime)
        logger.info("Starting March7thAssistant Headless Server (uvicorn) on http://%s:%d", host, port)
        uvicorn.run(app, host=host, port=port, log_level="info")
    except ImportError:
        logger.warning("uvicorn/starlette not installed; falling back to stdlib ThreadingHTTPServer.")
        _run_stdlib_server(runtime, host, port)


def _run_stdlib_server(runtime: HeadlessRuntime, host: str, port: int) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlsplit

    service = HeadlessApiService(runtime)

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            logger.debug("HTTP " + fmt, *args)

        def _dispatch(self) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path
            query = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}
            auth = self.headers.get("Authorization", "")
            x_tok = self.headers.get("X-Access-Token", "")

            if self.command == "GET" and path == "/":
                html = STATIC_INDEX_PATH.read_bytes() if STATIC_INDEX_PATH.is_file() else b"<h1>March7thAssistant</h1>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if self.command == "GET" and path == "/api/backend/logs/stream":
                if not service.is_authorized(auth_header=auth, x_token_header=x_tok, query_token=query.get("token", "")):
                    self._send_json(401, envelope(False, "Unauthorized"))
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                q = runtime.log_buffer.subscribe()
                last_emit = time.monotonic()
                try:
                    for entry in runtime.log_buffer.recent(limit=80):
                        self.wfile.write(f"data: {json.dumps(entry, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last_emit = time.monotonic()

                    while not runtime.exit_event.is_set():
                        if q:
                            while q:
                                entry = q.popleft()
                                self.wfile.write(f"data: {json.dumps(entry, ensure_ascii=False)}\n\n".encode("utf-8"))
                            self.wfile.flush()
                            last_emit = time.monotonic()
                        else:
                            if (time.monotonic() - last_emit) >= 15.0:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                                last_emit = time.monotonic()
                            time.sleep(0.3)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    runtime.log_buffer.unsubscribe(q)
                return

            if self.command == "GET" and path == "/api/backend/screenshot":
                if not service.is_authorized(auth_header=auth, x_token_header=x_tok, query_token=query.get("token", "")):
                    self._send_json(401, envelope(False, "Unauthorized"))
                    return
                try:
                    quality = int(query.get("quality", "75"))
                except ValueError:
                    self._send_json(400, envelope(False, "Invalid quality parameter"))
                    return
                w = int(query["width"]) if query.get("width", "").isdigit() else None
                st, data, media = service.get_screenshot_bytes(
                    fmt=query.get("format", "jpeg"),
                    quality=quality,
                    width=w,
                    purpose=query.get("purpose", ""),
                )
                self._send_binary(st, data, media)
                return

            if self.command == "GET" and path in ("/api/cloudgame/qrcode", "/api/cloudgame/login/qrcode/image"):
                if not service.is_authorized(auth_header=auth, x_token_header=x_tok, query_token=query.get("token", "")):
                    self._send_json(401, envelope(False, "Unauthorized"))
                    return
                st, data, media = service.get_qrcode_bytes()
                self._send_binary(st, data, media)
                return

            if self.command == "GET" and path == "/api/cloudgame/login/captcha/image":
                if not service.is_authorized(auth_header=auth, x_token_header=x_tok, query_token=query.get("token", "")):
                    self._send_json(401, envelope(False, "Unauthorized"))
                    return
                st, data, media = service.get_captcha_image_bytes()
                self._send_binary(st, data, media)
                return

            body: dict[str, Any] = {}
            if self.command in ("POST", "PUT", "PATCH"):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                if raw:
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except json.JSONDecodeError:
                        self._send_json(400, envelope(False, "Invalid JSON"))
                        return
            st, resp = service.handle_json(
                self.command,
                path,
                body=body,
                query=query,
                auth_header=auth,
                x_token_header=x_tok,
            )
            self._send_json(st, resp)

        def _send_binary(self, status: int, data: bytes, media: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", media)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, status: int, data: dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = _dispatch
        do_POST = _dispatch
        do_PUT = _dispatch
        do_DELETE = _dispatch

    srv = ThreadingHTTPServer((host, port), _Handler)
    logger.info("Starting March7thAssistant Headless Server (stdlib) on http://%s:%d", host, port)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
