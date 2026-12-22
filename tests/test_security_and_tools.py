"""Security & tool sandbox tests (tempo-local shell_run, server file_ops, connectors cipher)."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

# Make tempo-local importable without installing globally
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tempo-local"))

from core import connectors as conn_db
from core import db
from core.config import config
from tempo_local.config import Allow, Config as LocalConfig
from tempo_local.tools.shell import shell_run
from tools import file_ops, http_tools
from tools.connectors import rss
from tools.notification import _escape_applescript


@pytest.fixture
def sandbox_env(tmp_path, monkeypatch):
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir()
    db_path = storage_dir / "tempo.db"
    monkeypatch.setattr(config, "database_path", str(db_path))
    monkeypatch.setattr(config, "file_allow_paths", "")
    monkeypatch.setattr(config, "fernet_key", "")
    db.init_db()
    return storage_dir


# ---- tempo-local shell_run security ----

@pytest.mark.parametrize(
    "malicious_cmd",
    [
        "ls ; echo INJECTED",
        "ls && echo INJECTED",
        "ls || echo INJECTED",
        "ls | cat",
        "ls > /tmp/pwned",
        "ls $(whoami)",
        "ls `whoami`",
        "ls\necho INJECTED",
    ],
)
def test_local_shell_blocks_chaining_and_injection(tmp_path, malicious_cmd):
    cfg = LocalConfig(
        allow=Allow(
            read_paths=[str(tmp_path)],
            write_paths=[str(tmp_path)],
            shell_allow=["ls ", "git "],
            shell_timeout=5,
        )
    )
    res = asyncio.run(shell_run(cfg, {"command": malicious_cmd, "cwd": str(tmp_path)}))
    assert res["ok"] is False
    assert "an toàn" in res["error"].lower() or "ký tự" in res["error"].lower()


def test_local_shell_blocks_unlisted_binary_including_python(tmp_path):
    cfg = LocalConfig(
        allow=Allow(
            read_paths=[str(tmp_path)],
            shell_allow=["git ", "ls ", "cat "],
        )
    )
    res = asyncio.run(shell_run(cfg, {"command": "python3 -c 'print(123)'"}))
    assert res["ok"] is False
    assert "allow.shell_allow" in res["error"]


def test_local_shell_blocks_cwd_outside_allowed_paths(tmp_path):
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    cfg = LocalConfig(
        allow=Allow(
            read_paths=[str(allowed_dir)],
            write_paths=[],
            shell_allow=["ls "],
        )
    )
    res = asyncio.run(shell_run(cfg, {"command": "ls", "cwd": str(outside_dir)}))
    assert res["ok"] is False
    assert "cwd" in res["error"].lower()


def test_local_shell_allows_safe_command_inside_allowed_cwd(tmp_path):
    (tmp_path / "hello.txt").write_text("xin chao", encoding="utf-8")
    cfg = LocalConfig(
        allow=Allow(
            read_paths=[str(tmp_path)],
            shell_allow=["ls", "cat"],
            shell_timeout=5,
        )
    )
    res = asyncio.run(shell_run(cfg, {"command": "cat hello.txt", "cwd": str(tmp_path)}))
    assert res["ok"] is True
    assert res["stdout"] == "xin chao"


# ---- Server file_ops sandbox ----

def test_server_file_ops_auto_anchors_bare_relative_paths(sandbox_env):
    w = file_ops.write_file("notes/homnay.txt", "Ghi chú thử nghiệm")
    assert w["ok"] is True
    expected = sandbox_env / "notes" / "homnay.txt"
    assert expected.exists()

    r = file_ops.read_file("notes/homnay.txt")
    assert r["ok"] is True
    assert r["content"] == "Ghi chú thử nghiệm"


def test_server_file_ops_blocks_traversal_and_system_files(sandbox_env, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")

    assert file_ops.read_file(str(outside))["ok"] is False
    assert file_ops.read_file("../secret.txt")["ok"] is False
    assert file_ops.write_file("../escape.txt", "bad")["ok"] is False


def test_server_file_ops_protects_sqlite_db_and_env(sandbox_env):
    db_file = sandbox_env / "tempo.db"
    env_file = sandbox_env / ".env"
    env_file.write_text("LLM_API_KEY=secret", encoding="utf-8")

    assert file_ops.read_file(str(db_file))["ok"] is False
    assert file_ops.write_file(str(db_file), "corrupt")["ok"] is False
    assert file_ops.read_file(str(env_file))["ok"] is False

    # list_directory must hide tempo.db* and .env
    file_ops.write_file("visible.txt", "ok")
    listing = file_ops.list_directory(str(sandbox_env))
    assert listing["ok"] is True
    names = [e["name"] for e in listing["entries"]]
    assert "visible.txt" in names
    assert "tempo.db" not in names
    assert ".env" not in names


def test_server_search_files_finds_nested_vault_file(sandbox_env):
    # Simulate an automation saving a result under a subfolder (news/...)
    file_ops.write_file("news/tech-2026-12-22.md", "noi dung tin tuc")

    # Bare-name list of the ROOT does not reveal the nested file by name...
    root = file_ops.list_directory(".")
    assert "tech-2026-12-22.md" not in [e["name"] for e in root["entries"]]

    # ...but search_files locates it and returns a path usable by read_file.
    found = file_ops.search_files("tech-2026-12-22")
    assert found["ok"] is True
    paths = [m["path"] for m in found["matches"]]
    assert "news/tech-2026-12-22.md" in paths
    assert file_ops.read_file("news/tech-2026-12-22.md")["ok"] is True


def test_server_list_directory_recursive_includes_subfolders(sandbox_env):
    file_ops.write_file("news/a.md", "x")
    rec = file_ops.list_directory(".", recursive=True)
    assert rec["ok"] is True
    rel_paths = [e["path"] for e in rec["entries"]]
    assert "news/a.md" in rel_paths
    # entries expose a path usable directly with read_file
    assert any(e["path"] == "news/a.md" and e["type"] == "file" for e in rec["entries"])


def test_server_search_files_excludes_protected_and_hidden(sandbox_env):
    (sandbox_env / ".env").write_text("LLM_API_KEY=secret", encoding="utf-8")
    file_ops.write_file("notes/keep.md", "ok")
    res = file_ops.search_files("")  # empty query rejected
    assert res["ok"] is False
    res2 = file_ops.search_files("e")  # broad substring must not surface .env / db
    names = [m["name"] for m in res2["matches"]]
    assert ".env" not in names
    assert "tempo.db" not in names


# ---- Notification & URL validation ----

def test_applescript_escaping():
    escaped = _escape_applescript('Hello "world" \\ line1\nline2')
    assert '\\"' in escaped
    assert "\\\\" in escaped
    assert "\n" not in escaped


def test_http_and_rss_reject_non_http_schemes():
    res_get = asyncio.run(http_tools.http_get("file:///etc/passwd"))
    assert res_get["ok"] is False
    assert "http" in res_get["error"].lower()

    res_post = asyncio.run(http_tools.http_post_json("ftp://example.com", {"a": 1}))
    assert res_post["ok"] is False

    res_rss = rss.rss_fetch("file:///etc/passwd")
    assert res_rss["ok"] is False


# ---- Fernet cipher DB-scoping ----

def test_connector_cipher_switches_cleanly_across_databases(tmp_path, monkeypatch):
    db1 = tmp_path / "one" / "tempo.db"
    db2 = tmp_path / "two" / "tempo.db"
    monkeypatch.setattr(config, "fernet_key", "")

    monkeypatch.setattr(config, "database_path", str(db1))
    db.init_db()
    c1 = conn_db.create_connector("telegram", "Bot 1", {"bot_token": "secret_one_1234"})
    assert conn_db.get_credentials(c1)["bot_token"] == "secret_one_1234"

    # Switch to a brand new second database — must generate its own 0600 keyfile outside tempo.db
    monkeypatch.setattr(config, "database_path", str(db2))
    db.init_db()
    c2 = conn_db.create_connector("telegram", "Bot 2", {"bot_token": "secret_two_5678"})
    assert conn_db.get_credentials(c2)["bot_token"] == "secret_two_5678"
    assert db.get_setting("FERNET_KEY") is None
    kf = db2.parent / ".fernet.key"
    assert kf.exists()
    assert (kf.stat().st_mode & 0o777) == 0o600
