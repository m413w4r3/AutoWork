from __future__ import annotations

import binascii
import hashlib
import struct
import zlib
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
    FilesPageV1,
    FileStateV1,
    WorkspaceSyncCursorV1,
    workspace_revision_id,
)
from cti_app.domain.media_assets import MediaAssetKind, media_asset_id


def _png_header() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 1, 1)


def _png_chunk(chunk_type: bytes, data: bytes, *, corrupt_crc: bool = False) -> bytes:
    crc = binascii.crc32(chunk_type + data) & 0xFFFFFFFF
    if corrupt_crc:
        crc ^= 1
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _png_image(
    *,
    ancillary: tuple[tuple[bytes, bytes], ...] = (),
    compressed_data: bytes | None = None,
    corrupt_crc: bool = False,
    trailing: bytes = b"",
) -> bytes:
    chunks = [
        _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)),
        *(_png_chunk(chunk_type, data) for chunk_type, data in ancillary),
        _png_chunk(
            b"IDAT",
            compressed_data if compressed_data is not None else zlib.compress(b"\x00\x12\x34\x56"),
            corrupt_crc=corrupt_crc,
        ),
        _png_chunk(b"IEND", b""),
    ]
    return b"\x89PNG\r\n\x1a\n" + b"".join(chunks) + trailing


_MINIMAL_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010100000000000000ffdb00430003020202020203"
    "0202020303030304060404040404080606050609080a0a090809090a0c0f0c0a"
    "0b0e0b09090d110d0e0f101011100a0c12131210130f101010ffc0000b080001"
    "000101011100ffc40014000100000000000000000000000000000009ffc40014"
    "100100000000000000000000000000000000ffda0008010100003f0054dfffd9"
)
_MINIMAL_WEBP = bytes.fromhex(
    "52494646240000005745425056503820180000003001009d012a0200020002003425a400037000fefb940000"
)


def _webp_chunk(chunk_type: bytes, data: bytes) -> bytes:
    chunk = chunk_type + struct.pack("<I", len(data)) + data
    return chunk + (b"\x00" if len(data) % 2 else b"")


def _webp_image(chunks: tuple[tuple[bytes, bytes], ...]) -> bytes:
    riff_body = b"WEBP" + b"".join(_webp_chunk(chunk_type, data) for chunk_type, data in chunks)
    return b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body


def _webp_with_metadata() -> bytes:
    vp8_data = _MINIMAL_WEBP[20:]
    vp8x_data = b"\x2c\x00\x00\x00\x01\x00\x00\x01\x00\x00"
    return _webp_image(
        (
            (b"VP8X", vp8x_data),
            (b"ICCP", b"profile"),
            (b"VP8 ", vp8_data),
            (b"EXIF", b"Exif\x00\x00metadata"),
            (b"XMP ", b"<x:xmpmeta/>"),
        )
    )


def _jpeg_with_exif() -> bytes:
    exif = b"Exif\x00\x00private metadata"
    app1 = b"\xff\xe1" + struct.pack(">H", len(exif) + 2) + exif
    icc = b"ICC_PROFILE\x00\x01\x01profile"
    app2 = b"\xff\xe2" + struct.pack(">H", len(icc) + 2) + icc
    comment = b"private comment"
    com = b"\xff\xfe" + struct.pack(">H", len(comment) + 2) + comment
    # Keep JFIF APP0 first, as required by the JFIF interchange format.
    return _MINIMAL_JPEG[:20] + app1 + app2 + com + _MINIMAL_JPEG[20:]


def _clean_webp_with_vp8x() -> bytes:
    return _webp_image(
        (
            (b"VP8X", b"\x00\x00\x00\x00\x01\x00\x00\x01\x00\x00"),
            (b"VP8 ", _MINIMAL_WEBP[20:]),
        )
    )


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
        return SimpleNamespace(revision=SimpleNamespace(sha256=sha256, revision_id=revision_id))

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
    content = _png_image()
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
async def test_upload_strips_png_metadata_before_hashing_and_is_idempotent() -> None:
    service, investigation_id, _uow_factory, media_assets, _workspace_agent = _service()
    original = _png_image(
        ancillary=(
            (b"tEXt", b"Comment\x00private note"),
            (b"eXIf", b"Exif\x00\x00private metadata"),
        )
    )
    sanitized = _png_image()
    expected_sha256 = hashlib.sha256(sanitized).hexdigest()

    first = await service.upload(
        investigation_id,
        content=original,
        actor_id="operator:human-a",
        idempotency_key="upload-image-1",
    )
    replay = await service.upload(
        investigation_id,
        content=original,
        actor_id="operator:human-b",
        idempotency_key="upload-image-2",
    )
    reupload_sanitized = await service.upload(
        investigation_id,
        content=sanitized,
        actor_id="operator:human-c",
        idempotency_key="upload-image-3",
    )

    assert first.screenshot.sha256 == expected_sha256
    assert first.screenshot.path == f"images/{expected_sha256}.png"
    assert first.screenshot.byte_size == len(sanitized)
    assert replay.screenshot.id == first.screenshot.id
    assert reupload_sanitized.screenshot.id == first.screenshot.id
    assert media_assets.contents[first.screenshot.asset_id] == sanitized
    assert b"tEXt" not in sanitized
    assert b"eXIf" not in sanitized


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "mime_type", "extension"),
    (
        (_MINIMAL_JPEG, "image/jpeg", ".jpg"),
        (_MINIMAL_WEBP, "image/webp", ".webp"),
    ),
)
async def test_upload_accepts_complete_jpeg_and_webp_files(
    content: bytes, mime_type: str, extension: str
) -> None:
    service, investigation_id, _uow_factory, media_assets, _workspace_agent = _service()

    result = await service.upload(
        investigation_id,
        content=content,
        actor_id="operator:human-a",
        idempotency_key="upload-image-1",
    )

    expected_sha256 = hashlib.sha256(content).hexdigest()
    assert result.screenshot.path == f"images/{expected_sha256}{extension}"
    assert result.screenshot.mime_type == mime_type
    assert media_assets.contents[result.screenshot.asset_id] == content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("original", "sanitized", "mime_type"),
    (
        (
            _jpeg_with_exif(),
            _MINIMAL_JPEG,
            "image/jpeg",
        ),
        (
            _webp_with_metadata(),
            _clean_webp_with_vp8x(),
            "image/webp",
        ),
    ),
)
async def test_upload_removes_jpeg_and_webp_metadata(
    original: bytes, sanitized: bytes, mime_type: str
) -> None:
    service, investigation_id, _uow_factory, media_assets, _workspace_agent = _service()

    result = await service.upload(
        investigation_id,
        content=original,
        actor_id="operator:human-a",
        idempotency_key="upload-image-1",
    )
    replay = await service.upload(
        investigation_id,
        content=original,
        actor_id="operator:human-b",
        idempotency_key="upload-image-2",
    )
    reupload_sanitized = await service.upload(
        investigation_id,
        content=sanitized,
        actor_id="operator:human-c",
        idempotency_key="upload-image-3",
    )

    assert result.screenshot.sha256 == hashlib.sha256(sanitized).hexdigest()
    assert result.screenshot.mime_type == mime_type
    assert replay.screenshot.id == result.screenshot.id
    assert reupload_sanitized.screenshot.id == result.screenshot.id
    assert media_assets.contents[result.screenshot.asset_id] == sanitized
    assert b"Exif\x00\x00" not in sanitized
    assert b"ICC_PROFILE" not in sanitized
    assert b"private comment" not in sanitized
    if mime_type == "image/webp":
        assert b"ICCP" not in sanitized
        assert b"XMP " not in sanitized
        assert sanitized[20] == 0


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
        ("operator:human", _png_header(), "operator_screenshot_invalid_image", 422),
        (
            "operator:human",
            _png_image(corrupt_crc=True),
            "operator_screenshot_invalid_image",
            422,
        ),
        (
            "operator:human",
            _png_image(trailing=b"<html>polyglot</html>"),
            "operator_screenshot_invalid_image",
            422,
        ),
        (
            "operator:human",
            _png_image(trailing=b"PK\x03\x04zip polyglot"),
            "operator_screenshot_invalid_image",
            422,
        ),
        (
            "operator:human",
            _png_image(compressed_data=zlib.compress(b"\x00" + b"A" * 8_000_000)),
            "operator_screenshot_invalid_image",
            422,
        ),
        (
            "operator:human",
            _MINIMAL_JPEG + b"trailing bytes",
            "operator_screenshot_invalid_image",
            422,
        ),
        (
            "operator:human",
            _MINIMAL_WEBP + b"trailing bytes",
            "operator_screenshot_invalid_image",
            422,
        ),
        (
            "operator:human",
            _webp_image(
                (
                    (b"VP8X", b"\x02\x00\x00\x00\x01\x00\x00\x01\x00\x00"),
                    (b"ANIM", b"\x00" * 6),
                    (b"VP8 ", _MINIMAL_WEBP[20:]),
                )
            ),
            "operator_screenshot_invalid_image",
            422,
        ),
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
