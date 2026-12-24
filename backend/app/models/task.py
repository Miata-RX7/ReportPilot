"""报告任务（周期性生成 + 确认 + 推送）。

任务是"配置"：什么时候生成、给谁、谁确认。执行结果落在 Report（实例）。
DB 是唯一真相源，进程内 APScheduler 只是执行器。
"""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, JSONVariant, TimestampMixin


class OwnershipTransfer(TimestampMixin, Base):
    """离职交接审计（2026-11-11）。

    记录 admin 把谁的数据转给了谁、各转了多少条。交接是**不可逆**的
    （被转走的指标/任务/模板的归属人变了），所以必须留痕。
    """

    __tablename__ = "ownership_transfers"

    id: Mapped[int] = mapped_column(primary_key=True)
    # 说明：这三个 id **故意不建外键**（迁移 0027）。
    # 审计记录的价值在于「人已经走了，但交接过程有据可查」—— 如果建外键，
    # 删除离职人员时会被 ForeignKeyViolationError 挡住（而离职交接的典型
    # 流程恰恰是「交接完就删人」）。这里只作为普通整数留存。
    #: 操作人（admin）
    actor_id: Mapped[int | None] = mapped_column(nullable=True, index=True)
    #: 离职人
    from_user_id: Mapped[int] = mapped_column(nullable=False, index=True)
    #: 接手人
    to_user_id: Mapped[int] = mapped_column(nullable=False, index=True)
    #: 各类转交条数
    metrics_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tasks_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    templates_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    grants_deleted_count: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False
    )
    #: 明细 JSON（转了哪些 id）
    details_json: Mapped[dict[str, Any]] = mapped_column(JSONVariant, default=dict)


class ReportTask(TimestampMixin, Base):
    __tablename__ = "report_tasks"
    __table_args__ = (
        # 软删除友好的部分唯一索引：仅启用中的任务之间名字唯一
        Index(
            "uq_task_name_active",
            "name",
            unique=True,
            postgresql_where=text("is_active = true"),
            sqlite_where=text("is_active = 1"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    # 绑定模板（必须是启用中的模板；模板删除时任务会被拒绝）
    template_id: Mapped[int] = mapped_column(
        ForeignKey("word_templates.id"), nullable=False
    )
    # 5 段式 cron：分 时 日 月 周，如 "0 9 1 * *" = 每月 1 号 09:00
    # 求值时区用 settings.report_timezone（容器是 UTC，不设会导致时刻错位）
    cron_expr: Mapped[str] = mapped_column(String(64), nullable=False)
    # 统计周期粒度：month=月报（默认，与升级前一致）/ week=周报
    period_granularity: Mapped[str] = mapped_column(
        String(8), default="month", nullable=False
    )
    # 周期偏移：0=触发时刻所在周期（默认）/ -1=上一个周期
    # （周一触发取上周、月初触发取上月）；由 period_utils.shift_period 派生
    period_offset: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 任务级统计时区（IANA 名，如 America/Sao_Paulo）；NULL = 沿用站点默认
    # settings.report_timezone（保持升级前行为）。由 2026-12-24 迁移 0031 引入。
    period_timezone: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # 确认人：单个邮箱（必填）。既可以是通讯录里的用户，也可以是任意外部邮箱
    confirmer_email: Mapped[str] = mapped_column(String(255), nullable=False)
    # 最终收件人：至少 1 个
    recipient_emails: Mapped[list[Any]] = mapped_column(JSONVariant, default=list)

    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    # 迁移里已建该列，这里补上映射以便列表展示"最后修改时间"
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP"), nullable=False
    )

    # ---- 执行 bookkeeping（仅供列表展示与排查，不参与业务判定）----
    last_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 下次执行时间：调度器注册/重排后回写，避免前端自己算 cron
    next_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 最近一次"因停机/超出宽限期而跳过"的时刻（与 last_error 语义分开）
    last_skipped_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 最近一次失败的说明（如 cron 解析失败、模板被停用导致跳过）
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
