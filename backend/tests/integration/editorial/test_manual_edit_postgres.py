from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx
import pytest
from fastapi import FastAPI

from cti_app.api import editorial_workspace as editorial_workspace_api
from cti_app.api import main as api_main
from cti_app.api.main import create_app
from cti_app.application.blob_storage import BlobStore
from cti_app.application.blobs import BlobCatalogService
from cti_app.application.persistence import UnitOfWorkFactory
from cti_app.application.production_artifact_store import ProductionArtifactStore
from cti_app.config import Settings
from cti_app.domain.blobs import BlobDescriptor, BlobRecord
from cti_app.domain.classification import TLP
from cti_app.domain.editorial_proposal import EditorialProposalOrigin, EditorialProposalState
from cti_app.domain.entities import SourceDocument
from cti_app.domain.production import (
    ProductionArtifact,
    ProductionArtifactStage,
    ProductionArtifactStatus,
)
from cti_app.domain.production_extraction import production_extraction_to_json
from cti_app.domain.production_synthesis import production_synthesis_to_json
from cti_app.domain.publication_kind import PublicationKind
from tests.integration.editorial.acceptance_support import seed_acceptance_workspace
from tests.integration.editorial.test_proposal_adoption_postgres import _seed
from tests.test_publication_kind_resolution import _brief_v8_payload

pytestmark = pytest.mark.integration

_CANONICAL_BUCKET = "production-artifacts-canonical"


class _SessionIdentity:
    async def current(self) -> SimpleNamespace:
        return SimpleNamespace(actor_id="dev-analyst")


class _NoModelCalls:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        def unexpected_call(*_args: Any, **_kwargs: Any) -> None:
            self.calls.append(name)
            raise AssertionError("Manual editorial edits must not call the model gateway")

        return unexpected_call


async def _ready_for_production_route(
    uow_factory: UnitOfWorkFactory,
    *,
    article_base: bool = False,
    duplicate_paragraphs: bool = False,
) -> tuple[Any, FastAPI, _NoModelCalls]:
    # `_seed` intentionally does not persist these production inputs. Add the
    # rows needed by the real policy adapter and use IDs returned by the blob
    # catalog because this integration database is shared between test sessions.
    seeded = await _seed(
        uow_factory,
        proposal_count=0,
        seed_discovery_lineage=True,
        article_base=article_base,
        duplicate_paragraphs=duplicate_paragraphs,
    )
    extraction_bytes = ProductionArtifactStore.canonical_json_bytes(
        production_extraction_to_json(seeded.extraction)
    )
    extraction_sha256 = hashlib.sha256(extraction_bytes).hexdigest()
    extraction_blob = BlobRecord(
        descriptor=BlobDescriptor(
            extraction_sha256,
            len(extraction_bytes),
            "application/json",
            _CANONICAL_BUCKET,
        )
    )
    source_bytes = b"synthetic manual-edit integration source"
    source_sha256 = hashlib.sha256(source_bytes).hexdigest()
    source_blob = BlobRecord(
        descriptor=BlobDescriptor(
            source_sha256,
            len(source_bytes),
            "text/plain",
            "source-documents",
        )
    )
    publication_bytes = ProductionArtifactStore.canonical_json_bytes(_brief_v8_payload())
    publication_sha256 = hashlib.sha256(publication_bytes).hexdigest()
    publication_blob = BlobRecord(
        descriptor=BlobDescriptor(
            publication_sha256,
            len(publication_bytes),
            "application/json",
            _CANONICAL_BUCKET,
        )
    )
    seeded.blob_store.seed(extraction_blob.descriptor, extraction_bytes)
    seeded.blob_store.seed(source_blob.descriptor, source_bytes)
    seeded.blob_store.seed(publication_blob.descriptor, publication_bytes)
    async with uow_factory() as uow:
        stored_extraction_blob = await uow.blobs.add_if_absent(extraction_blob)
        stored_source_blob = await uow.blobs.add_if_absent(source_blob)
        stored_publication_blob = await uow.blobs.add_if_absent(publication_blob)
        await uow.production_artifacts.append(
            ProductionArtifact(
                production_run_id=seeded.run.id,
                subject_id=seeded.subject.id,
                stage=ProductionArtifactStage.EXTRACTION,
                version=1,
                input_hash=seeded.production_input.input_hash,
                canonical_blob_id=stored_extraction_blob.id,
            )
        )
        await uow.production_input_snapshots.add(seeded.production_input)
        await uow.source_documents.add(
            SourceDocument(
                id=seeded.extraction.sources[0].source_document_id,
                subject_id=seeded.subject.id,
                blob_id=stored_source_blob.id,
                original_name="synthetic-report.txt",
                origin="synthetic integration fixture",
                acquired_at=datetime.now(UTC),
                license_restriction=None,
                tlp=TLP.AMBER,
                do_not_submit=False,
                external_llm_allowed=True,
            )
        )
        await uow.production_artifacts.append(
            ProductionArtifact(
                production_run_id=seeded.run.id,
                subject_id=seeded.subject.id,
                stage=ProductionArtifactStage.PUBLICATION,
                version=1,
                status=ProductionArtifactStatus.VERIFIED,
                input_hash=hashlib.sha256(f"{seeded.base_artifact.id}:none".encode()).hexdigest(),
                canonical_blob_id=stored_publication_blob.id,
                metadata={
                    "input_artifacts": {
                        "synthesis_artifact_id": str(seeded.base_artifact.id),
                        "editorial_enrichment_artifact_id": None,
                    }
                },
            )
        )
        await uow.commit()

    blob_store = cast(BlobStore, seeded.blob_store)
    app = create_app()
    app.state.uow_factory = uow_factory
    app.state.blob_store = blob_store
    app.state.production_artifact_store = ProductionArtifactStore(
        BlobCatalogService(blob_store, uow_factory)
    )
    model_gateway = _NoModelCalls()
    app.state.model_gateway = model_gateway
    app.state.publication_render_service = object()
    from cti_app.application.identity import LocalIdentityProvider

    app.state.identity_provider = LocalIdentityProvider("dev-analyst")
    return seeded, app, model_gateway


async def _snapshot(client: httpx.AsyncClient, subject_id: UUID) -> dict[str, Any]:
    response = await client.get(f"/api/subjects/{subject_id}/editor/snapshot")
    assert response.status_code == 200, response.text
    return cast(dict[str, Any], response.json())


def _manual_path(subject_id: UUID, occurrence_id: UUID) -> str:
    return f"/api/subjects/{subject_id}/editor/blocks/{occurrence_id}/manual-edit"


def _manual_insert_path(subject_id: UUID, occurrence_id: UUID) -> str:
    return f"/api/subjects/{subject_id}/editor/blocks/{occurrence_id}/insert-paragraph"


def _manual_delete_path(subject_id: UUID, occurrence_id: UUID) -> str:
    return f"/api/subjects/{subject_id}/editor/blocks/{occurrence_id}/delete-paragraph"


def _text_style_path(subject_id: UUID, occurrence_id: UUID) -> str:
    return f"/api/subjects/{subject_id}/editor/blocks/{occurrence_id}/text-style"


@pytest.mark.asyncio
async def test_manual_edit_real_route_persists_replays_and_refuses_unsupported_values(
    uow_factory: UnitOfWorkFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        api_main,
        "get_settings",
        lambda: Settings(
            _env_file=None,
            app_env="development",
            api_bind_host="127.0.0.1",
        ),
    )
    seeded, app, model_gateway = await _ready_for_production_route(uow_factory)
    monkeypatch.setattr(
        editorial_workspace_api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=True),
    )
    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        snapshot = await _snapshot(client, seeded.subject.id)
        assert snapshot["publication_kind"] == "brief"
        assert snapshot["capabilities"]["manual_edit"] is True
        title = next(block for block in snapshot["blocks"] if block["kind"] == "title")
        path = _manual_path(seeded.subject.id, UUID(title["block_id"]))
        no_op = await client.post(
            path,
            headers={"Idempotency-Key": f"manual-{uuid4().hex}"},
            json={
                "snapshot_id": snapshot["snapshot_id"],
                "operation": "rewrite_title",
                "text": title["text"],
            },
        )
        assert no_op.status_code == 422
        assert no_op.json()["detail"]["code"] == "manual_edit_no_change"
        idempotency_key = f"manual-{uuid4().hex}"
        response = await client.post(
            path,
            headers={"Idempotency-Key": idempotency_key},
            json={
                "snapshot_id": snapshot["snapshot_id"],
                "operation": "rewrite_title",
                "text": "[Synthetic actor] Synthetic report, revised for clarity",
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["artifact_version"] == 2
        assert response.json()["impact_state"] == "pending"
        replay = await client.post(
            path,
            headers={"Idempotency-Key": idempotency_key},
            json={
                "snapshot_id": snapshot["snapshot_id"],
                "operation": "rewrite_title",
                "text": "[Synthetic actor] Synthetic report, revised for clarity",
            },
        )
        assert replay.status_code == 200, replay.text
        assert replay.json() == response.json()
        stale = await client.post(
            path,
            headers={"Idempotency-Key": f"manual-{uuid4().hex}"},
            json={
                "snapshot_id": snapshot["snapshot_id"],
                "operation": "rewrite_title",
                "text": "[Synthetic actor] Stale revision",
            },
        )
        assert stale.status_code == 409
        assert stale.json()["detail"]["code"] == "manual_edit_stale"

        async with uow_factory() as uow:
            accepted_proposal = await uow.editorial_proposals.get_for_occurrence(
                seeded.subject.id,
                UUID(title["block_id"]),
                UUID(response.json()["id"]),
            )
        assert accepted_proposal is not None
        assert accepted_proposal.origin is EditorialProposalOrigin.MANUAL_PATCH
        assert accepted_proposal.actor_id == uuid5(NAMESPACE_URL, "autowork-actor:dev-analyst")
        assert accepted_proposal.thread_id is None
        assert accepted_proposal.model_run_id is None
        assert accepted_proposal.model_turn_id is None

        refreshed = await _snapshot(client, seeded.subject.id)
        lead = next(block for block in refreshed["blocks"] if block["kind"] == "lead_paragraph")
        unsupported = await client.post(
            _manual_path(seeded.subject.id, UUID(lead["block_id"])),
            headers={"Idempotency-Key": f"manual-{uuid4().hex}"},
            json={
                "snapshot_id": refreshed["snapshot_id"],
                "operation": "rewrite_paragraph",
                "text": "The attacker used 203.0.113.17 as its C2 server.",
            },
        )

    assert unsupported.status_code == 422
    assert unsupported.json()["detail"]["code"] == "manual_edit_new_fact_unadmitted"
    assert "Cette nouvelle valeur technique" in unsupported.json()["detail"]["message"]
    assert model_gateway.calls == []


@pytest.mark.asyncio
async def test_manual_edit_rewrites_one_paragraph_of_a_multi_paragraph_section(
    uow_factory: UnitOfWorkFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Regression for M23 R2 defect D2: the typed target used to be built on a
    # payload reduced to the selected occurrence, so a paragraph in a section
    # with several paragraphs carried a one-paragraph section hash as
    # `parent_id` and the adoption writer refused it (503 manual_edit_unavailable
    # through the route). The acceptance must bump exactly one synthesis version
    # and leave every other paragraph byte-identical.
    monkeypatch.setattr(
        api_main,
        "get_settings",
        lambda: Settings(
            _env_file=None,
            app_env="development",
            api_bind_host="127.0.0.1",
        ),
    )
    seeded, app, model_gateway = await _ready_for_production_route(uow_factory, article_base=True)
    monkeypatch.setattr(
        editorial_workspace_api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=True),
    )
    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)
    revised_text = "Arsenal : Synthetic tool, reworded for the integration oracle."
    before_payload = production_synthesis_to_json(seeded.synthesis)
    assert len(before_payload["sections"][0]["paragraphs"]) == 3

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        snapshot = await _snapshot(client, seeded.subject.id)
        paragraphs = [block for block in snapshot["blocks"] if block["kind"] == "paragraph"]
        assert [block["position"] for block in paragraphs] == [0, 1, 2]
        target = paragraphs[1]
        assert target["allowed_operations"] == [
            "rewrite_paragraph",
            "delete_paragraph",
            "set_text_style",
            "insert_paragraph",
        ]
        response = await client.post(
            _manual_path(seeded.subject.id, UUID(target["block_id"])),
            headers={"Idempotency-Key": f"manual-{uuid4().hex}"},
            json={
                "snapshot_id": snapshot["snapshot_id"],
                "operation": "rewrite_paragraph",
                "text": revised_text,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "accepted"
        assert response.json()["artifact_version"] == 2
        refreshed = await _snapshot(client, seeded.subject.id)
        persisted = next(
            block for block in refreshed["blocks"] if block["block_id"] == target["block_id"]
        )
        assert persisted["text"] == revised_text

    async with uow_factory() as uow:
        artifacts = list(await uow.production_artifacts.list_for_run(seeded.run.id))
        current = await uow.production_artifacts.get_current_for_revision(
            seeded.run.id, ProductionArtifactStage.SYNTHESIS.value
        )
    synthesis_versions = sorted(
        artifact.version
        for artifact in artifacts
        if artifact.stage is ProductionArtifactStage.SYNTHESIS
    )
    assert synthesis_versions == [1, 2]
    assert current is not None and current.version == 2
    assert current.canonical_blob_id is not None
    revised_payload = await app.state.production_artifact_store.read_json(current.canonical_blob_id)

    assert revised_payload["sections"][0]["paragraphs"][1]["text"] == revised_text
    for index in (0, 2):
        assert (
            revised_payload["sections"][0]["paragraphs"][index]
            == before_payload["sections"][0]["paragraphs"][index]
        )
    assert revised_payload["lead"] == before_payload["lead"]
    assert revised_payload["title"] == before_payload["title"]
    assert model_gateway.calls == []


@pytest.mark.asyncio
async def test_manual_insert_paragraph_route_adopts_history_and_advances_registry(
    uow_factory: UnitOfWorkFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        api_main,
        "get_settings",
        lambda: Settings(
            _env_file=None,
            app_env="development",
            api_bind_host="127.0.0.1",
        ),
    )
    seeded, app, model_gateway = await _ready_for_production_route(uow_factory, article_base=True)
    monkeypatch.setattr(
        editorial_workspace_api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=True),
    )
    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)
    before_payload = production_synthesis_to_json(seeded.synthesis)
    original_paragraphs = before_payload["sections"][0]["paragraphs"]
    assert len(original_paragraphs) == 3
    inserted_text = f"{original_paragraphs[1]['text']} As described in the source."

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        snapshot = await _snapshot(client, seeded.subject.id)
        paragraphs = [block for block in snapshot["blocks"] if block["kind"] == "paragraph"]
        assert [block["position"] for block in paragraphs] == [0, 1, 2]
        target = paragraphs[1]
        assert "insert_paragraph" in target["allowed_operations"]
        assert target["evidence_refs"]
        original_occurrence_ids = {block["block_id"] for block in snapshot["blocks"]}
        selected_refs = [
            {
                key: target["evidence_refs"][0][key]
                for key in ("source_document_id", "kind", "evidence_key")
            }
        ]
        response = await client.post(
            _manual_insert_path(seeded.subject.id, UUID(target["block_id"])),
            headers={"Idempotency-Key": f"manual-insert-{uuid4().hex}"},
            json={
                "snapshot_id": snapshot["snapshot_id"],
                "position": "after",
                "text": inserted_text,
                "evidence_refs": selected_refs,
            },
        )
        assert response.status_code == 200, response.text
        accepted = response.json()
        assert accepted["state"] == "accepted"
        assert accepted["artifact_version"] == 2

        refreshed = await _snapshot(client, seeded.subject.id)
        refreshed_paragraphs = [
            block for block in refreshed["blocks"] if block["kind"] == "paragraph"
        ]
        inserted = next(block for block in refreshed_paragraphs if block["text"] == inserted_text)
        assert inserted["position"] == 2
        assert [
            {key: reference[key] for key in ("source_document_id", "kind", "evidence_key")}
            for reference in inserted["evidence_refs"]
        ] == selected_refs
        assert original_occurrence_ids <= {block["block_id"] for block in refreshed["blocks"]}

        history = await client.get(
            f"/api/subjects/{seeded.subject.id}/editor/history",
            params={"block_id": target["block_id"]},
        )
        assert history.status_code == 200, history.text
        assert any(
            item["proposal_id"] == accepted["id"]
            and item["operation"] == "insert_paragraph"
            and item["state"] == EditorialProposalState.ACCEPTED.value
            for item in history.json()["items"]
        )

    async with uow_factory() as uow:
        artifacts = list(await uow.production_artifacts.list_for_run(seeded.run.id))
        current = await uow.production_artifacts.get_current_for_revision(
            seeded.run.id, ProductionArtifactStage.SYNTHESIS.value
        )
        stored_proposal = await uow.editorial_proposals.get_for_occurrence(
            seeded.subject.id, UUID(target["block_id"]), UUID(accepted["id"])
        )
    assert stored_proposal is not None
    assert stored_proposal.operation == "insert_paragraph"
    assert stored_proposal.state is EditorialProposalState.ACCEPTED
    assert sorted(
        artifact.version
        for artifact in artifacts
        if artifact.stage is ProductionArtifactStage.SYNTHESIS
    ) == [1, 2]
    assert current is not None and current.version == 2 and current.canonical_blob_id is not None
    revised_payload = await app.state.production_artifact_store.read_json(current.canonical_blob_id)
    revised_paragraphs = revised_payload["sections"][0]["paragraphs"]
    assert revised_paragraphs[2]["text"] == inserted_text
    assert revised_paragraphs[2]["evidence_refs"] == selected_refs
    assert [revised_paragraphs[index] for index in (0, 1, 3)] == original_paragraphs
    assert revised_payload["lead"] == before_payload["lead"]
    assert revised_payload["title"] == before_payload["title"]
    assert model_gateway.calls == []


@pytest.mark.asyncio
async def test_manual_insert_then_delete_restores_synthesis_history_and_registry_ids(
    uow_factory: UnitOfWorkFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        api_main,
        "get_settings",
        lambda: Settings(
            _env_file=None,
            app_env="development",
            api_bind_host="127.0.0.1",
        ),
    )
    seeded, app, model_gateway = await _ready_for_production_route(uow_factory, article_base=True)
    monkeypatch.setattr(
        editorial_workspace_api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=True),
    )
    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)
    before_payload = production_synthesis_to_json(seeded.synthesis)
    original_paragraphs = before_payload["sections"][0]["paragraphs"]
    original_occurrence_ids: set[str]
    inserted_text = f"{original_paragraphs[1]['text']} Added for a reversible edit."

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        initial = await _snapshot(client, seeded.subject.id)
        original_occurrence_ids = {block["block_id"] for block in initial["blocks"]}
        paragraphs = [block for block in initial["blocks"] if block["kind"] == "paragraph"]
        target = paragraphs[1]
        assert "insert_paragraph" in target["allowed_operations"]
        selected_refs = [
            {
                key: target["evidence_refs"][0][key]
                for key in ("source_document_id", "kind", "evidence_key")
            }
        ]
        inserted_response = await client.post(
            _manual_insert_path(seeded.subject.id, UUID(target["block_id"])),
            headers={"Idempotency-Key": f"manual-insert-{uuid4().hex}"},
            json={
                "snapshot_id": initial["snapshot_id"],
                "position": "after",
                "text": inserted_text,
                "evidence_refs": selected_refs,
            },
        )
        assert inserted_response.status_code == 200, inserted_response.text
        inserted = inserted_response.json()

        with_insert = await _snapshot(client, seeded.subject.id)
        inserted_block = next(
            block for block in with_insert["blocks"] if block["text"] == inserted_text
        )
        assert "delete_paragraph" in inserted_block["allowed_operations"]
        deleted_response = await client.post(
            _manual_delete_path(
                seeded.subject.id,
                UUID(inserted_block["block_id"]),
            ),
            headers={"Idempotency-Key": f"manual-delete-{uuid4().hex}"},
            json={"snapshot_id": with_insert["snapshot_id"]},
        )
        assert deleted_response.status_code == 200, deleted_response.text
        deleted = deleted_response.json()
        assert deleted["state"] == "accepted"
        assert deleted["artifact_version"] == 3

        final_snapshot = await _snapshot(client, seeded.subject.id)
        final_paragraphs = [
            block for block in final_snapshot["blocks"] if block["kind"] == "paragraph"
        ]
        assert [block["text"] for block in final_paragraphs] == [
            paragraph["text"] for paragraph in original_paragraphs
        ]
        assert {block["block_id"] for block in final_snapshot["blocks"]} == (
            original_occurrence_ids
        )

        history = await client.get(
            f"/api/subjects/{seeded.subject.id}/editor/history",
            params={"limit": 100},
        )
        assert history.status_code == 200, history.text
        history_items = history.json()["items"]
        assert any(
            item["proposal_id"] == inserted["id"] and item["operation"] == "insert_paragraph"
            for item in history_items
        )
        assert any(
            item["proposal_id"] == deleted["id"]
            and item["operation"] == "delete_paragraph"
            and item["operation_label"] == "Suppression de paragraphe"
            for item in history_items
        )

    async with uow_factory() as uow:
        current = await uow.production_artifacts.get_current_for_revision(
            seeded.run.id, ProductionArtifactStage.SYNTHESIS.value
        )
        stored_delete = await uow.editorial_proposals.get_for_occurrence(
            seeded.subject.id,
            UUID(inserted_block["block_id"]),
            UUID(deleted["id"]),
        )
    assert stored_delete is not None
    assert stored_delete.operation == "delete_paragraph"
    assert stored_delete.state is EditorialProposalState.ACCEPTED
    assert current is not None and current.version == 3 and current.canonical_blob_id is not None
    revised_payload = await app.state.production_artifact_store.read_json(current.canonical_blob_id)
    assert revised_payload["sections"][0]["paragraphs"] == original_paragraphs
    assert model_gateway.calls == []


@pytest.mark.asyncio
async def test_manual_text_style_route_versions_enrichment_and_preserves_synthesis(
    uow_factory: UnitOfWorkFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = await seed_acceptance_workspace(
        uow_factory, monkeypatch, publication_kind=PublicationKind.ARTICLE
    )
    seeded, app, model_gateway = seed.seeded, seed.app, seed.model_gateway
    synthesis_before = production_synthesis_to_json(seed.synthesis)
    seeded_workspace_snapshot = cast(
        dict[str, Any], await seed.workspace_service.snapshot(seeded.subject.id)
    )
    base_enrichment_version = int(seeded_workspace_snapshot["enrichment_version"])
    initial_snapshot: dict[str, Any] | None = None
    accepted_ids: list[str] = []

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        initial_snapshot = await _snapshot(client, seeded.subject.id)
        assert initial_snapshot["snapshot_id"] == seeded_workspace_snapshot["snapshot_id"]
        target = next(
            block
            for block in initial_snapshot["blocks"]
            if block["kind"] == "paragraph" and "set_text_style" in block["allowed_operations"]
        )
        term = str(target["text"]).split()[0]
        occurrence_id = UUID(target["block_id"])
        style_url = _text_style_path(seeded.subject.id, occurrence_id)
        client_key = f"manual-style-{uuid4().hex}"
        request_body = {
            "snapshot_id": initial_snapshot["snapshot_id"],
            "term": term,
            "role": "actor",
        }
        first = await client.post(
            style_url,
            headers={"Idempotency-Key": client_key},
            json=request_body,
        )
        assert first.status_code == 200, first.text
        first_result = first.json()
        accepted_ids.append(first_result["id"])
        assert first_result["artifact_version"] == base_enrichment_version + 1

        # Replaying the same request/key returns the accepted result without a
        # second enrichment version.
        replay = await client.post(
            style_url,
            headers={"Idempotency-Key": client_key},
            json=request_body,
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["id"] == first_result["id"]
        assert replay.json()["artifact_version"] == first_result["artifact_version"]

        actor_snapshot = await _snapshot(client, seeded.subject.id)
        actor_block = next(
            block for block in actor_snapshot["blocks"] if block["block_id"] == str(occurrence_id)
        )
        assert any(
            span["role"] == "actor" and span["text"] == term and span.get("forced") is True
            for span in actor_block["semantic_spans"]
        )

        stale = await client.post(
            style_url,
            headers={"Idempotency-Key": f"manual-style-stale-{uuid4().hex}"},
            json=request_body,
        )
        assert stale.status_code == 409
        assert stale.json()["detail"]["code"] == "editorial_text_style_snapshot_stale"

        invalid_term = await client.post(
            style_url,
            headers={"Idempotency-Key": f"manual-style-term-{uuid4().hex}"},
            json={
                "snapshot_id": first_result["snapshot_id"],
                "term": "absent-literal",
                "role": "actor",
            },
        )
        assert invalid_term.status_code == 422
        assert invalid_term.json()["detail"]["code"] == "editorial_text_style_term_missing"
        invalid_occurrence = await client.post(
            style_url,
            headers={"Idempotency-Key": f"manual-style-index-{uuid4().hex}"},
            json={
                "snapshot_id": first_result["snapshot_id"],
                "term": term,
                "occurrence_index": 99,
                "role": "actor",
            },
        )
        assert invalid_occurrence.status_code == 422
        assert (
            invalid_occurrence.json()["detail"]["code"] == "editorial_text_style_occurrence_invalid"
        )
        invalid_role = await client.post(
            style_url,
            headers={"Idempotency-Key": f"manual-style-role-{uuid4().hex}"},
            json={"snapshot_id": first_result["snapshot_id"], "term": term, "role": "ioc"},
        )
        assert invalid_role.status_code == 422
        assert invalid_role.json()["detail"]["code"] == "editorial_text_style_role_forbidden"

        second_snapshot = await _snapshot(client, seeded.subject.id)
        second = await client.post(
            style_url,
            headers={"Idempotency-Key": f"manual-style-change-{uuid4().hex}"},
            json={
                "snapshot_id": second_snapshot["snapshot_id"],
                "term": term,
                "role": "malware",
            },
        )
        assert second.status_code == 200, second.text
        second_result = second.json()
        accepted_ids.append(second_result["id"])
        assert second_result["artifact_version"] == first_result["artifact_version"] + 1

        malware_snapshot = await _snapshot(client, seeded.subject.id)
        malware_block = next(
            block for block in malware_snapshot["blocks"] if block["block_id"] == str(occurrence_id)
        )
        assert any(
            span["role"] == "malware" and span["text"] == term and span.get("forced") is True
            for span in malware_block["semantic_spans"]
        )
        third = await client.post(
            style_url,
            headers={"Idempotency-Key": f"manual-style-remove-{uuid4().hex}"},
            json={
                "snapshot_id": malware_snapshot["snapshot_id"],
                "term": term,
                "role": None,
            },
        )
        assert third.status_code == 200, third.text
        third_result = third.json()
        accepted_ids.append(third_result["id"])
        assert third_result["artifact_version"] == second_result["artifact_version"] + 1

        history = await client.get(
            f"/api/subjects/{seeded.subject.id}/editor/history",
            params={"block_id": str(occurrence_id)},
        )
        assert history.status_code == 200, history.text
        style_history = [
            item for item in history.json()["items"] if item["proposal_id"] in accepted_ids
        ]
        assert len(style_history) == 3
        assert all(item["operation"] == "set_text_style" for item in style_history)
        assert all(
            item["operation_label"] == "Correction de mise en forme" for item in style_history
        )

        final_snapshot = await _snapshot(client, seeded.subject.id)

    async with uow_factory() as uow:
        artifacts = list(await uow.production_artifacts.list_for_run(seeded.run.id))
        current_enrichment = await uow.production_artifacts.get_current_for_revision(
            seeded.run.id, ProductionArtifactStage.EDITORIAL_ENRICHMENT.value
        )
        current_synthesis = await uow.production_artifacts.get_current_for_revision(
            seeded.run.id, ProductionArtifactStage.SYNTHESIS.value
        )
        current_publication = await uow.production_artifacts.get_current_for_revision(
            seeded.run.id, ProductionArtifactStage.PUBLICATION.value
        )
        proposals = [
            await uow.editorial_proposals.get_for_occurrence(
                seeded.subject.id, occurrence_id, UUID(proposal_id)
            )
            for proposal_id in accepted_ids
        ]
    enrichment_versions = sorted(
        artifact.version
        for artifact in artifacts
        if artifact.stage is ProductionArtifactStage.EDITORIAL_ENRICHMENT
    )
    assert enrichment_versions == [1, 2, 3, 4, 5]
    assert (
        current_enrichment is not None and current_enrichment.version == base_enrichment_version + 3
    )
    assert current_enrichment.canonical_blob_id is not None
    final_enrichment = await app.state.production_artifact_store.read_json(
        current_enrichment.canonical_blob_id
    )
    assert final_enrichment["schema_version"] == 12
    assert (
        final_enrichment["enrichment_policy_version"]
        == "editorial-enrichment-v16-text-style-overrides"
    )
    assert len(final_enrichment["text_style_overrides"]) == 1
    assert final_enrichment["text_style_overrides"][0] == {
        "paragraph_anchor": "section:0:paragraph:0001",
        "term": term,
        "occurrence_index": 0,
        "role": None,
    }
    assert all(proposal is not None for proposal in proposals)
    assert all(proposal.operation == "set_text_style" for proposal in proposals if proposal)
    assert current_enrichment.metadata["editorial_adoption"]["actor_id"] == str(
        proposals[-1].actor_id
    )
    tombstone_block = next(
        block for block in final_snapshot["blocks"] if block["block_id"] == str(occurrence_id)
    )
    assert any(
        span["role"] == "text" and span["text"] == term and span.get("forced") is True
        for span in tombstone_block["semantic_spans"]
    )
    assert current_synthesis is not None
    assert initial_snapshot is not None
    assert str(current_synthesis.id) == initial_snapshot["synthesis_artifact_id"]
    assert current_synthesis.version == initial_snapshot["synthesis_version"]
    assert current_synthesis.canonical_blob_id is not None
    synthesis_after = await app.state.production_artifact_store.read_json(
        current_synthesis.canonical_blob_id
    )
    assert synthesis_after == synthesis_before
    assert initial_snapshot is not None
    assert [
        {key: value for key, value in block.items() if key != "semantic_spans"}
        for block in final_snapshot["blocks"]
    ] == [
        {key: value for key, value in block.items() if key != "semantic_spans"}
        for block in initial_snapshot["blocks"]
    ]
    assert final_snapshot["synthesis_artifact_id"] == initial_snapshot["synthesis_artifact_id"]
    assert final_snapshot["synthesis_version"] == initial_snapshot["synthesis_version"]
    assert final_snapshot["enrichment_artifact_id"] != initial_snapshot["enrichment_artifact_id"]
    # Publication invalidation is applied by the asynchronous impact consumer; the
    # snapshot already reports the PDF as outdated through its freshness projection.
    assert current_publication is not None
    assert model_gateway.calls == []


@pytest.mark.asyncio
async def test_manual_edit_concurrent_base_fence_has_one_winner(
    uow_factory: UnitOfWorkFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        api_main,
        "get_settings",
        lambda: Settings(
            _env_file=None,
            app_env="development",
            api_bind_host="127.0.0.1",
        ),
    )
    seeded, app, model_gateway = await _ready_for_production_route(uow_factory)
    monkeypatch.setattr(
        editorial_workspace_api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=True),
    )
    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        snapshot = await _snapshot(client, seeded.subject.id)
        title = next(block for block in snapshot["blocks"] if block["kind"] == "title")
        path = _manual_path(seeded.subject.id, UUID(title["block_id"]))
        base_payload = {
            "snapshot_id": snapshot["snapshot_id"],
            "operation": "rewrite_title",
        }
        first_key = f"manual-{uuid4().hex}"
        second_key = f"manual-{uuid4().hex}"
        assert first_key != second_key
        first, second = await asyncio.gather(
            client.post(
                path,
                headers={"Idempotency-Key": first_key},
                json={**base_payload, "text": "[Synthetic actor] Concurrent revision A"},
            ),
            client.post(
                path,
                headers={"Idempotency-Key": second_key},
                json={**base_payload, "text": "[Synthetic actor] Concurrent revision B"},
            ),
        )

    assert sorted((first.status_code, second.status_code)) == [200, 409]
    winner = first if first.status_code == 200 else second
    stale = first if first.status_code == 409 else second
    assert winner.json()["artifact_version"] == 2
    assert stale.json()["detail"]["code"] == "manual_edit_stale"
    assert "Actualisez" in stale.json()["detail"]["message"]
    assert model_gateway.calls == []


@pytest.mark.asyncio
async def test_manual_edit_rewrites_the_second_of_two_equal_paragraphs_independently(
    uow_factory: UnitOfWorkFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # E04: two equal paragraphs in one section share content id and parent
    # hash. The occurrence ordinal selects the n-th equal paragraph, so each
    # block keeps an independent canonical edit.
    monkeypatch.setattr(
        api_main,
        "get_settings",
        lambda: Settings(
            _env_file=None,
            app_env="development",
            api_bind_host="127.0.0.1",
        ),
    )
    seeded, app, model_gateway = await _ready_for_production_route(
        uow_factory, article_base=True, duplicate_paragraphs=True
    )
    monkeypatch.setattr(
        editorial_workspace_api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=True),
    )
    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)
    before_payload = production_synthesis_to_json(seeded.synthesis)
    assert [item["text"] for item in before_payload["sections"][0]["paragraphs"]] == [
        "Victimologie : Synthetic victims.",
        "Arsenal : Synthetic tool.",
        "Arsenal : Synthetic tool.",
    ]
    second_revision = "Arsenal : Synthetic tool, reworded as the second occurrence."
    first_revision = "Arsenal : Synthetic tool, reworded as the first occurrence."

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        snapshot = await _snapshot(client, seeded.subject.id)
        paragraphs = [block for block in snapshot["blocks"] if block["kind"] == "paragraph"]
        assert [block["position"] for block in paragraphs] == [0, 1, 2]
        first_equal, second_equal = paragraphs[1], paragraphs[2]
        for block in (first_equal, second_equal):
            assert block["allowed_operations"] == [
                "rewrite_paragraph",
                "delete_paragraph",
                "set_text_style",
            ]
            assert block["revision_target"]["legacy_target_id"] is None
        assert first_equal["before_hash"] == second_equal["before_hash"]

        second_response = await client.post(
            _manual_path(seeded.subject.id, UUID(second_equal["block_id"])),
            headers={"Idempotency-Key": f"manual-{uuid4().hex}"},
            json={
                "snapshot_id": snapshot["snapshot_id"],
                "operation": "rewrite_paragraph",
                "text": second_revision,
            },
        )
        assert second_response.status_code == 200, second_response.text
        assert second_response.json()["artifact_version"] == 2
        refreshed = await _snapshot(client, seeded.subject.id)
        first_response = await client.post(
            _manual_path(seeded.subject.id, UUID(first_equal["block_id"])),
            headers={"Idempotency-Key": f"manual-{uuid4().hex}"},
            json={
                "snapshot_id": refreshed["snapshot_id"],
                "operation": "rewrite_paragraph",
                "text": first_revision,
            },
        )
        assert first_response.status_code == 200, first_response.text
        assert first_response.json()["artifact_version"] == 3

    async with uow_factory() as uow:
        artifacts = list(await uow.production_artifacts.list_for_run(seeded.run.id))
        current = await uow.production_artifacts.get_current_for_revision(
            seeded.run.id, ProductionArtifactStage.SYNTHESIS.value
        )
    synthesis_versions = sorted(
        artifact.version
        for artifact in artifacts
        if artifact.stage is ProductionArtifactStage.SYNTHESIS
    )
    assert synthesis_versions == [1, 2, 3]
    assert current is not None and current.version == 3
    assert current.canonical_blob_id is not None
    revised_payload = await app.state.production_artifact_store.read_json(current.canonical_blob_id)
    assert revised_payload["sections"][0]["paragraphs"] == [
        before_payload["sections"][0]["paragraphs"][0],
        {
            "text": first_revision,
            "evidence_refs": before_payload["sections"][0]["paragraphs"][1]["evidence_refs"],
        },
        {
            "text": second_revision,
            "evidence_refs": before_payload["sections"][0]["paragraphs"][2]["evidence_refs"],
        },
    ]
    assert revised_payload["lead"] == before_payload["lead"]
    assert revised_payload["title"] == before_payload["title"]
    assert model_gateway.calls == []


@pytest.mark.asyncio
async def test_stale_equal_paragraph_ordinal_is_a_conflict_without_overwrite(
    uow_factory: UnitOfWorkFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A proposal prepared against the second equal paragraph must not be
    # adopted after a concurrent change of the same artifact: the pin fence
    # refuses it and the concurrent canonical state is preserved.
    from starlette.requests import Request

    from cti_app.application.editorial_proposal_adoption import (
        EditorialProposalAdoptionError,
    )
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch
    from cti_app.domain.production_editorial_revision import (
        TargetedEditorialRevisionOperation,
    )

    monkeypatch.setattr(
        api_main,
        "get_settings",
        lambda: Settings(
            _env_file=None,
            app_env="development",
            api_bind_host="127.0.0.1",
        ),
    )
    seeded, app, model_gateway = await _ready_for_production_route(
        uow_factory, article_base=True, duplicate_paragraphs=True
    )
    monkeypatch.setattr(
        editorial_workspace_api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=True),
    )
    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)
    request = Request({"type": "http", "app": app, "headers": [], "method": "POST", "path": "/"})
    actor_id = uuid5(NAMESPACE_URL, "autowork-actor:dev-analyst")
    concurrent_revision = "Arsenal : Synthetic tool, reworded concurrently."
    stale_revision = "Arsenal : Synthetic tool, reworded by the stale proposal."

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        snapshot = await _snapshot(client, seeded.subject.id)
        paragraphs = [block for block in snapshot["blocks"] if block["kind"] == "paragraph"]
        first_equal, second_equal = paragraphs[1], paragraphs[2]
        proposal = await editorial_workspace_api._manual_proposal_service(
            request
        ).prepare_manual_patch(
            subject_id=seeded.subject.id,
            snapshot_id=UUID(snapshot["snapshot_id"]),
            occurrence_id=UUID(second_equal["block_id"]),
            actor_id=actor_id,
            idempotency_key=f"manual-{uuid4().hex}",
            patch=ManualPatch(
                typed_patch=ManualTextPatch(
                    TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
                    stale_revision,
                )
            ),
        )
        assert proposal.state.value == "proposed"
        concurrent = await client.post(
            _manual_path(seeded.subject.id, UUID(first_equal["block_id"])),
            headers={"Idempotency-Key": f"manual-{uuid4().hex}"},
            json={
                "snapshot_id": snapshot["snapshot_id"],
                "operation": "rewrite_paragraph",
                "text": concurrent_revision,
            },
        )
        assert concurrent.status_code == 200, concurrent.text
        assert concurrent.json()["artifact_version"] == 2

    adoption = editorial_workspace_api._proposal_adoption_service(request)
    with pytest.raises(EditorialProposalAdoptionError) as conflict:
        await adoption.adopt(
            seeded.subject.id,
            UUID(second_equal["block_id"]),
            proposal.id,
            actor_id=actor_id,
            expected_state_version=proposal.state_version,
            patch_sha256=proposal.patch_sha256 or "",
            idempotency_key=f"manual-accept-{uuid4().hex}",
        )
    # The concurrent acceptance marks proposals fenced on changed pins STALE;
    # the adoption then refuses the stale ordinal/proposal without writing.
    assert conflict.value.code == "proposal_state_conflict"

    async with uow_factory() as uow:
        stored = await uow.editorial_proposals.get_for_occurrence(
            seeded.subject.id,
            UUID(second_equal["block_id"]),
            proposal.id,
        )
        current = await uow.production_artifacts.get_current_for_revision(
            seeded.run.id, ProductionArtifactStage.SYNTHESIS.value
        )
    assert stored is not None and stored.state is EditorialProposalState.STALE
    assert current is not None and current.version == 2
    assert current.canonical_blob_id is not None
    revised_payload = await app.state.production_artifact_store.read_json(current.canonical_blob_id)
    assert revised_payload["sections"][0]["paragraphs"][1]["text"] == concurrent_revision
    assert revised_payload["sections"][0]["paragraphs"][2]["text"] == "Arsenal : Synthetic tool."
    assert model_gateway.calls == []
