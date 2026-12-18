"""GitHub REST API — Personal Access Token."""
from __future__ import annotations

import base64
import httpx


def _headers(creds: dict) -> dict:
    tok = str(creds.get("personal_access_token") or "").strip()
    return {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _repo(creds: dict, repo: str | None) -> str:
    r = repo or creds.get("default_repo")
    if not r or "/" not in r:
        raise ValueError("repo phải dạng 'owner/name' (hoặc đặt default_repo)")
    return r


def github_list_issues(creds: dict, repo: str | None = None,
                       state: str = "open", limit: int = 20) -> dict:
    r = httpx.get(
        f"https://api.github.com/repos/{_repo(creds, repo)}/issues",
        headers=_headers(creds),
        params={"state": state, "per_page": min(limit, 100)},
        timeout=30,
    )
    if r.status_code != 200:
        return {"ok": False, "status": r.status_code, "error": r.text[:300]}
    issues = [
        {"number": i["number"], "title": i["title"], "state": i["state"],
         "user": i["user"]["login"], "url": i["html_url"],
         "is_pr": "pull_request" in i}
        for i in r.json()
    ]
    return {"ok": True, "issues": issues}


def github_create_issue(creds: dict, title: str, body: str = "",
                        repo: str | None = None, labels: list[str] | None = None) -> dict:
    payload = {"title": title, "body": body}
    if labels:
        payload["labels"] = labels
    r = httpx.post(
        f"https://api.github.com/repos/{_repo(creds, repo)}/issues",
        headers=_headers(creds), json=payload, timeout=30,
    )
    if r.status_code == 201:
        d = r.json()
        return {"ok": True, "number": d["number"], "url": d["html_url"]}
    return {"ok": False, "status": r.status_code, "error": r.text[:300]}


def github_read_file(creds: dict, path: str, repo: str | None = None,
                     ref: str = "HEAD", max_chars: int = 8000) -> dict:
    clean_path = (path or "").lstrip("/")
    r = httpx.get(
        f"https://api.github.com/repos/{_repo(creds, repo)}/contents/{clean_path}",
        headers=_headers(creds), params={"ref": ref}, timeout=30,
    )
    if r.status_code != 200:
        return {"ok": False, "status": r.status_code, "error": r.text[:300]}
    data = r.json()
    if isinstance(data, list):
        return {"ok": True, "is_dir": True,
                "entries": [{"name": e["name"], "type": e["type"]} for e in data[:200]]}
    try:
        content = base64.b64decode(data["content"]).decode("utf-8", errors="replace")
    except Exception:
        content = "<binary>"
    return {"ok": True, "path": path, "sha": data["sha"], "content": content[:max_chars]}


def test_github(creds: dict) -> dict:
    # Exceptions bubble up so the dispatcher can translate them.
    tok = str(creds.get("personal_access_token") or "").strip()
    if not tok:
        return {"ok": False, "error": "Vui lòng dán Personal Access Token (PAT) của GitHub trước khi bấm kiểm tra."}
    r = httpx.get("https://api.github.com/user", headers=_headers(creds), timeout=15)
    if r.status_code == 200:
        u = r.json()
        return {"ok": True, "info": f"@{u.get('login')} ({u.get('name') or ''})"}
    return {"ok": False, "status": r.status_code, "error": r.text[:300]}
