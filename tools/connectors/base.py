"""Connector type registry: declarative field definitions + helpers."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ConnectorField:
    name: str
    label: str
    kind: str = "text"              # text | password | number | url | email | select
    required: bool = True
    placeholder: str = ""
    help: str = ""
    default: str | int | None = None
    options: list[str] = field(default_factory=list)


@dataclass
class ConnectorType:
    type: str                       # slug — "imap", "smtp", ...
    label: str                      # user-facing name
    icon: str                       # phosphor icon class
    description: str
    fields: list[ConnectorField]
    tool_names: list[str]           # tools this connector provides
    docs_url: str = ""              # where to get credentials


TYPES: dict[str, ConnectorType] = {}


def register(ct: ConnectorType) -> None:
    TYPES[ct.type] = ct


def all_types() -> list[ConnectorType]:
    return list(TYPES.values())


def get_type(slug: str) -> ConnectorType | None:
    return TYPES.get(slug)


# ---- registrations ----

register(ConnectorType(
    type="imap",
    label="Email (đọc — IMAP)",
    icon="ph-envelope-open",
    description="Đọc hộp thư đến, tìm kiếm mail. Gmail: bật 2FA rồi tạo App Password.",
    docs_url="https://support.google.com/accounts/answer/185833",
    fields=[
        ConnectorField("host", "IMAP host", placeholder="imap.gmail.com", default="imap.gmail.com"),
        ConnectorField("port", "Port", kind="number", default=993),
        ConnectorField("username", "Email", kind="email", placeholder="you@gmail.com"),
        ConnectorField("password", "App password", kind="password",
                       help="Không dùng mật khẩu Gmail thường — dùng App Password 16 ký tự."),
    ],
    tool_names=["imap_list_inbox", "imap_search", "imap_read_message"],
))

register(ConnectorType(
    type="smtp",
    label="Email (gửi — SMTP)",
    icon="ph-paper-plane-tilt",
    description="Gửi mail. Dùng cùng App Password như IMAP.",
    docs_url="https://support.google.com/accounts/answer/185833",
    fields=[
        ConnectorField("host", "SMTP host", placeholder="smtp.gmail.com", default="smtp.gmail.com"),
        ConnectorField("port", "Port", kind="number", default=587),
        ConnectorField("username", "Email", kind="email"),
        ConnectorField("password", "App password", kind="password"),
        ConnectorField("from_name", "Tên hiển thị", required=False, placeholder="Tempo Agent"),
    ],
    tool_names=["smtp_send_mail"],
))

register(ConnectorType(
    type="telegram",
    label="Telegram Bot",
    icon="ph-telegram-logo",
    description="Gửi & nhận tin nhắn qua Bot. Chat với @BotFather tạo bot lấy token, sau đó bấm 'Tự tìm Chat ID' ngay bên dưới.",
    docs_url="https://core.telegram.org/bots#creating-a-new-bot",
    fields=[
        ConnectorField("bot_token", "Bot token", kind="password",
                       placeholder="123456:ABC-DEF..."),
        ConnectorField("default_chat_id", "Chat ID mặc định", required=False,
                       placeholder="Bấm nút 'Tự tìm Chat ID' hoặc nhập số (VD: 123456789)",
                       help="Nhắn 1 tin bất kỳ cho Bot của bạn rồi bấm 'Tự tìm Chat ID của tôi' để điền tự động."),
    ],
    tool_names=["telegram_send_message"],
))

register(ConnectorType(
    type="discord_webhook",
    label="Discord Webhook",
    icon="ph-discord-logo",
    description="Gửi message vào channel qua webhook URL. Channel settings → Integrations → Webhooks.",
    fields=[
        ConnectorField("webhook_url", "Webhook URL", kind="url",
                       placeholder="https://discord.com/api/webhooks/..."),
        ConnectorField("default_username", "Username hiển thị", required=False,
                       placeholder="Tempo"),
    ],
    tool_names=["discord_send"],
))

register(ConnectorType(
    type="slack_webhook",
    label="Slack Webhook",
    icon="ph-slack-logo",
    description="Gửi message vào channel qua Incoming Webhook.",
    docs_url="https://api.slack.com/messaging/webhooks",
    fields=[
        ConnectorField("webhook_url", "Webhook URL", kind="url",
                       placeholder="https://hooks.slack.com/services/..."),
    ],
    tool_names=["slack_send"],
))

register(ConnectorType(
    type="notion",
    label="Notion",
    icon="ph-notebook",
    description="Tạo trang mới, ghi chú hoặc đọc bảng dữ liệu. Hỗ trợ dán trực tiếp link trang Notion.",
    docs_url="https://www.notion.so/my-integrations",
    fields=[
        ConnectorField("integration_token", "Integration token", kind="password",
                       placeholder="ntn_... hoặc secret_...",
                       help="Settings & members → Connections → Develop or manage integrations."),
        ConnectorField("default_parent_page_id", "Trang Notion gốc mặc định (Tuỳ chọn)", required=False,
                       placeholder="Dán link trang Notion hoặc bấm 'Chọn từ danh sách trang đã chia sẻ'",
                       help="Khi có trang mặc định, các mẫu tạo Nhật ký/Điểm tin sẽ tự lưu vào đây mà không cần hỏi mã ID."),
    ],
    tool_names=["notion_create_page", "notion_query_database", "notion_append_text"],
))

register(ConnectorType(
    type="github",
    label="GitHub",
    icon="ph-github-logo",
    description="Đọc/tạo issue, PR, file. Cần Personal Access Token (classic hoặc fine-grained).",
    docs_url="https://github.com/settings/tokens",
    fields=[
        ConnectorField("personal_access_token", "Token", kind="password",
                       placeholder="ghp_... hoặc github_pat_..."),
        ConnectorField("default_repo", "Repo mặc định", required=False,
                       placeholder="owner/name"),
    ],
    tool_names=["github_list_issues", "github_create_issue", "github_read_file"],
))
