"""Human-only workspace screenshot uploads and canonical media reads."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from cti_app.application.identity import is_human_actor_id
from cti_app.application.media_assets import MediaAssetStore
from cti_app.application.persistence import UnitOfWorkFactory
from cti_app.application.source_media_collection import (
    SOURCE_MEDIA_MAX_PIXELS,
    SOURCE_MEDIA_MAX_SIDE_LENGTH,
    image_dimensions,
    image_dimensions_exceed_limits,
)
from cti_app.application.workspace_agent import (
    SnapshotPageV1,
    WorkspaceAgentError,
    WorkspaceAgentPort,
    WorkspaceIngestError,
    WorkspaceIngestService,
)
from cti_app.domain.errors import BlobIntegrityError
from cti_app.domain.media_assets import MediaAssetKind, MediaAssetManifest
from cti_app.domain.operator_screenshot import WorkspaceScreenshot

MAX_OPERATOR_SCREENSHOT_BYTES = 5 * 1024 * 1024
OPERATOR_SCREENSHOT_POLICY_VERSION = "operator-screenshot-upload-v1"
OPERATOR_SCREENSHOT_PROVENANCE = "screenshot fourni par l’opérateur"
_OPERATOR_SCREENSHOT_NAMESPACE = UUID("c19f471f-a146-44f2-9b49-1f576dc78f81")
_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


class OperatorScreenshotError(ValueError):
    """A human screenshot upload or read violated its typed contract."""

    def __init__(self, code: str, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class OperatorScreenshotUploadResult:
    screenshot: WorkspaceScreenshot
    created: bool
    already_present: bool


class OperatorScreenshotService:
    """Store safe raster bytes in workspace/images and canonical MinIO/PG storage."""

    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        workspace_agent: WorkspaceAgentPort,
        media_asset_store: MediaAssetStore,
    ) -> None:
        self._uow_factory = uow_factory
        self._workspace_agent = workspace_agent
        self._media_asset_store = media_asset_store

    async def upload(
        self,
        investigation_id: UUID,
        *,
        content: bytes,
        actor_id: str,
        idempotency_key: str,
    ) -> OperatorScreenshotUploadResult:
        if not is_human_actor_id(actor_id):
            raise OperatorScreenshotError(
                "human_operator_required",
                "Only a verified human operator may upload images.",
                status_code=403,
            )
        if not isinstance(content, bytes) or not content:
            raise OperatorScreenshotError(
                "operator_screenshot_invalid", "The image is empty.", status_code=422
            )
        if len(content) > MAX_OPERATOR_SCREENSHOT_BYTES:
            raise OperatorScreenshotError(
                "operator_screenshot_too_large",
                "The image exceeds the 5 MiB limit.",
                status_code=413,
            )
        if not isinstance(idempotency_key, str) or not 8 <= len(idempotency_key) <= 128:
            raise OperatorScreenshotError(
                "invalid_request", "A valid Idempotency-Key is required.", status_code=422
            )
        mime_type = _sniff_raster_mime(content)
        if mime_type is None:
            raise OperatorScreenshotError(
                "operator_screenshot_unsupported_type",
                "Only PNG, JPEG and WebP image bytes are accepted.",
                status_code=415,
            )
        width, height = image_dimensions(content, mime_type)
        if width is None or height is None or width < 1 or height < 1:
            raise OperatorScreenshotError(
                "operator_screenshot_invalid_image",
                "The image bytes do not contain valid raster dimensions.",
                status_code=422,
            )
        if image_dimensions_exceed_limits(
            width,
            height,
            maximum_pixels=SOURCE_MEDIA_MAX_PIXELS,
            maximum_side_length=SOURCE_MEDIA_MAX_SIDE_LENGTH,
        ):
            raise OperatorScreenshotError(
                "operator_screenshot_dimensions_exceeded",
                "The image dimensions exceed the supported rendering limit.",
                status_code=422,
            )

        sha256 = hashlib.sha256(content).hexdigest()
        extension = _EXTENSIONS[mime_type]
        path = f"images/{sha256}.{extension}"
        async with self._uow_factory() as uow:
            binding = await uow.workspace_bindings.get_for_investigation(investigation_id)
        if binding is None:
            raise OperatorScreenshotError(
                "workspace_not_bound", "This investigation has no workspace.", status_code=409
            )
        try:
            host_workspace = await self._workspace_agent.get_workspace(binding.workspace_id)
        except WorkspaceAgentError:
            raise
        if (
            host_workspace.manifest.workspace_id != binding.workspace_id
            or host_workspace.manifest.investigation_id != investigation_id
        ):
            raise OperatorScreenshotError(
                "workspace_identity_conflict",
                "The host workspace does not match this investigation.",
                status_code=409,
            )

        manifest = await self._store_asset(
            content=content,
            mime_type=mime_type,
            sha256=sha256,
        )
        if manifest.kind is not MediaAssetKind.OPERATOR_SCREENSHOT:
            raise BlobIntegrityError("The screenshot content address is already another asset kind")
        if manifest.sha256 != sha256 or manifest.mime_type != mime_type:
            raise BlobIntegrityError("The canonical screenshot manifest does not match its bytes")

        agent_key_digest = hashlib.sha256(
            f"{binding.workspace_id}\0{sha256}\0{idempotency_key}".encode("utf-8")
        ).hexdigest()
        try:
            write = await self._workspace_agent.put_file(
                binding.workspace_id,
                path=path,
                content=content,
                expected_sha256="new",
                origin="ui",
                idempotency_key=f"operator-image:{agent_key_digest[:40]}",
            )
        except WorkspaceAgentError as exc:
            if exc.code == "revision_conflict":
                raise OperatorScreenshotError(
                    "workspace_screenshot_conflict",
                    "An image path with different bytes already exists.",
                    status_code=409,
                ) from exc
            raise
        if write.revision.sha256 != sha256:
            raise BlobIntegrityError("The workspace agent returned a different screenshot SHA-256")
        try:
            page = await self._workspace_agent.list_files(
                binding.workspace_id, prefix=path, limit=20
            )
        except WorkspaceAgentError:
            raise
        state = next((item for item in page.files if item.path == path), None)
        if (
            state is None
            or state.revision_id != write.revision.revision_id
            or state.sha256 != sha256
            or state.size != len(content)
            or state.origin != "ui"
        ):
            raise OperatorScreenshotError(
                "workspace_screenshot_sync_failed",
                "The uploaded image could not be verified in the bound workspace.",
                status_code=409,
            )
        try:
            await WorkspaceIngestService(self._uow_factory).ingest_snapshot_page(
                workspace_id=binding.workspace_id,
                page=SnapshotPageV1(generation=page.generation, files=[state]),
            )
        except WorkspaceIngestError as exc:
            raise OperatorScreenshotError(
                "workspace_screenshot_sync_failed",
                "The uploaded image could not be synced to canonical workspace metadata.",
                status_code=409,
            ) from exc

        now = datetime.now(UTC)
        screenshot = WorkspaceScreenshot(
            id=uuid5(_OPERATOR_SCREENSHOT_NAMESPACE, f"{binding.workspace_id}:{sha256}"),
            investigation_id=investigation_id,
            workspace_id=binding.workspace_id,
            path=path,
            asset_id=manifest.asset_id,
            sha256=sha256,
            mime_type=mime_type,
            byte_size=len(content),
            author_id=actor_id,
            uploaded_at=now,
        )
        async with self._uow_factory() as uow:
            stored, created = await uow.workspace_screenshots.add_if_absent(screenshot)
            await uow.commit()
        return OperatorScreenshotUploadResult(
            screenshot=stored,
            created=created,
            already_present=not created,
        )

    async def list_for_investigation(
        self, investigation_id: UUID
    ) -> tuple[WorkspaceScreenshot, ...]:
        async with self._uow_factory() as uow:
            return await uow.workspace_screenshots.list_for_investigation(investigation_id)

    async def get_for_investigation(
        self, investigation_id: UUID, screenshot_id: UUID
    ) -> WorkspaceScreenshot:
        async with self._uow_factory() as uow:
            screenshot = await uow.workspace_screenshots.get_for_investigation(
                investigation_id, screenshot_id
            )
        if screenshot is None:
            raise OperatorScreenshotError(
                "operator_screenshot_not_found", "The screenshot is not available.", status_code=404
            )
        return screenshot

    async def read_content(
        self, investigation_id: UUID, screenshot_id: UUID
    ) -> tuple[WorkspaceScreenshot, bytes]:
        screenshot = await self.get_for_investigation(investigation_id, screenshot_id)
        manifest = await self._media_asset_store.get(screenshot.asset_id)
        if (
            manifest is None
            or manifest.kind is not MediaAssetKind.OPERATOR_SCREENSHOT
            or manifest.sha256 != screenshot.sha256
            or manifest.mime_type != screenshot.mime_type
            or manifest.byte_size != screenshot.byte_size
        ):
            raise BlobIntegrityError("Screenshot row does not match its canonical media manifest")
        content = await self._media_asset_store.read(screenshot.asset_id)
        return screenshot, content

    async def _store_asset(
        self,
        *,
        content: bytes,
        mime_type: str,
        sha256: str,
    ) -> MediaAssetManifest:
        return await self._media_asset_store.put(
            content,
            kind=MediaAssetKind.OPERATOR_SCREENSHOT,
            mime_type=mime_type,
            source="operator_workspace_screenshot",
            policy_version=OPERATOR_SCREENSHOT_POLICY_VERSION,
            provenance=OPERATOR_SCREENSHOT_PROVENANCE,
            locator={
                "evidence_class": "non_probative",
                "sha256": sha256,
            },
            decision="non_probative",
        )


def _sniff_raster_mime(content: bytes) -> str | None:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None
