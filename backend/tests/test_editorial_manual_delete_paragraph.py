from __future__ import annotations

import hashlib
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import Request

import cti_app.application.editorial_proposals as editorial_proposals
from cti_app.api import editorial_workspace as editorial_workspace_api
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
    ManualDeleteParagraphPatch,
    ManualPatch,
)
from cti_app.domain.editorial_workspace import (
    bootstrap_block_registry,
)
from cti_app.domain.production_editorial_revision import (
    TargetedEditorialRevisionOperation,
)
from cti_app.domain.publication_kind import PublicationKind
from tests.test_editorial_proposal_preparation import (
    _install_paragraph_proposal_context,
    _setup,
)


def _install_delete_paragraph_context(setup):
    preparation, _evidence_handle = _install_paragraph_proposal_context(setup)
    evidence_context = preparation.paragraph_evidence_context
    assert evidence_context is not None
    content = dict(preparation.base_content)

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
    entry = next(
        item
        for item in setup.current_snapshot.block_registry
        if item.block_id == setup.occurrence_id
    )
    resolved = resolve_workspace_target(
        entry=entry,
        canonical_content=content,
        operation=TargetedEditorialRevisionOperation.DELETE_PARAGRAPH.value,
    )
    preparation = replace(
        preparation,
        target=resolved.target,
        target_id=resolved.target_id,
        before_hash=resolved.before_hash,
        operation=TargetedEditorialRevisionOperation.DELETE_PARAGRAPH,
    )

    class ContextBuilder:
        async def build_manual(self, _subject_id, _occurrence_id):
            return SimpleNamespace(
                proposal_snapshot_id=preparation.snapshot_id,
                paragraph_evidence_context=evidence_context,
            )

    setup.service._discussion_context_builder = ContextBuilder()
    return preparation


def _delete_patch() -> ManualPatch:
    return ManualPatch(typed_patch=ManualDeleteParagraphPatch())


@pytest.mark.asyncio
async def test_manual_delete_paragraph_prepares_one_deterministic_delete_without_model_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = _setup()
    preparation = _install_delete_paragraph_context(setup)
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
        idempotency_key="manual-delete-success-0001",
        patch=_delete_patch(),
    )

    assert proposal.origin is EditorialProposalOrigin.MANUAL_PATCH
    assert proposal.operation == TargetedEditorialRevisionOperation.DELETE_PARAGRAPH.value
    assert proposal.state.value == "proposed"
    assert proposal.evidence_refs == ()
    assert len(candidates) == 1
    revised = editorial_proposals.production_synthesis_to_json(candidates[0].synthesis)
    assert revised["lead"] == []
    assert setup.repository.model_runs == []
    assert setup.canonical_writes == []


@pytest.mark.asyncio
async def test_manual_delete_paragraph_refuses_a_stale_snapshot() -> None:
    setup = _setup()
    preparation = _install_delete_paragraph_context(setup)
    setup.current_snapshot.snapshot_id = uuid4()

    with pytest.raises(EditorialProposalApplicationError) as caught:
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=preparation.snapshot_id,
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="manual-delete-stale-0001",
            patch=_delete_patch(),
        )

    assert caught.value.code == "proposal_base_stale"
    assert setup.repository.records == []
    assert setup.blob_bytes == {}


@pytest.mark.asyncio
async def test_manual_delete_paragraph_retry_is_idempotent() -> None:
    setup = _setup()
    preparation = _install_delete_paragraph_context(setup)
    request = {
        "subject_id": setup.subject_id,
        "snapshot_id": preparation.snapshot_id,
        "occurrence_id": setup.occurrence_id,
        "actor_id": setup.actor_id,
        "idempotency_key": "manual-delete-retry-0001",
    }

    first = await setup.service.prepare_manual_patch(**request, patch=_delete_patch())
    replay = await setup.service.prepare_manual_patch(**request, patch=_delete_patch())
    assert replay.id == first.id
    assert len(setup.repository.records) == 1

    with pytest.raises(EditorialProposalConflict) as caught:
        await setup.service.prepare_manual_patch(
            **{**request, "snapshot_id": uuid4()},
            patch=_delete_patch(),
        )
    assert caught.value.code == "proposal_idempotency_conflict"


@pytest.mark.asyncio
async def test_manual_delete_paragraph_refuses_deleting_a_mandatory_overview_field() -> None:
    from tests import test_production_synthesis_application as revision_test_support

    setup = _setup()
    preparation = _install_delete_paragraph_context(setup)
    world, article_synthesis, evidence_pack, handle = (
        revision_test_support._targeted_article_revision_fixture()
    )
    content = editorial_proposals.production_synthesis_to_json(article_synthesis)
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
    target_entry = next(
        entry for entry in entries if entry.structural_pointer == "/sections/0/paragraphs/0"
    )
    entries[entries.index(target_entry)] = replace(target_entry, block_id=setup.occurrence_id)
    setup.current_snapshot.block_registry = tuple(entries)
    setup.current_snapshot.synthesis_canonical_sha256 = canonical_sha256
    setup.current_snapshot.publication_kind = "article"
    evidence_ref = evidence_pack.resolve_handle(handle)
    original_context = preparation.paragraph_evidence_context
    assert original_context is not None
    article_context = replace(
        original_context,
        evidence_pack=evidence_pack,
        extraction=world.extraction,
        snapshot=world.snapshot,
        evidence_refs=(evidence_ref,),
        evidence_handles=(handle,),
        publication_kind=PublicationKind.ARTICLE,
    )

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

    class ContextBuilder:
        async def build_manual(self, _subject_id, _occurrence_id):
            return SimpleNamespace(
                proposal_snapshot_id=preparation.snapshot_id,
                paragraph_evidence_context=article_context,
            )

    setup.service._discussion_context_builder = ContextBuilder()
    with pytest.raises(EditorialProposalApplicationError) as caught:
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=preparation.snapshot_id,
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="manual-delete-overview-0001",
            patch=_delete_patch(),
        )

    assert caught.value.code == "manual_edit_structure_forbidden"
    assert caught.value.structure_reason == "overview_field_count_invalid"
    assert setup.repository.records == []


@pytest.mark.parametrize(
    ("model_gateway", "render_service", "expected"),
    ((None, object(), False), (object(), None, False), (object(), object(), True)),
)
def test_manual_delete_capability_requires_the_adoption_dependency_chain(
    model_gateway: object | None,
    render_service: object | None,
    expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.state.uow_factory = object()
    app.state.blob_store = object()
    app.state.publication_render_service = render_service
    if model_gateway is not None:
        app.state.model_gateway = model_gateway
    request = Request({"type": "http", "app": app})
    monkeypatch.setattr(
        editorial_workspace_api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=True),
    )
    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)
    monkeypatch.setattr(
        editorial_workspace_api,
        "_production_artifact_store_for_request",
        lambda _request: object(),
    )
    monkeypatch.setattr(
        editorial_workspace_api, "publication_runtime_for_request", lambda _request: None
    )

    assert editorial_workspace_api._manual_delete_paragraph_path_wired(request) is expected


@pytest.mark.asyncio
async def test_manual_delete_route_maps_structure_refusal_to_closed_french_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ProposalService:
        async def prepare_manual_patch(self, **_kwargs):
            raise EditorialProposalApplicationError(
                "manual_edit_structure_forbidden",
                structure_reason="overview_field_missing:victimologie",
            )

    async def actor_id(_request):
        return uuid4()

    monkeypatch.setattr(
        editorial_workspace_api, "_manual_delete_paragraph_path_wired", lambda _request: True
    )
    monkeypatch.setattr(editorial_workspace_api, "_thread_actor_id", actor_id)
    monkeypatch.setattr(
        editorial_workspace_api,
        "_manual_proposal_service",
        lambda _request: ProposalService(),
    )
    app = FastAPI()
    app.include_router(editorial_workspace_api.router)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        response = await client.post(
            f"/api/subjects/{uuid4()}/editor/blocks/{uuid4()}/delete-paragraph",
            headers={"Idempotency-Key": "manual-delete-route-0001"},
            json={"snapshot_id": str(uuid4())},
        )

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "manual_edit_structure_forbidden",
        "message": (
            "Cette section a une structure fixe : l'ajout ou la modification demandée n'est pas "
            "possible ici."
        ),
        "details": {
            "structure_reason": "overview_field_missing:victimologie",
            "structure_label": "Champ obligatoire absent : Victimologie",
        },
    }
