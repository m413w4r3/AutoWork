from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import Request

from cti_app.api import editorial_workspace as editorial_workspace_api
from cti_app.application.editorial_proposal_adoption import EditorialProposalAdoptionError
from cti_app.application.editorial_proposals import (
    EditorialProposalApplicationError,
    EditorialProposalRead,
    _validate_editorial_text_grounding,
)
from cti_app.application.editorial_revision_effects import EditorialConflictReason
from cti_app.config import Settings
from cti_app.domain.editorial_proposal import (
    EditorialProposalConflict,
    EditorialProposalOrigin,
    HumanOverrideAudit,
    HumanOverrideLiteral,
    ManualUnsupportedLiteral,
    ManualUnsupportedOverride,
)
from cti_app.domain.editorial_workspace import EditorialWorkspaceError
from cti_app.domain.production_editorial_revision import TargetedEditorialRevisionOperation
from cti_app.domain.production_synthesis import EvidenceKind, evidence_ref_sort_key
from tests.test_editorial_proposal_adoption import _fixture as _adoption_fixture
from tests.test_editorial_proposal_preparation import (
    _install_paragraph_proposal_context,
    _install_real_workspace_resolver,
    _setup,
)

_FULLWIDTH_CVE = "ＣＶＥ－２０２４－１２３４"  # noqa: RUF001


def _selected_ip_evidence_ref(context):
    from cti_app.domain.production_synthesis import extraction_evidence_elements

    return next(
        reference
        for reference, payload in extraction_evidence_elements(context.extraction)
        if reference.kind is EvidenceKind.FACT and payload.get("value") == "203.0.113.17"
    )


@pytest.mark.asyncio
async def test_manual_patch_uses_same_validator_and_passes_exact_proposal_to_adoption() -> None:
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch

    setup = _setup()
    preparation, _entries, _content = _install_real_workspace_resolver(setup)
    validated: list[object] = []
    validate = setup.service._validate_result

    def capture(candidate):
        validated.append(candidate)
        return validate(candidate)

    setup.service._validate_result = capture
    proposal = await setup.service.prepare_manual_patch(
        subject_id=setup.subject_id,
        snapshot_id=preparation.snapshot_id,
        occurrence_id=setup.occurrence_id,
        actor_id=setup.actor_id,
        idempotency_key="manual-client-key-0001",
        patch=ManualPatch(
            typed_patch=ManualTextPatch(
                operation=TargetedEditorialRevisionOperation.REWRITE_TITLE,
                text="[Synthetic actor] Manual report",
            )
        ),
    )

    assert len(validated) == 1
    assert proposal.origin is EditorialProposalOrigin.MANUAL_PATCH
    assert proposal.state.value == "proposed"
    assert proposal.thread_id is None
    assert proposal.model_run_id is None
    assert proposal.model_turn_id is None
    assert setup.repository.model_runs == []
    assert setup.thread_events == []

    class AdoptionProbe:
        async def adopt(self, _subject_id, _occurrence_id, proposal_id, **_kwargs):
            assert proposal_id == proposal.id
            return SimpleNamespace(proposal=proposal)

    accepted = await AdoptionProbe().adopt(
        proposal.subject_id,
        proposal.occurrence_id,
        proposal.id,
        actor_id=setup.actor_id,
    )
    assert accepted.proposal is proposal


@pytest.mark.parametrize(
    "text",
    (
        "203 . 0 . 113 . 17 is the new C2 server.",
        "Contact hxxp://evil[.]example for instructions.",
        f"The issue is {_FULLWIDTH_CVE}.",
    ),
)
def test_editorial_grounding_detects_normalized_and_defanged_literals(text: str) -> None:
    with pytest.raises(EditorialProposalApplicationError) as error:
        _validate_editorial_text_grounding(text, admitted_evidence_texts=())

    assert error.value.code == "manual_edit_new_fact_unadmitted"


@pytest.mark.parametrize(
    "text",
    (
        "Le serveur 203.0.113.77.",
        "Le serveur (203.0.113.77).",
        "Le serveur 203.0.113.77, puis un autre.",
    ),
)
def test_editorial_grounding_detects_ipv4_before_sentence_punctuation(text: str) -> None:
    with pytest.raises(EditorialProposalApplicationError) as error:
        _validate_editorial_text_grounding(text, admitted_evidence_texts=())

    assert error.value.code == "manual_edit_new_fact_unadmitted"
    assert error.value.unsupported_literals is not None
    assert [(item["kind"], item["value"]) for item in error.value.unsupported_literals] == [
        ("ipv4", "203.0.113.77")
    ]


def test_editorial_grounding_matches_admitted_evidence_after_normalization() -> None:
    _validate_editorial_text_grounding(
        "The issue is CVE-2024-1234.",
        admitted_evidence_texts=(f"Observed {_FULLWIDTH_CVE} in the report.",),
    )


def test_editorial_grounding_diagnostics_are_bounded_and_conservative() -> None:
    text = " ".join(f"198.51.100.{octet}" for octet in range(1, 22))
    with pytest.raises(EditorialProposalApplicationError) as capped_error:
        _validate_editorial_text_grounding(text, admitted_evidence_texts=())

    assert capped_error.value.unsupported_literals is not None
    assert len(capped_error.value.unsupported_literals) == 20
    assert all(len(item["value"]) <= 256 for item in capped_error.value.unsupported_literals)
    assert all(
        item["start"] is not None and item["end"] is not None
        for item in capped_error.value.unsupported_literals
    )

    defanged_text = "Use hxxp://evil[.]example now."
    with pytest.raises(EditorialProposalApplicationError) as defanged_error:
        _validate_editorial_text_grounding(defanged_text, admitted_evidence_texts=())

    assert defanged_error.value.unsupported_literals is not None
    assert defanged_error.value.unsupported_literals
    assert all(
        item["start"] is not None
        and item["end"] is not None
        and 0 <= item["start"] < item["end"] <= len(defanged_text)
        for item in defanged_error.value.unsupported_literals
    )

    long_domain_text = f"{'a.' * 128}com"
    with pytest.raises(EditorialProposalApplicationError) as long_domain_error:
        _validate_editorial_text_grounding(long_domain_text, admitted_evidence_texts=())

    assert long_domain_error.value.unsupported_literals is not None
    long_domain = next(
        item for item in long_domain_error.value.unsupported_literals if item["kind"] == "domain"
    )
    assert len(long_domain["value"]) == 256
    assert long_domain["start"] == 0
    assert long_domain["end"] == len(long_domain_text)


@pytest.mark.asyncio
async def test_manual_patch_preserves_unresolved_publication_kind_cause() -> None:
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch

    setup = _setup()
    preparation, _entries, _content = _install_real_workspace_resolver(setup)
    workspace_error = EditorialWorkspaceError("publication_kind_unresolved")

    async def resolve_revision_target(**_kwargs):
        raise workspace_error

    setup.service._workspace_service.resolve_revision_target = resolve_revision_target

    with pytest.raises(EditorialProposalApplicationError) as caught:
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=preparation.snapshot_id,
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="manual-client-key-format-01",
            patch=ManualPatch(
                typed_patch=ManualTextPatch(
                    operation=TargetedEditorialRevisionOperation.REWRITE_TITLE,
                    text="[Synthetic actor] Manual report",
                )
            ),
        )

    assert caught.value.code == "publication_kind_unresolved"
    assert caught.value.__cause__ is workspace_error
    assert setup.repository.records == []
    assert setup.blob_bytes == {}


@pytest.mark.parametrize("text", ("nul\x00byte", "right\u202etoleft", "zero\u200bwidth"))
def test_editorial_grounding_rejects_control_and_invisible_format_characters(
    text: str,
) -> None:
    with pytest.raises(EditorialProposalApplicationError) as error:
        _validate_editorial_text_grounding(text, admitted_evidence_texts=())

    assert error.value.code == "manual_edit_patch_invalid"


def test_editorial_grounding_allows_newlines_and_tabs_for_paragraph_text() -> None:
    _validate_editorial_text_grounding(
        "A stylistic correction\nwith a tab\there.",
        admitted_evidence_texts=(),
        allow_newline_tab=True,
    )


def test_editorial_grounding_rejects_newlines_and_tabs_for_title_text() -> None:
    with pytest.raises(EditorialProposalApplicationError) as error:
        _validate_editorial_text_grounding(
            "A title\nwith a tab\there.",
            admitted_evidence_texts=(),
        )

    assert error.value.code == "manual_edit_patch_invalid"


@pytest.mark.parametrize(
    "origin",
    (EditorialProposalOrigin.MANUAL_PATCH, EditorialProposalOrigin.BRIDGE_DRAFT),
)
@pytest.mark.asyncio
async def test_title_rewrite_rejects_unknown_technical_literals_for_every_origin(origin) -> None:
    from cti_app.application.editorial_proposals import _manual_wire_response

    setup = _setup()
    preparation, _handle = _install_paragraph_proposal_context(_setup())
    title = setup.preparation()
    candidate_text = "[Synthetic actor] CVE-2024-1234 incident"
    raw_response = _manual_wire_response(
        target_path="synthesis.title",
        operation=TargetedEditorialRevisionOperation.REWRITE_TITLE,
        base_sha256=title.base_canonical_sha256,
        before_hash=title.before_hash,
        after=candidate_text,
    )
    candidate = replace(
        title,
        strict_wire=True,
        origin=origin,
        paragraph_evidence_context=preparation.paragraph_evidence_context,
        raw_response=raw_response,
    )

    _patch, state, _event, diagnostics = await setup.service._validate_result(candidate)

    assert state.value == "needs_review"
    assert diagnostics["code"] == "manual_edit_new_fact_unadmitted"
    literal_start = candidate_text.index("CVE-2024-1234")
    assert diagnostics["unsupported_literals"] == [
        {
            "kind": "cve",
            "value": "CVE-2024-1234",
            "start": literal_start,
            "end": literal_start + len("CVE-2024-1234"),
        }
    ]
    proposal_view = editorial_workspace_api.EditorialProposalView(
        id=uuid4(),
        subject_id=uuid4(),
        production_run_id=uuid4(),
        occurrence_id=uuid4(),
        thread_id=None,
        origin=origin.value,
        state="needs_review",
        state_version=1,
        operation="rewrite_title",
        base_artifact_id=uuid4(),
        base_artifact_version=1,
        base_canonical_sha256="a" * 64,
        base_text=None,
        patch_sha256=None,
        patch=None,
        diagnostics=diagnostics,
        created_at="2026-11-27T00:00:00Z",
    )
    assert (
        proposal_view.model_dump()["diagnostics"]["unsupported_literals"]
        == diagnostics["unsupported_literals"]
    )


@pytest.mark.asyncio
async def test_bridge_text_refusal_persists_unsupported_literals_in_diagnostics() -> None:
    from cti_app.application.editorial_proposals import _manual_wire_response

    setup = _setup()
    preparation = setup.preparation()
    candidate_text = "[Synthetic actor] CVE-2024-1234 incident"
    raw_response = _manual_wire_response(
        target_path="synthesis.title",
        operation=TargetedEditorialRevisionOperation.REWRITE_TITLE,
        base_sha256=preparation.base_canonical_sha256,
        before_hash=preparation.before_hash,
        after=candidate_text,
    )
    candidate = replace(setup.preparation(raw_response), strict_wire=True)

    proposal = await setup.service.prepare_bridge_result(candidate)

    assert proposal.state.value == "needs_review"
    assert proposal.diagnostics["code"] == "manual_edit_new_fact_unadmitted"
    assert proposal.diagnostics["unsupported_literals"] == [
        {
            "kind": "cve",
            "value": "CVE-2024-1234",
            "start": candidate_text.index("CVE-2024-1234"),
            "end": candidate_text.index("CVE-2024-1234") + len("CVE-2024-1234"),
        }
    ]
    assert setup.repository.records[-1].diagnostics == proposal.diagnostics


@pytest.mark.asyncio
async def test_manual_idempotency_hashes_the_exact_received_text() -> None:
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch

    setup = _setup()
    preparation, _entries, _content = _install_real_workspace_resolver(setup)
    request = {
        "subject_id": setup.subject_id,
        "snapshot_id": preparation.snapshot_id,
        "occurrence_id": setup.occurrence_id,
        "actor_id": setup.actor_id,
        "idempotency_key": "manual-client-key-exact-01",
    }

    def patch(text: str) -> ManualPatch:
        return ManualPatch(
            typed_patch=ManualTextPatch(
                operation=TargetedEditorialRevisionOperation.REWRITE_TITLE,
                text=text,
            )
        )

    await setup.service.prepare_manual_patch(
        **request, patch=patch("[Synthetic actor] Manual report")
    )

    with pytest.raises(EditorialProposalConflict) as error:
        await setup.service.prepare_manual_patch(
            **request,
            patch=patch(" [Synthetic actor] Manual report "),
        )

    assert getattr(error.value, "code", None) == "proposal_idempotency_conflict"


def test_manual_request_hash_preserves_legacy_identity_when_no_refs_are_selected() -> None:
    from cti_app.application.editorial_proposals import _manual_request_sha256

    subject_id, snapshot_id, occurrence_id = uuid4(), uuid4(), uuid4()
    text = "[Synthetic actor] Manual report"
    legacy_identity = {
        "subject_id": str(subject_id),
        "snapshot_id": str(snapshot_id),
        "occurrence_id": str(occurrence_id),
        "operation": TargetedEditorialRevisionOperation.REWRITE_TITLE.value,
        "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }
    legacy_hash = hashlib.sha256(
        json.dumps(legacy_identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    assert (
        _manual_request_sha256(
            subject_id=subject_id,
            snapshot_id=snapshot_id,
            occurrence_id=occurrence_id,
            operation=TargetedEditorialRevisionOperation.REWRITE_TITLE,
            text=text,
        )
        == legacy_hash
    )


@pytest.mark.asyncio
async def test_manual_edit_makes_zero_gateway_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    class Gateway:
        calls = 0

        def __getattr__(self, _name: str):
            def unexpected(*_args, **_kwargs):
                self.calls += 1
                raise AssertionError("manual editing must not call a model gateway")

            return unexpected

    gateway = Gateway()
    setup = _setup()
    preparation, _entries, _content = _install_real_workspace_resolver(setup)
    prepared = []
    acceptance = await _adoption_fixture().adopt()

    class ProposalService:
        async def prepare_manual_patch(self, **kwargs):
            proposal = await setup.service.prepare_manual_patch(**kwargs)
            prepared.append(proposal)
            return proposal

    class AdoptionService:
        async def adopt(self, _subject_id, _occurrence_id, proposal_id, **_kwargs):
            proposal = prepared[-1]
            assert proposal.id == proposal_id
            return SimpleNamespace(
                proposal=proposal,
                artifact=acceptance.artifact,
                snapshot=acceptance.snapshot,
                impact=acceptance.impact,
            )

    async def no_purge(*_args, **_kwargs):
        return None

    monkeypatch.setattr(
        editorial_workspace_api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=True),
    )
    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)
    monkeypatch.setattr(
        editorial_workspace_api,
        "_manual_proposal_service",
        lambda _request: ProposalService(),
        raising=False,
    )
    monkeypatch.setattr(
        editorial_workspace_api,
        "_proposal_adoption_service",
        lambda _request: AdoptionService(),
    )
    monkeypatch.setattr(editorial_workspace_api, "_purge_decided_server_draft", no_purge)

    app = FastAPI()
    app.include_router(editorial_workspace_api.router)

    class IdentityProvider:
        async def current(self):
            return SimpleNamespace(actor_id="dev-analyst")

    app.state.identity_provider = IdentityProvider()
    app.state.model_gateway = gateway

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        response = await client.post(
            f"/api/subjects/{setup.subject_id}/editor/blocks/{setup.occurrence_id}/manual-edit",
            headers={"Idempotency-Key": "manual-client-key-0002"},
            json={
                "snapshot_id": str(preparation.snapshot_id),
                "operation": "rewrite_title",
                "text": "[Synthetic actor] Manual report",
            },
        )

    assert response.status_code == 200, response.text
    assert response.json()["state"] == "accepted"
    assert len(prepared) == 1
    assert prepared[0].thread_id is None
    assert prepared[0].model_run_id is None
    assert gateway.calls == 0


@pytest.mark.asyncio
async def test_unadmitted_new_fact_shows_actionable_error() -> None:
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch

    setup = _setup()
    preparation, evidence_handle = _install_paragraph_proposal_context(setup)
    paragraph_context = preparation.paragraph_evidence_context
    assert paragraph_context is not None

    class ContextBuilder:
        async def build_manual(self, _subject_id, _occurrence_id):
            return SimpleNamespace(
                proposal_snapshot_id=preparation.snapshot_id,
                paragraph_evidence_context=paragraph_context,
            )

    setup.service._discussion_context_builder = ContextBuilder()
    with pytest.raises(EditorialProposalApplicationError) as error:
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=preparation.snapshot_id,
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="manual-client-key-0003",
            patch=ManualPatch(
                typed_patch=ManualTextPatch(
                    operation=TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
                    text="UnsupportedFamilyX controlled the infected environment.",
                )
            ),
        )

    assert evidence_handle
    assert error.value.code == "manual_edit_terms_not_evidenced"
    assert error.value.unsupported_terms == ("UnsupportedFamilyX",)
    assert setup.repository.records == []
    assert setup.blob_bytes == {}
    assert setup.canonical_writes == []


@pytest.mark.parametrize(
    ("failure_code", "include_unsupported_literal"),
    (
        ("manual_edit_new_fact_unadmitted", True),
        ("manual_edit_no_change", False),
    ),
)
@pytest.mark.asyncio
async def test_manual_route_returns_unsupported_literals_only_for_grounding_refusal(
    failure_code: str,
    include_unsupported_literal: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = "The attacker used 203.0.113.17 as its C2 server."
    private_evidence_text = "PRIVATE-EVIDENCE-QUOTE-203.0.113.18"

    class IdentityProvider:
        async def current(self):
            return SimpleNamespace(actor_id="dev-analyst")

    class ProposalService:
        async def prepare_manual_patch(self, **kwargs):
            if include_unsupported_literal:
                _validate_editorial_text_grounding(
                    kwargs["patch"].typed_patch.text,
                    admitted_evidence_texts=(private_evidence_text,),
                )
            raise EditorialProposalApplicationError(failure_code)

    monkeypatch.setattr(
        editorial_workspace_api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=True),
    )
    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)
    monkeypatch.setattr(
        editorial_workspace_api,
        "_manual_proposal_service",
        lambda _request: ProposalService(),
        raising=False,
    )

    app = FastAPI()
    app.include_router(editorial_workspace_api.router)
    app.state.identity_provider = IdentityProvider()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        response = await client.post(
            f"/api/subjects/{uuid4()}/editor/blocks/{uuid4()}/manual-edit",
            headers={"Idempotency-Key": "manual-client-key-unsupported-01"},
            json={
                "snapshot_id": str(uuid4()),
                "operation": "rewrite_paragraph",
                "text": text,
            },
        )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == failure_code
    if include_unsupported_literal:
        start = text.index("203.0.113.17")
        assert detail["details"] == {
            "unsupported_literals": [
                {
                    "kind": "ipv4",
                    "value": "203.0.113.17",
                    "start": start,
                    "end": start + len("203.0.113.17"),
                }
            ]
        }
        assert response.text.count("203.0.113.17") == 1
    else:
        assert "details" not in detail
    assert private_evidence_text not in response.text


@pytest.mark.asyncio
async def test_manual_route_returns_unsupported_terms_without_evidence_excerpts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    terms = ("Cobalt Strike", "UnsupportedFamilyX", "PRIVATE evidence excerpt")

    class IdentityProvider:
        async def current(self):
            return SimpleNamespace(actor_id="dev-analyst")

    class ProposalService:
        async def prepare_manual_patch(self, **kwargs):
            raise EditorialProposalApplicationError(
                "manual_edit_terms_not_evidenced", unsupported_terms=terms
            )

    monkeypatch.setattr(
        editorial_workspace_api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=True),
    )
    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)
    monkeypatch.setattr(
        editorial_workspace_api,
        "_manual_proposal_service",
        lambda _request: ProposalService(),
        raising=False,
    )

    app = FastAPI()
    app.include_router(editorial_workspace_api.router)
    app.state.identity_provider = IdentityProvider()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        response = await client.post(
            f"/api/subjects/{uuid4()}/editor/blocks/{uuid4()}/manual-edit",
            headers={"Idempotency-Key": "manual-client-key-terms-01"},
            json={
                "snapshot_id": str(uuid4()),
                "operation": "rewrite_paragraph",
                "text": "Cobalt Strike was observed.",
            },
        )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "manual_edit_terms_not_evidenced"
    assert detail["message"] == (
        "Le texte mentionne des éléments (noms, entités ou relations) que les preuves "
        "choisies ne soutiennent pas. Joignez une preuve qui les mentionne, ou reformulez."
    )
    assert detail["details"] == {"unsupported_terms": ["Cobalt Strike", "UnsupportedFamilyX"]}
    assert "PRIVATE evidence excerpt" not in response.text


@pytest.mark.asyncio
async def test_manual_route_translates_selected_refs_to_canonical_domain_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subject_id, occurrence_id, snapshot_id = uuid4(), uuid4(), uuid4()
    source_document_id = uuid4()
    selected_ref = {
        "source_document_id": str(source_document_id),
        "kind": "indicator",
        "evidence_key": "a" * 64,
    }
    proposal = SimpleNamespace(id=uuid4(), patch_sha256="b" * 64, state_version=1)
    captured: list[object] = []
    artifact_id, impact_id = uuid4(), uuid4()

    class ProposalService:
        async def prepare_manual_patch(self, **kwargs):
            captured.append(kwargs["patch"].typed_patch.evidence_refs)
            return proposal

    class AdoptionService:
        async def adopt(self, *_args, **_kwargs):
            return SimpleNamespace(
                proposal=proposal,
                artifact=SimpleNamespace(id=artifact_id, version=2),
                snapshot=SimpleNamespace(snapshot_id=snapshot_id),
                impact=SimpleNamespace(impact_id=impact_id, state=SimpleNamespace(value="ready")),
            )

    async def actor_id(_request):
        return uuid4()

    async def no_purge(*_args, **_kwargs):
        return None

    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)
    monkeypatch.setattr(editorial_workspace_api, "_thread_actor_id", actor_id)
    monkeypatch.setattr(
        editorial_workspace_api, "_manual_proposal_service", lambda _request: ProposalService()
    )
    monkeypatch.setattr(
        editorial_workspace_api, "_proposal_adoption_service", lambda _request: AdoptionService()
    )
    monkeypatch.setattr(editorial_workspace_api, "_purge_decided_server_draft", no_purge)
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/manual-edit",
            "headers": [],
            "query_string": b"",
            "server": ("editorial.test", 80),
            "client": ("test", 1),
            "app": FastAPI(),
        }
    )
    payload = editorial_workspace_api.EditorialManualEditRequest(
        snapshot_id=snapshot_id,
        operation="rewrite_paragraph",
        text="A manually revised paragraph.",
        evidence_refs=[selected_ref],
    )

    result = await editorial_workspace_api.manually_edit_editorial_block(
        subject_id,
        occurrence_id,
        request,
        payload,
        "manual-client-key-api-01",
    )

    assert result.state == "accepted"
    assert len(captured) == 1
    assert len(captured[0]) == 1
    reference = captured[0][0]
    assert reference.source_document_id == source_document_id
    assert reference.kind is EvidenceKind.INDICATOR
    assert reference.evidence_key == "a" * 64


@pytest.mark.asyncio
async def test_manual_route_enforces_raw_request_byte_limit_with_specific_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        editorial_workspace_api,
        "get_settings",
        lambda: Settings(_env_file=None, editorial_proposal_accept_enabled=True),
    )
    app = FastAPI()
    app.include_router(editorial_workspace_api.router)
    body = b'{"text":"' + b"x" * editorial_workspace_api._MAX_MANUAL_EDIT_REQUEST_BYTES + b'"}'

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://editorial.test"
    ) as client:
        response = await client.post(
            f"/api/subjects/{uuid4()}/editor/blocks/{uuid4()}/manual-edit",
            headers={
                "Content-Type": "application/json",
                "Idempotency-Key": "manual-client-key-oversize-01",
            },
            content=body,
        )

    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "manual_edit_request_too_large"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_type", "internal_code", "expected_status", "expected_code"),
    [
        (
            error_type,
            internal_code,
            expected_status,
            expected_code,
        )
        for error_type in (EditorialProposalApplicationError, EditorialProposalAdoptionError)
        for internal_code, expected_status, expected_code in (
            ("publication_kind_unresolved", 422, "manual_edit_format_uneditable"),
            ("editorial_read_only", 409, "editorial_read_only"),
            ("proposal_target_mismatch", 422, "manual_edit_target_mismatch"),
            ("manual_edit_override_mismatch", 422, "manual_edit_override_mismatch"),
            ("manual_edit_override_unneeded", 422, "manual_edit_override_unneeded"),
            ("proposal_base_stale", 409, "manual_edit_stale"),
            ("proposal_state_conflict", 409, "manual_edit_stale"),
        )
    ],
)
async def test_manual_route_maps_causes_and_logs_code_reason_and_ids(
    error_type: type[EditorialProposalApplicationError] | type[EditorialProposalAdoptionError],
    internal_code: str,
    expected_status: int,
    expected_code: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    subject_id, occurrence_id = uuid4(), uuid4()
    stale_reason = (
        "test:base_snapshot"
        if internal_code == "proposal_base_stale"
        else EditorialConflictReason.STALE_TRANSITION_CAS_CONFLICT.value
        if internal_code == "proposal_state_conflict"
        else None
    )
    internal_error = error_type(internal_code, reason=stale_reason)

    class ProposalService:
        async def prepare_manual_patch(self, **_kwargs):
            if isinstance(internal_error, EditorialProposalApplicationError):
                raise internal_error
            return SimpleNamespace(id=uuid4(), patch_sha256="a" * 64)

    class AdoptionService:
        async def adopt(self, *_args, **_kwargs):
            raise internal_error

    async def actor_id(_request):
        return uuid4()

    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)
    monkeypatch.setattr(editorial_workspace_api, "_thread_actor_id", actor_id)
    monkeypatch.setattr(
        editorial_workspace_api, "_manual_proposal_service", lambda _request: ProposalService()
    )
    monkeypatch.setattr(
        editorial_workspace_api, "_proposal_adoption_service", lambda _request: AdoptionService()
    )
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/manual-edit",
            "headers": [],
            "query_string": b"",
            "server": ("editorial.test", 80),
            "client": ("test", 1),
            "app": FastAPI(),
        }
    )
    payload = editorial_workspace_api.EditorialManualEditRequest(
        snapshot_id=uuid4(),
        operation="rewrite_title",
        text="Synthetic body text must not be logged",
    )
    caplog.set_level(logging.WARNING, logger=editorial_workspace_api.__name__)

    with pytest.raises(HTTPException) as caught:
        await editorial_workspace_api.manually_edit_editorial_block(
            subject_id,
            occurrence_id,
            request,
            payload,
            "manual-client-key-0001",
        )

    assert caught.value.status_code == expected_status
    assert caught.value.detail["code"] == expected_code
    if internal_code == "proposal_state_conflict":
        assert caught.value.detail["message"] == (
            "Le document a changé. Actualisez l’atelier, puis réappliquez votre brouillon local."  # noqa: RUF001
        )
    if internal_code == "editorial_read_only":
        assert caught.value.detail["message"] == (
            "Cette version est en lecture seule : elle ne peut pas être modifiée."
        )
    assert caught.value.__cause__ is internal_error
    message = caplog.records[-1].getMessage()
    assert internal_code in message
    assert f"reason={stale_reason or 'not_applicable'}" in message
    assert str(subject_id) in message
    assert str(occurrence_id) in message
    assert "Synthetic body text must not be logged" not in message


@pytest.mark.asyncio
async def test_manual_route_keeps_idempotency_conflict_distinct_from_stale(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    subject_id, occurrence_id = uuid4(), uuid4()

    class ProposalService:
        async def prepare_manual_patch(self, **_kwargs):
            raise EditorialProposalConflict()

    async def actor_id(_request):
        return uuid4()

    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)
    monkeypatch.setattr(editorial_workspace_api, "_thread_actor_id", actor_id)
    monkeypatch.setattr(
        editorial_workspace_api, "_manual_proposal_service", lambda _request: ProposalService()
    )
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/manual-edit",
            "headers": [],
            "query_string": b"",
            "server": ("editorial.test", 80),
            "client": ("test", 1),
            "app": FastAPI(),
        }
    )
    payload = editorial_workspace_api.EditorialManualEditRequest(
        snapshot_id=uuid4(), operation="rewrite_title", text="Synthetic replacement"
    )
    caplog.set_level(logging.WARNING, logger=editorial_workspace_api.__name__)

    with pytest.raises(HTTPException) as caught:
        await editorial_workspace_api.manually_edit_editorial_block(
            subject_id,
            occurrence_id,
            request,
            payload,
            "manual-client-key-0001",
        )

    assert caught.value.status_code == 409
    assert caught.value.detail["code"] == "manual_edit_idempotency_conflict"
    assert (
        caplog.records[-1]
        .getMessage()
        .startswith("manual_edit_rejected code=proposal_idempotency_conflict ")
    )


@pytest.mark.asyncio
async def test_manual_route_unexpected_error_logs_safe_traceback_origins(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    sensitive_text = "SYNTHETIC-PRIVATE-MANUAL-TEXT"
    subject_id, occurrence_id = uuid4(), uuid4()

    class IdentityProvider:
        async def current(self):
            return SimpleNamespace(actor_id="dev-analyst")

    class ProposalService:
        async def prepare_manual_patch(self, **kwargs):
            assert kwargs["actor_id"] == uuid5(NAMESPACE_URL, "autowork-actor:dev-analyst")
            raise ValueError(sensitive_text)

    monkeypatch.setattr(editorial_workspace_api, "_proposal_impact_consumer_wired", lambda: True)
    monkeypatch.setattr(
        editorial_workspace_api, "_manual_proposal_service", lambda _request: ProposalService()
    )
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/manual-edit",
            "headers": [],
            "query_string": b"",
            "server": ("editorial.test", 80),
            "client": ("test", 1),
            "app": FastAPI(),
        }
    )
    request.app.state.identity_provider = IdentityProvider()
    payload = editorial_workspace_api.EditorialManualEditRequest(
        snapshot_id=uuid4(), operation="rewrite_title", text=sensitive_text
    )
    caplog.set_level(logging.WARNING, logger=editorial_workspace_api.__name__)

    with pytest.raises(HTTPException) as caught:
        await editorial_workspace_api.manually_edit_editorial_block(
            subject_id,
            occurrence_id,
            request,
            payload,
            "manual-client-key-0001",
        )

    assert caught.value.status_code == 503
    assert caught.value.detail["code"] == "manual_edit_unavailable"
    message = caplog.records[-1].getMessage()
    assert "origin=test_editorial_manual_patch.py:" in message
    assert ":prepare_manual_patch" in message
    assert "previous_origin=editorial_workspace.py:" in message
    assert ":manually_edit_editorial_block" in message
    assert sensitive_text not in message


@pytest.mark.asyncio
async def test_manual_paragraph_rewrite_keeps_admitted_evidence_and_uses_shared_validator() -> None:
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch

    setup = _setup()
    preparation, evidence_handle = _install_paragraph_proposal_context(setup)
    paragraph_context = preparation.paragraph_evidence_context
    assert paragraph_context is not None

    class ContextBuilder:
        async def build_manual(self, _subject_id, _occurrence_id):
            return SimpleNamespace(
                proposal_snapshot_id=preparation.snapshot_id,
                paragraph_evidence_context=paragraph_context,
            )

    setup.service._discussion_context_builder = ContextBuilder()
    proposal = await setup.service.prepare_manual_patch(
        subject_id=setup.subject_id,
        snapshot_id=preparation.snapshot_id,
        occurrence_id=setup.occurrence_id,
        actor_id=setup.actor_id,
        idempotency_key="manual-client-key-0006",
        patch=ManualPatch(
            typed_patch=ManualTextPatch(
                operation=TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
                text="FooRAT appears in the report, as documented.",
            )
        ),
    )

    assert proposal.origin is EditorialProposalOrigin.MANUAL_PATCH
    assert proposal.state.value == "proposed"
    assert proposal.evidence_refs[0]["evidence_key"]
    assert evidence_handle
    assert setup.repository.model_runs == []


@pytest.mark.asyncio
async def test_manual_paragraph_rewrite_rejects_literal_supported_only_outside_target_refs() -> (
    None
):
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch

    setup = _setup()
    preparation, _target_handle = _install_paragraph_proposal_context(setup)
    paragraph_context = preparation.paragraph_evidence_context
    assert paragraph_context is not None

    class ContextBuilder:
        async def build_manual(self, _subject_id, _occurrence_id):
            return SimpleNamespace(
                proposal_snapshot_id=preparation.snapshot_id,
                paragraph_evidence_context=paragraph_context,
            )

    setup.service._discussion_context_builder = ContextBuilder()
    with pytest.raises(EditorialProposalApplicationError) as error:
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=preparation.snapshot_id,
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="manual-client-key-unselected-01",
            patch=ManualPatch(
                typed_patch=ManualTextPatch(
                    operation=TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
                    text="The report identifies 203.0.113.17 as infrastructure.",
                )
            ),
        )

    assert error.value.code == "manual_edit_new_fact_unadmitted"
    assert error.value.unsupported_literals is not None
    assert [(item["kind"], item["value"]) for item in error.value.unsupported_literals] == [
        ("ipv4", "203.0.113.17")
    ]
    assert setup.repository.records == []
    assert setup.blob_bytes == {}


@pytest.mark.asyncio
async def test_manual_paragraph_override_requires_exact_set_and_keeps_evidence_separate() -> None:
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch

    setup = _setup()
    preparation, _target_handle = _install_paragraph_proposal_context(setup)
    paragraph_context = preparation.paragraph_evidence_context
    assert paragraph_context is not None

    class ContextBuilder:
        async def build_manual(self, _subject_id, _occurrence_id):
            return SimpleNamespace(
                proposal_snapshot_id=preparation.snapshot_id,
                paragraph_evidence_context=paragraph_context,
            )

    setup.service._discussion_context_builder = ContextBuilder()
    text = "FooRAT appears in the report (203.0.113.99)."
    proposal = await setup.service.prepare_manual_patch(
        subject_id=setup.subject_id,
        snapshot_id=preparation.snapshot_id,
        occurrence_id=setup.occurrence_id,
        actor_id=setup.actor_id,
        idempotency_key="manual-client-key-override-01",
        patch=ManualPatch(
            typed_patch=ManualTextPatch(
                operation=TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
                text=text,
                unsupported_override=ManualUnsupportedOverride(
                    reason=(
                        "The analyst reviewed this address and accepts the residual uncertainty."
                    ),
                    literals=(ManualUnsupportedLiteral("ipv4", "203.0.113.99"),),
                ),
            )
        ),
    )

    assert proposal.state.value == "proposed"
    audit = proposal.diagnostics["human_override"]
    assert audit["actor_id"] == str(setup.actor_id)
    assert audit["reason"] == (
        "The analyst reviewed this address and accepts the residual uncertainty."
    )
    assert audit["base_synthesis_artifact_id"] == str(preparation.base_artifact_id)
    assert audit["base_synthesis_artifact_version"] == preparation.base_artifact_version
    assert audit["base_synthesis_artifact_sha256"] == preparation.base_canonical_sha256
    assert audit["target_occurrence_id"] == str(setup.occurrence_id)
    assert audit["text_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert audit["literals"] == [
        {
            "kind": "ipv4",
            "value": "203.0.113.99",
            "start": text.index("203.0.113.99"),
            "end": text.index("203.0.113.99") + len("203.0.113.99"),
        }
    ]
    assert proposal.evidence_refs == tuple(
        {
            "source_document_id": str(reference.source_document_id),
            "kind": reference.kind.value,
            "evidence_key": reference.evidence_key,
        }
        for reference in paragraph_context.evidence_refs
    )
    stored_patch = json.loads(setup.blob_bytes[proposal.patch_sha256])
    assert stored_patch["evidence_refs"] == list(proposal.evidence_refs)
    assert "human_override" not in stored_patch
    assert setup.repository.events[-1].diagnostics["human_override"] == audit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "literals",
    (
        (ManualUnsupportedLiteral("ipv4", "203.0.113.17"),),
        (
            ManualUnsupportedLiteral("ipv4", "203.0.113.17"),
            ManualUnsupportedLiteral("cve", "CVE-2099-1234"),
            ManualUnsupportedLiteral("ipv4", "198.51.100.8"),
        ),
        (
            ManualUnsupportedLiteral("ipv4", "203.0.113.98"),
            ManualUnsupportedLiteral("cve", "CVE-2099-1234"),
        ),
    ),
)
async def test_manual_override_missing_extra_or_changed_literal_is_refused(literals) -> None:
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch

    setup = _setup()
    preparation, _target_handle = _install_paragraph_proposal_context(setup)
    paragraph_context = preparation.paragraph_evidence_context
    assert paragraph_context is not None

    class ContextBuilder:
        async def build_manual(self, _subject_id, _occurrence_id):
            return SimpleNamespace(
                proposal_snapshot_id=preparation.snapshot_id,
                paragraph_evidence_context=paragraph_context,
            )

    setup.service._discussion_context_builder = ContextBuilder()
    with pytest.raises(EditorialProposalApplicationError) as error:
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=preparation.snapshot_id,
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="manual-client-key-override-mismatch",
            patch=ManualPatch(
                typed_patch=ManualTextPatch(
                    operation=TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
                    text="203.0.113.99 and CVE-2099-1234 remain unsupported.",
                    unsupported_override=ManualUnsupportedOverride(
                        reason=(
                            "The analyst reviewed the exact values and records the remaining risk."
                        ),
                        literals=literals,
                    ),
                )
            ),
        )

    assert error.value.code == "manual_edit_override_mismatch"
    assert len(error.value.unsupported_literals or ()) == 2
    assert setup.repository.records == []
    assert setup.blob_bytes == {}


@pytest.mark.asyncio
async def test_manual_override_when_no_literal_is_unsupported_is_refused() -> None:
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch

    setup = _setup()
    preparation, _target_handle = _install_paragraph_proposal_context(setup)
    paragraph_context = preparation.paragraph_evidence_context
    assert paragraph_context is not None

    class ContextBuilder:
        async def build_manual(self, _subject_id, _occurrence_id):
            return SimpleNamespace(
                proposal_snapshot_id=preparation.snapshot_id,
                paragraph_evidence_context=paragraph_context,
            )

    setup.service._discussion_context_builder = ContextBuilder()
    with pytest.raises(EditorialProposalApplicationError, match="manual_edit_override_unneeded"):
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=preparation.snapshot_id,
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="manual-client-key-override-unneeded",
            patch=ManualPatch(
                typed_patch=ManualTextPatch(
                    operation=TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
                    text="FooRAT appears in the report.",
                    unsupported_override=ManualUnsupportedOverride(
                        reason=(
                            "The analyst reviewed the exact values and records the remaining risk."
                        ),
                        literals=(ManualUnsupportedLiteral("ipv4", "203.0.113.17"),),
                    ),
                )
            ),
        )


@pytest.mark.asyncio
async def test_manual_override_keeps_unrelated_unsupported_claim_refusal() -> None:
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch

    setup = _setup()
    preparation, _target_handle = _install_paragraph_proposal_context(setup)
    paragraph_context = preparation.paragraph_evidence_context
    assert paragraph_context is not None

    class ContextBuilder:
        async def build_manual(self, _subject_id, _occurrence_id):
            return SimpleNamespace(
                proposal_snapshot_id=preparation.snapshot_id,
                paragraph_evidence_context=paragraph_context,
            )

    setup.service._discussion_context_builder = ContextBuilder()
    with pytest.raises(EditorialProposalApplicationError) as error:
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=preparation.snapshot_id,
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="manual-client-key-override-other-fact",
            patch=ManualPatch(
                typed_patch=ManualTextPatch(
                    operation=TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
                    text="UnadmittedFamilyX used 203.0.113.99 as infrastructure.",
                    unsupported_override=ManualUnsupportedOverride(
                        reason="The analyst reviewed the exact value and records the risk.",
                        literals=(ManualUnsupportedLiteral("ipv4", "203.0.113.99"),),
                    ),
                )
            ),
        )

    assert error.value.code == "manual_edit_terms_not_evidenced"
    assert error.value.unsupported_terms == ("UnadmittedFamilyX",)
    assert setup.repository.records == []


def test_manual_override_requires_a_nonempty_twenty_character_justification() -> None:
    with pytest.raises(ValueError):
        editorial_workspace_api.EditorialManualUnsupportedOverrideRequest(
            reason="Too short",
            literals=[{"kind": "ipv4", "value": "203.0.113.17"}],
        )


def test_manual_request_hash_changes_when_override_reason_changes() -> None:
    from cti_app.application.editorial_proposals import _manual_request_sha256

    subject_id, snapshot_id, occurrence_id = uuid4(), uuid4(), uuid4()
    literal = ManualUnsupportedLiteral("ipv4", "203.0.113.17")
    first = ManualUnsupportedOverride(
        reason="The analyst reviewed the exact values and records the remaining risk.",
        literals=(literal,),
    )
    second = ManualUnsupportedOverride(
        reason="The analyst reviewed the exact values and accepts this residual risk.",
        literals=(literal,),
    )
    common = {
        "subject_id": subject_id,
        "snapshot_id": snapshot_id,
        "occurrence_id": occurrence_id,
        "operation": TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
        "text": "203.0.113.17 remains unsupported.",
    }

    assert _manual_request_sha256(**common, unsupported_override=first) != _manual_request_sha256(
        **common, unsupported_override=second
    )


def test_proposal_read_api_exposes_a_typed_human_override() -> None:
    actor_id = uuid4()
    override = HumanOverrideAudit(
        actor_id=actor_id,
        reason="The analyst reviewed the value and records the remaining uncertainty.",
        literals=(HumanOverrideLiteral("ipv4", "203.0.113.17", 0, 12),),
        request_sha256="a" * 64,
        base_synthesis_artifact_id=uuid4(),
        base_synthesis_artifact_version=1,
        base_synthesis_artifact_sha256="b" * 64,
        target_occurrence_id=uuid4(),
        text_sha256="c" * 64,
        created_at=datetime.now(UTC),
    )
    read = EditorialProposalRead(
        id=uuid4(),
        subject_id=uuid4(),
        production_run_id=uuid4(),
        occurrence_id=override.target_occurrence_id,
        thread_id=None,
        origin="manual_patch",
        state="proposed",
        state_version=1,
        operation="rewrite_paragraph",
        base_artifact_id=override.base_synthesis_artifact_id,
        base_artifact_version=1,
        base_canonical_sha256=override.base_synthesis_artifact_sha256,
        base_text=None,
        patch_sha256=None,
        patch=None,
        diagnostics={},
        human_override=override,
        created_at=override.created_at.isoformat(),
    )

    view = editorial_workspace_api.EditorialProposalView.model_validate(read, from_attributes=True)

    assert view.human_override is not None
    assert view.human_override.actor_id == actor_id
    assert view.human_override.reason == override.reason
    assert view.human_override.literals[0].value == "203.0.113.17"


@pytest.mark.asyncio
async def test_manual_paragraph_rewrite_accepts_selected_subject_evidence_and_persists_union() -> (
    None
):
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch

    setup = _setup()
    preparation, _target_handle = _install_paragraph_proposal_context(setup)
    paragraph_context = preparation.paragraph_evidence_context
    assert paragraph_context is not None
    selected_ref = _selected_ip_evidence_ref(paragraph_context)
    assert selected_ref not in paragraph_context.evidence_refs

    class ContextBuilder:
        async def build_manual(self, _subject_id, _occurrence_id):
            return SimpleNamespace(
                proposal_snapshot_id=preparation.snapshot_id,
                paragraph_evidence_context=paragraph_context,
            )

    setup.service._discussion_context_builder = ContextBuilder()
    proposal = await setup.service.prepare_manual_patch(
        subject_id=setup.subject_id,
        snapshot_id=preparation.snapshot_id,
        occurrence_id=setup.occurrence_id,
        actor_id=setup.actor_id,
        idempotency_key="manual-client-key-selected-01",
        patch=ManualPatch(
            typed_patch=ManualTextPatch(
                operation=TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
                text="The report identifies 203.0.113.17 as infrastructure.",
                evidence_refs=(selected_ref,),
            )
        ),
    )

    expected_refs = tuple(
        {
            "source_document_id": str(reference.source_document_id),
            "kind": reference.kind.value,
            "evidence_key": reference.evidence_key,
        }
        for reference in sorted(
            set(paragraph_context.evidence_refs) | {selected_ref}, key=evidence_ref_sort_key
        )
    )
    assert proposal.state.value == "proposed"
    assert proposal.evidence_refs == expected_refs
    assert proposal.patch_sha256 is not None
    stored_patch = json.loads(setup.blob_bytes[proposal.patch_sha256])
    assert stored_patch["evidence_refs"] == list(expected_refs)


@pytest.mark.asyncio
async def test_manual_paragraph_rewrite_attaches_selected_ref_without_grounding_a_literal() -> None:
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch

    setup = _setup()
    preparation, _target_handle = _install_paragraph_proposal_context(setup)
    paragraph_context = preparation.paragraph_evidence_context
    assert paragraph_context is not None
    selected_ref = _selected_ip_evidence_ref(paragraph_context)

    class ContextBuilder:
        async def build_manual(self, _subject_id, _occurrence_id):
            return SimpleNamespace(
                proposal_snapshot_id=preparation.snapshot_id,
                paragraph_evidence_context=paragraph_context,
            )

    setup.service._discussion_context_builder = ContextBuilder()
    proposal = await setup.service.prepare_manual_patch(
        subject_id=setup.subject_id,
        snapshot_id=preparation.snapshot_id,
        occurrence_id=setup.occurrence_id,
        actor_id=setup.actor_id,
        idempotency_key="manual-client-key-irrelevant-01",
        patch=ManualPatch(
            typed_patch=ManualTextPatch(
                operation=TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
                text="FooRAT appears in the report, as documented.",
                evidence_refs=(selected_ref,),
            )
        ),
    )

    assert proposal.state.value == "proposed"
    assert {item["evidence_key"] for item in proposal.evidence_refs} == {
        reference.evidence_key for reference in (*paragraph_context.evidence_refs, selected_ref)
    }


@pytest.mark.asyncio
async def test_manual_paragraph_rewrite_rejects_reference_outside_current_evidence_pool() -> None:
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch
    from cti_app.domain.production_synthesis import ExtractionEvidenceRefV1

    setup = _setup()
    preparation, _target_handle = _install_paragraph_proposal_context(setup)
    paragraph_context = preparation.paragraph_evidence_context
    assert paragraph_context is not None

    class ContextBuilder:
        async def build_manual(self, _subject_id, _occurrence_id):
            return SimpleNamespace(
                proposal_snapshot_id=preparation.snapshot_id,
                paragraph_evidence_context=paragraph_context,
            )

    setup.service._discussion_context_builder = ContextBuilder()
    unknown_ref = ExtractionEvidenceRefV1(
        source_document_id=uuid4(),
        kind=EvidenceKind.FACT,
        evidence_key="f" * 64,
    )
    with pytest.raises(EditorialProposalApplicationError) as error:
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=preparation.snapshot_id,
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="manual-client-key-unknown-01",
            patch=ManualPatch(
                typed_patch=ManualTextPatch(
                    operation=TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
                    text="The report discusses FooRAT.",
                    evidence_refs=(unknown_ref,),
                )
            ),
        )

    assert error.value.code == "manual_edit_evidence_not_admitted"
    assert setup.repository.records == []
    assert setup.blob_bytes == {}


@pytest.mark.asyncio
async def test_manual_retry_with_changed_evidence_refs_conflicts_instead_of_aliasing() -> None:
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch

    setup = _setup()
    preparation, _target_handle = _install_paragraph_proposal_context(setup)
    paragraph_context = preparation.paragraph_evidence_context
    assert paragraph_context is not None
    selected_ref = _selected_ip_evidence_ref(paragraph_context)
    existing_ref = paragraph_context.evidence_refs[0]

    class ContextBuilder:
        async def build_manual(self, _subject_id, _occurrence_id):
            return SimpleNamespace(
                proposal_snapshot_id=preparation.snapshot_id,
                paragraph_evidence_context=paragraph_context,
            )

    setup.service._discussion_context_builder = ContextBuilder()

    def patch(reference):
        return ManualPatch(
            typed_patch=ManualTextPatch(
                operation=TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
                text="The report identifies 203.0.113.17 as infrastructure.",
                evidence_refs=(reference,),
            )
        )

    await setup.service.prepare_manual_patch(
        subject_id=setup.subject_id,
        snapshot_id=preparation.snapshot_id,
        occurrence_id=setup.occurrence_id,
        actor_id=setup.actor_id,
        idempotency_key="manual-client-key-changed-01",
        patch=patch(selected_ref),
    )
    with pytest.raises(EditorialProposalConflict) as error:
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=preparation.snapshot_id,
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="manual-client-key-changed-01",
            patch=patch(existing_ref),
        )

    assert error.value.code == "proposal_idempotency_conflict"
    assert len(setup.repository.records) == 1


@pytest.mark.asyncio
async def test_manual_style_rewrite_allows_paragraph_without_admitted_references() -> None:
    from cti_app.application.editorial_workspace.registry import registry_hash
    from cti_app.application.production_artifact_store import ProductionArtifactStore
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch
    from cti_app.domain.editorial_workspace import (
        EditorialBlockKind,
        bootstrap_block_registry,
    )

    setup = _setup()
    preparation, _handle = _install_paragraph_proposal_context(setup)
    context = preparation.paragraph_evidence_context
    assert context is not None
    context_without_refs = replace(context, evidence_refs=(), evidence_handles=())
    base_content = dict(preparation.base_content)
    base_content["lead"] = [{**base_content["lead"][0], "evidence_refs": []}]
    base_sha256 = hashlib.sha256(
        ProductionArtifactStore.canonical_json_bytes(base_content)
    ).hexdigest()
    entries = list(
        bootstrap_block_registry(
            artifact_id=preparation.base_artifact_id,
            canonical_sha256=base_sha256,
            source_stage="synthesis",
            canonical_content=base_content,
        )
    )
    lead_entry = next(entry for entry in entries if entry.kind is EditorialBlockKind.LEAD_PARAGRAPH)
    entries[entries.index(lead_entry)] = replace(lead_entry, block_id=setup.occurrence_id)
    setup.current_snapshot.block_registry = tuple(entries)
    setup.current_snapshot.synthesis_canonical_sha256 = base_sha256
    setup.current_snapshot.registry_hash = registry_hash(tuple(entries))

    async def load_current(_subject_id):
        return {}, setup.current_snapshot, base_content, True

    setup.service._workspace_service._load_current = load_current

    class ContextBuilder:
        async def build_manual(self, _subject_id, _occurrence_id):
            return SimpleNamespace(
                proposal_snapshot_id=preparation.snapshot_id,
                paragraph_evidence_context=context_without_refs,
            )

    setup.service._discussion_context_builder = ContextBuilder()
    proposal = await setup.service.prepare_manual_patch(
        subject_id=setup.subject_id,
        snapshot_id=preparation.snapshot_id,
        occurrence_id=setup.occurrence_id,
        actor_id=setup.actor_id,
        idempotency_key="manual-client-key-empty-refs-01",
        patch=ManualPatch(
            typed_patch=ManualTextPatch(
                operation=TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
                text="A stylistic correction without a new technical fact.",
            )
        ),
    )

    assert proposal.state.value == "proposed"
    assert proposal.evidence_refs == ()
    assert setup.repository.model_runs == []


@pytest.mark.asyncio
async def test_manual_patch_rejects_noop_and_stale_snapshot_without_writes() -> None:
    from cti_app.domain.editorial_proposal import ManualPatch, ManualTextPatch

    setup = _setup()
    preparation, _entries, content = _install_real_workspace_resolver(setup)
    workspace = setup.service._workspace_service
    resolve_current = workspace.resolve_revision_target

    async def resolve_revision_target(**kwargs):
        if kwargs["snapshot_id"] != preparation.snapshot_id:
            from cti_app.domain.editorial_workspace import EditorialWorkspaceError

            raise EditorialWorkspaceError("editorial_snapshot_stale")
        return await resolve_current(**kwargs)

    workspace.resolve_revision_target = resolve_revision_target
    current_title = content["title"]
    with pytest.raises(EditorialProposalApplicationError) as no_op:
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=preparation.snapshot_id,
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="manual-client-key-0004",
            patch=ManualPatch(
                typed_patch=ManualTextPatch(
                    operation=TargetedEditorialRevisionOperation.REWRITE_TITLE,
                    text=current_title,
                )
            ),
        )
    assert no_op.value.code == "manual_edit_no_change"

    with pytest.raises(EditorialProposalApplicationError) as stale:
        await setup.service.prepare_manual_patch(
            subject_id=setup.subject_id,
            snapshot_id=uuid4(),
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="manual-client-key-0005",
            patch=ManualPatch(
                typed_patch=ManualTextPatch(
                    operation=TargetedEditorialRevisionOperation.REWRITE_TITLE,
                    text="[Synthetic actor] Manual report",
                )
            ),
        )
    assert stale.value.code == "proposal_base_stale"
    assert stale.value.reason == "workspace:snapshot_stale"
    assert "Manual report" not in stale.value.reason
    assert setup.repository.records == []
    assert setup.blob_bytes == {}


@pytest.mark.asyncio
async def test_visual_revision_preparation_fails_closed_without_pinned_loader() -> None:
    from cti_app.domain.editorial_enrichment_patch import (
        ReviseChartPatch,
        UpdateVisualCaptionPatch,
    )
    from cti_app.domain.production_editorial_enrichment import (
        ChartKind,
        ChartPointV1,
        ChartSpecV1,
        EditorialAnalyticPurposeV1,
        EditorialEnrichmentElementKind,
        EnrichmentPlacementKind,
        EnrichmentPlacementV1,
    )
    from cti_app.domain.production_synthesis import extraction_evidence_refs_v1
    from tests.test_production_editorial_enrichment import _extraction

    setup = _setup()
    extraction = _extraction()
    ref = extraction_evidence_refs_v1(extraction)[0]
    caption = UpdateVisualCaptionPatch(
        element_kind=EditorialEnrichmentElementKind.TABLE,
        element_key="table_one",
        caption="Nouvelle légende",
    )
    with pytest.raises(EditorialProposalApplicationError) as unavailable:
        await setup.service.prepare_visual_revision(
            subject_id=setup.subject_id,
            snapshot_id=uuid4(),
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="visual-preparation-key-001",
            patch=caption,
        )
    assert unavailable.value.code == "proposal_base_unavailable"

    with pytest.raises(EditorialProposalApplicationError) as invalid_key:
        await setup.service.prepare_visual_revision(
            subject_id=setup.subject_id,
            snapshot_id=uuid4(),
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="short",
            patch=caption,
        )
    assert invalid_key.value.code == "idempotency_key_invalid"

    chart = ChartSpecV1(
        key="chart_one",
        kind=ChartKind.TIMELINE,
        title="Timeline chart",
        caption="Chart caption",
        placement=EnrichmentPlacementV1(EnrichmentPlacementKind.AFTER_LEAD),
        purpose=EditorialAnalyticPurposeV1(
            question="Which synthetic steps are ordered?",
            available_data="Synthetic evidence.",
            comprehension_gain="A compact timeline.",
            scope="Synthetic only.",
            evidence_refs=(ref,),
            knowledge_limits="Synthetic only.",
            placement_reason="Synthetic only.",
        ),
        points=(
            ChartPointV1(
                label="First observed",
                date="2026-01-01",
                series="Documented events",
                evidence_refs=(ref,),
            ),
        ),
    )
    with pytest.raises(EditorialProposalApplicationError) as unsupported:
        await setup.service.prepare_visual_revision(
            subject_id=setup.subject_id,
            snapshot_id=uuid4(),
            occurrence_id=setup.occurrence_id,
            actor_id=setup.actor_id,
            idempotency_key="visual-preparation-key-002",
            patch=ReviseChartPatch(element_key="chart_one", chart=chart),
        )
    # F2-03b implements the chart variant, so without a pinned loader the
    # service fails closed on its unavailable dependencies instead of the
    # former unsupported-operation placeholder.
    assert unsupported.value.code == "proposal_base_unavailable"
    assert setup.repository.records == []
    assert setup.blob_bytes == {}
