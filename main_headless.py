"""Standalone zero-invasion entrypoint for March7thAssistant Headless Cloud Server.

Usage examples:
  # 1. Start Web Console + OK-WW/SRAServer-aligned HTTP API server (default :5075)
  python main_headless.py --serve --host 0.0.0.0 --port 5075

  # 2. Run a single task headlessly and exit
  python main_headless.py --task daily --exit

  # 3. Managed by CloudGameManager (shared CDP browser on 127.0.0.1:9222)
  M7A_CDP_URL=http://127.0.0.1:9222 python main_headless.py --serve --host 127.0.0.1 --port 15075 --no-scheduler
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="March7thAssistant Headless Cloud Server")
    parser.add_argument("--serve", action="store_true", help="Run HTTP API server & Web Console")
    parser.add_argument("--host", default="", help="HTTP server bind host (default from settings/env)")
    parser.add_argument("--port", type=int, default=0, help="HTTP server bind port (default 5075)")
    parser.add_argument("--task", "-t", action="append", default=[], help="Task ID/name to run (repeatable)")
    parser.add_argument("--workflow-name", default="", help="Run a saved workflow by name")
    parser.add_argument("--workflow-step-path", default="", help="Optional step path for workflow")
    parser.add_argument("--exit", "-e", action="store_true", help="Leave/close cloud browser after task(s)")
    parser.add_argument("--headed", action="store_true", help="Show browser window instead of headless mode")
    parser.add_argument("--account", default="", help="Cloud account tag (profile isolation)")
    parser.add_argument("--url", default="", help="Override cloud gaming URL")
    parser.add_argument("--no-scheduler", action="store_true", help="Disable built-in daily scheduler in server mode")
    parser.add_argument("--log-level", default="INFO", help="Logging level (DEBUG, INFO, WARNING, ERROR)")
    parser.add_argument("--data-dir", default="", help="Persistent M7A userdata directory (M7A_DATA_DIR)")
    parser.add_argument("--configs-dir", default="", help="Headless plugin configs directory")
    parser.add_argument("--logs-dir", default="", help="Headless server logs directory")
    parser.add_argument("--settings-path", default="", help=argparse.SUPPRESS)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--preview-file", default="", help=argparse.SUPPRESS)
    parser.add_argument("--quota-file", default="", help=argparse.SUPPRESS)
    parser.add_argument("--no-notify", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    _configure_logging(args.log_level)

    if args.data_dir:
        os.environ["M7A_DATA_DIR"] = str(Path(args.data_dir).expanduser().resolve())

    from plugins.headless_server import EXIT_OK
    from plugins.headless_server.runtime import HeadlessRuntime

    rt_kwargs: dict = {"repo_root": REPO_ROOT}
    if args.data_dir:
        rt_kwargs["data_dir"] = args.data_dir
    if args.configs_dir:
        rt_kwargs["configs_dir"] = args.configs_dir
    if args.logs_dir:
        rt_kwargs["logs_dir"] = args.logs_dir
    if args.settings_path:
        rt_kwargs["settings_path"] = args.settings_path

    runtime = HeadlessRuntime(**rt_kwargs)

    if not args.worker:
        cloud_patch: dict = {}
        if args.headed:
            cloud_patch["headless"] = False
        if args.account:
            cloud_patch["account_tag"] = args.account
        if args.url:
            cloud_patch["url"] = args.url
        if cloud_patch:
            runtime.update_settings({"cloud": cloud_patch})

    def _handle_sig(_signum, _frame):
        # Signal-safe exit request: avoid acquiring locks inside signal context
        runtime.exit_event.set()
        raise SystemExit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_sig)
        except Exception:
            pass

    if (args.serve or (not args.task and not args.workflow_name)) and not args.worker:
        from plugins.headless_server.scheduler import DailyScheduler
        from plugins.headless_server.server import run_server

        server_cfg = runtime.settings_store.get().get("server") or {}
        host = args.host or server_cfg.get("host", "0.0.0.0")
        port = args.port or int(server_cfg.get("port", 5075))
        scheduler = None if args.no_scheduler else DailyScheduler(runtime)
        if scheduler is not None:
            scheduler.start()
        try:
            run_server(runtime, host=host, port=port)
        finally:
            if scheduler is not None:
                scheduler.stop()
            runtime.shutdown()
        return EXIT_OK

    try:
        return runtime.run_tasks_blocking(
            args.task or ["main"],
            workflow_name=args.workflow_name,
            workflow_step_path=args.workflow_step_path,
            account_tag=args.account or None,
            exit_browser_after=bool(args.exit),
            notify=not args.no_notify,
            preview_file=args.preview_file or None,
            quota_file=args.quota_file or os.environ.get("M7A_QUOTA_FILE") or None,
        )
    finally:
        if not args.worker:
            runtime.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
