"""Persist a bounded CLI termination snapshot on agent sessions.

Revision ID: 0031_agent_session_termination_summary
Revises: 0030_editorial_text_style_operation
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0031_agent_session_termination_summary"
down_revision: str | None = "0030_editorial_text_style_operation"
branch_labels = None
depends_on = None

_TABLE = "agent_sessions"
_COLUMN = "termination_summary"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(_TABLE):
        raise RuntimeError("agent_sessions is missing before the termination-summary migration")

    columns = {column["name"]: column for column in inspector.get_columns(_TABLE)}
    existing = columns.get(_COLUMN)
    if existing is None:
        op.add_column(_TABLE, sa.Column(_COLUMN, JSONB(none_as_null=True), nullable=True))
        return
    if not isinstance(existing["type"], JSONB) or existing["nullable"] is not True:
        raise RuntimeError(
            "agent_sessions.termination_summary exists with a non-canonical shape"
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(_TABLE):
        raise RuntimeError("agent_sessions is missing before the termination-summary downgrade")
    columns = {column["name"]: column for column in inspector.get_columns(_TABLE)}
    existing = columns.get(_COLUMN)
    if existing is None:
        raise RuntimeError("agent_sessions.termination_summary is missing before downgrade")
    if not isinstance(existing["type"], JSONB) or existing["nullable"] is not True:
        raise RuntimeError(
            "agent_sessions.termination_summary has a non-canonical shape before downgrade"
        )
    if bind.execute(
        sa.text("SELECT 1 FROM agent_sessions WHERE termination_summary IS NOT NULL LIMIT 1")
    ).first():
        raise RuntimeError("refusing to drop persisted agent-session termination summaries")
    op.drop_column(_TABLE, _COLUMN)
