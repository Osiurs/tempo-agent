"""Zero-dependency Vietnamese & English natural-language schedule parser (Phụ 4).

Converts everyday phrases (with or without Vietnamese accents) into a validated
5-field Unix cron string:
  - "mỗi 15 phút", "cứ 10p một lần"           -> "*/15 * * * *"
  - "mỗi 2 giờ", "3 tiếng một lần", "hàng giờ" -> "0 */2 * * *", "0 * * * *"
  - "7h30 sáng mỗi ngày", "hàng ngày lúc 21:00"-> "30 7 * * *", "0 21 * * *"
  - "8h sáng thứ 2 đến thứ 6", "9h ngày làm việc" -> "0 8 * * 1-5"
  - "20h tối chủ nhật", "8h30 t2, t4, t6"      -> "0 20 * * 0", "30 8 * * 1,3,5"
  - "9h sáng cuối tuần"                        -> "0 9 * * 6,0"
  - "8h ngày 15 hàng tháng", "mùng 1 lúc 9h"   -> "0 8 15 * *"
"""
from __future__ import annotations

import re
import unicodedata


def _strip_accents(text: str) -> str:
    norm = unicodedata.normalize("NFD", text or "")
    out = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    return out.replace("đ", "d").replace("Đ", "D")


_DOW_WORDS = {
    "hai": 1, "2": 1, "t2": 1, "mon": 1, "monday": 1,
    "ba": 2, "3": 2, "t3": 2, "tue": 2, "tuesday": 2,
    "tu": 3, "bon": 3, "4": 3, "t4": 3, "wed": 3, "wednesday": 3,
    "nam": 4, "5": 4, "t5": 4, "thu": 4, "thursday": 4,
    "sau": 5, "6": 5, "t6": 5, "fri": 5, "friday": 5,
    "bay": 6, "7": 6, "t7": 6, "sat": 6, "saturday": 6,
    "cn": 0, "chunhat": 0, "chu nhat": 0, "sun": 0, "sunday": 0, "0": 0,
}


def _extract_time_of_day(plain: str) -> tuple[int, int] | None:
    """Extract (hour_24, minute) from Vietnamese/English text."""
    # Named times without numbers
    if "nua dem" in plain or "midnight" in plain:
        return 0, 0

    hour: int | None = None
    minute: int = 0

    # Match patterns like "7h30", "07:30", "7 giờ 15", "8h", "8 gio", "9am", "8pm"
    m = re.search(
        r"\b(\d{1,2})\s*(?:h|gio|:)\s*(\d{1,2})?\s*(sang|trua|chieu|toi|dem|am|pm)?\b",
        plain,
    )
    meridiem = ""
    if m:
        hour = int(m.group(1))
        if m.group(2) is not None:
            minute = int(m.group(2))
        elif "ruoi" in plain[m.end(): m.end() + 8]:
            minute = 30
        meridiem = m.group(3) or ""
    else:
        m2 = re.search(r"\b(\d{1,2})\s*(am|pm|sang|trua|chieu|toi|dem)\b", plain)
        if m2:
            hour = int(m2.group(1))
            meridiem = m2.group(2)
            if "ruoi" in plain[m2.end(): m2.end() + 8]:
                minute = 30

    if hour is None:
        if "buoi sang" in plain or "moi sang" in plain:
            return 8, 0
        if "buoi trua" in plain or "moi trua" in plain or "giua trua" in plain:
            return 12, 0
        if "buoi chieu" in plain or "moi chieu" in plain:
            return 15, 0
        if "buoi toi" in plain or "moi toi" in plain:
            return 20, 0
        return None

    if not meridiem:
        # Look nearby in sentence for period of day
        if any(w in plain for w in ("chieu", "toi", "pm")):
            meridiem = "toi"
        elif "dem" in plain:
            meridiem = "dem"
        elif any(w in plain for w in ("sang", "am")):
            meridiem = "sang"
        elif "trua" in plain:
            meridiem = "trua"

    if meridiem in ("chieu", "toi", "pm") and 1 <= hour <= 11:
        hour += 12
    elif meridiem == "dem":
        if hour == 12:
            hour = 0
        elif 7 <= hour <= 11:
            hour += 12
    elif meridiem in ("sang", "am") and hour == 12:
        hour = 0
    elif meridiem == "trua" and 1 <= hour <= 3:
        hour += 12

    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def _extract_days_of_week(plain: str) -> str | None:
    if any(k in plain for k in ("ngay lam viec", "gio hanh chinh", "weekday", "weekdays")):
        return "1-5"
    if any(k in plain for k in ("cuoi tuan", "weekend", "weekends")):
        return "6,0"

    # Range like "thu 2 den thu 6", "t2 - t6", "thu hai toi thu sau"
    rng = re.search(
        r"\b(?:thu\s+|t)?(hai|ba|tu|bon|nam|sau|bay|[2-7]|cn|chu\s*nhat)\s*"
        r"(?:den|toi|-|->|~)\s*"
        r"(?:thu\s+|t)?(hai|ba|tu|bon|nam|sau|bay|[2-7]|cn|chu\s*nhat)\b",
        plain,
    )
    if rng:
        a_key = re.sub(r"\s+", " ", rng.group(1).strip())
        b_key = re.sub(r"\s+", " ", rng.group(2).strip())
        a = _DOW_WORDS.get(a_key)
        b = _DOW_WORDS.get(b_key)
        if a is not None and b is not None:
            if a == 1 and b == 0:
                return "*"
            if b == 0 and a >= 1:
                # e.g. T2 đến CN -> all week, T6 đến CN -> 5,6,0
                if a == 1:
                    return "*"
                return ",".join(str(x) for x in [*range(a, 7), 0])
            if a <= b:
                return f"{a}-{b}"

    # Explicit individual days: "thu 2", "thu hai", "t2", "chu nhat", "cn"
    found: list[int] = []
    for m in re.finditer(
        r"\b(?:thu\s*(hai|ba|tu|bon|nam|sau|bay|[2-7])|\b(t[2-7]|cn|chu\s*nhat|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b)",
        plain,
    ):
        tok = re.sub(r"\s+", " ", (m.group(1) or m.group(2) or "").strip())
        val = _DOW_WORDS.get(tok)
        if val is not None and val not in found:
            found.append(val)

    if found:
        if len(found) >= 7:
            return "*"
        return ",".join(str(d) for d in found)
    return None


def parse_natural_cron(text: str) -> dict:
    """Parse natural Vietnamese/English schedule phrase into a 5-field cron dict.

    Returns:
      {"ok": True, "cron": "...", "trigger_config": {...}}
      or {"ok": False, "error": "..."}
    """
    raw = (text or "").strip()
    if not raw:
        return {"ok": False, "error": "Hãy nhập câu mô tả thời gian (VD: '7h30 sáng thứ 2 đến thứ 6' hoặc 'mỗi 15 phút')."}

    # Already a raw 5-field cron expression? Pass straight through if valid.
    parts = raw.split()
    if len(parts) == 5 and all(re.match(r"^[\d\*,/\-\?a-zA-Z]+$", p) for p in parts):
        cfg = {"type": "cron", "minute": parts[0], "hour": parts[1], "day": parts[2], "month": parts[3], "day_of_week": parts[4]}
        return {"ok": True, "cron": " ".join(parts), "trigger_config": cfg}

    plain = _strip_accents(raw.lower())
    plain = re.sub(r"[,;]+", " ", plain)
    plain = re.sub(r"\s+", " ", plain).strip()

    # 1. Interval in minutes: "moi 15 phut", "cu 5p", "every 10 minutes", "moi phut"
    if re.search(r"\b(moi|hang|every)\s+phut\b", plain):
        cron = "*/1 * * * *"
    else:
        m_min = re.search(r"\b(?:moi|cu|every|lap lai)?\s*(\d{1,3})\s*(?:phut|p|min|mins|minutes)\b", plain)
        if m_min and any(k in plain for k in ("moi", "cu", "every", "lan", "lap")):
            n = int(m_min.group(1))
            if 1 <= n <= 59:
                dow = _extract_days_of_week(plain) or "*"
                cron = f"*/{n} * * * {dow}"
                p = cron.split()
                return {
                    "ok": True,
                    "cron": cron,
                    "trigger_config": {"type": "cron", "minute": p[0], "hour": p[1], "day": p[2], "month": p[3], "day_of_week": p[4]},
                }
            if n == 60:
                dow = _extract_days_of_week(plain) or "*"
                cron = f"0 * * * {dow}"
                p = cron.split()
                return {
                    "ok": True,
                    "cron": cron,
                    "trigger_config": {"type": "cron", "minute": p[0], "hour": p[1], "day": p[2], "month": p[3], "day_of_week": p[4]},
                }
        else:
            cron = ""

    if cron:
        p = cron.split()
        return {
            "ok": True,
            "cron": cron,
            "trigger_config": {"type": "cron", "minute": p[0], "hour": p[1], "day": p[2], "month": p[3], "day_of_week": p[4]},
        }

    # 2. Interval in hours: "moi 2 gio", "moi 3 tieng", "hang gio", "moi gio"
    if re.search(r"\b(moi|hang|every)\s+(gio|tieng|hour)\b", plain):
        dow = _extract_days_of_week(plain) or "*"
        cron = f"0 * * * {dow}"
        p = cron.split()
        return {
            "ok": True,
            "cron": cron,
            "trigger_config": {"type": "cron", "minute": p[0], "hour": p[1], "day": p[2], "month": p[3], "day_of_week": p[4]},
        }

    m_hr = re.search(r"\b(?:moi|cu|every)\s+(\d{1,2})\s*(?:gio|tieng|h|hr|hours?)\b", plain)
    if m_hr:
        nh = int(m_hr.group(1))
        if 1 <= nh <= 23:
            dow = _extract_days_of_week(plain) or "*"
            cron = f"0 */{nh} * * {dow}"
            p = cron.split()
            return {
                "ok": True,
                "cron": cron,
                "trigger_config": {"type": "cron", "minute": p[0], "hour": p[1], "day": p[2], "month": p[3], "day_of_week": p[4]},
            }

    # 3. Monthly day + time: "ngay 15 hang thang luc 9h", "mung 1 moi thang 8h30"
    m_dom = re.search(r"\b(?:ngay|mung|mong)\s+(\d{1,2})\s+(?:hang|moi)\s+thang\b", plain)
    if not m_dom and ("hang thang" in plain or "moi thang" in plain):
        m_dom = re.search(r"\b(?:ngay|mung|mong)\s+(\d{1,2})\b", plain)
    if m_dom:
        dom = int(m_dom.group(1))
        if 1 <= dom <= 31:
            hm = _extract_time_of_day(plain) or (9, 0)
            cron = f"{hm[1]} {hm[0]} {dom} * *"
            p = cron.split()
            return {
                "ok": True,
                "cron": cron,
                "trigger_config": {"type": "cron", "minute": p[0], "hour": p[1], "day": p[2], "month": p[3], "day_of_week": p[4]},
            }

    # 4. Multiple hours in a day: "8h sáng và 20h tối mỗi ngày", "7h, 12h, 19h hàng ngày"
    multi_matches = list(
        re.finditer(
            r"\b(\d{1,2})\s*(?:h|gio|:)\s*(\d{1,2})?\s*(sang|trua|chieu|toi|dem|am|pm)?\b",
            plain,
        )
    )
    if len(multi_matches) >= 2 and ("va" in plain or "," in raw or "lan" in plain or "hang ngay" in plain or "moi ngay" in plain):
        hours: list[int] = []
        mins: list[int] = []
        for mm in multi_matches:
            hh = int(mm.group(1))
            mn = int(mm.group(2)) if mm.group(2) is not None else 0
            mer = mm.group(3) or ""
            if mer in ("chieu", "toi", "pm") and 1 <= hh <= 11:
                hh += 12
            elif mer in ("sang", "am") and hh == 12:
                hh = 0
            if 0 <= hh <= 23 and 0 <= mn <= 59 and hh not in hours:
                hours.append(hh)
                mins.append(mn)
        if len(hours) >= 2 and len(set(mins)) == 1:
            dow_field = _extract_days_of_week(plain) or "*"
            hr_field = ",".join(str(h) for h in sorted(hours))
            cron = f"{mins[0]} {hr_field} * * {dow_field}"
            p = cron.split()
            return {
                "ok": True,
                "cron": cron,
                "trigger_config": {"type": "cron", "minute": p[0], "hour": p[1], "day": p[2], "month": p[3], "day_of_week": p[4]},
            }

    # 5. Daily or Weekly at specific time
    hm = _extract_time_of_day(plain)
    dow = _extract_days_of_week(plain)
    if hm is not None or dow is not None:
        hour, minute = hm if hm is not None else (9, 0)
        dow_field = dow if dow is not None else "*"
        cron = f"{minute} {hour} * * {dow_field}"
        p = cron.split()
        return {
            "ok": True,
            "cron": cron,
            "trigger_config": {"type": "cron", "minute": p[0], "hour": p[1], "day": p[2], "month": p[3], "day_of_week": p[4]},
        }

    # 6. Bare "mỗi ngày" / "hàng ngày" / "mỗi tuần" without explicit clock hour -> sensible morning default
    if any(k in plain for k in ("moi ngay", "hang ngay", "every day", "daily")):
        cron = "0 8 * * *"
        p = cron.split()
        return {
            "ok": True,
            "cron": cron,
            "trigger_config": {"type": "cron", "minute": p[0], "hour": p[1], "day": p[2], "month": p[3], "day_of_week": p[4]},
        }
    if any(k in plain for k in ("moi tuan", "hang tuan", "every week", "weekly")):
        cron = "0 9 * * 1"
        p = cron.split()
        return {
            "ok": True,
            "cron": cron,
            "trigger_config": {"type": "cron", "minute": p[0], "hour": p[1], "day": p[2], "month": p[3], "day_of_week": p[4]},
        }

    return {
        "ok": False,
        "error": "Chưa nhận diện được lịch. Bạn thử viết rõ giờ hoặc chu kỳ nhé — ví dụ: '7h30 sáng thứ 2 đến thứ 6', 'mỗi 30 phút', 'chiều nay 16h', 'sau 20 phút nữa'.",
    }


def parse_natural_schedule(text: str, now=None) -> dict:
    """Parse either a one-time Vietnamese reminder ('sau 30 phút nữa', 'chiều mai 15h')
    into a DateTrigger OR a recurring schedule into a CronTrigger.
    """
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from core.config import config

    raw = (text or "").strip()
    if not raw:
        return parse_natural_cron(raw)

    if now is None:
        try:
            tz = ZoneInfo(config.timezone)
        except Exception:
            from datetime import timezone as _tz
            tz = _tz.utc
        now = datetime.now(tz)

    plain = _strip_accents(raw.lower())
    plain = re.sub(r"[,;]+", " ", plain)
    plain = re.sub(r"\s+", " ", plain).strip()

    is_recurring = any(
        w in plain
        for w in ("moi ", "hang ", "cu ", "every ", "daily", "weekly", "hourly", "den thu", "t2,", "thu 2,")
    )

    if not is_recurring:
        # A. Relative offset: "sau 20 phut nua", "30 phut nua", "sau 2 tieng", "1 gio nua"
        m_rel_min = re.search(
            r"\b(?:sau\s+)?(\d{1,4})\s*(?:phut|p|min|mins|minutes)(?:\s+nua|\s+toi)?\b",
            plain,
        )
        if m_rel_min and ("sau " in plain or "nua" in plain or "trong " in plain):
            mins = int(m_rel_min.group(1))
            if 1 <= mins <= 10080:
                target = (now + timedelta(minutes=mins)).replace(microsecond=0)
                iso = target.strftime("%Y-%m-%dT%H:%M:%S")
                human = f"1 lần lúc {target.strftime('%H:%M · %d/%m/%Y')} (sau {mins} phút)"
                return {
                    "ok": True,
                    "kind": "date",
                    "run_date": iso,
                    "human_vi": human,
                    "trigger_config": {"type": "date", "run_date": iso},
                }

        m_rel_hr = re.search(
            r"\b(?:sau\s+)?(\d{1,3})\s*(?:gio|tieng|h|hours?)(?:\s+nua|\s+toi)?\b",
            plain,
        )
        if m_rel_hr and ("sau " in plain or "nua" in plain):
            hrs = int(m_rel_hr.group(1))
            if 1 <= hrs <= 720:
                target = (now + timedelta(hours=hrs)).replace(microsecond=0)
                iso = target.strftime("%Y-%m-%dT%H:%M:%S")
                human = f"1 lần lúc {target.strftime('%H:%M · %d/%m/%Y')} (sau {hrs} giờ)"
                return {
                    "ok": True,
                    "kind": "date",
                    "run_date": iso,
                    "human_vi": human,
                    "trigger_config": {"type": "date", "run_date": iso},
                }

        # B. One-time today / tomorrow / day-after-tomorrow:
        # "hom nay 16h", "chieu nay 15h30", "toi nay 20h", "sang mai 8h", "ngay mai luc 9h", "ngay kia 10h"
        day_offset: int | None = None
        if any(k in plain for k in ("ngay kia", "mot")):
            if "ngay kia" in plain:
                day_offset = 2
        if day_offset is None and any(k in plain for k in ("ngay mai", "sang mai", "trua mai", "chieu mai", "toi mai", "dem mai", "tomorrow")):
            day_offset = 1
        elif day_offset is None and any(k in plain for k in ("hom nay", "sang nay", "trua nay", "chieu nay", "toi nay", "dem nay", "today", "tonight")):
            day_offset = 0

        if day_offset is not None:
            hm = _extract_time_of_day(plain)
            if hm is None:
                if "sang" in plain:
                    hm = (8, 0)
                elif "trua" in plain:
                    hm = (12, 0)
                elif "chieu" in plain:
                    hm = (15, 0)
                elif "toi" in plain or "tonight" in plain:
                    hm = (20, 0)
                else:
                    hm = (9, 0)
            target = (now + timedelta(days=day_offset)).replace(
                hour=hm[0], minute=hm[1], second=0, microsecond=0
            )
            if day_offset == 0 and target <= now:
                # If time already passed today, bump gently by 1 day or warn if clearly past
                target = target + timedelta(days=1)
            iso = target.strftime("%Y-%m-%dT%H:%M:%S")
            day_lbl = "hôm nay" if target.date() == now.date() else (
                "ngày mai" if target.date() == (now + timedelta(days=1)).date() else target.strftime("%d/%m/%Y")
            )
            human = f"1 lần lúc {target.strftime('%H:%M')} {day_lbl}"
            return {
                "ok": True,
                "kind": "date",
                "run_date": iso,
                "human_vi": human,
                "trigger_config": {"type": "date", "run_date": iso},
            }

    cron_res = parse_natural_cron(raw)
    if cron_res.get("ok"):
        cron_res.setdefault("kind", "cron")
    return cron_res
