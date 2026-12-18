"""Dispatch test_connection by type with connector-specific Vietnamese error translation."""
from __future__ import annotations

import imaplib
import smtplib
import socket

import httpx

from tools.connectors import github, mail, messaging, notion


_TESTS = {
    "imap":            mail.test_imap,
    "smtp":            mail.test_smtp,
    "telegram":        messaging.test_telegram,
    "discord_webhook": messaging.test_discord,
    "slack_webhook":   messaging.test_slack,
    "notion":          notion.test_notion,
    "github":          github.test_github,
}

# Generic connector HTTP status messages (never confuse users with LLM/model jargon).
CONNECTOR_STATUS_MESSAGES: dict[int, str] = {
    400: "Yêu cầu kết nối không hợp lệ — vui lòng kiểm tra lại thông tin đã nhập.",
    401: "Mã xác thực (Token / Mật khẩu) không đúng hoặc đã hết hạn — vui lòng kiểm tra lại.",
    403: "Tài khoản hoặc Token chưa được cấp đủ quyền truy cập dịch vụ này.",
    404: "Không tìm thấy địa chỉ kết nối hoặc tài nguyên trên dịch vụ đích — vui lòng kiểm tra lại Token/URL.",
    408: "Dịch vụ đích phản hồi quá chậm — vui lòng thử lại sau.",
    429: "Đang bị giới hạn tốc độ gọi API từ dịch vụ đích — vui lòng đợi ít phút rồi thử lại.",
    500: "Dịch vụ bên ngoài đang gặp lỗi nội bộ (HTTP 500).",
    502: "Dịch vụ bên ngoài tạm thời không phản hồi (HTTP 502).",
    503: "Dịch vụ bên ngoài đang bảo trì hoặc quá tải (HTTP 503).",
    504: "Dịch vụ bên ngoài phản hồi quá chậm (HTTP 504).",
}

_TYPE_SPECIFIC_STATUS: dict[tuple[str, int], str] = {
    ("telegram", 400): "Yêu cầu gửi tới Telegram không hợp lệ — hãy kiểm tra lại Bot Token và Chat ID.",
    ("telegram", 401): "Bot Token Telegram không đúng hoặc đã bị thu hồi — hãy kiểm tra lại mã từ @BotFather.",
    ("telegram", 404): "Bot Token Telegram không đúng định dạng hoặc không tồn tại — hãy kiểm tra lại mã từ @BotFather.",
    ("discord_webhook", 400): "Discord từ chối Webhook — hãy kiểm tra lại đường dẫn Webhook.",
    ("discord_webhook", 401): "Discord Webhook Token không hợp lệ hoặc đã bị xoá.",
    ("discord_webhook", 403): "Discord từ chối quyền truy cập Webhook này.",
    ("discord_webhook", 404): "Discord Webhook này không tồn tại hoặc đã bị xoá khỏi kênh.",
    ("slack_webhook", 400): "Slack từ chối Webhook — hãy kiểm tra lại đường dẫn Webhook.",
    ("slack_webhook", 403): "Slack Webhook đã bị vô hiệu hoá hoặc không có quyền gửi vào kênh.",
    ("slack_webhook", 404): "Slack Webhook không tồn tại hoặc đã bị xoá.",
    ("notion", 401): "Notion Integration Secret không đúng hoặc đã bị thu hồi — hãy kiểm tra tại notion.so/my-integrations.",
    ("notion", 403): "Integration Notion chưa có quyền truy cập — hãy mở trang Notion, bấm '••• → Connect to' để cấp quyền.",
    ("notion", 404): "Không tìm thấy trang/database trên Notion (hoặc bạn chưa bấm 'Connect to' cho Integration).",
    ("github", 401): "GitHub Personal Access Token (PAT) không đúng hoặc đã hết hạn.",
    ("github", 403): "GitHub Token thiếu quyền truy cập (scope) hoặc đã chạm giới hạn tốc độ.",
    ("github", 404): "Không tìm thấy kho mã nguồn (repo) hoặc GitHub Token không có quyền đọc repo này.",
}


def translate_connector_status(status: int, body: str = "", ctype: str = "") -> tuple[str, str]:
    """Return (friendly_vi_message, raw_detail) for a connector HTTP failure."""
    msg = (
        _TYPE_SPECIFIC_STATUS.get((ctype, status))
        or CONNECTOR_STATUS_MESSAGES.get(status)
        or f"Dịch vụ kết nối trả về mã lỗi HTTP {status}."
    )
    raw = f"HTTP {status}" + (f" ({ctype})" if ctype else "") + (f"\n{body[:500]}" if body else "")
    return msg, raw


def translate_connector_exception(exc: Exception, ctype: str = "") -> dict:
    """Translate socket, SSL, IMAP/SMTP auth, or httpx exceptions for connector tests."""
    raw = f"{type(exc).__name__}: {exc}"
    low = str(exc).lower()

    if isinstance(exc, smtplib.SMTPAuthenticationError) or (
        isinstance(exc, imaplib.IMAP4.error)
        and any(k in low for k in ("auth", "login", "credentials", "invalid", "password"))
    ):
        return {
            "ok": False,
            "error": (
                "Đăng nhập Email thất bại — hãy kiểm tra địa chỉ email và đảm bảo dùng "
                "Mật khẩu ứng dụng 16 ký tự (App Password), không dùng mật khẩu đăng nhập thường."
            ),
            "raw": raw,
            "status": 401,
        }
    if isinstance(exc, (smtplib.SMTPException, imaplib.IMAP4.error)):
        return {
            "ok": False,
            "error": "Máy chủ Email từ chối thao tác — hãy kiểm tra lại Host/Port hoặc bật IMAP trong cài đặt hộp thư.",
            "raw": raw,
            "status": None,
        }
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        st = exc.response.status_code
        msg, r_txt = translate_connector_status(st, body=exc.response.text or "", ctype=ctype)
        return {"ok": False, "error": msg, "raw": r_txt, "status": st}
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return {
            "ok": False,
            "error": "Kết nối tới dịch vụ quá thời gian chờ — vui lòng kiểm tra mạng hoặc Host/Port.",
            "raw": raw,
            "status": None,
        }
    if isinstance(exc, socket.gaierror):
        return {
            "ok": False,
            "error": "Không phân giải được tên miền máy chủ — hãy kiểm tra lại địa chỉ Host hoặc kết nối mạng.",
            "raw": raw,
            "status": None,
        }
    if isinstance(exc, (ConnectionRefusedError, ConnectionResetError, ConnectionAbortedError, httpx.NetworkError)):
        return {
            "ok": False,
            "error": "Không kết nối được tới dịch vụ bên ngoài — hãy kiểm tra lại đường truyền mạng, địa chỉ hoặc cổng (Port).",
            "raw": raw,
            "status": None,
        }
    return {
        "ok": False,
        "error": "Kiểm tra kết nối thất bại — hãy xem chi tiết kỹ thuật hoặc kiểm tra lại thông tin cấu hình.",
        "raw": raw,
        "status": None,
    }


def _normalize_failure(result: dict, ctype: str = "") -> dict:
    """Post-process a connector test result so UI gets a friendly `error` + optional `raw`."""
    if result.get("ok") is not False:
        return result
    status = result.get("status")
    raw_error = str(result.get("error") or "")
    if isinstance(status, int):
        msg, raw = translate_connector_status(status, body=raw_error, ctype=ctype)
        return {"ok": False, "status": status, "error": msg, "raw": raw}
    out = dict(result)
    out.setdefault("raw", raw_error)
    return out


def test(ctype: str, creds: dict) -> dict:
    fn = _TESTS.get(ctype)
    if fn is None:
        return {"ok": False, "error": f"Không hỗ trợ test cho type '{ctype}'", "raw": f"Unknown type: {ctype}"}
    try:
        return _normalize_failure(fn(creds), ctype=ctype)
    except Exception as e:  # noqa: BLE001
        return translate_connector_exception(e, ctype=ctype)
