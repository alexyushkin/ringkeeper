"""Promises in the morning brief: `brief_items.due_guessed` (the agent guessed the date) and
`confirmed_at` (the owner said it's real; only then is it due). Runs on both databases.

Revision ID: 0053
Revises: 0052
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from ringkeeper.storage.types import UTCDateTime

revision: str = "0053"
down_revision: str | None = "0052"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    false = sa.text("false") if op.get_bind().dialect.name == "postgresql" else sa.text("0")
    op.add_column(
        "brief_items", sa.Column("due_guessed", sa.Boolean(), server_default=false, nullable=False)
    )
    op.add_column("brief_items", sa.Column("confirmed_at", UTCDateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("brief_items", "confirmed_at")
    op.drop_column("brief_items", "due_guessed")
