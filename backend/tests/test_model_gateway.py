from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import BaseModel

from cti_app.application.blob_storage import StorageCapacityLowError
from cti_app.application.bridge_investigator import (
    BridgeInvestigator,
    ModelConversationTurnTransport,
)
from cti_app.application.external_effects import Ambiguous
from cti_app.application.jobs import (
    JobExecutor,
    JobService,
    SynchronousJobDispatcher,
    create_job_registry,
)
from cti_app.application.model_gateway import (
    AdapterResult,
    AdapterResultStatus,
    BackgroundResponsePendingError,
    BinaryModelInputError,
    BridgeExternalEffectBinding,
    ExternalModelBlockedError,
    ModelAttachment,
    ModelAttachmentIntegrityError,
    ModelCapabilities,
    ModelCapabilityError,
    ModelGateway,
    ModelGatewayError,
    ModelProviderNotConfiguredError,
    ModelRecoveryDiscardedError,
    ModelRequest,
    ModelRouter,
    ModelRoutingHint,
    ModelSubmissionReconciliationRequiredError,
    sanitize_model_request,
)
from cti_app.domain.external_effects import ExternalEffectAuthority
from cti_app.domain.jobs import JobStatus
from cti_app.domain.model_runs import (
    ModelBackend,
    ModelProvider,
    ModelRole,
    ModelRun,
    ModelRunStatus,
    ModelTransport,
    ModelUsage,
)
from cti_app.integrations.models import (
    BridgeTransportError,
    ChatCompletionsTransport,
    ChatCompletionsTransportError,
    ChatGPTBridgeClient,
    FakeModelAdapter,
    HttpChatCompletionsTransport,
    InMemoryModelOutputStore,
    OpenAIBridgeAttachmentAdapter,
    OpenAICompatibleChatAdapter,
    OpenAIResearchAdapter,
    OpenAIStructuredAdapter,
    QwenAdapter,
    ResponsesTransport,
    _responses_result,
    create_coordinated_http_responses_transport,
)
from tests.job_support import InMemoryJobUnitOfWorkFactory
from tests.model_support import InMemoryModelRunUnitOfWorkFactory


def test_structured_output_capability_is_opt_in() -> None:
    assert ModelCapabilities().structured_output is False
    assert OpenAIStructuredAdapter.capabilities.structured_output is True
    assert (
        QwenAdapter(
            FixedChatTransport(), model="Qwen3-32B", is_external=False
        ).capabilities.structured_output
        is True
    )
    assert (
        OpenAICompatibleChatAdapter(
            FixedChatTransport(),
            provider=ModelProvider.GEMINI,
            backend=ModelBackend.GEMINI_WEBAI,
            model="gemini-3-flash",
            is_external=True,
        ).capabilities.structured_output
        is False
    )


def test_terminal_needs_review_result_never_exposes_unverified_text() -> None:
    recovered = _responses_result(
        {
            "id": "response-terminal-incomplete",
            "status": "needs_review",
            "error": {"code": "external_turn_identity_unavailable"},
            "output_text": "A terminal response that can still be displayed.",
        },
        ModelProvider.OPENAI,
    )
    empty = _responses_result(
        {
            "id": "response-terminal-empty",
            "status": "needs_review",
            "error": {"code": "external_turn_identity_unavailable"},
        },
        ModelProvider.OPENAI,
    )

    assert recovered.status is AdapterResultStatus.NEEDS_REVIEW
    assert recovered.output_text is None
    assert empty.status is AdapterResultStatus.NEEDS_REVIEW
    assert empty.output_text is None


class SequencedResponsesTransport:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = responses
        self.create_calls = 0
        self.retrieve_calls = 0
        self.idempotency_keys: list[str | None] = []
        self._response_id: str | None = None

    async def create(
        self, payload: dict[str, Any], *, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        del payload
        self.create_calls += 1
        self.idempotency_keys.append(idempotency_key)
        response = self._responses[0]
        self._response_id = response.get("id")
        return response

    async def retrieve(self, response_id: str) -> dict[str, Any]:
        assert response_id == self._response_id
        self.retrieve_calls += 1
        return self._responses[min(self.retrieve_calls, len(self._responses) - 1)]


class TerminalFailureThenSuccessTransport:
    """The bridge closes the first `failures` attempts as failed, then answers."""

    def __init__(
        self,
        *,
        failures: int,
        retryable: bool = True,
        bridge_status: str | None = "failed",
        verified_no_answer: bool = False,
        code: str = "bridge_server_error",
        submission_state: str = "post_submission",
        phase: str = "generation",
        status_code: int | None = None,
        submission_request: bool | None = None,
    ) -> None:
        self.failures = failures
        self.retryable = retryable
        self.bridge_status = bridge_status
        self.verified_no_answer = verified_no_answer
        self.code = code
        self.submission_state = submission_state
        self.phase = phase
        self.status_code = status_code
        self.submission_request = submission_request
        self.idempotency_keys: list[str | None] = []

    async def create(
        self, payload: dict[str, Any], *, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        del payload
        self.idempotency_keys.append(idempotency_key)
        if len(self.idempotency_keys) <= self.failures:
            raise BridgeTransportError(
                self.code,
                "contrat DOM de la réponse non résolu",
                retryable=self.retryable,
                phase=self.phase,
                status_code=self.status_code,
                submission_request=self.submission_request,
                submission_state=self.submission_state,
                bridge_run_id=f"resp_failed_{len(self.idempotency_keys)}",
                bridge_status=self.bridge_status,
                verified_no_answer=self.verified_no_answer,
            )
        return {
            "id": "resp_ok",
            "status": "completed",
            "model": "chatgpt-web",
            "output_text": "answered",
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        }

    async def retrieve(self, response_id: str) -> dict[str, Any]:
        raise AssertionError("not used")


class FailingResponsesTransport:
    async def create(
        self, payload: dict[str, Any], *, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        del payload, idempotency_key
        raise BridgeTransportError(
            "bridge_auth_failed",
            "L'authentification auprès du bridge a échoué.",
            retryable=False,
            attempts=1,
            phase="generation",
        )

    async def retrieve(self, response_id: str) -> dict[str, Any]:
        del response_id
        raise AssertionError("not used")


class SubmissionAwareResponsesTransport:
    def __init__(self, *, submission_state: str) -> None:
        self.submission_state = submission_state
        self.calls = 0
        self.idempotency_keys: list[str | None] = []

    async def create(
        self, payload: dict[str, Any], *, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        del payload
        self.calls += 1
        self.idempotency_keys.append(idempotency_key)
        if self.calls == 1:
            raise BridgeTransportError(
                "bridge_ui_timeout",
                "bridge failure",
                retryable=True,
                attempts=1,
                phase="submission_confirmation",
                submission_state=self.submission_state,
                diagnostics={
                    "user_turns_before": 1,
                    "composer_text": "must not persist",
                },
            )
        return {
            "id": "resp_recovered",
            "status": "completed",
            "model": "chatgpt-web",
            "output_text": "recovered",
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        }

    async def retrieve(self, response_id: str) -> dict[str, Any]:
        del response_id
        raise AssertionError("not used")


class NoCallChatTransport:
    async def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        del payload
        raise AssertionError("Qwen transport should not be called")


class FixedChatTransport:
    async def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": "qwen-local",
            "model": str(payload["model"]),
            "choices": [{"message": {"content": "Traitement local"}}],
        }


class FailingChatTransport:
    def __init__(self) -> None:
        self.calls = 0

    async def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        del payload
        self.calls += 1
        raise ModelGatewayError("Qwen outcome is unknown")


class NeedsReviewAdapter:
    provider = ModelProvider.OPENAI
    backend = ModelBackend.CHATGPT_BRIDGE
    transport = ModelTransport.OPENAI_RESPONSES
    capabilities = ModelCapabilities(web_search=True, background=True, conversation=True)
    requested_model = "chatgpt-web"
    is_external = True

    def __init__(self) -> None:
        self.calls = 0

    async def invoke(
        self, request: Any, *, role: ModelRole, output_schema: Any = None
    ) -> AdapterResult:
        del request, role, output_schema
        self.calls += 1
        return AdapterResult(
            status=AdapterResultStatus.NEEDS_REVIEW,
            provider=self.provider,
            requested_model=self.requested_model,
            actual_model_version=self.requested_model,
            usage=ModelUsage(),
            metadata={
                "reason": "active_signal_stalled",
                "completion_signal": "streaming",
            },
        )

    async def resume(
        self, response_id: str, *, role: ModelRole, output_schema: Any = None
    ) -> AdapterResult:
        del response_id, role, output_schema
        raise AssertionError("not used")


def request(
    *,
    external_llm_allowed: bool,
    background: bool = False,
    routing_hint: ModelRoutingHint = ModelRoutingHint.WEB_RESEARCH,
    run_id: UUID | None = None,
    provider: ModelProvider | None = None,
    backend: ModelBackend | None = None,
    timeout_seconds: float | None = None,
) -> ModelRequest:
    return ModelRequest(
        text="Analyse token=super-secret /home/analyst/private/report.txt",
        prompt_template_id="research-monthly",
        prompt_template_version="1.0",
        evidence_pack_hash="e" * 64,
        external_llm_allowed=external_llm_allowed,
        routing_hint=routing_hint,
        metadata={
            "publisher": "example",
            "api_key": "must-disappear",
            "actor_id": "internal-user-id",
            "note": "Authorization: Bearer metadata-secret",
        },
        parameters={"reasoning": {"effort": "high"}},
        background=background,
        run_id=run_id,
        provider=provider,
        backend=backend,
        timeout_seconds=timeout_seconds,
    )


def gateway_with_transport(
    transport: ResponsesTransport,
) -> tuple[ModelGateway, InMemoryModelRunUnitOfWorkFactory, InMemoryModelOutputStore]:
    openai_research = OpenAIResearchAdapter(transport, model="chatgpt-web")
    openai_structured = OpenAIStructuredAdapter(transport, model="chatgpt-web")
    qwen = QwenAdapter(NoCallChatTransport(), model="Qwen3-32B", is_external=False)
    fake = FakeModelAdapter()
    model_uow = InMemoryModelRunUnitOfWorkFactory()
    output_store = InMemoryModelOutputStore()
    router = ModelRouter(
        openai_research=openai_research,
        openai_structured=openai_structured,
        qwen=qwen,
        fake=fake,
    )
    return ModelGateway(router, model_uow, output_store), model_uow, output_store


class SynchronizedModelOutputStore:
    """Hold duplicate adoptions until both have passed the unlocked precheck."""

    def __init__(self, inner: InMemoryModelOutputStore) -> None:
        self._inner = inner
        self._arrivals = 0
        self._both_arrived = asyncio.Event()
        self.store_calls = 0

    async def store(self, content: bytes, *, mime_type: str) -> str:
        self.store_calls += 1
        self._arrivals += 1
        if self._arrivals == 2:
            self._both_arrived.set()
        await asyncio.wait_for(self._both_arrived.wait(), timeout=1)
        return await self._inner.store(content, mime_type=mime_type)

    async def read(self, reference: str, *, max_bytes: int | None) -> bytes:
        return await self._inner.read(reference, max_bytes=max_bytes)


async def test_external_llm_policy_blocks_before_transport() -> None:
    transport = SequencedResponsesTransport([])
    gateway, model_uow, _ = gateway_with_transport(transport)

    with pytest.raises(ExternalModelBlockedError):
        await gateway.research(request(external_llm_allowed=False))

    assert transport.create_calls == 0
    run = next(iter(model_uow.state.values()))
    assert run.status is ModelRunStatus.BLOCKED
    assert run.error_code == "external_llm_blocked"


async def test_typed_bridge_error_details_are_persisted_safely() -> None:
    gateway, model_uow, _ = gateway_with_transport(FailingResponsesTransport())

    with pytest.raises(BridgeTransportError):
        await gateway.research(request(external_llm_allowed=True))

    run = next(iter(model_uow.state.values()))
    assert run.error_code == "bridge_auth_failed"
    assert run.error_details == {
        "provider": "openai_chatgpt_bridge",
        "phase": "generation",
        "diagnostic_code": "bridge_auth_failed",
        "retryable": False,
        "attempts": 1,
    }


async def test_bridge_rejects_locally_invalid_request_before_emission() -> None:
    emitted: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        emitted.append(request)
        return httpx.Response(200, json={})

    client = ChatGPTBridgeClient(
        "https://bridge.invalid",
        http_transport=httpx.MockTransport(handler),
    )

    with pytest.raises(BridgeTransportError) as caught:
        await client.create({"input": object()}, idempotency_key="synthetic-invalid-request")

    assert caught.value.submission_state == "pre_submission"
    assert caught.value.code == "bridge_request_invalid"
    assert emitted == []


async def test_bridge_unsupported_protocol_is_proven_pre_submission() -> None:
    client = ChatGPTBridgeClient("ftp://bridge.invalid")

    with pytest.raises(BridgeTransportError) as caught:
        await client.create({"input": "synthetic"}, idempotency_key="synthetic-unsupported-url")

    assert caught.value.submission_state == "pre_submission"
    assert caught.value.code == "bridge_unsupported_protocol"


async def test_coordinated_bridge_unsupported_protocol_is_pre_submission() -> None:
    transport_calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        transport_calls.append(request.method)
        raise httpx.UnsupportedProtocol("synthetic unsupported protocol", request=request)

    class UnsupportedProtocolCoordinator:
        calls = 0

        async def send_one(self, _authority: Any, prepared: Any, physical_transport: Any) -> Any:
            self.calls += 1
            try:
                await physical_transport.submit_once(
                    prepared.application_request,
                    lambda _request: None,
                )
            except httpx.UnsupportedProtocol:
                return Ambiguous(uuid4())
            raise AssertionError("unsupported protocol transport unexpectedly returned")

    coordinator = UnsupportedProtocolCoordinator()
    bridge_turn_id = uuid4()
    model_run_id = uuid4()
    authority = ExternalEffectAuthority(
        investigation_id=uuid4(),
        invocation_id=None,
        operation_key="synthetic-unsupported-bridge-url",
        reservation_amounts={"bridge_turns": 1},
        expected_envelope_version=1,
        approval_decision_id=uuid4(),
        invocation_arguments_sha256=None,
        bridge_turn_id=bridge_turn_id,
        model_run_id=model_run_id,
    )
    binding = BridgeExternalEffectBinding(
        authority=authority,
        family="bridge.investigation_turn.v1",
        provider_scope="bridge",
        normalizer_version="bridge.investigation_turn.v1",
        bridge_turn_id=bridge_turn_id,
        model_run_id=model_run_id,
        model_input_sha256="a" * 64,
        authorized_input_hash="b" * 64,
    )
    client = create_coordinated_http_responses_transport(
        "ftp://bridge.invalid/v1",
        api_key=None,
        coordinator=cast(Any, coordinator),
        http_transport=httpx.MockTransport(handler),
    )
    client._last_capabilities_check = asyncio.get_running_loop().time()

    with pytest.raises(BridgeTransportError) as caught:
        await client.create(
            {"input": "synthetic"},
            idempotency_key="synthetic-unsupported-bridge-url",
            bridge_external_effect_binding=binding,
        )

    assert caught.value.code == "bridge_unsupported_protocol"
    assert caught.value.submission_state == "pre_submission"
    assert coordinator.calls == 0
    assert transport_calls == []


async def test_bridge_transport_error_after_mock_request_emission_is_ambiguous() -> None:
    emitted: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        emitted.append(request)
        if request.method == "GET":
            return httpx.Response(404, json={"detail": "not found"}, request=request)
        raise httpx.ReadTimeout("synthetic response timeout", request=request)

    client = ChatGPTBridgeClient(
        "https://bridge.invalid",
        http_transport=httpx.MockTransport(handler),
    )

    with pytest.raises(BridgeTransportError) as caught:
        await client.create({"input": "synthetic"}, idempotency_key="synthetic-timeout")

    assert [request.method for request in emitted] == ["POST", "GET"]
    assert caught.value.submission_state == "external_state_unknown"


@pytest.mark.parametrize("status_code", [400, 500])
async def test_submission_phase_pre_submission_claim_is_read_only_reconciled(
    status_code: int,
) -> None:
    emitted: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        emitted.append(request)
        if request.method == "POST":
            return httpx.Response(
                status_code,
                json={
                    "detail": {
                        "code": "bridge_server_error",
                        "phase": "submission",
                        "submission_state": "pre_submission",
                    }
                },
                request=request,
            )
        return httpx.Response(404, json={"detail": "not found"}, request=request)

    client = ChatGPTBridgeClient(
        "https://bridge.invalid",
        http_transport=httpx.MockTransport(handler),
    )

    with pytest.raises(BridgeTransportError) as caught:
        await client.create({"input": "synthetic"}, idempotency_key="synthetic-server-error")

    assert [request.method for request in emitted] == ["POST", "GET"]
    assert caught.value.code == "bridge_server_error"
    assert caught.value.submission_state == "external_state_unknown"


@pytest.mark.parametrize(
    "reported_phase",
    [None, "preflight"],
    ids=["phase-omitted", "phase-does-not-match-local-request"],
)
async def test_bridge_server_error_after_post_is_reconciled(
    reported_phase: str | None,
) -> None:
    emitted: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        emitted.append(request)
        if request.method == "POST":
            detail = {
                "code": "bridge_server_error",
                "submission_state": "pre_submission",
            }
            if reported_phase is not None:
                detail["phase"] = reported_phase
            return httpx.Response(
                500,
                json={"detail": detail},
                request=request,
            )
        return httpx.Response(
            200,
            json={"id": "synthetic-bridge-run", "status": "running"},
            request=request,
        )

    run_id = uuid4()
    client = ChatGPTBridgeClient(
        "https://bridge.invalid",
        http_transport=httpx.MockTransport(handler),
    )
    client._last_capabilities_check = asyncio.get_running_loop().time()
    gateway, model_uow, _ = gateway_with_transport(client)

    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.research(request(external_llm_allowed=True, run_id=run_id))

    run = model_uow.state[run_id]
    assert [item.method for item in emitted] == ["POST", "GET"]
    assert sum(item.method == "POST" for item in emitted) == 1
    assert emitted[1].url.path == (f"/bridge/runs/{emitted[0].headers['x-idempotency-key']}")
    assert run.status is ModelRunStatus.NEEDS_REVIEW
    assert run.submission_state.value == "external_state_unknown"


async def test_first_submission_uses_attempt_one_bridge_identity() -> None:
    transport = SequencedResponsesTransport(
        [
            {
                "id": "resp_first",
                "status": "completed",
                "model": "chatgpt-web",
                "output_text": "first",
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            }
        ]
    )
    gateway, model_uow, _ = gateway_with_transport(transport)
    model_request = request(external_llm_allowed=True, run_id=uuid4())

    await gateway.research(model_request)

    assert model_request.run_id is not None
    run = model_uow.state[model_request.run_id]
    assert run.submission_attempt == 1
    assert transport.idempotency_keys == [f"{run.id}:a1"]


async def test_attempted_bridge_failure_is_reconciliation_only_and_keeps_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    transport = SubmissionAwareResponsesTransport(submission_state="submission_attempted")
    gateway, model_uow, _ = gateway_with_transport(transport)
    model_request = request(external_llm_allowed=True, run_id=uuid4())

    with pytest.raises(ModelSubmissionReconciliationRequiredError) as caught:
        await gateway.research(model_request)
    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.research(model_request)

    run = model_uow.state[model_request.run_id]
    assert transport.calls == 1
    assert caught.value.code == "model_submission_reconciliation_required"
    assert caught.value.retryable is False
    assert caught.value.phase == "reconciliation"
    assert run.status is ModelRunStatus.NEEDS_REVIEW
    assert run.error_code == "model_submission_reconciliation_required"
    assert run.submission_state.value == "external_state_unknown"
    assert run.submission_attempt == 1
    assert run.bridge_request_id == f"{run.id}:a1"
    request_key = run.bridge_request_id
    fingerprint = f"sha256:{hashlib.sha256(request_key.encode()).hexdigest()[:16]}"
    assert run.error_details == {
        "provider": "openai_chatgpt_bridge",
        "phase": "submission_confirmation",
        "diagnostic_code": "bridge_ui_timeout",
        "retryable": True,
        "attempts": 1,
        "submission_state": "submission_attempted",
        "bridge_request_id": fingerprint,
        "reconciliation_phase": "reconciliation",
        "bridge_diagnostics": {"user_turns_before": 1},
    }
    assert request_key not in str(run.error_details)
    assert run.error_message is not None
    assert request_key not in run.error_message
    assert request_key not in caplog.text
    assert fingerprint in str(run.error_details)


@pytest.mark.parametrize("remote_state", ["completed", "missing", "running"])
async def test_orphaned_turn_reconciliation_uses_read_only_get_without_second_post(
    remote_state: str,
) -> None:
    class ReadOnlyReconciliationTransport:
        def __init__(self) -> None:
            self.post_keys: list[str | None] = []
            self.get_keys: list[str] = []

        async def create(self, payload, *, idempotency_key=None, timeout_seconds=None):
            del payload, timeout_seconds
            self.post_keys.append(idempotency_key)
            raise BridgeTransportError(
                "bridge_server_error",
                "Bridge submission outcome is uncertain.",
                retryable=False,
                submission_state="submission_attempted",
            )

        async def retrieve(self, response_id):
            raise AssertionError("read-only reconciliation must use the Bridge run GET")

        async def reconcile_bridge_submission(self, idempotency_key: str):
            self.get_keys.append(idempotency_key)
            if remote_state == "missing":
                raise BridgeTransportError(
                    "bridge_run_not_found",
                    "Bridge run was not found.",
                    retryable=False,
                    phase="bridge_run_reconciliation",
                    status_code=404,
                )
            if remote_state == "running":
                return {
                    "id": "bridge-run-pending",
                    "status": "running",
                    "model": "chatgpt-web",
                }
            return {
                "id": "bridge-run-completed",
                "status": "completed",
                "model": "chatgpt-web",
                "output_text": "Recovered exact Bridge answer.",
            }

    transport = ReadOnlyReconciliationTransport()
    gateway, model_uow, _output_store = gateway_with_transport(transport)
    run_id = uuid4()
    model_request = request(external_llm_allowed=True, run_id=run_id)
    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.research(model_request)
    run = model_uow.state[run_id]

    class LocalConversationRecovery:
        _gateway = gateway

        async def reconcile_orphaned_investigation_turn(self, **_kwargs):
            return "needs_review"

        async def turn_content_by_idempotency_key(self, *_args, **_kwargs):
            return SimpleNamespace(
                turn=SimpleNamespace(model_run_id=run_id),
                output_text=None,
            )

    investigator = BridgeInvestigator(ModelConversationTurnTransport(LocalConversationRecovery()))
    reconcile_args = {
        "investigation_id": uuid4(),
        "turn_index": 2,
        "context_sha256": "a" * 64,
        "attempt": 0,
        "owner_job_terminal": True,
    }

    if remote_state == "missing":
        with pytest.raises(ValueError, match=r"404.*remains ambiguous"):
            await investigator.reconcile_orphaned_turn(**reconcile_args)
        assert model_uow.state[run_id].status is ModelRunStatus.NEEDS_REVIEW
        with pytest.raises(ModelSubmissionReconciliationRequiredError):
            await gateway.research(model_request)
    elif remote_state == "running":
        with pytest.raises(ValueError, match="still queued or running"):
            await investigator.reconcile_orphaned_turn(**reconcile_args)
        assert model_uow.state[run_id].status is ModelRunStatus.NEEDS_REVIEW
    else:
        disposition = await investigator.reconcile_orphaned_turn(**reconcile_args)
        assert disposition == "captured_output"
        recovered = model_uow.state[run_id]
        assert recovered.status is ModelRunStatus.SUCCEEDED
        assert recovered.output_references
        assert await gateway.read_output(recovered.output_references[0]) == (
            b"Recovered exact Bridge answer."
        )

    assert run.bridge_request_id is not None
    assert transport.post_keys == [run.bridge_request_id]
    assert transport.get_keys == [run.bridge_request_id]


async def test_restart_keeps_exact_bridge_request_identity_for_reconciliation() -> None:
    transport = SubmissionAwareResponsesTransport(submission_state="submission_attempted")
    gateway, model_uow, output_store = gateway_with_transport(transport)
    model_request = request(external_llm_allowed=True, run_id=uuid4())

    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.research(model_request)

    assert model_request.run_id is not None
    restarted_gateway = ModelGateway(gateway._router, model_uow, output_store)
    persisted = await restarted_gateway.get_run(model_request.run_id)

    assert persisted is not None
    assert persisted.bridge_request_id == f"{persisted.id}:a1"
    assert persisted.submission_state.value == "external_state_unknown"
    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await restarted_gateway.research(model_request)
    assert transport.calls == 1


@pytest.fixture
def no_bridge_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "cti_app.application.model_gateway._BRIDGE_TERMINAL_FAILURE_RETRY_DELAY_SECONDS", 0
    )


@pytest.mark.usefixtures("no_bridge_retry_delay")
@pytest.mark.parametrize("retryable", [True, False])
async def test_bridge_confirmed_terminal_failure_is_replayed_as_a_new_attempt(
    retryable: bool,
) -> None:
    transport = TerminalFailureThenSuccessTransport(
        failures=2, retryable=retryable, verified_no_answer=True
    )
    gateway, model_uow, _ = gateway_with_transport(transport)
    model_request = request(external_llm_allowed=True, run_id=uuid4())

    execution = await gateway.research(model_request)

    run = model_uow.state[model_request.run_id]
    assert execution.output_text == "answered"
    assert run.status is ModelRunStatus.SUCCEEDED
    assert run.submission_attempt == 3
    assert transport.idempotency_keys == [f"{run.id}:a1", f"{run.id}:a2", f"{run.id}:a3"]


@pytest.mark.usefixtures("no_bridge_retry_delay")
async def test_verified_terminal_failure_retries_are_bounded() -> None:
    transport = TerminalFailureThenSuccessTransport(failures=99, verified_no_answer=True)
    gateway, model_uow, _ = gateway_with_transport(transport)
    model_request = request(external_llm_allowed=True, run_id=uuid4())

    with pytest.raises(BridgeTransportError):
        await gateway.research(model_request)

    run = model_uow.state[model_request.run_id]
    assert len(transport.idempotency_keys) == 3
    assert run.status is ModelRunStatus.FAILED
    assert run.error_code == "bridge_server_error"
    assert run.submission_state.value == "verified_terminal_failure"
    assert run.submission_attempt == 3


@pytest.mark.usefixtures("no_bridge_retry_delay")
@pytest.mark.parametrize(
    ("retryable", "bridge_status"),
    [(True, None), (True, "running")],
)
async def test_unconfirmed_bridge_failure_is_never_replayed(
    retryable: bool, bridge_status: str | None
) -> None:
    transport = TerminalFailureThenSuccessTransport(
        failures=1, retryable=retryable, bridge_status=bridge_status
    )
    gateway, model_uow, _ = gateway_with_transport(transport)
    model_request = request(external_llm_allowed=True, run_id=uuid4())

    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.research(model_request)

    assert len(transport.idempotency_keys) == 1
    assert model_uow.state[model_request.run_id].status is ModelRunStatus.NEEDS_REVIEW


@pytest.mark.usefixtures("no_bridge_retry_delay")
async def test_failed_without_verified_no_answer_reconciles_without_retry() -> None:
    transport = TerminalFailureThenSuccessTransport(
        failures=1, bridge_status="failed", verified_no_answer=False
    )
    gateway, model_uow, _ = gateway_with_transport(transport)
    model_request = request(external_llm_allowed=True, run_id=uuid4())

    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.research(model_request)

    run = model_uow.state[model_request.run_id]
    assert len(transport.idempotency_keys) == 1
    assert run.status is ModelRunStatus.NEEDS_REVIEW
    assert run.submission_state.value == "external_state_unknown"
    assert run.error_details["diagnostic_code"] == "bridge_server_error"


async def test_capacity_failure_archiving_completed_output_keeps_reconciliation_boundary() -> None:
    class CapacityLimitedOutputStore:
        async def store(self, content: bytes, *, mime_type: str) -> str:
            del content, mime_type
            raise StorageCapacityLowError()

        async def read(self, reference: str, *, max_bytes: int | None) -> bytes:
            del reference, max_bytes
            raise AssertionError("output could not have been stored")

    transport = SequencedResponsesTransport(
        [
            {
                "id": "response-completed-before-archive-failure",
                "status": "completed",
                "model": "chatgpt-web",
                "output_text": "completed answer",
            }
        ]
    )
    gateway, model_uow, _ = gateway_with_transport(transport)
    gateway._output_store = CapacityLimitedOutputStore()
    model_request = request(external_llm_allowed=True, run_id=uuid4())

    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.research(model_request)

    run = model_uow.state[model_request.run_id]
    assert transport.create_calls == 1
    assert run.status is ModelRunStatus.NEEDS_REVIEW
    assert run.error_code == "model_submission_reconciliation_required"
    assert run.error_details["diagnostic_code"] == "storage_capacity_low"
    assert run.error_details["storage_diagnostic_code"] == "XMinioStorageFull"
    assert run.error_details["retryable"] is True

    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.research(model_request)
    assert transport.create_calls == 1


@pytest.mark.parametrize(
    ("phase", "status_code", "submission_request"),
    [
        ("submission", None, None),
        ("generation", 500, None),
        ("preflight", 500, True),
    ],
)
@pytest.mark.usefixtures("no_bridge_retry_delay")
async def test_bridge_pre_submission_server_error_from_submission_is_ambiguous(
    phase: str, status_code: int | None, submission_request: bool | None
) -> None:
    transport = TerminalFailureThenSuccessTransport(
        failures=1,
        bridge_status="failed",
        verified_no_answer=False,
        submission_state="pre_submission",
        phase=phase,
        status_code=status_code,
        submission_request=submission_request,
    )
    gateway, model_uow, _ = gateway_with_transport(transport)
    model_request = request(external_llm_allowed=True, run_id=uuid4())

    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.research(model_request)

    run = model_uow.state[model_request.run_id]
    assert len(transport.idempotency_keys) == 1
    assert run.status is ModelRunStatus.NEEDS_REVIEW
    assert run.submission_state.value == "external_state_unknown"


@pytest.mark.usefixtures("no_bridge_retry_delay")
async def test_conversation_unavailable_after_submission_is_not_terminally_replayed() -> None:
    transport = TerminalFailureThenSuccessTransport(
        failures=1,
        bridge_status="failed",
        verified_no_answer=True,
        code="conversation_unavailable",
        submission_state="post_submission",
    )
    gateway, model_uow, _ = gateway_with_transport(transport)
    model_request = request(external_llm_allowed=True, run_id=uuid4())

    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.research(model_request)

    run = model_uow.state[model_request.run_id]
    assert len(transport.idempotency_keys) == 1
    assert run.status is ModelRunStatus.NEEDS_REVIEW


@pytest.mark.parametrize(
    "diagnostic_code",
    [
        "bridge_ambiguous_response_roots",
        "bridge_tab_closed",
        "bridge_extension_disconnected",
    ],
)
async def test_bridge_cause_code_is_persisted_on_reconciliation(
    diagnostic_code: str,
) -> None:
    class FailureTransport:
        async def create(
            self, payload: dict[str, Any], *, idempotency_key: str | None = None
        ) -> dict[str, Any]:
            del payload, idempotency_key
            raise BridgeTransportError(
                diagnostic_code,
                "bridge cause",
                retryable=False,
                submission_state="post_submission",
            )

        async def retrieve(self, response_id: str) -> dict[str, Any]:
            del response_id
            raise AssertionError("not used")

    gateway, model_uow, _ = gateway_with_transport(FailureTransport())
    model_request = request(external_llm_allowed=True, run_id=uuid4())

    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.research(model_request)

    run = model_uow.state[model_request.run_id]
    assert run.error_details["diagnostic_code"] == diagnostic_code
    assert run.submission_state.value == "external_state_unknown"


async def test_proven_pre_submission_bridge_failure_can_be_explicitly_retried() -> None:
    transport = SubmissionAwareResponsesTransport(submission_state="pre_submission")
    gateway, model_uow, _ = gateway_with_transport(transport)
    model_request = request(external_llm_allowed=True, run_id=uuid4())

    with pytest.raises(BridgeTransportError):
        await gateway.research(model_request)

    run = model_uow.state[model_request.run_id]
    assert run.submission_state.value == "not_submitted"
    assert run.submission_attempt == 1
    assert transport.idempotency_keys == [f"{run.id}:a1"]

    replay = request(
        external_llm_allowed=True,
        run_id=model_request.run_id,
    )
    replay = replace(replay, allow_failed_resubmit=True)
    execution = await gateway.research(replay)

    assert execution.output_text == "recovered"
    assert transport.calls == 2
    assert execution.run.submission_attempt == 2
    assert transport.idempotency_keys == [f"{run.id}:a1", f"{run.id}:a2"]


async def test_new_model_run_can_continue_the_bridge_attempt_suffix() -> None:
    transport = SequencedResponsesTransport(
        [
            {
                "id": "resp_attempt_two",
                "status": "completed",
                "output_text": "answered",
            }
        ]
    )
    gateway, model_uow, _ = gateway_with_transport(transport)
    model_run_id = uuid4()
    model_request = replace(
        request(external_llm_allowed=True, run_id=model_run_id),
        submission_attempt_offset=1,
    )

    execution = await gateway.research(model_request)

    assert execution.output_text == "answered"
    assert execution.run.submission_attempt == 2
    assert execution.run.bridge_request_id == f"{model_run_id}:a2"
    assert transport.idempotency_keys == [f"{model_run_id}:a2"]
    assert model_uow.state[model_run_id].submission_attempt == 2


async def test_qwen_trusted_gateway_runs_when_external_llm_is_forbidden() -> None:
    qwen = QwenAdapter(FixedChatTransport(), model="Qwen3-32B", is_external=False)
    model_uow = InMemoryModelRunUnitOfWorkFactory()
    router = ModelRouter(
        openai_research=FakeModelAdapter(),
        openai_structured=FakeModelAdapter(),
        qwen=qwen,
        fake=FakeModelAdapter(),
    )
    gateway = ModelGateway(router, model_uow, InMemoryModelOutputStore())

    execution = await gateway.draft(
        request(
            external_llm_allowed=False,
            routing_hint=ModelRoutingHint.STANDARD_DRAFT,
            provider=ModelProvider.QWEN,
        )
    )

    assert execution.run.provider is ModelProvider.QWEN
    assert execution.run.status is ModelRunStatus.SUCCEEDED
    assert execution.output_text == "Traitement local"


def test_sanitizer_removes_secrets_paths_and_internal_metadata() -> None:
    cleaned = sanitize_model_request(request(external_llm_allowed=True))

    assert "super-secret" not in cleaned.text
    assert "/home/analyst" not in cleaned.text
    assert cleaned.metadata == {
        "publisher": "example",
        "note": "Authorization: [REDACTED]",
    }
    assert "metadata-secret" not in str(cleaned.metadata)
    assert len(cleaned.authorized_input_hash) == 64


def test_attachment_identity_is_hash_bound_and_bytes_stay_out_of_metadata() -> None:
    content = b"verified image bytes"
    attachment = ModelAttachment(
        element_key="figure_001",
        mime_type="image/png",
        byte_length=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        content=content,
    )
    base = request(external_llm_allowed=True, backend=ModelBackend.FAKE)
    first = sanitize_model_request(replace(base, attachments=(attachment,)))
    replay = sanitize_model_request(replace(base, attachments=(attachment,)))
    changed_content = b"changed image bytes"
    changed_attachment = ModelAttachment(
        element_key="figure_001",
        mime_type="image/png",
        byte_length=len(changed_content),
        sha256=hashlib.sha256(changed_content).hexdigest(),
        content=changed_content,
    )
    changed = sanitize_model_request(replace(base, attachments=(changed_attachment,)))

    assert first.authorized_input_hash == replay.authorized_input_hash
    assert first.authorized_input_hash != changed.authorized_input_hash
    assert first.attachments == (attachment,)
    assert content not in repr(first.metadata).encode()
    assert content not in repr(first.parameters).encode()


async def test_attachment_reaches_only_an_adapter_that_declares_support() -> None:
    content = b"verified image bytes"
    attachment = ModelAttachment(
        element_key="figure_001",
        mime_type="image/webp",
        byte_length=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        content=content,
    )
    adapter = FakeModelAdapter()
    adapter.capabilities = replace(adapter.capabilities, attachments=True)
    gateway = ModelGateway(
        ModelRouter(
            openai_research=adapter,
            openai_structured=adapter,
            qwen=adapter,
            fake=adapter,
        ),
        InMemoryModelRunUnitOfWorkFactory(),
        InMemoryModelOutputStore(),
    )

    await gateway.research(
        replace(
            request(external_llm_allowed=True, backend=ModelBackend.FAKE),
            attachments=(attachment,),
        )
    )

    assert len(adapter.calls) == 1
    assert adapter.calls[0].attachments == (attachment,)
    assert adapter.calls[0].attachments[0].content == content


async def test_attachment_is_rejected_before_a_text_only_adapter_is_called() -> None:
    content = b"verified image bytes"
    attachment = ModelAttachment(
        element_key="figure_001",
        mime_type="image/gif",
        byte_length=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        content=content,
    )
    adapter = FakeModelAdapter()
    model_uow = InMemoryModelRunUnitOfWorkFactory()
    gateway = ModelGateway(
        ModelRouter(
            openai_research=adapter,
            openai_structured=adapter,
            qwen=adapter,
            fake=adapter,
        ),
        model_uow,
        InMemoryModelOutputStore(),
    )

    with pytest.raises(ModelCapabilityError) as caught:
        await gateway.research(
            replace(
                request(external_llm_allowed=True, backend=ModelBackend.FAKE),
                attachments=(attachment,),
            )
        )

    assert caught.value.code == "model_capability_unsupported"
    assert caught.value.capability == "attachments"
    assert adapter.calls == []
    assert model_uow.state == {}


async def test_attachment_bytes_are_rehashed_before_supported_adapter_invocation() -> None:
    content = b"verified image bytes"
    attachment = ModelAttachment(
        element_key="figure_001",
        mime_type="image/png",
        byte_length=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        content=content,
    )
    adapter = FakeModelAdapter()
    adapter.capabilities = replace(adapter.capabilities, attachments=True)
    model_uow = InMemoryModelRunUnitOfWorkFactory()
    gateway = ModelGateway(
        ModelRouter(
            openai_research=adapter,
            openai_structured=adapter,
            qwen=adapter,
            fake=adapter,
        ),
        model_uow,
        InMemoryModelOutputStore(),
    )
    model_request = replace(
        request(external_llm_allowed=True, backend=ModelBackend.FAKE),
        attachments=(attachment,),
    )
    object.__setattr__(attachment, "content", b"tampered image bytes")

    with pytest.raises(ModelAttachmentIntegrityError) as caught:
        await gateway.research(model_request)

    assert caught.value.code == "model_attachment_integrity_failed"
    assert adapter.calls == []
    assert model_uow.state == {}


def test_router_uses_bridge_chat_only_for_nonempty_drafting_attachments() -> None:
    content = b"verified image bytes"
    attachment = ModelAttachment(
        element_key="figure_001",
        mime_type="image/png",
        byte_length=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        content=content,
    )
    bridge = ChatGPTBridgeClient("http://bridge.test/v1")
    bridge_responses = OpenAIResearchAdapter(bridge, model="chatgpt-web")
    bridge_drafting = OpenAIResearchAdapter(bridge, model="drafting-model")
    bridge_attachments = OpenAIBridgeAttachmentAdapter(bridge, model="drafting-model")
    qwen = QwenAdapter(NoCallChatTransport(), model="Qwen3-32B", is_external=False)
    fake = FakeModelAdapter()
    router = ModelRouter(
        openai_research=bridge_responses,
        openai_structured=OpenAIStructuredAdapter(bridge, model="chatgpt-web"),
        openai_drafting=bridge_drafting,
        openai_attachments=bridge_attachments,
        qwen=qwen,
        fake=fake,
    )
    text_request = request(external_llm_allowed=True)
    image_request = replace(text_request, attachments=(attachment,))
    non_bridge_image_request = replace(image_request, backend=ModelBackend.QWEN)

    assert router.select(image_request, ModelRole.DRAFTING) is bridge_attachments
    assert router.select(text_request, ModelRole.DRAFTING) is bridge_drafting
    assert router.select(non_bridge_image_request, ModelRole.DRAFTING) is qwen
    assert bridge_attachments.capabilities.attachments is True
    assert bridge_drafting.capabilities.attachments is False
    assert router.select(image_request, ModelRole.DRAFTING).transport is (
        ModelTransport.OPENAI_CHAT_COMPLETIONS
    )


async def test_bridge_attachment_timeout_needs_review_without_repost_or_reconcile() -> None:
    content = b"verified image bytes"
    attachment = ModelAttachment(
        element_key="figure_001",
        mime_type="image/png",
        byte_length=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        content=content,
    )
    requests: list[httpx.Request] = []

    async def handler(http_request: httpx.Request) -> httpx.Response:
        requests.append(http_request)
        if http_request.url.path == "/v1/bridge/capabilities":
            return httpx.Response(200, json={"transport": "chatgpt_web_ui"})
        if http_request.url.path == "/v1/chat/completions":
            raise httpx.ReadTimeout("response timed out after send", request=http_request)
        raise AssertionError(f"Unexpected Bridge request path: {http_request.url.path}")

    bridge = ChatGPTBridgeClient(
        "http://bridge.test/v1", http_transport=httpx.MockTransport(handler)
    )
    model_uow = InMemoryModelRunUnitOfWorkFactory()
    gateway = ModelGateway(
        ModelRouter(
            openai_research=OpenAIResearchAdapter(bridge, model="chatgpt-web"),
            openai_structured=OpenAIStructuredAdapter(bridge, model="chatgpt-web"),
            openai_drafting=OpenAIResearchAdapter(bridge, model="drafting-model"),
            openai_attachments=OpenAIBridgeAttachmentAdapter(bridge, model="drafting-model"),
            qwen=QwenAdapter(NoCallChatTransport(), model="Qwen3-32B", is_external=False),
            fake=FakeModelAdapter(),
        ),
        model_uow,
        InMemoryModelOutputStore(),
    )

    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.draft(
            replace(
                request(external_llm_allowed=True, backend=ModelBackend.CHATGPT_BRIDGE),
                attachments=(attachment,),
            )
        )

    assert [item.url.path for item in requests].count("/v1/chat/completions") == 1
    assert "/v1/responses" not in [item.url.path for item in requests]
    assert "/v1/bridge/runs/" not in [item.url.path for item in requests]
    assert len(model_uow.state) == 1
    run = next(iter(model_uow.state.values()))
    assert run.status is ModelRunStatus.NEEDS_REVIEW
    assert run.submission_state.value == "external_state_unknown"
    assert run.transport is ModelTransport.OPENAI_CHAT_COMPLETIONS


async def test_bridge_attachment_terminal_failure_is_not_automatically_retried() -> None:
    content = b"verified image bytes"
    attachment = ModelAttachment(
        element_key="figure_001",
        mime_type="image/png",
        byte_length=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        content=content,
    )
    requests: list[httpx.Request] = []

    async def handler(http_request: httpx.Request) -> httpx.Response:
        requests.append(http_request)
        if http_request.url.path == "/v1/bridge/capabilities":
            return httpx.Response(200, json={"transport": "chatgpt_web_ui"})
        if http_request.url.path == "/v1/chat/completions":
            if sum(item.url.path == "/v1/chat/completions" for item in requests) == 1:
                return httpx.Response(
                    502,
                    json={
                        "detail": {
                            "code": "bridge_ui_timeout",
                            "status": "failed",
                            "id": "run_image_terminal",
                            "verified_no_answer": True,
                            "submission_state": "post_submission",
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "id": "unexpected_retry",
                    "choices": [{"message": {"content": "must not retry"}}],
                },
            )
        raise AssertionError(f"Unexpected Bridge request path: {http_request.url.path}")

    bridge = ChatGPTBridgeClient(
        "http://bridge.test/v1", http_transport=httpx.MockTransport(handler)
    )
    model_uow = InMemoryModelRunUnitOfWorkFactory()
    gateway = ModelGateway(
        ModelRouter(
            openai_research=OpenAIResearchAdapter(bridge, model="chatgpt-web"),
            openai_structured=OpenAIStructuredAdapter(bridge, model="chatgpt-web"),
            openai_drafting=OpenAIResearchAdapter(bridge, model="drafting-model"),
            openai_attachments=OpenAIBridgeAttachmentAdapter(bridge, model="drafting-model"),
            qwen=QwenAdapter(NoCallChatTransport(), model="Qwen3-32B", is_external=False),
            fake=FakeModelAdapter(),
        ),
        model_uow,
        InMemoryModelOutputStore(),
    )

    with pytest.raises(BridgeTransportError):
        await gateway.draft(
            replace(
                request(external_llm_allowed=True, backend=ModelBackend.CHATGPT_BRIDGE),
                attachments=(attachment,),
            )
        )

    chat_requests = [item for item in requests if item.url.path == "/v1/chat/completions"]
    assert len(chat_requests) == 1
    assert "/v1/responses" not in [item.url.path for item in requests]
    assert "/v1/bridge/runs/run_image_terminal" not in [item.url.path for item in requests]
    run = next(iter(model_uow.state.values()))
    assert run.status is ModelRunStatus.FAILED
    assert run.submission_attempt == 1
    assert run.response_id == "run_image_terminal"


def test_router_sends_bulk_and_premium_drafting_to_the_bridge() -> None:
    transport = SequencedResponsesTransport([])
    gateway, _, _ = gateway_with_transport(transport)
    router = gateway._router

    bulk = request(
        external_llm_allowed=False,
        routing_hint=ModelRoutingHint.BULK_EXTRACTION,
    )
    premium = request(
        external_llm_allowed=True,
        routing_hint=ModelRoutingHint.PREMIUM_SYNTHESIS,
    )
    discovery_merge = request(
        external_llm_allowed=True,
        routing_hint=ModelRoutingHint.DISCOVERY_MERGE,
    )

    assert router.select(bulk, ModelRole.STRUCTURED_EXTRACTION).provider is ModelProvider.OPENAI
    assert router.select(premium, ModelRole.DRAFTING).provider is ModelProvider.OPENAI
    assert router.select(discovery_merge, ModelRole.DRAFTING).provider is ModelProvider.OPENAI


async def test_gemini_route_persists_provider_backend_and_transport() -> None:
    gemini = OpenAICompatibleChatAdapter(
        FixedChatTransport(),
        provider=ModelProvider.GEMINI,
        backend=ModelBackend.GEMINI_WEBAI,
        model="gemini-3-flash",
        is_external=True,
    )
    router = ModelRouter(
        openai_research=FakeModelAdapter(),
        openai_structured=FakeModelAdapter(),
        qwen=FakeModelAdapter(),
        gemini=gemini,
        fake=FakeModelAdapter(),
    )
    gateway = ModelGateway(router, InMemoryModelRunUnitOfWorkFactory(), InMemoryModelOutputStore())

    execution = await gateway.draft(
        request(
            external_llm_allowed=True,
            routing_hint=ModelRoutingHint.PREMIUM_SYNTHESIS,
            backend=ModelBackend.GEMINI_WEBAI,
        )
    )

    assert execution.run.provider is ModelProvider.GEMINI
    assert execution.run.backend is ModelBackend.GEMINI_WEBAI
    assert execution.run.transport is ModelTransport.OPENAI_CHAT_COMPLETIONS


async def test_gemini_rejects_unsupported_capabilities_before_transport() -> None:
    transport = NoCallChatTransport()
    gemini = OpenAICompatibleChatAdapter(
        transport,
        provider=ModelProvider.GEMINI,
        backend=ModelBackend.GEMINI_WEBAI,
        model="gemini-3-flash",
        is_external=True,
    )
    gateway = ModelGateway(
        ModelRouter(
            openai_research=FakeModelAdapter(),
            openai_structured=FakeModelAdapter(),
            qwen=FakeModelAdapter(),
            gemini=gemini,
            fake=FakeModelAdapter(),
        ),
        InMemoryModelRunUnitOfWorkFactory(),
        InMemoryModelOutputStore(),
    )

    with pytest.raises(ModelGatewayError, match="web_search"):
        await gateway.research(
            replace(
                request(
                    external_llm_allowed=True,
                    backend=ModelBackend.GEMINI_WEBAI,
                ),
                web_search=True,
            )
        )


def test_binary_values_are_rejected_by_typed_request() -> None:
    with pytest.raises(BinaryModelInputError):
        ModelRequest(
            text="payload",
            prompt_template_id="binary",
            prompt_template_version="1",
            evidence_pack_hash="f" * 64,
            external_llm_allowed=False,
            routing_hint=ModelRoutingHint.BULK_EXTRACTION,
            metadata={"payload": b"MZ"},
        )


async def test_succeeded_run_reloads_persisted_output_without_network_call() -> None:
    fake = FakeModelAdapter()
    model_uow = InMemoryModelRunUnitOfWorkFactory()
    gateway = ModelGateway(
        ModelRouter(
            openai_research=FakeModelAdapter(),
            openai_structured=FakeModelAdapter(),
            qwen=FakeModelAdapter(),
            fake=fake,
        ),
        model_uow,
        InMemoryModelOutputStore(),
    )
    run_id = uuid4()
    model_request = request(
        external_llm_allowed=False,
        routing_hint=ModelRoutingHint.STANDARD_DRAFT,
        provider=ModelProvider.FAKE,
        run_id=run_id,
    )

    first = await gateway.draft(model_request)
    second = await gateway.draft(model_request)

    assert first.run.id == second.run.id == run_id
    assert second.output_text == first.output_text
    assert len(fake.calls) == 1
    assert second.run.submission_attempt == 1
    assert second.metadata["checkpoint"] == "hit"


async def test_bridge_persisted_output_read_does_not_use_the_configured_size_cap() -> None:
    output = "Bridge consultation text " * 20
    output_store = InMemoryModelOutputStore()
    reference = await output_store.store(output.encode("utf-8"), mime_type="text/plain")
    fake = FakeModelAdapter()
    gateway = ModelGateway(
        ModelRouter(
            openai_research=FakeModelAdapter(),
            openai_structured=FakeModelAdapter(),
            qwen=FakeModelAdapter(),
            fake=fake,
        ),
        InMemoryModelRunUnitOfWorkFactory(),
        output_store,
        model_output_max_bytes=8,
    )
    run = ModelRun(
        provider=ModelProvider.OPENAI,
        model_role=ModelRole.RESEARCH,
        requested_model="chatgpt-web",
        prompt_template_id="bridge-consultation",
        prompt_template_version="1",
        authorized_input_hash="a" * 64,
        evidence_pack_hash="b" * 64,
        parameters={},
        backend=ModelBackend.CHATGPT_BRIDGE,
        status=ModelRunStatus.SUCCEEDED,
        output_references=(reference,),
        raw_output_reference=reference,
    )

    execution = await gateway._persisted_execution(run, output_schema=None)

    assert execution.output_text == output
    assert len(output.encode("utf-8")) > 8
    assert fake.calls == []


async def test_non_bridge_adapters_still_receive_a_per_attempt_request_id() -> None:
    # The OpenAI Responses adapter sends it as its idempotency key; only the
    # bridge identity is persisted, but every backend must get a stable key.
    fake = FakeModelAdapter()
    model_uow = InMemoryModelRunUnitOfWorkFactory()
    gateway = ModelGateway(
        ModelRouter(
            openai_research=FakeModelAdapter(),
            openai_structured=FakeModelAdapter(),
            qwen=FakeModelAdapter(),
            fake=fake,
        ),
        model_uow,
        InMemoryModelOutputStore(),
    )
    run_id = uuid4()

    execution = await gateway.draft(
        request(
            external_llm_allowed=False,
            routing_hint=ModelRoutingHint.STANDARD_DRAFT,
            provider=ModelProvider.FAKE,
            run_id=run_id,
        )
    )

    assert fake.calls[0].request_id == f"{run_id}:a1"
    assert execution.run.bridge_request_id is None


async def test_needs_review_run_is_never_resubmitted() -> None:
    adapter = NeedsReviewAdapter()
    gateway = ModelGateway(
        ModelRouter(
            openai_research=adapter,
            openai_structured=adapter,
            qwen=FakeModelAdapter(),
            fake=FakeModelAdapter(),
        ),
        InMemoryModelRunUnitOfWorkFactory(),
        InMemoryModelOutputStore(),
    )
    model_request = request(external_llm_allowed=True, run_id=uuid4())

    first = await gateway.research(model_request)
    with pytest.raises(ModelGatewayError, match="reconciliation"):
        await gateway.research(model_request)

    assert first.run.status is ModelRunStatus.NEEDS_REVIEW
    assert first.run.error_code == "active_signal_stalled"
    assert first.run.error_message == ("ChatGPT s'est arrêté sans produire de réponse finale.")
    assert first.run.error_details == first.metadata
    assert first.metadata["reason"] == "active_signal_stalled"
    assert first.output_text is None
    assert adapter.calls == 1


async def test_running_not_submitted_run_is_claimed_exactly_once() -> None:
    """Regression for P23.6: ModelConversationService pre-persists the ModelRun
    (RUNNING/NOT_SUBMITTED) before ever calling the gateway, so this must be a
    legitimate first submission rather than a rejected replay."""
    fake = FakeModelAdapter()
    model_uow = InMemoryModelRunUnitOfWorkFactory()
    gateway = ModelGateway(
        ModelRouter(
            openai_research=FakeModelAdapter(),
            openai_structured=FakeModelAdapter(),
            qwen=FakeModelAdapter(),
            fake=fake,
        ),
        model_uow,
        InMemoryModelOutputStore(),
    )
    model_request = request(
        external_llm_allowed=False,
        routing_hint=ModelRoutingHint.STANDARD_DRAFT,
        provider=ModelProvider.FAKE,
        run_id=uuid4(),
    )
    assert model_request.run_id is not None
    pre_persisted = gateway.build_run(model_request, ModelRole.DRAFTING)
    assert pre_persisted.status is ModelRunStatus.RUNNING
    assert pre_persisted.submission_state.value == "not_submitted"
    model_uow.state[pre_persisted.id] = pre_persisted

    execution = await gateway.draft(model_request)

    assert execution.run.status is ModelRunStatus.SUCCEEDED
    assert len(fake.calls) == 1

    # Replaying the same call now hits the persisted checkpoint, not the adapter.
    replay = await gateway.draft(model_request)
    assert replay.run.status is ModelRunStatus.SUCCEEDED
    assert len(fake.calls) == 1


async def test_running_external_state_unknown_run_is_never_resubmitted() -> None:
    """A run that made it past the initial-submission claim is a possible
    duplicate-in-flight and must never be reposted."""
    fake = FakeModelAdapter()
    model_uow = InMemoryModelRunUnitOfWorkFactory()
    gateway = ModelGateway(
        ModelRouter(
            openai_research=FakeModelAdapter(),
            openai_structured=FakeModelAdapter(),
            qwen=FakeModelAdapter(),
            fake=fake,
        ),
        model_uow,
        InMemoryModelOutputStore(),
    )
    model_request = request(
        external_llm_allowed=False,
        routing_hint=ModelRoutingHint.STANDARD_DRAFT,
        provider=ModelProvider.FAKE,
        run_id=uuid4(),
    )
    assert model_request.run_id is not None
    pre_persisted = gateway.build_run(model_request, ModelRole.DRAFTING)
    pre_persisted.begin_submission_attempt()
    assert pre_persisted.submission_state.value == "external_state_unknown"
    model_uow.state[pre_persisted.id] = pre_persisted

    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.draft(model_request)

    assert len(fake.calls) == 0
    assert model_uow.state[pre_persisted.id].status is ModelRunStatus.NEEDS_REVIEW
    assert model_uow.state[pre_persisted.id].submission_attempt == 1


async def test_qwen_unknown_failure_is_not_resubmitted() -> None:
    transport = FailingChatTransport()
    model_uow = InMemoryModelRunUnitOfWorkFactory()
    gateway = ModelGateway(
        ModelRouter(
            openai_research=FakeModelAdapter(),
            openai_structured=FakeModelAdapter(),
            qwen=QwenAdapter(transport, model="Qwen3-32B", is_external=False),
            fake=FakeModelAdapter(),
        ),
        model_uow,
        InMemoryModelOutputStore(),
    )
    model_request = request(
        external_llm_allowed=False,
        routing_hint=ModelRoutingHint.STANDARD_DRAFT,
        provider=ModelProvider.QWEN,
        run_id=uuid4(),
    )
    assert model_request.run_id is not None

    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.draft(model_request)
    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.draft(model_request)

    run = model_uow.state[model_request.run_id]
    assert run.status is ModelRunStatus.NEEDS_REVIEW
    assert run.error_code == "model_submission_reconciliation_required"
    assert run.submission_state.value == "external_state_unknown"
    assert run.submission_attempt == 1
    assert transport.calls == 1


async def test_bridge_recovery_output_is_adopted_and_reused() -> None:
    gateway, model_uow, _ = gateway_with_transport(FailingResponsesTransport())
    model_request = request(external_llm_allowed=True, run_id=uuid4())
    assert model_request.run_id is not None

    with pytest.raises(BridgeTransportError):
        await gateway.research(model_request)
    recovered = await gateway.adopt_recovery_output(
        model_request.run_id,
        b"Recovered bridge answer",
        provenance="visible_recovery",
        actor_id="reviewer",
    )
    execution = await gateway.research(model_request)

    assert recovered.status is ModelRunStatus.SUCCEEDED
    assert execution.output_text == "Recovered bridge answer"
    assert model_uow.state[model_request.run_id].status is ModelRunStatus.SUCCEEDED


async def test_concurrent_duplicate_bridge_recovery_adoption_is_idempotent() -> None:
    transport = SequencedResponsesTransport([])
    gateway, model_uow, output_store = gateway_with_transport(transport)
    synchronized_store = SynchronizedModelOutputStore(output_store)
    gateway._output_store = synchronized_store
    model_request = request(external_llm_allowed=True, run_id=uuid4())
    run = gateway.build_run(model_request, ModelRole.RESEARCH)
    run.begin_submission_attempt(bridge_request_id=f"{run.id}:a1")
    run.require_review(
        "model_submission_reconciliation_required",
        "Bridge submission outcome is unknown.",
        response_id="bridge-response-1",
    )
    model_uow.state[run.id] = run
    content = b"Recovered bridge answer"
    digest = hashlib.sha256(content).hexdigest()

    first, second = await asyncio.gather(
        gateway.adopt_recovery_output(
            run.id,
            content,
            provenance="visible_recovery",
            actor_id="reviewer",
            bridge_response_id="bridge-response-1",
        ),
        gateway.adopt_recovery_output(
            run.id,
            content,
            provenance="visible_recovery",
            actor_id="reviewer",
            bridge_response_id="bridge-response-1",
        ),
    )

    persisted = model_uow.state[run.id]
    assert first.raw_output_sha256 == second.raw_output_sha256 == digest
    assert first.raw_output_reference == second.raw_output_reference
    assert first.response_id == second.response_id == "bridge-response-1"
    assert first.error_details is not None
    assert second.error_details is not None
    assert first.error_details["recovery"]["provenance"] == "visible_recovery"
    assert second.error_details["recovery"]["provenance"] == "visible_recovery"
    assert persisted.raw_output_sha256 == digest
    assert persisted.response_id == "bridge-response-1"
    assert len(persisted.output_references) == 1
    assert synchronized_store.store_calls == 2
    assert len(output_store.objects) == 1
    assert transport.create_calls == 0
    assert transport.retrieve_calls == 0


async def test_recovery_adoption_rechecks_operator_abandonment_under_row_lock() -> None:
    transport = SequencedResponsesTransport([])
    gateway, model_uow, output_store = gateway_with_transport(transport)
    model_request = request(external_llm_allowed=True, run_id=uuid4())
    run = gateway.build_run(model_request, ModelRole.RESEARCH)
    run.begin_submission_attempt(bridge_request_id=f"{run.id}:a1")
    run.require_review(
        "model_submission_reconciliation_required",
        "Bridge submission outcome is unknown.",
        response_id="bridge-response-1",
    )
    model_uow.state[run.id] = run

    class _Rejections:
        def __init__(self) -> None:
            self.items: list[Any] = []

        async def append(self, item: object) -> None:
            self.items.append(item)

        async def list_for_run(self, run_id: UUID) -> list[object]:
            del run_id
            return list(self.items)

    rejections = _Rejections()
    unit_of_work = gateway._uow_factory

    def tracked_unit_of_work():
        uow = unit_of_work()
        uow.model_output_rejections = rejections
        return uow

    gateway._uow_factory = tracked_unit_of_work  # type: ignore[assignment]

    class _DeclareLostDuringStore:
        async def store(self, content: bytes, *, mime_type: str) -> str:
            model_uow.state[run.id].abandon_uncertain_submission(
                actor_id="analyst", reason="operator confirmed lost"
            )
            return await output_store.store(content, mime_type=mime_type)

        async def read(self, reference: str, *, max_bytes: int | None) -> bytes:
            return await output_store.read(reference, max_bytes=max_bytes)

    gateway._output_store = _DeclareLostDuringStore()  # type: ignore[assignment]
    content = b"Late recovered bridge answer"

    with pytest.raises(ModelGatewayError, match=r"declared.*lost") as error:
        await gateway.adopt_recovery_output(
            run.id,
            content,
            provenance="visible_recovery",
            actor_id="analyst",
            bridge_response_id="bridge-response-1",
        )

    persisted = model_uow.state[run.id]
    assert error.value.code == "model_recovery_discarded_after_operator_abandonment"
    assert persisted.status is ModelRunStatus.FAILED
    assert persisted.error_code == "operator_abandoned"
    assert persisted.raw_output_reference is None
    assert persisted.raw_output_sha256 is None
    assert len(rejections.items) == 1
    rejection = rejections.items[0]
    assert rejection.error_type == "operator_abandoned_late_recovery"
    assert rejection.value_sha256 == hashlib.sha256(content).hexdigest()
    stored_digest = rejection.raw_output_reference.rsplit("/", maxsplit=1)[-1]
    assert output_store.objects[stored_digest] == content
    assert transport.create_calls == 0
    assert transport.retrieve_calls == 0


async def test_recovery_after_declared_lost_records_one_deduplicated_rejection() -> None:
    gateway, model_uow, output_store = gateway_with_transport(SequencedResponsesTransport([]))
    model_request = request(external_llm_allowed=True, run_id=uuid4())
    run = gateway.build_run(model_request, ModelRole.RESEARCH)
    run.begin_submission_attempt(bridge_request_id=f"{run.id}:a1")
    run.require_review(
        "model_submission_reconciliation_required",
        "Bridge submission outcome is unknown.",
        response_id="bridge-response-1",
    )
    run.abandon_uncertain_submission(actor_id="analyst", reason="operator confirmed lost")
    model_uow.state[run.id] = run

    class _Rejections:
        def __init__(self) -> None:
            self.items: list[Any] = []

        async def append(self, item: object) -> None:
            self.items.append(item)

        async def list_for_run(self, run_id: UUID) -> list[object]:
            return [item for item in self.items if item.model_run_id == run_id]

    rejections = _Rejections()
    unit_of_work = gateway._uow_factory

    def tracked_unit_of_work():
        uow = unit_of_work()
        uow.model_output_rejections = rejections
        return uow

    gateway._uow_factory = tracked_unit_of_work  # type: ignore[assignment]
    content = b"Late recovered bridge answer"
    digest = hashlib.sha256(content).hexdigest()

    for _ in range(2):
        with pytest.raises(ModelRecoveryDiscardedError):
            await gateway.adopt_recovery_output(
                run.id,
                content,
                provenance="visible_recovery",
                actor_id="analyst",
                bridge_response_id="bridge-response-1",
            )

    persisted = model_uow.state[run.id]
    assert persisted.status is ModelRunStatus.FAILED
    assert persisted.error_code == "operator_abandoned"
    assert persisted.raw_output_reference is None
    assert persisted.raw_output_sha256 is None
    assert len(rejections.items) == 1
    rejection = rejections.items[0]
    assert rejection.error_type == "operator_abandoned_late_recovery"
    assert rejection.value_sha256 == digest
    stored_digest = rejection.raw_output_reference.rsplit("/", maxsplit=1)[-1]
    assert output_store.objects[stored_digest] == content


async def test_bridge_recovery_adoption_conflict_does_not_replace_persisted_output() -> None:
    transport = SequencedResponsesTransport([])
    gateway, model_uow, _ = gateway_with_transport(transport)
    model_request = request(external_llm_allowed=True, run_id=uuid4())
    run = gateway.build_run(model_request, ModelRole.RESEARCH)
    run.begin_submission_attempt(bridge_request_id=f"{run.id}:a1")
    run.require_review(
        "model_submission_reconciliation_required",
        "Bridge submission outcome is unknown.",
        response_id="bridge-response-1",
    )
    model_uow.state[run.id] = run
    original_content = b"Recovered bridge answer"
    original_digest = hashlib.sha256(original_content).hexdigest()

    adopted = await gateway.adopt_recovery_output(
        run.id,
        original_content,
        provenance="visible_recovery",
        actor_id="reviewer",
        bridge_response_id="bridge-response-1",
    )
    with pytest.raises(ModelGatewayError, match="conflicts with an existing adoption"):
        await gateway.adopt_recovery_output(
            run.id,
            b"Different recovered answer",
            provenance="visible_recovery",
            actor_id="reviewer",
            bridge_response_id="bridge-response-1",
        )

    persisted = model_uow.state[run.id]
    assert adopted.raw_output_sha256 == original_digest
    assert persisted.raw_output_sha256 == original_digest
    assert persisted.output_references == adopted.output_references
    assert len(persisted.output_references) == 1
    assert persisted.response_id == "bridge-response-1"
    assert transport.create_calls == 0


async def test_background_openai_response_is_resumed_by_job_polling() -> None:
    transport = SequencedResponsesTransport(
        [
            {
                "id": "resp_background",
                "status": "queued",
                "model": "chatgpt-web",
            },
            {
                "id": "resp_background",
                "status": "in_progress",
                "model": "chatgpt-web",
            },
            {
                "id": "resp_background",
                "status": "completed",
                "model": "chatgpt-web",
                "output_text": "Recherche terminée",
                "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
            },
        ]
    )
    gateway, model_uow, output_store = gateway_with_transport(transport)
    execution = await gateway.research(request(external_llm_allowed=True, background=True))
    assert execution.run.status is ModelRunStatus.WAITING_BACKGROUND
    assert execution.run.submission_state.value == "submission_in_progress"

    job_uow = InMemoryJobUnitOfWorkFactory()
    registry = create_job_registry(gateway)
    job_service = JobService(job_uow, registry)
    dispatcher = SynchronousJobDispatcher(JobExecutor(job_uow, registry, retry_base_seconds=0.001))
    job = await job_service.submit(
        kind="model.openai.background.poll",
        aggregate_type="model_run",
        aggregate_id=execution.run.id,
        idempotency_key=f"poll-{uuid4()}",
        correlation_id="background-test",
        input_parameters={"model_run_id": str(execution.run.id), "poll_number": 1},
        max_attempts=3,
    )

    await dispatcher.dispatch(job.id)

    completed_job = await job_service.get(job.id)
    completed_run = model_uow.state[execution.run.id]
    assert completed_job.status is JobStatus.SUCCEEDED
    assert completed_job.attempt == 2
    assert completed_run.status is ModelRunStatus.SUCCEEDED
    assert completed_run.submission_state.value == "result_obtained"
    assert completed_run.response_id == "resp_background"
    assert completed_run.output_references[0].startswith("memory://model-outputs/")
    assert list(output_store.objects.values()) == [b"Recherche termin\xc3\xa9e"]


async def test_background_progress_can_continue_past_the_old_wait_budget() -> None:
    transport = SequencedResponsesTransport(
        [
            {"id": "resp_budget", "status": "queued", "model": "chatgpt-web"},
            {
                "id": "resp_budget",
                "status": "running",
                "model": "chatgpt-web",
                "metadata": {"bridge_progress": {"completed": 1}},
            },
            {
                "id": "resp_budget",
                "status": "completed",
                "model": "chatgpt-web",
                "output_text": "Recherche terminée",
            },
        ]
    )
    gateway, model_uow, _ = gateway_with_transport(transport)
    clock = [datetime.now(UTC)]
    gateway._clock = lambda: clock[0]
    execution = await gateway.research(
        request(external_llm_allowed=True, background=True, run_id=uuid4())
    )
    clock[0] += timedelta(seconds=901)
    with pytest.raises(BackgroundResponsePendingError):
        await gateway.resume(execution.run.id)
    assert model_uow.state[execution.run.id].status is ModelRunStatus.WAITING_BACKGROUND

    recovered = await gateway.resume(execution.run.id)
    run = model_uow.state[execution.run.id]

    assert recovered.run.status is ModelRunStatus.SUCCEEDED
    assert recovered.output_text == "Recherche terminée"
    assert run.status is ModelRunStatus.SUCCEEDED
    assert run.error_code is None
    assert transport.retrieve_calls == 2


async def test_idle_window_starts_when_background_status_is_first_observed() -> None:
    transport = SequencedResponsesTransport(
        [
            {"id": "resp_initial_idle", "status": "queued", "model": "chatgpt-web"},
            {"id": "resp_initial_idle", "status": "running", "model": "chatgpt-web"},
        ]
    )
    gateway, model_uow, _ = gateway_with_transport(transport)
    clock = [datetime.now(UTC) + timedelta(seconds=1500)]
    gateway._clock = lambda: clock[0]
    execution = await gateway.research(
        request(external_llm_allowed=True, background=True, run_id=uuid4())
    )

    with pytest.raises(BackgroundResponsePendingError):
        await gateway.resume(execution.run.id)

    assert model_uow.state[execution.run.id].status is ModelRunStatus.WAITING_BACKGROUND


async def test_background_without_progress_waits_for_safety_ceiling() -> None:
    transport = SequencedResponsesTransport(
        [
            {"id": "resp_stalled", "status": "queued", "model": "chatgpt-web"},
            {"id": "resp_stalled", "status": "running", "model": "chatgpt-web"},
        ]
    )
    gateway, model_uow, _ = gateway_with_transport(transport)
    clock = [datetime.now(UTC)]
    gateway._clock = lambda: clock[0]
    execution = await gateway.research(
        request(external_llm_allowed=True, background=True, run_id=uuid4())
    )
    clock[0] += timedelta(seconds=1201)

    with pytest.raises(BackgroundResponsePendingError):
        await gateway.resume(execution.run.id)
    run = model_uow.state[execution.run.id]

    assert run.status is ModelRunStatus.WAITING_BACKGROUND
    assert run.error_code is None
    assert transport.retrieve_calls == 1


async def test_constant_nonempty_progress_is_reviewed_after_idle_window() -> None:
    transport = SequencedResponsesTransport(
        [
            {
                "id": "resp_stalled_progress",
                "status": "queued",
                "model": "chatgpt-web",
                "metadata": {"bridge_progress": {"completed": 1, "total": 4}},
            },
            {
                "id": "resp_stalled_progress",
                "status": "running",
                "model": "chatgpt-web",
                "metadata": {"bridge_progress": {"completed": 1, "total": 4}},
            },
        ]
    )
    gateway, model_uow, _ = gateway_with_transport(transport)
    clock = [datetime.now(UTC)]
    gateway._clock = lambda: clock[0]
    execution = await gateway.research(
        request(external_llm_allowed=True, background=True, run_id=uuid4())
    )
    clock[0] += timedelta(seconds=1201)

    stalled = await gateway.resume(execution.run.id)
    run = model_uow.state[execution.run.id]

    assert stalled.run.status is ModelRunStatus.NEEDS_REVIEW
    assert stalled.run.error_code == "model_background_progress_stalled"
    assert stalled.metadata["diagnostic_code"] == "model_background_progress_stalled"
    assert stalled.metadata["bridge_status"] == "running"
    assert run.submission_state.value == "external_state_unknown"


async def test_background_safety_ceiling_is_a_separate_large_fallback() -> None:
    transport = SequencedResponsesTransport(
        [
            {"id": "resp_ceiling", "status": "queued", "model": "chatgpt-web"},
            {
                "id": "resp_ceiling",
                "status": "running",
                "model": "chatgpt-web",
                "metadata": {"bridge_progress": {"completed": 4}},
            },
        ]
    )
    gateway, model_uow, _ = gateway_with_transport(transport)
    clock = [datetime.now(UTC)]
    gateway._clock = lambda: clock[0]
    execution = await gateway.research(
        request(external_llm_allowed=True, background=True, run_id=uuid4())
    )
    clock[0] += timedelta(seconds=5401)

    reviewed = await gateway.resume(execution.run.id)

    assert reviewed.run.status is ModelRunStatus.NEEDS_REVIEW
    assert reviewed.run.error_code == "model_background_safety_ceiling_exceeded"
    assert reviewed.metadata["wait_safety_ceiling_seconds"] == 5400
    assert model_uow.state[execution.run.id].submission_state.value == "external_state_unknown"


async def test_background_without_progress_reaches_only_the_safety_ceiling() -> None:
    transport = SequencedResponsesTransport(
        [
            {"id": "resp_no_progress_ceiling", "status": "queued", "model": "chatgpt-web"},
            {"id": "resp_no_progress_ceiling", "status": "running", "model": "chatgpt-web"},
        ]
    )
    gateway, model_uow, _ = gateway_with_transport(transport)
    clock = [datetime.now(UTC)]
    gateway._clock = lambda: clock[0]
    execution = await gateway.research(
        request(external_llm_allowed=True, background=True, run_id=uuid4())
    )
    clock[0] += timedelta(seconds=5401)

    reviewed = await gateway.resume(execution.run.id)

    assert reviewed.run.status is ModelRunStatus.NEEDS_REVIEW
    assert reviewed.run.error_code == "model_background_safety_ceiling_exceeded"
    assert reviewed.metadata["diagnostic_code"] == "model_background_safety_ceiling_exceeded"
    assert model_uow.state[execution.run.id].submission_state.value == "external_state_unknown"


async def test_explicit_verified_background_failure_fails_without_unknown_state() -> None:
    transport = SequencedResponsesTransport(
        [
            {"id": "resp_failed", "status": "queued", "model": "chatgpt-web"},
            {
                "id": "resp_failed",
                "status": "failed",
                "model": "chatgpt-web",
                "error": {
                    "code": "bridge_server_error",
                    "submission_state": "post_submission",
                    "verified_no_answer": True,
                },
            },
        ]
    )
    gateway, model_uow, _ = gateway_with_transport(transport)
    execution = await gateway.research(
        request(external_llm_allowed=True, background=True, run_id=uuid4())
    )

    with pytest.raises(BridgeTransportError):
        await gateway.resume(execution.run.id)

    run = model_uow.state[execution.run.id]
    assert run.status is ModelRunStatus.FAILED
    assert run.error_code == "bridge_server_error"
    assert run.submission_state.value == "verified_terminal_failure"


class _CountingChatTransport:
    def __init__(self) -> None:
        self.calls = 0

    async def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        del payload
        self.calls += 1
        raise AssertionError("Gemini transport must not be called")


class _Extraction(BaseModel):
    title: str


def _gemini_gateway(
    transport: ChatCompletionsTransport,
    *,
    routing: dict[ModelRoutingHint, ModelBackend] | None = None,
) -> tuple[ModelGateway, InMemoryModelRunUnitOfWorkFactory]:
    gemini = OpenAICompatibleChatAdapter(
        transport,
        provider=ModelProvider.GEMINI,
        backend=ModelBackend.GEMINI_WEBAI,
        model="gemini-3-flash",
        is_external=True,
    )
    model_uow = InMemoryModelRunUnitOfWorkFactory()
    router = ModelRouter(
        openai_research=FakeModelAdapter(),
        openai_structured=FakeModelAdapter(),
        qwen=FakeModelAdapter(),
        gemini=gemini,
        fake=FakeModelAdapter(),
        routing=routing,
    )
    return ModelGateway(router, model_uow, InMemoryModelOutputStore()), model_uow


@pytest.mark.parametrize("routed", [False, True], ids=["explicit_backend", "configured_route"])
async def test_gemini_structured_extraction_fails_closed_before_transport(routed: bool) -> None:
    transport = _CountingChatTransport()
    gateway, model_uow = _gemini_gateway(
        transport,
        routing={ModelRoutingHint.BULK_EXTRACTION: ModelBackend.GEMINI_WEBAI} if routed else None,
    )
    model_request = request(
        external_llm_allowed=True,
        routing_hint=ModelRoutingHint.BULK_EXTRACTION,
        backend=None if routed else ModelBackend.GEMINI_WEBAI,
    )

    with pytest.raises(ModelCapabilityError) as caught:
        await gateway.extract(model_request, _Extraction)

    assert caught.value.backend is ModelBackend.GEMINI_WEBAI
    assert caught.value.capability == "structured_output"
    assert transport.calls == 0
    assert model_uow.state == {}


async def test_production_factory_builds_gemini_fail_closed_for_structured_output() -> None:
    from typing import cast

    from cti_app.application.persistence import UnitOfWorkFactory
    from cti_app.config import Settings
    from cti_app.integrations.model_factory import create_model_gateway

    def no_persistence() -> Any:
        raise AssertionError("A capability refusal must not open a unit of work")

    settings = Settings(_env_file=None, model_route_bulk_extraction="gemini_webai")
    gateway = create_model_gateway(settings, cast(UnitOfWorkFactory, no_persistence))
    gemini = gateway._router.by_backend(ModelBackend.GEMINI_WEBAI, ModelRole.STRUCTURED_EXTRACTION)

    assert settings.webai_model == "gemini-3-flash"
    assert gemini.requested_model == "gemini-3-flash"
    assert gemini.capabilities.structured_output is False
    with pytest.raises(ModelCapabilityError):
        await gateway.extract(
            request(external_llm_allowed=True, routing_hint=ModelRoutingHint.BULK_EXTRACTION),
            _Extraction,
        )


async def test_production_factory_bridge_gateway_sends_without_investigation_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cti_app.application.persistence import UnitOfWorkFactory
    from cti_app.config import Settings
    from cti_app.integrations import model_factory

    posts: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"id": "production-response", "status": "completed", "output_text": "ok"},
        )

    original_client = model_factory.ChatGPTBridgeClient
    clients: list[ChatGPTBridgeClient] = []

    def fake_transport_client(base_url: str, **options: Any) -> ChatGPTBridgeClient:
        client = original_client(
            base_url,
            **options,
            http_transport=httpx.MockTransport(handler),
        )
        clients.append(client)
        return client

    monkeypatch.setattr(model_factory, "ChatGPTBridgeClient", fake_transport_client)
    monkeypatch.setattr(
        model_factory,
        "BlobModelOutputStore",
        lambda _catalog: InMemoryModelOutputStore(),
    )

    model_uow = InMemoryModelRunUnitOfWorkFactory()
    gateway = model_factory.create_model_gateway(
        Settings(_env_file=None, openai_bridge_base_url="https://bridge.test/v1"),
        cast(UnitOfWorkFactory, model_uow),
    )
    assert len(clients) == 1
    clients[0]._last_capabilities_check = asyncio.get_running_loop().time()
    execution = await gateway.execute(
        ModelRequest(
            text="Synthetic production pipeline prompt.",
            prompt_template_id="test.production",
            prompt_template_version="1",
            evidence_pack_hash="f" * 64,
            external_llm_allowed=True,
            routing_hint=ModelRoutingHint.WEB_RESEARCH,
            backend=ModelBackend.CHATGPT_BRIDGE,
        ),
        ModelRole.RESEARCH,
    )

    assert execution.run.status is ModelRunStatus.SUCCEEDED
    assert len(posts) == 1


async def test_bridge_wait_budgets_are_configured_per_model_role() -> None:
    from typing import cast

    from cti_app.application.persistence import UnitOfWorkFactory
    from cti_app.config import Settings
    from cti_app.integrations.model_factory import create_model_gateway

    gateway = create_model_gateway(
        Settings(
            _env_file=None,
            openai_bridge_wait_timeout_seconds=321,
            openai_bridge_wait_timeout_research_seconds=1234,
            model_background_wait_timeout_research_seconds=7200,
            model_background_idle_timeout_research_seconds=1800,
        ),
        cast(UnitOfWorkFactory, lambda: None),
    )
    bridge = gateway._router.by_backend(ModelBackend.CHATGPT_BRIDGE, ModelRole.RESEARCH)

    transport = bridge._transport  # type: ignore[attr-defined]
    assert transport._timeout == 1234
    assert gateway._bridge_wait_timeout_seconds_by_role[ModelRole.DRAFTING] == 321
    assert gateway._bridge_wait_timeout_seconds_by_role[ModelRole.RESEARCH] == 1234
    assert gateway._background_wait_timeout_seconds_by_role[ModelRole.RESEARCH] == 7200
    assert gateway._background_idle_timeout_seconds_by_role[ModelRole.RESEARCH] == 1800


async def test_preflight_reports_missing_provider_without_submission() -> None:
    from cti_app.integrations.models import FakeModelAdapter

    model_uow = InMemoryModelRunUnitOfWorkFactory()
    gateway = ModelGateway(
        ModelRouter(
            openai_research=FakeModelAdapter(),
            openai_structured=FakeModelAdapter(),
            qwen=FakeModelAdapter(),
            fake=FakeModelAdapter(),
            routing={ModelRoutingHint.BULK_EXTRACTION: ModelBackend.GEMINI_WEBAI},
        ),
        model_uow,
        InMemoryModelOutputStore(),
    )

    with pytest.raises(ModelProviderNotConfiguredError) as caught:
        await gateway.preflight(
            request(
                external_llm_allowed=True,
                routing_hint=ModelRoutingHint.BULK_EXTRACTION,
            ),
            ModelRole.DRAFTING,
        )

    assert caught.value.code == "model_provider_not_configured"
    assert model_uow.state == {}


async def test_production_factory_routes_editorial_enrichment_independently() -> None:
    from typing import cast

    from cti_app.application.persistence import UnitOfWorkFactory
    from cti_app.config import Settings
    from cti_app.integrations.model_factory import create_model_gateway

    def no_persistence() -> Any:
        raise AssertionError("Routing selection must not open a unit of work")

    settings = Settings(
        _env_file=None,
        model_route_premium_synthesis="qwen",
        model_route_editorial_enrichment="fake",
    )
    gateway = create_model_gateway(settings, cast(UnitOfWorkFactory, no_persistence))
    editorial = request(
        external_llm_allowed=True,
        routing_hint=ModelRoutingHint.EDITORIAL_ENRICHMENT,
    )
    synthesis = request(
        external_llm_allowed=True,
        routing_hint=ModelRoutingHint.PREMIUM_SYNTHESIS,
    )

    assert gateway._router.select(editorial, ModelRole.DRAFTING).backend is ModelBackend.FAKE
    assert gateway._router.select(synthesis, ModelRole.DRAFTING).backend is ModelBackend.QWEN


async def test_bridge_detail_pre_submission_fails_without_reconciliation() -> None:
    calls = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            503,
            json={
                "detail": {
                    "code": "bridge_extension_disconnected",
                    "message": "Extension Chrome non connectée : ouvre un onglet chatgpt.com.",
                    "retryable": True,
                    "phase": "pre_submission",
                    "submission_state": "pre_submission",
                }
            },
        )

    run_id = uuid4()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        gateway, model_uow, _ = gateway_with_transport(
            ChatGPTBridgeClient("http://bridge.test/v1", client=client)
        )
        with pytest.raises(BridgeTransportError) as caught:
            await gateway.research(request(external_llm_allowed=True, run_id=run_id))

    run = model_uow.state[run_id]
    assert caught.value.submission_state == "pre_submission"
    assert calls == 1
    assert run.status is ModelRunStatus.FAILED
    assert run.error_code == "bridge_extension_disconnected"
    assert run.submission_state.value == "not_submitted"
    assert run.error_details["submission_state"] == "pre_submission"


async def test_bridge_authentication_preflight_fails_terminally_before_post() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(
            401,
            json={
                "detail": {
                    "code": "bridge_auth_failed",
                    "submission_state": "pre_submission",
                }
            },
        )

    run_id = uuid4()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        gateway, model_uow, _ = gateway_with_transport(
            ChatGPTBridgeClient("http://bridge.test/v1", client=client)
        )
        with pytest.raises(BridgeTransportError) as caught:
            await gateway.research(request(external_llm_allowed=True, run_id=run_id))

    run = model_uow.state[run_id]
    assert caught.value.code == "bridge_auth_failed"
    assert paths == ["/v1/bridge/capabilities"]
    assert run.status is ModelRunStatus.FAILED
    assert run.error_code == "bridge_auth_failed"
    assert run.submission_state.value == "not_submitted"


async def test_capability_preflight_5xx_remains_pre_submission() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(
            503,
            request=request,
            json={
                "detail": {
                    "code": "bridge_server_error",
                    "submission_state": "pre_submission",
                }
            },
        )

    run_id = uuid4()
    client = ChatGPTBridgeClient(
        "https://bridge.invalid",
        http_transport=httpx.MockTransport(handler),
    )
    gateway, model_uow, _ = gateway_with_transport(client)

    with pytest.raises(BridgeTransportError) as caught:
        await gateway.research(request(external_llm_allowed=True, run_id=run_id))

    run = model_uow.state[run_id]
    assert caught.value.submission_request is False
    assert paths == ["/bridge/capabilities"]
    assert run.status is ModelRunStatus.FAILED
    assert run.submission_state.value == "not_submitted"


async def test_gemini_http_refusals_are_typed_and_only_proven_ones_skip_reconciliation() -> None:
    statuses = iter([401, 400])
    calls: list[int] = []

    def handler(_: httpx.Request) -> httpx.Response:
        status = next(statuses)
        calls.append(status)
        return httpx.Response(status, json={"detail": "refused"})

    def gemini_request(run_id: UUID) -> ModelRequest:
        return request(
            external_llm_allowed=True,
            routing_hint=ModelRoutingHint.PREMIUM_SYNTHESIS,
            backend=ModelBackend.GEMINI_WEBAI,
            run_id=run_id,
        )

    auth_run_id, bad_request_run_id = uuid4(), uuid4()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        gateway, model_uow = _gemini_gateway(
            HttpChatCompletionsTransport(
                "http://web_ai.test/v1", api_key=None, provider="gemini", client=client
            )
        )
        with pytest.raises(ChatCompletionsTransportError) as refused:
            await gateway.draft(gemini_request(auth_run_id))
        with pytest.raises(ModelSubmissionReconciliationRequiredError):
            await gateway.draft(gemini_request(bad_request_run_id))
        # A replay of the unproven failure is sealed: no second POST.
        with pytest.raises(ModelSubmissionReconciliationRequiredError):
            await gateway.draft(gemini_request(bad_request_run_id))

    assert calls == [401, 400]
    assert refused.value.code == "provider_auth_failed"
    auth_run = model_uow.state[auth_run_id]
    assert auth_run.status is ModelRunStatus.FAILED
    assert auth_run.error_code == "provider_auth_failed"
    assert auth_run.submission_state.value == "not_submitted"
    bad_request_run = model_uow.state[bad_request_run_id]
    assert bad_request_run.status is ModelRunStatus.NEEDS_REVIEW
    assert bad_request_run.submission_state.value == "external_state_unknown"
    diagnostics = bad_request_run.error_details["bridge_diagnostics"]
    assert diagnostics["error_code"] == "provider_bad_request"
    assert diagnostics["http_status"] == 400


class _RecordingResponsesTransport:
    def __init__(self, output_text: str) -> None:
        self._output_text = output_text
        self.payloads: list[dict[str, Any]] = []
        self.timeout_seconds: list[float | None] = []

    async def create(
        self,
        payload: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        del idempotency_key
        self.payloads.append(payload)
        self.timeout_seconds.append(timeout_seconds)
        return {
            "id": f"resp_{len(self.payloads)}",
            "status": "completed",
            "model": payload["model"],
            "output_text": self._output_text,
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        }

    async def retrieve(self, response_id: str) -> dict[str, Any]:
        del response_id
        raise AssertionError("not used")


def _chatgpt_bridge_gateway(
    transport: ResponsesTransport,
    *,
    research_timeout_seconds: float | None = None,
) -> tuple[ModelGateway, InMemoryModelRunUnitOfWorkFactory]:
    """Mirror the production composition: distinct drafting / structured models."""
    model_uow = InMemoryModelRunUnitOfWorkFactory()
    router = ModelRouter(
        openai_research=OpenAIResearchAdapter(transport, model="research-model"),
        openai_structured=OpenAIStructuredAdapter(transport, model="structured-model"),
        openai_drafting=OpenAIResearchAdapter(transport, model="drafting-model"),
        openai_structured_drafting=OpenAIStructuredAdapter(transport, model="drafting-model"),
        openai_critic=OpenAIResearchAdapter(transport, model="critic-model"),
        qwen=QwenAdapter(NoCallChatTransport(), model="Qwen3-32B", is_external=False),
        fake=FakeModelAdapter(),
    )
    role_timeouts = (
        {ModelRole.RESEARCH: research_timeout_seconds}
        if research_timeout_seconds is not None
        else None
    )
    return (
        ModelGateway(
            router,
            model_uow,
            InMemoryModelOutputStore(),
            bridge_wait_timeout_seconds_by_role=role_timeouts,
        ),
        model_uow,
    )


@pytest.mark.parametrize(
    ("request_timeout", "role_timeout", "expected_timeout"),
    [(3_600, 7_200, 3_600), (9_000, 7_200, 7_200)],
)
async def test_chatgpt_bridge_transport_receives_minimum_of_request_and_role_timeout(
    request_timeout: float,
    role_timeout: float,
    expected_timeout: float,
) -> None:
    transport = _RecordingResponsesTransport("bounded response")
    gateway, _ = _chatgpt_bridge_gateway(transport, research_timeout_seconds=role_timeout)

    execution = await gateway.research(
        request(
            external_llm_allowed=True,
            provider=ModelProvider.OPENAI,
            backend=ModelBackend.CHATGPT_BRIDGE,
            timeout_seconds=request_timeout,
        )
    )

    assert execution.run.status is ModelRunStatus.SUCCEEDED
    assert transport.timeout_seconds == [expected_timeout]
    assert len(transport.payloads) == 1


@pytest.mark.asyncio
async def test_chatgpt_bridge_gateway_hard_timeout_cancels_one_transport_entry() -> None:
    class HangingResponsesTransport:
        def __init__(self) -> None:
            self.calls: list[float | None] = []

        async def create(
            self,
            payload: dict[str, Any],
            *,
            idempotency_key: str | None = None,
            timeout_seconds: float | None = None,
        ) -> dict[str, Any]:
            del payload, idempotency_key
            self.calls.append(timeout_seconds)
            await asyncio.Event().wait()
            return cast(dict[str, Any], None)

        async def retrieve(self, response_id: str) -> dict[str, Any]:
            del response_id
            raise AssertionError("not used")

    transport = HangingResponsesTransport()
    gateway, model_uow = _chatgpt_bridge_gateway(transport, research_timeout_seconds=5)

    with pytest.raises(ModelSubmissionReconciliationRequiredError):
        await gateway.research(
            request(
                external_llm_allowed=True,
                provider=ModelProvider.OPENAI,
                backend=ModelBackend.CHATGPT_BRIDGE,
                timeout_seconds=0.05,
            )
        )

    assert transport.calls == [0.05]
    assert len(model_uow.state) == 1
    run = next(iter(model_uow.state.values()))
    assert run.status is ModelRunStatus.NEEDS_REVIEW
    assert run.submission_state.value == "external_state_unknown"


async def test_non_bridge_role_timeout_remains_a_transport_timeout_not_total_deadline(
    monkeypatch,
) -> None:
    import cti_app.application.model_gateway as model_gateway_module

    clock = [0.0]

    class AdvancingChatTransport:
        def __init__(self) -> None:
            self.timeouts: list[float | None] = []

        async def create(
            self, payload: dict[str, Any], *, timeout_seconds: float | None = None
        ) -> dict[str, Any]:
            self.timeouts.append(timeout_seconds)
            clock[0] += 6.0
            return {
                "id": "gemini-response",
                "model": str(payload["model"]),
                "choices": [{"message": {"content": "completed"}}],
            }

    monkeypatch.setattr(model_gateway_module.time, "monotonic", lambda: clock[0])
    transport = AdvancingChatTransport()
    gemini = OpenAICompatibleChatAdapter(
        transport,
        provider=ModelProvider.GEMINI,
        backend=ModelBackend.GEMINI_WEBAI,
        model="gemini-3-flash",
        is_external=True,
    )
    gateway = ModelGateway(
        ModelRouter(
            openai_research=FakeModelAdapter(),
            openai_structured=FakeModelAdapter(),
            qwen=FakeModelAdapter(),
            gemini=gemini,
            fake=FakeModelAdapter(),
        ),
        InMemoryModelRunUnitOfWorkFactory(),
        InMemoryModelOutputStore(),
        request_timeout_seconds_by_role={ModelRole.DRAFTING: 5.0},
    )

    execution = await gateway.draft(
        request(
            external_llm_allowed=True,
            routing_hint=ModelRoutingHint.PREMIUM_SYNTHESIS,
            backend=ModelBackend.GEMINI_WEBAI,
        )
    )

    assert execution.run.status is ModelRunStatus.SUCCEEDED
    assert transport.timeouts == [5.0]


async def test_bridge_role_default_remains_transport_timeout_without_explicit_deadline(
    monkeypatch,
) -> None:
    import cti_app.application.model_gateway as model_gateway_module

    clock = [0.0]

    class AdvancingResponsesTransport(_RecordingResponsesTransport):
        async def create(
            self,
            payload: dict[str, Any],
            *,
            idempotency_key: str | None = None,
            timeout_seconds: float | None = None,
        ) -> dict[str, Any]:
            clock[0] += 6.0
            return await super().create(
                payload,
                idempotency_key=idempotency_key,
                timeout_seconds=timeout_seconds,
            )

    monkeypatch.setattr(model_gateway_module.time, "monotonic", lambda: clock[0])
    transport = AdvancingResponsesTransport("completed")
    gateway, _ = _chatgpt_bridge_gateway(transport, research_timeout_seconds=5.0)

    execution = await gateway.research(
        request(
            external_llm_allowed=True,
            provider=ModelProvider.OPENAI,
            backend=ModelBackend.CHATGPT_BRIDGE,
        )
    )

    assert execution.run.status is ModelRunStatus.SUCCEEDED
    assert transport.timeout_seconds == [5.0]


def test_production_factory_routes_chatgpt_drafting_by_structured_requirement() -> None:
    from typing import cast

    from cti_app.application.persistence import UnitOfWorkFactory
    from cti_app.config import Settings
    from cti_app.integrations.model_factory import create_model_gateway

    def no_persistence() -> Any:
        raise AssertionError("Routing selection must not open a unit of work")

    settings = Settings(
        _env_file=None,
        openai_drafting_model="drafting-model",
        openai_structured_model="structured-model",
    )
    assert settings.model_route_editorial_enrichment == "chatgpt_bridge"
    router = create_model_gateway(settings, cast(UnitOfWorkFactory, no_persistence))._router
    editorial = request(
        external_llm_allowed=True, routing_hint=ModelRoutingHint.EDITORIAL_ENRICHMENT
    )

    textual = router.select(editorial, ModelRole.DRAFTING)
    structured = router.select(editorial, ModelRole.DRAFTING, structured_output=True)
    extraction = router.by_backend(ModelBackend.CHATGPT_BRIDGE, ModelRole.STRUCTURED_EXTRACTION)

    assert isinstance(textual, OpenAIResearchAdapter)
    assert textual.requested_model == "drafting-model"
    assert textual.capabilities.structured_output is False
    assert isinstance(structured, OpenAIStructuredAdapter)
    assert structured.requested_model == "drafting-model"
    assert structured.capabilities.structured_output is True
    assert isinstance(extraction, OpenAIStructuredAdapter)
    assert extraction.requested_model == "structured-model"


def test_chatgpt_router_selects_adapter_per_role_and_structured_requirement() -> None:
    gateway, _ = _chatgpt_bridge_gateway(_RecordingResponsesTransport("{}"))
    router = gateway._router
    backend = ModelBackend.CHATGPT_BRIDGE

    assert router.by_backend(backend, ModelRole.DRAFTING).requested_model == "drafting-model"
    assert isinstance(router.by_backend(backend, ModelRole.DRAFTING), OpenAIResearchAdapter)
    structured_drafting = router.by_backend(backend, ModelRole.DRAFTING, structured_output=True)
    assert isinstance(structured_drafting, OpenAIStructuredAdapter)
    assert structured_drafting.requested_model == "drafting-model"
    extraction = router.by_backend(backend, ModelRole.STRUCTURED_EXTRACTION)
    assert isinstance(extraction, OpenAIStructuredAdapter)
    assert extraction.requested_model == "structured-model"


def test_router_structured_drafting_defaults_to_structured_adapter() -> None:
    transport = SequencedResponsesTransport([])
    gateway, _, _ = gateway_with_transport(transport)

    adapter = gateway._router.by_backend(
        ModelBackend.CHATGPT_BRIDGE, ModelRole.DRAFTING, structured_output=True
    )

    assert adapter.capabilities.structured_output is True


@pytest.mark.parametrize(
    "routing_hint",
    [
        ModelRoutingHint.EDITORIAL_ENRICHMENT,
        ModelRoutingHint.PREMIUM_SYNTHESIS,
        ModelRoutingHint.DISCOVERY_MERGE,
    ],
)
async def test_chatgpt_structured_draft_reaches_structured_drafting_adapter(
    routing_hint: ModelRoutingHint,
) -> None:
    transport = _RecordingResponsesTransport('{"title": "Structured"}')
    gateway, model_uow = _chatgpt_bridge_gateway(transport)
    model_request = request(external_llm_allowed=True, routing_hint=routing_hint)

    execution = await gateway.draft(model_request, output_schema=_Extraction)

    assert execution.run.status is ModelRunStatus.SUCCEEDED
    assert execution.run.backend is ModelBackend.CHATGPT_BRIDGE
    assert execution.run.model_role is ModelRole.DRAFTING
    assert execution.run.requested_model == "drafting-model"
    assert execution.structured_output == _Extraction(title="Structured")
    assert len(transport.payloads) == 1
    assert transport.payloads[0]["model"] == "drafting-model"
    # The structured adapter carries the JSON contract to the bridge.
    assert '"required": ["title"]' in transport.payloads[0]["input"][0]["content"]
    assert execution.run.id in model_uow.state


async def test_chatgpt_textual_draft_keeps_textual_drafting_adapter() -> None:
    transport = _RecordingResponsesTransport("Plain draft")
    gateway, _ = _chatgpt_bridge_gateway(transport)

    execution = await gateway.draft(
        request(external_llm_allowed=True, routing_hint=ModelRoutingHint.PREMIUM_SYNTHESIS)
    )

    assert execution.output_text == "Plain draft"
    assert execution.structured_output is None
    assert execution.run.requested_model == "drafting-model"
    assert "contrat" not in transport.payloads[0]["input"][0]["content"]


def test_external_effect_refusal_reason_keeps_key_value_diagnostics_but_not_free_text() -> None:
    from cti_app.integrations.models import _safe_external_effect_reason

    named = (
        "unresolvable_evidence_observation_source:id=08f6816fe5945e02bf969d934f5e8731"
        ":t=file:s=VirusTotal:h=64:a=drop_ref_or_cite_sha256"
    )
    assert _safe_external_effect_reason(named) == named
    assert _safe_external_effect_reason("free text with spaces and a secret") == (
        "unclassified_refusal"
    )
    assert _safe_external_effect_reason("api_key=sk-live-1234") == "unclassified_refusal"
    assert _safe_external_effect_reason("token=abc") == "unclassified_refusal"
    assert _safe_external_effect_reason("a" + ("b" * 255)) == "unclassified_refusal"
