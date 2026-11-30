"""Quotas (RP-37): usage.analyses, the per-user daily count of analysis runs.

Backs `ANALYSES_PER_DAY`, counted by `POST /api/reports/{id}/analysis` before it enqueues the
job. Two-way: downgrade drops the constraint and the column. `usage` is small, and ADD COLUMN
with a constant default doesn't rewrite the table.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-30 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "usage", sa.Column("analyses", sa.Integer(), server_default=sa.text("0"), nullable=False)
    )
    op.create_check_constraint(op.f("ck_usage_analyses_non_negative"), "usage", "analyses >= 0")


def downgrade() -> None:
    op.drop_constraint(op.f("ck_usage_analyses_non_negative"), "usage", type_="check")
    op.drop_column("usage", "analyses")
