"""Translate LLM / network errors into friendly Vietnamese messages.

Logs still receive the full technical detail (status code, URL, body snippet) —
only the UI gets the short user-facing sentence.
"""
from __future__ import annotations

from typing import Optional

import httpx


class LLMError(Exception):
    """Wraps an LLM-call failure with both a user-facing message and the raw cause."""

    def __init__(self, user_message: str, raw: str, status: Optional[int] = None):
        super().__init__(user_message)
        self.user_message = user_message
        self.raw = raw
        self.status = status

    def to_dict(self) -> dict:
        return {"user": self.user_message, "raw": self.raw, "status": self.status}


# status code → friendly Vietnamese message. Keep each one short and actionable.
STATUS_MESSAGES: dict[int, str] = {
    400: "Yêu cầu gửi đến AI không hợp lệ (prompt quá dài hoặc cấu hình sai).",
    401: "API key không hợp lệ hoặc đã hết hạn — kiểm tra lại trong Cài đặt.",
    402: "Tài khoản dịch vụ AI đã hết hạn mức thanh toán.",
    403: "API key không có quyền gọi model này.",
    404: "Model không tồn tại trên dịch vụ AI — kiểm tra tên model trong Cài đặt.",
    408: "Dịch vụ AI phản hồi quá chậm.",
    413: "Prompt quá lớn so với giới hạn của model.",
    422: "Dịch vụ AI từ chối tham số của yêu cầu — kiểm tra lại model/temperature.",
    429: "Đang bị giới hạn tốc độ — hệ thống đã thử lại nhưng vẫn không được.",
    500: "Dịch vụ AI gặp lỗi nội bộ.",
    502: "Dịch vụ AI tạm thời không phản hồi (gateway lỗi).",
    503: "Dịch vụ AI đang quá tải, hệ thống đã thử lại nhưng vẫn không được.",
    504: "Dịch vụ AI phản hồi quá chậm (gateway timeout).",
}


def translate_llm_error(exc: Exception) -> LLMError:
    """Convert any LLM-call exception into an LLMError with a Vietnamese user message."""
    if isinstance(exc, LLMError):
        return exc

    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        status = exc.response.status_code
        body = (exc.response.text or "")[:500]
        raw = f"HTTP {status} from {exc.response.url}\n{body}"
        user = STATUS_MESSAGES.get(status, f"Dịch vụ AI trả về lỗi {status}.")
        return LLMError(user, raw, status=status)

    if isinstance(exc, httpx.TimeoutException):
        return LLMError(
            "Dịch vụ AI không phản hồi trong thời gian cho phép.",
            f"httpx.TimeoutException: {exc}",
        )

    if isinstance(exc, httpx.NetworkError):
        return LLMError(
            "Không kết nối được với dịch vụ AI — kiểm tra mạng hoặc API base URL trong Cài đặt.",
            f"httpx.NetworkError: {exc}",
        )

    if isinstance(exc, httpx.HTTPError):
        return LLMError(
            "Có lỗi khi gọi dịch vụ AI, thử lại sau.",
            f"{type(exc).__name__}: {exc}",
        )

    # Not an LLM/network error — probably a RuntimeError from our own retry loop
    # or a tool-execution failure bubbled up. Keep the raw message but say it plainly.
    return LLMError(
        "Có lỗi khi chạy activity, thử lại hoặc xem chi tiết kỹ thuật.",
        f"{type(exc).__name__}: {exc}",
    )
