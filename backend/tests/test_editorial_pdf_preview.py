from __future__ import annotations

from datetime import UTC, datetime
from typing import cast
from uuid import UUID, uuid4

import pytest
from starlette.requests import Request

from cti_app.api import editorial_workspace as editorial_workspace_api
from cti_app.application.editorial_pdf_preview import (
    EditorialPdfPreviewService,
    PublicationPreviewRenderer,
)
from cti_app.application.editorial_workspace.service import EditorialWorkspaceService
from cti_app.application.persistence import UnitOfWorkFactory
from cti_app.application.production_artifact_store import ProductionArtifactStore
from cti_app.application.publication_rendering import PublicationRenderAttempt
from cti_app.domain.editorial_proposal_impact import (
    editorial_pdf_error_message,
    project_editorial_pdf_preview,
)
from cti_app.domain.production import (
    ProductionArtifact,
    ProductionArtifactStage,
    ProductionArtifactStatus,
)
from cti_app.domain.publication_render import PublicationRender
from cti_app.domain.typst_render import TypstRenderFormat, TypstRenderStatus


class _WorkspaceService:
    def __init__(self, snapshot: dict[str, object], *, publication_is_current: bool) -> None:
        self._snapshot = snapshot
        self._publication_is_current = publication_is_current

    async def snapshot(self, _subject_id: UUID) -> dict[str, object]:
        return self._snapshot

    async def snapshot_with_publication_freshness(
        self, _subject_id: UUID
    ) -> tuple[dict[str, object], bool]:
        return self._snapshot, self._publication_is_current


class _RenderService:
    def __init__(self, attempt: PublicationRenderAttempt) -> None:
        self.attempt = attempt

    async def render_preview(self, _publication_artifact_id: UUID) -> PublicationRenderAttempt:
        return self.attempt


def _artifact() -> ProductionArtifact:
    return ProductionArtifact(
        id=uuid4(),
        production_run_id=uuid4(),
        subject_id=uuid4(),
        stage=ProductionArtifactStage.PUBLICATION,
        version=4,
        status=ProductionArtifactStatus.VERIFIED,
        input_hash="a" * 64,
        canonical_blob_id=uuid4(),
    )


def _render(
    artifact: ProductionArtifact,
    *,
    status: TypstRenderStatus,
    error_code: str | None = None,
) -> PublicationRender:
    succeeded = status is TypstRenderStatus.SUCCEEDED
    now = datetime.now(UTC)
    return PublicationRender(
        id=uuid4(),
        publication_artifact_id=artifact.id,
        renderer="typst",
        renderer_version="1",
        template_version="1",
        template_sha256="b" * 64,
        compiler="typst",
        compiler_version="1",
        font_bundle_version="1",
        render_policy_version="1",
        format=TypstRenderFormat.PDF,
        input_hash="c" * 64,
        source_blob_id=None,
        render_data_blob_id=None,
        output_blob_id=uuid4() if succeeded else None,
        output_sha256="d" * 64 if succeeded else None,
        output_byte_size=128 if succeeded else None,
        status=status,
        error_code=error_code,
        error_message="/internal/storage/private/image.png does not exist" if error_code else None,
        created_at=now,
        updated_at=now,
    )


def _snapshot_for(artifact: ProductionArtifact, render: PublicationRender) -> dict[str, object]:
    preview = project_editorial_pdf_preview(
        subject_id=artifact.subject_id,
        current_artifact=artifact,
        current_canonical_sha256="e" * 64,
        render=render,
        publication_stale=False,
    )
    return {
        "preview_status": preview.status.value,
        "pdf_artifact_id": str(preview.artifact_id) if preview.artifact_id else None,
        "pdf_artifact_version": preview.artifact_version,
        "pdf_artifact_input_hash": preview.artifact_input_hash,
        "pdf_artifact_canonical_sha256": preview.artifact_canonical_sha256,
        "pdf_render_id": str(preview.render_id) if preview.render_id else None,
        "pdf_render_identity": preview.render_identity,
        "pdf_error_code": preview.error_code,
        "pdf_error_message": preview.error_message,
        "pdf_url": preview.pdf_url,
        "publication_artifact_id": str(artifact.id),
    }


def _preview_service(
    monkeypatch: pytest.MonkeyPatch,
    *,
    artifact: ProductionArtifact,
    snapshot: dict[str, object],
    publication_is_current: bool,
    attempt: PublicationRenderAttempt,
) -> EditorialPdfPreviewService:
    workspace_service = _WorkspaceService(snapshot, publication_is_current=publication_is_current)
    service = EditorialPdfPreviewService(
        uow_factory=cast(UnitOfWorkFactory, object()),
        artifact_store=cast(ProductionArtifactStore, object()),
        workspace_service=cast(EditorialWorkspaceService, workspace_service),
        render_service=cast(PublicationPreviewRenderer, _RenderService(attempt)),
        media_asset_store=None,
    )

    async def assemble(_subject_id: UUID) -> tuple[ProductionArtifact, str]:
        return artifact, "e" * 64

    monkeypatch.setattr(service, "_assemble_current_publication", assemble)
    return service


@pytest.mark.asyncio
async def test_failed_render_regeneration_preserves_identity_and_matches_get(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _artifact()
    render = _render(
        artifact,
        status=TypstRenderStatus.FAILED,
        error_code="publication_render_media_missing",
    )
    snapshot = _snapshot_for(artifact, render)
    workspace_service = _WorkspaceService(snapshot, publication_is_current=True)
    service = _preview_service(
        monkeypatch,
        artifact=artifact,
        snapshot=snapshot,
        publication_is_current=True,
        attempt=PublicationRenderAttempt(
            status=TypstRenderStatus.FAILED,
            render=render,
            error_code=render.error_code,
            error_message=render.error_message,
        ),
    )

    monkeypatch.setattr(editorial_workspace_api, "_service", lambda _request: workspace_service)
    preview = await service.regenerate(artifact.subject_id)
    status = await editorial_workspace_api.get_editorial_pdf_status(
        artifact.subject_id, cast(Request, object())
    )

    assert preview.status.value == "FAILED"
    assert preview.artifact_id == artifact.id
    assert preview.artifact_version == artifact.version
    assert preview.artifact_input_hash == artifact.input_hash
    assert preview.artifact_canonical_sha256 == "e" * 64
    assert preview.render_id == render.id
    assert preview.render_identity == render.input_hash
    assert preview.error_code == "publication_render_media_missing"
    assert preview.error_message == editorial_pdf_error_message(preview.error_code)
    assert preview.error_message is not None
    assert "image.png" not in preview.error_message
    assert "image" in preview.error_message.lower() or "illustration" in (
        preview.error_message.lower()
    )
    assert status.status == preview.status.value
    assert status.error_code == preview.error_code
    assert status.error_message == preview.error_message
    assert status.render_id == preview.render_id
    assert status.render_identity == preview.render_identity


@pytest.mark.asyncio
async def test_successful_render_regeneration_remains_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _artifact()
    render = _render(artifact, status=TypstRenderStatus.SUCCEEDED)
    preview = await _preview_service(
        monkeypatch,
        artifact=artifact,
        snapshot=_snapshot_for(artifact, render),
        publication_is_current=True,
        attempt=PublicationRenderAttempt(status=TypstRenderStatus.SUCCEEDED, render=render),
    ).regenerate(artifact.subject_id)

    assert preview.status.value == "READY"
    assert preview.artifact_id == artifact.id
    assert preview.render_id == render.id
    assert preview.error_code is None
    assert preview.pdf_url is not None


@pytest.mark.asyncio
async def test_failed_attempt_without_render_row_keeps_current_artifact_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _artifact()
    preview = await _preview_service(
        monkeypatch,
        artifact=artifact,
        snapshot={"publication_artifact_id": str(artifact.id)},
        publication_is_current=True,
        attempt=PublicationRenderAttempt(
            status=TypstRenderStatus.FAILED,
            render=None,
            error_code="publication_render_media_missing",
            error_message="/internal/storage/private/image.png does not exist",
        ),
    ).regenerate(artifact.subject_id)

    assert preview.status.value == "FAILED"
    assert preview.artifact_id == artifact.id
    assert preview.artifact_version == artifact.version
    assert preview.artifact_input_hash == artifact.input_hash
    assert preview.render_id is None
    assert preview.render_identity is None
    assert preview.error_message == editorial_pdf_error_message("publication_render_media_missing")


@pytest.mark.asyncio
async def test_stale_publication_remains_stale_after_regeneration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _artifact()
    render = _render(
        artifact,
        status=TypstRenderStatus.FAILED,
        error_code="publication_render_media_missing",
    )
    preview = await _preview_service(
        monkeypatch,
        artifact=artifact,
        snapshot=_snapshot_for(artifact, render),
        publication_is_current=False,
        attempt=PublicationRenderAttempt(
            status=TypstRenderStatus.FAILED,
            render=render,
            error_code=render.error_code,
        ),
    ).regenerate(artifact.subject_id)

    assert preview.status.value == "STALE"
    assert preview.render_id is None
    assert preview.error_code is None


@pytest.mark.parametrize(
    "code",
    [
        "publication_render_media_missing",
        "publication_render_media_kind_mismatch",
        "publication_render_media_integrity_mismatch",
        "publication_render_template_invalid",
        "publication_render_storage_failed",
        "publication_render_document_invalid",
        "publication_render_artifact_invalid",
        "publication_render_in_progress",
    ],
)
def test_publication_render_error_messages_are_safe_and_actionable(code: str) -> None:
    message = editorial_pdf_error_message(code)

    assert message
    assert "/internal/" not in message
    if code == "publication_render_media_missing":
        lowered = message.lower()
        assert "image" in lowered or "illustration" in lowered
        assert "schéma" in lowered or "diagramme" in lowered
        assert "remplac" in lowered
        assert "archivé" in lowered or "archiv" in lowered


def test_unknown_publication_render_error_uses_closed_generic_message() -> None:
    assert editorial_pdf_error_message("unknown-internal-code") == editorial_pdf_error_message(None)
