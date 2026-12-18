"""Built-in activity templates. Pure data — 1-click ready for non-technical users.

Includes ready-made templates for:
- Built-in local/web tasks & everyday life (weather, reminders, daily notes, smart web reader)
- RSS News & smart memory-backed digests (no duplicate alerts)
- Telegram notifications & alerts
- Email (IMAP inbox summaries & SMTP reports)
- Notion daily journals & article clippers
- Discord / Slack team reminders

Templates with customizable parameters declare `inputs` + `prompt_template` so
the Web UI prompts the user with friendly fill-in-the-blank questions instead of
saving placeholder strings like `example.com`. Every template also keeps a valid
default `prompt` so zero-arg API calls work out of the box.
"""
from __future__ import annotations

TEMPLATES: list[dict] = [
    # ==================== Sẵn dùng ngay (không cần kết nối ngoài) ====================
    {
        "id": "weather-morning",
        "icon": "ph-cloud-sun",
        "category": "Sức khoẻ & Cá nhân",
        "name": "Dự báo thời tiết sáng & nhắc áo mưa",
        "description": "Mỗi 6h45 sáng kiểm tra thời tiết thành phố của bạn và nhắc mang ô/áo mưa nếu dễ mưa.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "45", "hour": "6",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "inputs": [
            {
                "key": "city",
                "label": "Thành phố / Tỉnh của bạn",
                "placeholder": "VD: Hà Nội, TP. Hồ Chí Minh, Đà Nẵng...",
                "default": "Hà Nội",
            }
        ],
        "prompt_template": (
            "Dùng weather_forecast xem thời tiết hôm nay tại {city}. "
            "Viết bản tin ngắn 2-3 câu thân thiện (nhiệt độ, trời nắng hay mưa, có cần mang áo mưa/ô không) "
            "rồi hiện thông báo bằng desktop_notify."
        ),
        "prompt": (
            "Dùng weather_forecast xem thời tiết hôm nay tại Hà Nội. "
            "Viết bản tin ngắn 2-3 câu thân thiện (nhiệt độ, trời nắng hay mưa, có cần mang áo mưa/ô không) "
            "rồi hiện thông báo bằng desktop_notify."
        ),
        "tools": ["weather_forecast", "desktop_notify"],
    },
    {
        "id": "reminder-water",
        "icon": "ph-drop",
        "category": "Sức khoẻ & Cá nhân",
        "name": "Nhắc uống nước",
        "description": "Mỗi 2 giờ trong giờ làm việc (8h–18h, T2–T6), hiện thông báo nhắc uống nước.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "8-18/2",
                           "day": "*", "month": "*", "day_of_week": "1-5"},
        "prompt": "Viết một lời nhắc ngắn (1 câu) khuyến khích tôi uống nước, giọng thân thiện. "
                  "Hiện lên màn hình bằng desktop_notify và ghi lại bằng log_message.",
        "tools": ["desktop_notify", "log_message"],
    },
    {
        "id": "lunch-reminder",
        "icon": "ph-fork-knife",
        "category": "Sức khoẻ & Cá nhân",
        "name": "Nhắc nghỉ trưa",
        "description": "Mỗi 12h trưa (T2–T6), nhắc nghỉ ăn trưa và rời mắt khỏi màn hình.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "12",
                           "day": "*", "month": "*", "day_of_week": "1-5"},
        "prompt": "Viết một lời nhắc ngắn (1-2 câu) về việc nghỉ trưa, ăn uống và thư giãn mắt 30 phút. "
                  "Hiện bằng desktop_notify và ghi lại bằng log_message.",
        "tools": ["desktop_notify", "log_message"],
    },
    {
        "id": "morning-briefing",
        "icon": "ph-sun",
        "category": "Sức khoẻ & Cá nhân",
        "name": "Lời chào buổi sáng",
        "description": "Mỗi 7h sáng, gửi lời chào ngày mới và nhắc lên kế hoạch trong ngày.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "7",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "prompt": "Viết một lời chào buổi sáng ngắn gọn (2-3 câu) kèm gợi ý nhẹ nhàng "
                  "về việc chọn 3 việc quan trọng nhất trong ngày. Hiện thông báo bằng desktop_notify.",
        "tools": ["desktop_notify", "log_message"],
    },
    {
        "id": "daily-note",
        "icon": "ph-notepad",
        "category": "Ghi chú & Công việc",
        "name": "Ghi chú hằng ngày",
        "description": "Mỗi 8h sáng, tự tạo file notes-YYYY-MM-DD.md với khung việc cần làm trong ngày.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "8",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "prompt": "Tạo file notes/notes-YYYY-MM-DD.md (YYYY-MM-DD là ngày hôm nay) "
                  "với nội dung là một tiêu đề markdown '# Ngày DD/MM/YYYY' và ba mục trống: "
                  "## Việc cần làm, ## Việc đã làm, ## Suy nghĩ. Dùng tool write_file.",
        "tools": ["write_file", "log_message"],
    },
    {
        "id": "weekly-review",
        "icon": "ph-chart-line-up",
        "category": "Ghi chú & Công việc",
        "name": "Tổng kết cuối tuần",
        "description": "Mỗi Chủ nhật 20h, tạo file review-YYYY-WW.md để nhìn lại tuần qua.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "20",
                           "day": "*", "month": "*", "day_of_week": "0"},
        "prompt": "Tạo file reviews/review-YYYY-WW.md (WW là tuần hiện tại) "
                  "với các mục: ## Thành tựu, ## Chưa xong, ## Học được gì, ## Tuần tới. "
                  "Để trống nội dung dưới mỗi mục. Dùng write_file.",
        "tools": ["write_file", "log_message"],
    },
    {
        "id": "backup-notes",
        "icon": "ph-cloud-arrow-up",
        "category": "Ghi chú & Công việc",
        "name": "Kiểm kê thư mục ghi chú",
        "description": "Mỗi tối 21h kiểm tra danh sách và số lượng file ghi chú đã lưu trong Hộp thư tệp.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "21",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "prompt": "Liệt kê tất cả file trong notes bằng list_directory, "
                  "rồi tóm tắt tổng số file tìm được.",
        "tools": ["list_directory", "log_message"],
    },

    # ==================== Tin tức & Web thông minh ====================
    {
        "id": "rss-morning-news",
        "icon": "ph-newspaper",
        "category": "Tin tức & RSS",
        "name": "Điểm tin sáng tiếng Việt (RSS)",
        "description": "Mỗi 7h30 sáng đọc RSS tin mới VnExpress, chọn 5 tin đáng chú ý nhất và lưu vào Hộp thư kết quả.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "30", "hour": "7",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "inputs": [
            {
                "key": "rss_url",
                "label": "Nguồn RSS tin tức",
                "placeholder": "https://vnexpress.net/rss/tin-moi-nhat.rss",
                "default": "https://vnexpress.net/rss/tin-moi-nhat.rss",
            }
        ],
        "prompt_template": (
            "Đọc 10 bài mới nhất từ RSS {rss_url} bằng rss_fetch. "
            "Chọn 5 tin quan trọng nhất, tóm tắt mỗi tin 1-2 câu tiếng Việt dễ đọc kèm đường link, "
            "lưu vào file news/diem-tin-YYYY-MM-DD.md bằng write_file và trả về bản tóm tắt."
        ),
        "prompt": (
            "Đọc 10 bài mới nhất từ RSS https://vnexpress.net/rss/tin-moi-nhat.rss bằng rss_fetch. "
            "Chọn 5 tin quan trọng nhất, tóm tắt mỗi tin 1-2 câu tiếng Việt dễ đọc kèm đường link, "
            "lưu vào file news/diem-tin-YYYY-MM-DD.md bằng write_file và trả về bản tóm tắt."
        ),
        "tools": ["rss_fetch", "write_file"],
    },
    {
        "id": "rss-smart-watch",
        "icon": "ph-brain",
        "category": "Tin tức & RSS",
        "name": "Canh tin mới theo chủ đề (không báo trùng)",
        "description": "Mỗi 30 phút kiểm tra tin mới, dùng Trí nhớ AI để chỉ báo khi có bài MỚI chưa từng báo lần trước.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "*/30", "hour": "7-22",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "inputs": [
            {
                "key": "topic",
                "label": "Từ khoá / Chủ đề bạn quan tâm",
                "placeholder": "VD: trí tuệ nhân tạo, giá vàng, bất động sản...",
                "default": "công nghệ AI",
            }
        ],
        "prompt_template": (
            "Dùng rss_fetch đọc 10 tin mới nhất từ https://vnexpress.net/rss/so-hoa.rss. "
            "Đối chiếu với trí nhớ lần chạy trước: tìm các bài liên quan tới '{topic}' mà CHƯA có trong trí nhớ. "
            "Nếu có bài mới, hiện tóm tắt bằng desktop_notify và dùng remember_info lưu lại danh sách link đã báo. "
            "Nếu không có bài mới nào, chỉ kết thúc ngắn gọn."
        ),
        "prompt": (
            "Dùng rss_fetch đọc 10 tin mới nhất từ https://vnexpress.net/rss/so-hoa.rss. "
            "Đối chiếu với trí nhớ lần chạy trước: tìm các bài liên quan tới 'công nghệ AI' mà CHƯA có trong trí nhớ. "
            "Nếu có bài mới, hiện tóm tắt bằng desktop_notify và dùng remember_info lưu lại danh sách link đã báo. "
            "Nếu không có bài mới nào, chỉ kết thúc ngắn gọn."
        ),
        "tools": ["rss_fetch", "remember_info", "recall_info", "desktop_notify"],
    },
    {
        "id": "rss-tech-digest",
        "icon": "ph-cpu",
        "category": "Tin tức & RSS",
        "name": "Tóm tắt tin Công nghệ quốc tế",
        "description": "Mỗi 8h00 sáng đọc RSS Hacker News, dịch & tóm tắt 5 chủ đề nổi bật sang tiếng Việt.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "8",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "prompt": "Lấy 8 bài mới từ https://hnrss.org/frontpage bằng rss_fetch. "
                  "Dịch tiêu đề và viết 1 câu giải thích dễ hiểu bằng tiếng Việt cho 5 bài hay nhất, "
                  "lưu vào news/tech-YYYY-MM-DD.md bằng write_file và hiển thị bản tóm tắt.",
        "tools": ["rss_fetch", "write_file"],
    },
    {
        "id": "web-page-digest",
        "icon": "ph-article",
        "category": "Tin tức & RSS",
        "name": "Đọc & tóm tắt trang web bất kỳ",
        "description": "Chỉ cần dán đường link trang web/báo (không cần RSS), AI tự đọc nội dung sạch và tóm tắt ý chính.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "8",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "inputs": [
            {
                "key": "target_url",
                "label": "Đường link trang web cần đọc",
                "placeholder": "https://vnexpress.net/so-hoa",
                "default": "https://vnexpress.net/so-hoa",
            }
        ],
        "prompt_template": (
            "Dùng web_read_page đọc nội dung trang {target_url}. "
            "Tóm tắt 5 thông tin nổi bật nhất bằng tiếng Việt ngắn gọn, dễ hiểu và lưu vào news/tom-tat-web-YYYY-MM-DD.md bằng write_file."
        ),
        "prompt": (
            "Dùng web_read_page đọc nội dung trang https://vnexpress.net/so-hoa. "
            "Tóm tắt 5 thông tin nổi bật nhất bằng tiếng Việt ngắn gọn, dễ hiểu và lưu vào news/tom-tat-web-YYYY-MM-DD.md bằng write_file."
        ),
        "tools": ["web_read_page", "write_file"],
    },

    # ==================== Telegram ====================
    {
        "id": "telegram-rss-digest",
        "icon": "ph-paper-plane-tilt",
        "category": "Telegram",
        "requires_connector": "Telegram",
        "requires_connector_types": ["telegram"],
        "name": "Bắn điểm tin RSS sáng qua Telegram",
        "description": "Mỗi 7h30 sáng lấy 5 tin mới nhất từ RSS rồi gửi bản tóm tắt gọn gàng vào Telegram.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "30", "hour": "7",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "inputs": [
            {
                "key": "rss_url",
                "label": "Nguồn tin RSS muốn nhận mỗi sáng",
                "placeholder": "https://vnexpress.net/rss/tin-moi-nhat.rss",
                "default": "https://vnexpress.net/rss/tin-moi-nhat.rss",
            }
        ],
        "prompt_template": (
            "Dùng rss_fetch lấy 8 tin mới từ {rss_url}. "
            "Chọn 5 tin nổi bật nhất, trình bày gạch đầu dòng ngắn gọn dễ đọc trên điện thoại "
            "kèm link bài gốc, rồi gửi cho tôi qua telegram_send_message."
        ),
        "prompt": "Dùng rss_fetch lấy 8 tin mới từ https://vnexpress.net/rss/tin-moi-nhat.rss. "
                  "Chọn 5 tin nổi bật nhất, trình bày gạch đầu dòng ngắn gọn dễ đọc trên điện thoại "
                  "kèm link bài gốc, rồi gửi cho tôi qua telegram_send_message.",
        "tools": ["rss_fetch", "telegram_send_message"],
    },
    {
        "id": "telegram-website-alert",
        "icon": "ph-siren",
        "category": "Telegram",
        "requires_connector": "Telegram",
        "requires_connector_types": ["telegram"],
        "name": "Canh website lỗi báo ngay qua Telegram",
        "description": "Mỗi 10 phút kiểm tra website của bạn; chỉ nhắn Telegram khi web bị sập hoặc lỗi.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "*/10", "hour": "*",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "inputs": [
            {
                "key": "site_url",
                "label": "Địa chỉ Website của bạn (bắt đầu bằng https://)",
                "placeholder": "https://ten-mien-cua-ban.vn",
                "default": "https://example.com",
            }
        ],
        "prompt_template": (
            "Dùng http_get kiểm tra địa chỉ {site_url}. "
            "Nếu mã phản hồi là 200 thì chỉ cần kết thúc ngắn gọn, KHÔNG gửi tin nhắn. "
            "Nếu khác 200 hoặc lỗi kết nối, hãy gửi cảnh báo khẩn qua telegram_send_message."
        ),
        "prompt": "Dùng http_get kiểm tra địa chỉ https://example.com. "
                  "Nếu mã phản hồi là 200 thì chỉ cần kết thúc ngắn gọn, KHÔNG gửi tin nhắn. "
                  "Nếu khác 200 hoặc lỗi kết nối, hãy gửi cảnh báo khẩn qua telegram_send_message.",
        "tools": ["http_get", "telegram_send_message"],
    },
    {
        "id": "telegram-daily-todo",
        "icon": "ph-check-square-offset",
        "category": "Telegram",
        "requires_connector": "Telegram",
        "requires_connector_types": ["telegram"],
        "name": "Nhắc danh sách việc cần làm qua Telegram",
        "description": "Mỗi 8h15 sáng (T2–T6) đọc file ghi chú hôm nay và gửi lời nhắc qua Telegram.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "15", "hour": "8",
                           "day": "*", "month": "*", "day_of_week": "1-5"},
        "prompt": "Thử đọc file notes/notes-YYYY-MM-DD.md (ngày hôm nay) bằng read_file. "
                  "Nếu có nội dung, tóm tắt các mục cần làm và gửi qua telegram_send_message. "
                  "Nếu chưa có file, hãy gửi một tin nhắn chúc ngày làm việc hiệu quả kèm gợi ý viết 3 mục tiêu.",
        "tools": ["read_file", "telegram_send_message"],
    },

    # ==================== Email (IMAP / SMTP) ====================
    {
        "id": "email-morning-digest",
        "icon": "ph-envelope-open",
        "category": "Email",
        "requires_connector": "Email (IMAP)",
        "requires_connector_types": ["imap"],
        "name": "Tóm tắt Email chưa đọc buổi sáng",
        "description": "Mỗi 8h30 sáng (T2–T6) kiểm tra hộp thư đến, lọc email quan trọng và tóm tắt tiếng Việt.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "30", "hour": "8",
                           "day": "*", "month": "*", "day_of_week": "1-5"},
        "prompt": "Dùng imap_list_inbox (unread_only=true, limit=10) để xem các email chưa đọc. "
                  "Với tối đa 3 email có vẻ quan trọng nhất (không phải quảng cáo), dùng imap_read_message đọc nội dung "
                  "rồi viết bản tóm tắt tiếng Việt ngắn gọn lưu vào notes/email-YYYY-MM-DD.md bằng write_file.",
        "tools": ["imap_list_inbox", "imap_read_message", "write_file"],
    },
    {
        "id": "email-urgent-watch",
        "icon": "ph-bell-ringing",
        "category": "Email",
        "requires_connector": "Email (IMAP)",
        "requires_connector_types": ["imap"],
        "name": "Canh Email khẩn theo từ khoá",
        "description": "Mỗi 30 phút trong giờ làm việc tìm email có từ khoá khẩn và báo ngay trên màn hình.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "*/30", "hour": "8-18",
                           "day": "*", "month": "*", "day_of_week": "1-5"},
        "inputs": [
            {
                "key": "keyword",
                "label": "Từ khoá tiêu đề Email cần canh",
                "placeholder": "VD: URGENT, gấp, hoá đơn...",
                "default": "URGENT",
            }
        ],
        "prompt_template": (
            'Dùng imap_search với query \'UNSEEN SUBJECT "{keyword}"\' để kiểm tra thư khẩn chưa đọc. '
            "Đối chiếu với trí nhớ lần trước để không báo lại thư cũ. Nếu có thư mới, dùng desktop_notify hiện thông báo tiêu đề & người gửi, rồi lưu ID thư bằng remember_info. "
            "Nếu không có, chỉ kết thúc ngắn gọn."
        ),
        "prompt": 'Dùng imap_search với query \'UNSEEN SUBJECT "URGENT"\' để kiểm tra thư khẩn chưa đọc. '
                  "Nếu có thư mới, dùng desktop_notify hiện thông báo tiêu đề và người gửi lên màn hình. "
                  "Nếu không có, chỉ kết thúc ngắn gọn.",
        "tools": ["imap_search", "remember_info", "desktop_notify"],
    },
    {
        "id": "email-weekly-report",
        "icon": "ph-paper-plane-right",
        "category": "Email",
        "requires_connector": "Email (SMTP)",
        "requires_connector_types": ["smtp"],
        "name": "Gửi Email báo cáo tổng kết chiều Thứ Sáu",
        "description": "Mỗi 17h00 Thứ Sáu tổng hợp các file ghi chú trong tuần và gửi Email báo cáo.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "17",
                           "day": "*", "month": "*", "day_of_week": "5"},
        "inputs": [
            {
                "key": "recipient_email",
                "label": "Địa chỉ Email nhận báo cáo",
                "placeholder": "ban@congty.vn",
                "default": "you@example.com",
            }
        ],
        "prompt_template": (
            "Dùng list_directory xem các file trong notes, đọc tối đa 3 file gần nhất bằng read_file, "
            "tổng hợp thành bản tóm tắt công việc tuần gọn gàng bằng tiếng Việt rồi gửi qua smtp_send_mail "
            "tới địa chỉ {recipient_email}."
        ),
        "prompt": "Dùng list_directory xem các file trong notes, đọc 3 file gần nhất bằng read_file, "
                  "tổng hợp thành bản tóm tắt công việc tuần gọn gàng bằng tiếng Việt rồi gửi qua smtp_send_mail "
                  "tới địa chỉ you@example.com.",
        "tools": ["list_directory", "read_file", "smtp_send_mail"],
    },

    # ==================== Notion & Nhóm chat (Discord / Slack) ====================
    {
        "id": "notion-daily-journal",
        "icon": "ph-notebook",
        "category": "Notion & Nhóm chat",
        "requires_connector": "Notion",
        "requires_connector_types": ["notion"],
        "name": "Tạo trang Nhật ký ngày mới trên Notion",
        "description": "Mỗi 7h00 sáng tự tạo một trang Notion mới dưới trang gốc của bạn.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "7",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "inputs": [
            {
                "key": "notion_page",
                "label": "Đường link trang Notion gốc (bỏ trống nếu đã chọn Trang mặc định khi kết nối Notion)",
                "placeholder": "https://www.notion.so/...",
                "default": "",
            }
        ],
        "prompt_template": (
            "Dùng notion_create_page tạo một trang mới có tiêu đề 'Nhật ký DD/MM/YYYY' "
            "(parent_page_id='{notion_page}') "
            "với nội dung khung gồm: Mục tiêu hôm nay, Việc ưu tiên và Ghi chú nhanh."
        ),
        "prompt": "Dùng notion_create_page tạo một trang mới có tiêu đề 'Nhật ký DD/MM/YYYY' "
                  "với nội dung khung gồm: Mục tiêu hôm nay, Việc ưu tiên và Ghi chú nhanh.",
        "tools": ["notion_create_page"],
    },
    {
        "id": "notion-rss-clipper",
        "icon": "ph-bookmarks",
        "category": "Notion & Nhóm chat",
        "requires_connector": "Notion",
        "requires_connector_types": ["notion"],
        "name": "Lưu bản tin RSS cuối ngày vào Notion",
        "description": "Mỗi 21h00 tối gom 5 tin hay nhất từ RSS, tóm tắt và lưu thành trang Notion đọc sau.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "21",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "inputs": [
            {
                "key": "rss_url",
                "label": "Nguồn tin RSS",
                "placeholder": "https://vnexpress.net/rss/khoa-hoc.rss",
                "default": "https://vnexpress.net/rss/khoa-hoc.rss",
            },
            {
                "key": "notion_page",
                "label": "Đường link trang Notion gốc (bỏ trống nếu đã đặt mặc định)",
                "placeholder": "https://www.notion.so/...",
                "default": "",
            },
        ],
        "prompt_template": (
            "Dùng rss_fetch lấy 6 tin mới từ {rss_url}, "
            "tóm tắt ngắn gọn từng bài kèm đường dẫn, rồi lưu thành một trang mới 'Điểm tin DD/MM/YYYY' "
            "bằng notion_create_page (parent_page_id='{notion_page}')."
        ),
        "prompt": "Dùng rss_fetch lấy 6 tin mới từ https://vnexpress.net/rss/khoa-hoc.rss, "
                  "tóm tắt ngắn gọn từng bài kèm đường dẫn, rồi lưu thành một trang mới 'Điểm tin Khoa học DD/MM/YYYY' "
                  "bằng notion_create_page.",
        "tools": ["rss_fetch", "notion_create_page"],
    },
    {
        "id": "chat-standup-reminder",
        "icon": "ph-chats-circle",
        "category": "Notion & Nhóm chat",
        "requires_connector": "Discord hoặc Slack",
        "requires_connector_types": ["discord_webhook", "slack_webhook"],
        "name": "Nhắc họp Standup sáng trên Discord / Slack",
        "description": "Mỗi 9h00 sáng (T2–T6) gửi tin nhắc cả nhóm cập nhật 3 ý công việc đầu ngày.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "9",
                           "day": "*", "month": "*", "day_of_week": "1-5"},
        "prompt": "Soạn lời nhắc họp đầu ngày ngắn gọn, vui vẻ với 3 câu hỏi: "
                  "1) Hôm qua đã xong gì? 2) Hôm nay làm gì? 3) Có vướng mắc nào cần hỗ trợ không? "
                  "Gửi vào kênh nhóm bằng discord_send hoặc slack_send (tuỳ công cụ đang bật).",
        "tools": ["discord_send", "slack_send"],
    },

    # ==================== Giám sát Web / Hệ thống ====================
    {
        "id": "health-check",
        "icon": "ph-heartbeat",
        "category": "Giám sát Web",
        "name": "Kiểm tra sức khoẻ API",
        "description": "Mỗi 15 phút gọi thử một địa chỉ API và ghi lại mã trạng thái.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "*/15", "hour": "*",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "inputs": [
            {
                "key": "api_url",
                "label": "Địa chỉ API cần kiểm tra",
                "placeholder": "https://httpbin.org/status/200",
                "default": "https://httpbin.org/status/200",
            }
        ],
        "prompt_template": (
            "Gọi GET {api_url} bằng http_get, "
            "rồi ghi nhận kết quả (mã trạng thái HTTP) bằng log_message."
        ),
        "prompt": "Gọi GET https://httpbin.org/status/200 bằng http_get, "
                  "rồi ghi nhận kết quả (mã trạng thái HTTP) bằng log_message.",
        "tools": ["http_get", "log_message"],
    },
    {
        "id": "ping-url",
        "icon": "ph-globe",
        "category": "Giám sát Web",
        "name": "Theo dõi Website cố định",
        "description": "Mỗi 10 phút kiểm tra website/dịch vụ của bạn và hiện thông báo ngay nếu web phản hồi lỗi.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "*/10", "hour": "*",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "inputs": [
            {
                "key": "site_url",
                "label": "Địa chỉ Website cần theo dõi",
                "placeholder": "https://ten-mien-cua-ban.vn",
                "default": "https://example.com/health",
            }
        ],
        "prompt_template": (
            "Gọi GET {site_url} bằng http_get. "
            "Nếu mã trạng thái khác 200, hãy ghi cảnh báo bằng log_message và hiện thông báo bằng desktop_notify."
        ),
        "prompt": "Gọi GET https://example.com/health bằng http_get. "
                  "Nếu mã trạng thái khác 200, hãy ghi cảnh báo bằng log_message và hiện thông báo bằng desktop_notify.",
        "tools": ["http_get", "desktop_notify", "log_message"],
    },
]


def by_id(tid: str) -> dict | None:
    for t in TEMPLATES:
        if t["id"] == tid:
            return t
    return None


def render_template_prompt(tpl: dict, user_inputs: dict | None = None) -> str:
    """Substitute user-provided fill-in-the-blank values into `prompt_template` safely."""
    inputs_spec = tpl.get("inputs") or []
    tmpl_str = tpl.get("prompt_template")
    if not inputs_spec or not tmpl_str or not user_inputs:
        return tpl["prompt"]

    values: dict[str, str] = {}
    for spec in inputs_spec:
        k = spec["key"]
        raw_val = user_inputs.get(k)
        val = str(raw_val).strip() if raw_val is not None else ""
        if not val:
            val = str(spec.get("default") or "").strip()
        values[k] = val

    out = tmpl_str
    for k, v in values.items():
        out = out.replace("{" + k + "}", v)
    # Clean up empty optional parent_page_id=''
    out = out.replace(" (parent_page_id='')", "")
    return out
