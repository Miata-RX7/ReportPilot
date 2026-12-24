"""统计周期工具。

约定：全链路 UTC；period 字符串支持两种粒度：

- **月** ``"YYYY-MM"``（如 "2026-09"）
- **周** ``"YYYY-Www"``（ISO 周，如 "2026-W41"）

平移规则（禁止固定 30 天，避免 2 月/31 天月错位）：

- 月粒度：基线平移用**日历月**（dateutil.relativedelta）
- 周粒度：平移**整周**，边界按**站点时区**（``report_timezone``）周一 00:00 起算，
  因此 "2026-W41" 覆盖本地 10/05 00:00 ~ 10/12 00:00

向后兼容：月粒度行为与函数签名一字未变（被 17 个单测固化）；周粒度由同一组
函数按编码自动分派，调用方（calc_engine）拿到的仍是 ``tuple[int, int]`` 区间。
"""

import logging
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil.relativedelta import relativedelta

from app.config import get_settings

logger = logging.getLogger(__name__)

_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
_WEEK_RE = re.compile(r"^(\d{4})-W(\d{2})$")
_DAY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")

#: 周期字符串校验正则（日 + 月 + ISO 周）：API Query 与 pydantic Field 共用，
#: 避免同一个正则在多处散落，改一处漏一处。
PERIOD_PATTERN = r"^\d{4}-(?:\d{2}-\d{2}|W\d{2}|\d{2})$"

#: 任务周期偏移允许范围：-MAX_PERIOD_OFFSET ~ 0（0=本期，-1=上一个周期）
MAX_PERIOD_OFFSET = 24

_WEEK_DAYS = 7


def site_tz() -> ZoneInfo:
    """站点时区（周边界与触发时刻换算用）；配置非法时回退 UTC 并告警。"""
    name = get_settings().report_timezone or "UTC"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("report_timezone=%r 非法，回退 UTC", name)
        return ZoneInfo("UTC")


def is_week(period: str) -> bool:
    """是否周周期（"YYYY-Www"）。空串/非法格式返回 False。"""
    return bool(_WEEK_RE.match(period or ""))


def is_day(period: str) -> bool:
    """是否日周期（"YYYY-MM-DD"）。空串/非法格式返回 False。"""
    return bool(_DAY_RE.match(period or ""))


def granularity_of(period: str) -> str:
    """周期粒度："day" | "week" | "month"；非法格式抛 ValueError。"""
    if _DAY_RE.match(period or ""):
        return "day"
    if _WEEK_RE.match(period or ""):
        return "week"
    if _MONTH_RE.match(period or ""):
        return "month"
    raise ValueError(
        f"非法 period: {period!r}，格式应为 YYYY-MM-DD、YYYY-MM 或 YYYY-Www"
    )


def normalize_timezone(name: object) -> str | None:
    """校验并归一 IANA 时区名：空白 -> None；非法时区抛 ValueError。

    报告任务的 ``period_timezone`` = None 表示沿用站点默认（``report_timezone``），
    保持升级前行为逐位不变。
    """
    if name is None:
        return None
    text = str(name).strip()
    if not text:
        return None
    try:
        ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"未知时区: {text!r}（应为 IANA 名称，如 Asia/Hong_Kong）") from None
    return text


def _resolve_tz(tz: str | ZoneInfo | None) -> ZoneInfo | None:
    """把可选时区参数解析成 ZoneInfo；None 返回 None（调用方走默认口径）。"""
    if tz is None:
        return None
    if isinstance(tz, ZoneInfo):
        return tz
    try:
        return ZoneInfo(str(tz))
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"未知时区: {tz!r}") from None


def parse_period(period: str) -> tuple[int, int]:
    """"2026-09" -> (2026, 9)。非法格式抛 ValueError。

    月粒度专用（返回值语义已被单测固化：调用方拿 (year, month) 直接构造
    ``datetime(year, month, 1)``），周粒度请用 ``parse_week``。
    """
    m = _MONTH_RE.match(period)
    if not m:
        raise ValueError(f"非法 period: {period!r}，格式应为 YYYY-MM")
    year, month = int(m.group(1)), int(m.group(2))
    if not 1 <= month <= 12:
        raise ValueError(f"非法 period: {period!r}，月份必须在 01-12")
    return year, month


def parse_week(period: str) -> tuple[int, int]:
    """"2026-W41" -> (ISO 年, ISO 周号)。非法格式抛 ValueError。"""
    m = _WEEK_RE.match(period)
    if not m:
        raise ValueError(f"非法 period: {period!r}，格式应为 YYYY-Www")
    year, week = int(m.group(1)), int(m.group(2))
    if not 1 <= week <= 53:
        raise ValueError(f"非法 period: {period!r}，周号必须在 01-53")
    return year, week


def parse_day(period: str) -> tuple[int, int, int]:
    """"2026-12-13" -> (2026, 12, 13)。非法格式抛 ValueError。"""
    m = _DAY_RE.match(period)
    if not m:
        raise ValueError(f"非法 period: {period!r}，格式应为 YYYY-MM-DD")
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        datetime(year, month, day)
    except ValueError:
        raise ValueError(f"非法日期: {period!r}") from None
    return year, month, day


def _month_unix_range(period: str) -> tuple[int, int]:
    year, month = parse_period(period)
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    end = start + relativedelta(months=1)
    return int(start.timestamp()), int(end.timestamp())


def _month_local_range(period: str, tz: ZoneInfo) -> tuple[int, int]:
    """月周期在指定时区的 [月初 00:00, 次月初 00:00)。"""
    year, month = parse_period(period)
    start = datetime(year, month, 1, tzinfo=tz)
    end = start + relativedelta(months=1)
    return int(start.timestamp()), int(end.timestamp())


def _day_local_range(period: str, tz: ZoneInfo) -> tuple[int, int]:
    year, month, day = parse_day(period)
    start = datetime(year, month, day, tzinfo=tz)
    end = start + timedelta(days=1)
    return int(start.timestamp()), int(end.timestamp())


def _week_start(period: str, tz: ZoneInfo | None = None) -> datetime:
    """周周期在指定时区（默认站点时区）下的周一 00:00。"""
    year, week = parse_week(period)
    return datetime.fromisocalendar(year, week, 1).replace(tzinfo=tz or site_tz())


def period_minutes(period: str, tz: str | ZoneInfo | None = None) -> float:
    """周期的总分钟数（内置变量 ``minutes`` 的值）。

    例：月报 ``2026-10`` -> 44640（31 天）；周报 ``2026-W41`` -> 10080（7 天）；
    日报 ``2026-12-13`` -> 1440。

    注意：月粒度按**日历月实际天数**算（2 月 28/29 天），不是固定 30 天 ——
    中断时长这类指标按固定天数算会错。传入 ``tz`` 时按该时区切边界。
    """
    start, end = period_to_unix_range(period, tz)
    return (end - start) / 60.0


def period_to_unix_range(
    period: str, tz: str | ZoneInfo | None = None
) -> tuple[int, int]:
    """本期区间 [起, 止)，Unix 秒。

    - 日："2026-12-13" -> 当日 00:00 至次日 00:00（按 ``tz``，缺省站点时区）
    - 月：``tz`` 缺省时沿用历史口径 [当月首日 00:00 UTC, 次月首日 00:00 UTC)；
      传入 ``tz`` 时为该时区的自然月 [月初 00:00, 次月初 00:00)
    - 周："2026-W41" -> [周一 00:00, 下周一 00:00)（``tz`` 缺省站点时区，恒 7 天）
    """
    zone = _resolve_tz(tz)
    if is_day(period):
        return _day_local_range(period, zone or site_tz())
    if is_week(period):
        start = _week_start(period, zone)
        end = start + timedelta(days=_WEEK_DAYS)
        return int(start.timestamp()), int(end.timestamp())
    if zone is not None:
        return _month_local_range(period, zone)
    return _month_unix_range(period)


def shift_period(period: str, steps: int) -> str:
    """周期平移（展示与基线定位用）。

    - 日：shift_period("2026-12-13", -1) -> "2026-12-12"
    - 月：shift_period("2026-01", -1) -> "2025-12"
    - 周：shift_period("2026-W01", -1) -> "2025-W53"（ISO 年随周号回退）

    ``steps`` 对三种粒度都表示"平移几个周期"：日=天数，月=月数，周=周数。
    """
    if is_day(period):
        year, month, day = parse_day(period)
        shifted = datetime(year, month, day) + relativedelta(days=steps)
        return shifted.strftime("%Y-%m-%d")
    if is_week(period):
        year, week = parse_week(period)
        shifted = datetime.fromisocalendar(year, week, 1) + relativedelta(weeks=steps)
        iso = shifted.isocalendar()
        return f"{iso[0]:04d}-W{iso[1]:02d}"
    year, month = parse_period(period)
    shifted = datetime(year, month, 1, tzinfo=timezone.utc) + relativedelta(
        months=steps
    )
    return shifted.strftime("%Y-%m")


def baseline_range(
    period: str, lookback: int, tz: str | ZoneInfo | None = None
) -> tuple[int, int]:
    """基线区间 = 本期区间两端同步向前平移 lookback 个周期。

    两端同减（而非按天数折算），保证基线始终是完整日历日/周/月，
    与本期同结构、同聚合口径。传入 ``tz`` 时按该时区切边界（日粒度缺省站点时区）。
    """
    if lookback < 1:
        raise ValueError("lookback 必须 >= 1")
    zone = _resolve_tz(tz)
    if is_day(period):
        year, month, day = parse_day(period)
        base_tz = zone or site_tz()
        start = datetime(year, month, day, tzinfo=base_tz) - relativedelta(days=lookback)
        end = start + relativedelta(days=1)
        return int(start.timestamp()), int(end.timestamp())
    if is_week(period):
        start = _week_start(period, zone) - timedelta(days=_WEEK_DAYS * lookback)
        end = start + timedelta(days=_WEEK_DAYS)
        return int(start.timestamp()), int(end.timestamp())
    year, month = parse_period(period)
    delta = relativedelta(months=lookback)
    if zone is not None:
        b_start = datetime(year, month, 1, tzinfo=zone) - delta
        b_end = b_start + relativedelta(months=1)
        return int(b_start.timestamp()), int(b_end.timestamp())
    b_start = datetime(year, month, 1, tzinfo=timezone.utc) - delta
    b_end = b_start + relativedelta(months=1)
    return int(b_start.timestamp()), int(b_end.timestamp())


def period_label(period: str) -> str:
    """人读标签：月 -> "2026-09"；周 -> "2026年第41周（10/05–10/11）"；日 -> "2026-12-13"。"""
    if is_day(period):
        return period
    if not is_week(period):
        return period
    year, week = parse_week(period)
    start = _week_start(period)
    end = start + timedelta(days=_WEEK_DAYS - 1)
    return (
        f"{year}年第{week}周"
        f"（{start.strftime('%m/%d')}–{end.strftime('%m/%d')}）"
    )


def report_kind(period: str) -> str:
    """报告种类文案："日报" / "月报" / "周报"（邮件主题、正文共用）。"""
    if is_day(period):
        return "日报"
    return "周报" if is_week(period) else "月报"


def period_of_moment(
    moment: datetime,
    granularity: str = "month",
    offset: int = 0,
    tz: str | ZoneInfo | None = None,
) -> str:
    """触发时刻 -> 统计周期编码（按指定时区，缺省站点时区）。

    - granularity="day" -> "2026-12-13"；"month" -> "2026-10"；"week" -> "2026-W41"
    - offset<0：取上一/上 N 个周期（如周一触发取上周 = -1）；0 = 触发时刻所在周期
    """
    zone = _resolve_tz(tz) or site_tz()
    local = moment.astimezone(zone)
    if granularity == "day":
        base = local.strftime("%Y-%m-%d")
    elif granularity == "week":
        iso = local.isocalendar()
        base = f"{iso[0]:04d}-W{iso[1]:02d}"
    else:
        base = local.strftime("%Y-%m")
    return shift_period(base, offset) if offset else base