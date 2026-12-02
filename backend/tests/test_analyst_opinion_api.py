from __future__ import annotations

import hashlib
import json
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError

from cti_app.api.analyst_opinion import (
    OpinionBlockEdit,
    OpinionObservationEdit,
    _raise_opinion_error,
    _raise_opinion_storage_unavailable,
    router,
)
from cti_app.application.analyst_opinion_preview import AnalystOpinionPreviewService
from cti_app.application.analyst_opinion_service import (
    AnalystOpinionService,
    OpinionCompositionSelection,
    OpinionError,
    OpinionErrorCode,
)
from cti_app.application.analyst_publication_service import AnalystPublicationService
from cti_app.application.identity import Identity, IdentityScope
from cti_app.application.production_artifact_store import ProductionReuseStorageUnavailableError
from cti_app.application.publication_augmentation import PublicationAugmentationArtifactService
from cti_app.application.typst_compilation import CompiledTypstDocument
from cti_app.domain.production import (
    ProductionArtifact,
    ProductionArtifactStage,
    ProductionArtifactStatus,
)
from cti_app.domain.production_synthesis import ProductionSynthesisV1
from tests.test_analyst_opinion_service import (
    make_opinion_harness,
    seed_bridge_note_opinion,
)


def test_opinion_api_includes_actionable_bridge_provenance_error_message() -> None:
    error = OpinionError(
        OpinionErrorCode.INVALID_SELECTION,
        message="Bridge invocation draft-1: observation SHA-256 mismatch",
    )

    with pytest.raises(HTTPException) as raised:
        _raise_opinion_error(error)

    assert raised.value.status_code == 422
    assert raised.value.detail == {
        "code": "invalid_selection",
        "message": "Bridge invocation draft-1: observation SHA-256 mismatch",
    }


def test_opinion_api_maps_retryable_bridge_storage_failure_to_503() -> None:
    error = ProductionReuseStorageUnavailableError("temporary internal detail")

    with pytest.raises(HTTPException) as raised:
        _raise_opinion_storage_unavailable(error)

    assert raised.value.status_code == 503
    assert raised.value.detail == {
        "code": "storage_unavailable",
        "message": "Bridge provenance storage is temporarily unavailable; retry the operation.",
    }


def test_opinion_observation_edit_preserves_reader_citation_projection() -> None:
    source_text = "Rapport [E1]."
    projected_text = "Rapport [1]."
    source_sha256 = hashlib.sha256(source_text.encode()).hexdigest()
    projected_sha256 = hashlib.sha256(projected_text.encode()).hexdigest()
    observation_id = UUID("00000000-0000-4000-8000-000000000701")

    edited = OpinionObservationEdit.model_validate(
        {
            "id": "00000000-0000-4000-8000-000000000700",
            "anchor": "lead:0001",
            "text": projected_text,
            "state": "observed",
            "relation": "qualifies",
            "evidence_refs": [str(observation_id)],
            "bridge_authored": True,
            "bridge_block_type": "key_findings",
            "bridge_draft_ref": {
                "invocation_id": "bridge-note-1",
                "text_sha256": projected_sha256,
                "source_text_sha256": source_sha256,
                "source_observation_id": str(observation_id),
            },
            "citation_projection": {
                "schema": "note-citations.v1",
                "mappings": [
                    {
                        "alias": "E1",
                        "citation_number": 1,
                        "reference_kind": "observation",
                        "reference_id": str(observation_id),
                        "reference_sha256": "a" * 64,
                    }
                ],
            },
            "bridge_modified_by_operator": False,
        }
    )

    note = edited.to_domain()
    assert note.text == projected_text
    assert note.citation_projection is not None
    assert note.citation_projection.mappings[0].reference_id == observation_id


def test_opinion_observation_edit_accepts_null_but_rejects_human_edit_provenance() -> None:
    payload = {
        "id": "00000000-0000-4000-8000-000000000700",
        "anchor": "lead:0001",
        "text": "A Bridge note.",
        "state": "unresolved",
        "relation": "unresolved",
        "human_edit": None,
    }

    accepted = OpinionObservationEdit.model_validate(payload)
    assert accepted.to_domain().human_edit is None

    with pytest.raises(ValidationError) as raised:
        OpinionObservationEdit.model_validate({**payload, "human_edit": {"actor_id": "forged"}})

    assert any("human_edit" in error["loc"] for error in raised.value.errors())


# Note, protocol-figure, and operator-screenshot codes are raised by the
# opinion routes as well; each one must keep its typed refusal status.
_OPINION_ERROR_STATUS = {
    OpinionErrorCode.NOTE_PROPOSAL_NOT_FOUND: 404,
    OpinionErrorCode.STALE_NOTE_PROPOSAL: 409,
    OpinionErrorCode.NOTE_ANCHOR_TEXT_CHANGED: 409,
    OpinionErrorCode.NOTE_CONTENT_BLOCK_INVALID: 422,
    OpinionErrorCode.NOTE_BLOCK_REF_STALE: 409,
    OpinionErrorCode.NOTE_CHART_WITHOUT_EVIDENCE: 422,
    OpinionErrorCode.NOTE_FIGURE_SOURCE_MISSING: 422,
    OpinionErrorCode.NOTE_CODE_REF_STALE: 409,
    OpinionErrorCode.NOTE_IOC_REF_UNRESOLVED: 422,
    OpinionErrorCode.BRIDGE_PROVENANCE_INVALID: 422,
    OpinionErrorCode.PROTOCOL_FIGURES_INVALID: 422,
    OpinionErrorCode.PROTOCOL_FIGURES_NOT_IN_INVESTIGATION: 422,
    OpinionErrorCode.PROTOCOL_FIGURES_UNAVAILABLE: 422,
    OpinionErrorCode.OPERATOR_FIGURES_INVALID: 422,
    OpinionErrorCode.OPERATOR_FIGURES_NOT_IN_INVESTIGATION: 422,
    OpinionErrorCode.OPERATOR_FIGURES_UNAVAILABLE: 422,
}


def test_opinion_api_maps_every_opinion_error_code_to_a_typed_refusal() -> None:
    for code in OpinionErrorCode:
        with pytest.raises(HTTPException) as raised:
            _raise_opinion_error(OpinionError(code))
        assert 400 <= raised.value.status_code < 500, code
        assert raised.value.detail["code"] == code.value


def test_opinion_api_maps_note_and_figure_codes_to_typed_refusals() -> None:
    for code, status_code in _OPINION_ERROR_STATUS.items():
        with pytest.raises(HTTPException) as raised:
            _raise_opinion_error(OpinionError(code))
        assert raised.value.status_code == status_code, code
        assert raised.value.detail["code"] == code.value


def test_opinion_api_reports_review_text_stale_when_sha_differs_from_target_text() -> None:
    text = "Texte de la version courante."
    current_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()

    with pytest.raises(ValidationError) as raised:
        OpinionBlockEdit.model_validate(
            {
                "block_type": "claim_verification",
                "text": text,
                "bridge_draft_ref": {
                    "invocation_id": "draft-call",
                    "text_sha256": current_sha256,
                },
                "bridge_review_ref": {
                    "invocation_id": "review-call",
                    "output_sha256": "a" * 64,
                    "reviewed_text_sha256": "b" * 64,
                },
            }
        )

    assert raised.value.errors()[0]["type"] == "review_text_stale"


class _IdentityProvider:
    async def current(self) -> Identity:
        return Identity(actor_id="editor:api")


class _VerifiedIdentityProvider:
    mode = "authenticated"
    verified = True

    def __init__(self, identity: Identity) -> None:
        self.identity = identity

    async def current(self) -> Identity:
        return self.identity


@pytest.mark.asyncio
async def test_human_note_edit_route_requires_verified_human_and_returns_new_draft() -> None:
    harness = make_opinion_harness()
    original, note = seed_bridge_note_opinion(harness)
    app = FastAPI()
    app.include_router(router)
    app.state.analyst_opinion_service = harness.service
    app.state.identity_provider = _VerifiedIdentityProvider(Identity(actor_id="editor:api"))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/opinions/{original.id}/observations/{note.id}/edit",
            json={
                "text": "Edited exact text.\n",
                "reason": "Clarify the scope from the source.",
                "expected_version": original.version,
            },
            headers={"Idempotency-Key": "human-note-edit-api"},
        )

    assert response.status_code == 200, response.text
    draft = response.json()["draft"]
    assert draft["version"] == original.version + 1
    assert draft["status"] == "draft"
    assert draft["observations"][0]["text"] == "Edited exact text.\n"
    assert draft["observations"][0]["human_edit"]["actor_id"] == "editor:api"
    assert draft["observations"][0]["bridge_draft_ref"]["text_sha256"] == (
        note.bridge_draft_ref.text_sha256
    )
    assert harness.uow.analyst_opinions.items[original.id][0] == original


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identity",
    (
        Identity(
            actor_id="operator:client",
            scopes=frozenset({IdentityScope.OPERATOR_CLIENT}),
        ),
        Identity(actor_id="agent:session"),
    ),
)
async def test_human_note_edit_route_refuses_operator_or_agent_identity(
    identity: Identity,
) -> None:
    harness = make_opinion_harness()
    original, note = seed_bridge_note_opinion(harness)
    app = FastAPI()
    app.include_router(router)
    app.state.analyst_opinion_service = harness.service
    app.state.identity_provider = _VerifiedIdentityProvider(identity)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/opinions/{original.id}/observations/{note.id}/edit",
            json={
                "text": "This must be refused.",
                "reason": "Test actor boundary.",
                "expected_version": original.version,
            },
            headers={"Idempotency-Key": "human-note-edit-denied"},
        )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "verified_human_operator_required"
    assert harness.uow.analyst_opinions.items[original.id] == [original]


@pytest.mark.asyncio
async def test_human_note_edit_route_refuses_unverified_human_identity() -> None:
    harness = make_opinion_harness()
    original, note = seed_bridge_note_opinion(harness)
    app = FastAPI()
    app.include_router(router)
    app.state.analyst_opinion_service = harness.service
    app.state.identity_provider = _IdentityProvider()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/opinions/{original.id}/observations/{note.id}/edit",
            json={
                "text": "This must be refused without verified authentication.",
                "reason": "Test the authentication boundary.",
                "expected_version": original.version,
            },
            headers={"Idempotency-Key": "human-note-edit-unverified"},
        )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "verified_human_operator_required"
    assert harness.uow.analyst_opinions.items[original.id] == [original]


class _PreviewRenderer:
    def __init__(self) -> None:
        self.rendered_synthesis: ProductionSynthesisV1 | None = None

    async def render_draft_preview(
        self,
        document,
        opinion,
        synthesis,
        *,
        infrastructure_graph=None,
        findings=(),
        evidence_observations=(),
        base_publication_identity=None,
    ) -> CompiledTypstDocument:
        del (
            document,
            opinion,
            infrastructure_graph,
            findings,
            evidence_observations,
            base_publication_identity,
        )
        self.rendered_synthesis = synthesis
        content = b"%PDF-1.4\npreview fixture\n"
        return CompiledTypstDocument(
            media_type="application/pdf",
            content=content,
            sha256=hashlib.sha256(content).hexdigest(),
            byte_size=len(content),
            compiler="typst",
            compiler_version="0.15.1",
        )


class _FailingGraphSource:
    async def project(self, **_kwargs: object) -> None:
        raise ValueError("Graph edges cannot point to the same node")


@pytest.mark.asyncio
async def test_opinion_api_composes_revises_approves_and_publishes_without_repin() -> None:
    harness = make_opinion_harness()
    attacker_token = "ghp_" + "a" * 36
    augmentation = PublicationAugmentationArtifactService(
        uow_factory=harness.uow_factory,  # type: ignore[arg-type]
        artifact_store=harness.store,  # type: ignore[arg-type]
    )
    publication_service = AnalystPublicationService(
        uow_factory=harness.uow_factory,  # type: ignore[arg-type]
        artifact_store=harness.store,  # type: ignore[arg-type]
        augmentation_service=augmentation,
    )
    app = FastAPI()
    app.include_router(router)
    app.state.analyst_opinion_service = harness.service
    app.state.analyst_publication_service = publication_service
    preview_renderer = _PreviewRenderer()
    app.state.analyst_opinion_preview_service = AnalystOpinionPreviewService(
        uow_factory=harness.uow_factory,  # type: ignore[arg-type]
        artifact_store=harness.store,  # type: ignore[arg-type]
        renderer=preview_renderer,
    )
    app.state.identity_provider = _IdentityProvider()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        investigation_id = str(harness.investigation.id)
        compose = await client.post(
            f"/api/investigations/{investigation_id}/opinion/compose",
            json={"selection": {}},
            headers={"Idempotency-Key": "compose-1"},
        )
        assert compose.status_code == 200
        draft = compose.json()["draft"]
        assert draft["status"] == "draft"
        assert draft["provenance"]["base_publication_artifact_id"] == str(harness.base_artifact.id)

        revise = await client.post(
            f"/api/opinions/{draft['id']}/revise",
            json={
                "expected_version": draft["version"],
                "expected_sha256": draft["content_sha256"],
                "blocks": [
                    {
                        "block_type": block["type"],
                        "text": block["text"],
                        "finding_refs": block["finding_refs"],
                        "evidence_refs": block["evidence_refs"],
                        "qualification": block["qualification"],
                        "certainty": block["certainty"],
                    }
                    for block in draft["blocks"]
                ],
                "unresolved_points": draft["unresolved_points"],
                "observations": [
                    {
                        "id": "00000000-0000-0000-0000-000000000991",
                        "anchor": "lead:0001",
                        "text": (
                            "La corrélation des indices ajoute un lien absent du texte initial."
                        ),
                        "state": "inferred",
                        "relation": "qualifies",
                        "finding_refs": [str(harness.finding.id)],
                        "evidence_refs": [str(harness.observation.id)],
                    }
                ],
                "implant_materials": [
                    {
                        "type": "attacker_github_c2_token",
                        "value": attacker_token,
                        "role": "Canal C2 via l'API GitHub",
                        "sample_location": "offset 0x120, longueur 40 octets",
                        "sample_sha256": "a" * 64,
                        "evidence_observation_id": str(harness.observation.id),
                    }
                ],
            },
            headers={"Idempotency-Key": "revise-1"},
        )
        assert revise.status_code == 200, revise.text
        revised = revise.json()["draft"]
        assert revised["version"] == draft["version"] + 1
        assert revised["observations"][0]["anchor"] == "lead:0001"
        assert revised["implant_materials"] == [
            {
                "type": "attacker_github_c2_token",
                "value": attacker_token,
                "role": "Canal C2 via l'API GitHub",
                "sample_location": "offset 0x120, longueur 40 octets",
                "sample_sha256": "a" * 64,
                "evidence_observation_id": str(harness.observation.id),
            }
        ]

        revise_again = await client.post(
            f"/api/opinions/{draft['id']}/revise",
            json={
                "expected_version": revised["version"],
                "expected_sha256": revised["content_sha256"],
                "blocks": [
                    {
                        "block_type": block["type"],
                        "text": block["text"],
                        "finding_refs": block["finding_refs"],
                        "evidence_refs": block["evidence_refs"],
                        "qualification": block["qualification"],
                        "certainty": block["certainty"],
                    }
                    for block in revised["blocks"]
                ],
                "unresolved_points": revised["unresolved_points"],
                "observations": [
                    {
                        **revised["observations"][0],
                        "text": "La seconde retouche conserve la réserve sur l'attribution.",
                    }
                ],
            },
            headers={"Idempotency-Key": "revise-2"},
        )
        assert revise_again.status_code == 200
        revised = revise_again.json()["draft"]
        assert revised["version"] == draft["version"] + 2
        assert revised["implant_materials"][0]["value"] == attacker_token

        stale_revise = await client.post(
            f"/api/opinions/{draft['id']}/revise",
            json={
                "expected_version": revised["version"] - 1,
                "expected_sha256": revised["content_sha256"],
                "blocks": [
                    {
                        "block_type": block["type"],
                        "text": block["text"],
                        "finding_refs": block["finding_refs"],
                        "evidence_refs": block["evidence_refs"],
                        "qualification": block["qualification"],
                        "certainty": block["certainty"],
                    }
                    for block in revised["blocks"]
                ],
                "unresolved_points": revised["unresolved_points"],
                "observations": [
                    {
                        **revised["observations"][0],
                        "text": "Cette retouche périmée ne doit pas être persistée.",
                    }
                ],
            },
            headers={"Idempotency-Key": "revise-stale"},
        )
        assert stale_revise.status_code == 409

        # A fresh service object simulates a process restart against persisted versions.
        app.state.analyst_opinion_service = AnalystOpinionService(
            uow_factory=harness.uow_factory,  # type: ignore[arg-type]
            artifact_store=harness.store,  # type: ignore[arg-type]
        )
        restarted = await client.get(f"/api/investigations/{investigation_id}/opinion")
        assert restarted.status_code == 200
        assert len(restarted.json()["history"]) == 3
        assert restarted.json()["draft"]["observations"][0]["text"] == (
            "La seconde retouche conserve la réserve sur l'attribution."
        )
        assert restarted.json()["editorial_review"]["bridge_drafting"]["status"] == ("incomplete")
        assert (
            restarted.json()["editorial_review"]["bridge_drafting"]["requires_acknowledgement"]
            is True
        )
        assert "n'est pas indiqué comme rédigé avec Bridge" in " ".join(
            restarted.json()["editorial_review"]["bridge_drafting"]["warnings"]
        )

        opinion_id = UUID(draft["id"])
        versions_before_preview = tuple(harness.uow.analyst_opinions.items[opinion_id])
        artifacts_before_preview = tuple(harness.artifacts.items)
        decisions_before_preview = tuple(harness.decisions.items)
        preview = await client.get(
            f"/api/opinions/{draft['id']}/preview.pdf",
            params={
                "version": revised["version"],
                "opinion_sha256": revised["content_sha256"],
                "base_publication_sha256": revised["provenance"]["base_publication_sha256"],
            },
        )
        assert preview.status_code == 200
        assert preview.headers["content-type"] == "application/pdf"
        assert preview.headers["x-opinion-status"] == "draft-unapproved"
        assert preview.headers["x-pdf-sha256"] == hashlib.sha256(preview.content).hexdigest()
        assert preview.headers["x-opinion-preview-warnings"] == "[]"
        assert isinstance(preview_renderer.rendered_synthesis, ProductionSynthesisV1)
        assert preview_renderer.rendered_synthesis.subject_id == harness.investigation.subject_id
        assert tuple(harness.uow.analyst_opinions.items[opinion_id]) == versions_before_preview
        assert tuple(harness.artifacts.items) == artifacts_before_preview
        assert tuple(harness.decisions.items) == decisions_before_preview
        assert harness.uow.analyst_opinions.items[opinion_id][-1].status.value == "draft"
        assert tuple(
            item.id
            for item in harness.artifacts.items
            if item.stage is ProductionArtifactStage.PUBLICATION
        ) == tuple(
            item.id
            for item in artifacts_before_preview
            if item.stage is ProductionArtifactStage.PUBLICATION
        )

        stale_version_preview = await client.get(
            f"/api/opinions/{draft['id']}/preview.pdf",
            params={
                "version": revised["version"] - 1,
                "opinion_sha256": revised["content_sha256"],
                "base_publication_sha256": revised["provenance"]["base_publication_sha256"],
            },
        )
        assert stale_version_preview.status_code == 409

        stale_opinion_hash_preview = await client.get(
            f"/api/opinions/{draft['id']}/preview.pdf",
            params={
                "version": revised["version"],
                "opinion_sha256": "0" * 64,
                "base_publication_sha256": revised["provenance"]["base_publication_sha256"],
            },
        )
        assert stale_opinion_hash_preview.status_code == 409

        stale_base_hash_preview = await client.get(
            f"/api/opinions/{draft['id']}/preview.pdf",
            params={
                "version": revised["version"],
                "opinion_sha256": revised["content_sha256"],
                "base_publication_sha256": "0" * 64,
            },
        )
        assert stale_base_hash_preview.status_code == 409
        assert tuple(harness.uow.analyst_opinions.items[opinion_id]) == versions_before_preview

        versions_before_unacknowledged_approval = tuple(
            harness.uow.analyst_opinions.items[opinion_id]
        )
        approve = await client.post(
            f"/api/opinions/{draft['id']}/approve",
            json={
                "version": revised["version"],
                "expected_sha256": revised["content_sha256"],
                "reason": "Citations and reservations reviewed",
            },
            headers={"Idempotency-Key": "approve-1"},
        )
        assert approve.status_code == 422
        assert approve.json()["detail"]["code"] == "bridge_drafting_ack_required"
        assert tuple(harness.uow.analyst_opinions.items[opinion_id]) == (
            versions_before_unacknowledged_approval
        )

        approve = await client.post(
            f"/api/opinions/{draft['id']}/approve",
            json={
                "version": revised["version"],
                "expected_sha256": revised["content_sha256"],
                "reason": "Reviewed the missing Bridge drafting and accept responsibility",
                "bridge_drafting_gap_acknowledged": True,
            },
            headers={"Idempotency-Key": "approve-2"},
        )
        assert approve.status_code == 200
        approved = approve.json()
        assert approved["reviewed_version"] == revised["version"]
        assert approved["approved_version"] == revised["version"] + 1
        assert approved["approved"]["status"] == "approved"
        assert approved["approved"]["bridge_drafting_gap_acknowledged"] is True

        publish = await client.post(
            f"/api/opinions/{draft['id']}/publish",
            json={
                "version": approved["approved_version"],
                "expected_base_publication_sha256": harness.base_artifact.input_hash,
            },
            headers={"Idempotency-Key": "publish-1"},
        )
        assert publish.status_code == 200
        published = publish.json()
        assert published["publication"]["previous_publication_artifact_id"] == str(
            harness.base_artifact.id
        )
        published_artifact = next(
            item
            for item in harness.artifacts.items
            if str(item.id) == published["publication"]["artifact_id"]
        )
        assert (
            published_artifact.metadata["publication_augmentation"][
                "bridge_drafting_gap_acknowledged"
            ]
            is True
        )
        assert published["composition_repin_required"] is True
        assert "réépinglage" in published["message"]

        current = await client.get(f"/api/investigations/{investigation_id}/opinion")
        assert current.status_code == 200
        assert len(current.json()["history"]) == 4
        assert current.json()["renderable_blocks"]
        assert current.json()["citation_violations"] == []


@pytest.mark.asyncio
async def test_opinion_mutation_routes_require_idempotency_key() -> None:
    harness = make_opinion_harness()
    app = FastAPI()
    app.include_router(router)
    app.state.analyst_opinion_service = harness.service
    app.state.identity_provider = _IdentityProvider()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/investigations/{harness.investigation.id}/opinion/compose",
            json={"selection": {}},
        )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "idempotency_key_required"


@pytest.mark.asyncio
async def test_current_publication_rebase_route_is_append_only_and_idempotent() -> None:
    harness = make_opinion_harness()
    source = await harness.service.compose_from_findings(harness.investigation.id)
    current_sha256 = hashlib.sha256(harness.base_bytes).hexdigest()
    current_artifact = ProductionArtifact(
        id=UUID("00000000-0000-4000-8000-000000000752"),
        production_run_id=harness.base_artifact.production_run_id,
        subject_id=harness.base_artifact.subject_id,
        stage=ProductionArtifactStage.PUBLICATION,
        version=harness.base_artifact.version + 1,
        input_hash=current_sha256,
        canonical_blob_id=harness.base_artifact.canonical_blob_id,
        status=ProductionArtifactStatus.VERIFIED,
    )
    harness.artifacts.items.append(current_artifact)
    app = FastAPI()
    app.include_router(router)
    app.state.analyst_opinion_service = harness.service
    app.state.identity_provider = _IdentityProvider()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        path = f"/api/opinions/{source.id}/rebase-current-publication"
        payload = {
            "expected_version": source.version,
            "expected_sha256": source.content_sha256,
        }
        first = await client.post(path, json=payload)
        replay = await client.post(path, json=payload)

    assert first.status_code == 200, first.text
    assert replay.status_code == 200, replay.text
    first_body = first.json()
    replay_body = replay.json()
    assert first_body == replay_body
    assert first_body["draft"]["version"] == source.version + 1
    assert first_body["draft"]["status"] == "draft"
    assert first_body["draft"]["base_publication_artifact_id"] == str(current_artifact.id)
    assert first_body["draft"]["base_publication_sha256"] == current_sha256
    assert first_body["rebase"] == {
        "corrected_anchor": None,
        "analyst_observation_ids_requiring_review": [],
        "human_review_required": True,
    }
    assert len(harness.uow.analyst_opinions.items[source.id]) == 2
    assert (
        len(
            [
                item
                for item in harness.artifacts.items
                if item.stage is ProductionArtifactStage.PUBLICATION
            ]
        )
        == 2
    )


@pytest.mark.asyncio
async def test_prepublication_view_and_preview_flag_internal_opinion_markers() -> None:
    harness = make_opinion_harness()
    app = FastAPI()
    app.include_router(router)
    app.state.analyst_opinion_service = harness.service
    app.state.analyst_opinion_preview_service = AnalystOpinionPreviewService(
        uow_factory=harness.uow_factory,  # type: ignore[arg-type]
        artifact_store=harness.store,  # type: ignore[arg-type]
        renderer=_PreviewRenderer(),
    )
    app.state.identity_provider = _IdentityProvider()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        compose = await client.post(
            f"/api/investigations/{harness.investigation.id}/opinion/compose",
            json={"selection": {}},
            headers={"Idempotency-Key": "marker-compose"},
        )
        draft = compose.json()["draft"]
        blocks = [
            {
                "block_type": block["type"],
                "text": (
                    "SUPPORTED observation_ref=internal confidence=0.7; voir annexe A."
                    if index == 0
                    else block["text"]
                ),
                "finding_refs": block["finding_refs"],
                "evidence_refs": block["evidence_refs"],
                "qualification": block["qualification"],
                "certainty": block["certainty"],
            }
            for index, block in enumerate(draft["blocks"])
        ]
        revised_response = await client.post(
            f"/api/opinions/{draft['id']}/revise",
            json={
                "expected_version": draft["version"],
                "expected_sha256": draft["content_sha256"],
                "blocks": blocks,
            },
            headers={"Idempotency-Key": "marker-revise"},
        )
        assert revised_response.status_code == 200, revised_response.text
        revised = revised_response.json()["draft"]

        review = await client.get(f"/api/investigations/{harness.investigation.id}/opinion")
        assert review.status_code == 200
        assert review.json()["editorial_review"]["status"] == "blocked"
        assert review.json()["editorial_review"]["publication_text_markers"]
        assert review.json()["editorial_review"]["missing_annex_references"] == ["A"]

        preview = await client.get(
            f"/api/opinions/{draft['id']}/preview.pdf",
            params={
                "version": revised["version"],
                "opinion_sha256": revised["content_sha256"],
                "base_publication_sha256": revised["provenance"]["base_publication_sha256"],
            },
        )

    assert preview.status_code == 422
    assert preview.json()["detail"]["code"] == "opinion_text_markers_found"
    assert preview.json()["detail"]["publication_text_markers"]


@pytest.mark.asyncio
async def test_opinion_api_revise_accepts_implant_material_bridge_references(monkeypatch) -> None:
    harness = make_opinion_harness()

    async def skip_bridge_lookup(_uow, _opinion) -> None:
        return None

    monkeypatch.setattr(harness.service, "_validate_bridge_provenance", skip_bridge_lookup)
    app = FastAPI()
    app.include_router(router)
    app.state.analyst_opinion_service = harness.service
    app.state.identity_provider = _IdentityProvider()
    source_text = "Bridge : RC4 00112233445566778899aabbccddeeff; C2 ghp_" + "b" * 36
    implant_text = "RC4 00112233445566778899aabbccddeeff; C2 ghp_" + "b" * 36
    text_sha256 = hashlib.sha256(implant_text.encode()).hexdigest()
    source_text_sha256 = hashlib.sha256(source_text.encode()).hexdigest()
    draft_invocation_id = str(UUID(int=701))
    draft_observation_id = str(UUID(int=705))
    note_source_text = "Bridge : le protocole n'a pas été testé."
    note_text = "Le protocole n'a pas été testé."
    note_invocation_id = str(UUID(int=703))
    note_source_text_sha256 = hashlib.sha256(note_source_text.encode()).hexdigest()
    note_text_sha256 = hashlib.sha256(note_text.encode()).hexdigest()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        compose = await client.post(
            f"/api/investigations/{harness.investigation.id}/opinion/compose",
            json={"selection": {}},
            headers={"Idempotency-Key": "implant-compose"},
        )
        assert compose.status_code == 200, compose.text
        draft = compose.json()["draft"]
        revise = await client.post(
            f"/api/opinions/{draft['id']}/revise",
            json={
                "expected_version": draft["version"],
                "expected_sha256": draft["content_sha256"],
                "blocks": [
                    *[
                        {
                            "block_type": block["type"],
                            "text": block["text"],
                            "finding_refs": block["finding_refs"],
                            "evidence_refs": block["evidence_refs"],
                            "qualification": block["qualification"],
                            "certainty": block["certainty"],
                        }
                        for block in draft["blocks"]
                    ],
                    {
                        "block_type": "implant_materials",
                        "text": implant_text,
                        "bridge_authored": True,
                        "bridge_draft_ref": {
                            "invocation_id": draft_invocation_id,
                            "text_sha256": text_sha256,
                            "source_text_sha256": source_text_sha256,
                            "source_observation_id": draft_observation_id,
                        },
                    },
                ],
                "implant_materials": [
                    {
                        "type": "attacker_github_c2_token",
                        "value": "ghp_" + "b" * 36,
                        "role": "Canal C2 observé",
                        "sample_location": "offset 0x120",
                        "sample_sha256": "a" * 64,
                        "evidence_observation_id": str(harness.observation.id),
                    }
                ],
                "observations": [
                    {
                        "id": "00000000-0000-0000-0000-000000000704",
                        "anchor": "lead:0001",
                        "text": note_text,
                        "state": "unresolved",
                        "relation": "unresolved",
                        "bridge_authored": True,
                        "bridge_block_type": "uncertainties_and_next_leads",
                        "bridge_draft_ref": {
                            "invocation_id": note_invocation_id,
                            "text_sha256": note_text_sha256,
                            "source_text_sha256": note_source_text_sha256,
                            "source_observation_id": str(UUID(int=706)),
                        },
                    }
                ],
            },
            headers={"Idempotency-Key": "implant-revise"},
        )

    assert revise.status_code == 200, revise.text
    revised = revise.json()["draft"]
    section = revised["implant_materials_section"]
    assert section["text"] == implant_text
    assert section["bridge_authored"] is True
    assert section["bridge_modified_by_operator"] is True
    assert section["bridge_draft_ref"] == {
        "invocation_id": draft_invocation_id,
        "text_sha256": text_sha256,
        "source_text_sha256": source_text_sha256,
        "source_observation_id": draft_observation_id,
    }
    note = revised["observations"][0]
    assert note["text"] == note_text
    assert note["bridge_modified_by_operator"] is True
    assert note["bridge_draft_ref"]["invocation_id"] == note_invocation_id
    assert note["bridge_draft_ref"]["source_text_sha256"] == note_source_text_sha256
    assert note["bridge_draft_ref"]["source_observation_id"] == str(UUID(int=706))

    edited_implant_text = implant_text + "; formulation relue par l'opérateur."
    edited_sha256 = hashlib.sha256(edited_implant_text.encode()).hexdigest()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        revise_again = await client.post(
            f"/api/opinions/{draft['id']}/revise",
            json={
                "expected_version": revised["version"],
                "expected_sha256": revised["content_sha256"],
                "blocks": [
                    *[
                        {
                            "block_type": block["type"],
                            "text": block["text"],
                            "finding_refs": block["finding_refs"],
                            "evidence_refs": block["evidence_refs"],
                            "qualification": block["qualification"],
                            "certainty": block["certainty"],
                        }
                        for block in revised["blocks"]
                    ],
                    {
                        "block_type": "implant_materials",
                        "text": edited_implant_text,
                        "bridge_authored": True,
                        "bridge_draft_ref": {
                            "invocation_id": draft_invocation_id,
                            "text_sha256": edited_sha256,
                            "source_text_sha256": source_text_sha256,
                            "source_observation_id": draft_observation_id,
                        },
                    },
                ],
                "observations": revised["observations"],
                "implant_materials": revised["implant_materials"],
            },
            headers={"Idempotency-Key": "implant-revise-again"},
        )
    assert revise_again.status_code == 200, revise_again.text
    revised_again = revise_again.json()["draft"]
    section_again = revised_again["implant_materials_section"]
    assert section_again["text"] == edited_implant_text
    assert section_again["bridge_modified_by_operator"] is True
    assert section_again["bridge_draft_ref"]["source_text_sha256"] == source_text_sha256
    assert section_again["bridge_draft_ref"]["text_sha256"] == edited_sha256
    assert revised_again["observations"][0]["bridge_draft_ref"]["invocation_id"] == (
        note_invocation_id
    )
    assert section["bridge_review_ref"] is None
    assert revised["implant_materials"][0]["value"] == "ghp_" + "b" * 36


@pytest.mark.asyncio
async def test_opinion_preview_reports_graph_degradation_as_typed_warning() -> None:
    harness = make_opinion_harness()
    opinion = await harness.service.compose_from_findings(
        harness.investigation.id,
        OpinionCompositionSelection(),
    )
    app = FastAPI()
    app.include_router(router)
    app.state.analyst_opinion_preview_service = AnalystOpinionPreviewService(
        uow_factory=harness.uow_factory,  # type: ignore[arg-type]
        artifact_store=harness.store,  # type: ignore[arg-type]
        renderer=_PreviewRenderer(),
        graph_source=_FailingGraphSource(),  # type: ignore[arg-type]
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        preview = await client.get(
            f"/api/opinions/{opinion.id}/preview.pdf",
            params={
                "version": opinion.version,
                "opinion_sha256": opinion.content_sha256,
                "base_publication_sha256": opinion.base_publication_sha256,
            },
        )

    assert preview.status_code == 200, preview.text
    assert preview.content.startswith(b"%PDF-")
    warnings = json.loads(preview.headers["x-opinion-preview-warnings"])
    assert [item["code"] for item in warnings] == ["infrastructure_graph_projection_failed"]
    assert "sans graphe" in warnings[0]["message"]


@pytest.mark.asyncio
async def test_opinion_preview_maps_unexpected_failure_to_typed_server_error() -> None:
    class _ExplodingPreviewService:
        async def preview_pdf(self, *_args: object, **_kwargs: object) -> None:
            raise RuntimeError("unexpected preview fixture failure")

    app = FastAPI()
    app.include_router(router)
    app.state.analyst_opinion_preview_service = _ExplodingPreviewService()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        preview = await client.get(
            f"/api/opinions/{UUID(int=1)}/preview.pdf",
            params={
                "version": 1,
                "opinion_sha256": "a" * 64,
                "base_publication_sha256": "b" * 64,
            },
        )

    assert preview.status_code == 500
    detail = preview.json()["detail"]
    assert detail["code"] == "opinion_preview_failed"
    assert "erreur interne" in detail["message"]
