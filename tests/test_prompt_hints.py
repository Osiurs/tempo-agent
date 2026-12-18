"""Tests for the regex-only prompt coaching layer.

These tests cover Layer 1 (passive hints) and the static part of Layer 2
(clarification questions). Layer 3 lives in test_activity_wizard because it
needs the LLM path.
"""
from __future__ import annotations

from agent.prompt_hints import (
    detect_missing_fields,
    generate_clarification_questions,
    suggest_hint,
)


class TestDetectMissingFields:
    def test_empty_text_flags_nothing(self):
        """An empty textarea must not nag the user — missing stays empty."""
        out = detect_missing_fields("")
        assert out["missing"] == []
        assert out["has_action"] is False
        assert out["has_time"] is False

    def test_short_text_flags_nothing(self):
        """Before 6 chars the sentence is too incomplete to lecture about."""
        out = detect_missing_fields("Mỗi")
        assert out["missing"] == []

    def test_clear_sentence_has_everything(self):
        text = "Mỗi sáng 7h gửi tóm tắt tin VnExpress qua Telegram cho tôi"
        out = detect_missing_fields(text)
        assert out["has_time"] is True
        assert out["has_action"] is True
        assert out["has_destination"] is True
        assert out["missing"] == []

    def test_missing_time_only(self):
        """A sentence with action + destination but no cadence word."""
        out = detect_missing_fields("gửi báo cáo doanh thu qua Telegram")
        assert out["has_action"] is True
        assert out["has_destination"] is True
        assert out["has_time"] is False
        assert "time" in out["missing"]

    def test_missing_action_only(self):
        """Just a time phrase with no verb."""
        out = detect_missing_fields("mỗi sáng 7h")
        assert out["has_time"] is True
        assert out["has_action"] is False
        assert "action" in out["missing"]

    def test_destination_not_flagged_without_action(self):
        """We don't lecture about destination when the sentence lacks a verb —
        would double up with the action warning."""
        out = detect_missing_fields("mỗi sáng 7h buổi họp quan trọng của tôi")
        assert out["has_action"] is False
        # Destination should NOT be in missing when action is itself missing.
        assert "destination" not in out["missing"]
        assert "action" in out["missing"]

    def test_english_fallback(self):
        out = detect_missing_fields("every morning send a summary via telegram")
        assert out["has_time"] is True
        assert out["has_action"] is True
        assert out["has_destination"] is True
        assert out["missing"] == []


class TestSuggestHint:
    def test_none_when_empty(self):
        assert suggest_hint("") is None

    def test_none_when_specific(self):
        assert suggest_hint("Mỗi sáng 7h gửi báo cáo doanh thu qua Telegram") is None

    def test_action_priority_over_time(self):
        """When BOTH action and time are missing, the action hint wins — a
        sentence with a verb but no cadence is easier to salvage than one
        with neither."""
        tip = suggest_hint("buổi họp quan trọng ngày mai của bạn tôi")
        assert tip is not None
        assert "hành động" in tip.lower()

    def test_time_hint_when_only_time_missing(self):
        tip = suggest_hint("gửi báo cáo doanh thu qua Telegram")
        assert tip is not None
        assert "thời gian" in tip.lower() or "mỗi" in tip.lower()


class TestClarificationQuestions:
    def test_empty_when_specific(self):
        text = "Mỗi sáng 7h gửi tóm tắt tin VnExpress qua Telegram cho tôi"
        assert generate_clarification_questions(text) == []

    def test_caps_at_two_questions(self):
        """Even when everything is missing we must not overwhelm — two Q max."""
        # A nonsense sentence > 6 chars, no time/action/destination.
        qs = generate_clarification_questions("abcdefghijk")
        assert len(qs) <= 2

    def test_asks_for_time_when_missing(self):
        qs = generate_clarification_questions("gửi báo cáo cho tôi")
        fields = {q["field"] for q in qs}
        assert "time" in fields
        # Each question must carry its own chips to click.
        for q in qs:
            assert "chips" in q
            assert len(q["chips"]) >= 2

    def test_chips_are_natural_language(self):
        """Chips are appended verbatim to the user's text, so they must read
        like fragments the user would actually type."""
        qs = generate_clarification_questions("ghi vào file log")
        for q in qs:
            for chip in q["chips"]:
                assert isinstance(chip, str) and chip
                # No internal-looking placeholders like {{...}} or {0}.
                assert "{{" not in chip and "}}" not in chip
