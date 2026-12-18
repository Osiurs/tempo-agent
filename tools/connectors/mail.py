"""IMAP (read) and SMTP (send) tools. Stdlib only."""
from __future__ import annotations

import email
import imaplib
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from typing import Any


# ---------- IMAP ----------

def _clean_mail_password(creds: dict | str) -> str:
    """Strip spaces when user pastes a 4x4 Google/Microsoft App Password ('abcd efgh ijkl mnop')."""
    if isinstance(creds, str):
        raw = creds.strip()
        host = ""
    else:
        raw = str(creds.get("password") or "").strip()
        host = str(creds.get("host") or "").lower()
    compact = raw.replace(" ", "")
    if " " in raw and (len(compact) == 16 or "gmail" in host or "office365" in host or "outlook" in host):
        return compact
    return raw


def _connect_imap(creds: dict) -> imaplib.IMAP4_SSL:
    from tools.net_guard import validate_public_host
    host = (creds.get("host") or "imap.gmail.com").strip()
    host_err = validate_public_host(host)
    if host_err:
        raise ValueError(host_err)
    port = int(creds.get("port") or 993)
    ctx = ssl.create_default_context()
    m = imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=20)
    m.login(str(creds["username"]).strip(), _clean_mail_password(creds))
    return m


def _decode_header(raw: str) -> str:
    if not raw:
        return ""
    parts = email.header.decode_header(raw)
    out = []
    for text, enc in parts:
        if isinstance(text, bytes):
            try:
                out.append(text.decode(enc or "utf-8", errors="replace"))
            except LookupError:
                out.append(text.decode("utf-8", errors="replace"))
        else:
            out.append(text)
    return "".join(out)


def _get_body(msg: email.message.Message, max_chars: int = 4000) -> str:
    """Prefer text/plain; fall back to stripped HTML."""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition", "")):
                try:
                    body = part.get_payload(decode=True).decode(
                        part.get_content_charset() or "utf-8", errors="replace")
                    return body[:max_chars]
                except Exception:
                    continue
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                try:
                    html = part.get_payload(decode=True).decode(
                        part.get_content_charset() or "utf-8", errors="replace")
                    return _strip_html(html)[:max_chars]
                except Exception:
                    continue
        return ""
    else:
        try:
            body = msg.get_payload(decode=True).decode(
                msg.get_content_charset() or "utf-8", errors="replace")
            return body[:max_chars]
        except Exception:
            return str(msg.get_payload())[:max_chars]


def _strip_html(html: str) -> str:
    import re
    s = re.sub(r"<script.*?</script>", "", html, flags=re.S | re.I)
    s = re.sub(r"<style.*?</style>", "", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def imap_list_inbox(creds: dict, limit: int = 20, unread_only: bool = False) -> list[dict]:
    """List the newest N messages in INBOX (metadata only)."""
    m = _connect_imap(creds)
    try:
        m.select("INBOX", readonly=True)
        criteria = "UNSEEN" if unread_only else "ALL"
        typ, data = m.search(None, criteria)
        if typ != "OK" or not data or not data[0]:
            return []
        ids = data[0].split()[-limit:][::-1]
        out = []
        for i in ids:
            typ, hdr = m.fetch(i, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            if typ != "OK":
                continue
            msg = email.message_from_bytes(hdr[0][1])
            date_raw = msg.get("Date", "")
            try:
                dt = parsedate_to_datetime(date_raw).isoformat()
            except Exception:
                dt = date_raw
            out.append({
                "id": i.decode(),
                "from": _decode_header(msg.get("From", "")),
                "subject": _decode_header(msg.get("Subject", "")),
                "date": dt,
            })
        return out
    finally:
        try: m.logout()
        except Exception: pass


def imap_search(creds: dict, query: str, limit: int = 20) -> list[dict]:
    """Search INBOX. query uses IMAP syntax, e.g. 'FROM "boss@x.com"' or 'SUBJECT "report"'."""
    m = _connect_imap(creds)
    try:
        m.select("INBOX", readonly=True)
        typ, data = m.search(None, query)
        if typ != "OK" or not data or not data[0]:
            return []
        ids = data[0].split()[-limit:][::-1]
        out = []
        for i in ids:
            typ, hdr = m.fetch(i, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            if typ != "OK":
                continue
            msg = email.message_from_bytes(hdr[0][1])
            out.append({
                "id": i.decode(),
                "from": _decode_header(msg.get("From", "")),
                "subject": _decode_header(msg.get("Subject", "")),
                "date": msg.get("Date", ""),
            })
        return out
    finally:
        try: m.logout()
        except Exception: pass


def imap_read_message(creds: dict, message_id: str, max_chars: int = 4000) -> dict:
    """Fetch full headers + body of one message. message_id is from imap_list_inbox."""
    m = _connect_imap(creds)
    try:
        m.select("INBOX", readonly=True)
        typ, data = m.fetch(message_id.encode(), "(BODY.PEEK[])")
        if typ != "OK" or not data:
            return {"error": "Không tìm thấy message"}
        msg = email.message_from_bytes(data[0][1])
        return {
            "id": message_id,
            "from": _decode_header(msg.get("From", "")),
            "to": _decode_header(msg.get("To", "")),
            "subject": _decode_header(msg.get("Subject", "")),
            "date": msg.get("Date", ""),
            "body": _get_body(msg, max_chars=max_chars),
        }
    finally:
        try: m.logout()
        except Exception: pass


# ---------- SMTP ----------

def smtp_send_mail(creds: dict, to: str, subject: str, body: str,
                   cc: str | None = None, body_html: str | None = None) -> dict:
    """Send a mail. to/cc are comma-separated addresses."""
    msg = EmailMessage()
    from_name = creds.get("from_name") or ""
    msg["From"] = f'"{from_name}" <{creds["username"]}>' if from_name else creds["username"]
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    msg["Subject"] = subject
    msg.set_content(body)
    if body_html:
        msg.add_alternative(body_html, subtype="html")

    recipients = [a.strip() for a in to.split(",") if a.strip()]
    if cc:
        recipients += [a.strip() for a in cc.split(",") if a.strip()]

    from tools.net_guard import validate_public_host
    host = (creds.get("host") or "smtp.gmail.com").strip()
    host_err = validate_public_host(host)
    if host_err:
        return {"ok": False, "error": host_err}
    port = int(creds.get("port") or 587)
    pwd = _clean_mail_password(creds)
    uname = str(creds["username"]).strip()
    if port == 465:
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=20) as s:
            s.login(uname, pwd)
            s.send_message(msg, to_addrs=recipients)
    else:
        with smtplib.SMTP(host, port, timeout=20) as s:
            s.ehlo()
            s.starttls(context=ssl.create_default_context())
            s.ehlo()
            s.login(uname, pwd)
            s.send_message(msg, to_addrs=recipients)
    return {"ok": True, "to": recipients, "subject": subject}


# ---------- Test ----------

def test_imap(creds: dict) -> dict:
    # Let network/auth exceptions bubble up so tools.connectors.testing.test() can translate
    # socket errors / auth failures into friendly Vietnamese messages, while SSRF blocks return directly.
    from tools.net_guard import validate_public_host
    host = (creds.get("host") or "imap.gmail.com").strip()
    host_err = validate_public_host(host)
    if host_err:
        return {"ok": False, "error": host_err}
    uname = str(creds.get("username") or "").strip()
    pwd = _clean_mail_password(creds)
    if not uname or not pwd:
        return {"ok": False, "error": "Vui lòng nhập đầy đủ địa chỉ Email và Mật khẩu ứng dụng (App Password) trước khi kiểm tra."}
    m = _connect_imap(creds)
    m.select("INBOX", readonly=True)
    _typ, data = m.status("INBOX", "(MESSAGES)")
    m.logout()
    return {"ok": True, "info": (data[0].decode() if data else "")}


def test_smtp(creds: dict) -> dict:
    from tools.net_guard import validate_public_host
    host = (creds.get("host") or "smtp.gmail.com").strip()
    host_err = validate_public_host(host)
    if host_err:
        return {"ok": False, "error": host_err}
    port = int(creds.get("port") or 587)
    pwd = _clean_mail_password(creds)
    uname = str(creds.get("username") or "").strip()
    if not uname or not pwd:
        return {"ok": False, "error": "Vui lòng nhập đầy đủ địa chỉ Email và Mật khẩu ứng dụng (App Password) trước khi kiểm tra."}
    if port == 465:
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=15) as s:
            s.login(uname, pwd)
    else:
        with smtplib.SMTP(host, port, timeout=15) as s:
            s.ehlo()
            s.starttls(context=ssl.create_default_context())
            s.ehlo()
            s.login(uname, pwd)
    return {"ok": True, "info": f"{host}:{port} login OK"}
