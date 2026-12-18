"""Google Workspace content kept 30 days at most, and none once its connection goes (Google's
rules for AI tools; services.workspace_retention):

- `workspace_reads`: which sessions were given Workspace content, from which connection;
- the audit log takes one change: an entry's content (arguments, result, a reason repeating
  them) removed once, with who, what and when kept (`redacted_at`). Anything else is still
  refused, on both databases.

Revision ID: 0050
Revises: 0049
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from ringkeeper.storage.sqlite_baseline import REDACTABLE_UPDATE, trigger_sql
from ringkeeper.storage.types import UTCDateTime

revision: str = "0050"
down_revision: str | None = "0049"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KEPT = (
    "id", "at", "project", "session_id", "token_id", "instance", "service", "tool", "outcome",
    "args_hash", "decision_id", "chosen_project",
)  # fmt: skip
SAME = " AND ".join(f"NEW.{c} IS NOT DISTINCT FROM OLD.{c}" for c in KEPT)

POSTGRES_GUARD = f"""
CREATE OR REPLACE FUNCTION audit_events_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.redacted_at IS NULL AND NEW.redacted_at IS NOT NULL
        AND NEW.args IS NULL AND NEW.result IS NULL
        AND (NEW.reason IS NULL OR NEW.reason IS NOT DISTINCT FROM OLD.reason)
        AND {SAME} THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'audit_events is append-only (% rejected)', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$
"""

POSTGRES_STRICT = """
CREATE OR REPLACE FUNCTION audit_events_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only (% rejected)', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$
"""


def upgrade() -> None:
    op.create_table(
        "workspace_reads",
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("connection", sa.Text(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("first_at", UTCDateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("last_at", UTCDateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("session_id", "connection", name="pk_workspace_reads"),
    )
    op.create_index("ix_workspace_reads_connection", "workspace_reads", ["connection"])
    op.create_index("ix_workspace_reads_last_at", "workspace_reads", ["last_at"])
    op.add_column("audit_events", sa.Column("redacted_at", UTCDateTime(), nullable=True))
    if op.get_bind().dialect.name == "postgresql":
        op.execute(POSTGRES_GUARD)
        return
    event, table, body, when = REDACTABLE_UPDATE
    op.execute("DROP TRIGGER IF EXISTS audit_events_no_update")
    op.execute(trigger_sql("audit_events_no_update", event, table, body, when))


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(POSTGRES_STRICT)
    else:
        op.execute("DROP TRIGGER IF EXISTS audit_events_no_update")
        op.execute(
            "CREATE TRIGGER audit_events_no_update BEFORE UPDATE ON audit_events BEGIN "
            "SELECT RAISE(ABORT, 'audit_events is append-only (UPDATE rejected)'); END"
        )
    op.drop_column("audit_events", "redacted_at")
    op.drop_index("ix_workspace_reads_last_at", table_name="workspace_reads")
    op.drop_index("ix_workspace_reads_connection", table_name="workspace_reads")
    op.drop_table("workspace_reads")
