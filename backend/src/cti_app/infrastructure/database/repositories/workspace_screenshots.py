"""Persistence for non-probative operator screenshots stored in workspaces."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from cti_app.domain.operator_screenshot import (
    OperatorScreenshotProvenance,
    WorkspaceScreenshot,
)
from cti_app.infrastructure.database.models.workspace import WorkspaceScreenshotRow


def _from_row(row: WorkspaceScreenshotRow) -> WorkspaceScreenshot:
    return WorkspaceScreenshot(
        id=row.id,
        investigation_id=row.investigation_id,
        workspace_id=row.workspace_id,
        path=row.path,
        asset_id=row.asset_id,
        sha256=row.sha256,
        mime_type=row.mime_type,
        byte_size=row.byte_size,
        author_id=row.author_id,
        uploaded_at=row.uploaded_at,
        provenance=OperatorScreenshotProvenance(row.provenance),
        probative=row.probative,
    )


class SqlAlchemyWorkspaceScreenshotRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_for_investigation(
        self, investigation_id: UUID, screenshot_id: UUID
    ) -> WorkspaceScreenshot | None:
        row = await self._session.scalar(
            select(WorkspaceScreenshotRow).where(
                WorkspaceScreenshotRow.investigation_id == investigation_id,
                WorkspaceScreenshotRow.id == screenshot_id,
            )
        )
        return _from_row(row) if row is not None else None

    async def get_by_sha256(
        self, workspace_id: str, sha256: str
    ) -> WorkspaceScreenshot | None:
        row = await self._session.scalar(
            select(WorkspaceScreenshotRow).where(
                WorkspaceScreenshotRow.workspace_id == workspace_id,
                WorkspaceScreenshotRow.sha256 == sha256,
            )
        )
        return _from_row(row) if row is not None else None

    async def list_for_investigation(
        self, investigation_id: UUID
    ) -> tuple[WorkspaceScreenshot, ...]:
        rows = await self._session.scalars(
            select(WorkspaceScreenshotRow)
            .where(WorkspaceScreenshotRow.investigation_id == investigation_id)
            .order_by(WorkspaceScreenshotRow.uploaded_at, WorkspaceScreenshotRow.id)
        )
        return tuple(_from_row(row) for row in rows)

    async def add_if_absent(
        self, screenshot: WorkspaceScreenshot
    ) -> tuple[WorkspaceScreenshot, bool]:
        result = await self._session.execute(
            insert(WorkspaceScreenshotRow)
            .values(
                id=screenshot.id,
                workspace_id=screenshot.workspace_id,
                investigation_id=screenshot.investigation_id,
                path=screenshot.path,
                asset_id=screenshot.asset_id,
                sha256=screenshot.sha256,
                mime_type=screenshot.mime_type,
                byte_size=screenshot.byte_size,
                author_id=screenshot.author_id,
                uploaded_at=screenshot.uploaded_at,
                provenance=screenshot.provenance.value,
                probative=screenshot.probative,
            )
            .on_conflict_do_nothing(
                constraint="uq_workspace_operator_screenshots_workspace_sha256"
            )
        )
        created = int(getattr(result, "rowcount", 0) or 0) == 1
        stored = await self.get_by_sha256(screenshot.workspace_id, screenshot.sha256)
        if stored is None:
            raise RuntimeError("Screenshot insert did not produce a canonical row")
        if (
            stored.id != screenshot.id
            or stored.investigation_id != screenshot.investigation_id
            or stored.path != screenshot.path
            or stored.asset_id != screenshot.asset_id
            or stored.mime_type != screenshot.mime_type
            or stored.byte_size != screenshot.byte_size
        ):
            raise ValueError("An existing screenshot hash has conflicting canonical metadata")
        return stored, created
