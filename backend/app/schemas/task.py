"""报告任务 API schema。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.schemas.metric import OwnershipView

from app.services.period_utils import MAX_PERIOD_OFFSET, normalize_timezone


def _clean_timezone(value: object) -> object:
    """校验 IANA 时区名；NULL/空白 -> None（沿用站点默认）。"""
    try:
        return normalize_timezone(value)
    except ValueError as exc:
        raise ValueError(str(exc)) from None


class ReportTaskBase(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    template_id: int
    # 5 段式 cron：分 时 日 月 周，如 "0 9 1 * *" = 每月 1 号 09:00
    cron_expr: str = Field(min_length=1, max_length=64)
    # 统计周期：粒度 day/week/month + 相对触发时刻的偏移（0=本期，-1=上一周期）
    period_granularity: Literal["month", "week", "day"] = "month"
    period_offset: int = Field(default=0, ge=-MAX_PERIOD_OFFSET, le=0)
    # 周期切分时区（IANA 名）；None/空 = 沿用站点默认 report_timezone
    period_timezone: str | None = Field(default=None, max_length=64)
    confirmer_email: EmailStr
    recipient_emails: list[EmailStr] = Field(min_length=1)
    is_active: bool = True

    @field_validator("recipient_emails", mode="before")
    @classmethod
    def _clean(cls, v: object) -> object:
        """去空串 + 去重保序（前端 tag 输入可能带重复）。"""
        if not isinstance(v, (list, tuple)):
            return v
        out: list[str] = []
        for x in v:
            s = str(x).strip()
            if s and s not in out:
                out.append(s)
        return out

    _check_tz = field_validator("period_timezone", mode="before")(_clean_timezone)


class ReportTaskCreate(ReportTaskBase):
    pass


class ReportTaskUpdate(BaseModel):
    """全量可选（按需局部更新）。cron 校验失败时任务与调度都保持原样。"""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=128)
    template_id: int | None = None
    cron_expr: str | None = Field(default=None, min_length=1, max_length=64)
    period_granularity: Literal["month", "week", "day"] | None = None
    period_offset: int | None = Field(default=None, ge=-MAX_PERIOD_OFFSET, le=0)
    period_timezone: str | None = Field(default=None, max_length=64)
    confirmer_email: EmailStr | None = None
    recipient_emails: list[EmailStr] | None = None
    is_active: bool | None = None

    @field_validator("recipient_emails", mode="before")
    @classmethod
    def _clean(cls, v: object) -> object:
        if v is None or not isinstance(v, (list, tuple)):
            return v
        out: list[str] = []
        for x in v:
            s = str(x).strip()
            if s and s not in out:
                out.append(s)
        return out

    _check_tz = field_validator("period_timezone", mode="before")(_clean_timezone)


class ReportTaskRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    #: 创建人 id
    created_by: int | None = None
    #: 创建人名字 —— **只有 admin 才会被填充**
    created_by_name: str | None = None
    #: 归属视图（角色组共享，2026-11-23）。
    #: **必须声明** —— Pydantic v2 默认 extra='ignore'，没声明会被**静默丢弃**，
    #: 表现为「接口层传了 ownership，前端却拿不到」。
    ownership: OwnershipView | None = None
    name: str
    template_id: int
    template_name: str | None = None
    cron_expr: str
    period_granularity: str = "month"
    period_offset: int = 0
    period_timezone: str | None = None
    is_active: bool
    confirmer_email: str
    # 收件人邮箱列表：编辑任务回填用。只给 count 时前端拿不到已有值，改一次
    # 就会把原有收件人全部丢掉。邮箱不是密钥，与 confirmer_email 同等对待。
    recipient_emails: list[str] = []
    recipient_count: int = 0
    created_by: int
    created_at: datetime
    updated_at: datetime
    last_run_at: datetime | None = None
    next_run_at: datetime | None = None
    last_skipped_at: datetime | None = None
    last_error: str | None = None
    # 该任务下"待确认"的积压数量（提醒用户去催确认）
    pending_confirmation: int = 0


class ReportTaskRunResult(BaseModel):
    """手动触发结果。"""

    report_id: int | None = None
    status: Literal["created", "skipped"]
    reason: str | None = None
    #: 本次实际使用的统计周期（YYYY-MM / YYYY-Www）。
    #: 手动触发时按任务的粒度/偏移派生，前端据此告诉用户生成了哪一期
    #: （2026-11-19）。
    period: str | None = None
