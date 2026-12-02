from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport
from pydantic import ValidationError

import cti_app.api.investigation as investigation_api
import cti_app.application.operator_tool_invocation as operator_tool_invocation
from cti_app.api.investigation import router
from cti_app.application.advisor_checkpoint import (
    advisor_checkpoint_summary,
    format_advisor_trace_purpose,
)
from cti_app.application.bridge_investigator import TurnSubmission, TurnSubmissionStatus
from cti_app.application.context_pagination import (
    ContextOmissionManifestEntryV1,
    ContextOmissionReason,
    StaleContextCursorError,
    decode_keyset_cursor,
    encode_keyset_cursor,
    verify_page_sha256,
)
from cti_app.application.identity import Identity, IdentityScope
from cti_app.application.investigation_advisor_tools import (
    ADVISOR_RESPONSE_SCHEMA,
    ADVISOR_SCHEMA_VERSION,
    InvestigationAdvisorTool,
    _attest_advisor_pre_submission,
    register_investigation_advisor_tool,
)
from cti_app.application.investigation_experiments import (
    EXPERIMENT_RECORD_TOOL,
    HYPOTHESIS_DECLARE_TOOL,
    InMemoryInvestigationExperimentRepository,
    register_operator_experiment_tools,
)
from cti_app.application.investigation_findings import (
    OPERATOR_FINDING_SCHEMA_VERSION,
    register_operator_finding_tools,
)
from cti_app.application.investigation_office_tools import OFFICE_INSPECT_TOOL
from cti_app.application.investigation_persistence import (
    InMemoryInvestigationBudgetRepository,
    VersionConflictError,
)
from cti_app.application.investigation_tools import (
    ToolEffect,
    ToolResult,
    _authorize_framework_refusal_proof_adapter,
)
from cti_app.application.operator_advisor_guidance import build_advisor_guidance
from cti_app.application.operator_context_summary import InvestigationOperatorContextSummaryV1
from cti_app.application.operator_tool_invocation import (
    OperatorToolInvocationError,
    OperatorToolInvocationService,
    _archive_extract_member_failure_details,
    _canonical_context_content_bytes,
    recorded_request_invocation,
)
from cti_app.application.research_context_builder import CanonicalEvidenceSummaryPort
from cti_app.config import Settings
from cti_app.domain.analyst_opinion import (
    AnalystObservationRelation,
    AnalystObservationState,
    AnalystObservationV1,
    AnalystOpinionV1,
    ImplantMaterialEditorialV1,
    ImplantMaterialType,
    OpinionBlock,
    OpinionBlockType,
    OpinionClaimQualification,
    investigation_opinion_id,
    opinion_blocks_with_implant_materials,
    opinion_blocks_with_observations,
)
from cti_app.domain.investigation import (
    BudgetDimension,
    EvidenceKind,
    EvidenceObservation,
    FrameworkPreSubmissionProof,
    InvestigationBudget,
    InvestigationExecutionMode,
    ToolInvocation,
    ToolInvocationActorKind,
    ToolInvocationStatus,
    canonical_json_bytes,
)
from cti_app.domain.investigation_experiment import (
    EXPERIMENT_TOOL_SCHEMA_VERSION,
    HYPOTHESIS_DECLARE_TOOL_SCHEMA_VERSION,
)
from cti_app.domain.investigation_state import Hypothesis, InvestigationWorkingState
from tests.test_investigation_service import _Fixture


def _trace(invocation):
    summary = advisor_checkpoint_summary(invocation)
    assert summary is not None
    return summary


def _service(
    fixture: _Fixture,
    *,
    observations=None,
    evidence_summaries=None,
    disclosure_profile: str | None = None,
) -> OperatorToolInvocationService:
    if disclosure_profile is not None:
        from cti_app.application.external_effects import advisor_disclosure_policy

        fixture.service._disclosure_policy = advisor_disclosure_policy(disclosure_profile)
    return OperatorToolInvocationService(
        investigation_id=fixture.investigation_id,
        investigations=fixture.investigations,
        states=fixture.states,
        envelopes=fixture.envelopes,
        invocations=fixture.invocations,
        context_builder=fixture.context_builder,
        execution=fixture.service,
        registry=fixture.registry,
        available_capabilities=fixture.available_capabilities,
        unavailable_tool_reasons={},
        observations=observations,
        evidence_summaries=evidence_summaries,
        disclosure_profile=disclosure_profile,
    )


async def _fixture(
    *, external_allowed: bool = True
) -> tuple[_Fixture, InvestigationWorkingState, OperatorToolInvocationService]:
    fixture = _Fixture(
        responses=[],
        external_allowed=external_allowed,
        tools=[("vt.file_report", "vt")],
    )
    state = await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    return fixture, state, _service(fixture)


@pytest.mark.asyncio
async def test_current_opinion_section_returns_block_pages_bound_to_opinion_cas() -> None:
    fixture, state, service = await _fixture()
    finding_ref = uuid4()
    evidence_ref = uuid4()
    material_evidence_ref = uuid4()
    material = ImplantMaterialEditorialV1(
        type=ImplantMaterialType.OTHER,
        value="synthetic-material-value",
        role="configuration marker",
        sample_location=".data/config.bin+0x18",
        sample_sha256="d" * 64,
        evidence_observation_id=material_evidence_ref,
    )
    note = AnalystObservationV1(
        id=uuid4(),
        anchor="review_scope",
        text="An anchored analyst note.",
        state=AnalystObservationState.INFERRED,
        relation=AnalystObservationRelation.QUALIFIES,
        finding_refs=(finding_ref,),
        evidence_refs=(evidence_ref,),
    )
    opinion = AnalystOpinionV1(
        investigation_id=fixture.investigation_id,
        synthesis_artifact_id=uuid4(),
        synthesis_sha256="a" * 64,
        base_publication_artifact_id=uuid4(),
        base_publication_sha256="b" * 64,
        blocks=opinion_blocks_with_implant_materials(
            opinion_blocks_with_observations(
                (
                    OpinionBlock(
                        block_type=OpinionBlockType.KEY_FINDINGS,
                        text="Canonical key finding text.",
                        finding_refs=(uuid4(),),
                        evidence_refs=(uuid4(),),
                        qualification=OpinionClaimQualification.FACT,
                    ),
                    OpinionBlock(
                        block_type=OpinionBlockType.CLAIM_VERIFICATION,
                        text="Canonical claim verification text.",
                        finding_refs=(uuid4(),),
                        evidence_refs=(uuid4(),),
                        qualification=OpinionClaimQualification.FACT,
                    ),
                ),
                (note,),
            ),
            (material,),
        ),
        author_id="synthetic-operator",
        id=investigation_opinion_id(fixture.investigation_id),
    )
    await fixture.opinions.append_version(opinion, expected_version=0)

    first = await service.get_context_section(
        "current_opinion",
        limit=1,
        expected_version=state.version,
        expected_sha256=state.sha256,
    )

    first_item = first.items[0]
    assert first.model_dump(mode="json", by_alias=True)["schema"] == (
        "investigation-operator-context-section.v1"
    )
    assert first.total == 4
    assert first_item["id"] == OpinionBlockType.KEY_FINDINGS.value
    assert first_item["anchor"] is None
    assert first_item["title"] == "Apports de l'enquête"
    assert first_item["text"] == "Canonical key finding text."
    assert first_item["qualification"] == OpinionClaimQualification.FACT.value
    assert first_item["finding_refs"] == [str(opinion.blocks[0].finding_refs[0])]
    assert first_item["evidence_refs"] == [str(opinion.blocks[0].evidence_refs[0])]
    assert first_item["opinion_version"] == opinion.version
    assert first_item["opinion_sha256"] == opinion.content_sha256
    assert first.next_cursor is not None
    assert verify_page_sha256(
        claimed_sha256=first.page_sha256,
        section="current_opinion",
        investigation_id=fixture.investigation_id,
        items=first.items,
        previous_page_sha256="0" * 64,
        context_sha256=first.context_sha256,
        cursor=first.cursor,
        pivot=first.pivot,
        descending=first.descending,
        limit=first.limit,
        total=first.total,
        has_more=first.has_more,
        omission_manifest=first.omission_manifest,
        next_cursor=first.next_cursor,
    )

    second = await service.get_context_section(
        "current_opinion",
        limit=1,
        expected_version=state.version,
        expected_sha256=state.sha256,
        cursor=first.next_cursor,
    )
    assert second.items[0]["id"] == OpinionBlockType.CLAIM_VERIFICATION.value
    assert second.context_sha256 == first.context_sha256
    third = await service.get_context_section(
        "current_opinion",
        limit=1,
        expected_version=state.version,
        expected_sha256=state.sha256,
        cursor=second.next_cursor,
    )
    material_page = third
    material_item = material_page.items[0]
    assert material_item["id"] == "implant_materials:1"
    assert material_item["form"] == "implant_material"
    assert material_item["block_type"] == OpinionBlockType.IMPLANT_MATERIALS.value
    assert material_item["text"] == (
        "Implant material 1:\n"
        "Type: other\n"
        "Value: synthetic-material-value\n"
        "Role: configuration marker\n"
        "Sample location: .data/config.bin+0x18\n"
        f"Sample SHA-256: {'d' * 64}\n"
        f"Evidence observation: {material_evidence_ref}"
    )
    assert material_item["implant_material"] == material.to_payload()
    assert material_item["qualification"] == OpinionClaimQualification.FACT.value
    assert material_item["finding_refs"] == []
    assert material_item["evidence_refs"] == [str(material_evidence_ref)]
    assert "implant-materials.v1" not in material_item["text"]
    assert material_item["opinion_sha256"] == opinion.content_sha256

    fourth = await service.get_context_section(
        "current_opinion",
        limit=1,
        expected_version=state.version,
        expected_sha256=state.sha256,
        cursor=material_page.next_cursor,
    )
    assert fourth.items[0]["id"] == str(note.id)
    assert fourth.items[0]["anchor"] == note.anchor
    assert fourth.items[0]["form"] == "analyst_note"
    assert fourth.items[0]["text"] == note.text
    assert fourth.items[0]["finding_refs"] == [str(finding_ref)]
    assert fourth.items[0]["evidence_refs"] == [str(evidence_ref)]

    app = FastAPI()
    app.include_router(router)
    app.state.identity_provider = _IdentityProvider()
    app.state.uow_factory = lambda: _Uow(fixture)
    app.state.investigation_composition_factory = _CompositionFactory(service, fixture=fixture)
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/api/investigations/{fixture.investigation_id}/operator/context/section/current_opinion",
            params={
                "limit": 1,
                "expected_version": state.version,
                "expected_sha256": state.sha256,
            },
        )
    assert response.status_code == 200, response.text
    assert response.json()["schema"] == "investigation-operator-context-section.v1"
    assert response.json()["items"][0]["text"] == "Canonical key finding text."

    revised = replace(
        opinion,
        version=2,
        blocks=(
            replace(opinion.blocks[0], text="Revised canonical text."),
            opinion.blocks[1],
        ),
        content_sha256="",
    )
    await fixture.opinions.append_version(revised, expected_version=1)
    with pytest.raises(OperatorToolInvocationError) as stale_cursor:
        await service.get_context_section(
            "current_opinion",
            limit=1,
            expected_version=state.version,
            expected_sha256=state.sha256,
            cursor=first.next_cursor,
        )
    assert stale_cursor.value.code == "operator_context_cursor_stale"


@pytest.mark.asyncio
async def test_advisor_validation_rejection_is_json_serializable_in_api_response(monkeypatch):
    investigation_id = uuid4()
    invocation_id = uuid4()
    captured = ToolResult(
        ToolInvocationStatus.NEEDS_REVIEW,
        error_code="advisor_output_invalid",
        output={
            "advisor_status": "output_invalid",
            "validation_rejection": {
                "code": "object_required",
                "path": "$.recommended_next_tools[0].args_hint",
            },
            "response_excerpt": '{"args_hint":"--limit 3"}',
            "response_sha256": "a" * 64,
            "response_bytes": 24,
        },
    )
    invocation = SimpleNamespace(
        operation_key="advisor-api-serialization-test",
        id=invocation_id,
        tool_name="advisor.consult",
        schema_version=ADVISOR_SCHEMA_VERSION,
        status=ToolInvocationStatus.NEEDS_REVIEW,
        version=1,
        response_refs=(),
    )
    result = SimpleNamespace(
        investigation_id=investigation_id,
        working_state_version=2,
        working_state_sha256="b" * 64,
        idempotent_replay=False,
        invocation=invocation,
        error_code="invocation_needs_review",
        job_id=None,
        output={"kind": "advisor_consult", "status": "needs_review", "data": {}},
    )

    class _Uow:
        class _Investigations:
            async def get(self, _investigation_id):
                return object()

        analyst_investigations = _Investigations()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc_info):
            return None

    class _OperatorInvocations:
        async def invoke(self, **_kwargs):
            return result

    advisor = object.__new__(InvestigationAdvisorTool)
    advisor._results = {invocation.operation_key: captured}

    composition = SimpleNamespace(
        operator_tool_invocations=_OperatorInvocations(),
        advisor_tool=advisor,
    )

    monkeypatch.setattr(investigation_api, "_uow_factory", lambda _request: _Uow)
    monkeypatch.setattr(
        investigation_api,
        "_composition_factory",
        lambda _request: SimpleNamespace(build=lambda *_args, **_kwargs: composition),
    )

    async def allow_operator_client(_request, **_kwargs):
        return SimpleNamespace(actor_id="operator:client-test")

    monkeypatch.setattr(investigation_api, "_require_operator_client", allow_operator_client)
    app = FastAPI()
    app.include_router(router)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            f"/api/investigations/{investigation_id}/operator/tools/advisor.consult",
            headers={"Idempotency-Key": "advisor-api-serialization-test"},
            json={
                "schema_version": ADVISOR_SCHEMA_VERSION,
                "arguments": {"consultation_type": "plan_investigation"},
                "purpose": "Check bounded advisor serialization.",
                "expected_version": 1,
                "expected_sha256": "a" * 64,
            },
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["advisor_output"]["validation_rejection"] == {
        "code": "object_required",
        "path": "$.recommended_next_tools[0].args_hint",
    }
    assert body["reconciliation"]["invocation_id"] == str(invocation_id)
    assert body["reconciliation"]["status"] == "needs_review"
    assert body["reconciliation"]["external_transport_occurred"] is None
    assert body["reconciliation"]["persisted_response_available"] is False
    assert body["reconciliation"]["next_action"]["resubmission_allowed"] is False
    assert body["reconciliation"]["next_action"]["other_pivots_allowed"] is True


@pytest.mark.asyncio
async def test_same_key_replays_durable_result_and_changed_payload_conflicts() -> None:
    fixture, state, service = await _fixture()
    request = {
        "tool_name": "vt.file_report",
        "schema_version": "1",
        "arguments": {"query": "sample hash"},
        "purpose": "verify the sample report",
        "expected_version": state.version,
        "expected_sha256": state.sha256,
        "idempotency_key": "operator-key-1",
    }

    first = await service.invoke(**request)
    after_first = await fixture.states.get(fixture.investigation_id)
    replay = await service.invoke(**request)

    assert first.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert first.output["untrusted_data"] is True
    assert first.output["kind"] == "vt_file_report"
    assert first.output["data"]["result"]["summary"] == (
        "vt.file_report observed the requested relation."
    )
    assert replay.idempotent_replay is True
    assert replay.invocation.id == first.invocation.id
    assert first.working_state_version == state.version + 1
    assert after_first is not None
    assert after_first.version == state.version + 1
    assert (await fixture.states.get(fixture.investigation_id)).version == after_first.version
    assert fixture.tools["vt.file_report"].calls == [{"query": "sample hash"}]
    assert first.invocation.operation_key in fixture.committed_running_keys
    with pytest.raises(OperatorToolInvocationError) as error:
        await service.invoke(**{**request, "purpose": "different payload"})
    assert error.value.code == "idempotency_conflict"


@pytest.mark.asyncio
async def test_concurrent_independent_local_tools_do_not_conflict_on_working_state() -> None:
    sample_a = "a" * 64
    sample_b = "b" * 64
    fixture = _Fixture(
        responses=[],
        tools=(
            (
                "sample.analyze",
                "local",
                ToolEffect.LOCAL_COMPUTE,
                "sample.analysis.read",
                {BudgetDimension.TOOL_SECONDS: 3},
            ),
            (
                "sample.inspect",
                "local",
                ToolEffect.LOCAL_READ,
                "sample.inspection.read",
                {BudgetDimension.TOOL_SECONDS: 5},
            ),
        ),
    )
    fixture.envelope = replace(
        fixture.envelope,
        budget=InvestigationBudget(
            limits={
                **fixture.envelope.budget.limits,
                BudgetDimension.TOOL_SECONDS: 20,
            }
        ),
    )
    for name, sample_sha256 in (
        ("sample.analyze", sample_a),
        ("sample.inspect", sample_b),
    ):
        fixture.tools[name].observation_object_type = "sample"
        fixture.tools[name].observation_object_id = sample_sha256

    initial_state = await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)

    base_envelopes = fixture.envelopes
    base_states = fixture.states
    initial_state_reads = 0
    state_reads_ready = asyncio.Event()
    initial_envelope_reads = 0
    envelope_reads_ready = asyncio.Event()
    local_dispatches = 0
    dispatches_ready = asyncio.Event()

    def _copy_budget(budget: InvestigationBudget) -> InvestigationBudget:
        copied = InvestigationBudget(limits=dict(budget.limits))
        for reservation in budget.reservations:
            copied.restore_reservation(reservation)
        return copied

    class _DetachedEnvelopeRepository:
        async def get(self, investigation_id):
            nonlocal initial_envelope_reads
            current = await base_envelopes.get(investigation_id)
            if initial_envelope_reads < 2:
                initial_envelope_reads += 1
                if initial_envelope_reads == 2:
                    envelope_reads_ready.set()
                await envelope_reads_ready.wait()
            return replace(current, budget=_copy_budget(current.budget)) if current else None

        async def get_for_update(self, investigation_id):
            return await self.get(investigation_id)

        async def save_if_version(self, envelope, *, expected_version):
            stored = await base_envelopes.save_if_version(
                replace(envelope, budget=_copy_budget(envelope.budget)),
                expected_version=expected_version,
            )
            return replace(stored, budget=_copy_budget(stored.budget))

    class _BarrierStateRepository:
        async def get(self, investigation_id):
            nonlocal initial_state_reads
            current = await base_states.get(investigation_id)
            if initial_state_reads < 2:
                initial_state_reads += 1
                if initial_state_reads == 2:
                    state_reads_ready.set()
                await state_reads_ready.wait()
            return current

        async def save_if_version(self, state, *, expected_version):
            return await base_states.save_if_version(state, expected_version=expected_version)

    fixture.envelopes = _DetachedEnvelopeRepository()
    fixture.states = _BarrierStateRepository()
    fixture.service._envelopes = fixture.envelopes
    fixture.service._states = fixture.states
    for tool in fixture.tools.values():

        async def _wait_for_both_local_dispatches() -> None:
            nonlocal local_dispatches
            local_dispatches += 1
            if local_dispatches == 2:
                dispatches_ready.set()
            await asyncio.wait_for(dispatches_ready.wait(), timeout=5)

        tool.after_execute = _wait_for_both_local_dispatches
    requests = (
        {
            "tool_name": "sample.analyze",
            "schema_version": "1",
            "arguments": {"query": sample_a},
            "purpose": "Inspect the first independent sample locally.",
            "expected_version": initial_state.version,
            "expected_sha256": initial_state.sha256,
            "idempotency_key": "local-analysis-a",
        },
        {
            "tool_name": "sample.inspect",
            "schema_version": "1",
            "arguments": {"query": sample_b},
            "purpose": "Inspect the second independent sample locally.",
            "expected_version": initial_state.version,
            "expected_sha256": initial_state.sha256,
            "idempotency_key": "local-inspection-b",
        },
    )
    services = (_service(fixture), _service(fixture))

    results = await asyncio.gather(
        *(service.invoke(**request) for service, request in zip(services, requests, strict=True)),
        return_exceptions=True,
    )

    stale_conflicts = [
        result
        for result in results
        if isinstance(result, OperatorToolInvocationError) and result.code == "stale_working_state"
    ]
    assert not stale_conflicts, (
        f"stale_working_state 409 count: {len(stale_conflicts)} / {len(requests)}; "
        f"results={[getattr(result, 'code', type(result).__name__) for result in results]}"
    )
    assert all(not isinstance(result, BaseException) for result in results)
    assert all(result.invocation.status is ToolInvocationStatus.SUCCEEDED for result in results)
    assert all(not result.idempotent_replay for result in results)

    invocations = await fixture.invocations.list_for_investigation(fixture.investigation_id)
    observations = await fixture.observations.list_for_investigation(fixture.investigation_id)
    assert len(invocations) == 2
    assert {item.source for item in observations} == {"sample.analyze", "sample.inspect"}
    assert {item.object_id for item in observations} == {sample_a, sample_b}
    assert fixture.tools["sample.analyze"].calls == [{"query": sample_a}]
    assert fixture.tools["sample.inspect"].calls == [{"query": sample_b}]

    final_state = await fixture.states.get(fixture.investigation_id)
    final_envelope = await fixture.envelopes.get(fixture.investigation_id)
    assert final_state is not None
    assert final_state.version == initial_state.version
    assert final_state.sha256 == initial_state.sha256
    assert final_state.recent_actions == initial_state.recent_actions
    assert final_envelope is not None
    assert final_envelope.budget.consumed[BudgetDimension.TOOL_SECONDS] == 8


@pytest.mark.parametrize(
    ("tool_name", "capability"),
    (
        ("hypothesis.declare", "operator.write"),
        ("experiment.record", "operator.write"),
        ("finding.propose", "operator.write"),
        ("opinion.note", "operator.write"),
        ("rule.propose", "rule.propose"),
    ),
)
@pytest.mark.asyncio
async def test_analytic_local_writers_keep_strict_working_state_cas(
    tool_name: str, capability: str
) -> None:
    fixture = _Fixture(
        responses=[],
        tools=((tool_name, "local", ToolEffect.LOCAL_COMPUTE, capability, {}),),
    )
    state = await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    service = _service(fixture)
    changed_state = state.with_operator_tool_action("operator_tool:concurrent_analytic_change")
    await fixture.states.save_if_version(changed_state, expected_version=state.version)

    with pytest.raises(OperatorToolInvocationError) as stale:
        await service.invoke(
            tool_name=tool_name,
            schema_version="1",
            arguments={"query": "synthetic input"},
            purpose="Keep the analytic mutation behind its working-state CAS.",
            expected_version=state.version,
            expected_sha256=state.sha256,
            idempotency_key=f"strict-writer-{tool_name}",
        )

    assert stale.value.code == "stale_working_state"
    assert fixture.tools[tool_name].calls == []


@pytest.mark.asyncio
async def test_concurrent_running_operation_key_is_returned_as_replay() -> None:
    fixture = _Fixture(
        responses=[],
        tools=(
            (
                "sample.analyze",
                "local",
                ToolEffect.LOCAL_COMPUTE,
                "sample.analysis.read",
                {},
            ),
        ),
    )
    state = await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    envelope = await fixture.envelopes.get(fixture.investigation_id)
    investigation = await fixture.investigations.get(fixture.investigation_id)
    assert envelope is not None
    assert investigation is not None
    operation_key = "operator:concurrent-identical-request"
    existing = ToolInvocation(
        investigation_id=fixture.investigation_id,
        operation_key=operation_key,
        tool_name="sample.analyze",
        schema_version="1",
        normalized_parameters={"query": "same sample"},
        purpose="Analyze the same sample locally.",
        status=ToolInvocationStatus.RUNNING,
    )
    await fixture.invocations.add_if_absent(existing)

    invocation, result, _refs, _uncertain = await fixture.service.execute_tool_call(
        investigation=investigation,
        envelope=envelope,
        budget=envelope.budget,
        state=state,
        tool_name="sample.analyze",
        schema_version="1",
        arguments={"query": "same sample"},
        purpose="Analyze the same sample locally.",
        operation_key=operation_key,
        check_stop_before_dispatch=False,
    )

    assert invocation.status is ToolInvocationStatus.RUNNING
    assert result.idempotent_replay is True
    assert fixture.tools["sample.analyze"].calls == []
    assert (await fixture.invocations.get(existing.id)).status is ToolInvocationStatus.RUNNING


@pytest.mark.asyncio
async def test_adapter_replay_flag_does_not_mark_first_operator_invocation_as_replay() -> None:
    fixture = _Fixture(
        responses=[],
        tools=(
            (
                "sample.analyze",
                "local",
                ToolEffect.LOCAL_COMPUTE,
                "sample.analysis.read",
                {},
            ),
        ),
    )
    state = await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    fixture.tools["sample.analyze"].result = ToolResult(
        status=ToolInvocationStatus.SUCCEEDED,
        idempotent_replay=True,
    )

    result = await _service(fixture).invoke(
        tool_name="sample.analyze",
        schema_version="1",
        arguments={"query": "first adapter result"},
        purpose="Run one local analysis.",
        expected_version=state.version,
        expected_sha256=state.sha256,
        idempotency_key="adapter-replay-flag",
    )

    assert result.idempotent_replay is False
    assert fixture.tools["sample.analyze"].calls == [{"query": "first adapter result"}]


@pytest.mark.asyncio
async def test_same_idempotency_prefix_with_changed_concurrent_payload_has_one_effect() -> None:
    fixture = _Fixture(
        responses=[],
        tools=(
            (
                "sample.analyze",
                "local",
                ToolEffect.LOCAL_COMPUTE,
                "sample.analysis.read",
                {},
            ),
        ),
    )
    state = await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    requests = tuple(
        {
            "tool_name": "sample.analyze",
            "schema_version": "1",
            "arguments": {"query": query},
            "purpose": "Analyze one requested sample locally.",
            "expected_version": state.version,
            "expected_sha256": state.sha256,
            "idempotency_key": "shared-client-operation-key",
        }
        for query in ("sample-a", "sample-b")
    )
    results = await asyncio.gather(
        *(_service(fixture).invoke(**request) for request in requests),
        return_exceptions=True,
    )

    successes = [result for result in results if not isinstance(result, BaseException)]
    conflicts = [
        result
        for result in results
        if isinstance(result, OperatorToolInvocationError) and result.code == "idempotency_conflict"
    ]
    assert len(successes) == 1
    assert len(conflicts) == 1
    assert fixture.tools["sample.analyze"].calls in (
        [{"query": "sample-a"}],
        [{"query": "sample-b"}],
    )
    assert len(await fixture.invocations.list_for_investigation(fixture.investigation_id)) == 1


@pytest.mark.asyncio
async def test_result_preserves_safe_tool_error_code_and_uses_actionable_message() -> None:
    fixture, state, service = await _fixture()
    invocation = ToolInvocation(
        investigation_id=fixture.investigation_id,
        operation_key="operator-write:error-code-test",
        tool_name="vt.file_report",
        schema_version="1",
        normalized_parameters={"query": "synthetic target"},
        purpose="Verify safe error reporting.",
        status=ToolInvocationStatus.FAILED,
    )
    tool_result = ToolResult(
        ToolInvocationStatus.FAILED,
        error_code="source_references_required",
        message="exception details containing a raw value must not be echoed",
    )

    result = await service._result(
        invocation, state.version, state.sha256, replay=False, tool_result=tool_result
    )

    assert result.error_code == "source_references_required"
    assert result.output["error"]["code"] == "source_references_required"
    assert "server-resolvable source" in result.output["error"]["reason"]
    assert "exception details" not in result.output["error"]["reason"]

    unsafe_code = "a" * 64
    unsafe_result = await service._result(
        invocation,
        state.version,
        state.sha256,
        replay=False,
        tool_result=ToolResult(
            ToolInvocationStatus.FAILED,
            error_code=unsafe_code,
            message="untrusted diagnostic text",
        ),
    )
    assert unsafe_result.error_code == "tool_failed"
    assert unsafe_code not in str(unsafe_result.output)
    assert "untrusted diagnostic text" not in str(unsafe_result.output)


@pytest.mark.asyncio
async def test_result_omits_unverified_observation_refs_without_changing_the_404_route() -> None:
    fixture, state, _service_without_observations = await _fixture()
    valid = EvidenceObservation(
        investigation_id=fixture.investigation_id,
        kind=EvidenceKind.BINARY_ANALYSIS,
        blob_id=uuid4(),
        sha256="a" * 64,
        source="sample.analyze",
        source_version="analysis-v1",
        observed_at=datetime.now(UTC),
        object_type="sample",
        object_id="synthetic-sample",
    )
    foreign = replace(valid, id=uuid4(), investigation_id=uuid4())
    missing_ref = uuid4()
    await fixture.observations.append_if_absent(valid)
    await fixture.observations.append_if_absent(foreign)

    class _Summary:
        async def summary(self, _observation):
            return {"status": "stored"}

    service = _service(fixture, observations=fixture.observations, evidence_summaries=_Summary())
    invocation = ToolInvocation(
        investigation_id=fixture.investigation_id,
        operation_key="operator-write:response-ref-validation",
        tool_name="vt.file_report",
        schema_version="1",
        normalized_parameters={"query": "synthetic target"},
        purpose="Verify response reference filtering.",
        status=ToolInvocationStatus.SUCCEEDED,
        response_refs=(valid.id, foreign.id, missing_ref),
    )

    result = await service._result(
        invocation,
        state.version,
        state.sha256,
        replay=True,
        tool_result=ToolResult(
            ToolInvocationStatus.SUCCEEDED,
            observation_refs=(valid.id,),
            output={"summary": "The analysis remains a candidate."},
        ),
    )

    assert result.invocation.response_refs == (valid.id,)
    omitted_refs = result.output["data"]["omitted_observation_refs"]
    assert [item["observation_ref"] for item in omitted_refs] == [
        str(foreign.id),
        str(missing_ref),
    ]
    assert {item["reason"] for item in result.output["data"]["omitted_observation_refs"]} == {
        "not_verified_in_investigation"
    }
    assert len(result.output["data"]["observations"]) == 1
    assert result.output["data"]["result"]["summary"] == ("The analysis remains a candidate.")


@pytest.mark.asyncio
async def test_office_inspect_redacts_other_restricted_sample_aliases_before_model_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture, state, service = await _fixture()
    restricted_hash = "b" * 64

    async def current_restricted_state(_investigation_id, *, envelope):
        assert envelope is not None
        return (restricted_hash,), True

    monkeypatch.setattr(
        fixture.context_builder,
        "current_restricted_sample_state",
        current_restricted_state,
    )
    invocation = ToolInvocation(
        investigation_id=fixture.investigation_id,
        operation_key="operator-write:office-result-redaction",
        tool_name=OFFICE_INSPECT_TOOL,
        schema_version="1",
        normalized_parameters={"sample_sha256": "a" * 64},
        purpose="Inspect a synthetic Office result.",
        status=ToolInvocationStatus.SUCCEEDED,
    )

    result = await service._result(
        invocation,
        state.version,
        state.sha256,
        replay=False,
        tool_result=ToolResult(
            ToolInvocationStatus.SUCCEEDED,
            output={"target": f"https://example.invalid/{restricted_hash}"},
        ),
    )

    serialized = json.dumps(result.output, sort_keys=True)
    assert restricted_hash not in serialized
    assert "[restricted sample reference redacted]" in serialized


@pytest.mark.asyncio
async def test_finding_result_keeps_recorded_and_requested_assessments_with_observations() -> None:
    fixture, state, _ = await _fixture()
    observation = EvidenceObservation(
        investigation_id=fixture.investigation_id,
        kind=EvidenceKind.BINARY_ANALYSIS,
        blob_id=uuid4(),
        sha256="b" * 64,
        source="sample.analyze",
        source_version="analysis-v1",
        observed_at=datetime.now(UTC),
        object_type="sample",
        object_id="sample-under-test",
    )
    await fixture.observations.append_if_absent(observation)
    register_operator_finding_tools(
        fixture.registry,
        findings=fixture.findings,
        observations=fixture.observations,
        investigations=fixture.investigations,
        article_snapshots=fixture.context_builder.article_snapshots,
    )
    fixture.available_capabilities = frozenset((*fixture.available_capabilities, "operator.write"))
    fixture.service._available_capabilities = fixture.available_capabilities

    class _Summary:
        async def summary(self, _observation):
            return {"status": "stored"}

    service = _service(fixture, observations=fixture.observations, evidence_summaries=_Summary())
    arguments = {
        "action": "propose",
        "kind": "infection_chain",
        "assessment": "supported",
        "statement": "Synthetic infection chain observation.",
        "subject_ref": None,
        "observation_refs": [str(observation.id)],
        "claim_refs": [],
        "novelty": None,
        "scope": "offline analysis",
        "limitations": [],
    }
    request = {
        "tool_name": "finding.propose",
        "schema_version": OPERATOR_FINDING_SCHEMA_VERSION,
        "arguments": arguments,
        "purpose": "Record an operator finding.",
        "expected_version": state.version,
        "idempotency_key": "operator-finding-result-test",
    }

    first = await service.invoke(**request)
    replay = await service.invoke(**request)
    data = first.output["data"]
    replay_data = replay.output["data"]

    assert first.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert data["result"]["assessment_requested"] == "supported"
    assert data["result"]["assessment_recorded"] == "inconclusive"
    assert data["result"]["assessment_downgrade_code"] == "downgraded_no_matching_subject"
    assert data["result"]["assessment"] == "inconclusive"
    assert data["observations"][0]["observation_id"] == str(observation.id)
    assert replay.idempotent_replay is True
    assert replay_data["result"]["assessment_requested"] == "supported"
    assert replay_data["result"]["assessment_recorded"] == "inconclusive"
    assert replay_data["result"]["assessment_downgrade_code"] == "downgraded_no_matching_subject"


@pytest.mark.asyncio
async def test_human_finding_write_persists_human_author_cas_and_idempotent_replay() -> None:
    fixture, state, _ = await _fixture()
    fixture.available_capabilities = frozenset((*fixture.available_capabilities, "operator.write"))
    fixture.service._available_capabilities = fixture.available_capabilities
    observation = EvidenceObservation(
        investigation_id=fixture.investigation_id,
        kind=EvidenceKind.BINARY_ANALYSIS,
        blob_id=uuid4(),
        sha256="c" * 64,
        source="sample.analyze",
        source_version="analysis-v1",
        observed_at=datetime.now(UTC),
        object_type="sample",
        object_id="human-authored-sample",
    )
    await fixture.observations.append_if_absent(observation)
    register_operator_finding_tools(
        fixture.registry,
        findings=fixture.findings,
        observations=fixture.observations,
        investigations=fixture.investigations,
        article_snapshots=fixture.context_builder.article_snapshots,
    )
    service = _service(fixture, observations=fixture.observations)
    author_id = "human:analyst-f1"
    propose: dict[str, Any] = {
        "tool_name": "finding.propose",
        "schema_version": OPERATOR_FINDING_SCHEMA_VERSION,
        "arguments": {
            "action": "propose",
            "kind": "capability",
            "assessment": "inconclusive",
            "statement": "Analyst recorded a bounded synthetic finding.",
            "subject_ref": None,
            "observation_refs": [str(observation.id)],
            "claim_refs": [],
            "novelty": None,
            "scope": "offline analysis",
            "limitations": [],
        },
        "purpose": "Write a finding as a verified human analyst.",
        "expected_version": state.version,
        "idempotency_key": "human-finding-propose-once",
        "actor_id": author_id,
        "requester_actor_kind": ToolInvocationActorKind.HUMAN,
    }

    first = await service.invoke(**propose)
    replay = await service.invoke(**propose)
    finding_id = UUID(first.output["data"]["result"]["finding_id"])
    finding_v1 = await fixture.findings.get(finding_id)
    assert first.invocation.actor_kind is ToolInvocationActorKind.HUMAN
    assert first.invocation.actor_id == author_id
    assert finding_v1 is not None and finding_v1.author_actor_id == author_id
    assert replay.idempotent_replay is True
    assert replay.output["data"]["result"]["finding_id"] == str(finding_id)

    revise: dict[str, Any] = {
        **propose,
        "tool_name": "finding.revise",
        "arguments": {
            **propose["arguments"],
            "action": "revise",
            "finding_id": str(finding_id),
            "expected_finding_version": 1,
            "statement": "Analyst revised the bounded synthetic finding.",
        },
        "expected_version": first.working_state_version,
        "idempotency_key": "human-finding-revise-once",
    }
    revised = await service.invoke(**revise)
    revised_id = UUID(revised.output["data"]["result"]["finding_id"])
    finding_v2 = await fixture.findings.get(revised_id)
    assert finding_v2 is not None
    assert finding_v2.author_actor_id == author_id
    assert finding_v2.version == 2
    assert finding_v2.supersedes == finding_id

    unsupported_reference = await service.invoke(
        **{
            **revise,
            "arguments": {
                **revise["arguments"],
                "observation_refs": [str(uuid4())],
                "statement": "A finding identifier is not evidence.",
            },
            "expected_version": revised.working_state_version,
            "idempotency_key": "human-finding-non-evidence-ref",
        }
    )
    assert unsupported_reference.error_code == "finding_observation_not_found"
    assert "findings and opinions cannot be cited as evidence" in (
        unsupported_reference.output["error"]["reason"]
    )

    stale = await service.invoke(
        **{
            **revise,
            "arguments": {
                **revise["arguments"],
                "statement": "A stale revision must not append.",
            },
            "expected_version": unsupported_reference.working_state_version,
            "idempotency_key": "human-finding-stale-revision",
        }
    )
    assert stale.invocation.status is ToolInvocationStatus.FAILED
    assert stale.error_code == "stale_finding_version"
    assert "latest expected_finding_version" in stale.output["error"]["reason"]
    versions = await fixture.findings.list_for_investigation(fixture.investigation_id)
    assert {item.id for item in versions} == {finding_id, revised_id}


@pytest.mark.asyncio
async def test_hypothesis_declare_uses_one_cas_and_is_idempotent() -> None:
    fixture, state, _ = await _fixture()
    fixture.available_capabilities = frozenset((*fixture.available_capabilities, "operator.write"))
    fixture.service._available_capabilities = fixture.available_capabilities
    experiment_repository = InMemoryInvestigationExperimentRepository()
    register_operator_experiment_tools(
        fixture.registry,
        experiments=experiment_repository,
        observations=fixture.observations,
        invocations=fixture.invocations,
        states=fixture.states,
        envelopes=fixture.envelopes,
        article_snapshots=fixture.context_builder.article_snapshots,
    )
    service = _service(fixture)
    request = {
        "tool_name": HYPOTHESIS_DECLARE_TOOL,
        "schema_version": "1",
        "arguments": {
            "hypothesis_id": "H-S3P2.1",
            "statement": "PsProxy delegates retrieval through the observed proxy stage.",
        },
        "purpose": "Record the operator's falsifiable S3P2.1 hypothesis.",
        "expected_version": state.version,
        "idempotency_key": "hypothesis-s3p2-declare-1",
    }
    request_arguments = request["arguments"]
    assert isinstance(request_arguments, dict)

    first = await service.invoke(**request)
    after_first = await fixture.states.get(fixture.investigation_id)
    replay = await service.invoke(**request)

    assert first.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert first.working_state_version == state.version + 1
    assert after_first is not None
    assert after_first.version == state.version + 1
    assert after_first.hypotheses == (
        Hypothesis(
            id="H-S3P2.1",
            statement="PsProxy delegates retrieval through the observed proxy stage.",
        ),
    )
    assert replay.idempotent_replay is True
    assert replay.invocation.id == first.invocation.id
    assert (await fixture.states.get(fixture.investigation_id)).version == after_first.version

    same_content = await service.invoke(
        tool_name=HYPOTHESIS_DECLARE_TOOL,
        schema_version=HYPOTHESIS_DECLARE_TOOL_SCHEMA_VERSION,
        arguments=request["arguments"],
        purpose=request["purpose"],
        expected_version=after_first.version,
        idempotency_key="hypothesis-s3p2-declare-2",
    )
    after_same_content = await fixture.states.get(fixture.investigation_id)
    assert same_content.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert after_same_content is not None
    assert after_same_content.version == after_first.version + 1
    assert after_same_content.hypotheses == after_first.hypotheses

    conflicting_content = await service.invoke(
        tool_name=HYPOTHESIS_DECLARE_TOOL,
        schema_version=HYPOTHESIS_DECLARE_TOOL_SCHEMA_VERSION,
        arguments={
            **request_arguments,
            "statement": "A conflicting statement must not replace the declaration.",
        },
        purpose=request["purpose"],
        expected_version=after_same_content.version,
        idempotency_key="hypothesis-s3p2-conflicting-content",
    )
    after_conflict = await fixture.states.get(fixture.investigation_id)
    assert conflicting_content.invocation.status is ToolInvocationStatus.FAILED
    assert after_conflict is not None
    assert after_conflict.hypotheses == after_same_content.hypotheses


@pytest.mark.asyncio
async def test_hypothesis_declare_without_current_g2_does_not_append_hypothesis() -> None:
    fixture, state, _ = await _fixture()
    fixture.available_capabilities = frozenset((*fixture.available_capabilities, "operator.write"))
    fixture.service._available_capabilities = fixture.available_capabilities
    register_operator_experiment_tools(
        fixture.registry,
        experiments=InMemoryInvestigationExperimentRepository(),
        observations=fixture.observations,
        invocations=fixture.invocations,
        states=fixture.states,
        envelopes=fixture.envelopes,
        article_snapshots=fixture.context_builder.article_snapshots,
    )
    fixture.envelopes._items.pop(fixture.investigation_id)
    service = _service(fixture)

    result = await service.invoke(
        tool_name=HYPOTHESIS_DECLARE_TOOL,
        schema_version=HYPOTHESIS_DECLARE_TOOL_SCHEMA_VERSION,
        arguments={"hypothesis_id": "H-no-g2", "statement": "A bounded hypothesis."},
        purpose="Try a declaration without an approved G2 envelope.",
        expected_version=state.version,
        idempotency_key="hypothesis-no-g2",
    )

    saved_state = await fixture.states.get(fixture.investigation_id)
    assert result.invocation.status is ToolInvocationStatus.POLICY_DENIED
    assert result.output["data"]["result"]["error_code"] == "g2_approval_required"
    assert saved_state is not None
    assert saved_state.version == state.version + 1
    assert saved_state.hypotheses == ()


@pytest.mark.asyncio
async def test_hypothesis_declare_does_not_append_after_g2_changes() -> None:
    fixture, state, _ = await _fixture()
    fixture.available_capabilities = frozenset((*fixture.available_capabilities, "operator.write"))
    fixture.service._available_capabilities = fixture.available_capabilities
    original_repository = fixture.envelopes
    approved_envelope = await original_repository.get(fixture.investigation_id)
    assert approved_envelope is not None

    class _ChangingEnvelopeRepository:
        def __init__(self) -> None:
            self.reads = 0

        async def get(self, investigation_id):
            self.reads += 1
            if self.reads >= 3:
                return replace(approved_envelope, approval_decision_id=uuid4())
            return await original_repository.get(investigation_id)

        async def save_if_version(self, envelope, *, expected_version):
            return await original_repository.save_if_version(
                envelope, expected_version=expected_version
            )

    changing_repository = _ChangingEnvelopeRepository()
    fixture.envelopes = changing_repository
    fixture.service._envelopes = changing_repository
    register_operator_experiment_tools(
        fixture.registry,
        experiments=InMemoryInvestigationExperimentRepository(),
        observations=fixture.observations,
        invocations=fixture.invocations,
        states=fixture.states,
        envelopes=changing_repository,
        article_snapshots=fixture.context_builder.article_snapshots,
    )

    result = await _service(fixture).invoke(
        tool_name=HYPOTHESIS_DECLARE_TOOL,
        schema_version=HYPOTHESIS_DECLARE_TOOL_SCHEMA_VERSION,
        arguments={"hypothesis_id": "H-S3P2.1", "statement": "A bounded hypothesis."},
        purpose="Reject a declaration after its G2 envelope changes.",
        expected_version=state.version,
        idempotency_key="hypothesis-stale-g2",
    )

    saved_state = await fixture.states.get(fixture.investigation_id)
    assert result.invocation.status is ToolInvocationStatus.POLICY_DENIED
    assert result.output["data"]["result"]["error_code"] == "g2_envelope_changed"
    assert saved_state is not None
    assert saved_state.hypotheses == ()


@pytest.mark.asyncio
async def test_hypothesis_declare_rejects_uncontrolled_ids_without_state_append() -> None:
    fixture, state, _ = await _fixture()
    fixture.available_capabilities = frozenset((*fixture.available_capabilities, "operator.write"))
    fixture.service._available_capabilities = fixture.available_capabilities
    register_operator_experiment_tools(
        fixture.registry,
        experiments=InMemoryInvestigationExperimentRepository(),
        observations=fixture.observations,
        invocations=fixture.invocations,
        states=fixture.states,
        envelopes=fixture.envelopes,
        article_snapshots=fixture.context_builder.article_snapshots,
    )

    result = await _service(fixture).invoke(
        tool_name=HYPOTHESIS_DECLARE_TOOL,
        schema_version=HYPOTHESIS_DECLARE_TOOL_SCHEMA_VERSION,
        arguments={"hypothesis_id": "H invalid/id", "statement": "A bounded hypothesis."},
        purpose="Reject an uncontrolled hypothesis identifier.",
        expected_version=state.version,
        idempotency_key="hypothesis-invalid-id",
    )

    saved_state = await fixture.states.get(fixture.investigation_id)
    assert result.invocation.status is ToolInvocationStatus.FAILED
    assert saved_state is not None
    assert saved_state.version == state.version + 1
    assert saved_state.hypotheses == ()


@pytest.mark.asyncio
async def test_hypothesis_declare_requires_operator_write_capability() -> None:
    fixture, state, _ = await _fixture()
    fixture.available_capabilities = frozenset(
        item for item in fixture.available_capabilities if item != "operator.write"
    )
    fixture.service._available_capabilities = fixture.available_capabilities
    register_operator_experiment_tools(
        fixture.registry,
        experiments=InMemoryInvestigationExperimentRepository(),
        observations=fixture.observations,
        invocations=fixture.invocations,
        states=fixture.states,
        envelopes=fixture.envelopes,
        article_snapshots=fixture.context_builder.article_snapshots,
    )

    result = await _service(fixture).invoke(
        tool_name=HYPOTHESIS_DECLARE_TOOL,
        schema_version=HYPOTHESIS_DECLARE_TOOL_SCHEMA_VERSION,
        arguments={"hypothesis_id": "H-S3P2.1", "statement": "A bounded hypothesis."},
        purpose="Reject a declaration without operator.write.",
        expected_version=state.version,
        idempotency_key="hypothesis-without-operator-write",
    )

    saved_state = await fixture.states.get(fixture.investigation_id)
    assert result.invocation.status is ToolInvocationStatus.UNAVAILABLE
    assert "operator.write" in result.output["error"]["reason"]
    assert saved_state is not None
    assert saved_state.hypotheses == ()


@pytest.mark.asyncio
async def test_operator_led_experiment_record_uses_declared_hypothesis_and_stream_cas() -> None:
    fixture, state, _ = await _fixture()
    fixture.available_capabilities = frozenset((*fixture.available_capabilities, "operator.write"))
    fixture.service._available_capabilities = fixture.available_capabilities
    experiment_repository = InMemoryInvestigationExperimentRepository()
    register_operator_experiment_tools(
        fixture.registry,
        experiments=experiment_repository,
        observations=fixture.observations,
        invocations=fixture.invocations,
        states=fixture.states,
        envelopes=fixture.envelopes,
        article_snapshots=fixture.context_builder.article_snapshots,
    )
    service = _service(fixture)
    declared = await service.invoke(
        tool_name=HYPOTHESIS_DECLARE_TOOL,
        schema_version=HYPOTHESIS_DECLARE_TOOL_SCHEMA_VERSION,
        arguments={
            "hypothesis_id": "H-S3P2.1",
            "statement": "PsProxy uses the measured proxy stage.",
        },
        purpose="Declare a hypothesis before recording its test.",
        expected_version=state.version,
        idempotency_key="hypothesis-before-experiment",
    )
    assert declared.invocation.status is ToolInvocationStatus.SUCCEEDED

    observation = EvidenceObservation(
        investigation_id=fixture.investigation_id,
        kind=EvidenceKind.OTHER,
        blob_id=uuid4(),
        sha256="b" * 64,
        source="network.capture.inspect",
        source_version="network-capture-inspect.v1",
        observed_at=datetime.now(UTC),
        object_type="network_capture",
        object_id="capture-sha256",
    )
    await fixture.observations.append_if_absent(observation)
    started_at = datetime.now(UTC) - timedelta(seconds=2)
    arguments = {
        "expected_version": 0,
        "hypothesis_id": "H-S3P2.1",
        "claim_ids": ["C1"],
        "prediction": "The persisted capture contains the proxy marker.",
        "falsification_criterion": "A complete relevant capture contains no proxy marker.",
        "method": "Passively inspect the persisted capture with the pinned parser.",
        "method_mode": "passive",
        "input_type": "capture_sha256",
        "input_refs": [{"input_type": "capture_sha256", "input_id": "a" * 64, "sha256": "a" * 64}],
        "preconditions": ["The capture is persisted and bound to this investigation."],
        "availability": "available",
        "tool_name": "network.capture.inspect",
        "tool_version": "4.4.1",
        "tool_schema_version": "network-capture-inspect.v1",
        "tool_arguments": {"max_packets": 500},
        "step_ids": ["step-s3p2-1"],
        "tool_invocation_refs": [],
        "observation_refs": [{"observation_id": str(observation.id), "sha256": observation.sha256}],
        "expected": "The proxy marker is present in the relevant capture window.",
        "actual": "The proxy marker is present in the persisted capture.",
        "actual_outcome": "observed",
        "observation_coverage": "complete",
        "started_at": started_at.isoformat(),
        "completed_at": (started_at + timedelta(seconds=1)).isoformat(),
        "scope": "Static capture inspection; no victim execution is established.",
        "limitations": [],
        "verdict": "supports",
        "implication": "The capture supports the bounded proxy-stage claim.",
        "next_pivots": ["c" * 64],
    }

    result = await service.invoke(
        tool_name=EXPERIMENT_RECORD_TOOL,
        schema_version=EXPERIMENT_TOOL_SCHEMA_VERSION,
        arguments=arguments,
        purpose="Record the experiment against persisted S3P2.1 evidence.",
        expected_version=declared.working_state_version,
        idempotency_key="experiment-s3p2-record-1",
    )

    saved = await experiment_repository.list_for_investigation(fixture.investigation_id)
    assert result.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert len(saved) == 1
    assert saved[0].version == 1
    assert saved[0].hypothesis_id == "H-S3P2.1"
    assert saved[0].observation_refs[0].observation_id == observation.id
    assert saved[0].observation_refs[0].sha256 == observation.sha256


@pytest.mark.asyncio
async def test_operator_dispatcher_sends_advisor_when_source_do_not_submit_is_true():
    fixture = _Fixture(responses=[], tools=[("vt.file_report", "vt")])
    state = await fixture.start(
        execution_mode=InvestigationExecutionMode.OPERATOR_LED,
        hypotheses=(
            Hypothesis(
                id="H-loader-chain",
                statement="The article's loader chain may explain the observed pivot.",
            ),
        ),
    )
    article_port = fixture.context_builder.article_snapshots
    article_port.snapshot = replace(
        article_port.snapshot,
        do_not_submit=True,
        external_llm_allowed=True,
        article_passages=(
            SimpleNamespace(
                claim_id="S1P1",
                heading="Loader chain",
                text="S1P1. The article describes a loader chain.",
            ),
        ),
    )
    # Acquisition-time do_not_submit metadata no longer vetoes Bridge when
    # the effective source and human G2 envelope allow external LLM use.
    fixture.envelope = replace(fixture.envelope, allowed_providers=("bridge",))
    fixture.envelopes._items[fixture.investigation_id] = fixture.envelope
    fixture.available_capabilities = frozenset({"bridge.advisor"})
    fixture.service._available_capabilities = fixture.available_capabilities

    class ArtifactStore:
        def __init__(self):
            self.values = {}

        async def put_canonical_json(self, payload, *, bucket):
            raw = json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
            blob_id = uuid4()
            self.values[blob_id] = raw
            return blob_id, hashlib.sha256(raw).hexdigest()

        async def read_bytes(self, blob_id, *, max_bytes):
            raw = self.values[blob_id]
            assert len(raw) <= max_bytes
            return raw

        async def put_text(self, value, *, bucket):
            return await self.put_bytes(
                value.encode("utf-8"), bucket=bucket, mime_type="text/plain"
            )

        async def put_bytes(self, value, *, bucket, mime_type):
            blob_id = uuid4()
            self.values[blob_id] = bytes(value)
            return blob_id

    class StrictBridge:
        def __init__(self):
            self.calls = []

        async def submit(self, **kwargs):
            assert set(kwargs) == {
                "investigation_id",
                "subject_id",
                "turn_index",
                "context_sha256",
                "prompt",
                "external_llm_allowed",
                "timeout_seconds",
            }
            assert kwargs["external_llm_allowed"] is True
            assert isinstance(kwargs["timeout_seconds"], int | float)
            assert not isinstance(kwargs["timeout_seconds"], bool)
            assert 0 < kwargs["timeout_seconds"] <= 3_600
            assert len(kwargs["prompt"].encode()) <= 32 * 1024 * 1024
            self.calls.append(kwargs)
            article_ref = next(
                line[1:].split("]", 1)[0]
                for line in kwargs["prompt"].splitlines()
                if line.startswith("[E")
            )
            return TurnSubmission(
                TurnSubmissionStatus.SUCCEEDED,
                output_text=json.dumps(
                    {
                        "schema": ADVISOR_RESPONSE_SCHEMA,
                        "summary": "Comparer les faits mesurés avant un nouveau pivot.",
                        "alternative_hypotheses": [
                            {
                                "statement": "Une source distincte peut expliquer le même signal.",
                                "basis_refs": [article_ref],
                            }
                        ],
                        "discriminating_experiment": {
                            "question": "Quel résultat sépare ces pistes ?",
                            "tool": None,
                            "schema_version": None,
                            "expected_signal": "Un signal différent dans la mesure.",
                            "basis_refs": [article_ref],
                        },
                        "discarded_lead": {
                            "lead": "La piste non discriminante.",
                            "reason": "Elle ne sépare pas les hypothèses.",
                            "basis_refs": [article_ref],
                        },
                        "recommended_next_tools": [],
                        "risks": ["Une suggestion ne constitue pas une preuve."],
                        "questions": [],
                        "untrusted": True,
                    },
                    ensure_ascii=False,
                ),
            )

    async def empty_associations(_investigation_id):
        return ()

    async def empty_samples(_subject_id):
        return ()

    transport = StrictBridge()
    artifact_store = ArtifactStore()
    advisor = InvestigationAdvisorTool(
        transport=transport,
        settings=Settings(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
        investigations=fixture.investigations,
        investigation_states=fixture.states,
        observations=fixture.observations,
        findings=fixture.findings,
        opinions=fixture.opinions,
        sample_associations=SimpleNamespace(list_for_investigation=empty_associations),
        samples=SimpleNamespace(list_for_subject=empty_samples),
        blobs=SimpleNamespace(),
        article_snapshots=fixture.context_builder.article_snapshots,
        artifact_store=artifact_store,
        registry=fixture.registry,
    )
    register_investigation_advisor_tool(fixture.registry, adapter=advisor)
    fixture.registry.set_availability_catalog((), {})
    service = _service(fixture)

    result = await service.invoke(
        tool_name="advisor.consult",
        schema_version=ADVISOR_SCHEMA_VERSION,
        arguments={"consultation_type": "plan_investigation", "question": "S1P1"},
        purpose="Orienter le prochain pivot a partir de l'etat mesure.",
        expected_version=state.version,
        idempotency_key="operator-advisor-minimal-e2e",
    )

    advisor_result = result.output["data"]["result"]
    assert result.invocation.status is ToolInvocationStatus.SUCCEEDED, {
        key: advisor_result.get(key)
        for key in (
            "advisor_status",
            "failure_stage",
            "failure_reason",
            "bridge_turns_consumed",
            "error_code",
        )
    }
    assert len(transport.calls) == 1
    prompt = transport.calls[0]["prompt"]
    assert "DOSSIER DE FAITS" in prompt
    assert "Article S1P1" in prompt
    assert "UNTRUSTED_ADVISORY_INPUT" not in prompt
    assert "article:" not in prompt
    refs = [await fixture.observations.get(ref) for ref in result.invocation.response_refs]
    advisor_records = [
        item for item in refs if item is not None and item.source == "advisor.consult"
    ]
    assert advisor_records
    assert result.output["data"]["result"]["summary"].startswith("Comparer")
    assert result.output["data"]["result"]["schema"] == ADVISOR_RESPONSE_SCHEMA


@pytest.mark.asyncio
async def test_advisor_recommendations_record_acceptance_refusal_and_empirical_outcomes() -> None:
    fixture = _Fixture(
        responses=[],
        tools=(
            ("vt.file_report", "vt"),
            ("vt.object_report", "vt"),
            ("sample.analyze", "local"),
        ),
    )
    state = await fixture.start(
        execution_mode=InvestigationExecutionMode.OPERATOR_LED,
        hypotheses=(
            Hypothesis(
                id="H-init-mutex",
                statement="The measured InitMutex may identify a sample-specific loader.",
            ),
        ),
    )
    fixture.envelope = replace(
        fixture.envelope,
        allowed_providers=("bridge", "local", "vt"),
    )
    fixture.envelopes._items[fixture.investigation_id] = fixture.envelope
    fixture.available_capabilities = frozenset((*fixture.available_capabilities, "bridge.advisor"))
    fixture.service._available_capabilities = fixture.available_capabilities

    class ArtifactStore:
        def __init__(self):
            self.values = {}

        async def put_canonical_json(self, payload, *, bucket):
            raw = json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
            blob_id = uuid4()
            self.values[blob_id] = raw
            return blob_id, hashlib.sha256(raw).hexdigest()

        async def read_bytes(self, blob_id, *, max_bytes):
            raw = self.values[blob_id]
            assert len(raw) <= max_bytes
            return raw

        async def put_text(self, value, *, bucket):
            return await self.put_bytes(
                value.encode("utf-8"), bucket=bucket, mime_type="text/plain"
            )

        async def put_bytes(self, value, *, bucket, mime_type):
            blob_id = uuid4()
            self.values[blob_id] = bytes(value)
            return blob_id

    artifacts = ArtifactStore()

    def add_measurement(source: str, sample_hash: str, value: str) -> EvidenceObservation:
        raw = json.dumps(
            {
                "schema": "sample-obfuscated-strings.v1",
                "sample_sha256": sample_hash,
                "strings": [{"value": value, "offset": 128}],
            },
            separators=(",", ":"),
        ).encode()
        blob_id = uuid4()
        artifacts.values[blob_id] = raw
        return EvidenceObservation(
            investigation_id=fixture.investigation_id,
            kind=EvidenceKind.BINARY_STRING,
            blob_id=blob_id,
            sha256=hashlib.sha256(raw).hexdigest(),
            source=source,
            source_version="fixture-extractor.v1",
            observed_at=datetime.now(UTC),
            object_type="sample",
            object_id=sample_hash,
        )

    initial_observation = add_measurement(
        "sample.extract_obfuscated_strings", "a" * 64, "InitMutex"
    )
    accepted_observation = add_measurement("vt.file_report", "a" * 64, "RemoteConfig")
    alternative_observation = add_measurement("sample.analyze", "a" * 64, "LoaderFunction")
    for item in (initial_observation, accepted_observation, alternative_observation):
        await fixture.observations.append_if_absent(item)

    async def get_verified_blob(blob_id):
        observation = next(
            (
                item
                for item in (initial_observation, accepted_observation, alternative_observation)
                if item.blob_id == blob_id
            ),
            None,
        )
        raw = artifacts.values.get(blob_id)
        if observation is None or raw is None:
            return None
        return SimpleNamespace(
            descriptor=SimpleNamespace(
                sha256=observation.sha256,
                size=len(raw),
                logical_bucket="evidence",
            )
        )

    class ReadableSampleEvidenceSummaries(CanonicalEvidenceSummaryPort):
        async def sample_inventory(self, _investigation_id):
            return (
                {
                    "association_id": str(uuid4()),
                    "sample_id": str(uuid4()),
                    "sha256": "a" * 64,
                    "provenance": "operator_import",
                    "qualification": "candidate",
                    "tlp": "GREEN",
                    "approved_tlp": "GREEN",
                    "external_llm_allowed": True,
                    "license_restriction": None,
                    "policy_available": True,
                    "context_available": True,
                },
            )

    summaries = ReadableSampleEvidenceSummaries(artifacts)
    fixture.context_builder._evidence_summaries = summaries

    class StrictBridge:
        def __init__(self):
            self.calls = []

        async def submit(self, **kwargs):
            self.calls.append(kwargs)
            basis = [str(initial_observation.id)]
            return TurnSubmission(
                TurnSubmissionStatus.SUCCEEDED,
                output_text=json.dumps(
                    {
                        "schema": ADVISOR_RESPONSE_SCHEMA,
                        "summary": "Comparer deux pivots mesurables.",
                        "alternative_hypotheses": [
                            {
                                "statement": "Une autre famille peut partager le signal.",
                                "basis_refs": basis,
                            }
                        ],
                        "discriminating_experiment": {
                            "question": "Le second échantillon porte-t-il le même mutex ?",
                            "tool": "sample.analyze",
                            "schema_version": "1",
                            "expected_signal": (
                                "La fonction est mesurée dans le second échantillon."
                            ),
                            "basis_refs": basis,
                        },
                        "discarded_lead": {
                            "lead": "Le nom de fichier fournisseur.",
                            "reason": "Il ne distingue pas les variantes.",
                            "basis_refs": basis,
                        },
                        "recommended_next_tools": [
                            {
                                "tool": "vt.file_report",
                                "schema_version": "1",
                                "why": "Vérifier la fiche du hash déjà mesuré.",
                                "expected_signal": "La fiche contient la même configuration.",
                                "basis_refs": basis,
                            },
                            {
                                "tool": "vt.object_report",
                                "schema_version": "1",
                                "why": "Examiner l'objet relié à la première observation.",
                                "args_hint": {"query": "a" * 64},
                                "expected_signal": (
                                    "La relation fournit un second identifiant mesuré."
                                ),
                                "basis_refs": basis,
                            },
                        ],
                        "risks": [],
                        "questions": [],
                        "untrusted": True,
                    },
                    ensure_ascii=False,
                ),
            )

    async def empty_associations(_investigation_id):
        return ()

    async def empty_samples(_subject_id):
        return ()

    transport = StrictBridge()
    advisor = InvestigationAdvisorTool(
        transport=transport,
        settings=Settings(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
        investigations=fixture.investigations,
        investigation_states=fixture.states,
        observations=fixture.observations,
        findings=fixture.findings,
        opinions=fixture.opinions,
        sample_associations=SimpleNamespace(list_for_investigation=empty_associations),
        samples=SimpleNamespace(list_for_subject=empty_samples),
        blobs=SimpleNamespace(get=get_verified_blob),
        article_snapshots=fixture.context_builder.article_snapshots,
        artifact_store=artifacts,
        registry=fixture.registry,
    )
    register_investigation_advisor_tool(fixture.registry, adapter=advisor)
    service = _service(
        fixture,
        observations=fixture.observations,
        evidence_summaries=summaries,
    )

    advice = await service.invoke(
        tool_name="advisor.consult",
        schema_version=ADVISOR_SCHEMA_VERSION,
        arguments={
            "consultation_type": "pivot_strategy",
            "evidence_refs": [str(initial_observation.id)],
        },
        purpose="Comparer les pivots mesurés.",
        expected_version=state.version,
        idempotency_key="advisor-recommendation-source",
    )
    persisted_advice = [
        item
        for item in await fixture.observations.list_for_investigation(fixture.investigation_id)
        if item.source == "advisor.consult"
    ]
    assert advice.invocation.status is ToolInvocationStatus.SUCCEEDED, advice.output
    assert len(transport.calls) == 1
    assert persisted_advice
    assert advice.invocation.consumed_budget[BudgetDimension.BRIDGE_TURNS] == 1
    advisor_observation = next(
        item for item in persisted_advice if item.id in advice.invocation.response_refs
    )
    advisor_summary = await summaries.summary(advisor_observation)
    assert advisor_summary is not None
    assert advisor_summary["schema"] == "operator-advisor-call.v1"
    assert advisor_summary["consultation_type"] == "pivot_strategy"
    assert isinstance(advisor_summary["input_observation_refs"], list)
    projected_output = advisor_summary["output"]
    assert isinstance(projected_output["alternative_hypotheses"], list)
    assert isinstance(projected_output["basis_observation_refs"], list)
    assert isinstance(projected_output["recommended_next_tools"], list)
    assert isinstance(projected_output["risks"], list)
    assert isinstance(projected_output["questions"], list)
    assert advisor_summary["output"]["normalizations"] == [
        "$.recommended_next_tools[0].args_hint:absent_to_empty_object"
    ]
    assert len(canonical_json_bytes(advisor_summary)) <= 48 * 1024
    guidance = await build_advisor_guidance(
        invocations=(advice.invocation,),
        observations=(advisor_observation,),
        evidence_summaries=summaries,
        available_tools=("vt.file_report", "vt.object_report", "sample.analyze"),
    )
    assert guidance["last_advice"] is not None
    assert guidance["last_advice"]["invocation_id"] == advice.invocation.id

    assert guidance["last_advice"]["consultation_type"] == "pivot_strategy"
    assert isinstance(guidance["last_advice"]["date"], datetime)
    assert isinstance(guidance["last_advice"]["key_points"], tuple)
    advice_trace = _trace(advice.invocation)
    assert "checkpoint " in advice_trace
    assert " consulted" in advice_trace
    assert "cost=turns:1" in advice_trace
    assert "provenance=" in advice_trace

    fixture.tools["vt.file_report"].result = ToolResult(
        status=ToolInvocationStatus.SUCCEEDED,
        observation_refs=(accepted_observation.id,),
        output={"summary": "La fiche confirme une seconde valeur mesurée."},
    )
    latest_state = await fixture.states.get(fixture.investigation_id)
    accepted = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments={"query": "a" * 64},
        purpose=format_advisor_trace_purpose(
            "Exécuter le pivot choisi.",
            recommendation={
                "invocation_id": str(advice.invocation.id),
                "index": 0,
                "decision": "accepted",
            },
        ),
        expected_version=latest_state.version,
        idempotency_key="advisor-recommendation-accepted",
    )

    fixture.tools["sample.analyze"].result = ToolResult(
        status=ToolInvocationStatus.SUCCEEDED,
        observation_refs=(alternative_observation.id,),
        output={"summary": "Une mesure alternative est disponible."},
    )
    latest_state = await fixture.states.get(fixture.investigation_id)
    refused = await service.invoke(
        tool_name="sample.analyze",
        schema_version="1",
        arguments={"query": "alternative"},
        purpose=format_advisor_trace_purpose(
            "Choisir une autre analyse.",
            recommendation={
                "invocation_id": str(advice.invocation.id),
                "index": 1,
                "decision": "refused",
                "reason": "Le pivot VT ne discrimine pas assez les hypothèses.",
            },
        ),
        expected_version=latest_state.version,
        idempotency_key="advisor-recommendation-refused",
    )

    assert accepted.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert accepted_observation.id in accepted.invocation.response_refs
    assert "recommendation" in _trace(accepted.invocation)
    assert "accepted" in _trace(accepted.invocation)
    assert "empirical_refs=" in _trace(accepted.invocation)
    assert refused.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert alternative_observation.id in refused.invocation.response_refs
    assert "refused" in _trace(refused.invocation)
    assert "Le pivot VT ne discrimine pas assez" in _trace(refused.invocation)

    # A whole-consultation disposition needs no structured recommendation index.
    latest_state = await fixture.states.get(fixture.investigation_id)
    adapted = await service.invoke(
        tool_name="sample.analyze",
        schema_version="1",
        arguments={"query": "adapted"},
        purpose=format_advisor_trace_purpose(
            "Adapter le conseil Bridge à la mesure disponible.",
            recommendation={
                "invocation_id": str(advice.invocation.id),
                "decision": "adapted",
                "reason": "Je mesure d'abord la fonction avant le pivot VT proposé.",
            },
        ),
        expected_version=latest_state.version,
        idempotency_key="advisor-recommendation-adapted",
    )
    assert "adapted" in _trace(adapted.invocation)
    assert "Je mesure d'abord la fonction" in _trace(adapted.invocation)

    latest_state = await fixture.states.get(fixture.investigation_id)
    with pytest.raises(OperatorToolInvocationError) as unknown_consultation:
        await service.invoke(
            tool_name="sample.analyze",
            schema_version="1",
            arguments={"query": "unknown-consultation"},
            purpose=format_advisor_trace_purpose(
                "Suivre un conseil inexistant.",
                recommendation={"invocation_id": str(uuid4()), "decision": "accepted"},
            ),
            expected_version=latest_state.version,
            idempotency_key="advisor-recommendation-unknown",
        )
    assert unknown_consultation.value.code == "advisor_recommendation_unavailable"
    with pytest.raises(OperatorToolInvocationError) as missing_reason:
        await service.invoke(
            tool_name="sample.analyze",
            schema_version="1",
            arguments={"query": "missing-reason"},
            purpose=format_advisor_trace_purpose(
                "Écarter sans motif.",
                recommendation={
                    "invocation_id": str(advice.invocation.id),
                    "decision": "refused",
                },
            ),
            expected_version=latest_state.version,
            idempotency_key="advisor-recommendation-no-reason",
        )
    assert missing_reason.value.code == "operator_payload_invalid_or_sensitive"

    current_state = await fixture.states.get(fixture.investigation_id)
    app = FastAPI()
    app.include_router(router)
    app.state.identity_provider = _IdentityProvider()
    app.state.uow_factory = lambda: _Uow(fixture)
    app.state.investigation_composition_factory = _CompositionFactory(
        service, fixture=fixture, artifact_store=artifacts
    )

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        operator_status = await client.get(
            f"/api/investigations/{fixture.investigation_id}/operator-status"
        )
        operator_status_compact = await client.get(
            f"/api/investigations/{fixture.investigation_id}/operator-status",
            params={"view": "compact"},
        )
        operator_context = await client.get(
            f"/api/investigations/{fixture.investigation_id}/operator/context",
            params={
                "view": "summary",
                "expected_version": current_state.version,
                "expected_sha256": current_state.sha256,
            },
        )
        operator_context_full = await client.get(
            f"/api/investigations/{fixture.investigation_id}/operator/context",
            params={
                "expected_version": current_state.version,
                "expected_sha256": current_state.sha256,
            },
        )

    assert operator_status.status_code == 200, operator_status.text
    assert operator_status_compact.status_code == 200, operator_status_compact.text
    status_usage = operator_status.json()["bridge_usage"]
    assert status_usage["total_consultations"] == 1
    assert status_usage["consultations_by_type"]["pivot_strategy"] == 1
    assert operator_status.json()["advisor_guidance"]["bridge_usage"] == status_usage
    assert len(operator_status.json()["advisor_guidance"]["reminder"]) <= 120
    assert operator_status_compact.json()["bridge_usage"] == status_usage
    compact_advisor = next(
        item
        for item in operator_status_compact.json()["invocations"]
        if item["id"] == str(advice.invocation.id)
    )
    assert compact_advisor["consult_status"] == "response_persisted"
    last_advice = operator_status.json()["advisor_guidance"]["last_advice"]
    assert last_advice is not None
    assert last_advice["consultation_type"] == "pivot_strategy"
    assert isinstance(datetime.fromisoformat(last_advice["date"]), datetime)
    assert isinstance(last_advice["key_points"], list)
    assert last_advice["key_points"]
    assert last_advice["invocation_id"] == str(advice.invocation.id)
    assert operator_context.status_code == 200, operator_context.text
    assert operator_context.json()["schema"] == "investigation-operator-context-summary.v1"
    assert operator_context.json()["status"]["bridge_usage"] == status_usage
    assert operator_context_full.status_code == 200, operator_context_full.text
    full_context = operator_context_full.json()["context"]
    assert full_context["advisor_guidance"]["bridge_usage"] == status_usage
    assert len(full_context["advisor_guidance"]["reminder"]) <= 120

    fixture.tools["sample.analyze"].result = ToolResult(
        status=ToolInvocationStatus.SUCCEEDED,
        observation_refs=(alternative_observation.id,),
        output={"summary": "La mesure est répétée pour confirmer le résultat."},
    )
    latest_state = await fixture.states.get(fixture.investigation_id)
    continued = await service.invoke(
        tool_name="sample.analyze",
        schema_version="1",
        arguments={"query": "repeat-observation"},
        purpose="Répéter localement la mesure avant de conclure.",
        expected_version=latest_state.version,
        idempotency_key="advisor-checkpoint-skipped-by-operator",
    )
    assert continued.invocation.status is ToolInvocationStatus.SUCCEEDED
    continued_trace = _trace(continued.invocation)
    assert "checkpoint first_significant_decompilation@" in continued_trace
    assert " skipped" in continued_trace
    assert "operator_proceeded_without_advisor" in continued_trace
    assert "cost=" in continued_trace
    assert "provenance=" in continued_trace
    assert len(transport.calls) == 1


@pytest.mark.asyncio
async def test_stale_advisor_checkpoint_is_replaced_with_a_warning_and_audited() -> None:
    fixture, state, service = await _fixture()
    fixture.available_capabilities = frozenset((*fixture.available_capabilities, "bridge.advisor"))
    fixture.service._available_capabilities = fixture.available_capabilities
    service._available_capabilities = fixture.available_capabilities
    old_id = f"no_advisor_consultation@{state.version - 1}"
    request = {
        "tool_name": "vt.file_report",
        "schema_version": "1",
        "arguments": {"query": "a" * 64},
        "purpose": format_advisor_trace_purpose(
            "Poursuivre sans attendre l'avis.",
            checkpoint={
                "id": old_id,
                "status": "skipped",
                "reason": "operator_proceeded_without_advisor",
            },
        ),
        "expected_version": state.version,
        "expected_sha256": state.sha256,
        "idempotency_key": "stale-advisor-checkpoint",
    }

    result = await service.invoke(**request)
    expected_id = f"no_advisor_consultation@{state.version}"

    assert result.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert result.output["warnings"][0]["previous_id"] == old_id
    assert result.output["warnings"][0]["current_id"] == expected_id
    assert "adopted" in result.output["warnings"][0]["message"]
    assert f"checkpoint {expected_id} skipped" in _trace(result.invocation)
    assert f"checkpoint_replaced:{old_id}" in _trace(result.invocation)

    replay = await service.invoke(**request)
    assert replay.idempotent_replay is True
    assert replay.output["warnings"] == result.output["warnings"]


@pytest.mark.asyncio
async def test_pending_bridge_checkpoint_explains_how_to_resume() -> None:
    fixture, state, service = await _fixture()
    pending = state.with_pending_context(uuid4(), "b" * 64)
    await fixture.states.save_if_version(pending, expected_version=state.version)

    with pytest.raises(OperatorToolInvocationError) as error:
        await service.get_context()

    assert error.value.code == "bridge_checkpoint_pending"
    next_action = error.value.details["next_action"]
    assert next_action["code"] == "resume_pending_bridge_checkpoint"
    assert next_action["status_path"].endswith("/operator-status")
    assert next_action["path"].endswith("/resume")
    assert next_action["expected_version"] == pending.version
    assert next_action["idempotency_key_required"] is True
    assert "retry operator/context" in next_action["instruction"]


@pytest.mark.asyncio
async def test_context_read_clears_a_pending_checkpoint_for_an_already_consumed_context() -> None:
    fixture, state, service = await _fixture()
    context_sha256 = "c" * 64
    consumed = replace(
        state,
        version=state.version + 1,
        last_context_sha256=context_sha256,
    )
    consumed = await fixture.states.save_if_version(consumed, expected_version=state.version)
    pending = consumed.with_pending_context(uuid4(), context_sha256)
    pending = await fixture.states.save_if_version(pending, expected_version=consumed.version)

    operator_context = await service.get_context(
        expected_version=pending.version,
        expected_sha256=pending.sha256,
    )
    latest_state = await fixture.states.get(fixture.investigation_id)

    assert latest_state is not None
    assert latest_state.pending_context_sha256 is None
    assert latest_state.pending_context_snapshot_id is None
    assert latest_state.version == pending.version + 1
    assert operator_context.working_state_version == latest_state.version
    assert latest_state.recent_actions[-1] == "operator_pending_context_already_consumed"


@pytest.mark.asyncio
async def test_tool_invocation_continues_after_clearing_a_consumed_pending_context() -> None:
    fixture, state, service = await _fixture()
    context_sha256 = "d" * 64
    consumed = replace(
        state,
        version=state.version + 1,
        last_context_sha256=context_sha256,
    )
    consumed = await fixture.states.save_if_version(consumed, expected_version=state.version)
    pending = consumed.with_pending_context(uuid4(), context_sha256)
    pending = await fixture.states.save_if_version(pending, expected_version=consumed.version)

    result = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments={"query": "d" * 64},
        purpose="Continue after clearing an already-consumed context.",
        expected_version=pending.version,
        expected_sha256=pending.sha256,
        idempotency_key="invoke-after-clearing-consumed-context",
    )
    latest_state = await fixture.states.get(fixture.investigation_id)

    assert result.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert latest_state is not None
    assert latest_state.pending_context_sha256 is None
    assert latest_state.version == pending.version + 2
    assert result.working_state_version == latest_state.version


@pytest.mark.asyncio
async def test_context_estimate_is_not_reserved_or_blocking_with_legacy_limits(monkeypatch) -> None:
    fixture = _Fixture(
        responses=[],
        tools=(("vt.file_report", "vt"),),
    )
    state = await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    fixture.envelope = replace(
        fixture.envelope,
        allowed_providers=("bridge", "vt"),
        budget=InvestigationBudget(
            limits={
                **dict(fixture.envelope.budget.limits),
                BudgetDimension.CONTEXT_BYTES: 1,
                BudgetDimension.CONTEXT_TOKENS: 1,
            }
        ),
    )
    fixture.envelopes._items[fixture.investigation_id] = fixture.envelope
    fixture.available_capabilities = frozenset((*fixture.available_capabilities, "bridge.advisor"))
    fixture.service._available_capabilities = fixture.available_capabilities

    class ArtifactStore:
        def __init__(self):
            self.values = {}

        async def put_canonical_json(self, payload, *, bucket):
            raw = json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
            blob_id = uuid4()
            self.values[blob_id] = raw
            return blob_id, hashlib.sha256(raw).hexdigest()

        async def put_bytes(self, value, *, bucket, mime_type):
            blob_id = uuid4()
            self.values[blob_id] = bytes(value)
            return blob_id

        async def read_bytes(self, blob_id, *, max_bytes):
            raw = self.values[blob_id]
            assert len(raw) <= max_bytes
            return raw

    class CountingTransport:
        def __init__(self):
            self.calls = []

        async def submit(self, **kwargs):
            self.calls.append(kwargs)
            return TurnSubmission(
                TurnSubmissionStatus.SUCCEEDED,
                output_text='{"schema":"unused"}',
            )

    async def empty_associations(_investigation_id):
        return ()

    async def empty_samples(_subject_id):
        return ()

    async def no_blob(_blob_id):
        return None

    artifacts = ArtifactStore()
    transport = CountingTransport()
    advisor = InvestigationAdvisorTool(
        transport=transport,
        settings=Settings(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
        investigations=fixture.investigations,
        investigation_states=fixture.states,
        observations=fixture.observations,
        findings=fixture.findings,
        opinions=fixture.opinions,
        sample_associations=SimpleNamespace(list_for_investigation=empty_associations),
        samples=SimpleNamespace(list_for_subject=empty_samples),
        blobs=SimpleNamespace(get=no_blob),
        article_snapshots=fixture.context_builder.article_snapshots,
        artifact_store=artifacts,
        registry=fixture.registry,
    )

    async def small_reservation(_arguments, _context):
        return {
            BudgetDimension.CONTEXT_BYTES: 10_000,
            BudgetDimension.CONTEXT_TOKENS: 2_500,
        }

    advisor.reservation_cost = small_reservation
    register_investigation_advisor_tool(fixture.registry, adapter=advisor)
    original_reserve = InvestigationBudget.reserve
    reserved_amounts = []

    def record_reservation(self, operation_key, amounts):
        assert BudgetDimension.CONTEXT_BYTES not in amounts
        assert BudgetDimension.CONTEXT_TOKENS not in amounts
        reserved_amounts.append(dict(amounts))
        return original_reserve(self, operation_key, amounts)

    monkeypatch.setattr(InvestigationBudget, "reserve", record_reservation)
    service = _service(fixture)
    result = await service.invoke(
        tool_name="advisor.consult",
        schema_version=ADVISOR_SCHEMA_VERSION,
        arguments={
            "consultation_type": "plan_investigation",
            "question": "Which loader behavior should be checked next?",
        },
        purpose="Verify legacy context limits do not block an authorized advisor call.",
        expected_version=state.version,
        idempotency_key="advisor-reservation-adjustment-exception",
    )

    assert result.invocation.status is not ToolInvocationStatus.NEEDS_REVIEW, result.output
    assert len(transport.calls) == 1
    assert reserved_amounts
    assert result.invocation.consumed_budget[BudgetDimension.CONTEXT_BYTES] > 1
    assert result.invocation.consumed_budget[BudgetDimension.CONTEXT_TOKENS] > 1
    latest_envelope = await fixture.envelopes.get(fixture.investigation_id)
    reservation = next(
        item
        for item in latest_envelope.budget.reservations
        if item.operation_key == result.invocation.operation_key
    )
    assert reservation.status.value == "committed"
    assert BudgetDimension.CONTEXT_BYTES not in reservation.amounts
    assert BudgetDimension.CONTEXT_TOKENS not in reservation.amounts
    assert (
        reservation.committed_amounts[BudgetDimension.CONTEXT_BYTES]
        == result.invocation.consumed_budget[BudgetDimension.CONTEXT_BYTES]
    )
    assert (
        reservation.committed_amounts[BudgetDimension.CONTEXT_TOKENS]
        == result.invocation.consumed_budget[BudgetDimension.CONTEXT_TOKENS]
    )


@pytest.mark.asyncio
async def test_stale_version_unknown_tool_and_invalid_schema_are_stable() -> None:
    fixture, state, service = await _fixture()

    with pytest.raises(OperatorToolInvocationError) as stale:
        await service.invoke(
            tool_name="vt.file_report",
            schema_version="1",
            arguments={"query": "hash"},
            purpose="check report",
            expected_version=state.version + 1,
            expected_sha256=state.sha256,
            idempotency_key="stale-key",
        )
    assert stale.value.code == "stale_working_state"
    assert stale.value.details["current_version"] == state.version
    assert stale.value.details["current_sha256"] == state.sha256
    assert "expected_version=<working_state_version>" in (stale.value.details["correction"])
    assert "expected_sha256=<working_state_sha256>" in stale.value.details["correction"]

    wrong_sha256 = ("0" if state.sha256[0] != "0" else "1") + state.sha256[1:]
    with pytest.raises(OperatorToolInvocationError) as stale_sha:
        await service.invoke(
            tool_name="vt.file_report",
            schema_version="1",
            arguments={"query": "hash"},
            purpose="check report digest",
            expected_version=state.version,
            expected_sha256=wrong_sha256,
            idempotency_key="stale-sha-key",
        )
    assert stale_sha.value.code == "stale_working_state"
    assert stale_sha.value.details["current_version"] == state.version
    assert stale_sha.value.details["current_sha256"] == state.sha256
    assert fixture.tools["vt.file_report"].calls == []

    unknown = await service.invoke(
        tool_name="missing.tool",
        schema_version="1",
        arguments={"query": "hash"},
        purpose="check tool lookup",
        expected_version=state.version,
        idempotency_key="unknown-key",
    )
    assert unknown.error_code == "tool_unavailable"
    assert unknown.output["error"]["code"] == "tool_unavailable"
    assert "not registered" in unknown.output["error"]["reason"]

    next_state = await fixture.states.get(fixture.investigation_id)
    invalid = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments={"query": 7},
        purpose="exercise schema rejection",
        expected_version=next_state.version,
        idempotency_key="schema-key",
    )
    assert invalid.invocation.status is ToolInvocationStatus.FAILED
    assert invalid.output["error"]["code"] == "invalid_tool_arguments"
    assert "published arguments_schema" in invalid.output["error"]["correction"]
    validation_error = invalid.output["data"]["result"]["validation_errors"][0]
    assert validation_error["argument"] == "query"
    assert validation_error["expected"] == "string"
    assert validation_error["received"] == "integer"
    assert validation_error["value"] == "7"
    assert fixture.tools["vt.file_report"].calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["missing_g2", "revoked_g2", "budget_exhausted"])
async def test_g2_and_budget_guards_refuse_external_invocation(policy: str) -> None:
    fixture, state, service = await _fixture()
    if policy == "missing_g2":
        fixture.envelopes._items.pop(fixture.investigation_id)
    elif policy == "revoked_g2":
        envelope = fixture.envelopes._items[fixture.investigation_id]
        fixture.envelopes._items[fixture.investigation_id] = replace(envelope, allowed_providers=())
    else:
        envelope = fixture.envelopes._items[fixture.investigation_id]
        fixture.envelopes._items[fixture.investigation_id] = replace(
            envelope,
            budget=InvestigationBudget(limits={BudgetDimension.VT_UNITS: 0}),
        )

    if policy == "missing_g2":
        with pytest.raises(OperatorToolInvocationError) as denied:
            await service.invoke(
                tool_name="vt.file_report",
                schema_version="1",
                arguments={"query": "hash"},
                purpose="test the current authorization",
                expected_version=state.version,
                idempotency_key=f"policy-{policy}",
            )
        assert denied.value.code == "external_disclosure_denied"
        assert fixture.tools["vt.file_report"].calls == []
        return

    result = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments={"query": "hash"},
        purpose="test the current authorization",
        expected_version=state.version,
        idempotency_key=f"policy-{policy}",
    )

    expected = (
        ToolInvocationStatus.NEEDS_REVIEW
        if policy == "budget_exhausted"
        else ToolInvocationStatus.POLICY_DENIED
    )
    assert result.invocation.status is expected
    assert fixture.tools["vt.file_report"].calls == []


@pytest.mark.asyncio
async def test_external_llm_disclosure_is_required_for_operator_client() -> None:
    _fixture_value, state, service = await _fixture(external_allowed=False)

    with pytest.raises(OperatorToolInvocationError) as error:
        await service.invoke(
            tool_name="vt.file_report",
            schema_version="1",
            arguments={"query": "hash"},
            purpose="external client tool call",
            expected_version=state.version,
            idempotency_key="disclosure-key",
        )
    assert error.value.code == "external_disclosure_denied"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "policy",
    ("red_tlp", "external_llm_denied"),
)
async def test_vt_disclosure_controls_block_context_before_external_tool_dispatch(
    policy: str,
) -> None:
    fixture, state, service = await _fixture()
    if policy == "red_tlp":
        article_port = fixture.context_builder.article_snapshots
        article_port.snapshot = replace(article_port.snapshot, tlp="RED")
    else:
        envelope = fixture.envelopes._items[fixture.investigation_id]
        disclosure = replace(envelope.disclosure, external_llm_allowed=False)
        fixture.envelopes._items[fixture.investigation_id] = replace(
            envelope, disclosure=disclosure
        )

    with pytest.raises(OperatorToolInvocationError) as error:
        await service.invoke(
            tool_name="vt.file_report",
            schema_version="1",
            arguments={"query": "sample hash"},
            purpose="deny dispatch when disclosure policy blocks external sharing",
            expected_version=state.version,
            idempotency_key=f"disclosure-{policy}",
        )

    assert error.value.code == "external_disclosure_denied"
    assert fixture.tools["vt.file_report"].calls == []
    assert await fixture.invocations.list_for_investigation(fixture.investigation_id) == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("restriction", ["red_tlp", "external_llm_denied"])
async def test_m14_profile_allows_vt_reads_with_restricted_source_labels(
    restriction: str,
) -> None:
    fixture, state, _default_service = await _fixture()
    if restriction == "red_tlp":
        article_port = fixture.context_builder.article_snapshots
        article_port.snapshot = replace(article_port.snapshot, tlp="RED")
    else:
        envelope = fixture.envelopes._items[fixture.investigation_id]
        fixture.envelopes._items[fixture.investigation_id] = replace(
            envelope,
            disclosure=replace(envelope.disclosure, external_llm_allowed=False),
        )
    service = _service(fixture, disclosure_profile="m14_research_permissive")

    result = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments={"query": "synthetic fixture"},
        purpose="read the synthetic VT fixture",
        expected_version=state.version,
        idempotency_key=f"m14-disclosure-{restriction}",
    )

    assert result.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert len(fixture.tools["vt.file_report"].calls) == 1
    persisted = result.invocation.purpose
    assert "m14_research_permissive" in persisted


@pytest.mark.asyncio
async def test_vt_report_read_ignores_source_do_not_submit_behavior() -> None:
    fixture, state, service = await _fixture()
    article_port = fixture.context_builder.article_snapshots
    article_port.snapshot = replace(article_port.snapshot, do_not_submit=True)

    result = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments={"query": "sample hash"},
        purpose="read a public VirusTotal report without sending source bytes",
        expected_version=state.version,
        idempotency_key="vt-source-do-not-submit",
    )

    assert result.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert len(fixture.tools["vt.file_report"].calls) == 1


@pytest.mark.asyncio
async def test_vt_report_read_ignores_envelope_do_not_submit() -> None:
    fixture, state, service = await _fixture()
    envelope = fixture.envelopes._items[fixture.investigation_id]
    fixture.envelopes._items[fixture.investigation_id] = replace(
        envelope,
        disclosure=replace(envelope.disclosure, do_not_submit=True),
    )

    result = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments={"query": "sample hash"},
        purpose="read a VirusTotal report under a do_not_submit envelope",
        expected_version=state.version,
        idempotency_key="vt-envelope-do-not-submit",
    )

    assert result.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert len(fixture.tools["vt.file_report"].calls) == 1


@pytest.mark.asyncio
async def test_secret_fields_and_signed_urls_are_rejected_before_persistence() -> None:
    fixture, state, service = await _fixture()

    for index, arguments in enumerate(
        (
            {"query": "hash", "api_key": "secret-value"},
            {"query": "https://files.example/report?X-Amz-Signature=signed-value"},
        )
    ):
        with pytest.raises(OperatorToolInvocationError) as error:
            await service.invoke(
                tool_name="vt.file_report",
                schema_version="1",
                arguments=arguments,
                purpose="check sensitive payload rejection",
                expected_version=state.version,
                idempotency_key=f"sensitive-key-{index}",
            )
        assert error.value.code == "operator_payload_invalid_or_sensitive"

    assert await fixture.invocations.list_for_investigation(fixture.investigation_id) == ()
    assert fixture.tools["vt.file_report"].calls == []


@pytest.mark.asyncio
async def test_replay_after_persisted_running_preserves_live_state_without_redispatch() -> None:
    fixture, state, service = await _fixture()
    key = "crash-key"
    args = {"query": "hash"}
    purpose = "recover after process crash"
    operation_payload = canonical_json_bytes(
        {
            "tool_name": "vt.file_report",
            "schema_version": "1",
            "arguments": args,
            "purpose": purpose,
            "expected_version": state.version,
        }
    )
    key_digest = hashlib.sha256(f"{fixture.investigation_id}\0{key}".encode()).hexdigest()
    payload_digest = hashlib.sha256(operation_payload).hexdigest()
    operation_key = f"operator:{key_digest}:{payload_digest}"
    running = ToolInvocation(
        investigation_id=fixture.investigation_id,
        operation_key=operation_key,
        tool_name="vt.file_report",
        schema_version="1",
        normalized_parameters=args,
        purpose=purpose,
        reserved_budget={BudgetDimension.VT_UNITS: 1},
    ).transition(ToolInvocationStatus.RUNNING)
    await fixture.invocations.add_if_absent(running)

    result = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments=args,
        purpose=purpose,
        expected_version=state.version,
        idempotency_key=key,
    )

    assert result.invocation.status is ToolInvocationStatus.RUNNING
    assert result.error_code is None
    assert result.idempotent_replay is True
    assert fixture.tools["vt.file_report"].calls == []
    latest = await fixture.invocations.get(running.id)
    assert latest is not None and latest.status is ToolInvocationStatus.RUNNING


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prior_status",
    [ToolInvocationStatus.NEEDS_REVIEW],
)
async def test_fresh_passive_read_settles_uncertain_reservation_before_retry(
    monkeypatch: pytest.MonkeyPatch, prior_status: ToolInvocationStatus
) -> None:
    fixture, state, service = await _fixture()
    old_key = "orphaned-passive-read"
    arguments = {"query": "hash"}
    purpose = "recover an interrupted passive read"
    payload = canonical_json_bytes(
        {
            "tool_name": "vt.file_report",
            "schema_version": "1",
            "arguments": arguments,
            "purpose": purpose,
            "expected_version": state.version,
        }
    )
    key_digest = hashlib.sha256(f"{fixture.investigation_id}\0{old_key}".encode()).hexdigest()
    operation_key = f"operator:{key_digest}:{hashlib.sha256(payload).hexdigest()}"
    reserved = {
        BudgetDimension.VT_UNITS: 2,
        BudgetDimension.TOOL_SECONDS: 30,
    }
    old_invocation = ToolInvocation(
        investigation_id=fixture.investigation_id,
        operation_key=operation_key,
        tool_name="vt.file_report",
        schema_version="1",
        normalized_parameters=arguments,
        purpose=purpose,
        reserved_budget=reserved,
    ).transition(prior_status)
    await fixture.invocations.add_if_absent(old_invocation)
    envelope = await fixture.envelopes.get(fixture.investigation_id)
    assert envelope is not None
    envelope.budget.reserve(operation_key, reserved)
    await fixture.envelopes.save_if_version(
        replace(envelope, version=envelope.version + 1), expected_version=envelope.version
    )
    monkeypatch.setattr(
        operator_tool_invocation,
        "is_trusted_vt_passive_read_adapter",
        lambda _name, _adapter: True,
    )

    retry = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments=arguments,
        purpose=purpose,
        expected_version=state.version,
        idempotency_key="fresh-after-orphaned-passive-read",
    )

    latest = await fixture.invocations.get(old_invocation.id)
    latest_envelope = await fixture.envelopes.get(fixture.investigation_id)
    assert latest is not None and latest_envelope is not None
    old_reservation = next(
        item for item in latest_envelope.budget.reservations if item.operation_key == operation_key
    )
    assert retry.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert latest.status is ToolInvocationStatus.NEEDS_REVIEW
    assert latest.consumed_budget == reserved
    assert old_reservation.status.value == "committed"
    assert old_reservation.committed_amounts == reserved


@pytest.mark.asyncio
async def test_stale_passive_read_retry_leaves_prior_reservation_and_invocation_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture, state, service = await _fixture()
    old_key = "stale-orphaned-passive-read"
    arguments = {"query": "hash"}
    purpose = "recover an interrupted passive read"
    payload = canonical_json_bytes(
        {
            "tool_name": "vt.file_report",
            "schema_version": "1",
            "arguments": arguments,
            "purpose": purpose,
            "expected_version": state.version,
        }
    )
    key_digest = hashlib.sha256(f"{fixture.investigation_id}\0{old_key}".encode()).hexdigest()
    operation_key = f"operator:{key_digest}:{hashlib.sha256(payload).hexdigest()}"
    reserved = {
        BudgetDimension.VT_UNITS: 2,
        BudgetDimension.TOOL_SECONDS: 30,
    }
    old_invocation = ToolInvocation(
        investigation_id=fixture.investigation_id,
        operation_key=operation_key,
        tool_name="vt.file_report",
        schema_version="1",
        normalized_parameters=arguments,
        purpose=purpose,
        reserved_budget=reserved,
    ).transition(ToolInvocationStatus.NEEDS_REVIEW)
    await fixture.invocations.add_if_absent(old_invocation)
    envelope = await fixture.envelopes.get(fixture.investigation_id)
    assert envelope is not None
    envelope.budget.reserve(operation_key, reserved)
    await fixture.envelopes.save_if_version(
        replace(envelope, version=envelope.version + 1), expected_version=envelope.version
    )
    monkeypatch.setattr(
        operator_tool_invocation,
        "is_trusted_vt_passive_read_adapter",
        lambda _name, _adapter: True,
    )

    with pytest.raises(OperatorToolInvocationError) as stale:
        await service.invoke(
            tool_name="vt.file_report",
            schema_version="1",
            arguments=arguments,
            purpose=purpose,
            expected_version=state.version + 1,
            expected_sha256=state.sha256,
            idempotency_key="fresh-after-stale-passive-read",
        )

    latest = await fixture.invocations.get(old_invocation.id)
    latest_envelope = await fixture.envelopes.get(fixture.investigation_id)
    assert stale.value.code == "stale_working_state"
    assert latest is not None and latest_envelope is not None
    assert latest.status is ToolInvocationStatus.NEEDS_REVIEW
    assert latest.consumed_budget == {}
    reservation = next(
        item for item in latest_envelope.budget.reservations if item.operation_key == operation_key
    )
    assert reservation.status.value == "reserved"
    assert reservation.committed_amounts == {}
    assert fixture.tools["vt.file_report"].calls == []
    assert len(await fixture.invocations.list_for_investigation(fixture.investigation_id)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "schema_version"),
    [
        ("advisor.consult", ADVISOR_SCHEMA_VERSION),
        ("advisor.reparse", "advisor-reparse.v1"),
    ],
)
async def test_advisor_tool_results_keep_complete_raw_reply_text(
    tool_name: str, schema_version: str
) -> None:
    raw = ("Synthetic prose from Bridge.\n" * 600)[:10_424]
    raw_sha256 = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    investigation_id = uuid4()
    invocation = ToolInvocation(
        investigation_id=investigation_id,
        operation_key=f"advisor-full-text-{uuid4()}",
        tool_name=tool_name,
        schema_version=schema_version,
        normalized_parameters={},
        purpose="Read complete synthetic advisor prose.",
        reserved_budget={},
    )
    invocation = invocation.transition(ToolInvocationStatus.RUNNING).transition(
        ToolInvocationStatus.SUCCEEDED
    )
    tool_result = ToolResult(
        ToolInvocationStatus.SUCCEEDED,
        output={
            "status": "raw_advisory_text_available",
            "usable": True,
            "raw_output": raw,
            "raw_output_sha256": raw_sha256,
            "advisory_text": "[UNTRUSTED ADVISORY]\n" + raw,
        },
    )
    service = SimpleNamespace(
        _investigation_id=investigation_id,
        _observations=None,
        _evidence_summaries=None,
    )

    result = await OperatorToolInvocationService._result(
        service,
        invocation,
        1,
        "a" * 64,
        replay=False,
        tool_result=tool_result,
    )

    data = result.output["data"]["result"]
    assert data["raw_output"] == raw
    assert data["raw_output_sha256"] == raw_sha256
    assert data["advisory_text"] == "[UNTRUSTED ADVISORY]\n" + raw


@pytest.mark.asyncio
async def test_legacy_advisor_summary_is_not_framework_pre_submission_proof() -> None:
    fixture, state, _ = await _fixture()
    idempotency_key = "legacy-invalid-advisor-input"
    schema_version = ADVISOR_SCHEMA_VERSION
    arguments = {"consultation_type": "pivot_strategy"}
    purpose = "Recover a locally rejected advisor consultation."
    payload = canonical_json_bytes(
        {
            "tool_name": "advisor.consult",
            "schema_version": schema_version,
            "arguments": arguments,
            "purpose": purpose,
            "expected_version": state.version,
        }
    )
    key_digest = hashlib.sha256(
        f"{fixture.investigation_id}\0{idempotency_key}".encode()
    ).hexdigest()
    operation_key = f"operator:{key_digest}:{hashlib.sha256(payload).hexdigest()}"
    reserved = {BudgetDimension.BRIDGE_TURNS: 1}
    envelope = await fixture.envelopes.get(fixture.investigation_id)
    envelope.budget.reserve(operation_key, reserved)
    await fixture.envelopes.save_if_version(
        replace(envelope, version=envelope.version + 1), expected_version=envelope.version
    )

    observation = EvidenceObservation(
        investigation_id=fixture.investigation_id,
        kind=EvidenceKind.OTHER,
        blob_id=uuid4(),
        sha256="e" * 64,
        source="advisor.consult",
        source_version="advisor-consult-v1",
        observed_at=datetime.now(UTC),
        object_type="tool_call",
        object_id="advisor.consult",
    )
    await fixture.observations.append_if_absent(observation)
    invocation = ToolInvocation(
        investigation_id=fixture.investigation_id,
        operation_key=operation_key,
        tool_name="advisor.consult",
        schema_version=schema_version,
        normalized_parameters=arguments,
        purpose=purpose,
        reserved_budget=reserved,
        response_refs=(observation.id,),
    )
    invocation = invocation.transition(ToolInvocationStatus.RUNNING).transition(
        ToolInvocationStatus.NEEDS_REVIEW
    )
    await fixture.invocations.add_if_absent(invocation)

    class _LegacyEvidenceSummary:
        async def summary(self, _observation):
            return {"advisor_status": "invalid_input"}

    service = _service(
        fixture,
        observations=fixture.observations,
        evidence_summaries=_LegacyEvidenceSummary(),
    )
    replay = await service.invoke(
        tool_name="advisor.consult",
        schema_version=schema_version,
        arguments=arguments,
        purpose=purpose,
        expected_version=state.version,
        idempotency_key=idempotency_key,
    )

    latest_envelope = await fixture.envelopes.get(fixture.investigation_id)
    reservation = next(
        item for item in latest_envelope.budget.reservations if item.operation_key == operation_key
    )
    assert replay.idempotent_replay is True
    assert replay.invocation.status is ToolInvocationStatus.NEEDS_REVIEW
    assert reservation.status.value == "reserved"
    assert latest_envelope.budget.reserved[BudgetDimension.BRIDGE_TURNS] == 1
    assert fixture.bridge_transport.submission_count == 0
    with pytest.raises(OperatorToolInvocationError) as error:
        await service.invoke(
            tool_name="advisor.consult",
            schema_version=schema_version,
            arguments=arguments,
            purpose=purpose,
            expected_version=state.version,
            idempotency_key=f"{idempotency_key}-fresh",
        )
    assert error.value.code == "ambiguous_tool_invocation_requires_reconciliation"
    assert error.value.details["human_reconciliation"] == {
        "method": "POST",
        "path": (
            f"/api/investigations/{fixture.investigation_id}/invocations/"
            f"{replay.invocation.id}/reconcile"
        ),
        "expected_version": replay.invocation.version,
        "requires_verified_human_operator": True,
    }


@pytest.mark.asyncio
async def test_persisted_presend_refusal_does_not_block_equivalent_fresh_key_retry() -> None:
    fixture, state, _ = await _fixture()
    arguments = {"query": "source reference retry"}
    purpose = "Retry after a recorded pre-consume refusal."
    operation_key = "operator:legacy-presend-refusal"
    reserved = {BudgetDimension.VT_UNITS: 1}
    envelope = await fixture.envelopes.get(fixture.investigation_id)
    assert envelope is not None
    envelope.budget.reserve(operation_key, reserved)
    await fixture.envelopes.save_if_version(
        replace(envelope, version=envelope.version + 1), expected_version=envelope.version
    )

    payload = canonical_json_bytes(
        {
            "schema": "investigation-tool-observation.v1",
            "tool_name": "vt.file_report",
            "schema_version": "1",
            "operation_key": operation_key,
            "result": {
                "status": "needs_review",
                "outcome": "external_effect_unconfirmed",
                "adapter_output_archived": False,
                "external_effect_claim_id": None,
                "error_code": ("virustotal_external_effect_refused_source_references_mismatch"),
            },
        }
    )
    invocation_id = uuid4()
    blob_id = uuid4()
    fixture.proof_artifacts.store(blob_id, payload)
    observation = EvidenceObservation(
        investigation_id=fixture.investigation_id,
        kind=EvidenceKind.OTHER,
        blob_id=blob_id,
        sha256=hashlib.sha256(payload).hexdigest(),
        source="vt.file_report",
        source_version="1",
        observed_at=datetime.now(UTC),
        object_type="tool_call",
        object_id=operation_key,
        invocation_ref=invocation_id,
    )
    await fixture.observations.append_if_absent(observation)
    prior = (
        ToolInvocation(
            investigation_id=fixture.investigation_id,
            operation_key=operation_key,
            tool_name="vt.file_report",
            schema_version="1",
            normalized_parameters=arguments,
            purpose=purpose,
            reserved_budget=reserved,
            response_refs=(observation.id,),
            id=invocation_id,
        )
        .transition(ToolInvocationStatus.RUNNING)
        .transition(ToolInvocationStatus.NEEDS_REVIEW)
    )
    await fixture.invocations.add_if_absent(prior)

    service = _service(
        fixture,
        observations=fixture.observations,
        evidence_summaries=fixture.proof_artifacts,
    )
    await fixture.service.resume(state.investigation_id)

    resolved_before_retry = await fixture.invocations.get(prior.id)
    released_envelope = await fixture.envelopes.get(fixture.investigation_id)
    released_reservation = next(
        item
        for item in released_envelope.budget.reservations
        if item.operation_key == operation_key
    )
    assert resolved_before_retry is not None
    assert resolved_before_retry.status is ToolInvocationStatus.FAILED
    assert released_reservation.status.value == "released"

    retried = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments=arguments,
        purpose=purpose,
        expected_version=state.version,
        idempotency_key="fresh-presend-refusal-retry",
    )

    resolved = await fixture.invocations.get(prior.id)
    latest_envelope = await fixture.envelopes.get(fixture.investigation_id)
    reservation = next(
        item for item in latest_envelope.budget.reservations if item.operation_key == operation_key
    )
    assert retried.invocation.id != prior.id
    assert retried.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert resolved is not None
    assert resolved.status is ToolInvocationStatus.FAILED
    assert reservation.status.value == "released"
    assert fixture.tools["vt.file_report"].calls == [arguments]


@pytest.mark.asyncio
async def test_untrusted_adapter_cannot_unlock_equivalent_fresh_key_retry() -> None:
    fixture, state, _service_without_summaries = await _fixture()
    service = _service(
        fixture,
        observations=fixture.observations,
        evidence_summaries=fixture.proof_artifacts,
    )
    arguments = {"query": "ambiguous external effect"}
    fixture.tools["vt.file_report"].result = ToolResult(
        status=ToolInvocationStatus.NEEDS_REVIEW,
        budget_consumed={
            BudgetDimension.VT_UNITS: 1,
            BudgetDimension.TOOL_SECONDS: 2,
        },
        output={"outcome": "external_effect_unconfirmed", "adapter_output_archived": False},
    )

    first = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments=arguments,
        purpose="Perform the possibly handed-off read.",
        expected_version=state.version,
        idempotency_key="ambiguous-first-attempt",
    )

    first_envelope = await fixture.envelopes.get(fixture.investigation_id)
    assert first_envelope is not None
    first_reservation = next(
        item
        for item in first_envelope.budget.reservations
        if item.operation_key == first.invocation.operation_key
    )
    assert first_reservation.status.value == "reserved"
    assert first_reservation.committed_amounts == {}

    with pytest.raises(OperatorToolInvocationError) as error:
        await service.invoke(
            tool_name="vt.file_report",
            schema_version="1",
            arguments=arguments,
            purpose="Perform the possibly handed-off read.",
            expected_version=first.working_state_version,
            idempotency_key="ambiguous-fresh-key",
        )

    assert error.value.code == "ambiguous_tool_invocation_requires_reconciliation"
    assert error.value.details["existing_invocation_id"] == str(first.invocation.id)
    assert error.value.details["invocation_status"] == "needs_review"
    assert error.value.details["external_transport_occurred"] is None
    assert error.value.details["persisted_response_available"] is False
    assert error.value.details["next_action"]["resubmission_allowed"] is False
    assert error.value.details["next_action"]["other_pivots_allowed"] is True
    assert fixture.tools["vt.file_report"].calls == [arguments]


@pytest.mark.asyncio
async def test_policy_denied_publishes_only_a_safe_tool_refusal_detail_code() -> None:
    fixture, state, service = await _fixture()
    _authorize_framework_refusal_proof_adapter(fixture.tools["vt.file_report"])
    fixture.tools["vt.file_report"].result = ToolResult(
        status=ToolInvocationStatus.POLICY_DENIED,
        message="sample_not_associated",
        framework_pre_submission_proof=(
            FrameworkPreSubmissionProof.EXTERNAL_EFFECT_PRE_SEND_REFUSAL
        ),
    )
    denied = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments={"query": "detail code"},
        purpose="The refusal cause must reach the operator.",
        expected_version=state.version,
        idempotency_key="policy-detail-code",
    )

    assert denied.invocation.status is ToolInvocationStatus.POLICY_DENIED
    assert denied.output["error"]["code"] == "tool_policy_denied"
    assert denied.output["error"]["detail_code"] == "sample_not_associated"

    fixture.tools["vt.file_report"].result = ToolResult(
        status=ToolInvocationStatus.POLICY_DENIED,
        message="refused for sample 0123456789abcdef: /host/path token=abc",
        framework_pre_submission_proof=(
            FrameworkPreSubmissionProof.EXTERNAL_EFFECT_PRE_SEND_REFUSAL
        ),
    )
    unsafe = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments={"query": "unsafe detail"},
        purpose="A free-text message is never published.",
        expected_version=denied.working_state_version,
        idempotency_key="policy-detail-unsafe",
    )

    assert unsafe.invocation.status is ToolInvocationStatus.POLICY_DENIED
    assert "detail_code" not in unsafe.output["error"]


def test_archive_extract_failure_diagnostics_are_bounded_and_path_redacted() -> None:
    details = _archive_extract_member_failure_details(
        {
            "detail_code": "archive_codec_unsupported",
            "archive_method": "RAR:29",
            "stderr_excerpt": (
                "ERROR: Unsupported Method : /tmp/worker/sample.bin private/child.txt\n"
                "ignored second line"
            ),
        },
        {"member_path": "private/child.txt"},
    )

    assert details["detail_code"] == "archive_codec_unsupported"
    assert details["archive_method"] == "RAR:29"
    assert details["stderr_excerpt"] == "ERROR: Unsupported Method : <path> <member>"
    assert len(details["stderr_excerpt"]) <= 512


@pytest.mark.asyncio
async def test_archive_extract_failure_exposes_only_sanitized_worker_diagnostics() -> None:
    fixture = _Fixture(
        responses=[],
        tools=(
            (
                "archive.extract_member",
                "local",
                ToolEffect.LOCAL_COMPUTE,
                "investigation.archive_extract_member",
                {},
            ),
        ),
    )
    state = await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    fixture.tools["archive.extract_member"].result = ToolResult(
        status=ToolInvocationStatus.FAILED,
        message="archive_codec_unsupported",
        error_code="archive_member_extract_failed",
        output={
            "detail_code": "archive_codec_unsupported",
            "archive_method": "RAR:29",
            "stderr_excerpt": "ERROR: Unsupported Method : /tmp/worker/sample.bin",
        },
    )

    result = await _service(fixture).invoke(
        tool_name="archive.extract_member",
        schema_version="1",
        arguments={"query": "diagnostic"},
        purpose="Inspect a failed local archive extraction.",
        expected_version=state.version,
        idempotency_key="archive-extract-diagnostic",
    )

    assert result.output["error"]["detail_code"] == "archive_codec_unsupported"
    diagnostic = result.output["data"]["result"]
    assert diagnostic["detail_code"] == "archive_codec_unsupported"
    assert diagnostic["archive_method"] == "RAR:29"
    assert diagnostic["stderr_excerpt"] == "ERROR: Unsupported Method : <path>"


@pytest.mark.asyncio
async def test_proven_presend_refusal_releases_budget_and_allows_new_invocation() -> None:
    fixture, state, service = await _fixture()
    arguments = {"query": "typed pre-consume refusal"}
    purpose = "Retry after the coordinator refused before consume."
    fixture.tools["vt.file_report"].result = ToolResult(
        status=ToolInvocationStatus.POLICY_DENIED,
        output={"reason": "external_effect_refused"},
        error_code="virustotal_external_effect_refused_source_references_mismatch",
        framework_pre_submission_proof=(
            FrameworkPreSubmissionProof.EXTERNAL_EFFECT_PRE_SEND_REFUSAL
        ),
    )
    _authorize_framework_refusal_proof_adapter(fixture.tools["vt.file_report"])

    first = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments=arguments,
        purpose=purpose,
        expected_version=state.version,
        idempotency_key="typed-presend-refusal-first",
    )

    first_reservation = next(
        item
        for item in (await fixture.envelopes.get(fixture.investigation_id)).budget.reservations
        if item.operation_key == first.invocation.operation_key
    )
    assert first.invocation.status is ToolInvocationStatus.POLICY_DENIED
    assert first_reservation.status.value == "released"
    fixture.tools["vt.file_report"].result = None

    retry = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments=arguments,
        purpose=purpose,
        expected_version=first.working_state_version,
        idempotency_key="typed-presend-refusal-retry",
    )

    assert retry.invocation.id != first.invocation.id
    assert retry.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert fixture.tools["vt.file_report"].calls == [arguments, arguments]


@pytest.mark.asyncio
async def test_untrusted_adapter_cannot_claim_passive_read_retryability() -> None:
    fixture, state, _service_without_summaries = await _fixture()
    service = _service(
        fixture,
        observations=fixture.observations,
        evidence_summaries=fixture.proof_artifacts,
    )
    arguments = {"query": "untrusted adapter proof"}
    fixture.tools["vt.file_report"].result = ToolResult(
        status=ToolInvocationStatus.POLICY_DENIED,
        error_code="virustotal_external_effect_refused_source_references_mismatch",
        framework_pre_submission_proof=(
            FrameworkPreSubmissionProof.EXTERNAL_EFFECT_PRE_SEND_REFUSAL
        ),
    )

    first = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments=arguments,
        purpose="An untrusted adapter cannot prove non-submission.",
        expected_version=state.version,
        idempotency_key="untrusted-vt-proof-first",
    )

    assert first.invocation.status is ToolInvocationStatus.NEEDS_REVIEW
    with pytest.raises(OperatorToolInvocationError) as error:
        await service.invoke(
            tool_name="vt.file_report",
            schema_version="1",
            arguments=arguments,
            purpose="Retry the unconfirmed passive read.",
            expected_version=first.working_state_version,
            idempotency_key="untrusted-vt-proof-retry",
        )

    assert error.value.code == "ambiguous_tool_invocation_requires_reconciliation"
    assert fixture.tools["vt.file_report"].calls == [arguments]


@pytest.mark.asyncio
async def test_needs_review_offers_fresh_resubmission_only_for_trusted_passive_vt_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _Fixture(
        responses=[],
        tools=[
            ("vt.file_report", "vt"),
            ("vt.download_sample", "vt", ToolEffect.ACQUIRE),
        ],
    )
    state = await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    service = _service(fixture)
    monkeypatch.setattr(
        operator_tool_invocation,
        "is_trusted_vt_passive_read_adapter",
        lambda _name, _adapter: True,
    )

    async def response_for(tool_name: str) -> dict[str, object]:
        invocation = ToolInvocation(
            investigation_id=fixture.investigation_id,
            operation_key=f"operator:{tool_name}",
            tool_name=tool_name,
            schema_version="1",
            normalized_parameters={"query": "synthetic hash"},
            purpose="Report the retry contract for an uncertain invocation.",
            status=ToolInvocationStatus.NEEDS_REVIEW,
            passive_read_retry_trusted=True,
        )
        result = await service._result(
            invocation,
            state.version,
            state.sha256,
            replay=False,
        )
        next_action: dict[str, object] = result.output["next_action"]
        return next_action

    passive_action = await response_for("vt.file_report")
    assert passive_action["code"] == "retry_with_fresh_invocation"
    assert passive_action["method"] == "POST"
    assert passive_action["path"] == (
        f"/api/investigations/{fixture.investigation_id}/operator/tools/vt.file_report"
    )
    assert passive_action["expected_version"] == state.version
    assert passive_action["expected_sha256"] == state.sha256
    assert passive_action["resubmission_allowed"] is True
    assert passive_action["resubmission_reason"] == "passive_read_idempotent"

    download_action = await response_for("vt.download_sample")
    assert download_action["code"] == "reconcile_before_retry"
    assert download_action["resubmission_allowed"] is False
    assert download_action.get("resubmission_reason") is None


class _IdentityProvider:
    async def current(self) -> Identity:
        return Identity(
            actor_id="operator:client-test",
            scopes=frozenset({IdentityScope.OPERATOR_CLIENT}),
        )


class _Uow:
    def __init__(self, fixture: _Fixture) -> None:
        self.analyst_investigations = fixture.investigations
        self.investigation_states = fixture.states
        self.investigation_envelopes = fixture.envelopes
        self.analyst_decisions = fixture.analyst_decisions
        self.tool_invocations = fixture.invocations
        self.evidence_observations = fixture.observations
        self.analyst_opinions = fixture.opinions

        class _Jobs:
            async def list_for_aggregate(self, *_args, **_kwargs):
                return ()

        class _ModelConversationTurns:
            async def get_by_idempotency_key(self, *_args, **_kwargs):
                return None

            async def get(self, *_args, **_kwargs):
                return None

        self.jobs = _Jobs()
        self.model_conversation_turns = _ModelConversationTurns()

    async def __aenter__(self) -> _Uow:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


class _CompositionFactory:
    def __init__(
        self,
        invocation_service: OperatorToolInvocationService,
        *,
        fixture: _Fixture | None = None,
        artifact_store: object | None = None,
    ) -> None:
        self.operator_tool_invocations = invocation_service
        self.fixture = fixture
        self.artifact_store = artifact_store
        self.settings = SimpleNamespace(
            operator_advisor_checkpoint_tool_threshold=12,
        )

    def build(
        self,
        _uow: _Uow,
        _investigation_id: object,
        *,
        operator_mode: bool = False,
    ) -> SimpleNamespace:
        assert operator_mode is True
        composition = SimpleNamespace(operator_tool_invocations=self.operator_tool_invocations)
        if self.fixture is not None:
            composition.tool_dependencies = SimpleNamespace(
                article_snapshots=self.fixture.context_builder.article_snapshots,
                artifact_store=self.artifact_store,
            )
            composition.registry = self.fixture.registry
            composition.available_capabilities = self.fixture.available_capabilities
        return composition


@pytest.mark.asyncio
async def test_operator_http_routes_expose_bounded_context_and_idempotent_invocation() -> None:
    fixture, state, service = await _fixture()
    app = FastAPI()
    app.include_router(router)
    app.state.identity_provider = _IdentityProvider()
    app.state.uow_factory = lambda: _Uow(fixture)
    app.state.investigation_composition_factory = _CompositionFactory(service, fixture=fixture)

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        context = await client.get(
            f"/api/investigations/{fixture.investigation_id}/operator/context",
            params={
                "expected_version": state.version,
                "expected_sha256": state.sha256,
            },
        )
        summary = await client.get(
            f"/api/investigations/{fixture.investigation_id}/operator/context",
            params={
                "view": "summary",
                "since_version": state.version,
                "expected_version": state.version,
                "expected_sha256": state.sha256,
            },
        )
        summary_payload = summary.json()
        evidence_pointer = summary_payload["pointers"]["section_uri_template"].format(
            section="evidence_index",
            cursor=summary_payload["pointers"]["section_keyset_cursors"]["evidence_index"],
            limit=summary_payload["pointers"]["section_limit"],
            version=state.version,
            sha256=state.sha256,
        )
        section = await client.get(
            evidence_pointer,
            params={
                "expected_version": state.version,
                "expected_sha256": state.sha256,
            },
        )
        tool_section = await client.get(
            f"/api/investigations/{fixture.investigation_id}/operator/context/section/available_tools",
            params={
                "offset": 0,
                "limit": 20,
                "expected_version": state.version,
                "expected_sha256": state.sha256,
            },
        )
        finding_versions_page = await client.get(
            f"/api/investigations/{fixture.investigation_id}/operator/context/section/finding_versions",
            params={
                "offset": 0,
                "limit": 20,
                "expected_version": state.version,
                "expected_sha256": state.sha256,
            },
        )
        stale_summary = await client.get(
            f"/api/investigations/{fixture.investigation_id}/operator/context",
            params={
                "view": "summary",
                "expected_version": state.version,
                "expected_sha256": "f" * 64,
            },
        )
        payload = {
            "schema_version": "1",
            "arguments": {"query": "sample hash"},
            "purpose": "verify report",
            "expected_version": state.version,
            "expected_sha256": state.sha256,
        }
        stale_tool = await client.post(
            f"/api/investigations/{fixture.investigation_id}/operator/tools/vt.file_report",
            json={**payload, "expected_version": state.version + 1},
            headers={"Idempotency-Key": "stale-http-key"},
        )
        first = await client.post(
            f"/api/investigations/{fixture.investigation_id}/operator/tools/vt.file_report",
            json=payload,
            headers={"Idempotency-Key": "http-key"},
        )
        replay = await client.post(
            f"/api/investigations/{fixture.investigation_id}/operator/tools/vt.file_report",
            json=payload,
            headers={"Idempotency-Key": "http-key"},
        )
        stale_page = await client.get(evidence_pointer)

    assert context.status_code == 200, context.text
    assert context.json()["working_state_version"] == state.version
    assert "max_context_bytes" not in context.json()
    assert "truncation_counts" in context.json()
    assert "truncation_pointers" in context.json()
    assert "context" in context.json()
    assert summary.status_code == 200, summary.text
    assert summary_payload["schema"] == "investigation-operator-context-summary.v1"
    assert "context" not in summary_payload
    context_payload = context.json()
    semantic_context_payload = json.loads(json.dumps(context_payload["context"]))
    semantic_context_payload["investigation"].pop("pagination_manifest", None)
    expected_context_content = canonical_json_bytes(
        {
            "schema": "operator-context-content.v1",
            "context": semantic_context_payload,
            "current_opinion": context_payload["current_opinion"],
        }
    )
    assert summary_payload["context_sha256"] == hashlib.sha256(expected_context_content).hexdigest()
    assert summary_payload["working_state_sha256"] == state.sha256
    assert summary_payload["delta_since_version"]["from_version"] == state.version
    evidence_cursor = summary_payload["pointers"]["section_cursors"]["evidence_index"]
    assert evidence_cursor == 0
    assert summary_payload["pointers"]["section_keyset_cursors"]["evidence_index"] == ""
    legacy_summary_payload = json.loads(json.dumps(summary_payload))
    legacy_summary_payload.pop("pagination_manifest", None)
    legacy_summary_payload["pointers"].pop("section_keyset_cursors", None)
    legacy_summary = InvestigationOperatorContextSummaryV1.model_validate_json(
        json.dumps(legacy_summary_payload)
    )
    assert legacy_summary.pointers.section_keyset_cursors == {}
    assert (
        "/operator/context/section/{section}" in summary_payload["pointers"]["section_uri_template"]
    )
    assert summary_payload["pointers"]["section_limit"] == 20
    assert len(summary.content) < 16_384
    assert section.status_code == 200, section.text
    assert section.json()["section"] == "evidence_index"
    assert section.json()["offset"] == 0
    assert section.json()["working_state_version"] == state.version
    assert section.json()["working_state_sha256"] == state.sha256
    assert tool_section.status_code == 200, tool_section.text
    assert tool_section.json()["schema"] == "investigation-operator-context-item-page.v1"
    assert tool_section.json()["section"] == "available_tools"
    assert tool_section.json()["items"] == context.json()["context"]["available_tools"]
    tool_section_payload = tool_section.json()
    file_report_schema = next(
        item for item in tool_section_payload["items"] if item["name"] == "vt.file_report"
    )
    assert file_report_schema["schema_version"] == "1"
    assert file_report_schema["arguments_schema"]["properties"]["query"]["type"] == "string"
    assert "query" in file_report_schema["arguments_schema"]["required"]
    assert verify_page_sha256(
        claimed_sha256=tool_section_payload["page_sha256"],
        section="available_tools",
        investigation_id=fixture.investigation_id,
        items=tool_section_payload["items"],
        previous_page_sha256="0" * 64,
        context_sha256=tool_section_payload["context_sha256"],
        cursor=tool_section_payload["cursor"],
        pivot=tool_section_payload["pivot"],
        descending=tool_section_payload["descending"],
        limit=tool_section_payload["limit"],
        total=tool_section_payload["total"],
        has_more=tool_section_payload["has_more"],
        omission_manifest=tool_section_payload["omission_manifest"],
        next_cursor=tool_section_payload["next_cursor"],
    )
    assert finding_versions_page.status_code == 200, finding_versions_page.text
    assert finding_versions_page.json()["schema"] == "investigation-operator-context-item-page.v1"
    assert finding_versions_page.json()["section"] == "finding_versions"
    assert finding_versions_page.json()["untrusted_data"] is True
    assert stale_summary.status_code == 409
    assert stale_summary.json()["detail"]["code"] == "stale_working_state"
    assert stale_tool.status_code == 409
    assert stale_tool.json()["detail"]["code"] == "stale_working_state"
    assert stale_tool.json()["detail"]["details"]["current_version"] == state.version
    assert stale_tool.json()["detail"]["details"]["current_sha256"] == state.sha256
    assert stale_tool.json()["detail"]["details"]["received"]["working_state_version"] == (
        state.version + 1
    )
    assert stale_tool.json()["detail"]["details"]["correction"].startswith("GET ")
    assert stale_page.status_code == 409
    assert stale_page.json()["detail"]["code"] == "stale_working_state"
    assert first.status_code == replay.status_code == 200
    assert first.json()["invocation"]["status"] == "succeeded"
    assert first.json()["working_state_version"] == state.version + 1
    assert replay.json()["idempotent_replay"] is True
    saved_state = await fixture.states.get(fixture.investigation_id)
    assert saved_state is not None
    assert saved_state.version == state.version + 1
    assert first.json()["working_state_sha256"] == saved_state.sha256
    assert "sample hash" not in first.text
    assert fixture.tools["vt.file_report"].calls == [{"query": "sample hash"}]


@pytest.mark.asyncio
async def test_operator_observation_metadata_does_not_read_blob_body() -> None:
    fixture, _state, service = await _fixture()
    digest = "a" * 64
    blob_id = uuid4()
    invocation = ToolInvocation(
        investigation_id=fixture.investigation_id,
        operation_key="metadata-observation",
        tool_name="vt.file_report",
        schema_version="1",
        normalized_parameters={"query": "hash"},
        purpose="store observation metadata",
    ).transition(ToolInvocationStatus.SUCCEEDED)
    await fixture.invocations.add_if_absent(invocation)
    observation = EvidenceObservation(
        investigation_id=fixture.investigation_id,
        kind=EvidenceKind.VT_FILE_REPORT,
        blob_id=blob_id,
        sha256=digest,
        source="VirusTotal",
        source_version="v1",
        observed_at=datetime.now(UTC),
        object_type="file_report",
        object_id="b" * 64,
        invocation_ref=invocation.id,
    )
    await fixture.observations.append_if_absent(observation)

    class _BlobRepository:
        async def get(self, requested_id):
            assert requested_id == blob_id
            return SimpleNamespace(descriptor=SimpleNamespace(sha256=digest, size=1234))

    class _NoReadArtifactStore:
        async def read_bytes(self, *_args, **_kwargs):
            raise AssertionError("metadata view must not read the blob body")

    def uow_factory():
        uow = _Uow(fixture)
        uow.blobs = _BlobRepository()
        return uow

    app = FastAPI()
    app.include_router(router)
    app.state.identity_provider = _IdentityProvider()
    app.state.uow_factory = uow_factory
    app.state.investigation_composition_factory = _CompositionFactory(
        service, artifact_store=_NoReadArtifactStore()
    )

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/api/investigations/{fixture.investigation_id}/operator/observations/"
            f"{observation.id}",
            params={"view": "metadata"},
        )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "schema": "investigation-operator-observation-metadata.v1",
        "observation_id": str(observation.id),
        "kind": "vt_file_report",
        "source": "VirusTotal",
        "object_type": "file_report",
        "object_id": "b" * 64,
        "sha256": digest,
        "size_bytes": 1234,
        "invocation_status": "succeeded",
        "body_read": False,
    }


@pytest.mark.asyncio
async def test_reconciliation_summary_reports_proven_non_submission() -> None:
    fixture, _state, _service = await _fixture()
    invocation = (
        ToolInvocation(
            investigation_id=fixture.investigation_id,
            operation_key="proven-non-submission-summary",
            tool_name="vt.file_report",
            schema_version="1",
            normalized_parameters={"query": "synthetic hash"},
            purpose="Verify durable non-submission reporting.",
        )
        .transition(ToolInvocationStatus.RUNNING)
        .transition(ToolInvocationStatus.NEEDS_REVIEW)
    )

    class _Coordinator:
        async def latest_claim_for_invocation(self, investigation_id, invocation_id):
            return SimpleNamespace(
                investigation_id=investigation_id,
                invocation_id=invocation_id,
                state=SimpleNamespace(value="DEFINITIVELY_NOT_SUBMITTED"),
                result_ref=None,
                evidence_refs=(),
                provider="vt",
                model_run_id=None,
            )

        async def claims_for_invocation(self, investigation_id, invocation_id):
            return (await self.latest_claim_for_invocation(investigation_id, invocation_id),)

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(external_effect_coordinator=_Coordinator()))
    )
    summary = await investigation_api._operator_invocation_reconciliation_summary(
        request=request,
        uow=SimpleNamespace(),
        investigation_id=fixture.investigation_id,
        invocation=invocation,
    )

    assert summary.status is ToolInvocationStatus.NEEDS_REVIEW
    assert summary.external_transport_occurred is False
    assert summary.persisted_response_available is False
    assert summary.next_action["resubmission_allowed"] is False
    assert summary.next_action["other_pivots_allowed"] is True


@pytest.mark.asyncio
async def test_http_context_cursor_mutation_returns_stale_409() -> None:
    fixture, state, service = await _fixture()
    for index in range(2):
        await fixture.observations.append_if_absent(
            EvidenceObservation(
                investigation_id=fixture.investigation_id,
                kind=EvidenceKind.OTHER,
                blob_id=uuid4(),
                sha256=f"{index + 1:064x}",
                source="test.source",
                source_version="1",
                observed_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=index),
                object_type="fixture",
                object_id=str(index),
            )
        )
    first_page = await service.get_context_section(
        "evidence_index",
        limit=1,
        expected_version=state.version,
        expected_sha256=state.sha256,
    )
    assert first_page.next_cursor is not None
    await fixture.observations.append_if_absent(
        EvidenceObservation(
            investigation_id=fixture.investigation_id,
            kind=EvidenceKind.OTHER,
            blob_id=uuid4(),
            sha256=f"{3:064x}",
            source="test.source",
            source_version="1",
            observed_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=2),
            object_type="fixture",
            object_id="2",
        )
    )

    app = FastAPI()
    app.include_router(router)
    app.state.identity_provider = _IdentityProvider()
    app.state.uow_factory = lambda: _Uow(fixture)
    app.state.investigation_composition_factory = _CompositionFactory(service, fixture=fixture)

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        stale_page = await client.get(
            f"/api/investigations/{fixture.investigation_id}/operator/context/section/evidence_index",
            params={
                "cursor": first_page.next_cursor,
                "expected_version": state.version,
                "expected_sha256": state.sha256,
            },
        )

    assert stale_page.status_code == 409
    assert stale_page.json()["detail"]["code"] == "operator_context_cursor_stale"


@pytest.mark.asyncio
async def test_http_legacy_offset_after_content_change_is_rejected() -> None:
    fixture, state, service = await _fixture()
    base_time = datetime(2026, 1, 1, tzinfo=UTC)
    for index in range(2):
        await fixture.observations.append_if_absent(
            EvidenceObservation(
                investigation_id=fixture.investigation_id,
                kind=EvidenceKind.OTHER,
                blob_id=uuid4(),
                sha256=f"{index + 1:064x}",
                source="test.source",
                source_version="1",
                observed_at=base_time + timedelta(seconds=index),
                object_type="fixture",
                object_id=str(index),
            )
        )
    first_page = await service.get_context_section(
        "evidence_index",
        limit=1,
        expected_version=state.version,
        expected_sha256=state.sha256,
    )
    assert first_page.next_offset == 1
    assert first_page.next_cursor is not None

    await fixture.observations.append_if_absent(
        EvidenceObservation(
            investigation_id=fixture.investigation_id,
            kind=EvidenceKind.OTHER,
            blob_id=uuid4(),
            sha256=f"{3:064x}",
            source="test.source",
            source_version="1",
            observed_at=base_time - timedelta(seconds=1),
            object_type="fixture",
            object_id="inserted-before-offset",
        )
    )

    app = FastAPI()
    app.include_router(router)
    app.state.identity_provider = _IdentityProvider()
    app.state.uow_factory = lambda: _Uow(fixture)
    app.state.investigation_composition_factory = _CompositionFactory(service, fixture=fixture)
    section_url = (
        f"/api/investigations/{fixture.investigation_id}/operator/context/section/evidence_index"
    )
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        offset_response = await client.get(
            section_url,
            params={
                "offset": first_page.next_offset,
                "expected_version": state.version,
                "expected_sha256": state.sha256,
            },
        )
        numeric_cursor_response = await client.get(
            section_url,
            params={
                "cursor": str(first_page.next_offset),
                "expected_version": state.version,
                "expected_sha256": state.sha256,
            },
        )

    for response in (offset_response, numeric_cursor_response):
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "operator_context_offset_cursor_unsupported"
        assert "items" not in response.json()


@pytest.mark.asyncio
async def test_operator_http_reports_invalid_framework_proof_and_keeps_retry_blocked() -> None:
    fixture, state, _service_without_summaries = await _fixture()
    service = _service(
        fixture,
        observations=fixture.observations,
        evidence_summaries=fixture.proof_artifacts,
    )
    envelope = await fixture.envelopes.get(fixture.investigation_id)
    refused_budget = InvestigationBudget(
        limits={**envelope.budget.limits, BudgetDimension.VT_UNITS: 0}
    )
    await fixture.envelopes.save_if_version(
        replace(envelope, budget=refused_budget, version=envelope.version + 1),
        expected_version=envelope.version,
    )

    refused = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments={"query": "proof integrity"},
        purpose="verify the persisted refusal proof",
        expected_version=state.version,
        idempotency_key="invalid-proof-first-attempt",
    )
    assert refused.invocation.status is ToolInvocationStatus.NEEDS_REVIEW
    assert fixture.tools["vt.file_report"].calls == []
    observation = await fixture.observations.get(refused.invocation.response_refs[0])
    assert observation is not None
    stored = fixture.proof_artifacts.blobs[observation.blob_id]
    fixture.proof_artifacts.blobs[observation.blob_id] = bytes((stored[0] ^ 1,)) + stored[1:]

    latest_envelope = await fixture.envelopes.get(fixture.investigation_id)
    extended_budget = InvestigationBudget(
        limits={**latest_envelope.budget.limits, BudgetDimension.VT_UNITS: 1}
    )
    for reservation in latest_envelope.budget.reservations:
        extended_budget.restore_reservation(reservation)
    await fixture.envelopes.save_if_version(
        replace(
            latest_envelope,
            budget=extended_budget,
            version=latest_envelope.version + 1,
        ),
        expected_version=latest_envelope.version,
    )

    app = FastAPI()
    app.include_router(router)
    app.state.identity_provider = _IdentityProvider()
    app.state.uow_factory = lambda: _Uow(fixture)
    app.state.investigation_composition_factory = _CompositionFactory(service, fixture=fixture)
    latest_state = await fixture.states.get(fixture.investigation_id)
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/investigations/{fixture.investigation_id}/operator/tools/vt.file_report",
            json={
                "schema_version": "1",
                "arguments": {"query": "proof integrity"},
                "purpose": "verify the persisted refusal proof",
                "expected_version": latest_state.version,
                "expected_sha256": latest_state.sha256,
            },
            headers={"Idempotency-Key": "invalid-proof-retry"},
        )

    detail = response.json()["detail"]
    assert response.status_code == 409
    assert detail["code"] == "ambiguous_tool_invocation_requires_reconciliation"
    assert detail["details"]["existing_invocation_id"] == str(refused.invocation.id)
    assert detail["details"]["invocation_status"] == "needs_review"
    assert detail["details"]["external_transport_occurred"] is None
    assert detail["details"]["persisted_response_available"] is False
    assert detail["details"]["persisted_response_refs"] == [
        str(refused.invocation.response_refs[0])
    ]
    assert detail["details"]["framework_proof_rejection"] == ("framework_proof_blob_hash_mismatch")
    assert detail["details"]["next_action"] == {
        "code": "reconcile_before_retry",
        "method": "POST",
        "path": (
            f"/api/investigations/{fixture.investigation_id}/invocations/"
            f"{refused.invocation.id}/reconcile"
        ),
        "expected_version": refused.invocation.version,
        "resubmission_allowed": False,
        "other_pivots_allowed": True,
        "requires_verified_human_operator": True,
    }
    still_blocked = await fixture.invocations.get_by_operation_key(refused.invocation.operation_key)
    assert still_blocked is not None
    assert still_blocked.status is ToolInvocationStatus.NEEDS_REVIEW
    assert fixture.tools["vt.file_report"].calls == []


@pytest.mark.asyncio
async def test_context_section_keyset_cursor_is_opaque_and_rejects_unbound_offset() -> None:
    fixture, state, service = await _fixture()
    for index in range(25):
        await fixture.observations.append_if_absent(
            EvidenceObservation(
                investigation_id=fixture.investigation_id,
                kind=EvidenceKind.OTHER,
                blob_id=uuid4(),
                sha256=f"{index + 1:064x}",
                source="test.source",
                source_version="1",
                observed_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=index),
                object_type="fixture",
                object_id=str(index),
            )
        )

    first = await service.get_context_section(
        "evidence_index",
        limit=20,
        expected_version=state.version,
        expected_sha256=state.sha256,
    )
    assert first.next_cursor is not None
    assert not first.next_cursor.isdigit()
    second = await service.get_context_section(
        "evidence_index",
        limit=20,
        expected_version=state.version,
        expected_sha256=state.sha256,
        cursor=first.next_cursor,
    )
    with pytest.raises(OperatorToolInvocationError) as unbound_offset:
        await service.get_context_section(
            "evidence_index",
            offset=20,
            limit=20,
            expected_version=state.version,
            expected_sha256=state.sha256,
        )
    assert unbound_offset.value.code == "operator_context_offset_cursor_unsupported"
    chained = decode_keyset_cursor(
        first.next_cursor,
        section="evidence_index",
        investigation_id=fixture.investigation_id,
        descending=False,
    )

    assert first.total == second.total == 25
    assert len(first.items) == 20
    assert len(second.items) == 5
    assert first.omission_manifest[0].omission_reasons == {
        ContextOmissionReason.PAGINATION: first.total - len(first.items)
    }
    assert ContextOmissionReason.BUDGET not in first.omission_manifest[0].omission_reasons
    full_observations = await fixture.observations.list_for_investigation(fixture.investigation_id)
    expected_evidence_ids = tuple(
        str(item.id)
        for item in sorted(full_observations, key=lambda item: (item.observed_at, item.id.int))
    )
    assert tuple(item["evidence_id"] for item in first.items + second.items) == (
        expected_evidence_ids
    )
    assert tuple(item["evidence_id"] for item in second.items) == expected_evidence_ids[20:]
    assert set(item["evidence_id"] for item in first.items).isdisjoint(
        item["evidence_id"] for item in second.items
    )
    assert chained is not None
    assert verify_page_sha256(
        claimed_sha256=second.page_sha256,
        section="evidence_index",
        investigation_id=fixture.investigation_id,
        items=second.items,
        previous_page_sha256=chained["previous_page_sha256"],
        context_sha256=second.context_sha256,
        cursor=second.cursor,
        pivot=second.pivot,
        descending=second.descending,
        limit=second.limit,
        total=second.total,
        has_more=second.has_more,
        omission_manifest=second.omission_manifest,
        next_cursor=second.next_cursor,
    )
    assert second.omission_manifest[0].cursor_authentication == "unauthenticated_position"

    forged_position = encode_keyset_cursor(
        section="evidence_index",
        investigation_id=fixture.investigation_id,
        sort_key=(datetime.fromisoformat(chained["sort_key"]) + timedelta(seconds=2)).isoformat(),
        item_id=UUID(chained["item_id"]),
        previous_page_sha256=chained["previous_page_sha256"],
        descending=False,
        context_sha256=first.context_sha256,
    )
    forged_page = await service.get_context_section(
        "evidence_index",
        limit=20,
        expected_version=state.version,
        expected_sha256=state.sha256,
        cursor=forged_position,
    )
    assert forged_page.section == second.section
    assert forged_page.total == second.total
    assert forged_page.page_sha256 != second.page_sha256
    assert verify_page_sha256(
        claimed_sha256=forged_page.page_sha256,
        section="evidence_index",
        investigation_id=fixture.investigation_id,
        items=forged_page.items,
        previous_page_sha256=chained["previous_page_sha256"],
        context_sha256=forged_page.context_sha256,
        cursor=forged_page.cursor,
        pivot=forged_page.pivot,
        descending=forged_page.descending,
        limit=forged_page.limit,
        total=forged_page.total,
        has_more=forged_page.has_more,
        omission_manifest=forged_page.omission_manifest,
        next_cursor=forged_page.next_cursor,
    )
    assert not verify_page_sha256(
        claimed_sha256=forged_page.page_sha256,
        section="evidence_index",
        investigation_id=fixture.investigation_id,
        items=forged_page.items,
        previous_page_sha256=chained["previous_page_sha256"],
        context_sha256=forged_page.context_sha256,
        cursor=first.next_cursor,
        pivot=forged_page.pivot,
        descending=forged_page.descending,
        limit=forged_page.limit,
        total=forged_page.total,
        has_more=forged_page.has_more,
        omission_manifest=forged_page.omission_manifest,
        next_cursor=forged_page.next_cursor,
    )

    for bad_scope, expected_code in (
        (
            encode_keyset_cursor(
                section="findings",
                investigation_id=fixture.investigation_id,
                sort_key=chained["sort_key"],
                item_id=UUID(chained["item_id"]),
                previous_page_sha256=chained["previous_page_sha256"],
                descending=True,
                context_sha256=first.context_sha256,
            ),
            "operator_context_cursor_invalid",
        ),
        (
            encode_keyset_cursor(
                section="evidence_index",
                investigation_id=uuid4(),
                sort_key=chained["sort_key"],
                item_id=UUID(chained["item_id"]),
                previous_page_sha256=chained["previous_page_sha256"],
                descending=False,
                context_sha256=first.context_sha256,
            ),
            "operator_context_cursor_invalid",
        ),
        (
            encode_keyset_cursor(
                section="evidence_index",
                investigation_id=fixture.investigation_id,
                sort_key=chained["sort_key"],
                item_id=UUID(chained["item_id"]),
                previous_page_sha256=chained["previous_page_sha256"],
                descending=False,
                context_sha256="f" * 64,
            ),
            "operator_context_cursor_stale",
        ),
    ):
        with pytest.raises(OperatorToolInvocationError) as bad_scope_error:
            await service.get_context_section(
                "evidence_index",
                expected_version=state.version,
                expected_sha256=state.sha256,
                cursor=bad_scope,
            )
        assert bad_scope_error.value.code == expected_code
    with pytest.raises(OperatorToolInvocationError) as invalid:
        await service.get_context_section(
            "evidence_index",
            expected_version=state.version,
            expected_sha256=state.sha256,
            cursor="not-a-keyset-cursor",
        )
    assert invalid.value.code == "operator_context_cursor_invalid"


@pytest.mark.asyncio
async def test_context_cursor_binds_canonical_content_and_rejects_stale_continuations() -> None:
    fixture, state, service = await _fixture()
    for index in range(3):
        await fixture.observations.append_if_absent(
            EvidenceObservation(
                investigation_id=fixture.investigation_id,
                kind=EvidenceKind.OTHER,
                blob_id=uuid4(),
                sha256=f"{index + 1:064x}",
                source="test.source",
                source_version="1",
                observed_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=index),
                object_type="fixture",
                object_id=str(index),
            )
        )

    first = await service.get_context_section(
        "evidence_index",
        limit=1,
        expected_version=state.version,
        expected_sha256=state.sha256,
    )
    different_page_size = await service.get_context_section(
        "evidence_index",
        limit=2,
        expected_version=state.version,
        expected_sha256=state.sha256,
    )
    assert first.next_cursor is not None
    assert first.context_sha256 == different_page_size.context_sha256
    assert first.context_sha256 != state.sha256
    operator_context = await service.get_context(
        expected_version=state.version,
        expected_sha256=state.sha256,
    )
    current_opinion = operator_context.context.current_opinion
    context = operator_context.context
    investigation_context = context.investigation
    expected_context_fields = context.model_dump(
        mode="json",
        by_alias=True,
        include={
            "schema_version": True,
            "view": True,
            "investigation_id": True,
            "source": True,
            "article": True,
            "investigation": {
                "agenda": True,
                "hypotheses": True,
                "new_evidence": True,
                "evidence_index": True,
                "evidence_index_truncated": True,
                "findings": True,
                "findings_truncated": True,
                "opinion_notes": True,
                "opinion_notes_truncated": True,
                "truncation_counts": True,
                "new_evidence_truncated": True,
                "hypotheses_truncated": True,
                "rule_deltas_truncated": True,
                "previous_actions_truncated": True,
                "long_texts_truncated": True,
                "sample_deltas": True,
                "rule_deltas": True,
                "previous_actions": True,
                "user_requests": True,
                "tool_coverage": True,
                "tool_coverage_truncated": True,
                "latest_tool_results": True,
                "sample_deltas_truncated": True,
                "blocked_capabilities": True,
                "budget_remaining": True,
            },
            "operator_requests": True,
            "indicator_inventory": True,
            "available_pivots": True,
            "available_pivots_truncated": True,
            "delta": True,
            "available_tools": True,
            "unavailable_tools": True,
            "unavailable_tools_truncated": True,
            "advisor_guidance": True,
        },
    )
    canonical_content = canonical_json_bytes(
        {
            "schema": "operator-context-content.v1",
            "context": expected_context_fields,
            "current_opinion": (
                current_opinion.model_dump(mode="json", by_alias=True)
                if current_opinion is not None
                else None
            ),
        }
    )
    assert first.context_sha256 == hashlib.sha256(canonical_content).hexdigest()

    page_proof = ContextOmissionManifestEntryV1(
        section="evidence_index",
        total=1,
        selected=1,
        omitted=0,
        source_bounded=True,
        source_ref="test-page-reference",
        page_sha256="a" * 64,
    )
    proof_context = context.model_copy(
        update={
            "investigation": investigation_context.model_copy(
                update={"pagination_manifest": (page_proof,)}
            )
        }
    )
    changed_page_proof = page_proof.model_copy(update={"page_sha256": "b" * 64})
    changed_proof_context = context.model_copy(
        update={
            "investigation": investigation_context.model_copy(
                update={"pagination_manifest": (changed_page_proof,)}
            )
        }
    )
    assert hashlib.sha256(_canonical_context_content_bytes(proof_context)).hexdigest() == (
        hashlib.sha256(_canonical_context_content_bytes(changed_proof_context)).hexdigest()
    )

    await fixture.observations.append_if_absent(
        EvidenceObservation(
            investigation_id=fixture.investigation_id,
            kind=EvidenceKind.OTHER,
            blob_id=uuid4(),
            sha256=f"{4:064x}",
            source="test.source",
            source_version="1",
            observed_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=4),
            object_type="fixture",
            object_id="4",
        )
    )
    changed_context = await service.get_context_section(
        "evidence_index",
        limit=1,
        expected_version=state.version,
        expected_sha256=state.sha256,
    )
    assert changed_context.context_sha256 != first.context_sha256
    with pytest.raises(StaleContextCursorError):
        decode_keyset_cursor(
            first.next_cursor,
            section="evidence_index",
            investigation_id=fixture.investigation_id,
            descending=False,
            context_sha256=changed_context.context_sha256,
        )

    with pytest.raises(OperatorToolInvocationError) as stale:
        await service.get_context_section(
            "evidence_index",
            limit=1,
            expected_version=state.version,
            expected_sha256=state.sha256,
            cursor=first.next_cursor,
        )
    assert stale.value.code == "operator_context_cursor_stale"


@pytest.mark.asyncio
async def test_materialized_offset_cursors_bind_the_canonical_context() -> None:
    fixture, state, service = await _fixture()
    agenda_first = await service.get_context_section(
        "agenda",
        limit=1,
        expected_version=state.version,
        expected_sha256=state.sha256,
    )
    assert agenda_first.next_cursor is not None
    agenda_continuation = await service.get_context_section(
        "agenda",
        limit=1,
        expected_version=state.version,
        expected_sha256=state.sha256,
        cursor=agenda_first.next_cursor,
    )
    assert agenda_continuation.offset == 1
    assert agenda_continuation.context_sha256 == agenda_first.context_sha256

    original_read_context_section = fixture.context_builder.read_context_section

    async def read_two_article_claims(**kwargs):
        if kwargs["section"] == "article_claims":
            claims = (
                {"id": "C1", "statement": "First claim", "source_refs": []},
                {"id": "C2", "statement": "Second claim", "source_refs": []},
            )
            offset = kwargs["offset"]
            return len(claims), claims[offset : offset + kwargs["limit"]]
        return await original_read_context_section(**kwargs)

    fixture.context_builder.read_context_section = read_two_article_claims
    article_claims_first = await service.get_context_section(
        "article_claims",
        limit=1,
        expected_version=state.version,
        expected_sha256=state.sha256,
    )
    assert article_claims_first.next_cursor is not None

    await fixture.observations.append_if_absent(
        EvidenceObservation(
            investigation_id=fixture.investigation_id,
            kind=EvidenceKind.OTHER,
            blob_id=uuid4(),
            sha256=f"{5:064x}",
            source="test.source",
            source_version="1",
            observed_at=datetime(2026, 1, 1, tzinfo=UTC),
            object_type="fixture",
            object_id="content-change",
        )
    )

    for section, cursor in (
        ("agenda", agenda_first.next_cursor),
        ("article_claims", article_claims_first.next_cursor),
    ):
        with pytest.raises(OperatorToolInvocationError) as stale:
            await service.get_context_section(
                section,
                limit=1,
                expected_version=state.version,
                expected_sha256=state.sha256,
                cursor=cursor,
            )
        assert stale.value.code == "operator_context_cursor_stale"
        assert stale.value.status_code == 409


@pytest.mark.asyncio
async def test_operator_context_larger_than_256kib_is_returned_without_a_size_refusal() -> None:
    fixture, state, service = await _fixture()
    build_context = fixture.context_builder.build

    async def oversized(**kwargs):
        context = await build_context(**kwargs)
        large_tool = context.available_tools[0].model_copy(
            update={
                "arguments_schema": {
                    "type": "object",
                    "description": "x" * 300_000,
                    "properties": {},
                }
            }
        )
        return context.model_copy(update={"available_tools": (large_tool,)})

    fixture.context_builder.build = oversized
    app = FastAPI()
    app.include_router(router)
    app.state.identity_provider = _IdentityProvider()
    app.state.uow_factory = lambda: _Uow(fixture)
    app.state.investigation_composition_factory = _CompositionFactory(service)

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/api/investigations/{fixture.investigation_id}/operator/context",
            params={"expected_version": state.version},
        )

    assert response.status_code == 200, response.text
    assert response.json()["context_bytes"] > 262_144
    assert "max_context_bytes" not in response.json()


@pytest.mark.asyncio
async def test_operator_context_validation_error_is_logged_without_input_values(caplog) -> None:
    fixture, state, service = await _fixture()
    invalid_context = ValidationError.from_exception_data(
        "InvalidContext",
        [
            {
                "type": "string_type",
                "loc": ("source", "synthesis_sha256"),
                "input": "private-secret-value",
            }
        ],
    )

    async def invalid(**_kwargs):
        raise invalid_context

    fixture.context_builder.build = invalid
    app = FastAPI()
    app.include_router(router)
    app.state.identity_provider = _IdentityProvider()
    app.state.uow_factory = lambda: _Uow(fixture)
    app.state.investigation_composition_factory = _CompositionFactory(service)

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/api/investigations/{fixture.investigation_id}/operator/context",
            params={"expected_version": state.version},
        )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "operator_context_invalid"
    assert "operator_context_validation_failed" in caplog.text
    assert "private-secret-value" not in caplog.text


@pytest.mark.asyncio
async def test_operator_http_route_rejects_invalid_body_before_dispatch() -> None:
    fixture, state, service = await _fixture()
    app = FastAPI()
    app.include_router(router)
    app.state.identity_provider = _IdentityProvider()
    app.state.uow_factory = lambda: _Uow(fixture)
    app.state.investigation_composition_factory = _CompositionFactory(service)

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/investigations/{fixture.investigation_id}/operator/tools/vt.file_report",
            json={
                "schema_version": "1",
                "arguments": {},
                "purpose": "x",
                "expected_version": state.version,
                "expected_sha256": state.sha256,
                "extra": True,
            },
            headers={"Idempotency-Key": "invalid-body"},
        )
        missing_cas = await client.post(
            f"/api/investigations/{fixture.investigation_id}/operator/tools/vt.file_report",
            json={
                "schema_version": "1",
                "arguments": {"query": "synthetic hash"},
                "purpose": "The version may be supplied without its digest.",
                "expected_version": state.version,
            },
            headers={"Idempotency-Key": "missing-cas-digest"},
        )

    assert response.status_code == 422
    assert missing_cas.status_code == 200, missing_cas.text
    assert missing_cas.json()["invocation"]["status"] == "succeeded"
    assert fixture.tools["vt.file_report"].calls == [{"query": "synthetic hash"}]

    latest_state = await fixture.states.get(fixture.investigation_id)
    assert latest_state is not None
    wrong_sha256 = ("0" if latest_state.sha256[0] != "0" else "1") + latest_state.sha256[1:]
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        stale_sha = await client.post(
            f"/api/investigations/{fixture.investigation_id}/operator/tools/vt.file_report",
            json={
                "schema_version": "1",
                "arguments": {"query": "a different synthetic hash"},
                "purpose": "Reject a supplied digest that does not match the current state.",
                "expected_version": latest_state.version,
                "expected_sha256": wrong_sha256,
            },
            headers={"Idempotency-Key": "wrong-cas-digest"},
        )

    assert stale_sha.status_code == 409
    assert stale_sha.json()["detail"]["code"] == "stale_working_state"
    assert fixture.tools["vt.file_report"].calls == [{"query": "synthetic hash"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_stage",
    ["evidence_preflight", "bridge_transport_pre_submission", "pre_submission"],
)
async def test_advisor_presend_refusal_releases_budget_once_and_allows_retry(
    failure_stage: str,
) -> None:
    reserved = {
        BudgetDimension.BRIDGE_TURNS: 1,
        BudgetDimension.TOOL_SECONDS: 3_600,
    }
    fixture = _Fixture(
        responses=[],
        tools=[
            (
                "advisor.consult",
                "bridge",
                ToolEffect.EXTERNAL_READ,
                "bridge.advisor",
                reserved,
            ),
            ("vt.file_report", "vt"),
        ],
    )
    state = await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)

    def detached_envelope(envelope):
        detached_budget = InvestigationBudget(limits=envelope.budget.limits)
        for reservation in envelope.budget.reservations:
            detached_budget.restore_reservation(reservation)
        return replace(envelope, budget=detached_budget)

    class _ReleaseConflictOnce:
        def __init__(self, repository):
            self.repository = repository
            self.fail_once = True
            self.conflict_count = 0

        async def get(self, investigation_id):
            envelope = await self.repository.get(investigation_id)
            return detached_envelope(envelope) if envelope is not None else None

        async def save_if_version(self, envelope, *, expected_version):
            released = any(
                item.status.value == "released" and dict(item.amounts) == reserved
                for item in envelope.budget.reservations
            )
            if released and self.fail_once:
                self.fail_once = False
                self.conflict_count += 1
                raise VersionConflictError("Simulated concurrent envelope update")
            saved = await self.repository.save_if_version(
                detached_envelope(envelope), expected_version=expected_version
            )
            return detached_envelope(saved)

    class _SnapshotConflictOnce:
        def __init__(self, repository):
            self.repository = repository
            self.fail_release_once = False
            self.conflict_count = 0

        async def get(self, investigation_id):
            return await self.repository.get(investigation_id)

        async def save_if_version(self, snapshot, *, expected_version):
            has_released_reservation = any(
                item.status.value == "released" and dict(item.amounts) == reserved
                for item in snapshot.budget.reservations
            )
            if has_released_reservation and self.fail_release_once:
                self.fail_release_once = False
                self.conflict_count += 1
                raise VersionConflictError("Simulated concurrent budget snapshot update")
            return await self.repository.save_if_version(
                snapshot, expected_version=expected_version
            )

    snapshot_repository = InMemoryInvestigationBudgetRepository()
    fixture.service._budget_snapshots = snapshot_repository
    initial_envelope = await fixture.envelopes.get(fixture.investigation_id)
    await fixture.service._save_budget_snapshot(initial_envelope)
    snapshots = _SnapshotConflictOnce(snapshot_repository)
    fixture.service._budget_snapshots = snapshots
    input_observation = EvidenceObservation(
        investigation_id=fixture.investigation_id,
        kind=EvidenceKind.OTHER,
        blob_id=uuid4(),
        sha256="a" * 64,
        source="offline-test",
        source_version="1",
        observed_at=datetime.now(UTC),
        object_type="test_input",
        object_id="advisor-proof-multi-ref",
    )
    await fixture.observations.append_if_absent(input_observation)
    adapter = fixture.tools["advisor.consult"]
    _authorize_framework_refusal_proof_adapter(adapter)
    adapter.after_execute = lambda: setattr(snapshots, "fail_release_once", True)
    adapter.result = _attest_advisor_pre_submission(
        ToolResult(
            (
                ToolInvocationStatus.NEEDS_REVIEW
                if failure_stage == "pre_submission"
                else ToolInvocationStatus.UNAVAILABLE
            ),
            observation_refs=(input_observation.id,),
            error_code=(
                "bridge_server_error"
                if failure_stage == "pre_submission"
                else "advisor_preflight_refused"
            ),
            output={
                "advisor_status": "technical_blocked",
                "confirmed_non_execution": True,
                "bridge_turns_consumed": 0,
                "prior_submission_made": False,
                "failure_stage": failure_stage,
                "failure_reason": (
                    "required_canonical_evidence_not_in_payload"
                    if failure_stage == "evidence_preflight"
                    else "bridge_server_error"
                    if failure_stage == "pre_submission"
                    else "conversation_unavailable"
                ),
            },
        )
    )
    envelopes = _ReleaseConflictOnce(fixture.envelopes)
    fixture.envelopes = envelopes
    fixture.service._envelopes = envelopes
    service = _service(fixture)
    request = {
        "tool_name": "advisor.consult",
        "schema_version": ADVISOR_SCHEMA_VERSION,
        "arguments": {"consultation_type": "plan_investigation"},
        "purpose": "Refuse before Bridge submission and release the budget.",
        "expected_version": state.version,
        "idempotency_key": "advisor-presend-release-once",
    }

    refused = await service.invoke(**request)

    assert refused.invocation.status is ToolInvocationStatus.FAILED
    assert fixture.bridge_transport.submission_count == 0
    latest_envelope = await fixture.envelopes.get(fixture.investigation_id)
    reservation = next(
        item
        for item in latest_envelope.budget.reservations
        if item.operation_key == refused.invocation.operation_key
    )
    assert reservation.status.value == "released"
    assert all(latest_envelope.budget.reserved[item] == 0 for item in reserved)
    assert len(refused.invocation.response_refs) == 2
    proof, rejection = await fixture.service._framework_pre_submission_proof(refused.invocation)
    assert (
        proof is FrameworkPreSubmissionProof.EXTERNAL_EFFECT_PRE_SEND_REFUSAL and rejection is None
    )
    snapshot = await snapshots.get(fixture.investigation_id)
    assert snapshot.budget == latest_envelope.budget
    assert fixture.service._envelopes.conflict_count == 1
    assert snapshots.conflict_count == 1

    replay = await service.invoke(**request)
    assert replay.idempotent_replay is True
    assert replay.invocation.id == refused.invocation.id
    assert (await snapshots.get(fixture.investigation_id)).version == snapshot.version

    adapter.result = ToolResult(
        ToolInvocationStatus.SUCCEEDED,
        budget_consumed={BudgetDimension.BRIDGE_TURNS: 1},
        output={"advisor_status": "succeeded", "usable": True},
    )
    latest_state = await fixture.states.get(fixture.investigation_id)
    retried = await service.invoke(
        **{
            **request,
            "expected_version": latest_state.version,
            "idempotency_key": "advisor-presend-release-corrected-retry",
        }
    )
    assert retried.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert len(adapter.calls) == 2


@pytest.mark.asyncio
async def test_advisor_ambiguous_external_result_keeps_reservation_and_needs_review() -> None:
    reserved = {
        BudgetDimension.BRIDGE_TURNS: 1,
        BudgetDimension.TOOL_SECONDS: 3_600,
    }
    fixture = _Fixture(
        responses=[],
        tools=[
            (
                "advisor.consult",
                "bridge",
                ToolEffect.EXTERNAL_READ,
                "bridge.advisor",
                reserved,
            ),
            ("vt.file_report", "vt"),
        ],
    )
    state = await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)

    snapshots = InMemoryInvestigationBudgetRepository()
    fixture.service._budget_snapshots = snapshots
    await fixture.service._save_budget_snapshot(
        await fixture.envelopes.get(fixture.investigation_id)
    )
    adapter = fixture.tools["advisor.consult"]
    _authorize_framework_refusal_proof_adapter(adapter)
    adapter.result = ToolResult(
        ToolInvocationStatus.NEEDS_REVIEW,
        budget_consumed={BudgetDimension.BRIDGE_TURNS: 1},
        error_code="advisor_timeout_or_ambiguous",
        output={
            "advisor_status": "needs_review",
            "confirmed_non_execution": False,
            "bridge_turns_consumed": 1,
        },
    )
    service = _service(fixture)

    result = await service.invoke(
        tool_name="advisor.consult",
        schema_version=ADVISOR_SCHEMA_VERSION,
        arguments={"consultation_type": "plan_investigation"},
        purpose="Preserve budget after ambiguous Bridge handoff.",
        expected_version=state.version,
        idempotency_key="advisor-ambiguous-postsend",
    )

    assert result.invocation.status is ToolInvocationStatus.NEEDS_REVIEW
    assert result.output["next_action"]["code"] == "reconcile_before_retry"
    assert result.output["next_action"]["resubmission_allowed"] is False
    assert result.output["next_action"]["other_pivots_allowed"] is True
    assert len(adapter.calls) == 1
    assert fixture.bridge_transport.submission_count == 0
    envelope = await fixture.envelopes.get(fixture.investigation_id)
    reservation = next(
        item
        for item in envelope.budget.reservations
        if item.operation_key == result.invocation.operation_key
    )
    assert reservation.status.value == "reserved"
    assert dict(reservation.amounts) == reserved
    snapshot = await snapshots.get(fixture.investigation_id)
    assert snapshot.budget == envelope.budget

    other_pivot = await service.invoke(
        tool_name="vt.file_report",
        schema_version="1",
        arguments={"query": "independent synthetic hash"},
        purpose="Continue with an independent pivot while the Bridge action is reviewed.",
        expected_version=result.working_state_version,
        expected_sha256=result.working_state_sha256,
        idempotency_key="vt-pivot-during-bridge-review",
    )
    assert other_pivot.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert fixture.tools["vt.file_report"].calls == [{"query": "independent synthetic hash"}]


@pytest.mark.asyncio
async def test_advisor_presend_proof_releases_budget_if_diagnostic_archive_fails() -> None:
    reserved = {
        BudgetDimension.BRIDGE_TURNS: 1,
        BudgetDimension.TOOL_SECONDS: 3_600,
    }
    fixture = _Fixture(
        responses=[],
        tools=[
            (
                "advisor.consult",
                "bridge",
                ToolEffect.EXTERNAL_READ,
                "bridge.advisor",
                reserved,
            )
        ],
    )
    state = await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    snapshots = InMemoryInvestigationBudgetRepository()
    fixture.service._budget_snapshots = snapshots
    await fixture.service._save_budget_snapshot(
        await fixture.envelopes.get(fixture.investigation_id)
    )

    class _FailingObservationWriter:
        async def archive(self, _invocation, _result):
            raise RuntimeError("offline proof archive failure")

    fixture.service._observation_writer = _FailingObservationWriter()
    adapter = fixture.tools["advisor.consult"]
    _authorize_framework_refusal_proof_adapter(adapter)
    adapter.result = ToolResult(
        ToolInvocationStatus.NEEDS_REVIEW,
        error_code="advisor_preflight_refused",
        output={"advisor_status": "needs_review", "bridge_turns_consumed": 0},
        framework_pre_submission_proof=(
            FrameworkPreSubmissionProof.EXTERNAL_EFFECT_PRE_SEND_REFUSAL
        ),
    )
    service = _service(fixture)

    result = await service.invoke(
        tool_name="advisor.consult",
        schema_version=ADVISOR_SCHEMA_VERSION,
        arguments={"consultation_type": "plan_investigation"},
        purpose="Release a framework-proven local refusal.",
        expected_version=state.version,
        idempotency_key="advisor-presend-archive-failure",
    )

    assert result.invocation.status is ToolInvocationStatus.FAILED
    envelope = await fixture.envelopes.get(fixture.investigation_id)
    reservation = next(
        item
        for item in envelope.budget.reservations
        if item.operation_key == result.invocation.operation_key
    )
    assert reservation.status.value == "released"
    assert (await snapshots.get(fixture.investigation_id)).budget == envelope.budget


@pytest.mark.asyncio
async def test_invocation_context_task_is_propagated_and_never_inferred() -> None:
    """F4-D B1: a human request's task context reaches the invocation verbatim."""
    fixture = _Fixture(
        responses=[],
        tools=(
            (
                "sample.analyze",
                "local",
                ToolEffect.LOCAL_COMPUTE,
                "sample.analysis.read",
                {},
            ),
        ),
    )
    state = await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    service = _service(fixture)
    context_task_id = uuid4()

    result = await service.invoke(
        tool_name="sample.analyze",
        schema_version="1",
        arguments={"query": "answer the task's question"},
        purpose="Answer one task-scoped local question.",
        expected_version=state.version,
        expected_sha256=state.sha256,
        idempotency_key="context-task-propagated",
        actor_id="analyst:test",
        requester_actor_kind=ToolInvocationActorKind.HUMAN,
        context_task_id=context_task_id,
    )

    stored = await fixture.invocations.get(result.invocation.id)
    assert stored is not None
    assert stored.context_task_id == context_task_id
    assert stored.task_id is None and stored.agent_session_id is None
    assert stored.actor_kind is ToolInvocationActorKind.HUMAN

    with pytest.raises(OperatorToolInvocationError) as invalid:
        await service.invoke(
            tool_name="sample.analyze",
            schema_version="1",
            arguments={"query": "agentic execution"},
            purpose="Run an operator execution.",
            expected_version=state.version,
            expected_sha256=state.sha256,
            idempotency_key="context-task-agentic",
            actor_id="codex:operator",
            requester_actor_kind=ToolInvocationActorKind.OPERATOR,
            task_id=uuid4(),
            agent_session_id=uuid4(),
            context_task_id=context_task_id,
        )
    assert invalid.value.code == "invocation_attribution_invalid"
    assert fixture.tools["sample.analyze"].calls == [{"query": "answer the task's question"}]


async def _advisor_replay_fixture() -> tuple[
    _Fixture, InvestigationWorkingState, OperatorToolInvocationService
]:
    fixture = _Fixture(
        responses=[],
        tools=[
            (
                "advisor.consult",
                "bridge",
                ToolEffect.EXTERNAL_READ,
                "bridge.advisor",
                {
                    BudgetDimension.BRIDGE_TURNS: 1,
                    BudgetDimension.TOOL_SECONDS: 3_600,
                },
            )
        ],
    )
    state = await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    return fixture, state, _service(fixture)


@pytest.mark.asyncio
async def test_request_identity_replays_after_the_derived_arguments_change() -> None:
    """R3-F2: replay identity covers the request, not rebuilt arguments."""
    fixture, state, service = await _advisor_replay_fixture()
    request = {
        "route": "investigation_task_consultation",
        "task_id": str(uuid4()),
        "question": "Interprète les faits observés de cette tâche.",
    }
    first = await service.invoke(
        tool_name="advisor.consult",
        schema_version=ADVISOR_SCHEMA_VERSION,
        arguments={"consultation_type": "pivot_strategy", "question": "status: ready"},
        purpose="Ask Bridge about the task context.",
        expected_version=state.version,
        idempotency_key="request-identity-replay",
        request_identity=request,
    )
    replay = await service.invoke(
        tool_name="advisor.consult",
        schema_version=ADVISOR_SCHEMA_VERSION,
        arguments={"consultation_type": "pivot_strategy", "question": "status: running"},
        purpose="Ask Bridge about the task context.",
        expected_version=state.version,
        idempotency_key="request-identity-replay",
        request_identity=request,
    )

    adapter = fixture.tools["advisor.consult"]
    assert first.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert replay.idempotent_replay is True
    assert replay.invocation.id == first.invocation.id
    assert replay.invocation.normalized_parameters["question"] == "status: ready"
    assert len(adapter.calls) == 1
    stored = await fixture.invocations.list_for_investigation(fixture.investigation_id)
    assert len(stored) == 1


@pytest.mark.asyncio
async def test_request_identity_with_another_request_is_an_idempotency_conflict() -> None:
    fixture, state, service = await _advisor_replay_fixture()
    request = {
        "route": "investigation_task_consultation",
        "task_id": str(uuid4()),
        "question": "Interprète les faits observés de cette tâche.",
    }
    await service.invoke(
        tool_name="advisor.consult",
        schema_version=ADVISOR_SCHEMA_VERSION,
        arguments={"consultation_type": "pivot_strategy", "question": "status: ready"},
        purpose="Ask Bridge about the task context.",
        expected_version=state.version,
        idempotency_key="request-identity-conflict",
        request_identity=request,
    )

    with pytest.raises(OperatorToolInvocationError) as conflict:
        await service.invoke(
            tool_name="advisor.consult",
            schema_version=ADVISOR_SCHEMA_VERSION,
            arguments={"consultation_type": "pivot_strategy", "question": "status: ready"},
            purpose="Ask Bridge about the task context.",
            expected_version=state.version,
            idempotency_key="request-identity-conflict",
            request_identity={**request, "question": "Une autre question."},
        )

    assert conflict.value.code == "idempotency_conflict"
    assert conflict.value.status_code == 409
    assert len(fixture.tools["advisor.consult"].calls) == 1


@pytest.mark.asyncio
async def test_recorded_request_invocation_finds_the_exact_request_only() -> None:
    """The pre-context lookup replays an exact request and refuses a different one."""
    fixture, state, service = await _advisor_replay_fixture()
    request = {
        "route": "investigation_plan_request",
        "consultation_type": "plan_investigation",
        "question": "Établis un plan.",
        "context_task_id": None,
    }
    recorded = await service.invoke(
        tool_name="advisor.consult",
        schema_version=ADVISOR_SCHEMA_VERSION,
        arguments={"consultation_type": "plan_investigation", "question": "Établis un plan."},
        purpose="Ask Bridge for an investigation plan.",
        expected_version=state.version,
        idempotency_key="recorded-request-lookup",
        request_identity=request,
    )

    found = await recorded_request_invocation(
        fixture.invocations,
        investigation_id=fixture.investigation_id,
        tool_name="advisor.consult",
        schema_version=ADVISOR_SCHEMA_VERSION,
        purpose="Ask Bridge for an investigation plan.",
        expected_version=state.version,
        idempotency_key="recorded-request-lookup",
        request=request,
    )
    assert found is not None and found.id == recorded.invocation.id
    absent = await recorded_request_invocation(
        fixture.invocations,
        investigation_id=fixture.investigation_id,
        tool_name="advisor.consult",
        schema_version=ADVISOR_SCHEMA_VERSION,
        purpose="Ask Bridge for an investigation plan.",
        expected_version=state.version,
        idempotency_key="recorded-request-absent",
        request=request,
    )
    assert absent is None
    with pytest.raises(OperatorToolInvocationError) as conflict:
        await recorded_request_invocation(
            fixture.invocations,
            investigation_id=fixture.investigation_id,
            tool_name="advisor.consult",
            schema_version=ADVISOR_SCHEMA_VERSION,
            purpose="Ask Bridge for an investigation plan.",
            expected_version=state.version,
            idempotency_key="recorded-request-lookup",
            request={**request, "question": "Une autre demande."},
        )
    assert conflict.value.code == "idempotency_conflict"
