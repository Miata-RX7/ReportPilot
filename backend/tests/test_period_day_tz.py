"""周期工具新增能力：日粒度 + 可选时区（2026-12-24）。

默认（不传 tz）行为必须与升级前逐位一致：月用 UTC 边界、周用站点时区。
传入 tz 时（报告任务 period_timezone）三种粒度都按该时区切分。
"""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app.services import period_utils as pu

SP = ZoneInfo("America/Sao_Paulo")


class TestDayGranularity:
    def test_parse_and_classify(self) -> None:
        assert pu.is_day("2026-12-13")
        assert not pu.is_day("2026-12")
        assert pu.granularity_of("2026-12-13") == "day"
        assert pu.parse_day("2026-12-13") == (2026, 12, 13)
        with pytest.raises(ValueError):
            pu.parse_day("2026-02-30")

    def test_day_range_default_site_tz(self) -> None:
        # 站点时区默认 Asia/Hong_Kong（UTC+8）
        start, end = pu.period_to_unix_range("2026-12-13")
        assert start == int(datetime(2026, 12, 13, tzinfo=ZoneInfo("Asia/Hong_Kong")).timestamp())
        assert end - start == 86400

    def test_day_range_with_tz(self) -> None:
        start, end = pu.period_to_unix_range("2026-12-13", "America/Sao_Paulo")
        assert start == int(datetime(2026, 12, 13, tzinfo=SP).timestamp())
        assert end == int(datetime(2026, 12, 14, tzinfo=SP).timestamp())
        assert end - start == 86400

    def test_shift_period_day(self) -> None:
        assert pu.shift_period("2026-12-01", -1) == "2026-11-30"
        assert pu.shift_period("2026-12-13", -7) == "2026-12-06"

    def test_baseline_day(self) -> None:
        start, end = pu.baseline_range("2026-12-13", 1, "America/Sao_Paulo")
        assert start == int(datetime(2026, 12, 12, tzinfo=SP).timestamp())
        assert end == int(datetime(2026, 12, 13, tzinfo=SP).timestamp())

    def test_minutes_and_kind(self) -> None:
        assert pu.period_minutes("2026-12-13", "America/Sao_Paulo") == 1440
        assert pu.report_kind("2026-12-13") == "日报"
        assert pu.report_kind("2026-W41") == "周报"
        assert pu.report_kind("2026-12") == "月报"

    def test_period_of_moment_day_respects_tz(self) -> None:
        moment = datetime(2026, 12, 24, 2, 0, tzinfo=timezone.utc)
        # UTC+8 已是 24 日；圣保罗还是 23 日 23:00
        assert pu.period_of_moment(moment, "day", 0, "Asia/Hong_Kong") == "2026-12-24"
        assert pu.period_of_moment(moment, "day", 0, "America/Sao_Paulo") == "2026-12-23"
        assert pu.period_of_moment(moment, "day", -1, "America/Sao_Paulo") == "2026-12-22"


class TestTimezoneAwareMonthBounds:
    def test_default_month_keeps_legacy_utc(self) -> None:
        start, end = pu.period_to_unix_range("2026-12")
        assert start == int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())
        assert end == int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp())

    def test_month_with_tz_uses_local_midnight(self) -> None:
        start, end = pu.period_to_unix_range("2026-12", "America/Sao_Paulo")
        assert start == int(datetime(2026, 12, 1, tzinfo=SP).timestamp())
        assert end == int(datetime(2027, 1, 1, tzinfo=SP).timestamp())

    def test_week_with_tz(self) -> None:
        # 2026-W41 周一 = 2026-10-05
        start, end = pu.period_to_unix_range("2026-W41", "America/Sao_Paulo")
        assert start == int(datetime(2026, 10, 5, tzinfo=SP).timestamp())
        assert end == int(datetime(2026, 10, 12, tzinfo=SP).timestamp())

    def test_baseline_month_with_tz(self) -> None:
        start, end = pu.baseline_range("2026-12", 1, "America/Sao_Paulo")
        assert start == int(datetime(2026, 11, 1, tzinfo=SP).timestamp())
        assert end == int(datetime(2026, 12, 1, tzinfo=SP).timestamp())

    def test_period_minutes_with_tz_month(self) -> None:
        assert pu.period_minutes("2026-02", "America/Sao_Paulo") == 28 * 24 * 60

    def test_normalize_timezone(self) -> None:
        assert pu.normalize_timezone(None) is None
        assert pu.normalize_timezone("   ") is None
        assert pu.normalize_timezone(" America/Sao_Paulo ") == "America/Sao_Paulo"
        with pytest.raises(ValueError):
            pu.normalize_timezone("Not/AZone")


class TestPeriodPattern:
    def test_accepts_three_granularities(self) -> None:
        import re

        for p in ("2026-12-13", "2026-12", "2026-W41"):
            assert re.match(pu.PERIOD_PATTERN, p), p
        for p in ("2026", "2026-12-1", "20261213", ""):
            assert not re.match(pu.PERIOD_PATTERN, p), p
