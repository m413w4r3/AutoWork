"""Allow unreserved context measurements to be committed as observations.

Revision ID: 0032_context_budget_commit_constraint
Revises: 0031_agent_session_termination_summary
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from alembic import op
from sqlalchemy import inspect, text

revision: str = "0032_context_budget_commit_constraint"
down_revision: str | None = "0031_agent_session_termination_summary"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "investigation_budget_reservation_amounts"
_CONSTRAINT = "ck_budget_reservation_amounts_values"
_OLD_EXPRESSION = (
    "(reserved_amount IS NULL OR reserved_amount >= 0) AND "
    "(committed_amount IS NULL OR committed_amount >= 0) AND "
    "(reserved_amount IS NOT NULL OR committed_amount IS NOT NULL) AND "
    "(dimension = 'tool_seconds' OR committed_amount IS NULL OR "
    "committed_amount <= coalesce(reserved_amount, 0))"
)
_NEW_EXPRESSION = (
    "(reserved_amount IS NULL OR reserved_amount >= 0) AND "
    "(committed_amount IS NULL OR committed_amount >= 0) AND "
    "(reserved_amount IS NOT NULL OR committed_amount IS NOT NULL) AND "
    "(dimension IN ('tool_seconds', 'context_tokens', 'context_bytes') OR "
    "committed_amount IS NULL OR committed_amount <= coalesce(reserved_amount, 0))"
)
_SQL_DIMENSION_VALUE = r"'[a-z_]+'(?:\s*::\s*(?:character varying|text))?"
_SQL_DIMENSION_VALUE_LIST = (
    rf"(?P<values>{_SQL_DIMENSION_VALUE}(?:\s*,\s*{_SQL_DIMENSION_VALUE})*)"
)
_DIMENSION_ARRAY_CHECK = re.compile(
    rf"(?:dimension|\(\s*dimension\s*\))"
    rf"(?:\s*::\s*(?:character varying|text))?\s*=\s*ANY\s*\(\s*"
    rf"\(?\s*ARRAY\s*\[\s*{_SQL_DIMENSION_VALUE_LIST}\s*\]\s*\)?"
    rf"\s*(?:::\s*text\s*\[\])?\s*\)",
    re.IGNORECASE,
)


def _tokens(value: str) -> tuple[str, ...]:
    normalized = _DIMENSION_ARRAY_CHECK.sub(
        lambda match: f"dimension IN ({match.group('values')})", value
    )
    normalized = re.sub(r"::(?:text|character varying|bigint|integer)\b", "", normalized)
    return tuple(
        token.casefold()
        for token in re.findall(
            r"->>|>=|<=|<>|!=|=|\(|\)|,|[a-z_][a-z0-9_]*|\d+|'[^']*'",
            normalized,
            flags=re.IGNORECASE,
        )
        if token not in {"(", ")"}
    )


def _current_expression(bind: Any) -> tuple[str, ...]:
    inspector = inspect(bind)
    if not inspector.has_table(_TABLE):
        raise RuntimeError("context budget migration preflight rejected missing amount table")
    columns = {column["name"] for column in inspector.get_columns(_TABLE)}
    if not {"dimension", "reserved_amount", "committed_amount"} <= columns:
        raise RuntimeError("context budget migration preflight rejected amount table columns")
    checks = {
        item["name"]: _tokens(item["sqltext"])
        for item in inspector.get_check_constraints(_TABLE)
    }
    if _CONSTRAINT not in checks:
        raise RuntimeError("context budget migration preflight rejected missing budget check")
    actual = checks[_CONSTRAINT]
    if actual not in {_tokens(_OLD_EXPRESSION), _tokens(_NEW_EXPRESSION)}:
        raise RuntimeError("context budget migration preflight rejected budget check drift")
    return actual


def _lock_table() -> None:
    op.execute(f"LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE")


def upgrade() -> None:
    _lock_table()
    bind = op.get_bind()
    current = _current_expression(bind)
    if current == _tokens(_NEW_EXPRESSION):
        return
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.create_check_constraint(_CONSTRAINT, _TABLE, _NEW_EXPRESSION)


def downgrade() -> None:
    _lock_table()
    bind = op.get_bind()
    current = _current_expression(bind)
    if current == _tokens(_OLD_EXPRESSION):
        return

    overruns = bind.execute(
        text(
            f"SELECT count(*) FROM {_TABLE} "
            "WHERE dimension IN ('context_tokens', 'context_bytes') "
            "AND committed_amount IS NOT NULL "
            "AND committed_amount > coalesce(reserved_amount, 0)"
        )
    ).scalar_one()
    if overruns:
        raise RuntimeError("cannot downgrade while context budget overruns exist")

    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.create_check_constraint(_CONSTRAINT, _TABLE, _OLD_EXPRESSION)
