from __future__ import annotations

import hashlib
import struct
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from cti_app.application.operator_screenshots import (
    MAX_OPERATOR_SCREENSHOT_BYTES,
    OPERATOR_SCREENSHOT_PROVENANCE,
    OperatorScreenshotError,
    OperatorScreenshotService,
)
from cti_app.application.workspace_agent import (
    FileStateV1,
    FilesPageV1,
    WorkspaceSyncCursorV1,
    workspace_revision_id,
)
from cti_app.domain.media_assets import MediaAssetKind, media_asset_id


def _png_header() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 1, 1)


class _ScreenshotRepository:
    def __init__(self) -> None:
        self.items = {}

    async def get_for_investigation(self, investigation_id: UUID, screenshot_id: UUID):
        item = next(
            (
                value
                for value in self.items.values()
                if value.investigation_id == investigation_id and value.id == screenshot_id
            ),
            None,
        )
        return item

    async def get_by_sha256(self, workspace_id: str, sha256: str):
        item = self.items.get((workspace_id, sha256))
        return item

    async def list_for_investigation(self, investigation_id: UUID):
        return tuple(
            item for item in self.items.values() if item.investigation_id == investigation_id
        )

    async def add_if_absent(self, screenshot):
        key = (screenshot.workspace_id, screenshot.sha256)
        stored = self.items.get(key)
        if stored is not None:
            return stored, False
        self.items[key] = screenshot
        return screenshot, True


class _RevisionRepository:
    def __init__(self) -> None:
        self.items = {}

    async def get(self, workspace_id: str, revision_id: str):
        return self.items.get((workspace_id, revision_id))

    async def append_if_absent(self, revision):
        key = (revision.workspace_id, revision.revision_id)
        stored = self.items.get(key)
        if stored is not None:
            return stored, False
        self.items[key] = revision
        return revision, True


class _SyncCursorRepository:
    def __init__(self) -> None:
        self.items = {}

    async def get(self, workspace_id: str):
        return self.items.get(workspace_id)

    async def save(self, cursor: WorkspaceSyncCursorV1):
        self.items[cursor.workspace_id] = cursor
        return cursor


class _UnitOfWorkFactory:
    def __init__(self, investigation_id: UUID, workspace_id: str) -> None:
        self.binding = SimpleNamespace(
            investigation_id=investigation_id,
            workspace_id=workspace_id,
        )
        self.workspace_screenshots = _ScreenshotRepository()
        self.workspace_file_revisions = _RevisionRepository()
        self.workspace_sync_cursors = _SyncCursorRepository()
        self.uow = SimpleNamespace(
            workspace_bindings=self,
            workspace_screenshots=self.workspace_screenshots,
            workspace_file_revisions=self.workspace_file_revisions,
            workspace_sync_cursors=self.workspace_sync_cursors,
            commit=self._commit,
        )
        self.commit_count = 0

    @asynccontextmanager
    async def __call__(self):
        yield self.uow

    async def get_for_investigation(self, investigation_id: UUID):
        if investigation_id != self.binding.investigation_id:
            return None
        return self.binding

    async def get(self, workspace_id: str):
        if workspace_id != self.binding.workspace_id:
            return None
        return self.binding

    async def _commit(self) -> None:
        self.commit_count += 1


class _MediaAssetStore:
    def __init__(self) -> None:
        self.manifests = {}
        self.contents = {}
        self.last_put = None

    async def put(self, content: bytes, **metadata):
        sha256 = hashlib.sha256(content).hexdigest()
        asset_id = media_asset_id(sha256, metadata["mime_type"])
        self.last_put = metadata
        manifest = self.manifests.get(asset_id)
        if manifest is None:
            manifest = SimpleNamespace(
                asset_id=asset_id,
                kind=metadata["kind"],
                sha256=sha256,
                mime_type=metadata["mime_type"],
                byte_size=len(content),
                provenance=metadata["provenance"],
                locator=metadata["locator"],
                decision=metadata["decision"],
            )
            self.manifests[asset_id] = manifest
            self.contents[asset_id] = content
        return manifest

    async def get(self, asset_id: UUID):
        return self.manifests.get(asset_id)

    async def read(self, asset_id: UUID):
        return self.contents[asset_id]


class _WorkspaceAgent:
    def __init__(self, investigation_id: UUID, workspace_id: str) -> None:
        self.investigation_id = investigation_id
        self.workspace_id = workspace_id
        self.writes = []
        self.files = {}
        self.generation = 1

    async def get_workspace(self, workspace_id: str):
        return SimpleNamespace(
            manifest=SimpleNamespace(
                workspace_id=workspace_id,
                investigation_id=self.investigation_id,
            )
        )

    async def put_file(self, workspace_id: str, **kwargs):
        self.writes.append((workspace_id, kwargs))
        sha256 = hashlib.sha256(kwargs["content"]).hexdigest()
        revision_id = workspace_revision_id(
            workspace_id=workspace_id, path=kwargs["path"], sha256=sha256
        )
        self.files[kwargs["path"]] = FileStateV1(
            path=kwargs["path"],
            revision_id=revision_id,
            sha256=sha256,
            size=len(kwargs["content"]),
            mode="0640",
            mtime_ns=1,
            origin="ui",
            observed_at=datetime.now(UTC),
            policy_class="human_editable",
        )
        return SimpleNamespace(
            revision=SimpleNamespace(sha256=sha256, revision_id=revision_id)
        )

    async def list_files(self, workspace_id: str, *, prefix: str, limit: int):
        assert workspace_id == self.workspace_id
        return FilesPageV1(
            generation=self.generation,
            files=[state for path, state in self.files.items() if path == prefix],
        )


def _service():
    investigation_id = uuid4()
    workspace_id = f"ws-{uuid4().hex}"
    uow_factory = _UnitOfWorkFactory(investigation_id, workspace_id)
    media_assets = _MediaAssetStore()
    workspace_agent = _WorkspaceAgent(investigation_id, workspace_id)
    service = OperatorScreenshotService(
        uow_factory=uow_factory,
        workspace_agent=workspace_agent,
        media_asset_store=media_assets,
    )
    return service, investigation_id, uow_factory, media_assets, workspace_agent


@pytest.mark.asyncio
async def test_upload_is_content_addressed_non_probative_and_idempotent() -> None:
    service, investigation_id, uow_factory, media_assets, workspace_agent = _service()
    content = _png_header()
    sha256 = hashlib.sha256(content).hexdigest()

    first = await service.upload(
        investigation_id,
        content=content,
        actor_id="operator:human-a",
        idempotency_key="upload-image-1",
    )
    replay = await service.upload(
        investigation_id,
        content=content,
        actor_id="operator:human-b",
        idempotency_key="upload-image-2",
    )

    assert first.created and not first.already_present
    assert replay.already_present and not replay.created
    assert replay.screenshot.id == first.screenshot.id
    assert replay.screenshot.author_id == "operator:human-a"
    assert replay.screenshot.path == f"images/{sha256}.png"
    assert replay.screenshot.probative is False
    assert media_assets.last_put["kind"] is MediaAssetKind.OPERATOR_SCREENSHOT
    assert media_assets.last_put["provenance"] == OPERATOR_SCREENSHOT_PROVENANCE
    assert media_assets.last_put["decision"] == "non_probative"
    assert workspace_agent.writes[0][1]["origin"] == "ui"
    assert workspace_agent.writes[0][1]["expected_sha256"] == "new"
    assert uow_factory.commit_count == 4
    assert len(uow_factory.workspace_file_revisions.items) == 1

    stored, read_content = await service.read_content(investigation_id, first.screenshot.id)
    assert stored == first.screenshot
    assert read_content == content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("actor_id", "content", "code", "status_code"),
    [
        ("agent:session", _png_header(), "human_operator_required", 403),
        (
            "operator:human",
            b"<svg xmlns='http://www.w3.org/2000/svg'></svg>",
            "operator_screenshot_unsupported_type",
            415,
        ),
        ("operator:human", b"MZ\x00\x00executable", "operator_screenshot_unsupported_type", 415),
        ("operator:human", b"\x89PNG\r\n\x1a\n", "operator_screenshot_invalid_image", 422),
        (
            "operator:human",
            b"x" * (MAX_OPERATOR_SCREENSHOT_BYTES + 1),
            "operator_screenshot_too_large",
            413,
        ),
    ],
)
async def test_upload_refuses_automation_unsupported_or_oversized_content(
    actor_id: str,
    content: bytes,
    code: str,
    status_code: int,
) -> None:
    service, investigation_id, uow_factory, _media_assets, workspace_agent = _service()

    with pytest.raises(OperatorScreenshotError) as raised:
        await service.upload(
            investigation_id,
            content=content,
            actor_id=actor_id,
            idempotency_key="upload-image-1",
        )

    assert raised.value.code == code
    assert raised.value.status_code == status_code
    assert uow_factory.commit_count == 0
    assert workspace_agent.writes == []
