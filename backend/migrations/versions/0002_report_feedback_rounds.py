"""Quotas (RP-18): reports.feedback_rounds and an index on usage(day).

- `reports.feedback_rounds` (check >= 0) backs the per-report feedback cap.
- `ix_usage_day` lets the global LLM budget sum one day without scanning every user's rows.

Two-way: downgrade drops the index, the constraint and the column. Both tables are small at
this stage, so the brief locks taken by ADD COLUMN (with a constant default) and CREATE INDEX
are not a concern.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-30 15:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "reports",
        sa.Column("feedback_rounds", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_reports_feedback_rounds_non_negative"), "reports", "feedback_rounds >= 0"
    )
    op.create_index("ix_usage_day", "usage", ["day"])


def downgrade() -> None:
    op.drop_index("ix_usage_day", table_name="usage")
    op.drop_constraint(op.f("ck_reports_feedback_rounds_non_negative"), "reports", type_="check")
    op.drop_column("reports", "feedback_rounds")
