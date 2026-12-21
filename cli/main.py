"""Typer CLI — manage profiles/activities/executions."""
from __future__ import annotations

import asyncio
import json

import typer
from rich.console import Console
from rich.table import Table

from agent.runner import run_activity
from core import db

app = typer.Typer(help="Tempo Agent CLI")
profile_app = typer.Typer(help="Manage profiles (time-based modes)")
activity_app = typer.Typer(help="Manage activities (automations)")
exec_app = typer.Typer(help="View executions")
tool_app = typer.Typer(help="List available tools")
app.add_typer(profile_app, name="profile")
app.add_typer(activity_app, name="activity")
app.add_typer(exec_app, name="exec")
app.add_typer(tool_app, name="tool")

console = Console()


# ========== DB init ==========

@app.command()
def init():
    """Initialize the database (first-time setup)."""
    db.init_db()
    console.print("[green]✓ Database initialized[/green]")


@app.command("reset-password")
def reset_password(
    password: str = typer.Option("", "--password", "-p", help="Mật khẩu mới muốn đặt"),
    clear: bool = typer.Option(False, "--clear", help="Gỡ bỏ mật khẩu bảo vệ để đăng nhập tự do"),
):
    """Đặt lại hoặc gỡ mật khẩu đăng nhập Trợ lý Tempo khi quên mật khẩu."""
    db.init_db()
    if clear:
        db.set_settings({"APP_PASSWORD": ""})
        console.print("[green]✓ Đã gỡ mật khẩu đăng nhập trong cơ sở dữ liệu (lưu ý xoá thêm dòng APP_PASSWORD trong file .env nếu có).[/green]")
        return
    new_pwd = (password or "").strip()
    if not new_pwd:
        new_pwd = typer.prompt("Nhập mật khẩu mới cho Tempo", hide_input=True).strip()
    if not new_pwd:
        console.print("[red]Mật khẩu không được để trống (hoặc dùng --clear để gỡ mật khẩu).[/red]")
        raise typer.Exit(1)
    db.set_settings({"APP_PASSWORD": new_pwd})
    console.print("[green]✓ Đã cập nhật mật khẩu đăng nhập mới thành công![/green]")


# ========== Profiles ==========

@profile_app.command("list")
def profile_list():
    table = Table("ID", "Name", "Time window", "Days", "On")
    for p in db.list_profiles():
        w = p.get("time_window")
        if w:
            window_str = f"{w['start']}-{w['end']}"
            days_str = ",".join(map(str, w.get("days", [1,2,3,4,5,6,7])))
        else:
            window_str, days_str = "24/7", "-"
        table.add_row(
            str(p["id"]), p["name"],
            window_str, days_str,
            "✓" if p["enabled"] else "✗",
        )
    console.print(table)


@profile_app.command("add")
def profile_add(
    name: str = typer.Argument(..., help="Profile name"),
    start: str = typer.Option(None, help="HH:MM (optional — omit for 24/7)"),
    end: str = typer.Option(None, help="HH:MM (optional — omit for 24/7)"),
    days: str = typer.Option("1,2,3,4,5,6,7", help="Comma-separated: 1=Mon .. 7=Sun. Only used with --start/--end"),
    description: str = typer.Option(""),
):
    time_window = None
    if start and end:
        time_window = {"start": start, "end": end,
                       "days": [int(d) for d in days.split(",")]}
    elif start or end:
        console.print("[red]Provide both --start and --end, or neither[/red]")
        raise typer.Exit(1)

    pid = db.create_profile(name=name, time_window=time_window, description=description)
    console.print(f"[green]✓ Created profile #{pid}[/green]")


@profile_app.command("set-window")
def profile_set_window(
    profile_id: int,
    start: str = typer.Option(None, help="HH:MM — omit to clear window (24/7)"),
    end: str = typer.Option(None, help="HH:MM"),
    days: str = typer.Option("1,2,3,4,5,6,7", help="1=Mon .. 7=Sun"),
    clear: bool = typer.Option(False, "--clear", help="Remove time window (24/7)"),
):
    """Set or clear a profile's optional time window."""
    if clear:
        ok = db.update_profile(profile_id, time_window=None)
        if ok: console.print(f"[green]✓ Profile #{profile_id} is now 24/7[/green]")
        else: console.print("[red]Not found[/red]")
        return
    if not (start and end):
        console.print("[red]Provide --start and --end, or --clear[/red]")
        raise typer.Exit(1)
    ok = db.update_profile(
        profile_id,
        time_window={"start": start, "end": end,
                     "days": [int(d) for d in days.split(",")]},
    )
    if ok: console.print(f"[green]✓ Window updated[/green]")
    else: console.print("[red]Not found[/red]")


@profile_app.command("show")
def profile_show(profile_id: int):
    p = db.get_profile(profile_id)
    if not p:
        console.print("[red]Not found[/red]"); raise typer.Exit(1)
    console.print_json(data=p)


@profile_app.command("toggle")
def profile_toggle(profile_id: int):
    p = db.get_profile(profile_id)
    if not p:
        console.print("[red]Not found[/red]"); raise typer.Exit(1)
    db.update_profile(profile_id, enabled=not p["enabled"])
    console.print(f"Profile #{profile_id} → {'OFF' if p['enabled'] else 'ON'}")


@profile_app.command("delete")
def profile_delete(profile_id: int,
                   yes: bool = typer.Option(False, "--yes", "-y")):
    if not yes:
        typer.confirm(f"Delete profile #{profile_id} and all its activities?", abort=True)
    if db.delete_profile(profile_id):
        console.print(f"[green]✓ Deleted profile #{profile_id}[/green]")
    else:
        console.print("[red]Not found[/red]")


# ========== Activities ==========

@activity_app.command("list")
def activity_list(profile_id: int = typer.Option(None, "--profile", "-p")):
    activities = db.list_activities(profile_id=profile_id)
    table = Table("ID", "Profile", "Name", "Trigger", "Tools", "On")
    for a in activities:
        tools = ",".join(a["tools"][:3]) + ("…" if len(a["tools"]) > 3 else "")
        table.add_row(
            str(a["id"]), str(a["profile_id"]), a["name"],
            a["trigger_type"], tools or "-",
            "✓" if a["enabled"] else "✗",
        )
    console.print(table)


@activity_app.command("add")
def activity_add(
    profile_id: int = typer.Argument(...),
    name: str = typer.Argument(...),
    prompt: str = typer.Option(..., "--prompt", "-P"),
    cron: str = typer.Option(None, help="Cron string: 'minute hour day month dow'"),
    interval_seconds: int = typer.Option(None),
    tools: str = typer.Option("", help="Comma-separated tool names"),
    description: str = typer.Option(""),
):
    trigger_type = "manual"
    trigger_config: dict = {}
    if cron:
        trigger_type = "schedule"
        parts = cron.split()
        if len(parts) != 5:
            console.print("[red]Cron must have 5 fields[/red]"); raise typer.Exit(1)
        trigger_config = {
            "type": "cron",
            "minute": parts[0], "hour": parts[1],
            "day": parts[2], "month": parts[3], "day_of_week": parts[4],
        }
    elif interval_seconds:
        trigger_type = "schedule"
        trigger_config = {"type": "interval", "seconds": interval_seconds}

    if trigger_type == "schedule":
        from scheduler.engine import _build_trigger
        try:
            if _build_trigger(trigger_config) is None:
                raise ValueError("Invalid trigger type")
        except Exception as exc:
            console.print(f"[red]Invalid schedule config: {exc}[/red]")
            raise typer.Exit(1)

    if not db.get_profile(profile_id):
        console.print(f"[red]Profile #{profile_id} not found[/red]")
        raise typer.Exit(1)

    aid = db.create_activity(
        profile_id=profile_id, name=name, prompt=prompt,
        trigger_type=trigger_type, trigger_config=trigger_config,
        tools=[t.strip() for t in tools.split(",") if t.strip()],
        description=description,
    )
    console.print(f"[green]✓ Created activity #{aid}[/green]")


@activity_app.command("show")
def activity_show(activity_id: int):
    a = db.get_activity(activity_id)
    if not a:
        console.print("[red]Not found[/red]"); raise typer.Exit(1)
    console.print_json(data=a)


@activity_app.command("toggle")
def activity_toggle(activity_id: int):
    a = db.get_activity(activity_id)
    if not a:
        console.print("[red]Not found[/red]"); raise typer.Exit(1)
    db.update_activity(activity_id, enabled=not a["enabled"])
    console.print(f"Activity #{activity_id} → {'OFF' if a['enabled'] else 'ON'}")


@activity_app.command("delete")
def activity_delete(activity_id: int,
                    yes: bool = typer.Option(False, "--yes", "-y")):
    if not yes:
        typer.confirm(f"Delete activity #{activity_id}?", abort=True)
    if db.delete_activity(activity_id):
        console.print(f"[green]✓ Deleted[/green]")


@activity_app.command("run")
def activity_run(activity_id: int):
    """Manually run an activity now (bypasses time-window check)."""
    from core.config import load_db_overrides
    from agent import tools as tr
    load_db_overrides()
    tr.load_builtin_tools()
    result = asyncio.run(run_activity(activity_id))
    console.print_json(data=result)


# ========== Executions ==========

@exec_app.command("list")
def exec_list(activity_id: int = typer.Option(None, "--activity", "-a"),
              limit: int = typer.Option(20)):
    rows = db.list_executions(activity_id=activity_id, limit=limit)
    table = Table("ID", "Activity", "Status", "Started", "Finished", "Tokens")
    for r in rows:
        table.add_row(
            str(r["id"]), str(r["activity_id"]), r["status"],
            r["started_at"], r["finished_at"] or "-", str(r["tokens_used"]),
        )
    console.print(table)


@exec_app.command("show")
def exec_show(execution_id: int):
    row = db.get_execution(execution_id)
    if not row:
        console.print("[red]Not found[/red]"); raise typer.Exit(1)
    row["actions"] = db.list_actions(execution_id)
    console.print_json(data=row)


# ========== Tools ==========

@tool_app.command("list")
def tool_list():
    from agent import tools as tr
    tr.load_builtin_tools()
    table = Table("Name", "Description")
    for t in tr.list_tools():
        table.add_row(t.name, t.description[:80])
    console.print(table)


if __name__ == "__main__":
    app()
