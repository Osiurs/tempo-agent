"""CLI entry: `tempo-local pair ...` and `tempo-local run`.

Usage:
    tempo-local pair --server wss://<tempo>/ --code ABC123
    tempo-local run          # connect & serve, auto-reconnect
    tempo-local status       # show config (token redacted)
    tempo-local edit         # open config.yaml in $EDITOR
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys

import typer

from . import config as config_mod
from . import server as server_mod

app = typer.Typer(add_completion=False, help="Tempo Agent local companion (MCP bridge).")


@app.command()
def pair(
    server: str = typer.Option(..., "--server", "-s",
        help="Tempo server URL, e.g. https://abcd.ngrok.io (http/ws prefixes auto-converted)."),
    code: str = typer.Option(..., "--code", "-c",
        help="6-char pair code from Tempo UI → Máy của tôi."),
):
    """Pair this machine to a Tempo instance. Writes token to config.yaml."""
    config_mod.ensure_config()
    cfg = config_mod.load()

    typer.echo(f"→ Kết nối tới {server} với code {code}…")
    result = asyncio.run(server_mod.pair_once(server, code))
    if not result.get("ok"):
        typer.secho(f"✗ Pair thất bại: {result.get('error')}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    cfg.server = server
    cfg.token = result["token"]
    cfg.save()
    typer.secho(
        f"✓ Đã ghép máy '{result.get('machine_name')}' (id={result.get('machine_id')}). "
        f"Token lưu vào {config_mod.CONFIG_FILE}.",
        fg=typer.colors.GREEN,
    )
    typer.echo("Bước tiếp: chạy `tempo-local run` để bắt đầu phục vụ.")


@app.command()
def run(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Log DEBUG."),
):
    """Open the WebSocket to Tempo and serve tool calls (reconnects automatically)."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    cfg = config_mod.load()
    if not cfg.server or not cfg.token:
        typer.secho(
            "✗ Chưa pair. Chạy `tempo-local pair --server ... --code ...` trước.",
            fg=typer.colors.RED, err=True,
        )
        raise typer.Exit(code=1)

    typer.echo(f"→ Serving {cfg.server} (token đã cấu hình). Ctrl+C để dừng.")
    try:
        asyncio.run(server_mod.run_forever(cfg))
    except KeyboardInterrupt:
        typer.echo("\nStopped.")


@app.command()
def status():
    """Show the current config (token redacted) and allowlist."""
    cfg = config_mod.load()
    typer.echo(f"config file : {config_mod.CONFIG_FILE}")
    typer.echo(f"server      : {cfg.server or '(chưa đặt)'}")
    typer.echo(f"token       : {'(đã có, ' + str(len(cfg.token)) + ' ký tự)' if cfg.token else '(chưa pair)'}")
    typer.echo("")
    typer.echo("allow.read_paths:")
    for p in cfg.allow.read_paths:
        typer.echo(f"  - {p}")
    typer.echo("allow.write_paths:")
    for p in cfg.allow.write_paths:
        typer.echo(f"  - {p}")
    typer.echo("allow.shell_allow:")
    for p in cfg.allow.shell_allow:
        typer.echo(f"  - {p}")
    typer.echo(f"allow.shell_timeout: {cfg.allow.shell_timeout}s")
    typer.echo(f"allow.notify       : {cfg.allow.notify}")


@app.command()
def edit():
    """Open the config.yaml in $EDITOR (falls back to nano/vi)."""
    config_mod.ensure_config()
    editor = os.environ.get("EDITOR") or ("notepad" if sys.platform.startswith("win") else "nano")
    subprocess.call([editor, str(config_mod.CONFIG_FILE)])


@app.command()
def gui(
    server: str = typer.Option("", "--server", "-s", help="Tempo server URL"),
    code: str = typer.Option("", "--code", "-c", help="Optional 6-char pair code"),
):
    """Launch the friendly graphical System Tray & Multi-Folder Companion window."""
    from . import companion
    raise typer.Exit(code=companion.run_gui(server, code))


if __name__ == "__main__":
    app()
