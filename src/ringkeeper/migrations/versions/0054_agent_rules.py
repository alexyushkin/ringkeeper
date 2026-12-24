"""Rules for one agent: `memory_notes.for_agent`, a rule the owner wrote after editing an
approval, read only by that agent of the project (services.memory.keep_rule). Runs on both
databases.

Revision ID: 0054
Revises: 0053
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0054"
down_revision: str | None = "0053"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("memory_notes", sa.Column("for_agent", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("memory_notes", "for_agent")
