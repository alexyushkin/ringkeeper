"""A call from a pass for every client can name its client or project, so different chats can
work on different clients at once (services.passes.for_call). Each client says whether AI apps
may do that without switching to it first (on, as before for everyone), and Activity notes a
call that named its project while another was chosen in the app. A client can also be set to
Look only: nothing is changed for it, whoever asks (services.calls). Runs on both databases.

Revision ID: 0046
Revises: 0045
Create Date: 2026-12-08
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from ringkeeper.storage.sqlite_baseline import restore_triggers

revision: str = "0046"
down_revision: str | None = "0045"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "clients",
        sa.Column("use_without_switching", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.add_column(
        "clients",
        sa.Column("look_only", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    # The project chosen in the app when the call named another ("" when none was chosen).
    op.add_column("audit_events", sa.Column("chosen_project", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("audit_events") as batch:
        batch.drop_column("chosen_project")
    restore_triggers("audit_events")
    with op.batch_alter_table("clients") as batch:
        batch.drop_column("use_without_switching")
        batch.drop_column("look_only")
