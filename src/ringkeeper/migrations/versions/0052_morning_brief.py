"""The morning brief (services.brief):

- `brief_items`: lines an agent put in the brief (a meeting today, a reply it drafted, a promise
  someone made, something it couldn't read), each pinned to its project, with its link;
- `brief_marks`: lines the owner marked Done or snoozed.

Both are kept 30 days at most. Runs on both databases.

Revision ID: 0052
Revises: 0051
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from ringkeeper.storage.sqlite_baseline import NEW_UUID
from ringkeeper.storage.types import UTCDateTime

revision: str = "0052"
down_revision: str | None = "0051"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    postgres = op.get_bind().dialect.name == "postgresql"
    new_id = sa.text("gen_random_uuid()") if postgres else NEW_UUID
    false = sa.text("false") if postgres else sa.text("0")
    op.create_table(
        "brief_items",
        sa.Column("id", sa.Uuid(), server_default=new_id, nullable=False),
        sa.Column("client", sa.Text(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("session_id", sa.Text(), nullable=True),
        sa.Column("agent", sa.Text(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("why", sa.Text(), nullable=True),
        sa.Column("source_url", sa.Text(), nullable=True),
        sa.Column("connection", sa.Text(), nullable=True),
        sa.Column("due_at", UTCDateTime(), nullable=True),
        sa.Column("workspace", sa.Boolean(), server_default=false, nullable=False),
        sa.Column("created_at", UTCDateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_brief_items"),
        sa.ForeignKeyConstraint(
            ["project_id"], ["projects.id"], ondelete="CASCADE", name="fk_brief_items_project"
        ),
    )
    op.create_index("ix_brief_items_client", "brief_items", ["client", "created_at"])
    op.create_index("ix_brief_items_task", "brief_items", ["task_id"])
    op.create_table(
        "brief_marks",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("until", UTCDateTime(), nullable=True),
        sa.Column("created_at", UTCDateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("key", name="pk_brief_marks"),
    )


def downgrade() -> None:
    op.drop_table("brief_marks")
    op.drop_index("ix_brief_items_task", table_name="brief_items")
    op.drop_index("ix_brief_items_client", table_name="brief_items")
    op.drop_table("brief_items")
