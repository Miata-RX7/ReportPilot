"""周期能力：任务级统计时区（period_timezone）

Revision ID: 0031
Revises: 0030

- report_tasks.period_timezone / reports.period_timezone（可空）
- 空值 = 沿用站点默认 report_timezone，存量数据行为不变
- day 粒度只涉及字符串编码（YYYY-MM-DD），period_granularity 是 varchar 无需改列
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0031"
down_revision: str = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "report_tasks",
        sa.Column("period_timezone", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "reports",
        sa.Column("period_timezone", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("reports", "period_timezone")
    op.drop_column("report_tasks", "period_timezone")
