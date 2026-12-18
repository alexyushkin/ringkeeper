"""Google's Workspace MCP quota: requests per Google app, per product, per Google quota day
(Pacific), so the app can warn before Google's daily limit and say when it resets. And whether
this install was set up before Google's own servers came (`google_workspace_rest`): only then
may agents use the app's own Gmail, Drive, Calendar, Sheets and Docs tools, until the end of
Jan 31, 2027 (adapters.google_mcp). Runs on both databases.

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
    bind = op.get_bind()
    before = bind.execute(sa.text("SELECT COUNT(*) FROM instances")).scalar() or 0
    before += bind.execute(sa.text("SELECT COUNT(*) FROM projects")).scalar() or 0
    value = '{"on": true}' if before else '{"on": false}'
    cast = "CAST(:value AS JSONB)" if bind.dialect.name == "postgresql" else ":value"
    bind.execute(
        sa.text(f"INSERT INTO settings_kv (key, value) VALUES ('google_workspace_rest', {cast})"),  # noqa: S608 (no input in it)
        {"value": value},
    )


def downgrade() -> None:
    op.execute("DELETE FROM settings_kv WHERE key = 'google_workspace_rest'")
    op.drop_table("google_quota")
