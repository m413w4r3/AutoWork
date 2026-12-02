"""Task-scoped advisor consultation oracles (M24.1 F4-D B3).

No live Bridge: the composition's invocation service is a scripted in-memory
advisor that mirrors the real attribution and idempotency contract.  The route
must reuse exactly one ``advisor.consult`` invocation, attribute it to the
human requester plus ``context_task_id``, and never mutate the task.
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
from fastapi import FastAPI
from httpx import ASGITransport

from cti_app.api.investigation_task_consultations import (
    router as task_consultations_router,
)
from cti_app.application.external_effects import advisor_disclosure_policy
from cti_app.application.identity import LocalIdentityProvider
from cti_app.application.investigation_advisor_tools import (
    sanitize_advisor_task_context,
)
from cti_app.application.investigation_persistence import (
    InMemoryEvidenceObservationRepository,
    InMemoryInvestigationTaskRepository,
    InMemoryToolInvocationRepository,
    InMemoryWorkContributionRepository,
)
from cti_app.application.investigation_service import InvestigationService
from cti_app.application.investigation_task_context import (
    TaskContextBundle,
    project_task_context_preview,
)
from cti_app.application.investigation_tools import ToolResult
from cti_app.application.operator_tool_invocation import (
    OperatorToolInvocationError,
    OperatorToolInvocationResult,
    OperatorToolInvocationService,
    _require_safe_operator_payload,
    operator_request_identity,
)
from cti_app.config import Settings
from cti_app.domain.investigation import (
    DisclosureBounds,
    EnvelopeAuthorityKind,
    EvidenceKind,
    EvidenceObservation,
    InvestigationBudget,
    InvestigationEnvelope,
    TLPLevel,
    ToolInvocation,
    ToolInvocationActorKind,
    ToolInvocationStatus,
    canonical_json_bytes,
)
from cti_app.domain.investigation_task import (
    InvestigationTaskV1,
    ResultVerificationStatus,
    TaskActor,
    TaskActorKind,
    TaskPriority,
    TaskStatus,
)
from cti_app.domain.work_contribution import (
    WorkContributionCategory,
    WorkContributionImportStatus,
    WorkContributionOrigin,
    WorkContributionV1,
)

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
INVESTIGATION_ID = UUID("00000000-0000-0000-0000-000000000801")
ADVISOR_SCHEMA_VERSION = "advisor-consult.v1"


def _make_task(
    *,
    task_id: UUID | None = None,
    task_key: str = "lead-chargeur",
    status: TaskStatus = TaskStatus.READY,
    investigation_id: UUID = INVESTIGATION_ID,
) -> InvestigationTaskV1:
    return InvestigationTaskV1(
        id=task_id or uuid4(),
        investigation_id=investigation_id,
        task_key=task_key,
        title="Analyser le chargeur",
        question="Quel chargeur produit le second étage ?",
        objective="Confirmer la chaîne d'infection depuis les octets observés.",
        priority=TaskPriority.HIGH,
        status=status,
        status_version=1,
        result_verification_status=ResultVerificationStatus.UNVERIFIED,
        created_by=TaskActor(kind=TaskActorKind.SYSTEM, actor_id="plan_accept:test"),
        claim_refs=("S1P1",),
        expected_outputs=("note de synthèse",),
        created_at=NOW,
        updated_at=NOW,
    )


def _make_contribution(*, task_id: UUID, key: str, relpath: str) -> WorkContributionV1:
    file_sha256 = hashlib.sha256(key.encode()).hexdigest()
    return WorkContributionV1(
        investigation_id=INVESTIGATION_ID,
        workspace_id="workspace-1",
        workspace_revision_id=f"revision-{key}",
        file_relpath=relpath,
        file_sha256=file_sha256,
        observed_at=NOW,
        origin=WorkContributionOrigin.HUMAN,
        idempotency_key=f"contribution-{key}",
        category=WorkContributionCategory.WORK_CONTRIBUTION,
        task_id=task_id,
        content_blob_id=uuid4(),
        content_sha256=file_sha256,
        import_status=WorkContributionImportStatus.IMPORTED,
    )


class _Investigations:
    def __init__(self) -> None:
        self.row = SimpleNamespace(
            id=INVESTIGATION_ID,
            subject_id=uuid4(),
            production_run_id=uuid4(),
            synthesis_artifact_id=uuid4(),
        )

    async def get(self, investigation_id: UUID) -> Any:
        return self.row if investigation_id == INVESTIGATION_ID else None


class _Decisions:
    def __init__(self) -> None:
        self.rows: list[Any] = []

    async def append(self, decision: Any) -> None:
        self.rows.append(decision)

    async def list_for_investigation(self, investigation_id: UUID) -> tuple[Any, ...]:
        return tuple(item for item in self.rows if item.investigation_id == investigation_id)


class _ArtifactStore:
    def __init__(self) -> None:
        self.payloads: dict[UUID, dict[str, Any]] = {}

    async def read_json(self, blob_id: UUID, *, max_bytes: int | None = None) -> dict[str, Any]:
        del max_bytes
        return dict(self.payloads.get(blob_id, {}))


class _ArticleSnapshots:
    def __init__(self, anchors: tuple[Any, ...]) -> None:
        self.snapshot = SimpleNamespace(
            article=SimpleNamespace(publication_anchors=anchors),
            tlp="clear",
            external_llm_allowed=True,
            do_not_submit=True,
        )

    async def resolve(self, synthesis_artifact_id: UUID) -> Any:
        del synthesis_artifact_id
        return self.snapshot


class _Envelopes:
    def __init__(self) -> None:
        self.row = InvestigationEnvelope(
            investigation_id=INVESTIGATION_ID,
            allowed_providers=("bridge",),
            budget=InvestigationBudget(),
            acquire_hits_allowed=False,
            disclosure=DisclosureBounds(
                tlp=TLPLevel.CLEAR,
                do_not_submit=True,
                external_llm_allowed=True,
            ),
            approval_decision_id=uuid4(),
            approval_actor_id="analyst:test",
        )

    async def get(self, investigation_id: UUID) -> Any:
        return self.row if investigation_id == INVESTIGATION_ID else None


class _Store:
    def __init__(self, *, anchors: tuple[Any, ...] = ()) -> None:
        self.investigations = _Investigations()
        self.invocations = InMemoryToolInvocationRepository()
        self.observations = InMemoryEvidenceObservationRepository()
        self.tasks = InMemoryInvestigationTaskRepository()
        self.contributions = InMemoryWorkContributionRepository()
        self.decisions = _Decisions()
        self.envelopes = _Envelopes()
        self.artifact_store = _ArtifactStore()
        self.article_snapshots = _ArticleSnapshots(anchors)

    def uow(self) -> _Uow:
        return _Uow(self)


class _Uow:
    def __init__(self, store: _Store) -> None:
        self.analyst_investigations = store.investigations
        self.tool_invocations = store.invocations
        self.evidence_observations = store.observations
        self.investigation_tasks = store.tasks
        self.work_contributions = store.contributions
        self.analyst_decisions = store.decisions
        self.investigation_envelopes = store.envelopes

    async def __aenter__(self) -> _Uow:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    async def commit(self) -> None:
        return None


class _TaskAdvisorService:
    """Scripted ``advisor.consult``: real attribution, idempotency and journal."""

    def __init__(self, store: _Store) -> None:
        self.store = store
        self.calls: list[dict[str, Any]] = []
        self.preview_calls: list[dict[str, Any]] = []
        self._by_key: dict[str, ToolInvocation] = {}
        self.restricted_reference_values: frozenset[str] = frozenset()

    async def restricted_task_context_reference_values(
        self,
        _investigation_id: UUID,
        _subject_id: UUID,
        _envelope: Any,
        _references: tuple[str, ...],
    ) -> frozenset[str]:
        return self.restricted_reference_values

    async def preview_dossier(self, arguments: dict[str, Any], _context: Any) -> ToolResult:
        self.preview_calls.append(dict(arguments))
        return ToolResult(
            ToolInvocationStatus.SUCCEEDED,
            output={
                "advisor_status": "preview_ready",
                "dossier_sha256": "e" * 64,
                "dossier_preview": {
                    "included": [
                        {
                            "identifier": "11111111-1111-4111-8111-111111111111",
                            "sha256": "f" * 64,
                            "alias": "E1",
                        }
                    ],
                    "omitted": [
                        {
                            "identifier": "22222222-2222-4222-8222-222222222222",
                            "sha256": "a" * 64,
                            "reason_code": "vt_report_unverified",
                            "reason": "Rapport VT non vérifié.",
                        }
                    ],
                },
            },
        )

    async def bridge_advisor_disclosure_allowed(self, snapshot: Any, envelope: Any) -> bool:
        return InvestigationService.bridge_disclosure_allowed(snapshot, envelope)

    async def invoke(self, **kwargs: Any) -> OperatorToolInvocationResult:
        self.calls.append(dict(kwargs))
        # Mirror the production payload veto: the persisted invocation must
        # never accept a credential-like argument.
        try:
            _require_safe_operator_payload(
                {"arguments": dict(kwargs["arguments"]), "purpose": kwargs["purpose"]}
            )
        except ValueError:
            raise OperatorToolInvocationError(
                "operator_payload_invalid_or_sensitive", 422
            ) from None
        idempotency_key = kwargs["idempotency_key"]
        request_identity = kwargs.get("request_identity")
        _, operation_key = operator_request_identity(
            investigation_id=INVESTIGATION_ID,
            tool_name=kwargs["tool_name"],
            schema_version=kwargs["schema_version"],
            purpose=kwargs["purpose"],
            expected_version=kwargs["expected_version"],
            idempotency_key=idempotency_key,
            arguments=None if request_identity is not None else dict(kwargs["arguments"]),
            request=request_identity,
        )
        existing = self._by_key.get(idempotency_key)
        if existing is not None:
            if existing.operation_key != operation_key:
                raise OperatorToolInvocationError("idempotency_conflict", 409)
            return self._result(existing, kwargs=kwargs, replay=True)
        invocation = ToolInvocation(
            investigation_id=INVESTIGATION_ID,
            operation_key=operation_key,
            tool_name=kwargs["tool_name"],
            schema_version=kwargs["schema_version"],
            normalized_parameters=dict(kwargs["arguments"]),
            purpose=kwargs["purpose"],
            status=ToolInvocationStatus.SUCCEEDED,
            actor_kind=kwargs.get("requester_actor_kind"),
            actor_id=kwargs.get("actor_id"),
            task_id=kwargs.get("task_id"),
            agent_session_id=kwargs.get("agent_session_id"),
            context_task_id=kwargs.get("context_task_id"),
            created_at=NOW,
            updated_at=NOW,
        )
        await self.store.invocations.add_if_absent(invocation)
        self._by_key[idempotency_key] = invocation
        return self._result(invocation, kwargs=kwargs, replay=False)

    def _result(
        self,
        invocation: ToolInvocation,
        *,
        kwargs: dict[str, Any],
        replay: bool,
    ) -> OperatorToolInvocationResult:
        return OperatorToolInvocationResult(
            investigation_id=INVESTIGATION_ID,
            working_state_version=kwargs["expected_version"],
            working_state_sha256="d" * 64,
            invocation=invocation,
            error_code=None,
            job_id=None,
            idempotent_replay=replay,
            output={},
        )


class _CompositionFactory:
    def __init__(self, store: _Store, service: _TaskAdvisorService) -> None:
        self.store = store
        self.service = service
        self.artifact_store = store.artifact_store
        self.article_snapshots = store.article_snapshots
        self.settings = SimpleNamespace(advisor_disclosure_profile=None)

    def build(self, uow: _Uow, investigation_id: UUID, *, operator_mode: bool = False) -> Any:
        del uow, investigation_id, operator_mode
        return SimpleNamespace(
            operator_tool_invocations=self.service,
            advisor_tool=self.service,
            service=SimpleNamespace(
                unapproved_budget_for=lambda _investigation: InvestigationBudget()
            ),
            available_capabilities=frozenset({"bridge.advisor"}),
            unavailable_tool_reasons={},
        )


class _SyncClient:
    def __init__(self, app: FastAPI) -> None:
        self.app = app

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        async def send() -> httpx.Response:
            async with httpx.AsyncClient(
                transport=ASGITransport(app=self.app), base_url="http://test"
            ) as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(send())

    def get(self, path: str, **kwargs: Any) -> httpx.Response:
        return self._request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> httpx.Response:
        return self._request("POST", path, **kwargs)


def _client(store: _Store) -> tuple[_SyncClient, _TaskAdvisorService]:
    service = _TaskAdvisorService(store)
    app = FastAPI()
    app.include_router(task_consultations_router)
    app.state.uow_factory = store.uow
    app.state.investigation_composition_factory = _CompositionFactory(store, service)
    app.state.identity_provider = LocalIdentityProvider("analyst:test")
    app.state.settings = Settings(_env_file=None)
    return _SyncClient(app), service


def _seed_prior_consultation(store: _Store, *, task_id: UUID) -> ToolInvocation:
    call_id = uuid4()
    response_id = uuid4()
    call_blob_id = uuid4()
    response_blob_id = uuid4()
    response_text = "Réponse Bridge précédente non fiable."
    response_sha256 = hashlib.sha256(response_text.encode("utf-8")).hexdigest()
    prior = ToolInvocation(
        investigation_id=INVESTIGATION_ID,
        operation_key="operator:prior-consultation:payload",
        tool_name="advisor.consult",
        schema_version=ADVISOR_SCHEMA_VERSION,
        normalized_parameters={
            "consultation_type": "critique",
            "question": "Question précédente",
            "expected_dossier_sha256": "d" * 64,
        },
        purpose="Consultation précédente",
        status=ToolInvocationStatus.SUCCEEDED,
        actor_kind=ToolInvocationActorKind.HUMAN,
        actor_id="analyst:prior",
        context_task_id=task_id,
        response_refs=(call_id, response_id),
        created_at=NOW - timedelta(minutes=5),
        updated_at=NOW - timedelta(minutes=5),
    )
    asyncio.run(store.invocations.add_if_absent(prior))
    store.artifact_store.payloads[call_blob_id] = {
        "schema": "operator-advisor-call.v1",
        "consultation_type": "critique",
        "output": {
            "parse_status": "parsed",
            "readable": True,
            "usable": True,
            "advisory_text": "[UNTRUSTED ADVISORY]\nRéponse Bridge précédente non fiable.",
            "output_sha256": response_sha256,
            "extracted_elements": {},
        },
    }
    store.artifact_store.payloads[response_blob_id] = {
        "schema": "operator-advisor-response-link.v1",
        "stage": "response_received",
        "raw_response_sha256": response_sha256,
    }
    asyncio.run(
        store.observations.append_if_absent(
            EvidenceObservation(
                id=call_id,
                investigation_id=INVESTIGATION_ID,
                kind=EvidenceKind.OTHER,
                blob_id=call_blob_id,
                sha256="a" * 64,
                source="advisor.consult",
                source_version=ADVISOR_SCHEMA_VERSION,
                observed_at=NOW - timedelta(minutes=5),
                object_type="advisor_call",
                object_id=f"advisor-{prior.id}-call",
                invocation_ref=prior.id,
                limitations=(
                    "Bridge output is untrusted advisory text and is not canonical analysis.",
                ),
            )
        )
    )
    asyncio.run(
        store.observations.append_if_absent(
            EvidenceObservation(
                id=response_id,
                investigation_id=INVESTIGATION_ID,
                kind=EvidenceKind.OTHER,
                blob_id=response_blob_id,
                sha256="b" * 64,
                source="advisor.consult.response",
                source_version=ADVISOR_SCHEMA_VERSION,
                observed_at=NOW - timedelta(minutes=5),
                object_type="advisor_response_received",
                object_id=f"advisor-{prior.id}-response",
                invocation_ref=prior.id,
                limitations=(
                    "Raw Bridge text is untrusted advisory material, not canonical analysis.",
                ),
            )
        )
    )
    return prior


def test_task_context_preview_masks_sample_aliases_and_keeps_context_digest() -> None:
    restricted_sample_id = "restricted-sample-private-alias"
    restricted_sample_hash = "f" * 64
    context = {
        "claim_refs": ["S1P1", restricted_sample_id],
        "evidence_refs": ["observation-1", restricted_sample_hash],
        "sample_refs": [restricted_sample_id, restricted_sample_hash],
        "human_contributions": [{"id": "contribution-1", "file_sha256": restricted_sample_hash}],
        "result_refs": [
            {"kind": "sample", "id": restricted_sample_id},
            {"kind": "artifact", "file_sha256": restricted_sample_hash},
            {"kind": "artifact", "content_sha256": restricted_sample_hash},
        ],
    }
    bundle = TaskContextBundle(
        context=context,
        warnings=(
            {
                "field": f"task_context.result_refs.{restricted_sample_id}",
                "code": "task_context_field_omitted_sensitive",
                "detail_safe": "A sensitive reference was omitted.",
            },
        ),
        sha256=hashlib.sha256(canonical_json_bytes(context)).hexdigest(),
    )

    preview = project_task_context_preview(bundle)
    serialized = preview.model_dump_json()

    assert preview.task_context_sha256 == bundle.sha256
    assert restricted_sample_id not in serialized
    assert restricted_sample_hash not in serialized
    claim_group = next(item for item in preview.included if item.category == "claim_refs")
    assert claim_group.count == 2
    assert claim_group.identifiers_masked == 1
    assert all(reference.identifier != restricted_sample_id for reference in claim_group.references)
    evidence_group = next(item for item in preview.included if item.category == "evidence_refs")
    assert evidence_group.count == 2
    assert evidence_group.identifiers_masked == 1
    assert all(
        reference.identifier != restricted_sample_hash for reference in evidence_group.references
    )
    sample_group = next(item for item in preview.included if item.category == "sample_refs")
    assert sample_group.count == 2
    assert sample_group.identifiers_masked == 2
    assert sample_group.references == ()
    result_group = next(item for item in preview.included if item.category == "result_refs")
    assert result_group.count == 3
    assert result_group.identifiers_masked == 3
    assert all(reference.identifier is None for reference in result_group.references)
    assert all(reference.sha256 is None for reference in result_group.references)
    contribution_group = next(
        item for item in preview.included if item.category == "human_contributions"
    )
    assert contribution_group.count == 1
    assert contribution_group.identifiers_masked == 1
    assert contribution_group.references[0].identifier is None
    assert contribution_group.references[0].sha256 is None
    assert preview.omitted[0].reason_code == "task_context_field_omitted_sensitive"


def test_task_context_preview_masks_sample_result_ref_without_sample_refs() -> None:
    restricted_sample_id = "restricted-result-sample-private-alias"
    context = {"result_refs": [{"kind": "sample", "id": restricted_sample_id}]}
    bundle = TaskContextBundle(
        context=context,
        sha256=hashlib.sha256(canonical_json_bytes(context)).hexdigest(),
    )

    preview = project_task_context_preview(bundle)
    result_group = next(item for item in preview.included if item.category == "result_refs")

    assert restricted_sample_id not in preview.model_dump_json()
    assert result_group.count == 1
    assert result_group.identifiers_masked == 1
    assert result_group.references[0].identifier is None


def test_task_context_preview_masks_restricted_hash_only_in_evidence_refs() -> None:
    restricted_hash = "f" * 64
    context = {"evidence_refs": [restricted_hash]}
    bundle = TaskContextBundle(
        context=context,
        sha256=hashlib.sha256(canonical_json_bytes(context)).hexdigest(),
    )

    preview = project_task_context_preview(bundle, restricted_references={restricted_hash})
    evidence_group = next(item for item in preview.included if item.category == "evidence_refs")

    assert restricted_hash not in preview.model_dump_json()
    assert evidence_group.count == 1
    assert evidence_group.identifiers_masked == 1
    assert evidence_group.references[0].identifier is None
    assert preview.omitted[0].reason_code == "sample_disclosure_restricted"
    assert preview.omitted[0].count == 1


def test_task_consultation_context_preview_is_read_only() -> None:
    restricted_sample_id = "restricted-sample-private-alias"
    store = _Store()
    task = replace(
        _make_task(),
        sample_refs=(restricted_sample_id,),
        evidence_refs=("observation-1",),
        result_refs=({"kind": "sample", "id": restricted_sample_id},),
    )
    asyncio.run(store.tasks.add(task))
    client, service = _client(store)
    path = f"/api/investigations/{INVESTIGATION_ID}/tasks/{task.id}/consultations/preview"

    response = client.post(
        path,
        json={
            "consultation_type": "interpretation",
            "question": "Interprète les preuves observées.",
            "include_previous_consultation": False,
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["scope"] == "bridge_dossier"
    assert payload["status"] == "ready"
    assert payload["task_context_sha256"] is not None
    assert payload["dossier_sha256"] == "e" * 64
    assert payload["dossier_included"][0]["identifier"] == "11111111-1111-4111-8111-111111111111"
    assert payload["dossier_omitted"][0]["reason_code"] == "vt_report_unverified"
    assert restricted_sample_id not in response.text
    assert len(service.calls) == 0
    assert len(service.preview_calls) == 1
    assert service.preview_calls[0]["consultation_type"] == "interpretation"
    assert service.preview_calls[0]["question"] == "Interprète les preuves observées."
    assert len(asyncio.run(store.invocations.list_for_investigation(INVESTIGATION_ID))) == 0


def test_task_consultation_preview_respects_external_llm_and_tlp_gates() -> None:
    for snapshot_overrides in (
        {"external_llm_allowed": False},
        {"tlp": "red"},
    ):
        store = _Store()
        vars(store.article_snapshots.snapshot).update(snapshot_overrides)
        task = _make_task()
        asyncio.run(store.tasks.add(task))
        client, service = _client(store)
        path = f"/api/investigations/{INVESTIGATION_ID}/tasks/{task.id}/consultations/preview"

        response = client.post(
            path,
            json={
                "consultation_type": "interpretation",
                "question": "Interprète les preuves observées.",
            },
        )

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["status"] == "blocked"
        assert payload["blocking_reason"] == "external_llm_disclosure_denied"
        assert payload["dossier_sha256"] is None
        assert service.preview_calls == []


def test_blocked_task_consultation_preview_masks_restricted_observation_references() -> None:
    observation_id = "11111111-1111-4111-8111-111111111111"
    observation_sha256 = "a" * 64
    sample_sha256 = "b" * 64
    store = _Store()
    vars(store.article_snapshots.snapshot)["external_llm_allowed"] = False
    task = replace(
        _make_task(),
        evidence_refs=(observation_id, sample_sha256),
        result_refs=({"kind": "observation", "id": observation_id, "sha256": observation_sha256},),
    )
    asyncio.run(store.tasks.add(task))
    client, service = _client(store)
    service.restricted_reference_values = frozenset(
        {observation_id, observation_sha256, sample_sha256}
    )
    path = f"/api/investigations/{INVESTIGATION_ID}/tasks/{task.id}/consultations/preview"

    response = client.post(
        path,
        json={"consultation_type": "interpretation", "question": "Interprète les preuves."},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "blocked"
    assert payload["blocking_reason"] == "external_llm_disclosure_denied"
    for restricted_reference in (observation_id, observation_sha256, sample_sha256):
        assert restricted_reference not in response.text
    evidence_group = next(
        item for item in payload["included"] if item["category"] == "evidence_refs"
    )
    assert evidence_group["count"] == 2
    assert evidence_group["identifiers_masked"] == 2
    assert payload["omitted"][0]["reason_code"] == "sample_disclosure_restricted"


def test_bridge_preview_disclosure_gate_keeps_do_not_submit_permissive_and_revocations() -> None:
    service = object.__new__(OperatorToolInvocationService)
    service._investigation_id = INVESTIGATION_ID
    service._disclosure_policy = advisor_disclosure_policy("standard")
    service._effective_policy_for = None
    snapshot = SimpleNamespace(tlp="clear", external_llm_allowed=True, do_not_submit=True)
    envelope = SimpleNamespace(
        authority_kind=EnvelopeAuthorityKind.HUMAN_G2,
        disclosure=SimpleNamespace(
            tlp=TLPLevel.CLEAR,
            external_llm_allowed=True,
            do_not_submit=True,
        ),
    )

    assert asyncio.run(service.bridge_advisor_disclosure_allowed(snapshot, envelope)) is True
    assert (
        asyncio.run(
            service.bridge_advisor_disclosure_allowed(
                SimpleNamespace(**{**vars(snapshot), "tlp": "red"}), envelope
            )
        )
        is False
    )

    async def revoked_policy(_investigation_id: UUID) -> Any:
        return SimpleNamespace(authorized=False)

    service._effective_policy_for = revoked_policy
    revoked_envelope = SimpleNamespace(
        authority_kind=EnvelopeAuthorityKind.OSINT_POLICY,
        disclosure=envelope.disclosure,
    )
    assert (
        asyncio.run(service.bridge_advisor_disclosure_allowed(snapshot, revoked_envelope)) is False
    )


def test_task_consultation_reuses_advisor_consult_and_attribution() -> None:
    anchor = SimpleNamespace(anchor="lead:0001", excerpt="Extrait canonique de l'article.")
    store = _Store(anchors=(anchor,))
    task = _make_task()
    other_task = _make_task(task_key="lead-outre")
    asyncio.run(store.tasks.add(task))
    asyncio.run(store.tasks.add(other_task))
    linked = _make_contribution(task_id=task.id, key="linked", relpath="notes/chargeur.md")
    unrelated = _make_contribution(task_id=other_task.id, key="outre", relpath="notes/outre.md")
    asyncio.run(store.contributions.append_if_absent(linked))
    asyncio.run(store.contributions.append_if_absent(unrelated))
    prior = _seed_prior_consultation(store, task_id=task.id)
    client, service = _client(store)
    path = f"/api/investigations/{INVESTIGATION_ID}/tasks/{task.id}/consultations"
    body = {
        "consultation_type": "interpretation",
        "question": "  Interprète les faits observés de cette tâche.  ",
        "include_previous_consultation": True,
        "previous_consultation_id": str(prior.id),
        "anchor": "lead:0001",
        "expected_working_state_version": 1,
        "expected_dossier_sha256": "e" * 64,
    }

    preview_response = client.post(
        f"{path}/preview",
        json={
            "consultation_type": "interpretation",
            "question": body["question"],
            "include_previous_consultation": True,
            "previous_consultation_id": str(prior.id),
            "anchor": "lead:0001",
        },
    )
    assert preview_response.status_code == 200, preview_response.text
    preview_sha256 = preview_response.json()["task_context_sha256"]
    dossier_sha256 = preview_response.json()["dossier_sha256"]
    assert dossier_sha256 == body["expected_dossier_sha256"]
    assert len(service.calls) == 0

    response = client.post(path, json=body, headers={"Idempotency-Key": "task-consult-1"})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert len(service.calls) == 1
    call = service.calls[0]
    assert call["tool_name"] == "advisor.consult"
    assert call["schema_version"] == ADVISOR_SCHEMA_VERSION
    assert call["requester_actor_kind"] is ToolInvocationActorKind.HUMAN
    assert call["actor_id"] == "analyst:test"
    assert call["context_task_id"] == task.id
    assert call.get("task_id") is None and call.get("agent_session_id") is None
    assert call["arguments"]["consultation_type"] == "interpretation"
    assert call["arguments"]["question"] == "Interprète les faits observés de cette tâche."
    assert call["arguments"]["expected_dossier_sha256"] == dossier_sha256
    context = call["arguments"]["task_context"]
    assert context["investigation_id"] == str(INVESTIGATION_ID)
    assert context["task_id"] == str(task.id)
    assert context["task_key"] == task.task_key
    assert context["status"] == "ready"
    assert context["priority"] == "high"
    assert [row["id"] for row in context["human_contributions"]] == [str(linked.id)]
    assert context["previous_consultation"]["invocation_id"] == str(prior.id)
    assert context["previous_consultation"]["type"] == "critique"
    assert context["previous_consultation"]["question"] == "Question précédente"
    assert (
        context["previous_consultation"]["response_text"] == "Réponse Bridge précédente non fiable."
    )
    assert context["previous_consultation"]["advisory_only"] is True
    assert context["previous_consultation"]["is_evidence"] is False
    assert context["editorial_anchor"]["anchor"] == "lead:0001"
    assert (
        context["editorial_anchor"]["text_sha256"]
        == hashlib.sha256(anchor.excerpt.encode("utf-8")).hexdigest()
    )

    invocation = asyncio.run(store.invocations.get(UUID(payload["invocation_id"])))
    assert invocation is not None
    assert invocation.context_task_id == task.id
    assert invocation.actor_kind is ToolInvocationActorKind.HUMAN
    assert invocation.actor_id == "analyst:test"
    # The agentic attribution pair stays untouched: this is a human request.
    assert invocation.task_id is None and invocation.agent_session_id is None
    assert payload["context_task_id"] == str(task.id)
    assert payload["invocation_status"] == "succeeded"
    assert payload["task_context_sha256"] == preview_sha256
    assert payload["previewed_dossier_sha256"] == dossier_sha256
    assert payload["consultation"]["invocation_id"] == payload["invocation_id"]
    assert payload["consultation"]["context_task_id"] == str(task.id)
    assert payload["consultation"]["requester_actor_kind"] == "human"
    assert payload["consultation"]["question"] == "Interprète les faits observés de cette tâche."
    assert payload["consultation"]["dossier_sha256"] == dossier_sha256
    assert payload["consultation"]["parent_consultation_id"] == str(prior.id)
    sanitized = sanitize_advisor_task_context(
        context, investigation_id=INVESTIGATION_ID, warnings=[]
    )
    assert sanitized == context
    # The announced hash is recomputable from the persisted invocation exactly.
    assert (
        payload["task_context_sha256"] == hashlib.sha256(canonical_json_bytes(context)).hexdigest()
    )
    # A replay with the same key and body returns the recorded result without
    # invoking the advisor a second time.
    replay = client.post(path, json=body, headers={"Idempotency-Key": "task-consult-1"})
    assert replay.status_code == 200, replay.text
    assert replay.json()["invocation_id"] == payload["invocation_id"]
    assert replay.json()["task_context_sha256"] == payload["task_context_sha256"]
    assert len(service.calls) == 1
    assert (
        len(asyncio.run(store.invocations.list_for_investigation(INVESTIGATION_ID))) == 2
    )  # the prior seeded consultation plus this one


def test_task_consultation_follow_up_rejects_a_consultation_from_another_task() -> None:
    store = _Store()
    task = _make_task()
    other_task = _make_task(task_key="autre-tache")
    asyncio.run(store.tasks.add(task))
    asyncio.run(store.tasks.add(other_task))
    other_consultation = _seed_prior_consultation(store, task_id=other_task.id)
    client, service = _client(store)
    path = f"/api/investigations/{INVESTIGATION_ID}/tasks/{task.id}/consultations"
    body = {
        "consultation_type": "critique",
        "question": "Poursuis l'analyse précédente.",
        "include_previous_consultation": True,
        "previous_consultation_id": str(other_consultation.id),
        "expected_working_state_version": 1,
        "expected_dossier_sha256": "e" * 64,
    }

    preview = client.post(
        f"{path}/preview",
        json={key: value for key, value in body.items() if not key.startswith("expected_")},
    )
    assert preview.status_code == 422
    assert preview.json()["detail"]["code"] == "task_consultation_previous_not_found"
    response = client.post(path, json=body, headers={"Idempotency-Key": "wrong-task-follow-up"})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "task_consultation_previous_not_found"
    assert service.calls == []


def test_task_consultation_never_mutates_task_status() -> None:
    store = _Store()
    task = _make_task()
    terminal = _make_task(task_key="lead-annule", status=TaskStatus.CANCELLED)
    asyncio.run(store.tasks.add(task))
    asyncio.run(store.tasks.add(terminal))
    client, service = _client(store)
    path = f"/api/investigations/{INVESTIGATION_ID}/tasks/{task.id}/consultations"
    body = {
        "consultation_type": "critique",
        "question": "Critique la solidité des faits observés.",
        "expected_working_state_version": 1,
        "expected_dossier_sha256": "e" * 64,
    }

    response = client.post(path, json=body, headers={"Idempotency-Key": "task-consult-2"})

    assert response.status_code == 200, response.text
    assert len(service.calls) == 1
    unchanged = asyncio.run(store.tasks.get(task.id))
    assert unchanged == task
    assert unchanged is not None
    assert unchanged.status is TaskStatus.READY
    assert unchanged.status_version == 1
    assert unchanged.result_verification_status is ResultVerificationStatus.UNVERIFIED
    assert asyncio.run(store.tasks.list_events(task.id)) == ()
    assert asyncio.run(store.decisions.list_for_investigation(INVESTIGATION_ID)) == ()

    # A terminal task is refused before any advisor call.
    terminal_path = f"/api/investigations/{INVESTIGATION_ID}/tasks/{terminal.id}/consultations"
    terminal_preview = client.post(
        f"{terminal_path}/preview",
        json={"consultation_type": "critique", "question": "Critique la tâche."},
    )
    assert terminal_preview.status_code == 200, terminal_preview.text
    assert terminal_preview.json()["status"] == "blocked"
    assert terminal_preview.json()["blocking_reason"] == "task_consultation_task_terminal"
    assert service.preview_calls == []
    refused = client.post(
        terminal_path, json=body, headers={"Idempotency-Key": "task-consult-terminal"}
    )
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["code"] == "task_consultation_task_terminal"
    assert len(service.calls) == 1
    assert asyncio.run(store.tasks.get(terminal.id)) == terminal

    # A task of another investigation is not addressable from this one.
    foreign = _make_task(task_key="lead-etrangere", investigation_id=uuid4())
    asyncio.run(store.tasks.add(foreign))
    foreign_path = f"/api/investigations/{INVESTIGATION_ID}/tasks/{foreign.id}/consultations"
    foreign_refused = client.post(
        foreign_path, json=body, headers={"Idempotency-Key": "task-consult-foreign"}
    )
    assert foreign_refused.status_code == 404, foreign_refused.text
    assert foreign_refused.json()["detail"]["code"] == "task_not_found"
    assert len(service.calls) == 1


def test_task_consultation_omits_sensitive_task_context_with_warning() -> None:
    """F1: a credential-like task field is omitted, never refused or persisted.

    The operator payload guard runs before any advisor sanitisation, so the
    route must send the sanitised context: the consultation succeeds with an
    observable ``task_context_field_omitted_sensitive`` warning, the omitted
    field is absent from the invocation, and the hash covers exactly what was
    transmitted.
    """
    store = _Store()
    task = replace(
        _make_task(),
        title="Analyser le chargeur",
        objective="api_key=ZZOPERATIONALSECRETZZ",
    )
    asyncio.run(store.tasks.add(task))
    client, service = _client(store)
    path = f"/api/investigations/{INVESTIGATION_ID}/tasks/{task.id}/consultations"
    body = {
        "consultation_type": "interpretation",
        "question": "Interprète les faits observés de cette tâche.",
        "expected_working_state_version": 1,
        "expected_dossier_sha256": "e" * 64,
    }

    response = client.post(path, json=body, headers={"Idempotency-Key": "task-consult-sensitive"})

    assert response.status_code == 200, response.text
    assert b"ZZOPERATIONALSECRETZZ" not in canonical_json_bytes(dict(service.calls[0]["arguments"]))
    assert b"ZZOPERATIONALSECRETZZ" not in canonical_json_bytes(
        dict(service.calls[0]["arguments"]["task_context"])
    )
    arguments = service.calls[0]["arguments"]
    context = arguments["task_context"]
    assert "objective" not in context
    assert context["title"] == "Analyser le chargeur"
    assert any(
        warning["code"] == "task_context_field_omitted_sensitive"
        and warning["field"] == "task_context.objective"
        for warning in arguments["task_context_warnings"]
    )
    payload = response.json()
    assert (
        payload["task_context_sha256"] == hashlib.sha256(canonical_json_bytes(context)).hexdigest()
    )
    invocation = asyncio.run(store.invocations.get(UUID(payload["invocation_id"])))
    assert invocation is not None
    assert b"ZZOPERATIONALSECRETZZ" not in canonical_json_bytes(
        dict(invocation.normalized_parameters)
    )
    assert b"ZZOPERATIONALSECRETZZ" not in response.content

    # A replay with the same key returns the recorded sanitised result
    # without rebuilding or retransmitting the context.
    replay = client.post(path, json=body, headers={"Idempotency-Key": "task-consult-sensitive"})
    assert replay.status_code == 200, replay.text
    assert replay.json()["invocation_id"] == payload["invocation_id"]
    assert replay.json()["task_context_sha256"] == payload["task_context_sha256"]
    assert len(service.calls) == 1


def _move_task(
    store: _Store, task: InvestigationTaskV1, *, status: TaskStatus
) -> InvestigationTaskV1:
    moved = task.with_status(status, now=NOW + timedelta(minutes=1))
    stored = asyncio.run(
        store.tasks.update_status(
            moved, expected_status_version=task.status_version, expected_status=task.status
        )
    )
    assert stored == moved
    return moved


def test_task_consultation_replay_after_task_mutation_returns_recorded_result() -> None:
    """R3-F2: the same key and body replay the recorded consultation.

    The context is a function of the task and its contributions; the replay
    identity is a function of the request.  A task that moved on (status,
    contributions) must not turn its own replay into a conflict, and must not
    produce a second advisor consultation.
    """
    store = _Store()
    task = _make_task()
    asyncio.run(store.tasks.add(task))
    client, service = _client(store)
    path = f"/api/investigations/{INVESTIGATION_ID}/tasks/{task.id}/consultations"
    body = {
        "consultation_type": "interpretation",
        "question": "Interprète les faits observés de cette tâche.",
        "expected_working_state_version": 1,
        "expected_dossier_sha256": "e" * 64,
    }
    headers = {"Idempotency-Key": "task-consult-mutated"}

    first = client.post(path, json=body, headers=headers)
    assert first.status_code == 200, first.text
    first_payload = first.json()
    assert service.calls[0]["arguments"]["task_context"]["status"] == "ready"

    _move_task(store, task, status=TaskStatus.RUNNING)
    asyncio.run(
        store.contributions.append_if_absent(
            _make_contribution(task_id=task.id, key="late", relpath="notes/late.md")
        )
    )

    replay = client.post(path, json=body, headers=headers)

    assert replay.status_code == 200, replay.text
    assert replay.json()["invocation_id"] == first_payload["invocation_id"]
    assert replay.json()["task_context_sha256"] == first_payload["task_context_sha256"]
    assert replay.json()["consultation"] == first_payload["consultation"]
    # The recorded result is projected, never rebuilt or re-dispatched.
    assert len(service.calls) == 1
    assert len(asyncio.run(store.invocations.list_for_investigation(INVESTIGATION_ID))) == 1
    stored = asyncio.run(store.tasks.get(task.id))
    assert stored is not None and stored.status is TaskStatus.RUNNING


def test_task_consultation_replay_of_a_terminal_task_returns_recorded_result() -> None:
    """R3-F2: a replay owns neither a task revival nor a fresh consultation."""
    store = _Store()
    task = _make_task()
    asyncio.run(store.tasks.add(task))
    client, service = _client(store)
    path = f"/api/investigations/{INVESTIGATION_ID}/tasks/{task.id}/consultations"
    body = {
        "consultation_type": "critique",
        "question": "Critique la solidité des faits observés.",
        "expected_working_state_version": 1,
        "expected_dossier_sha256": "e" * 64,
    }

    first = client.post(path, json=body, headers={"Idempotency-Key": "task-consult-terminal"})
    assert first.status_code == 200, first.text
    _move_task(store, task, status=TaskStatus.CANCELLED)

    replay = client.post(path, json=body, headers={"Idempotency-Key": "task-consult-terminal"})
    assert replay.status_code == 200, replay.text
    assert replay.json()["invocation_id"] == first.json()["invocation_id"]
    assert len(service.calls) == 1
    # A different key still cannot consult a terminal task.
    refused = client.post(path, json=body, headers={"Idempotency-Key": "task-consult-terminal-new"})
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["code"] == "task_consultation_task_terminal"
    assert len(service.calls) == 1


def test_task_consultation_same_key_with_another_body_is_a_conflict() -> None:
    store = _Store()
    task = _make_task()
    asyncio.run(store.tasks.add(task))
    client, service = _client(store)
    path = f"/api/investigations/{INVESTIGATION_ID}/tasks/{task.id}/consultations"
    body = {
        "consultation_type": "interpretation",
        "question": "Interprète les faits observés de cette tâche.",
        "expected_working_state_version": 1,
        "expected_dossier_sha256": "e" * 64,
    }
    headers = {"Idempotency-Key": "task-consult-conflict"}

    first = client.post(path, json=body, headers=headers)
    assert first.status_code == 200, first.text

    conflict = client.post(path, json={**body, "question": "Une autre question."}, headers=headers)

    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"]["code"] == "idempotency_conflict"
    preview_conflict = client.post(
        path,
        json={**body, "expected_dossier_sha256": "f" * 64},
        headers=headers,
    )
    assert preview_conflict.status_code == 409, preview_conflict.text
    assert preview_conflict.json()["detail"]["code"] == "idempotency_conflict"
    assert len(service.calls) == 1
    assert len(asyncio.run(store.invocations.list_for_investigation(INVESTIGATION_ID))) == 1
