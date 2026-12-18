"""AI Error Doctor — diagnoses failed executions in plain Vietnamese for non-tech users
and proposes 1-click fixes (missing tools, placeholder URLs/emails, timeout, missing connector/key).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re

from agent import tools as tool_registry
from agent.llm import get_llm, is_local_endpoint
from agent.suggest import detect_missing_connectors, heuristic_suggest_tools
from core import db
from core.config import config

logger = logging.getLogger(__name__)


def _extract_error_pair(raw_err: str | None) -> tuple[str, str]:
    if not raw_err:
        return "", ""
    s = str(raw_err)
    if s.startswith("{"):
        try:
            d = json.loads(s)
            if isinstance(d, dict):
                return str(d.get("user") or ""), str(d.get("raw") or "")
        except Exception:
            pass
    return s, s


async def diagnose_execution(execution_id: int) -> dict:
    """Analyze a failed/timed-out execution and return plain-Vietnamese diagnosis + optional 1-click patch."""
    ex = db.get_execution(execution_id)
    if not ex:
        return {"ok": False, "error": "Không tìm thấy lần chạy này."}

    act = db.get_activity(ex["activity_id"])
    actions = db.list_actions(execution_id)
    user_err, tech_err = _extract_error_pair(ex.get("error"))
    combined_err = f"{user_err}\n{tech_err}"

    for a in actions:
        res = a.get("result")
        if isinstance(res, dict) and res.get("ok") is False and res.get("error"):
            combined_err += f"\n[Tool {a.get('tool_name')}]: {res.get('error')}"

    low_err = combined_err.lower()
    tool_registry.load_builtin_tools()
    all_specs = tool_registry.list_tools()

    # 1. Instant deterministic checks (works even when LLM key is broken/missing!)
    if "401" in low_err or "api key" in low_err or "missing llm_api_key" in low_err:
        return {
            "ok": True,
            "source": "rule",
            "summary": "Chưa có mã kết nối AI (API Key) hợp lệ hoặc mã đã hết hạn.",
            "fix_steps": "Mở trang Cài đặt → dán API Key mới (có thể lấy miễn phí với Google Gemini hoặc Groq) → bấm Kiểm tra kết nối & Lưu.",
            "action_url": "/setup",
            "action_label": "Mở trang Cài đặt AI →",
            "suggested_patch": None,
        }

    if "chưa có kết nối" in low_err:
        return {
            "ok": True,
            "source": "rule",
            "summary": "Công việc này cần gửi/đọc từ ứng dụng bên ngoài nhưng bạn chưa bật kết nối tương ứng.",
            "fix_steps": "Vào trang Dịch vụ kết nối để thêm tài khoản (Telegram, Email, Notion, Discord/Slack...) rồi chạy lại.",
            "action_url": "/connectors",
            "action_label": "Mở trang Dịch vụ kết nối →",
            "suggested_patch": None,
        }

    if "không có máy local nào đang online" in low_err or "chưa online" in low_err:
        return {
            "ok": True,
            "source": "rule",
            "summary": "Công việc yêu cầu thao tác trên máy tính cá nhân nhưng phần mềm tempo-local trên máy chưa bật.",
            "fix_steps": "Mở tempo-local run trên máy tính cá nhân của bạn hoặc đổi sang công cụ chạy trực tiếp trên Web.",
            "action_url": "/machines",
            "action_label": "Kiểm tra Máy của tôi →",
            "suggested_patch": None,
        }

    if act:
        prompt_txt = act.get("prompt") or ""
        current_tools = list(act.get("tools") or [])

        # Missing required tools check
        missing_conns = detect_missing_connectors(prompt_txt)
        if missing_conns:
            return {
                "ok": True,
                "source": "rule",
                "summary": f"Câu lệnh nhắc tới {', '.join(missing_conns)} nhưng dịch vụ này chưa được kết nối.",
                "fix_steps": f"Hãy kết nối {', '.join(missing_conns)} trước để AI có thể thực hiện yêu cầu.",
                "action_url": "/connectors",
                "action_label": "Đi tới Kết nối dịch vụ →",
                "suggested_patch": None,
            }

        recommended = heuristic_suggest_tools(prompt_txt, all_specs)
        missing_tools = [t for t in recommended if t not in current_tools]
        if missing_tools:
            merged_tools = list(dict.fromkeys([*current_tools, *missing_tools]))
            labels = [tool_registry.friendly_tool_label(t) for t in missing_tools]
            return {
                "ok": True,
                "source": "rule",
                "summary": f"Công việc chưa bật đủ công cụ cần thiết ({', '.join(labels)}).",
                "fix_steps": "Bấm nút 'Áp dụng sửa tự động' bên dưới để bật bổ sung công cụ cho AI.",
                "action_url": None,
                "action_label": None,
                "suggested_patch": {"tools": merged_tools},
            }

        if ex.get("status") == "timeout" or "quá thời gian" in low_err:
            cur_to = int(act.get("timeout_seconds") or 300)
            next_to = min(600, max(cur_to + 120, 180))
            return {
                "ok": True,
                "source": "rule",
                "summary": f"Tác vụ xử lý lâu hơn giới hạn hiện tại ({cur_to} giây).",
                "fix_steps": f"Bạn có thể tăng thời gian chờ tối đa lên {next_to} giây hoặc rút gọn số lượng tin/email cần đọc trong mỗi lần chạy.",
                "action_url": None,
                "action_label": None,
                "suggested_patch": {"timeout_seconds": next_to},
            }

        if "example.com" in prompt_txt:
            return {
                "ok": True,
                "source": "rule",
                "summary": "Trong yêu cầu cho AI vẫn còn địa chỉ mẫu giả 'example.com'.",
                "fix_steps": "Hãy bấm Sửa công việc và thay 'example.com' bằng địa chỉ trang web hoặc email thật của bạn.",
                "action_url": f"/activities/{act['id']}",
                "action_label": "Mở công việc để sửa →",
                "suggested_patch": None,
            }

    # 2. Optional LLM-assisted diagnosis when API key is healthy
    llm_ready = bool((config.llm_api_key or "").strip() or is_local_endpoint(config.llm_api_base))
    if llm_ready and act:
        catalog = ", ".join(t.name for t in all_specs)
        sys_msg = (
            "Bạn là bác sĩ chẩn đoán lỗi cho Tempo Agent (dành cho người không rành công nghệ). "
            "Đọc cấu hình công việc và thông báo lỗi, sau đó trả về ĐÚNG MỘT JSON hợp lệ:\n"
            "{\n"
            '  "summary": "1 câu tiếng Việt cực dễ hiểu giải thích vì sao lỗi",\n'
            '  "fix_steps": "1-2 câu hướng dẫn cách khắc phục cụ thể",\n'
            '  "suggested_prompt": "Câu prompt đã sửa tốt hơn (hoặc chuỗi rỗng nếu không cần sửa prompt)",\n'
            '  "suggested_tools": ["danh_sach_tool_nen_bat"]\n'
            "}\n"
            f"Chỉ chọn tool trong danh sách: {catalog}."
        )
        user_msg = (
            f"Tên việc: {act['name']}\n"
            f"Prompt hiện tại: {act['prompt']}\n"
            f"Tools đang bật: {act['tools']}\n"
            f"Chi tiết lỗi:\n{combined_err[:1500]}"
        )
        try:
            resp = await asyncio.wait_for(
                get_llm().chat(
                    messages=[{"role": "user", "content": user_msg}],
                    tools=None,
                    system=sys_msg,
                    max_retries=1,
                ),
                timeout=12.0,
            )
            m = re.search(r"\{[\s\S]*\}", resp.content or "")
            if m:
                parsed = json.loads(m.group(0))
                avail_names = {t.name for t in all_specs}
                patch: dict = {}
                sp = str(parsed.get("suggested_prompt") or "").strip()
                if sp and sp != act["prompt"]:
                    patch["prompt"] = sp
                st = parsed.get("suggested_tools")
                if isinstance(st, list):
                    clean_t = [str(x).strip() for x in st if str(x).strip() in avail_names]
                    if clean_t and clean_t != act["tools"]:
                        patch["tools"] = clean_t
                return {
                    "ok": True,
                    "source": "llm",
                    "summary": str(parsed.get("summary") or user_err or "Công việc gặp lỗi khi thực thi."),
                    "fix_steps": str(parsed.get("fix_steps") or "Kiểm tra lại câu lệnh hoặc công cụ đã bật."),
                    "action_url": None,
                    "action_label": None,
                    "suggested_patch": patch or None,
                }
        except Exception as exc:
            logger.debug("LLM error doctor fallback: %s", exc)

    return {
        "ok": True,
        "source": "rule",
        "summary": user_err or "Công việc gặp trục trặc khi thực thi.",
        "fix_steps": "Hãy kiểm tra lại nội dung yêu cầu cho AI, đảm bảo đường dẫn web/kết nối còn hoạt động rồi bấm Thử chạy lại.",
        "action_url": f"/activities/{ex['activity_id']}" if act else "/setup",
        "action_label": "Xem chi tiết công việc →",
        "suggested_patch": None,
    }
