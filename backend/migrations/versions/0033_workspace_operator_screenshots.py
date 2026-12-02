"""Persist human screenshots as non-probative workspace assets.

Revision ID: 0033_workspace_operator_screenshots
Revises: 0032_context_budget_commit_constraint
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy import text

revision: str = "0033_workspace_operator_screenshots"
down_revision: str | None = "0032_context_budget_commit_constraint"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_MEDIA_KIND_CHECK = "ck_media_assets_kind"
_MEDIA_METADATA_CHECK = "ck_media_assets_kind_metadata"


def upgrade() -> None:
    op.drop_constraint(_MEDIA_KIND_CHECK, "media_assets", type_="check")
    op.create_check_constraint(
        _MEDIA_KIND_CHECK,
        "media_assets",
        "kind IN ('diagram_svg', 'chart_svg', 'source_figure', 'operator_screenshot')",
    )
    op.drop_constraint(_MEDIA_METADATA_CHECK, "media_assets", type_="check")
    op.create_check_constraint(
        _MEDIA_METADATA_CHECK,
        "media_assets",
        "((kind IN ('diagram_svg', 'chart_svg') AND mime_type = 'image/svg+xml' "
        "AND compiler_name IS NOT NULL AND compiler_version IS NOT NULL "
        "AND provenance IS NULL AND locator IS NULL AND decision IS NULL) OR "
        "(kind = 'source_figure' AND provenance IS NOT NULL AND locator IS NOT NULL "
        "AND decision IS NOT NULL AND compiler_name IS NULL AND compiler_version IS NULL) OR "
        "(kind = 'operator_screenshot' AND mime_type IN ('image/png', 'image/jpeg', 'image/webp') "
        "AND provenance = 'screenshot fourni par l’opérateur' AND locator IS NOT NULL "
        "AND decision = 'non_probative' AND compiler_name IS NULL AND compiler_version IS NULL))",
    )
    op.create_table(
        "workspace_operator_screenshots",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.String(length=64), nullable=False),
        sa.Column("investigation_id", sa.Uuid(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("mime_type", sa.String(length=64), nullable=False),
        sa.Column("byte_size", sa.BigInteger(), nullable=False),
        sa.Column("author_id", sa.Text(), nullable=False),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("provenance", sa.String(length=64), nullable=False),
        sa.Column("probative", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            "char_length(sha256) = 64 AND sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_workspace_operator_screenshots_sha256",
        ),
        sa.CheckConstraint(
            "mime_type IN ('image/png', 'image/jpeg', 'image/webp')",
            name="ck_workspace_operator_screenshots_mime_type",
        ),
        sa.CheckConstraint(
            "path = 'images/' || sha256 || CASE mime_type "
            "WHEN 'image/png' THEN '.png' WHEN 'image/jpeg' THEN '.jpg' ELSE '.webp' END",
            name="ck_workspace_operator_screenshots_content_addressed_path",
        ),
        sa.CheckConstraint(
            "byte_size BETWEEN 1 AND 5242880",
            name="ck_workspace_operator_screenshots_byte_size",
        ),
        sa.CheckConstraint(
            "length(btrim(author_id)) > 0",
            name="ck_workspace_operator_screenshots_author",
        ),
        sa.CheckConstraint(
            "provenance = 'operator_supplied_screenshot'",
            name="ck_workspace_operator_screenshots_provenance",
        ),
        sa.CheckConstraint(
            "probative = false",
            name="ck_workspace_operator_screenshots_non_probative",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "investigation_id"],
            ["workspace_bindings.workspace_id", "workspace_bindings.investigation_id"],
            name="fk_workspace_operator_screenshots_binding",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["asset_id"],
            ["media_assets.asset_id"],
            name="fk_workspace_operator_screenshots_asset",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_workspace_operator_screenshots"),
        sa.UniqueConstraint(
            "workspace_id",
            "sha256",
            name="uq_workspace_operator_screenshots_workspace_sha256",
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "path",
            name="uq_workspace_operator_screenshots_workspace_path",
        ),
    )


def downgrade() -> None:
    bind = op.get_bind()
    screenshot_count = bind.scalar(text("SELECT count(*) FROM workspace_operator_screenshots"))
    screenshot_asset_count = bind.scalar(
        text("SELECT count(*) FROM media_assets WHERE kind = 'operator_screenshot'")
    )
    if int(screenshot_count or 0) or int(screenshot_asset_count or 0):
        raise RuntimeError("Refusing to remove persisted operator screenshots")

    op.drop_table("workspace_operator_screenshots")
    op.drop_constraint(_MEDIA_METADATA_CHECK, "media_assets", type_="check")
    op.create_check_constraint(
        _MEDIA_METADATA_CHECK,
        "media_assets",
        "((kind IN ('diagram_svg', 'chart_svg') AND mime_type = 'image/svg+xml' "
        "AND compiler_name IS NOT NULL AND compiler_version IS NOT NULL "
        "AND provenance IS NULL AND locator IS NULL AND decision IS NULL) OR "
        "(kind = 'source_figure' AND provenance IS NOT NULL AND locator IS NOT NULL "
        "AND decision IS NOT NULL AND compiler_name IS NULL AND compiler_version IS NULL))",
    )
    op.drop_constraint(_MEDIA_KIND_CHECK, "media_assets", type_="check")
    op.create_check_constraint(
        _MEDIA_KIND_CHECK,
        "media_assets",
        "kind IN ('diagram_svg', 'chart_svg', 'source_figure')",
    )
