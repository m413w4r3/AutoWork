from __future__ import annotations

import hashlib
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import Request

import cti_app.application.editorial_proposals as editorial_proposals
from cti_app.application.editorial_proposals import EditorialProposalApplicationError
from cti_app.application.editorial_workspace.registry import (
    resolve_occurrence,
    resolve_workspace_target,
)
from cti_app.application.production_artifact_store import ProductionArtifactStore
from cti_app.config import Settings
from cti_app.domain.editorial_proposal import (
    EditorialProposalConflict,
    EditorialProposalOrigin,
    ManualInsertParagraphPatch,
    ManualInsertParagraphPosition,
    ManualPatch,
)
from cti_app.domain.editorial_workspace import EditorialBlockKind, bootstrap_block_registry
from cti_app.domain.production_editorial_revision import TargetedEditorialRevisionOperation
from cti_app.domain.production_synthesis import EvidenceKind, ExtractionEvidenceRefV1
from tests.test_editorial_manual_patch import _selected_ip_evidence_ref
from tests.test_editorial_proposal_preparation import (
    _install_paragraph_proposal_context,
    _setup,
)


def _install_two_lead_paragraphs(setup):
    preparation, evidence_handle = _install_paragraph_proposal_context(setup)
    evidence_context = preparation.paragraph_evidence_context
    assert evidence_context is not None
    reference = evidence_context.evidence_refs[0]
    reference_json = {
        "source_document_id": str(reference.source_document_id),
        "kind": reference.kind.value,
        "evidence_key": reference.evidence_key,
    }
    content = dict(preparation.base_content)
    content["lead"] = [
        {
            "text": "FooRAT appears in the report.",
            "evidence_refs": [reference_json],
        },
        {
            "text": "This neighboring paragraph must remain unchanged.",
            "evidence_refs": [],
        },
    ]
    canonical_sha256 = hashlib.sha256(
        ProductionArtifactStore.canonical_json_bytes(content)
    ).hexdigest()
    entries = list(
        bootstrap_block_registry(
            artifact_id=preparation.base_artifact_id,
            canonical_sha256=canonical_sha256,
            source_stage="synthesis",
            canonical_content=content,
        )
    )
    first_lead = next(entry for entry in entries if entry.kind is EditorialBlockKind.LEAD_PARAGRAPH)
    entries[entries.index(first_lead)] = replace(first_lead, block_id=setup.occurrence_id)
    setup.current_snapshot.block_registry = tuple(entries)
    setup.current_snapshot.synthesis_canonical_sha256 = canonical_sha256
    setup.current_snapshot.publication_kind = "brief"

    class StaticWorkspaceService:
        async def _load_current(self, _subject_id):
            return {}, setup.current_snapshot, content, True

        async def resolve_occurrence(self, _subject_id, occurrence_id):
            return resolve_occurrence(setup.current_snapshot, occurrence_id)

        async def resolve_revision_target(self, **kwargs):
            from cti_app.application.editorial_workspace.service import (
                EditorialWorkspaceService,
            )

            return await EditorialWorkspaceService.resolve_revision_target(self, **kwargs)

    setup.service._workspace_service = StaticWorkspaceService()
    resolved = resolve_workspace_target(
        entry=next(entry for entry in entries if entry.block_id == setup.occurrence_id),
        canonical_content=content,
        operation="rewrite_paragraph",
    )
    preparation = replace(
        preparation,
        target=resolved.target,
        target_id=resolved.target_id,
        before_hash=resolved.before_hash,
        base_content=content,
        base_canonical_sha256=canonical_sha256,
    )

    class ContextBuilder:
        async def build_manual(self, _subject_id, _occurrence_id):
            return SimpleNamespace(
                proposal_snapshot_id=preparation.snapshot_id,
                paragraph_evidence_context=evidence_context,
            )

    setup.service._discussion_context_builder = ContextBuilder()
    assert evidence_handle
    return preparation, evidence_context


def _insert_patch(position: str, text: str, *references) -> ManualPatch:
    return ManualPatch(
        typed_patch=ManualInsertParagraphPatch(
            position=ManualInsertParagraphPosition(position),
            text=text,
            evidence_refs=tuple(references),
        )
    )


@pytest.mark.parametrize(
    ("position", "expected_index"),
    (("before", 0), ("after", 1), ("end", 2)),
)
@pytest.mark.asyncio
async def test_manual_insert_paragraph_places_one_grounded_claim_and_preserves_neighbors(
    position: str,
    expected_index: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = _setup()
    preparation, evidence_context = _install_two_lead_paragraphs(setup)
    selected_ref = evidence_context.evidence_refs[0]
    inserted_text = "FooRAT appears in a newly inserted paragraph."
    candidates = []
    build_candidate = editorial_proposals.synthesis_candidate.build_candidate_from_validated_patch

    def capture_candidate(**kwargs):
        candidate = build_candidate(**kwargs)
        candidates.append(candidate)
        return candidate

    monkeypatch.setattr(
        editorial_proposals.synthesis_candidate,
        "build_candidate_from_validated_patch",
        capture_candidate,
    )
    proposal = await setup.service.prepare_manual_patch(
        subject_id=setup.subject_id,
        snapshot_id=preparation.snapshot_id,
        occurrence_id=setup.occurrence_id,
        actor_id=setup.actor_id,
        idempotency_key=f"manual-insert-{position}-key-0001",
        patch=_insert_patch(position, inserted_text, selected_ref),
    )

    assert proposal.origin is EditorialProposalOrigin.MANUAL_PATCH
    assert proposal.operation == TargetedEditorialRevisionOperation.INSERT_PARAGRAPH.value
    assert proposal.state.value == "proposed"
    assert proposal.evidence_refs == (
        {
            "source_document_id": str(selected_ref.source_document_id),
            "kind": selected_ref.kind.value,
            "evidence_key": selected_ref.evidence_key,
        },
    )
    assert len(candidates) == 1
    revised = editorial_proposals.production_synthesis_to_json(candidates[0].synthesis)
    paragraphs = revised["lead"]
    assert paragraphs[expected_index]["text"] == inserted_text
    assert paragraphs[expected_index]["evidence_refs"] == [proposal.evidence_refs[0]]
    assert (
        paragraphs[:expected_index] + paragraphs[expected_index + 1 :]
        == preparation.base_content["lead"]
    )


@pytest.mark.asyncio
async def test_manual_insert_paragraph_requires_evidence_at_the_route() -> None:
    from cti_app.api.editorial_workspace import (
        EditorialManualInsertParagraphRequest,
        insert_manual_editorial_paragraph,
    )

    payload = EditorialManualInsertParagraphRequest(
        snapshot_id=uuid4(),
        position="after",
        text="A new paragraph.",
        evidence_refs=[],
    )
    with pytest.raises(HTTPException) as caught:
        await insert_manual_editorial_paragraph(
            uuid4(), uuid4(), None, payload, "manual-insert-empty-evidence-01"
        )

    assert caught.value.status_code == 422
    assert caught.value.detail["code"] == "manual_insert_evidence_required"


@pytest.mark.asyncio
async def test_manual_insert_route_is_hidden_when_manual_acceptance_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cti_app.api import editorial_workspace as api

    monkeypatch.setattr(
        api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=False),
    )
    app = FastAPI()
    app.include_router(api.router)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        response = await client.post(
            f"/api/subjects/{uuid4()}/editor/blocks/{uuid4()}/insert-paragraph",
            headers={"Idempotency-Key": "manual-insert-disabled-01"},
            json={
                "snapshot_id": str(uuid4()),
                "position": "after",
                "text": "A grounded paragraph.",
                "evidence_refs": [
                    {
                        "source_document_id": str(uuid4()),
                        "kind": "fact",
                        "evidence_key": "a" * 64,
                    }
                ],
            },
        )

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "manual_edit_unavailable"


@pytest.mark.asyncio
async def test_manual_insert_route_enforces_manual_request_body_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cti_app.api import editorial_workspace as api

    monkeypatch.setattr(
        api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=True),
    )
    app = FastAPI()
    app.include_router(api.router)
    body = b"x" * (api._MAX_MANUAL_EDIT_REQUEST_BYTES + 1)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        response = await client.post(
            f"/api/subjects/{uuid4()}/editor/blocks/{uuid4()}/insert-paragraph",
            headers={"Idempotency-Key": "manual-insert-oversized-01"},
            content=body,
        )

    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "manual_edit_request_too_large"


@pytest.mark.asyncio
async def test_manual_insert_route_sanitizes_invalid_request_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cti_app.api import editorial_workspace as api

    monkeypatch.setattr(
        api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=True),
    )
    app = FastAPI()
    app.include_router(api.router)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        response = await client.post(
            f"/api/subjects/{uuid4()}/editor/blocks/{uuid4()}/insert-paragraph",
            headers={"Idempotency-Key": "manual-insert-invalid-01"},
            json={"snapshot_id": str(uuid4()), "position": "after", "text": "x"},
        )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "manual_edit_request_invalid"


@pytest.mark.parametrize(
    ("model_gateway", "render_service", "expected"),
    ((None, object(), False), (object(), None, False), (object(), object(), True)),
)
def test_manual_insert_capability_requires_all_adoption_dependencies(
    model_gateway: object | None,
    render_service: object | None,
    expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cti_app.api import editorial_workspace as api

    app = FastAPI()
    app.state.uow_factory = object()
    app.state.blob_store = object()
    app.state.model_gateway = model_gateway
    app.state.publication_render_service = render_service
    request = Request({"type": "http", "app": app})
    monkeypatch.setattr(
        api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=True),
    )
    monkeypatch.setattr(api, "_proposal_impact_consumer_wired", lambda: True)
    monkeypatch.setattr(api, "_production_artifact_store_for_request", lambda _request: object())
    monkeypatch.setattr(api, "publication_runtime_for_request", lambda _request: None)

    assert api._manual_insert_paragraph_path_wired(request) is expected


@pytest.mark.asyncio
async def test_manual_insert_route_returns_only_unsupported_literal_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cti_app.api import editorial_workspace as api

    text = "The report identifies CVE-2024-1234 as a relevant issue."
    private_evidence_text = "PRIVATE-EVIDENCE-QUOTE-CVE-2024-9999"

    class ProposalService:
        async def prepare_manual_patch(self, **kwargs):
            editorial_proposals._validate_editorial_text_grounding(
                kwargs["patch"].typed_patch.text,
                admitted_evidence_texts=(private_evidence_text,),
            )

    async def actor_id(_request):
        return uuid4()

    monkeypatch.setattr(api, "_proposal_impact_consumer_wired", lambda: True)
    monkeypatch.setattr(api, "_thread_actor_id", actor_id)
    monkeypatch.setattr(api, "_manual_proposal_service", lambda _request: ProposalService())
    app = FastAPI()
    app.include_router(api.router)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        response = await client.post(
            f"/api/subjects/{uuid4()}/editor/blocks/{uuid4()}/insert-paragraph",
            headers={"Idempotency-Key": "manual-insert-grounding-01"},
            json={
                "snapshot_id": str(uuid4()),
                "position": "after",
                "text": text,
                "evidence_refs": [
                    {
                        "source_document_id": str(uuid4()),
                        "kind": "fact",
                        "evidence_key": "a" * 64,
                    }
                ],
            },
        )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "manual_edit_new_fact_unadmitted"
    start = text.index("CVE-2024-1234")
    assert detail["details"] == {
        "unsupported_literals": [
            {
                "kind": "cve",
                "value": "CVE-2024-1234",
                "start": start,
                "end": start + len("CVE-2024-1234"),
            }
        ]
    }
    assert private_evidence_text not in response.text


@pytest.mark.asyncio
async def test_manual_insert_route_returns_unsupported_terms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cti_app.api import editorial_workspace as api

    class ProposalService:
        async def prepare_manual_patch(self, **kwargs):
            raise EditorialProposalApplicationError(
                "manual_edit_terms_not_evidenced",
                unsupported_terms=("Cobalt Strike", "UnsupportedFamilyX"),
            )

    async def actor_id(_request):
        return uuid4()

    app = FastAPI()
    app.include_router(api.router)
    monkeypatch.setattr(api, "_proposal_impact_consumer_wired", lambda: True)
    monkeypatch.setattr(api, "_thread_actor_id", actor_id)
    monkeypatch.setattr(api, "_manual_proposal_service", lambda _request: ProposalService())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        response = await client.post(
            f"/api/subjects/{uuid4()}/editor/blocks/{uuid4()}/insert-paragraph",
            headers={"Idempotency-Key": "manual-insert-terms-01"},
            json={
                "snapshot_id": str(uuid4()),
                "position": "after",
                "text": "Cobalt Strike was observed.",
                "evidence_refs": [
                    {
                        "source_document_id": str(uuid4()),
                        "kind": "fact",
                        "evidence_key": "a" * 64,
                    }
                ],
            },
        )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "manual_edit_terms_not_evidenced"
    assert detail["details"] == {"unsupported_terms": ["Cobalt Strike", "UnsupportedFamilyX"]}


@pytest.mark.asyncio
async def test_manual_insert_route_returns_structure_reason_and_closed_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cti_app.api import editorial_workspace as api

    class ProposalService:
        async def prepare_manual_patch(self, **kwargs):
            raise EditorialProposalApplicationError(
                "manual_edit_structure_forbidden",
                structure_reason="overview_field_count_invalid",
            )

    async def actor_id(_request):
        return uuid4()

    app = FastAPI()
    app.include_router(api.router)
    monkeypatch.setattr(api, "_proposal_impact_consumer_wired", lambda: True)
    monkeypatch.setattr(api, "_thread_actor_id", actor_id)
    monkeypatch.setattr(api, "_manual_proposal_service", lambda _request: ProposalService())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        response = await client.post(
            f"/api/subjects/{uuid4()}/editor/blocks/{uuid4()}/insert-paragraph",
            headers={"Idempotency-Key": "manual-insert-structure-01"},
            json={
                "snapshot_id": str(uuid4()),
                "position": "after",
                "text": "Une insertion dans une vue d'ensemble.",
                "evidence_refs": [
                    {
                        "source_document_id": str(uuid4()),
                        "kind": "fact",
                        "evidence_key": "b" * 64,
                    }
                ],
            },
        )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "manual_edit_structure_forbidden"
    assert detail["message"] == (
        "Cette section a une structure fixe : l'ajout ou la modification demandée n'est pas "
        "possible ici."
    )
    assert detail["details"] == {
        "structure_reason": "overview_field_count_invalid",
        "structure_label": "Nombre de champs invalide",
    }


@pytest.mark.asyncio
async def test_manual_insert_paragraph_refuses_unknown_evidence_reference() -> None:
    setup = _setup()
    preparation, evidence_context = _install_two_lead_paragraphs(setup)
    unknown_ref = ExtractionEvidenceRefV1(
        source_document_id=uuid4(),
        kind=EvidenceKind.FACT,
        evidence_key="f" * 64,
    )

    with pytest.raises(EditorialProposalApplicationError) as caught:
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=preparation.snapshot_id,
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="manual-insert-unknown-ref-01",
            patch=_insert_patch("after", "FooRAT appears in the report.", unknown_ref),
        )

    assert caught.value.code == "manual_edit_evidence_not_admitted"
    assert setup.repository.records == []
    assert setup.blob_bytes == {}
    assert evidence_context.evidence_refs


@pytest.mark.asyncio
async def test_manual_insert_paragraph_reports_unsupported_literals() -> None:
    setup = _setup()
    preparation, evidence_context = _install_two_lead_paragraphs(setup)
    selected_ref = evidence_context.evidence_refs[0]

    with pytest.raises(EditorialProposalApplicationError) as caught:
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=preparation.snapshot_id,
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="manual-insert-unsupported-01",
            patch=_insert_patch("after", "CVE-2024-1234 affected FooRAT.", selected_ref),
        )

    assert caught.value.code == "manual_edit_new_fact_unadmitted"
    assert caught.value.unsupported_literals is not None
    assert [(item["kind"], item["value"]) for item in caught.value.unsupported_literals] == [
        ("cve", "CVE-2024-1234")
    ]
    assert setup.repository.records == []
    assert setup.blob_bytes == {}


@pytest.mark.asyncio
async def test_manual_insert_paragraph_refuses_a_stale_snapshot() -> None:
    setup = _setup()
    preparation, evidence_context = _install_two_lead_paragraphs(setup)
    setup.current_snapshot.snapshot_id = uuid4()

    with pytest.raises(EditorialProposalApplicationError) as caught:
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=preparation.snapshot_id,
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="manual-insert-stale-snapshot-01",
            patch=_insert_patch(
                "after", "FooRAT appears in the report.", evidence_context.evidence_refs[0]
            ),
        )

    assert caught.value.code == "proposal_base_stale"
    assert setup.repository.records == []
    assert setup.blob_bytes == {}


@pytest.mark.asyncio
async def test_manual_insert_paragraph_refuses_a_missing_anchor_as_stale() -> None:
    setup = _setup()
    preparation, evidence_context = _install_two_lead_paragraphs(setup)

    with pytest.raises(EditorialProposalApplicationError) as caught:
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=preparation.snapshot_id,
            occurrence_id=uuid4(),
            actor_id=setup.actor_id,
            idempotency_key="manual-insert-missing-anchor-01",
            patch=_insert_patch(
                "after", "FooRAT appears in the report.", evidence_context.evidence_refs[0]
            ),
        )

    assert caught.value.code == "proposal_base_stale"
    assert setup.repository.records == []
    assert setup.blob_bytes == {}


@pytest.mark.asyncio
async def test_manual_insert_paragraph_retry_is_idempotent_and_binds_text_refs_position() -> None:
    setup = _setup()
    preparation, evidence_context = _install_two_lead_paragraphs(setup)
    selected_ref = evidence_context.evidence_refs[0]
    alternate_ref = _selected_ip_evidence_ref(evidence_context)
    request = {
        "subject_id": setup.subject_id,
        "snapshot_id": preparation.snapshot_id,
        "occurrence_id": setup.occurrence_id,
        "actor_id": setup.actor_id,
        "idempotency_key": "manual-insert-retry-key-0001",
    }
    original_patch = _insert_patch("after", "FooRAT appears in the report.", selected_ref)

    first = await setup.service.prepare_manual_patch(**request, patch=original_patch)
    replay = await setup.service.prepare_manual_patch(**request, patch=original_patch)
    assert replay.id == first.id

    for changed_patch in (
        _insert_patch("after", "FooRAT appears in another paragraph.", selected_ref),
        _insert_patch("after", "FooRAT appears in the report.", alternate_ref),
        _insert_patch("before", "FooRAT appears in the report.", selected_ref),
    ):
        with pytest.raises(EditorialProposalConflict) as caught:
            await setup.service.prepare_manual_patch(**request, patch=changed_patch)
        assert caught.value.code == "proposal_idempotency_conflict"

    assert len(setup.repository.records) == 1
