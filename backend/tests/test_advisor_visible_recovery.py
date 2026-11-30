from __future__ import annotations

import hashlib
import json
from contextlib import AbstractAsyncContextManager
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from cti_app.application.advisor_visible_recovery import (
    AdvisorVisibleRecoveryError,
    AdvisorVisibleRecoveryService,
)
from cti_app.application.bridge_investigator import make_investigation_conversation_id
from cti_app.application.production_artifact_store import ProductionArtifactStore
from cti_app.domain.investigation import (
    EvidenceKind,
    ToolInvocation,
    ToolInvocationActorKind,
    ToolInvocationStatus,
    is_advisory_observation,
)
from cti_app.domain.model_runs import (
    ModelBackend,
    ModelProvider,
    ModelRole,
    ModelRun,
    ModelRunStatus,
    ModelSubmissionState,
    ModelTransport,
)


class MemoryArtifacts:
    def __init__(self) -> None:
        self.payloads: dict[UUID, bytes] = {}

    async def put_bytes(self, content: bytes, *, bucket: str, mime_type: str):
        del bucket, mime_type
        blob_id = uuid4()
        self.payloads[blob_id] = content
        return blob_id

    async def put_canonical_json(self, payload, *, bucket: str):
        del bucket
        content = ProductionArtifactStore.canonical_json_bytes(payload)
        blob_id = uuid4()
        self.payloads[blob_id] = content
        return blob_id, hashlib.sha256(content).hexdigest()

    async def read_json(self, blob_id: UUID, *, max_bytes=None):
        content = self.payloads[blob_id]
        if max_bytes is not None and len(content) > max_bytes:
            raise ValueError("too large")
        return json.loads(content)

    async def read_bytes(self, blob_id: UUID, *, max_bytes=None):
        content = self.payloads[blob_id]
        if max_bytes is not None and len(content) > max_bytes:
            raise ValueError("too large")
        return content


class MemoryObservations:
    def __init__(self) -> None:
        self.items = {}

    async def get(self, observation_id):
        return self.items.get(observation_id)

    async def append_if_absent(self, observation):
        existing = self.items.get(observation.id)
        if existing is not None and existing != observation:
            raise ValueError("observation conflict")
        self.items.setdefault(observation.id, observation)
        return self.items[observation.id]

    async def list_for_investigation(self, investigation_id):
        return tuple(
            item for item in self.items.values() if item.investigation_id == investigation_id
        )


class MemoryInvocations:
    def __init__(self, invocation):
        self.item = invocation

    async def get(self, invocation_id):
        return self.item if self.item.id == invocation_id else None

    async def update_if_version(self, invocation, *, expected_version):
        if self.item.version != expected_version:
            from cti_app.application.investigation_persistence import VersionConflictError

            raise VersionConflictError("stale")
        self.item = invocation
        return invocation


class MemoryUnitOfWork(AbstractAsyncContextManager):
    def __init__(self, invocation, run, turn):
        self.tool_invocations = MemoryInvocations(invocation)
        self.model_runs = SimpleNamespace(get=self._get_run, get_for_update=self._get_run)
        self.model_conversation_turns = SimpleNamespace(get=self._get_turn)
        self.evidence_observations = MemoryObservations()
        self.run = run
        self.turn = turn

    async def _get_run(self, run_id):
        return self.run if self.run.id == run_id else None

    async def _get_turn(self, turn_id):
        return self.turn if self.turn.id == turn_id else None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False

    async def commit(self):
        return None


class MemoryGateway:
    def __init__(self, uow, run):
        self.uow = uow
        self.run = run
        self.calls = []

    async def adopt_recovery_output(self, run_id, content, **kwargs):
        self.calls.append((run_id, content, kwargs))
        digest = hashlib.sha256(content).hexdigest()
        assert kwargs["provenance"] == "visible_recovery"
        self.run.status = ModelRunStatus.SUCCEEDED
        self.run.submission_state = ModelSubmissionState.RESULT_OBTAINED
        self.run.raw_output_sha256 = digest
        self.run.response_id = kwargs["bridge_response_id"]
        self.run.error_details = {
            "recovery": {
                "provenance": "visible_recovery",
                "actor_id": kwargs["actor_id"],
                "reason": kwargs["recovery_reason"],
                "sha256": digest,
            }
        }
        effect = kwargs["atomic_recovery_effect"]
        await effect(self.uow, self.run, "model-output-ref", digest)
        return self.run


class MemoryBridge:
    def __init__(self, text="réponse visible", *, lookup=None, preview=None):
        self.text = text
        self.lookup = lookup
        self.preview = preview
        self.lookups = []
        self.previews = []
        self.generation_posts = 0

    async def reconcile_bridge_submission(self, idempotency_key):
        self.lookups.append(idempotency_key)
        if isinstance(self.lookup, Exception):
            raise self.lookup
        return self.lookup or {"id": "bridge-run-1", "status": "completed"}

    async def preview_visible_recovery(self, bridge_run_id):
        self.previews.append(bridge_run_id)
        if isinstance(self.preview, Exception):
            raise self.preview
        if self.preview is not None:
            return self.preview
        return {"bridge_run_id": bridge_run_id, "text": self.text}


def make_case(*, status=ToolInvocationStatus.RUNNING, response_id=None, run_status=None):
    investigation_id = uuid4()
    invocation = ToolInvocation(
        investigation_id=investigation_id,
        operation_key="advisor.consult:source-op",
        tool_name="advisor.consult",
        schema_version="advisor-consult.v1",
        normalized_parameters={"consultation_type": "interpretation"},
        purpose="Human consultation",
        status=status,
        actor_kind=ToolInvocationActorKind.HUMAN,
        actor_id="human:analyst",
    )
    run = SimpleNamespace(
        id=uuid4(),
        backend=ModelBackend.CHATGPT_BRIDGE,
        transport=ModelTransport.OPENAI_RESPONSES,
        response_id=response_id,
        bridge_request_id="bridge-idempotency-key",
        status=run_status or ModelRunStatus.NEEDS_REVIEW,
        submission_state=ModelSubmissionState.EXTERNAL_STATE_UNKNOWN,
        error_code="transport_outcome_unknown",
        raw_output_sha256=None,
        error_details={},
    )
    turn = SimpleNamespace(
        id=uuid4(),
        model_run_id=run.id,
        conversation_id=make_investigation_conversation_id(investigation_id),
        status="needs_review",
    )
    claim = SimpleNamespace(
        investigation_id=investigation_id,
        invocation_id=invocation.id,
        family="advisor.consultation.v1",
        provider="bridge",
        model_run_id=run.id,
        bridge_turn_id=turn.id,
    )
    uow = MemoryUnitOfWork(invocation, run, turn)
    artifacts = MemoryArtifacts()
    bridge = MemoryBridge()
    gateway = MemoryGateway(uow, run)
    service = AdvisorVisibleRecoveryService(
        uow_factory=lambda: uow,
        model_gateway=gateway,
        bridge=bridge,
        artifact_store=artifacts,
        claim_lookup=lambda _investigation_id, _invocation_id: _claims(claim),
    )
    return investigation_id, invocation, run, turn, uow, artifacts, bridge, gateway, service


async def _claims(claim):
    return (claim,)


def test_model_run_can_adopt_visible_text_while_a_bridge_submission_is_ambiguous():
    run = ModelRun(
        provider=ModelProvider.OPENAI,
        backend=ModelBackend.CHATGPT_BRIDGE,
        transport=ModelTransport.OPENAI_RESPONSES,
        model_role=ModelRole.RESEARCH,
        requested_model="bridge-model",
        prompt_template_id="advisor-consult",
        prompt_template_version="1",
        authorized_input_hash="a" * 64,
        evidence_pack_hash="b" * 64,
        parameters={},
    )
    run.begin_submission_attempt(bridge_request_id="bridge-idempotency-key")
    run.adopt_recovery(
        output_reference="model-output",
        output_sha256=hashlib.sha256(b"visible").hexdigest(),
        output_chars=len("visible"),
        provenance="visible_recovery",
        actor_id="human:analyst",
        reason="Human confirmed the visible text",
        bridge_response_id="bridge-run-1",
    )
    assert run.status is ModelRunStatus.SUCCEEDED
    assert run.submission_state is ModelSubmissionState.RESULT_OBTAINED
    assert run.response_id == "bridge-run-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "run_status",
    [ModelRunStatus.RUNNING, ModelRunStatus.NEEDS_REVIEW],
)
async def test_visible_recovery_adopts_once_with_advisory_provenance_and_sha(run_status):
    (
        investigation_id,
        invocation,
        run,
        _turn,
        uow,
        artifacts,
        bridge,
        gateway,
        service,
    ) = make_case(run_status=run_status)

    result = await service.recover(
        investigation_id=investigation_id,
        invocation_id=invocation.id,
        expected_version=invocation.version,
        idempotency_key="recovery-key-1",
        reason="Bridge answer was visible to the operator",
        actor_id="human:analyst",
    )

    digest = hashlib.sha256("réponse visible".encode()).hexdigest()
    assert result.sha256 == digest
    assert result.text == "réponse visible"
    assert result.invocation.status is ToolInvocationStatus.SUCCEEDED
    assert result.invocation.version == invocation.version + 1
    assert len(result.invocation.response_refs) == 2
    assert run.error_details["recovery"]["provenance"] == "visible_recovery"
    assert run.error_details["recovery"]["actor_id"] == "human:analyst"
    assert run.error_details["recovery"]["sha256"] == digest
    assert gateway.calls[0][2]["bridge_response_id"] == "bridge-run-1"
    assert bridge.lookups == ["bridge-idempotency-key"]
    assert bridge.previews == ["bridge-run-1"]
    assert bridge.generation_posts == 0

    observations = await uow.evidence_observations.list_for_investigation(investigation_id)
    assert {item.object_type for item in observations} == {
        "advisor_call",
        "advisor_response_received",
    }
    assert all(
        item.kind is EvidenceKind.OTHER and is_advisory_observation(item) for item in observations
    )
    call = next(item for item in observations if item.object_type == "advisor_call")
    call_payload = await artifacts.read_json(call.blob_id)
    assert call_payload["output"]["parse_status"] == "unparsed"
    assert call_payload["output"]["usable"] is False
    assert call_payload["output"]["non_probative"] is True
    assert call_payload["output"]["is_evidence"] is False
    assert call_payload["output"]["visible_recovery"]["reason"] == (
        "Bridge answer was visible to the operator"
    )
    response = next(
        item for item in observations if item.object_type == "advisor_response_received"
    )
    response_payload = await artifacts.read_json(response.blob_id)
    assert response_payload["raw_response_sha256"] == digest
    assert response_payload["visible_recovery"]["provenance"] == "visible_recovery"
    assert not hasattr(uow, "findings")


@pytest.mark.asyncio
async def test_visible_recovery_resolves_production_family_for_ambiguous_bridge_run():
    (
        investigation_id,
        invocation,
        run,
        turn,
        _uow,
        _artifacts,
        bridge,
        _gateway,
        service,
    ) = make_case(run_status=ModelRunStatus.NEEDS_REVIEW)

    assert run.submission_state is ModelSubmissionState.EXTERNAL_STATE_UNKNOWN
    assert turn.status == "needs_review"

    result = await service.recover(
        investigation_id=investigation_id,
        invocation_id=invocation.id,
        expected_version=invocation.version,
        idempotency_key="recovery-production-family",
        reason="Bridge answer was visible to the operator",
        actor_id="human:analyst",
    )

    assert result.bridge_run_id == "bridge-run-1"
    assert bridge.previews == ["bridge-run-1"]


@pytest.mark.asyncio
async def test_same_idempotency_key_replays_and_new_key_is_already_adopted():
    (
        investigation_id,
        invocation,
        _run,
        _turn,
        _uow,
        _artifacts,
        bridge,
        gateway,
        service,
    ) = make_case()
    arguments = dict(
        investigation_id=investigation_id,
        invocation_id=invocation.id,
        expected_version=invocation.version,
        idempotency_key="recovery-key-1",
        reason="Operator confirmation",
        actor_id="human:analyst",
    )
    first = await service.recover(**arguments)
    replay = await service.recover(**arguments)
    assert replay.idempotent_replay is True
    assert replay.sha256 == first.sha256
    assert len(gateway.calls) == 1
    assert len(bridge.previews) == 1

    with pytest.raises(AdvisorVisibleRecoveryError) as raised:
        await service.recover(**{**arguments, "idempotency_key": "different-key"})
    assert raised.value.code == "already_adopted"


@pytest.mark.asyncio
async def test_persisted_bridge_run_id_skips_idempotency_lookup():
    (
        investigation_id,
        invocation,
        _run,
        _turn,
        _uow,
        _artifacts,
        bridge,
        _gateway,
        service,
    ) = make_case(response_id="bridge-run-persisted")
    _run.bridge_request_id = None
    result = await service.recover(
        investigation_id=investigation_id,
        invocation_id=invocation.id,
        expected_version=invocation.version,
        idempotency_key="recovery-key-1",
        reason="Operator confirmation",
        actor_id="human:analyst",
    )
    assert result.bridge_run_id == "bridge-run-persisted"
    assert bridge.lookups == []
    assert bridge.previews == ["bridge-run-persisted"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("ineligible", "invocation_not_eligible"),
        ("unresolved", "bridge_run_unresolved"),
        ("unavailable", "recovery_unavailable"),
        ("stale", "stale_invocation_version"),
        ("hash_mismatch", "visible_text_sha256_mismatch"),
        ("not_ambiguous", "invocation_not_eligible"),
    ],
)
async def test_visible_recovery_has_typed_refusals(case, expected_code):
    investigation_id, invocation, _run, _turn, _uow, _artifacts, bridge, _gateway, service = (
        make_case(
            status=ToolInvocationStatus.FAILED
            if case == "ineligible"
            else (
                ToolInvocationStatus.NEEDS_REVIEW
                if case == "not_ambiguous"
                else ToolInvocationStatus.RUNNING
            )
        )
    )
    if case == "unresolved":
        bridge.lookup = RuntimeError("not found")
    elif case == "unavailable":
        bridge.preview = RuntimeError("visible DOM unavailable")
    elif case == "hash_mismatch":
        bridge.preview = {
            "bridge_run_id": "bridge-run-1",
            "text": "réponse visible",
            "sha256": "0" * 64,
        }
    elif case == "not_ambiguous":
        _run.submission_state = ModelSubmissionState.NOT_SUBMITTED
        _run.error_code = "bridge_auth_failed"
    expected_version = invocation.version + (1 if case == "stale" else 0)
    with pytest.raises(AdvisorVisibleRecoveryError) as raised:
        await service.recover(
            investigation_id=investigation_id,
            invocation_id=invocation.id,
            expected_version=expected_version,
            idempotency_key="recovery-key-1",
            reason="Operator confirmation",
            actor_id="human:analyst",
        )
    assert raised.value.code == expected_code
    if case in {"ineligible", "stale"}:
        assert bridge.lookups == []
