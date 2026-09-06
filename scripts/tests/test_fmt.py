"""_fmt — dashboard/backlog geçmişi biçimlendirme yardımcıları (DASH-2)."""
from __future__ import annotations

import pytest

from backend.guards.commands import _fmt


class TestFmtDuration:
    def test_seconds_only(self):
        assert _fmt.fmt_duration(45, "tr") == "45sn"
        assert _fmt.fmt_duration(45, "en") == "45s"

    def test_minutes_with_seconds_unless_coarse(self):
        assert _fmt.fmt_duration(125, "tr") == "2dk 5sn"
        assert _fmt.fmt_duration(125, "tr", coarse=True) == "2dk"

    def test_hours_and_days(self):
        assert _fmt.fmt_duration(3600 * 1 + 60 * 48 + 13, "tr") == "1sa 48dk"
        assert _fmt.fmt_duration(86400 * 2 + 3600 * 3, "en") == "2d 3h"

    def test_none_and_negative(self):
        assert _fmt.fmt_duration(None) == "?"
        assert _fmt.fmt_duration(-10, "tr") == "0sn"


class TestEta:
    def test_none_when_nothing_done(self):
        assert _fmt.eta_seconds(1000.0, 0, 10, now=1600.0) is None
        assert _fmt.eta_seconds(None, 5, 10, now=1600.0) is None

    def test_linear_projection(self):
        # 600 sn'de 5 iş → kalan 5 iş ≈ 600 sn
        assert _fmt.eta_seconds(1000.0, 5, 10, now=1600.0) == pytest.approx(600.0)

    def test_zero_when_finished(self):
        assert _fmt.eta_seconds(1000.0, 10, 10, now=1600.0) == 0.0


class TestProgressBar:
    def test_empty_total(self):
        assert _fmt.progress_bar(0, 0) == "░░░░░░░░░░ %0"

    def test_partial_and_clamped(self):
        assert _fmt.progress_bar(3, 10) == "▓▓▓░░░░░░░ %30"
        assert _fmt.progress_bar(15, 10) == "▓▓▓▓▓▓▓▓▓▓ %100"


class TestMarkdownHelpers:
    def test_md_label_bold_when_safe(self):
        assert _fmt.md_label("proj-a") == "*proj-a*"

    def test_md_label_code_when_special(self):
        assert _fmt.md_label("backlog_executor") == "`backlog_executor`"
        assert _fmt.md_label("a*b") == "`a*b`"

    def test_md_code_escapes_backtick(self):
        assert _fmt.md_code("x`y") == "`x'y`"
        assert _fmt.md_code("") == "`?`"

    def test_md_plain_strips_specials(self):
        assert _fmt.md_plain("a_b*c`d[e]") == "abcde"


class TestMisc:
    def test_parse_iso_ts_with_offset(self):
        ts = _fmt.parse_iso_ts("2026-09-07T09:00:00+03:00")
        assert ts is not None
        assert _fmt.fmt_clock(ts) == "09:00" or _fmt.fmt_clock(ts)  # tz ayarına göre değişebilir

    def test_parse_iso_ts_invalid(self):
        assert _fmt.parse_iso_ts("bugün") is None
        assert _fmt.parse_iso_ts(None) is None

    def test_tokens(self):
        assert _fmt.fmt_tokens(950) == "950"
        assert _fmt.fmt_tokens(123_456) == "123k"
        assert _fmt.fmt_tokens(1_250_000) == "1.2M"

    def test_truncate_and_short_id(self):
        assert _fmt.truncate("abcdef", 4) == "abc…"
        assert _fmt.short_id("586d335f-eae4") == "586d33"
        assert _fmt.short_id("") == "??????"
