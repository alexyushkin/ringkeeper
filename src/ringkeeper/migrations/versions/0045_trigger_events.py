"""Event triggers: `trigger_events` (what happened in a client's connected account, written
once, and what each routine did with it), `trigger_cursors` (where each watch's last look
left off) and `routines.max_runs_per_hour`. Runs on both databases.

Revision ID: 0045
Revises: 0044
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from ringkeeper.storage.sqlite_baseline import NEW_UUID, restore_triggers
from ringkeeper.storage.types import Doc, UTCDateTime

revision: str = "0045"
down_revision: str | None = "0044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    postgres = op.get_bind().dialect.name == "postgresql"
    new_id = sa.text("gen_random_uuid()") if postgres else NEW_UUID
    false = sa.text("false") if postgres else sa.text("0")

    def now(name: str) -> sa.Column[object]:
        return sa.Column(name, UTCDateTime(), server_default=sa.func.now(), nullable=False)

    op.create_table(
        "trigger_events",
        sa.Column("id", sa.Uuid(), server_default=new_id, nullable=False),
        sa.Column("client", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("connection", sa.Text(), server_default="", nullable=False),
        sa.Column("scope", sa.Text(), server_default="", nullable=False),
        sa.Column("routine_id", sa.Uuid(), nullable=True),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("external_id", sa.Text(), nullable=False),
        sa.Column("dedupe_key", sa.Text(), nullable=False),
        sa.Column("occurred_at", UTCDateTime(), nullable=False),
        sa.Column("payload", Doc, server_default="{}", nullable=False),
        sa.Column("from_self", sa.Boolean(), server_default=false, nullable=False),
        sa.Column("status", sa.Text(), server_default="new", nullable=False),
        sa.Column("outcomes", Doc, server_default="[]", nullable=False),
        sa.Column("matched_at", UTCDateTime(), nullable=True),
        now("created_at"),
        sa.PrimaryKeyConstraint("id", name="pk_trigger_events"),
        sa.ForeignKeyConstraint(
            ["routine_id"], ["routines.id"], ondelete="CASCADE", name="fk_trigger_events_routine"
        ),
        sa.UniqueConstraint("client", "source", "dedupe_key", name="uq_trigger_events_dedupe"),
    )
    op.create_index("ix_trigger_events_status", "trigger_events", ["status", "created_at"])
    op.create_index("ix_trigger_events_client", "trigger_events", ["client", "created_at"])
    op.create_table(
        "trigger_cursors",
        sa.Column("id", sa.Uuid(), server_default=new_id, nullable=False),
        sa.Column("client", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("connection", sa.Text(), server_default="", nullable=False),
        sa.Column("scope", sa.Text(), server_default="", nullable=False),
        sa.Column("cursor", Doc, server_default="{}", nullable=False),
        sa.Column("polled_at", UTCDateTime(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("error_since", UTCDateTime(), nullable=True),
        now("created_at"),
        now("updated_at"),
        sa.PrimaryKeyConstraint("id", name="pk_trigger_cursors"),
        sa.UniqueConstraint(
            "client", "source", "connection", "scope", name="uq_trigger_cursors_watch"
        ),
    )
    op.add_column("routines", sa.Column("max_runs_per_hour", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("routines") as batch:
        batch.drop_column("max_runs_per_hour")
    restore_triggers("routines")
    op.drop_table("trigger_cursors")
    op.drop_index("ix_trigger_events_client", table_name="trigger_events")
    op.drop_index("ix_trigger_events_status", table_name="trigger_events")
    op.drop_table("trigger_events")
