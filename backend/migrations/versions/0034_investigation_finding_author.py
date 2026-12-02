"""Persist human authorship on each finding version.

Revision ID: 0034_investigation_finding_author
Revises: 0033_workspace_operator_screenshots
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import text

revision: str = "0034_investigation_finding_author"
down_revision: str | None = "0033_workspace_operator_screenshots"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_AUTHOR_CONSTRAINT = "ck_finding_versions_human_author"
_AUTHOR_CHECK = (
    "author_actor_id IS NULL OR ("
    "char_length(btrim(author_actor_id)) > 0 AND "
    "author_actor_id = btrim(author_actor_id) AND "
    "lower(btrim(author_actor_id)) NOT LIKE 'system:%' AND "
    "lower(btrim(author_actor_id)) NOT LIKE 'agent:%' AND "
    "lower(btrim(author_actor_id)) NOT LIKE 'bridge:%')"
)


def upgrade() -> None:
    op.add_column(
        "investigation_finding_versions",
        sa.Column("author_actor_id", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        _AUTHOR_CONSTRAINT,
        "investigation_finding_versions",
        _AUTHOR_CHECK,
    )


def downgrade() -> None:
    bind = op.get_bind()
    # Block concurrent finding writes between the check and the drop so a
    # human-authored version cannot slip in and lose its attribution.
    bind.execute(text("LOCK TABLE investigation_finding_versions IN ACCESS EXCLUSIVE MODE"))
    authored_count = bind.scalar(
        text(
            "SELECT count(*) FROM investigation_finding_versions "
            "WHERE author_actor_id IS NOT NULL"
        )
    )
    if int(authored_count or 0):
        raise RuntimeError("Refusing to remove persisted investigation finding authors")
    op.drop_constraint(_AUTHOR_CONSTRAINT, "investigation_finding_versions", type_="check")
    op.drop_column("investigation_finding_versions", "author_actor_id")
