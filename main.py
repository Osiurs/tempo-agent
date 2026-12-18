"""Entry point — runs API server + scheduler in one process.

Usage:
    python main.py                # run API + scheduler (default)
    python main.py --no-api       # scheduler only
    python main.py --no-sched     # API only
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys

import uvicorn

from agent import tools as tool_registry
from core import db
from core.config import config
from scheduler.engine import AgentScheduler


def _setup_logging() -> None:
    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


async def _serve(run_api: bool, run_sched: bool) -> None:
    db.init_db()
    db.cleanup_stale_executions()
    from core.config import load_db_overrides
    load_db_overrides()
    tool_registry.load_builtin_tools()

    # Re-register cached tool stubs for every paired machine so the LLM can
    # plan with them even before each machine's companion reconnects.
    from agent import mcp_bridge, telegram_bot
    mcp_bridge.register_cached_tools_from_db()

    scheduler: AgentScheduler | None = None
    server: uvicorn.Server | None = None
    tasks: list[asyncio.Task] = []

    if run_sched:
        scheduler = AgentScheduler()
        scheduler.start()
        telegram_bot.sync_poller_state()
        logging.getLogger().info("Scheduler running")

    if run_api:
        cfg = uvicorn.Config(
            "api.main:app",
            host=config.api_host, port=config.api_port,
            log_level=config.log_level.lower(),
            access_log=False,
        )
        server = uvicorn.Server(cfg)
        tasks.append(asyncio.create_task(server.serve()))

    stop = asyncio.Event()

    def _handle_stop(*_):
        stop.set()

    try:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, _handle_stop)
    except (NotImplementedError, RuntimeError):
        pass

    if not tasks:
        await stop.wait()
    else:
        await asyncio.wait(
            [asyncio.create_task(stop.wait()), *tasks],
            return_when=asyncio.FIRST_COMPLETED,
        )

    telegram_bot.stop_poller()
    if scheduler:
        scheduler.shutdown()
    if server:
        server.should_exit = True
        await asyncio.sleep(0.2)
    try:
        from agent.llm import get_llm
        await get_llm().aclose()
    except Exception:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Tempo Agent — runs API + scheduler")
    parser.add_argument("--no-api",   action="store_true", help="Don't run the FastAPI server")
    parser.add_argument("--no-sched", action="store_true", help="Don't run the scheduler")
    args = parser.parse_args()

    if args.no_api and args.no_sched:
        print("Nothing to run (both --no-api and --no-sched set)", file=sys.stderr)
        return 1

    _setup_logging()
    try:
        asyncio.run(_serve(run_api=not args.no_api, run_sched=not args.no_sched))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
