"""Real ModelConversationService -> real ModelGateway, for P23.6.

P23.4 only exercised the real gateway for Q2 (structured extraction); Q1/Q4
conversational turns kept going through `_FakeConversations`, a duck-typed
stand-in that never touches `ModelGateway._execute`. That gap is exactly
what let the P23.5 regression through: `ModelConversationService.add_turn`
pre-persists its `ModelRun` as RUNNING/NOT_SUBMITTED (for the turn's FK)
*before* ever calling the gateway, and `_execute` treated every RUNNING
existing run as a dangerous replay regardless of `submission_state` --
raising "Model run needs reconciliation before resubmission" on the very
first call.

This module drives `add_turn` end to end against a real `ModelGateway`
(backed by the in-memory `ModelRun`/conversation repositories in
`tests.conversation_support`) and a scripted fake OpenAI/bridge adapter --
never mocking `gateway.execute` itself.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest

from cti_app.application.blobs import BlobCatalogService
from cti_app.application.bridge_investigator import (
    ModelConversationTurnTransport,
    TurnSubmissionStatus,
    submit_bridge_consultation_once,
)
from cti_app.application.external_effects import (
    ExternalEffectCoordinator,
    FrameworkNoSendProof,
    Refused,
)
from cti_app.application.investigation_advisor_tools import _bridge_turns_consumed
from cti_app.application.model_conversations import (
    EditorialDiscussionContext,
    EditorialDiscussionObjective,
    ModelConversationService,
)
from cti_app.application.model_gateway import (
    AdapterResult,
    AdapterResultStatus,
    BridgeExternalEffectBinding,
    ConversationResult,
    ModelCapabilities,
    ModelGateway,
    ModelGatewayError,
    ModelRouter,
    SafeModelRequest,
)
from cti_app.domain.classification import TLP
from cti_app.domain.external_effects import (
    ExternalEffectAuthority,
    ExternalEffectAuthorityKind,
)
from cti_app.domain.model_conversations import (
    ConversationMode,
    ConversationPurpose,
    ConversationStatus,
    ConversationTransport,
    ConversationTurnStatus,
)
from cti_app.domain.model_runs import (
    ModelBackend,
    ModelProvider,
    ModelRole,
    ModelTransport,
    ModelUsage,
)
from cti_app.infrastructure.blob_storage.filesystem import FilesystemBlobStore
from cti_app.integrations.models import (
    BlobModelOutputStore,
    ChatGPTBridgeClient,
    FakeModelAdapter,
    HttpResponsesTransport,
    OpenAIResearchAdapter,
    create_coordinated_http_responses_transport,
)
from tests.conversation_support import InMemoryConversationUnitOfWorkFactory


class _ScriptedBridgeAdapter:
    """Stands in for the ChatGPT bridge adapter: verifies the conversation and
    answers with a fixed text, exactly once per call."""

    provider = ModelProvider.OPENAI
    backend = ModelBackend.CHATGPT_BRIDGE
    transport = ModelTransport.OPENAI_RESPONSES
    capabilities = ModelCapabilities(web_search=True, background=True, conversation=True)
    requested_model = "chatgpt-web"
    is_external = True

    def __init__(self, answer: str) -> None:
        self._answer = answer
        self.calls: list[SafeModelRequest] = []

    async def invoke(
        self, request: SafeModelRequest, *, role: ModelRole, output_schema: Any = None
    ) -> AdapterResult:
        del output_schema
        self.calls.append(request)
        context = request.conversation
        assert context is not None
        return AdapterResult(
            status=AdapterResultStatus.COMPLETED,
            provider=self.provider,
            requested_model=self.requested_model,
            actual_model_version=self.requested_model,
            usage=ModelUsage(input_tokens=3, output_tokens=5, total_tokens=8),
            output_text=self._answer,
            conversation=ConversationResult(
                id=str(context.id),
                mode=context.mode,
                external_locator="https://chatgpt.com/opaque/scripted",
                turn_id="bridge-turn-1",
                verified=True,
            ),
        )

    async def resume(
        self, response_id: str, *, role: ModelRole, output_schema: Any = None
    ) -> AdapterResult:
        raise ModelGatewayError("Scripted bridge adapter does not support background resume")


def _build_service(
    adapter: _ScriptedBridgeAdapter,
    tmp_path: Path,
    *,
    known_subject_ids: set[UUID] | None = None,
) -> tuple[ModelConversationService, InMemoryConversationUnitOfWorkFactory]:
    router = ModelRouter(
        openai_research=adapter,
        openai_structured=adapter,
        qwen=FakeModelAdapter(),
        fake=FakeModelAdapter(),
    )
    conversation_uow = InMemoryConversationUnitOfWorkFactory(known_subject_ids=known_subject_ids)
    blob_store = FilesystemBlobStore(tmp_path)
    # Production wires the gateway's output store through the blob catalog
    # (`blob://...` references) rather than the plain in-memory store used
    # by the Q2-only gateway tests, because `ModelConversationService.turns`
    # reads a turn's output back through `uow.blobs` -- an in-memory-only
    # output store would silently desync from that read path.
    output_store = BlobModelOutputStore(
        BlobCatalogService(blob_store, conversation_uow)  # type: ignore[arg-type]
    )
    gateway = ModelGateway(router, conversation_uow, output_store)  # type: ignore[arg-type]
    service = ModelConversationService(
        conversation_uow,  # type: ignore[arg-type]
        gateway,
        blob_store,
    )
    return service, conversation_uow


async def test_q1_fresh_conversation_reaches_the_adapter_exactly_once(tmp_path: Path) -> None:
    adapter = _ScriptedBridgeAdapter("Réponse Q1")
    service, _ = _build_service(adapter, tmp_path)
    conversation = await service.create(
        provider=ModelProvider.OPENAI,
        transport=ConversationTransport.CHATGPT_BRIDGE,
        purpose=ConversationPurpose.SUBJECT_RESEARCH,
        title="Recherche Q1",
        edition_id=None,
        subject_id=None,
        expected_profile=None,
        requested_model=None,
    )

    turn = await service.add_turn(
        conversation.id,
        message="Quelles sont les sources sur ce sujet ?",
        mode=ConversationMode.FRESH,
        external_llm_allowed=True,
        web_search=True,
        idempotency_key="q1-fresh-key",
        correlation_id="corr-q1",
    )

    assert turn.status is ConversationTurnStatus.SUCCEEDED
    assert len(adapter.calls) == 1

    assert adapter.calls[0].web_search is True

    updated = await service.get(conversation.id)
    assert updated.status is ConversationStatus.READY

    # The turn output is read back through the conversation service.
    contents = await service.turns(conversation.id)
    matching = [item for item in contents if item.turn.id == turn.id]
    assert len(matching) == 1
    assert matching[0].output_text == "Réponse Q1"

    # Replaying the same idempotency key must not touch the adapter again.
    replay = await service.add_turn(
        conversation.id,
        message="Quelles sont les sources sur ce sujet ?",
        mode=ConversationMode.FRESH,
        external_llm_allowed=True,
        web_search=True,
        idempotency_key="q1-fresh-key",
        correlation_id="corr-q1-replay",
    )
    assert replay.id == turn.id
    assert replay.status is ConversationTurnStatus.SUCCEEDED
    assert len(adapter.calls) == 1


@pytest.mark.asyncio
async def test_local_deadline_during_gateway_preflight_is_durable_pre_submission(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class SlowPreflightAdapter(_ScriptedBridgeAdapter):
        async def preflight(self) -> None:
            await asyncio.sleep(1)

    class NoWaitPacer:
        async def wait_for_next_submission(self, **_kwargs: Any) -> bool:
            return True

    import cti_app.application.bridge_investigator as bridge_module

    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: NoWaitPacer())
    adapter = SlowPreflightAdapter("unused")
    subject_id = uuid4()
    service, conversation_uow = _build_service(
        adapter,
        tmp_path,
        known_subject_ids={subject_id},
    )
    callback_calls: list[bool] = []

    result = await submit_bridge_consultation_once(
        ModelConversationTurnTransport(service),
        investigation_id=uuid4(),
        subject_id=subject_id,
        turn_index=0,
        context_sha256=hashlib.sha256(b"local preflight timeout").hexdigest(),
        prompt="Synthetic local preparation timeout.",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
        timeout_seconds=0.01,
        on_submission_started=lambda: callback_calls.append(True),
    )

    assert result.status is TurnSubmissionStatus.UNAVAILABLE
    assert result.submission_state.value == "pre_submission"
    assert result.prior_submission_made is False
    assert _bridge_turns_consumed(result) == 0
    assert callback_calls == []
    assert adapter.calls == []
    persisted_run = next(iter(conversation_uow.model_runs.values()))
    assert persisted_run.submission_state.value == "not_submitted"


@pytest.mark.asyncio
async def test_typed_bridge_pre_submission_502_is_reconciled_without_second_post(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(
                200,
                request=request,
                json={"id": "typed-pre-submission-run", "status": "running"},
            )
        return httpx.Response(
            502,
            request=request,
            json={
                "detail": {
                    "id": "typed-pre-submission-run",
                    "status": "failed",
                    "error": {
                        "code": "bridge_server_error",
                        "submission_state": "pre_submission",
                    },
                }
            },
        )

    class NoWaitPacer:
        async def wait_for_next_submission(self, **_kwargs: Any) -> bool:
            return True

    import cti_app.application.bridge_investigator as bridge_module

    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: NoWaitPacer())
    bridge_transport = ChatGPTBridgeClient(
        "https://bridge.test/v1",
        http_transport=httpx.MockTransport(handler),
    )
    bridge_transport._last_capabilities_check = time.monotonic()
    adapter = OpenAIResearchAdapter(bridge_transport, model="test-model")
    subject_id = uuid4()
    service, _conversation_uow = _build_service(
        adapter,
        tmp_path,
        known_subject_ids={subject_id},
    )

    result = await submit_bridge_consultation_once(
        ModelConversationTurnTransport(service),
        investigation_id=uuid4(),
        subject_id=subject_id,
        turn_index=0,
        context_sha256=hashlib.sha256(b"typed pre-submission").hexdigest(),
        prompt="Synthetic pre-submission error.",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
    )

    assert result.status is TurnSubmissionStatus.NEEDS_REVIEW
    assert result.submission_state.value == "external_state_unknown"
    assert result.prior_submission_made is True
    assert _bridge_turns_consumed(result) == 1
    assert [request.method for request in requests] == ["POST", "GET"]


async def test_general_conversation_turn_uses_plain_bridge_gateway(tmp_path: Path) -> None:
    posts: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request)
            payload = request.read()
            conversation = json.loads(payload)["conversation"]
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json={
                    "id": "plain-general-response",
                    "status": "completed",
                    "output_text": "Réponse de conversation générale",
                    "metadata": {
                        "conversation": {
                            "id": conversation["id"],
                            "mode": conversation["mode"],
                            "external_locator": "https://chatgpt.com/opaque/plain",
                            "turn_id": "plain-general-turn-1",
                            "verified": True,
                        }
                    },
                },
            )
        return httpx.Response(200, json={"status": "completed"})

    bridge_transport = HttpResponsesTransport(
        "https://bridge.test/v1",
        api_key=None,
        http_transport=httpx.MockTransport(handler),
    )
    bridge_transport._last_capabilities_check = time.monotonic()
    adapter = OpenAIResearchAdapter(bridge_transport, model="test-model")
    conversation_uow = InMemoryConversationUnitOfWorkFactory()
    blob_store = FilesystemBlobStore(tmp_path)
    output_store = BlobModelOutputStore(
        BlobCatalogService(blob_store, conversation_uow)  # type: ignore[arg-type]
    )
    gateway = ModelGateway(
        ModelRouter(
            openai_research=adapter,
            openai_structured=adapter,
            qwen=FakeModelAdapter(),
            fake=FakeModelAdapter(),
        ),
        conversation_uow,
        output_store,
    )
    service = ModelConversationService(
        conversation_uow,  # type: ignore[arg-type]
        gateway,
        blob_store,
    )
    conversation = await service.create(
        provider=ModelProvider.OPENAI,
        transport=ConversationTransport.CHATGPT_BRIDGE,
        purpose=ConversationPurpose.SUBJECT_RESEARCH,
        title="General analyst conversation",
        edition_id=None,
        subject_id=None,
        expected_profile=None,
        requested_model=None,
    )

    turn = await service.add_turn(
        conversation.id,
        message="Synthetic general analyst prompt",
        mode=ConversationMode.FRESH,
        external_llm_allowed=True,
        idempotency_key="general-conversation-turn",
        correlation_id="general-conversation-test",
    )

    assert turn.status is ConversationTurnStatus.SUCCEEDED
    assert len(posts) == 1


@pytest.mark.asyncio
async def test_editorial_turn_redacts_restricted_alias_before_bridge_and_proceeds(
    tmp_path: Path,
) -> None:
    alias = "RestrictedSampleAlias-2026"

    class EditorialAdapter(_ScriptedBridgeAdapter):
        async def invoke(self, request: SafeModelRequest, *, role: ModelRole, output_schema=None):
            self.calls.append(request)
            return AdapterResult(
                status=AdapterResultStatus.COMPLETED,
                provider=self.provider,
                requested_model=self.requested_model,
                actual_model_version=self.requested_model,
                usage=ModelUsage(input_tokens=3, output_tokens=5, total_tokens=8),
                output_text=self._answer,
            )

    subject_id = uuid4()
    thread_id = uuid4()
    sample = SimpleNamespace(
        id=uuid4(),
        original_name=alias,
        expected_hash="a" * 64,
        source_object_id=None,
        tlp=TLP.RED,
        external_llm_allowed=True,
        license_restriction=None,
    )
    inventory_read_open = False

    adapter = EditorialAdapter("Réponse éditoriale factice")
    service, base_factory = _build_service(
        adapter, tmp_path, known_subject_ids={subject_id}
    )
    conversation = await service.create(
        provider=ModelProvider.OPENAI,
        transport=ConversationTransport.CHATGPT_BRIDGE,
        purpose=ConversationPurpose.EDITORIAL_DISCUSSION,
        title="Discussion éditoriale",
        edition_id=None,
        subject_id=subject_id,
        expected_profile=None,
        requested_model=None,
        _editorial_thread_id=thread_id,
    )
    thread_record = SimpleNamespace(
        thread=SimpleNamespace(
            id=thread_id,
            model_conversation_id=conversation.id,
            origin=SimpleNamespace(subject_id=subject_id),
        )
    )

    class EditorialThreadRepository:
        async def get(self, candidate_id: UUID):
            return thread_record if candidate_id == thread_id else None

    class SampleRepository:
        async def list_for_subject(self, candidate_id: UUID):
            nonlocal inventory_read_open
            assert candidate_id == subject_id
            inventory_read_open = True
            return (sample,)

    class TrackedUnitOfWork:
        def __init__(self, wrapped):
            self._wrapped = wrapped

        def __getattr__(self, name: str):
            return getattr(self._wrapped, name)

        async def __aenter__(self):
            await self._wrapped.__aenter__()
            return self

        async def __aexit__(self, exc_type, exc_value, traceback):
            nonlocal inventory_read_open
            inventory_read_open = False
            return await self._wrapped.__aexit__(exc_type, exc_value, traceback)

    class EditorialUnitOfWorkFactory:
        def __call__(self):
            uow = base_factory()
            uow.editorial_threads = EditorialThreadRepository()
            uow.samples = SampleRepository()
            return TrackedUnitOfWork(uow)

    service._uow_factory = EditorialUnitOfWorkFactory()  # type: ignore[assignment]
    editorial_context = EditorialDiscussionContext(
        section_title="Section de test",
        block_text="Texte de test",
        adjacent_paragraphs=(),
        admitted_evidence=(f"Référence échantillon: {alias}",),
        history=(),
        evidence_pack_hash="b" * 64,
        context_sha256="c" * 64,
        effective_tlp=TLP.CLEAR,
    )

    async def submit_alias_turn():
        return await service.add_turn(
            conversation.id,
            message=f"Discuter de l'alias {alias}.",
            mode=ConversationMode.FRESH,
            external_llm_allowed=True,
            stateless_external=True,
            idempotency_key="editorial-alias-redaction",
            correlation_id="editorial-alias-redaction",
            context_subject_id=subject_id,
            _editorial_thread_id=thread_id,
            editorial_objective=EditorialDiscussionObjective.MESSAGE,
            editorial_context=editorial_context,
        )

    original_invoke = adapter.invoke

    async def invoke_without_inventory_uow(request, *, role, output_schema=None):
        assert not inventory_read_open
        return await original_invoke(request, role=role, output_schema=output_schema)

    adapter.invoke = invoke_without_inventory_uow
    turn = await submit_alias_turn()

    assert turn.status is ConversationTurnStatus.SUCCEEDED
    assert len(adapter.calls) == 1
    transported_prompt = adapter.calls[0].text
    assert alias not in transported_prompt
    assert "[restricted sample reference redacted]" in transported_prompt
    assert adapter.calls[0].metadata["prompt_redaction_audit_note"] == (
        "Restricted sample identifiers were redacted from the prompt before Bridge submission."
    )
    assert base_factory.model_runs[turn.model_run_id].parameters[
        "prompt_redaction_audit_note"
    ] == "Restricted sample identifiers were redacted from the prompt before Bridge submission."

    replay = await submit_alias_turn()

    assert replay.id == turn.id
    assert len(adapter.calls) == 1


async def test_q4_drafting_fresh_conversation_reaches_the_adapter_exactly_once(
    tmp_path: Path,
) -> None:
    adapter = _ScriptedBridgeAdapter("Réponse Q4")
    service, _ = _build_service(adapter, tmp_path)
    conversation = await service.create(
        provider=ModelProvider.OPENAI,
        transport=ConversationTransport.CHATGPT_BRIDGE,
        purpose=ConversationPurpose.DRAFTING,
        title="Synthèse Q4",
        edition_id=None,
        subject_id=None,
        expected_profile=None,
        requested_model=None,
    )

    turn = await service.add_turn(
        conversation.id,
        message="Rédige la synthèse",
        mode=ConversationMode.FRESH,
        external_llm_allowed=True,
        idempotency_key="q4-fresh-key",
        correlation_id="corr-q4",
    )

    assert turn.status is ConversationTurnStatus.SUCCEEDED
    assert len(adapter.calls) == 1


async def test_investigation_bridge_turn_without_binding_is_refused_before_http_send(
    tmp_path: Path,
) -> None:
    posts: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"id": "capabilities", "status": "completed", "output_text": "unused"},
        )

    bridge_transport = create_coordinated_http_responses_transport(
        "https://bridge.test/v1",
        api_key=None,
        coordinator=cast(ExternalEffectCoordinator, object()),
        http_transport=httpx.MockTransport(handler),
    )
    # Skip the control-plane capabilities GET; this test isolates the gated
    # physical Bridge POST from an investigation turn with no binding.
    bridge_transport._last_capabilities_check = time.monotonic()
    adapter = OpenAIResearchAdapter(bridge_transport, model="test-model")
    investigation_id = uuid4()
    subject_id = uuid4()
    conversation_uow = InMemoryConversationUnitOfWorkFactory(known_subject_ids={subject_id})
    blob_store = FilesystemBlobStore(tmp_path)
    output_store = BlobModelOutputStore(
        BlobCatalogService(blob_store, conversation_uow)  # type: ignore[arg-type]
    )
    gateway = ModelGateway(
        ModelRouter(
            openai_research=adapter,
            openai_structured=adapter,
            qwen=FakeModelAdapter(),
            fake=FakeModelAdapter(),
        ),
        conversation_uow,
        output_store,
    )
    service = ModelConversationService(
        conversation_uow,  # type: ignore[arg-type]
        gateway,
        blob_store,
    )
    investigation_turns = ModelConversationTurnTransport(
        service,
        require_external_effect_authority=True,
    )

    result = await investigation_turns.submit(
        investigation_id=investigation_id,
        subject_id=subject_id,
        turn_index=1,
        context_sha256=hashlib.sha256(b"synthetic investigation context").hexdigest(),
        prompt="Synthetic investigation prompt",
        external_llm_allowed=True,
    )

    assert result.status.value == "unavailable"
    assert result.error_code == "external_effect_authority_required"
    assert posts == []


@pytest.mark.asyncio
async def test_coordinator_consume_refusal_keeps_its_reason_before_http_send(
    tmp_path: Path,
) -> None:
    posts: list[httpx.Request] = []
    consumed: list[tuple[ExternalEffectAuthority, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"id": "unused", "status": "completed", "output_text": "unused"},
        )

    class RefusingCoordinator:
        async def send_one(self, authority, prepared, _transport):
            consumed.append((authority, prepared))
            return Refused(
                reason="reservation_not_reserved",
                framework_no_send_proof=FrameworkNoSendProof(
                    "PRE_CONSUME", "reservation_not_reserved"
                ),
            )

    bridge_transport = create_coordinated_http_responses_transport(
        "https://bridge.test/v1",
        api_key=None,
        coordinator=cast(ExternalEffectCoordinator, RefusingCoordinator()),
        http_transport=httpx.MockTransport(handler),
    )
    bridge_transport._last_capabilities_check = time.monotonic()
    adapter = OpenAIResearchAdapter(bridge_transport, model="test-model")
    investigation_id = uuid4()
    subject_id = uuid4()
    invocation_id = uuid4()
    conversation_uow = InMemoryConversationUnitOfWorkFactory(known_subject_ids={subject_id})
    blob_store = FilesystemBlobStore(tmp_path)
    output_store = BlobModelOutputStore(
        BlobCatalogService(blob_store, conversation_uow)  # type: ignore[arg-type]
    )
    gateway = ModelGateway(
        ModelRouter(
            openai_research=adapter,
            openai_structured=adapter,
            qwen=FakeModelAdapter(),
            fake=FakeModelAdapter(),
        ),
        conversation_uow,
        output_store,
    )
    service = ModelConversationService(
        conversation_uow,  # type: ignore[arg-type]
        gateway,
        blob_store,
    )
    authority = ExternalEffectAuthority(
        investigation_id=investigation_id,
        invocation_id=invocation_id,
        operation_key="advisor-consume-refusal",
        reservation_amounts={"bridge_turns": 1},
        expected_envelope_version=1,
        approval_decision_id=uuid4(),
        invocation_arguments_sha256=hashlib.sha256(b"{}").hexdigest(),
        authority_kind=ExternalEffectAuthorityKind.OSINT_POLICY,
        policy_event_id=uuid4(),
        policy_version="1",
        pinned_subject_id=subject_id,
    )
    turns = ModelConversationTurnTransport(service, require_external_effect_authority=True)

    result = await turns.submit(
        investigation_id=investigation_id,
        subject_id=subject_id,
        turn_index=1,
        context_sha256=hashlib.sha256(b"synthetic advisor context").hexdigest(),
        prompt="Synthetic advisor request",
        external_llm_allowed=True,
        bridge_external_effect_binding=BridgeExternalEffectBinding(
            authority=authority,
            family="advisor.consultation.v1",
            provider_scope="bridge",
            normalizer_version="advisor.consultation.v1",
        ),
    )

    assert result.status.value == "unavailable"
    assert result.error_code == "external_effect_authority_required"
    assert result.failure_stage == "coordinator_consume_refused"
    assert result.failure_reason == "reservation_not_reserved"
    assert result.submission_state == "pre_submission"
    assert posts == []
    assert len(consumed) == 1
    assert consumed[0][0].invocation_id == invocation_id
    assert consumed[0][0].bridge_turn_id is not None
    assert consumed[0][0].model_run_id is not None
    assert len(consumed[0][1].application_request_sha256) == 64
    assert len(conversation_uow.model_runs) == 1
    model_run = next(iter(conversation_uow.model_runs.values()))
    assert model_run.error_details is not None
    bridge_diagnostics = model_run.error_details["bridge_diagnostics"]
    assert bridge_diagnostics["family"] == "advisor.consultation.v1"
    assert bridge_diagnostics["failure_stage"] == "coordinator_consume_refused"
    assert bridge_diagnostics["failure_reason"] == "reservation_not_reserved"
    assert bridge_diagnostics["invocation_id"] == str(invocation_id)
    assert bridge_diagnostics["bridge_turn_id"] == str(consumed[0][0].bridge_turn_id)
    assert bridge_diagnostics["model_run_id"] == str(model_run.id)
    assert len(bridge_diagnostics["prepared_request_sha256"]) == 64
    assert len(bridge_diagnostics["physical_request_sha256"]) == 64
    assert "prompt" not in bridge_diagnostics


class _CrashesBeforeGatewayClaimsTheRun(ModelGateway):
    """Simulates a failure between `add_turn` pre-persisting its ModelRun and
    `ModelGateway._execute` ever taking its lock on it -- `build_run` (used
    to construct the pre-persisted row) is untouched; only `execute` is
    short-circuited."""

    async def execute(self, request: Any, role: ModelRole) -> Any:
        del request, role
        raise RuntimeError("simulated crash before the gateway claimed the run")


async def test_pre_submission_crash_does_not_leave_the_model_run_running(
    tmp_path: Path,
) -> None:
    """Regression guard for P23.6 part B: a turn that fails before the
    gateway ever claims its pre-persisted ModelRun must not leave that run
    RUNNING/NOT_SUBMITTED forever -- it is transitioned to FAILED, still
    provably never submitted."""
    adapter = _ScriptedBridgeAdapter("unused")
    router = ModelRouter(
        openai_research=adapter,
        openai_structured=adapter,
        qwen=FakeModelAdapter(),
        fake=FakeModelAdapter(),
    )
    conversation_uow = InMemoryConversationUnitOfWorkFactory()
    blob_store = FilesystemBlobStore(tmp_path)
    output_store = BlobModelOutputStore(
        BlobCatalogService(blob_store, conversation_uow)  # type: ignore[arg-type]
    )
    gateway = _CrashesBeforeGatewayClaimsTheRun(
        router,
        conversation_uow,
        output_store,  # type: ignore[arg-type]
    )
    service = ModelConversationService(
        conversation_uow,  # type: ignore[arg-type]
        gateway,
        blob_store,
    )

    conversation = await service.create(
        provider=ModelProvider.OPENAI,
        transport=ConversationTransport.CHATGPT_BRIDGE,
        purpose=ConversationPurpose.SUBJECT_RESEARCH,
        title="Recherche",
        edition_id=None,
        subject_id=None,
        expected_profile=None,
        requested_model=None,
    )

    with pytest.raises(RuntimeError, match="simulated crash"):
        await service.add_turn(
            conversation.id,
            message="Question",
            mode=ConversationMode.FRESH,
            external_llm_allowed=True,
            idempotency_key="crash-key",
            correlation_id="corr-crash",
        )

    assert len(conversation_uow.model_runs) == 1
    run = next(iter(conversation_uow.model_runs.values()))
    assert run.status.value == "failed"
    assert run.submission_state.value == "not_submitted"

    updated = await service.get(conversation.id)
    assert updated.status is ConversationStatus.UNAVAILABLE
