from __future__ import annotations

import hashlib
import json
import struct
import zlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import Request

from cti_app.api import editorial_workspace as editorial_workspace_api
from cti_app.api import main as api_main
from cti_app.api.editorial_workspace import EditorialWorkspaceBlock
from cti_app.application import editorial_figure_catalog as editorial_figure_catalog_module
from cti_app.application.editorial_figure_catalog import (
    EditorialFigureCatalogCache,
    EditorialFigureCatalogItem,
    EditorialFigureCatalogService,
    FigureCatalogSource,
    _CachedFigureCatalog,
    classify_source_figure,
    opaque_figure_id,
)
from cti_app.application.editorial_workspace.registry import project_blocks
from cti_app.application.persistence import UnitOfWork, UnitOfWorkFactory
from cti_app.application.production_artifact_store import ProductionArtifactStore
from cti_app.application.production_extraction import extraction_input_hash
from cti_app.config import Settings
from cti_app.domain.blobs import BlobDescriptor, BlobRecord
from cti_app.domain.classification import TLP
from cti_app.domain.editorial_workspace import bootstrap_block_registry
from cti_app.domain.production import (
    ProductionArtifact,
    ProductionArtifactStage,
    ProductionArtifactStatus,
    ProductionRun,
)
from cti_app.domain.production_editorial_enrichment import (
    ResolvedSourceFigureV1,
    SourceFigureDecision,
    SourceFigureLocatorV1,
    source_figure_id,
)
from cti_app.domain.production_extraction import (
    production_extraction_to_json,
)
from cti_app.domain.source_media import SourceMediaReasonCode
from cti_app.infrastructure.blob_storage.filesystem import FilesystemBlobStore
from cti_app.infrastructure.figure_thumbnails import (
    FigureThumbnailCache,
    FigureThumbnailError,
    prepare_figure_content,
)


def _png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        checksum = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", checksum)

    rows = b"".join(
        b"\x00" + b"".join(bytes((x % 256, y % 256, (x + y) % 256)) for x in range(width))
        for y in range(height)
    )
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


class _MissingSubjectRepository:
    async def get(self, _subject_id: UUID) -> None:
        return None


def _missing_subject_uow_factory() -> UnitOfWorkFactory:
    @asynccontextmanager
    async def open_uow() -> AsyncIterator[UnitOfWork]:
        yield cast(UnitOfWork, SimpleNamespace(subjects=_MissingSubjectRepository()))

    return cast(UnitOfWorkFactory, open_uow)


def _figure_route_app(monkeypatch: pytest.MonkeyPatch, blob_root: Path) -> FastAPI:
    settings = Settings(
        _env_file=None,
        app_env="development",
        api_bind_host="127.0.0.1",
        editorial_proposal_accept_enabled=True,
        production_editorial_resource_search_enabled=False,
    )
    monkeypatch.setattr(api_main, "get_settings", lambda: settings)
    monkeypatch.setattr(editorial_workspace_api, "get_settings", lambda: settings)
    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)
    app = api_main.create_app()
    app.state.uow_factory = _missing_subject_uow_factory()
    app.state.blob_store = FilesystemBlobStore(blob_root)
    assert getattr(app.state, "production_artifact_store", None) is None
    return app


def _request_for_app(app: FastAPI, path: str) -> Request:
    return Request(
        {
            "type": "http",
            "app": app,
            "method": "GET",
            "path": path,
            "headers": [],
        }
    )


def _figure(decision: SourceFigureDecision, reason: str) -> ResolvedSourceFigureV1:
    document_id = UUID("10000000-0000-0000-0000-000000000001")
    source = "https://publisher.example/article"
    locator = SourceFigureLocatorV1(figure_label="Figure 1")
    return ResolvedSourceFigureV1(
        figure_id=source_figure_id(
            source_document_id=document_id,
            sha256=None,
            source=source,
            locator=locator,
        ),
        blob_id=None,
        sha256=None,
        mime_type=None,
        byte_size=None,
        source_document_id=document_id,
        source=source,
        provenance="source_document",
        locator=locator,
        decision=decision,
        decision_reason=reason,
    )


def _thumbnail_route_app(
    monkeypatch: pytest.MonkeyPatch,
    content: bytes,
    mime_type: str,
) -> tuple[FastAPI, str]:
    subject_id, run_id, document_id, blob_id, figure_id = (uuid4() for _ in range(5))
    sha256 = hashlib.sha256(content).hexdigest()
    item = SimpleNamespace(
        figure_id=str(figure_id),
        mime_type=mime_type,
        _blob_id=blob_id,
        _sha256=sha256,
        _byte_size=len(content),
        _run_id=run_id,
        _source_document_id=document_id,
    )

    class _Catalog:
        async def resolve(self, *, subject_id: UUID, figure_id: UUID) -> object:
            assert item.figure_id == str(figure_id)
            return item

    class _Repository:
        def __init__(self, expected_id: UUID, value: object) -> None:
            self.expected_id = expected_id
            self.value = value

        async def get(self, value_id: UUID) -> object | None:
            return self.value if value_id == self.expected_id else None

    class _Runs:
        async def get_current_for_subject(self, value_id: UUID) -> object | None:
            return SimpleNamespace(id=run_id) if value_id == subject_id else None

    blob = BlobRecord(
        descriptor=BlobDescriptor(
            sha256=sha256,
            size=len(content),
            mime_type=mime_type,
            logical_bucket="synthetic-figure-test",
        )
    )
    uow = SimpleNamespace(
        subjects=_Repository(subject_id, SimpleNamespace(id=subject_id)),
        production_runs=_Runs(),
        source_documents=_Repository(
            document_id,
            SimpleNamespace(id=document_id, subject_id=subject_id, source_collection_id=None),
        ),
        blobs=_Repository(blob_id, blob),
    )

    @asynccontextmanager
    async def uow_factory():
        yield uow

    class _ArtifactStore:
        async def read_bytes(self, value_id: UUID, *, max_bytes: int | None = None) -> bytes:
            assert value_id == blob_id
            assert max_bytes is None or len(content) <= max_bytes
            return content

    monkeypatch.setattr(
        editorial_workspace_api,
        "_figure_catalog_service",
        lambda _request: _Catalog(),
    )
    app = FastAPI()
    app.include_router(editorial_workspace_api.router)
    app.state.uow_factory = uow_factory
    app.state.production_artifact_store = _ArtifactStore()
    return (
        app,
        f"/api/subjects/{subject_id}/editor/figures/{figure_id}/thumbnail",
    )


@pytest.mark.asyncio
async def test_catalog_route_builds_real_services_without_lifespan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    subject_id = uuid4()

    app = _figure_route_app(monkeypatch, tmp_path / "catalog-blobs")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        response = await client.get(f"/api/subjects/{subject_id}/editor/figures")

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "editorial_figure_not_found"
    assert isinstance(app.state.production_artifact_store, ProductionArtifactStore)
    assert isinstance(
        editorial_workspace_api._figure_catalog_service(
            _request_for_app(app, f"/api/subjects/{subject_id}/editor/figures")
        ),
        EditorialFigureCatalogService,
    )


@pytest.mark.asyncio
async def test_figure_proposal_route_builds_real_catalog_without_lifespan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    subject_id = uuid4()
    occurrence_id = uuid4()

    app = _figure_route_app(monkeypatch, tmp_path / "proposal-blobs")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        response = await client.post(
            f"/api/subjects/{subject_id}/editor/blocks/{occurrence_id}/figure-proposals",
            headers={"Idempotency-Key": "figure-proposal-unit-test-001"},
            json={
                "snapshot_id": str(uuid4()),
                "anchor_block_id": str(occurrence_id),
                "figures": [{"figure_id": str(uuid4()), "caption": "Synthetic figure", "order": 0}],
            },
        )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "editorial_figure_not_found"
    assert isinstance(app.state.production_artifact_store, ProductionArtifactStore)


@pytest.mark.asyncio
async def test_catalog_accepts_stage_specific_extraction_input_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_publication_builder_v4 import _canonical_inputs

    production_input, _references, extraction, _synthesis = _canonical_inputs()
    subject_id = production_input.subject_id
    run_id = production_input.production_run_id
    blob_id = uuid4()
    production_input_hash = production_input.input_hash
    payload = json.dumps(production_extraction_to_json(extraction)).encode("utf-8")
    payload_sha256 = hashlib.sha256(payload).hexdigest()
    extraction_artifact = ProductionArtifact(
        production_run_id=run_id,
        subject_id=subject_id,
        stage=ProductionArtifactStage.EXTRACTION,
        version=1,
        input_hash=extraction_input_hash(references_corpus_hash=extraction.references_corpus_hash),
        status=ProductionArtifactStatus.VERIFIED,
        canonical_blob_id=blob_id,
    )
    assert extraction_artifact.input_hash != production_input_hash

    class _Subjects:
        async def get(self, value_id: UUID) -> object | None:
            if value_id != subject_id:
                return None
            return SimpleNamespace(id=subject_id, tlp=TLP.CLEAR)

    class _Runs:
        async def get_current_for_subject(self, value_id: UUID) -> ProductionRun | None:
            return run if value_id == subject_id else None

    class _InputSnapshots:
        async def get_by_run(self, value_id: UUID) -> object | None:
            return production_input if value_id == run_id else None

    class _Artifacts:
        async def get_current(self, value_id: UUID, stage: str) -> ProductionArtifact | None:
            if value_id == run_id and stage == ProductionArtifactStage.EXTRACTION.value:
                return extraction_artifact
            return None

    class _Documents:
        async def list_for_subject(self, _subject_id: UUID) -> tuple[object, ...]:
            return ()

    class _Blobs:
        async def get(self, value_id: UUID) -> BlobRecord | None:
            return blob if value_id == blob_id else None

    class _ArtifactStore:
        async def read_bytes(self, value_id: UUID, *, max_bytes: int | None = None) -> bytes:
            assert value_id == blob_id
            assert max_bytes is None or len(payload) <= max_bytes
            return payload

    run = ProductionRun(
        subject_id=subject_id,
        edition_id=production_input.edition_id,
        id=run_id,
    )
    blob = BlobRecord(
        descriptor=BlobDescriptor(
            sha256=payload_sha256,
            size=len(payload),
            mime_type="application/json",
            logical_bucket="figure-catalog-test",
        ),
        id=blob_id,
    )
    uow = SimpleNamespace(
        subjects=_Subjects(),
        production_runs=_Runs(),
        production_input_snapshots=_InputSnapshots(),
        production_artifacts=_Artifacts(),
        source_documents=_Documents(),
        source_collections=SimpleNamespace(),
        blobs=_Blobs(),
    )

    @asynccontextmanager
    async def uow_factory() -> AsyncIterator[UnitOfWork]:
        yield cast(UnitOfWork, uow)

    async def access_policy(*_args: object, **_kwargs: object) -> object:
        return SimpleNamespace(effective_tlp=TLP.CLEAR)

    monkeypatch.setattr(
        editorial_figure_catalog_module, "build_synthesis_access_policy", access_policy
    )
    service = EditorialFigureCatalogService(
        uow_factory=cast(UnitOfWorkFactory, uow_factory),
        artifact_store=cast(ProductionArtifactStore, _ArtifactStore()),
    )

    assert await service._load_current(subject_id, use_cache=False) == ()


def test_opaque_figure_id_is_scoped_to_subject_and_current_run() -> None:
    figure_id = uuid4()
    subject_id = uuid4()
    run_id = uuid4()

    public_id = opaque_figure_id(subject_id, run_id, figure_id)

    assert public_id != str(figure_id)
    assert public_id != opaque_figure_id(uuid4(), run_id, figure_id)
    assert public_id != opaque_figure_id(subject_id, uuid4(), figure_id)


@pytest.mark.asyncio
async def test_adopted_figure_snapshot_exposes_resolvable_catalog_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subject_id, run_id, source_document_id, internal_id = (uuid4() for _ in range(4))
    catalog_id = opaque_figure_id(subject_id, run_id, internal_id)
    item = EditorialFigureCatalogItem(
        figure_id=catalog_id,
        original_name="Synthetic archived figure",
        original_caption="Synthetic caption",
        alt_text=None,
        source=FigureCatalogSource(
            source_id=str(source_document_id),
            title="Synthetic source",
            url="https://sources.example.test/report",
        ),
        page=2,
        section="Analysis",
        context_before=None,
        context_after=None,
        width=320,
        height=180,
        mime_type="image/png",
        status="already_integrated",
        selectable=False,
        exclusion_reason=None,
        already_used=True,
        _source_figure_id=internal_id,
        _source_document_id=source_document_id,
        _blob_id=uuid4(),
        _sha256="a" * 64,
        _byte_size=1024,
        _run_id=run_id,
    )
    catalog = EditorialFigureCatalogService(
        uow_factory=cast(UnitOfWorkFactory, object()),
        artifact_store=cast(ProductionArtifactStore, object()),
    )

    async def current_catalog(_subject_id: UUID, *, use_cache: bool = True):
        assert _subject_id == subject_id
        assert use_cache
        return (item,)

    monkeypatch.setattr(catalog, "_load_current", current_catalog)
    catalog_run_id, catalog_ids = await catalog.source_figure_catalog_ids(subject_id)
    assert catalog_run_id == run_id

    enrichment = {
        "source_figures": [
            {
                "key": f"adopted_source_figure_{internal_id.hex}",
                "caption": "Synthetic caption",
                "source_url": "https://sources.example.test/report",
                "source": "Synthetic source",
                "provenance": "Archived source figure.",
                "sha256": "a" * 64,
                "mime_type": "image/png",
                "byte_size": 1024,
                "width": 320,
                "height": 180,
                "inclusion_status": "included",
                "resolved_figure": {
                    "figure_id": str(internal_id),
                    "sha256": "a" * 64,
                    "mime_type": "image/png",
                    "byte_size": 1024,
                    "source": "https://sources.example.test/report",
                },
                "placement": {"kind": "end"},
                "locator": {"page": 2, "section": "Analysis"},
            }
        ]
    }
    entries = bootstrap_block_registry(
        artifact_id=uuid4(),
        canonical_sha256="b" * 64,
        source_stage="editorial_enrichment",
        canonical_content=enrichment,
    )
    projected, _enrichments, _outline = project_blocks(
        entries=entries,
        synthesis={},
        enrichment=enrichment,
        catalog_figure_ids=catalog_ids,
        allow_operations=False,
    )
    block = EditorialWorkspaceBlock.model_validate(projected[0])

    assert block.figure is not None
    assert str(block.figure.catalog_figure_id) == catalog_id
    assert catalog_id != str(internal_id)
    resolved = await catalog.resolve(subject_id=subject_id, figure_id=UUID(catalog_id))
    assert resolved is item
    with pytest.raises(editorial_figure_catalog_module.EditorialFigureCatalogError):
        await catalog.resolve(subject_id=subject_id, figure_id=internal_id)


def test_ineligible_figure_exposes_reason_and_is_not_selectable() -> None:
    projected = classify_source_figure(
        _figure(SourceFigureDecision.REJECTED, "figure_exceeds_byte_limit"),
        already_used=False,
        not_selected=False,
    )

    assert projected.status == "ineligible"
    assert projected.selectable is False
    assert projected.exclusion_reason == "Le fichier dépasse la taille maximale autorisée."


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        (
            SourceMediaReasonCode.RELATED_CONTENT_CARD.value,
            "Image écartée automatiquement : vignette d'un article lié. "
            "Le fichier n'a pas été téléchargé.",
        ),
        (
            SourceMediaReasonCode.NAVIGATION_LANDMARK.value,
            "Image écartée automatiquement : probable élément de navigation. "
            "Le fichier n'a pas été téléchargé.",
        ),
        (
            SourceMediaReasonCode.BOILERPLATE_PATTERN.value,
            "Image écartée automatiquement : élément répétitif du gabarit de page. "
            "Le fichier n'a pas été téléchargé.",
        ),
        (
            SourceMediaReasonCode.DECORATIVE_ASSET.value,
            "Image écartée automatiquement : élément décoratif de la page. "
            "Le fichier n'a pas été téléchargé.",
        ),
        (
            SourceMediaReasonCode.TRACKING_PIXEL.value,
            "Image écartée automatiquement : probable pixel de suivi. "
            "Le fichier n'a pas été téléchargé.",
        ),
        (
            SourceMediaReasonCode.MISSING_SOURCE_URL.value,
            "Image écartée automatiquement : aucune adresse source exploitable. "
            "Le fichier n'a pas été téléchargé.",
        ),
    ],
)
def test_pre_exclusion_reasons_report_an_explicit_message(reason: str, message: str) -> None:
    projected = classify_source_figure(
        _figure(SourceFigureDecision.REJECTED, reason),
        already_used=False,
        not_selected=False,
    )

    assert projected.status == "ineligible"
    assert projected.selectable is False
    assert projected.exclusion_reason == message


def test_unknown_rejection_reason_keeps_the_generic_fallback_message() -> None:
    projected = classify_source_figure(
        _figure(SourceFigureDecision.REJECTED, "unmapped_rejection_reason"),
        already_used=False,
        not_selected=False,
    )

    assert projected.status == "ineligible"
    assert projected.selectable is False
    assert projected.exclusion_reason == "Les validations archivées n'autorisent pas cette figure."


@pytest.mark.asyncio
async def test_catalog_prioritizes_selectable_archived_figures_before_pagination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_id = str(uuid4())

    def item(
        name: str, *, status: str, selectable: bool, archived: bool
    ) -> EditorialFigureCatalogItem:
        return EditorialFigureCatalogItem(
            figure_id=str(uuid4()),
            original_name=name,
            original_caption=None,
            alt_text=None,
            source=FigureCatalogSource(source_id=source_id, title="Synthetic source", url=None),
            page=None,
            section=None,
            context_before=None,
            context_after=None,
            width=320 if archived else None,
            height=180 if archived else None,
            mime_type="image/png" if archived else None,
            status=status,
            selectable=selectable,
            exclusion_reason=None,
            already_used=status == "already_integrated",
            _source_figure_id=uuid4(),
            _source_document_id=UUID(source_id),
            _blob_id=uuid4() if archived else None,
            _sha256="a" * 64 if archived else None,
            _byte_size=1024 if archived else None,
            _run_id=uuid4(),
        )

    old_order = (
        item("ineligible first", status="ineligible", selectable=False, archived=False),
        item("unavailable second", status="file_unavailable", selectable=False, archived=False),
        item("available without archive", status="available", selectable=False, archived=False),
        item("available archived first", status="available", selectable=True, archived=True),
        item("ineligible with metadata", status="ineligible", selectable=False, archived=True),
        item("not selected archived", status="not_selected", selectable=True, archived=True),
        item("already integrated", status="already_integrated", selectable=False, archived=True),
        item("available archived second", status="available", selectable=True, archived=True),
        item("ineligible last", status="ineligible", selectable=False, archived=False),
    )
    service = EditorialFigureCatalogService(
        uow_factory=cast(UnitOfWorkFactory, object()),
        artifact_store=cast(ProductionArtifactStore, object()),
    )

    async def current_catalog(
        _subject_id: UUID, *, use_cache: bool = True
    ) -> tuple[EditorialFigureCatalogItem, ...]:
        assert use_cache
        assert _subject_id == subject_id
        return old_order

    monkeypatch.setattr(service, "_load_current", current_catalog)
    monkeypatch.setattr(
        editorial_workspace_api, "_figure_catalog_service", lambda _request: service
    )
    app = FastAPI()
    app.include_router(editorial_workspace_api.router)
    subject_id = uuid4()
    path = f"/api/subjects/{subject_id}/editor/figures"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        page_responses = []
        for offset in (0, 2, 4, 6, 8):
            response = await client.get(path, params={"offset": offset, "limit": 2})
            assert response.status_code == 200, response.json()
            page_responses.append(response.json())
        ineligible_response = await client.get(
            path, params={"status": "ineligible", "offset": 1, "limit": 1}
        )
        assert ineligible_response.status_code == 200, ineligible_response.json()

    assert [entry["original_name"] for page in page_responses for entry in page["items"]] == [
        "available archived first",
        "not selected archived",
        "available archived second",
        "available without archive",
        "ineligible first",
        "unavailable second",
        "ineligible with metadata",
        "already integrated",
        "ineligible last",
    ]
    assert [(page["total"], page["available_count"]) for page in page_responses] == [(9, 3)] * 5
    assert [(page["offset"], page["limit"]) for page in page_responses] == [
        (0, 2),
        (2, 2),
        (4, 2),
        (6, 2),
        (8, 2),
    ]

    assert ineligible_response.json()["total"] == 3
    assert ineligible_response.json()["available_count"] == 0
    assert [entry["original_name"] for entry in ineligible_response.json()["items"]] == [
        "ineligible with metadata"
    ]


def test_pending_figure_is_never_selectable() -> None:
    projected = classify_source_figure(
        _figure(SourceFigureDecision.PENDING, "image_not_in_local_archive"),
        already_used=False,
        not_selected=False,
    )

    assert projected.status == "file_unavailable"
    assert projected.selectable is False


@pytest.mark.asyncio
async def test_thumbnail_route_serves_fixed_safe_svg_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hostile = (
        b'<svg xmlns="http://www.w3.org/2000/svg" '
        b'xmlns:xlink="http://www.w3.org/1999/xlink" width="120" height="80" '
        b"onload=\"fetch('https://attacker.example/load')\">"
        b"<script>fetch('https://attacker.example/script')</script>"
        b'<image href="https://attacker.example/image.png"/>'
        b'<image xlink:href="file:///etc/passwd"/>'
        b'<use href="https://attacker.example/use.svg#x"/>'
        b"<foreignObject><div>unsafe</div></foreignObject>"
        b'<style>@import url("https://attacker.example/style.css");'
        b"rect{fill:url(data:text/css,unsafe)}</style>"
        b'<rect style="fill:url(https://attacker.example/paint.svg#x)" '
        b'width="120" height="80" fill="#123456"/>'
        b"</svg>"
    )

    app, path = _thumbnail_route_app(monkeypatch, hostile, "image/svg+xml")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        response = await client.get(path)

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/svg+xml; charset=utf-8"
    assert response.headers["content-security-policy"] == (
        "default-src 'none'; style-src 'none'; sandbox"
    )
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, no-store"
    body = response.content.lower()
    for forbidden in (
        b"script",
        b"onload",
        b"attacker.example",
        b"file:",
        b"foreignobject",
        b"xlink",
        b"href",
        b"@import",
        b"url(",
        b"data:",
    ):
        assert forbidden not in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hostile",
    [
        b"<!DOCTYPE svg [<!ENTITY x SYSTEM 'file:///etc/passwd'>]>"
        b"<svg xmlns='http://www.w3.org/2000/svg'><text>&x;</text></svg>",
        b"<!DOCTYPE svg [<!ENTITY a '1234567890'><!ENTITY b '&a;&a;&a;&a;&a;&a;&a;&a;'>"
        b"<!ENTITY c '&b;&b;&b;&b;&b;&b;&b;&b;'>]><svg>&c;</svg>",
    ],
)
async def test_thumbnail_route_never_returns_xml_entities(
    monkeypatch: pytest.MonkeyPatch, hostile: bytes
) -> None:
    app, path = _thumbnail_route_app(monkeypatch, hostile, "image/svg+xml")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        response = await client.get(path)

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "figure_thumbnail_unavailable"
    assert b"file:///etc/passwd" not in response.content
    assert b"1234567890" not in response.content


def test_raster_response_keeps_archived_bytes_and_uses_fixed_mime() -> None:
    content = _png(640, 360)

    prepared = prepare_figure_content(content, "image/png")

    assert prepared.content == content
    assert prepared.media_type == "image/png"
    assert prepared.content_security_policy == "default-src 'none'"


def test_unsupported_raster_mime_is_rejected() -> None:
    with pytest.raises(FigureThumbnailError):
        prepare_figure_content(b"<html>unsafe</html>", "text/html")


def _cached_catalog() -> _CachedFigureCatalog:
    item = EditorialFigureCatalogItem(
        figure_id=str(uuid4()),
        original_name="Synthetic figure",
        original_caption=None,
        alt_text=None,
        source=FigureCatalogSource(source_id=str(uuid4()), title=None, url=None),
        page=None,
        section=None,
        context_before=None,
        context_after=None,
        width=320,
        height=180,
        mime_type="image/png",
        status="available",
        selectable=True,
        exclusion_reason=None,
        already_used=False,
        _source_figure_id=uuid4(),
        _source_document_id=uuid4(),
        _blob_id=uuid4(),
        _sha256="0" * 64,
        _byte_size=128,
        _run_id=uuid4(),
    )
    return _CachedFigureCatalog(
        items=(item,),
        access_extraction=SimpleNamespace(sources=()),  # type: ignore[arg-type]
        effective_tlp=TLP.AMBER,
    )


def test_catalog_cache_is_lru_bounded_and_expires_within_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 0.0
    monkeypatch.setattr(editorial_figure_catalog_module, "monotonic", lambda: now)
    cache = EditorialFigureCatalogCache()
    keys = [(uuid4(), uuid4(), str(index)) for index in range(65)]
    value = _cached_catalog()

    for key in keys:
        cache.put(key, value)

    assert cache.get(keys[0]) is None
    assert cache.get(keys[-1]) == value
    now = 31.0
    assert cache.get(keys[-1]) is None


def test_thumbnail_cache_uses_content_hash_and_requested_size() -> None:
    cache = FigureThumbnailCache()
    prepared = prepare_figure_content(_png(10, 10), "image/png")

    cache.put("a" * 64, 320, "image/png", prepared)

    assert cache.get("a" * 64, 320, "image/png") == prepared
    assert cache.get("a" * 64, 1024, "image/png") is None
