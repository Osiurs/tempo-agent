"""Entry point — runs API server + scheduler in one process.

Usage:
    python main.py              # run API + scheduler
    python main.py --no-sched   # API only
    python main.py --no-api     # scheduler only
"""
from __future__ import annotations

import asyncio
import logging
import signal
import sys

import typer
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
    tool_registry.load_builtin_tools()

    scheduler: AgentScheduler | None = None
    server: uvicorn.Server | None = None
    tasks: list[asyncio.Task] = []

    if run_sched:
        scheduler = AgentScheduler()
        scheduler.start()
        logging.getLogger().info("Scheduler running")

    if run_api:
        cfg = uvicorn.Config(
            "api.main:app",
            host=config.api_host, port=config.api_port,
            log_level=config.log_level.lower(),
            access_log=False,          # save memory/cpu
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
        pass  # Windows or no running loop

    if not tasks:
        await stop.wait()
    else:
        await asyncio.wait(
            [asyncio.create_task(stop.wait()), *tasks],
            return_when=asyncio.FIRST_COMPLETED,
        )

    if scheduler:
        scheduler.shutdown()
    if server:
        server.should_exit = True
        await asyncio.sleep(0.2)


def main(
    no_api: bool = typer.Option(False, "--no-api"),
    no_sched: bool = typer.Option(False, "--no-sched"),
) -> None:
    _setup_logging()
    if no_api and no_sched:
        typer.echo("Nothing to run (both --no-api and --no-sched set)", err=True)
        raise typer.Exit(1)
    asyncio.run(_serve(run_api=not no_api, run_sched=not no_sched))


if __name__ == "__main__":
    typer.run(main)
