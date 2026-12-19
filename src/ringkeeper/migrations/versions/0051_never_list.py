"""Never run these: `instances.never`, a connection's tools that never run, whatever a link
allows or anyone approves (services.never_list). Empty for every existing connection. Runs on
both databases.

Revision ID: 0051
Revises: 0050
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from ringkeeper.storage.types import TextList

revision: str = "0051"
down_revision: str | None = "0050"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # An empty list: a Postgres array, or JSON on SQLite (see storage.types).
    empty = "{}" if op.get_bind().dialect.name == "postgresql" else "[]"
    op.add_column("instances", sa.Column("never", TextList, server_default=empty, nullable=False))


def downgrade() -> None:
    # A plain DROP COLUMN (SQLite has it): rebuilding the table would trip its foreign keys.
    op.drop_column("instances", "never")
