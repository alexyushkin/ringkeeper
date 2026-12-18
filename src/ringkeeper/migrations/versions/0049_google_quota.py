"""Google's Workspace MCP quota: requests per Google app, per product, per Google quota day
(Pacific), so the app can warn before Google's daily limit and say when it resets. Runs on
both databases.

Revision ID: 0049
Revises: 0048
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0049"
down_revision: str | None = "0048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "google_quota",
        sa.Column("app", sa.Text(), nullable=False),
        sa.Column("product", sa.Text(), nullable=False),
        sa.Column("day", sa.Text(), nullable=False),
        sa.Column("used", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.PrimaryKeyConstraint("app", "product", "day", name="pk_google_quota"),
    )


def downgrade() -> None:
    op.drop_table("google_quota")
