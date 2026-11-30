from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from types import TracebackType
from typing import Any, Protocol, Self
from uuid import UUID, uuid4

from pydantic import BaseModel, ValidationError

from cti_app.application.bridge_identity import (
    bridge_request_fingerprint,
    safe_bridge_request_fingerprint,
)
from cti_app.application.diagnostics import DiagnosticsLog
from cti_app.application.external_effects import Reused
from cti_app.domain.external_effects import EvidenceReference, ExternalEffectAuthority
from cti_app.domain.model_conversations import ConversationTurnStatus
from cti_app.domain.model_runs import (
    EDITORIAL_BRIDGE_TURN_ID_PARAMETER,
    EDITORIAL_DISCUSSION_PROMPT_ID,
    ModelBackend,
    ModelOutputRejection,
    ModelProvider,
    ModelRole,
    ModelRun,
    ModelRunStatus,
    ModelSubmissionState,
    ModelTransport,
    ModelUsage,
    editorial_model_run_error_code,
    editorial_model_run_error_details,
    editorial_model_run_error_message,
)
from cti_app.logging import get_correlation_id


class ModelGatewayError(RuntimeError):
    code = "model_gateway_error"
    retryable = False
    provider = "unknown"
    phase = "model_call"
    attempts = 1


class ModelRecoveryDiscardedError(ModelGatewayError):
    """A recovered response arrived after an operator declared its run lost."""

    code = "model_recovery_discarded_after_operator_abandonment"


def _was_declared_lost(run: ModelRun) -> bool:
    return (
        run.status is ModelRunStatus.FAILED
        and run.error_code == "operator_abandoned"
        and isinstance((run.error_details or {}).get("operator_abandonment"), dict)
    )


class ModelExecutionDeadlineExceeded(ModelGatewayError):
    code = "model_execution_deadline_exceeded"
    phase = "generation"
    submission_state = "external_state_unknown"


class ModelProviderNotConfiguredError(ModelGatewayError):
    code = "model_provider_not_configured"
    retryable = False
    phase = "preflight"
    submission_state = "pre_submission"


# The retry budget applies only when the bridge explicitly guarantees that its
# exact failed run cannot later yield an answer.
_BRIDGE_TERMINAL_FAILURE_RETRIES = 2
_BRIDGE_TERMINAL_FAILURE_RETRY_DELAY_SECONDS = 5.0
_BRIDGE_NON_REPLAYABLE_CODES = frozenset(
    {
        "bridge_auth_failed",
        "bridge_payload_conflict",
        "bridge_protocol_error",
        # Conversation failures are retried by the caller only after a fresh
        # persisted turn and external-effect binding have been created.
        "conversation_unavailable",
    }
)
_MODEL_SUBMISSION_RECONCILIATION_MESSAGE = (
    "La soumission du modèle doit être réconciliée avant toute nouvelle tentative."
)

_bridge_submission_started_callback: ContextVar[Callable[[], None] | None] = ContextVar(
    "bridge_submission_started_callback", default=None
)
_bridge_submission_boundary_state: ContextVar[list[bool] | None] = ContextVar(
    "bridge_submission_boundary_state", default=None
)


@contextmanager
def bridge_submission_boundary(callback: Callable[[], None] | None) -> Iterator[None]:
    """Carry the consultation's send marker to the HTTP boundary in this task."""
    callback_token = _bridge_submission_started_callback.set(callback)
    state_token = _bridge_submission_boundary_state.set([False])
    try:
        yield
    finally:
        _bridge_submission_boundary_state.reset(state_token)
        _bridge_submission_started_callback.reset(callback_token)


def mark_bridge_submission_started() -> None:
    state = _bridge_submission_boundary_state.get()
    if state is not None:
        state[0] = True
    callback = _bridge_submission_started_callback.get()
    if callback is not None:
        callback()


def bridge_submission_has_started() -> bool | None:
    state = _bridge_submission_boundary_state.get()
    return state[0] if state is not None else None


class ModelSubmissionReconciliationRequiredError(ModelGatewayError):
    code = "model_submission_reconciliation_required"
    retryable = False
    phase = "reconciliation"

    def __init__(
        self,
        message: str = _MODEL_SUBMISSION_RECONCILIATION_MESSAGE,
        *,
        details: dict[str, Any] | None = None,
        model_run_id: UUID | None = None,
    ) -> None:
        super().__init__(message)
        self.details = details or {}
        self.model_run_id = model_run_id


class ExternalModelBlockedError(ModelGatewayError):
    pass


class BinaryModelInputError(ModelGatewayError):
    pass


class StructuredOutputError(ModelGatewayError):
    pass


class ModelCapabilityError(ModelGatewayError):
    code = "model_capability_unsupported"

    def __init__(self, message: str, *, backend: ModelBackend, capability: str) -> None:
        super().__init__(message)
        self.backend = backend
        self.capability = capability


class ModelAttachmentIntegrityError(ModelGatewayError):
    code = "model_attachment_integrity_failed"


class BackgroundResponsePendingError(ModelGatewayError):
    def __init__(
        self,
        message: str,
        *,
        response_id: str | None = None,
        background_status: str = "unknown",
        progress: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.response_id = response_id
        self.background_status = background_status
        self.progress = progress or {}


class ModelRoutingHint(StrEnum):
    WEB_RESEARCH = "web_research"
    BULK_EXTRACTION = "bulk_extraction"
    AMBIGUOUS_CLUSTERING = "ambiguous_clustering"
    STANDARD_DRAFT = "standard_draft"
    PREMIUM_SYNTHESIS = "premium_synthesis"
    EDITORIAL_ENRICHMENT = "editorial_enrichment"
    CRITIQUE = "critique"
    DISCOVERY_MERGE = "discovery_merge"


@dataclass(frozen=True, slots=True)
class ModelCapabilities:
    web_search: bool = False
    background: bool = False
    conversation: bool = False
    # This is an AutoWork contract (obtain and validate a structure locally),
    # not a claim that the provider exposes native JSON/schema controls.
    structured_output: bool = False
    attachments: bool = False


_MODEL_ATTACHMENT_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
_MAX_MODEL_ATTACHMENT_BYTES = 5 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ModelAttachment:
    """Verified, hash-bound image bytes for an explicitly capable adapter."""

    element_key: str
    mime_type: str
    byte_length: int
    sha256: str
    content: bytes = field(repr=False)

    def __post_init__(self) -> None:
        _verify_model_attachment(self)


class AdapterResultStatus(StrEnum):
    COMPLETED = "completed"
    WAITING_BACKGROUND = "waiting_background"
    NEEDS_REVIEW = "needs_review"


@dataclass(frozen=True, slots=True)
class ConversationContext:
    mode: str
    id: UUID
    # Proves the bound browser tab still holds the expected conversation head.
    # This — not external_locator — is the CONTINUE routing precondition.
    expected_turn_id: str | None = None
    parent_turn_id: UUID | None = None
    previous_head_hash: str | None = None
    expected_profile: str | None = None
    # ChatGPT UI model-picker entry to apply and verify (`bridge_ui_model`);
    # never the OpenAI `model` label, which stays a traceability label.
    ui_model: str | None = None
    external_id: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in {"fresh", "continue"}:
            raise ValueError("Conversation mode must be fresh or continue")
        if self.mode == "fresh" and self.expected_turn_id is not None:
            raise ValueError("Fresh mode must not carry an expected_turn_id")
        if self.mode == "continue" and not self.expected_turn_id:
            raise ValueError("Continue mode requires expected_turn_id")

    def bridge_payload(self) -> dict[str, str | None]:
        return {
            "mode": self.mode,
            "id": str(self.id),
            "expected_turn_id": self.expected_turn_id,
        }


@dataclass(frozen=True, slots=True)
class ConversationResult:
    id: str
    mode: str
    external_locator: str | None
    turn_id: str | None
    verified: bool


@dataclass(frozen=True, slots=True)
class ModelRequest:
    text: str
    prompt_template_id: str
    prompt_template_version: str
    evidence_pack_hash: str
    external_llm_allowed: bool
    routing_hint: ModelRoutingHint
    sensitivity: str = "internal"
    metadata: dict[str, Any] = field(default_factory=dict)
    parameters: dict[str, Any] = field(default_factory=dict)
    # Deliberate turn control. Routing to a research-capable model must never
    # implicitly enable web search in a shared conversation.
    web_search: bool = False
    background: bool = False
    backend: ModelBackend | None = None
    provider: ModelProvider | None = None
    # Stateless requests (bulk extraction, drafting) carry no conversation at all.
    conversation: ConversationContext | None = None
    run_id: UUID | None = None
    # Continue the ordinal for a deliberate new ModelRun that follows an
    # operator-abandoned attempt. The prior ModelRun keeps its own immutable
    # Bridge identity; this offset makes the next key end in the next `:aN`.
    submission_attempt_offset: int = 0
    # A failed request is never retried implicitly.  This escape hatch is only
    # for a caller that has proved no provider submission took place.
    allow_failed_resubmit: bool = False
    timeout_seconds: float | None = None
    bridge_external_effect_binding: BridgeExternalEffectBinding | None = field(
        default=None, repr=False, compare=False
    )
    attachments: tuple[ModelAttachment, ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        if not self.text.strip():
            raise ValueError("Model input text must not be empty")
        if len(self.evidence_pack_hash) != 64 or any(
            character not in "0123456789abcdef" for character in self.evidence_pack_hash
        ):
            raise ValueError("evidence_pack_hash must be a lowercase SHA-256")
        if _contains_binary(self.metadata) or _contains_binary(self.parameters):
            raise BinaryModelInputError("Binary values cannot be sent to a model")
        if not isinstance(self.attachments, tuple) or any(
            not isinstance(item, ModelAttachment) for item in self.attachments
        ):
            raise ModelAttachmentIntegrityError("Model attachments must be an immutable tuple")
        for attachment in self.attachments:
            _verify_model_attachment(attachment)
        if self.timeout_seconds is not None and (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, int | float)
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a finite positive number")
        if (
            isinstance(self.submission_attempt_offset, bool)
            or not isinstance(self.submission_attempt_offset, int)
            or self.submission_attempt_offset < 0
        ):
            raise ValueError("submission_attempt_offset must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class SafeModelRequest:
    text: str
    prompt_template_id: str
    prompt_template_version: str
    evidence_pack_hash: str
    routing_hint: ModelRoutingHint
    sensitivity: str
    metadata: dict[str, Any]
    parameters: dict[str, Any]
    web_search: bool
    background: bool
    authorized_input_hash: str
    attachments: tuple[ModelAttachment, ...] = field(default=(), repr=False)
    request_id: str | None = None
    conversation: ConversationContext | None = None
    timeout_seconds: float | None = None
    bridge_external_effect_binding: BridgeExternalEffectBinding | None = field(
        default=None, repr=False, compare=False
    )


@dataclass(frozen=True, slots=True)
class BridgeExternalEffectBinding:
    """Per-attempt authorization seed for one Bridge Responses submission.

    The application turn service fills the exact persisted turn/run IDs and
    input hash before model execution. The binding stays request-local; its
    source references are persisted separately as hash-bound run provenance.
    """

    authority: ExternalEffectAuthority
    family: str
    provider_scope: str
    normalizer_version: str
    evidence_refs: tuple[EvidenceReference, ...] = ()
    credential_parameter_names: tuple[str, ...] = ()
    reused_result_resolver: BridgeReusedResultResolver | None = field(
        default=None, repr=False, compare=False
    )
    bridge_turn_id: UUID | None = None
    model_run_id: UUID | None = None
    model_input_sha256: str | None = None
    authorized_input_hash: str | None = None

    def __post_init__(self) -> None:
        if not self.family.startswith(("bridge.", "advisor.")):
            raise ValueError("Bridge effect family must use a bridge/advisor namespace")
        if not self.provider_scope.strip() or not self.normalizer_version.strip():
            raise ValueError("Bridge provider scope and normalizer version are required")
        if any(not isinstance(item, EvidenceReference) for item in self.evidence_refs):
            raise TypeError("Bridge evidence refs must be typed references")
        if (self.bridge_turn_id is None) != (self.model_run_id is None):
            raise ValueError("Bridge turn and ModelRun IDs must be bound together")
        for name, value in (
            ("model input", self.model_input_sha256),
            ("authorized input", self.authorized_input_hash),
        ):
            if value is not None and (
                len(value) != 64 or any(char not in "0123456789abcdef" for char in value)
            ):
                raise ValueError(f"Bridge {name} hash must be a lowercase SHA-256")


BridgeExternalEffectBindingFactory = Callable[..., Awaitable[BridgeExternalEffectBinding | None]]
BridgeReusedResultResolver = Callable[[Reused], Awaitable[dict[str, Any] | None]]
BRIDGE_SOURCE_PROVENANCE_KEY = "_bridge_external_effect_source_provenance"


@dataclass(frozen=True, slots=True)
class AdapterResult:
    status: AdapterResultStatus
    provider: ModelProvider
    requested_model: str
    actual_model_version: str | None
    usage: ModelUsage
    response_id: str | None = None
    output_text: str | None = None
    structured_output: BaseModel | None = None
    conversation: ConversationResult | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ModelExecution:
    run: ModelRun
    output_text: str | None = None
    structured_output: BaseModel | None = None
    conversation: ConversationResult | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class ModelAdapter(Protocol):
    provider: ModelProvider
    backend: ModelBackend
    transport: ModelTransport
    requested_model: str
    is_external: bool
    capabilities: ModelCapabilities

    async def invoke(
        self,
        request: SafeModelRequest,
        *,
        role: ModelRole,
        output_schema: type[BaseModel] | None = None,
    ) -> AdapterResult: ...

    async def resume(
        self,
        response_id: str,
        *,
        role: ModelRole,
        output_schema: type[BaseModel] | None = None,
    ) -> AdapterResult: ...


class ResearchModel(Protocol):
    async def research(self, request: ModelRequest) -> ModelExecution: ...


class StructuredExtractionModel(Protocol):
    async def extract(
        self, request: ModelRequest, output_schema: type[BaseModel]
    ) -> ModelExecution: ...


class DraftingModel(Protocol):
    async def draft(
        self, request: ModelRequest, output_schema: type[BaseModel] | None = None
    ) -> ModelExecution: ...


class CriticModel(Protocol):
    async def critique(self, request: ModelRequest) -> ModelExecution: ...


class ModelOutputStore(Protocol):
    async def store(self, content: bytes, *, mime_type: str) -> str: ...

    async def read(self, reference: str, *, max_bytes: int | None) -> bytes: ...


class ModelRunRepository(Protocol):
    async def add(self, run: ModelRun) -> None: ...

    async def get(self, run_id: UUID) -> ModelRun | None: ...

    async def get_for_update(self, run_id: UUID) -> ModelRun | None: ...

    async def find_successful_q2_checkpoint(
        self, checkpoint_key: str, *, not_before: datetime | None = None
    ) -> ModelRun | None: ...

    async def find_legacy_q2_checkpoint(
        self,
        *,
        source_url: str,
        source_content_sha256: str,
        not_before: datetime | None = None,
    ) -> ModelRun | None: ...

    async def save(self, run: ModelRun) -> None: ...


class ModelRunUnitOfWork(Protocol):
    model_runs: ModelRunRepository
    model_output_rejections: Any

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


class ModelRunUnitOfWorkFactory(Protocol):
    def __call__(self) -> ModelRunUnitOfWork: ...


class ModelRouter:
    def __init__(
        self,
        *,
        openai_research: ModelAdapter,
        openai_structured: ModelAdapter,
        openai_drafting: ModelAdapter | None = None,
        openai_attachments: ModelAdapter | None = None,
        openai_structured_drafting: ModelAdapter | None = None,
        openai_critic: ModelAdapter | None = None,
        qwen: ModelAdapter,
        fake: ModelAdapter,
        gemini: ModelAdapter | None = None,
        routing: dict[ModelRoutingHint, ModelBackend] | None = None,
        forced_backend: ModelBackend | None = None,
    ) -> None:
        self._adapters = {
            ModelBackend.QWEN: qwen,
            ModelBackend.FAKE: fake,
        }
        if gemini is not None:
            self._adapters[ModelBackend.GEMINI_WEBAI] = gemini
        self._openai_research = openai_research
        self._openai_structured = openai_structured
        self._openai_drafting = openai_drafting or openai_research
        self._openai_attachments = openai_attachments
        self._openai_structured_drafting = openai_structured_drafting or openai_structured
        self._openai_critic = openai_critic or openai_research
        self._adapters[ModelBackend.CHATGPT_BRIDGE] = openai_research
        self._forced_backend = forced_backend
        self._routing = routing or {
            ModelRoutingHint.WEB_RESEARCH: ModelBackend.CHATGPT_BRIDGE,
            ModelRoutingHint.BULK_EXTRACTION: ModelBackend.CHATGPT_BRIDGE,
            ModelRoutingHint.AMBIGUOUS_CLUSTERING: ModelBackend.CHATGPT_BRIDGE,
            ModelRoutingHint.STANDARD_DRAFT: ModelBackend.CHATGPT_BRIDGE,
            ModelRoutingHint.PREMIUM_SYNTHESIS: ModelBackend.CHATGPT_BRIDGE,
            ModelRoutingHint.EDITORIAL_ENRICHMENT: ModelBackend.CHATGPT_BRIDGE,
            ModelRoutingHint.CRITIQUE: ModelBackend.CHATGPT_BRIDGE,
            ModelRoutingHint.DISCOVERY_MERGE: ModelBackend.CHATGPT_BRIDGE,
        }

    def select(
        self,
        request: ModelRequest,
        role: ModelRole,
        *,
        structured_output: bool = False,
    ) -> ModelAdapter:
        if request.backend is not None:
            adapter = self.by_backend(request.backend, role, structured_output=structured_output)
        elif request.provider is not None:
            adapter = self.by_provider(request.provider, role, structured_output=structured_output)
        elif self._forced_backend is not None:
            adapter = self.by_backend(
                self._forced_backend, role, structured_output=structured_output
            )
        else:
            backend = self._routing[request.routing_hint]
            adapter = self.by_backend(backend, role, structured_output=structured_output)
        if (
            request.attachments
            and adapter.backend is ModelBackend.CHATGPT_BRIDGE
            and role is ModelRole.DRAFTING
            and not structured_output
            and self._openai_attachments is not None
        ):
            return self._openai_attachments
        return adapter

    def by_backend(
        self,
        backend: ModelBackend,
        role: ModelRole,
        *,
        structured_output: bool = False,
    ) -> ModelAdapter:
        if backend is ModelBackend.CHATGPT_BRIDGE:
            if role is ModelRole.STRUCTURED_EXTRACTION:
                return self._openai_structured
            if role is ModelRole.DRAFTING:
                if structured_output:
                    return self._openai_structured_drafting
                return self._openai_drafting
            if role is ModelRole.CRITIC:
                return self._openai_critic
            return self._openai_research
        try:
            return self._adapters[backend]
        except KeyError as exc:
            raise ModelGatewayError(f"Model backend is not configured: {backend.value}") from exc

    def by_provider(
        self,
        provider: ModelProvider,
        role: ModelRole,
        *,
        structured_output: bool = False,
    ) -> ModelAdapter:
        if provider is ModelProvider.OPENAI:
            return self.by_backend(
                ModelBackend.CHATGPT_BRIDGE, role, structured_output=structured_output
            )
        defaults = {
            ModelProvider.GEMINI: ModelBackend.GEMINI_WEBAI,
            ModelProvider.QWEN: ModelBackend.QWEN,
            ModelProvider.FAKE: ModelBackend.FAKE,
        }
        try:
            return self.by_backend(defaults[provider], role, structured_output=structured_output)
        except KeyError as exc:
            raise ModelGatewayError(f"Model provider is not configured: {provider.value}") from exc

    def routing_snapshot(self) -> dict[str, Any]:
        active = {
            hint.value: (
                self._forced_backend.value if self._forced_backend is not None else backend.value
            )
            for hint, backend in self._routing.items()
        }
        return {
            "active_routing": active,
            "forced_backend": self._forced_backend.value if self._forced_backend else None,
            "configured_backends": {
                backend.value: bool(getattr(adapter, "is_configured", True))
                for backend, adapter in self._adapters.items()
            },
        }


class ModelGateway(ResearchModel, StructuredExtractionModel, DraftingModel, CriticModel):
    def __init__(
        self,
        router: ModelRouter,
        uow_factory: ModelRunUnitOfWorkFactory,
        output_store: ModelOutputStore,
        diagnostics: DiagnosticsLog | None = None,
        background_wait_timeout_seconds: float = 5400.0,
        *,
        background_idle_timeout_seconds: float = 1200.0,
        background_wait_timeout_seconds_by_role: Mapping[ModelRole, float] | None = None,
        background_idle_timeout_seconds_by_role: Mapping[ModelRole, float] | None = None,
        request_timeout_seconds_by_role: Mapping[ModelRole, float] | None = None,
        bridge_wait_timeout_seconds_by_role: Mapping[ModelRole, float] | None = None,
        model_output_max_bytes: int = 512 * 1024 * 1024,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._router = router
        self._uow_factory = uow_factory
        self._output_store = output_store
        self._background_wait_timeout_seconds = background_wait_timeout_seconds
        self._background_idle_timeout_seconds = background_idle_timeout_seconds
        self._background_wait_timeout_seconds_by_role = dict(
            background_wait_timeout_seconds_by_role or {}
        )
        self._background_idle_timeout_seconds_by_role = dict(
            background_idle_timeout_seconds_by_role or {}
        )
        self._request_timeout_seconds_by_role = dict(request_timeout_seconds_by_role or {})
        self._bridge_wait_timeout_seconds_by_role = dict(bridge_wait_timeout_seconds_by_role or {})
        self._model_output_max_bytes = model_output_max_bytes
        self._clock = clock or (lambda: datetime.now(UTC))
        # Research, merge, extraction and drafting all funnel through _execute,
        # so a bridge or Qwen failure is recorded once here for every caller.
        self._diagnostics = diagnostics or DiagnosticsLog(None)

    async def research(self, request: ModelRequest) -> ModelExecution:
        return await self._execute(request, ModelRole.RESEARCH)

    async def extract(
        self, request: ModelRequest, output_schema: type[BaseModel]
    ) -> ModelExecution:
        return await self._execute(
            request, ModelRole.STRUCTURED_EXTRACTION, output_schema=output_schema
        )

    async def draft(
        self, request: ModelRequest, output_schema: type[BaseModel] | None = None
    ) -> ModelExecution:
        return await self._execute(request, ModelRole.DRAFTING, output_schema=output_schema)

    async def critique(self, request: ModelRequest) -> ModelExecution:
        return await self._execute(request, ModelRole.CRITIC)

    async def execute(self, request: ModelRequest, role: ModelRole) -> ModelExecution:
        return await self._execute(request, role)

    async def preflight(
        self,
        request: ModelRequest,
        role: ModelRole,
        *,
        structured_output: bool = False,
    ) -> dict[str, str]:
        """Check route configuration and cheap provider readiness without submitting a prompt."""
        try:
            adapter = self._router.select(request, role, structured_output=structured_output)
        except ModelGatewayError as exc:
            raise ModelProviderNotConfiguredError(str(exc)) from exc
        if not bool(getattr(adapter, "is_configured", True)):
            raise ModelProviderNotConfiguredError(
                f"Model provider is not configured: {adapter.provider.value}"
            )
        if request.external_llm_allowed or not adapter.is_external:
            check = getattr(adapter, "preflight", None)
            if callable(check):
                await check()
        return {"provider": adapter.provider.value, "backend": adapter.backend.value}

    def routing_status(self) -> dict[str, Any]:
        """Credential-free snapshot for operational status surfaces."""
        return self._router.routing_snapshot()

    async def get_run(self, run_id: UUID) -> ModelRun | None:
        async with self._uow_factory() as uow:
            return await uow.model_runs.get(run_id)

    async def reconcile_bridge_submission(self, run_id: UUID) -> str:
        """Read the exact Bridge run and adopt an available terminal answer."""
        run = await self.get_run(run_id)
        if (
            run is None
            or run.backend is not ModelBackend.CHATGPT_BRIDGE
            or run.status is not ModelRunStatus.NEEDS_REVIEW
            or run.submission_state is ModelSubmissionState.NOT_SUBMITTED
            or run.model_role is None
        ):
            return "not_reconcilable"
        request_id = run.bridge_request_id or _bridge_request_id(run)
        if not request_id:
            return "not_reconcilable"
        adapter = self._router.by_backend(run.backend, run.model_role)
        reconcile = getattr(adapter, "reconcile_bridge_submission", None)
        if not callable(reconcile):
            return "unavailable"
        if (
            adapter.provider is not run.provider
            or adapter.backend is not run.backend
            or adapter.transport is not run.transport
        ):
            return "unavailable"
        try:
            result = await reconcile(request_id)
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                return "not_found"
            if (
                getattr(exc, "bridge_status", None) == "failed"
                and getattr(exc, "verified_no_answer", False) is True
                and getattr(exc, "bridge_run_id", None)
            ):
                exception_run_id = getattr(exc, "bridge_run_id", None)
                if run.response_id and exception_run_id != run.response_id:
                    return "unknown"
                return "terminal_no_reply"
            return "unknown"
        if result.status is AdapterResultStatus.WAITING_BACKGROUND:
            return "in_progress"
        if result.status not in {
            AdapterResultStatus.COMPLETED,
            AdapterResultStatus.NEEDS_REVIEW,
        }:
            return "unknown"
        if run.response_id and result.response_id and run.response_id != result.response_id:
            return "unknown"
        if result.status is AdapterResultStatus.NEEDS_REVIEW:
            # Terminal but unverified (e.g. the relay could not prove which turn
            # produced the text): never adopt it; release without resubmitting.
            return "terminal_no_reply"
        if not result.output_text or not result.output_text.strip():
            # The exact lookup confirms a terminal response without a usable
            # reply. The editorial caller can close the browser session without
            # resubmitting the turn.
            return "terminal_no_reply"
        await self.adopt_recovery_output(
            run.id,
            result.output_text.encode("utf-8"),
            provenance="bridge_read_only_reconciliation",
            actor_id="system:bridge_read_only_reconciliation",
            recovery_reason="Recovered the exact response using Bridge's read-only run lookup.",
            bridge_response_id=result.response_id,
        )
        return "captured_output"

    async def read_output(self, reference: str, *, max_bytes: int | None = None) -> bytes:
        return await self._output_store.read(
            reference,
            max_bytes=self._model_output_max_bytes if max_bytes is None else max_bytes,
        )

    async def read_output_unbounded(self, reference: str) -> bytes:
        """Read a stored Bridge response using its verified blob size as the bound."""
        return await self._output_store.read(reference, max_bytes=None)

    async def archive_output(self, content: bytes, *, mime_type: str) -> str:
        return await self._output_store.store(content, mime_type=mime_type)

    async def adopt_recovery_output(
        self,
        run_id: UUID,
        content: bytes,
        *,
        provenance: str,
        actor_id: str,
        recovery_reason: str | None = None,
        source_model_run_id: UUID | None = None,
        external_turn_id: str | None = None,
        bridge_response_id: str | None = None,
        atomic_recovery_effect: Callable[
            [ModelRunUnitOfWork, ModelRun, str, str], Awaitable[None]
        ]
        | None = None,
    ) -> ModelRun:
        """Adopt an out-of-band output for an exact ModelRun.

        `external_turn_id` is the verified external assistant turn id captured
        from the exact ChatGPT target.  It is the only value allowed to become
        `ModelConversationTurn.external_turn_id`: a manual import passes `None`
        rather than inventing an identity, and it is never substituted by
        `run.response_id`, the bridge run id or a browser target id -- none of
        those can route a later CONTINUE.
        """
        digest = hashlib.sha256(content).hexdigest()
        declared_lost_before_archive = False
        async with self._uow_factory() as uow:
            existing = await uow.model_runs.get(run_id)
            if existing is None:
                raise ModelGatewayError(f"Model run {run_id} does not exist")
            if _was_declared_lost(existing):
                declared_lost_before_archive = True
            else:
                if (
                    bridge_response_id
                    and existing.response_id
                    and existing.response_id != bridge_response_id
                ):
                    raise ModelGatewayError("Recovered response identity does not match")
                recovery = (existing.error_details or {}).get("recovery")
                if (
                    existing.status is ModelRunStatus.SUCCEEDED
                    and existing.raw_output_sha256 == digest
                    and isinstance(recovery, dict)
                    and recovery.get("provenance") == provenance
                    and recovery.get("source_model_run_id")
                    == (str(source_model_run_id) if source_model_run_id else None)
                ):
                    if bridge_response_id and existing.response_id != bridge_response_id:
                        if existing.response_id is not None:
                            raise ModelGatewayError("Recovered response identity does not match")
                        existing.response_id = bridge_response_id
                        await uow.model_runs.save(existing)
                        await uow.commit()
                    return existing
                if existing.status is ModelRunStatus.SUCCEEDED and isinstance(recovery, dict):
                    raise ModelGatewayError("Recovered output conflicts with an existing adoption")
                allowed = {ModelRunStatus.NEEDS_REVIEW}
                if provenance in {"manual_import", "visible_recovery"}:
                    allowed |= {
                        ModelRunStatus.WAITING_BACKGROUND,
                        ModelRunStatus.FAILED,
                    }
                if (
                    provenance == "visible_recovery"
                    and existing.backend is ModelBackend.CHATGPT_BRIDGE
                    and existing.status is ModelRunStatus.RUNNING
                    and existing.submission_state
                    in {
                        ModelSubmissionState.EXTERNAL_STATE_UNKNOWN,
                        ModelSubmissionState.SUBMISSION_IN_PROGRESS,
                    }
                ):
                    allowed.add(ModelRunStatus.RUNNING)
                if existing.status not in allowed:
                    raise ModelGatewayError("ModelRun is not eligible for this recovery")
        if declared_lost_before_archive:
            reference = await self._output_store.store(
                content, mime_type="text/markdown; charset=utf-8"
            )
            rejection = ModelOutputRejection(
                model_run_id=run_id,
                path=("recovery",),
                error_type="operator_abandoned_late_recovery",
                value_sha256=digest,
                raw_output_reference=reference,
            )
            async with self._uow_factory() as uow:
                already_recorded = any(
                    item.error_type == rejection.error_type
                    and item.value_sha256 == rejection.value_sha256
                    for item in await uow.model_output_rejections.list_for_run(run_id)
                )
                if not already_recorded:
                    await uow.model_output_rejections.append(rejection)
                    await uow.commit()
            raise ModelRecoveryDiscardedError(
                "Recovered output was recorded as a late response after the operator "
                "declared this run lost"
            )
        reference = await self._output_store.store(
            content, mime_type="text/markdown; charset=utf-8"
        )
        async with self._uow_factory() as uow:
            run = await uow.model_runs.get_for_update(run_id)
            if run is None:
                raise ModelGatewayError(f"Model run {run_id} does not exist")
            if _was_declared_lost(run):
                rejection = ModelOutputRejection(
                    model_run_id=run_id,
                    path=("recovery",),
                    error_type="operator_abandoned_late_recovery",
                    value_sha256=digest,
                    raw_output_reference=reference,
                )
                already_recorded = any(
                    item.error_type == rejection.error_type
                    and item.value_sha256 == rejection.value_sha256
                    for item in await uow.model_output_rejections.list_for_run(run_id)
                )
                if not already_recorded:
                    await uow.model_output_rejections.append(rejection)
                    await uow.commit()
                raise ModelRecoveryDiscardedError(
                    "Recovered output was recorded as a late response after the operator "
                    "declared this run lost"
                )
            if bridge_response_id and run.response_id and run.response_id != bridge_response_id:
                raise ModelGatewayError("Recovered response identity does not match")
            recovery = (run.error_details or {}).get("recovery")
            if run.status is ModelRunStatus.SUCCEEDED and isinstance(recovery, dict):
                if run.raw_output_sha256 != digest:
                    raise ModelGatewayError("Recovered output conflicts with an existing adoption")
                if recovery.get("provenance") != provenance or recovery.get(
                    "source_model_run_id"
                ) != (str(source_model_run_id) if source_model_run_id else None):
                    raise ModelGatewayError("Recovered output conflicts with an existing adoption")
                if bridge_response_id and run.response_id != bridge_response_id:
                    if run.response_id is not None:
                        raise ModelGatewayError("Recovered response identity does not match")
                    run.response_id = bridge_response_id
                    await uow.model_runs.save(run)
                    await uow.commit()
                return run
            run.adopt_recovery(
                output_reference=reference,
                output_sha256=digest,
                output_chars=len(content.decode(errors="replace")),
                provenance=provenance,
                actor_id=actor_id,
                reason=recovery_reason,
                bridge_response_id=bridge_response_id,
                source_model_run_id=source_model_run_id,
            )
            await uow.model_runs.save(run)
            # Conversation turns pre-persist their exact ModelRun before the
            # bridge submission.  When recovery adopts that run, close the
            # same turn from the archived bytes so a same-generation stage
            # resume consumes the answer without replaying the prompt.
            turns = getattr(uow, "model_conversation_turns", None)
            conversations = getattr(uow, "model_conversations", None)
            find_turn = getattr(turns, "get_by_model_run_id", None)
            get_conversation = getattr(conversations, "get_for_update", None)
            save_turn = getattr(turns, "save", None)
            save_conversation = getattr(conversations, "save", None)
            if all(
                callable(operation)
                for operation in (find_turn, get_conversation, save_turn, save_conversation)
            ):
                assert callable(find_turn)
                assert callable(get_conversation)
                assert callable(save_turn)
                assert callable(save_conversation)
                turn = await find_turn(run.id)
                if turn is not None and turn.status in {
                    ConversationTurnStatus.RUNNING,
                    ConversationTurnStatus.NEEDS_REVIEW,
                }:
                    conversation = await get_conversation(turn.conversation_id)
                    if conversation is not None:
                        turn.adopt_recovery_output(
                            output_blob_reference=reference,
                            output_sha256=digest,
                            external_turn_id=external_turn_id,
                            recovery_audit=(
                                {
                                    "provenance": provenance,
                                    "actor_id": actor_id,
                                    "reason": recovery_reason,
                                    "sha256": digest,
                                }
                                if recovery_reason is not None
                                else None
                            ),
                        )
                        conversation.finish_turn(
                            turn.id,
                            external_locator=conversation.external_locator,
                        )
                        await save_turn(turn)
                        await save_conversation(conversation)
            if atomic_recovery_effect is not None:
                await atomic_recovery_effect(uow, run, reference, digest)
            await uow.commit()
            return run

    async def link_recovery_child(self, parent_run_id: UUID, child_run_id: UUID) -> None:
        async with self._uow_factory() as uow:
            run = await uow.model_runs.get_for_update(parent_run_id)
            if run is None or run.status is not ModelRunStatus.NEEDS_REVIEW:
                raise ModelGatewayError("Parent ModelRun is not recoverable")
            run.error_details = {
                **(run.error_details or {}),
                "recovery_child_model_run_id": str(child_run_id),
            }
            run.updated_at = datetime.now(UTC)
            await uow.model_runs.save(run)
            await uow.commit()

    async def create_manual_research_output(
        self,
        run_id: UUID,
        content: bytes,
        *,
        evidence_pack_hash: str,
        actor_id: str,
        operation: str = "manual_import",
    ) -> ModelRun:
        """Record user Markdown as a ModelRun marked manual_import; no API call."""
        digest = hashlib.sha256(content).hexdigest()

        async with self._uow_factory() as uow:
            existing = await uow.model_runs.get(run_id)
            if existing is not None:
                if (
                    existing.raw_output_sha256 == digest
                    and existing.status is ModelRunStatus.SUCCEEDED
                ):
                    recovery = (existing.error_details or {}).get("recovery")
                    if isinstance(recovery, dict) and recovery.get("provenance") == "manual_import":
                        return existing
                raise ModelGatewayError(f"Model run {run_id} already exists with different content")

        reference = await self._output_store.store(
            content, mime_type="text/markdown; charset=utf-8"
        )

        # Close via domain methods rather than setting a dozen terminal fields here.
        async with self._uow_factory() as uow:
            run = ModelRun(
                id=run_id,
                provider=ModelProvider.FAKE,
                model_role=ModelRole.RESEARCH,
                requested_model="manual-import",
                actual_model_version="manual-import",
                prompt_template_id="manual-import",
                prompt_template_version="1.0",
                # No prompt was submitted: hash of the empty string.
                authorized_input_hash=hashlib.sha256(b"").hexdigest(),
                evidence_pack_hash=evidence_pack_hash,
                parameters={"operation": operation},
            )
            run.succeed_manual_import(
                output_reference=reference,
                output_sha256=digest,
                output_chars=len(content.decode(errors="replace")),
                actor_id=actor_id,
            )
            await uow.model_runs.add(run)
            await uow.commit()
            return run

    async def record_output_diagnostics(
        self,
        run_id: UUID,
        *,
        normalized_reference: str | None,
        normalized_sha256: str | None,
        parser_stage: str,
        normalization_version: str | None,
        transformations: tuple[str, ...],
        validation_errors: tuple[dict[str, Any], ...],
        json_error_line: int | None = None,
        json_error_column: int | None = None,
    ) -> None:
        async with self._uow_factory() as uow:
            run = await uow.model_runs.get_for_update(run_id)
            if run is None:
                raise ModelGatewayError(f"Model run {run_id} does not exist")
            run.normalized_output_reference = normalized_reference
            run.normalized_output_sha256 = normalized_sha256
            run.parser_stage = parser_stage[:64]
            run.normalization_version = normalization_version
            run.transformations = transformations
            run.validation_errors = validation_errors
            run.json_error_line = json_error_line
            run.json_error_column = json_error_column
            await uow.model_runs.save(run)
            if run.raw_output_reference:
                for item in validation_errors:
                    await uow.model_output_rejections.append(
                        ModelOutputRejection(
                            model_run_id=run_id,
                            path=tuple(str(part) for part in item.get("path", [])),
                            error_type=str(item.get("code", "validation_error"))[:128],
                            value_sha256=str(item.get("value_sha256", "0" * 64)),
                            raw_output_reference=run.raw_output_reference,
                        )
                    )
            await uow.commit()

    def build_run(
        self,
        request: ModelRequest,
        role: ModelRole,
        *,
        structured_output: bool = False,
    ) -> ModelRun:
        requires_structured_output = structured_output or role is ModelRole.STRUCTURED_EXTRACTION
        adapter = self._router.select(request, role, structured_output=requires_structured_output)
        _ensure_capabilities(adapter, request, structured_output=requires_structured_output)
        safe_request = sanitize_model_request(request)
        return ModelRun(
            provider=adapter.provider,
            backend=adapter.backend,
            transport=adapter.transport,
            model_role=role,
            requested_model=adapter.requested_model,
            prompt_template_id=request.prompt_template_id,
            prompt_template_version=request.prompt_template_version,
            authorized_input_hash=safe_request.authorized_input_hash,
            evidence_pack_hash=request.evidence_pack_hash,
            parameters=safe_request.parameters,
            id=request.run_id or uuid4(),
            submission_attempt=request.submission_attempt_offset,
        )

    async def resume(
        self, run_id: UUID, *, output_schema: type[BaseModel] | None = None
    ) -> ModelExecution:
        persisted_success: ModelRun | None = None
        async with self._uow_factory() as uow:
            run = await uow.model_runs.get_for_update(run_id)
            if run is None:
                raise ModelGatewayError(f"Model run {run_id} does not exist")
            if run.status is ModelRunStatus.SUCCEEDED:
                persisted_success = run
            elif run.status is not ModelRunStatus.WAITING_BACKGROUND or not run.response_id:
                raise ModelGatewayError("Model run is not waiting for a background response")
        if persisted_success is not None:
            return await self._persisted_execution(persisted_success, output_schema=output_schema)
        async with self._uow_factory() as uow:
            run = await uow.model_runs.get_for_update(run_id)
            if (
                run is None
                or run.status is not ModelRunStatus.WAITING_BACKGROUND
                or not run.response_id
            ):
                raise ModelGatewayError("Model run is not waiting for a background response")
            adapter = self._router.by_backend(
                run.backend,
                run.model_role,
                structured_output=(
                    output_schema is not None or run.model_role is ModelRole.STRUCTURED_EXTRACTION
                ),
            )
            if (
                adapter.provider is not run.provider
                or adapter.backend is not run.backend
                or adapter.transport is not run.transport
            ):
                raise ModelGatewayError("Persisted ModelRun backend/transport is not configured")
            now = self._clock()
            elapsed_ms = max(0, int((now - run.started_at).total_seconds() * 1000))
            wait_budget = self._background_wait_timeout_seconds_by_role.get(
                run.model_role, self._background_wait_timeout_seconds
            )
            idle_budget = self._background_idle_timeout_seconds_by_role.get(
                run.model_role, self._background_idle_timeout_seconds
            )
            try:
                result = await adapter.resume(
                    run.response_id, role=run.model_role, output_schema=output_schema
                )
                if result.status is AdapterResultStatus.WAITING_BACKGROUND:
                    background_status = str(result.metadata.get("background_status", "unknown"))
                    progress = (
                        result.metadata.get("bridge_progress", {})
                        if isinstance(result.metadata.get("bridge_progress"), dict)
                        else {}
                    )
                    now = self._clock()
                    editorial = _is_editorial_run(run)
                    last_progress_at = (
                        now
                        if editorial
                        else _record_background_wait_state(
                            run, progress=progress, bridge_status=background_status, now=now
                        )
                    )
                    run.wait_for_background(
                        response_id=result.response_id or run.response_id,
                        actual_model_version=result.actual_model_version,
                        usage=result.usage,
                    )
                    if editorial:
                        run.error_details = None
                    elapsed_seconds = max(0.0, (now - run.started_at).total_seconds())
                    idle_seconds = max(0.0, (now - last_progress_at).total_seconds())
                    diagnostic_code: str | None = None
                    if elapsed_seconds >= wait_budget:
                        diagnostic_code = "model_background_safety_ceiling_exceeded"
                    elif not editorial and progress and idle_seconds >= idle_budget:
                        diagnostic_code = "model_background_progress_stalled"
                    if diagnostic_code is not None:
                        details = (
                            editorial_model_run_error_details(diagnostic_code, run.submission_state)
                            if _is_editorial_run(run)
                            else {
                                "diagnostic_code": diagnostic_code,
                                "bridge_status": background_status,
                                "bridge_response_id": result.response_id or run.response_id,
                                "bridge_progress": _sanitize_mapping(progress),
                                "elapsed_seconds": int(elapsed_seconds),
                                "idle_seconds": int(idle_seconds),
                                "idle_timeout_seconds": idle_budget,
                                "wait_safety_ceiling_seconds": wait_budget,
                                "last_progress_at": last_progress_at.isoformat(),
                            }
                        )
                        run.mark_external_state_unknown()
                        run.require_review(
                            diagnostic_code,
                            "La réponse du modèle n'a pas progressé dans "
                            "la fenêtre d'attente prévue."
                            if diagnostic_code == "model_background_progress_stalled"
                            else "La réponse du modèle a atteint son plafond de sécurité.",
                            details=details,
                            response_id=result.response_id or run.response_id,
                        )
                        await uow.model_runs.save(run)
                        await uow.commit()
                        return ModelExecution(run, metadata=details or {})
                    await uow.model_runs.save(run)
                    await uow.commit()
                    raise BackgroundResponsePendingError(
                        "Background response is still pending",
                        response_id=result.response_id or run.response_id,
                        background_status=background_status,
                        progress=progress,
                    )
                if result.status is AdapterResultStatus.NEEDS_REVIEW:
                    run.mark_external_state_unknown()
                    code = (
                        ModelSubmissionReconciliationRequiredError.code
                        if _is_editorial_run(run)
                        else str(result.metadata.get("reason", "no_final_answer"))
                    )
                    details = (
                        editorial_model_run_error_details(code, run.submission_state)
                        if _is_editorial_run(run)
                        else result.metadata
                    )
                    run.require_review(
                        code,
                        "ChatGPT s'est arrêté sans produire de réponse finale.",
                        details=details,
                        response_id=result.response_id or run.response_id,
                    )
                    await uow.model_runs.save(run)
                    await uow.commit()
                    return ModelExecution(
                        run=run,
                        output_text=None,
                        conversation=result.conversation,
                        metadata=(
                            {"reason": "no_final_answer", "bridge_status": "needs_review"}
                            if _is_editorial_run(run)
                            else {**result.metadata, "bridge_status": "needs_review"}
                        ),
                    )
                execution = await self._complete_run(run, result, duration_ms=elapsed_ms)
                await uow.model_runs.save(run)
                await uow.commit()
                return execution
            except BackgroundResponsePendingError:
                raise
            except Exception as exc:
                editorial = _is_editorial_run(run)
                failure_code, failure_message, editorial_details = (
                    _editorial_failure_fields(run, exc) if editorial else ("", "", None)
                )
                details = editorial_details if editorial else _error_details(exc)
                verified_terminal_failure = _is_verified_terminal_background_failure(exc, run)
                requires_reconciliation = (
                    _submission_may_have_started(exc) and not verified_terminal_failure
                )
                if requires_reconciliation:
                    run.mark_external_state_unknown()
                    run.require_review(
                        ModelSubmissionReconciliationRequiredError.code,
                        _MODEL_SUBMISSION_RECONCILIATION_MESSAGE,
                        details=_reconciliation_details(
                            run,
                            exc=exc,
                            request_id=run.bridge_request_id,
                            editorial=editorial,
                        ),
                        response_id=getattr(exc, "bridge_run_id", None) or run.response_id,
                    )
                else:
                    if verified_terminal_failure:
                        run.mark_verified_terminal_failure(
                            response_id=getattr(exc, "bridge_run_id", None) or run.response_id
                        )
                    run.fail(
                        failure_code
                        if editorial
                        else str(getattr(exc, "code", "model_resume_failed")),
                        failure_message if editorial else _public_error(exc),
                        details=details,
                    )
                await uow.model_runs.save(run)
                await uow.commit()
                if requires_reconciliation:
                    return ModelExecution(run, metadata=run.error_details or {})
                raise

    async def _execute(
        self,
        request: ModelRequest,
        role: ModelRole,
        *,
        output_schema: type[BaseModel] | None = None,
    ) -> ModelExecution:
        editorial_discussion = _is_editorial_request(request)
        # Le choix de l'adapter et sa validation portent sur la même exigence :
        # un draft avec schéma doit atteindre un adapter structured.
        requires_structured_output = (
            output_schema is not None or role is ModelRole.STRUCTURED_EXTRACTION
        )
        adapter = self._router.select(request, role, structured_output=requires_structured_output)
        _ensure_capabilities(adapter, request, structured_output=requires_structured_output)
        safe_request = sanitize_model_request(request)
        timeout_map = (
            self._bridge_wait_timeout_seconds_by_role
            if adapter.backend is ModelBackend.CHATGPT_BRIDGE
            else self._request_timeout_seconds_by_role
        )
        role_timeout = timeout_map.get(role)
        request_timeout = safe_request.timeout_seconds
        effective_timeout = min(
            (value for value in (role_timeout, request_timeout) if value is not None),
            default=None,
        )
        if effective_timeout is not None:
            safe_request = replace(safe_request, timeout_seconds=effective_timeout)
        # An explicit caller deadline on Bridge requests is a hard whole-
        # operation bound. Role defaults and non-Bridge limits remain adapter
        # transport timeouts; making them total deadlines would widen this path.
        enforce_hard_deadline = (
            adapter.backend is ModelBackend.CHATGPT_BRIDGE and request.timeout_seconds is not None
        )
        run = self.build_run(request, role, structured_output=requires_structured_output)
        persisted_success: ModelRun | None = None
        resume_run_id: UUID | None = None
        async with self._uow_factory() as uow:
            existing = await uow.model_runs.get_for_update(run.id) if request.run_id else None
            if existing is None:
                await uow.model_runs.add(run)
            elif (
                existing.authorized_input_hash != run.authorized_input_hash
                or existing.provider is not run.provider
                or existing.backend is not run.backend
                or existing.transport is not run.transport
                or existing.model_role is not run.model_role
            ):
                raise ModelGatewayError("Existing ModelRun does not match this request")
            else:
                run = existing
            if existing is not None:
                if run.status is ModelRunStatus.SUCCEEDED:
                    persisted_success = run
                elif run.status is ModelRunStatus.WAITING_BACKGROUND:
                    # A submitted background request is reconciled, never posted again.
                    if run.response_id:
                        resume_run_id = run.id
                    else:
                        raise ModelGatewayError(
                            "Model run needs reconciliation before resubmission"
                        )
                elif run.status is ModelRunStatus.RUNNING:
                    # RUNNING covers two very different situations:
                    # - EXTERNAL_STATE_UNKNOWN: the prompt may already be in flight at
                    #   the provider. Posting again could double-submit, so this is
                    #   never resubmitted — it is immediately sealed for
                    #   reconciliation.
                    # - NOT_SUBMITTED: ModelConversationService.add_turn pre-persists
                    #   the ModelRun (for its FK) before ever calling the gateway.
                    #   Nothing has been sent to a provider yet, so this is a first
                    #   submission, not a replay, and is allowed exactly once.
                    if run.submission_state is not ModelSubmissionState.NOT_SUBMITTED:
                        details = _reconciliation_details(
                            run, editorial=_is_editorial_request(request)
                        )
                        self._diagnostics.record(
                            event="model.reconciliation_required",
                            run_id=run.id,
                            provider=run.provider.value if run.provider else None,
                            role=run.model_role.value if run.model_role else None,
                            status=run.status.value,
                            submission_state=run.submission_state.value,
                            prompt_template_id=run.prompt_template_id,
                            prompt_template_version=run.prompt_template_version,
                            correlation_id=get_correlation_id(),
                            recovery_action="reconciliation_required",
                        )
                        run.require_review(
                            ModelSubmissionReconciliationRequiredError.code,
                            _MODEL_SUBMISSION_RECONCILIATION_MESSAGE,
                            details=details,
                        )
                        await uow.model_runs.save(run)
                        await uow.commit()
                        raise ModelSubmissionReconciliationRequiredError(
                            details=details, model_run_id=run.id
                        )
                    self._diagnostics.record(
                        event="model.initial_submission_claim",
                        run_id=run.id,
                        provider=run.provider.value if run.provider else None,
                        role=run.model_role.value if run.model_role else None,
                        previous_status=run.status.value,
                        previous_submission_state=run.submission_state.value,
                        prompt_template_id=run.prompt_template_id,
                        prompt_template_version=run.prompt_template_version,
                        correlation_id=get_correlation_id(),
                        recovery_action="initial_submission_claim",
                    )
                elif run.status is ModelRunStatus.NEEDS_REVIEW:
                    self._diagnostics.record(
                        event="model.reconciliation_required",
                        run_id=run.id,
                        provider=run.provider.value if run.provider else None,
                        role=run.model_role.value if run.model_role else None,
                        status=run.status.value,
                        submission_state=run.submission_state.value,
                        prompt_template_id=run.prompt_template_id,
                        prompt_template_version=run.prompt_template_version,
                        correlation_id=get_correlation_id(),
                        recovery_action="reconciliation_required",
                    )
                    if run.error_code == ModelSubmissionReconciliationRequiredError.code:
                        raise ModelSubmissionReconciliationRequiredError(
                            details=run.error_details, model_run_id=run.id
                        )
                    raise ModelGatewayError("Model run needs reconciliation before resubmission")
                elif run.status is ModelRunStatus.FAILED:
                    if not (
                        request.allow_failed_resubmit
                        and run.submission_state is ModelSubmissionState.NOT_SUBMITTED
                    ):
                        raise ModelGatewayError("Failed ModelRun is not safe to resubmit")
                    run.restart_after_certain_pre_submission_failure()
                    await uow.model_runs.save(run)
                elif run.status is ModelRunStatus.BLOCKED:
                    raise ModelGatewayError("Blocked ModelRun cannot be resubmitted")
            if (
                persisted_success is None
                and resume_run_id is None
                and adapter.is_external
                and not request.external_llm_allowed
            ):
                run.fail(
                    "external_llm_blocked",
                    "La politique de diffusion interdit cet appel externe.",
                    blocked=True,
                )
                await uow.model_runs.save(run)
                await uow.commit()
                raise ExternalModelBlockedError(run.error_message)
            if persisted_success is None and resume_run_id is None:
                run.begin_submission_attempt(
                    bridge_request_id=_next_bridge_request_id(run, adapter)
                )
                await uow.model_runs.save(run)
            await uow.commit()

        if persisted_success is not None:
            return await self._persisted_execution(persisted_success, output_schema=output_schema)
        if resume_run_id is not None:
            return await self.resume(resume_run_id, output_schema=output_schema)

        # A new submission gets a new bridge identity. Transport retries reuse
        # this exact key because the adapter receives it as request_id.
        request_id = run.bridge_request_id
        if adapter.backend is ModelBackend.CHATGPT_BRIDGE and request_id is None:
            raise ModelGatewayError("Model submission attempt was not allocated")
        if request_id is None:
            # Every other adapter still receives a per-attempt key: the OpenAI
            # Responses adapter sends it as its idempotency key.
            request_id = f"{run.id}:a{run.submission_attempt}"
        safe_request = replace(safe_request, request_id=request_id)
        retries_left = _BRIDGE_TERMINAL_FAILURE_RETRIES
        while True:
            started = time.monotonic()
            try:
                # The durable request identity is already committed, but no
                # generation POST has happened. A cheap capability probe can
                # fail here without losing the identity or resubmitting.
                await self.preflight(request, role, structured_output=requires_structured_output)
                if safe_request.timeout_seconds is None or not enforce_hard_deadline:
                    result = await adapter.invoke(
                        safe_request, role=role, output_schema=output_schema
                    )
                else:
                    invoke_started = time.monotonic()
                    timeout_scope = asyncio.timeout(safe_request.timeout_seconds)
                    try:
                        async with timeout_scope:
                            result = await adapter.invoke(
                                safe_request, role=role, output_schema=output_schema
                            )
                    except TimeoutError as exc:
                        if not timeout_scope.expired():
                            raise
                        raise ModelExecutionDeadlineExceeded(
                            "The model operation exceeded its bounded execution deadline."
                        ) from exc
                    if time.monotonic() - invoke_started > safe_request.timeout_seconds:
                        raise ModelExecutionDeadlineExceeded(
                            "The model operation returned after its bounded execution deadline."
                        )
                async with self._uow_factory() as uow:
                    persisted = await uow.model_runs.get_for_update(run.id)
                    if persisted is None:
                        raise ModelGatewayError(f"Model run {run.id} disappeared")
                    if result.status is AdapterResultStatus.WAITING_BACKGROUND:
                        if not result.response_id:
                            raise ModelGatewayError("Background adapter omitted response id")
                        background_status = str(result.metadata.get("background_status", "unknown"))
                        progress = (
                            result.metadata.get("bridge_progress", {})
                            if isinstance(result.metadata.get("bridge_progress"), dict)
                            else {}
                        )
                        persisted.wait_for_background(
                            response_id=result.response_id,
                            actual_model_version=result.actual_model_version,
                            usage=result.usage,
                        )
                        if editorial_discussion:
                            persisted.error_details = None
                        else:
                            _record_background_wait_state(
                                persisted,
                                progress=progress,
                                bridge_status=background_status,
                                now=self._clock(),
                            )
                        await uow.model_runs.save(persisted)
                        await uow.commit()
                        return ModelExecution(persisted)
                    if result.status is AdapterResultStatus.NEEDS_REVIEW:
                        persisted.mark_external_state_unknown()
                        review_code = (
                            ModelSubmissionReconciliationRequiredError.code
                            if editorial_discussion
                            else str(result.metadata.get("reason", "no_final_answer"))
                        )
                        review_details = (
                            editorial_model_run_error_details(
                                review_code, persisted.submission_state
                            )
                            if editorial_discussion
                            else result.metadata
                        )
                        persisted.require_review(
                            review_code,
                            "ChatGPT s'est arrêté sans produire de réponse finale.",
                            details=review_details,
                            response_id=result.response_id or persisted.response_id,
                        )
                        await uow.model_runs.save(persisted)
                        await uow.commit()
                        return ModelExecution(
                            run=persisted,
                            output_text=None,
                            conversation=result.conversation,
                            metadata=(
                                {"reason": "no_final_answer", "bridge_status": "needs_review"}
                                if editorial_discussion
                                else dict(result.metadata)
                            ),
                        )
                    execution = await self._complete_run(
                        persisted,
                        result,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                    )
                    await uow.model_runs.save(persisted)
                    await uow.commit()
                    return execution
            except asyncio.CancelledError:
                if (
                    adapter.backend is ModelBackend.CHATGPT_BRIDGE
                    and bridge_submission_has_started() is False
                ):
                    async with self._uow_factory() as uow:
                        persisted = await uow.model_runs.get_for_update(run.id)
                        if (
                            persisted is not None
                            and persisted.status is ModelRunStatus.RUNNING
                            and persisted.submission_state
                            in {
                                ModelSubmissionState.SUBMISSION_IN_PROGRESS,
                                ModelSubmissionState.EXTERNAL_STATE_UNKNOWN,
                            }
                        ):
                            persisted.submission_state = ModelSubmissionState.NOT_SUBMITTED
                            await uow.model_runs.save(persisted)
                            await uow.commit()
                raise
            except Exception as exc:
                editorial_discussion = _is_editorial_request(request)
                error_code = str(getattr(exc, "code", "model_call_failed"))
                if editorial_discussion:
                    error_code = editorial_model_run_error_code(error_code)
                failure_fields = (
                    {"error_type": type(exc).__name__} if editorial_discussion else {"error": exc}
                )
                self._diagnostics.record_failure(
                    event="model.call_failed",
                    run_id=run.id,
                    stage=request.prompt_template_id,
                    correlation_id=get_correlation_id(),
                    error_code=error_code,
                    **failure_fields,
                    provider=run.provider.value if run.provider else None,
                    model_role=role.value,
                    routing_hint=request.routing_hint.value,
                    background=request.background,
                    conversation_mode=(request.conversation.mode if request.conversation else None),
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                )
                if (
                    retries_left > 0
                    and not request.attachments
                    and _is_confirmed_terminal_bridge_failure(exc, request)
                ):
                    retries_left -= 1
                    reopened = await self._reopen_after_terminal_failure(run.id, exc)
                    if reopened is not None:
                        run = reopened
                        safe_request = replace(safe_request, request_id=run.bridge_request_id)
                        await asyncio.sleep(_BRIDGE_TERMINAL_FAILURE_RETRY_DELAY_SECONDS)
                        continue
                reconciliation_error: ModelSubmissionReconciliationRequiredError | None = None
                async with self._uow_factory() as uow:
                    persisted = await uow.model_runs.get_for_update(run.id)
                    if persisted and persisted.status in {
                        ModelRunStatus.RUNNING,
                        ModelRunStatus.WAITING_BACKGROUND,
                    }:
                        safe_code, safe_message, safe_details = (
                            _editorial_failure_fields(persisted, exc)
                            if editorial_discussion
                            else ("", "", None)
                        )
                        if _is_confirmed_terminal_bridge_failure(exc, request):
                            persisted.mark_verified_terminal_failure(
                                response_id=getattr(exc, "bridge_run_id", None)
                            )
                            persisted.fail(
                                safe_code
                                if editorial_discussion
                                else str(getattr(exc, "code", "model_call_failed")),
                                safe_message if editorial_discussion else _public_error(exc),
                                details=safe_details
                                if editorial_discussion
                                else _error_details(exc),
                            )
                        elif _is_certain_pre_submission_failure(exc):
                            # Only an explicit proof that the provider was not
                            # reached permits the FAILED/NOT_SUBMITTED state.
                            persisted.submission_state = ModelSubmissionState.NOT_SUBMITTED
                            persisted.fail(
                                safe_code
                                if editorial_discussion
                                else str(getattr(exc, "code", "model_call_failed")),
                                safe_message if editorial_discussion else _public_error(exc),
                                details=safe_details
                                if editorial_discussion
                                else _error_details(exc),
                            )
                        elif _submission_may_have_started(exc):
                            details = _reconciliation_details(
                                persisted,
                                exc=exc,
                                request_id=safe_request.request_id,
                                editorial=editorial_discussion,
                            )
                            persisted.require_review(
                                ModelSubmissionReconciliationRequiredError.code,
                                _MODEL_SUBMISSION_RECONCILIATION_MESSAGE,
                                details=details,
                                response_id=getattr(exc, "bridge_run_id", None),
                            )
                            reconciliation_error = ModelSubmissionReconciliationRequiredError(
                                details=details, model_run_id=persisted.id
                            )
                        else:
                            safe_code, safe_message, safe_details = (
                                _editorial_failure_fields(persisted, exc)
                                if editorial_discussion
                                else ("", "", None)
                            )
                            persisted.fail(
                                safe_code
                                if editorial_discussion
                                else str(getattr(exc, "code", "model_call_failed")),
                                safe_message if editorial_discussion else _public_error(exc),
                                details=safe_details
                                if editorial_discussion
                                else _error_details(exc),
                            )
                        await uow.model_runs.save(persisted)
                        await uow.commit()
                if reconciliation_error is not None:
                    raise reconciliation_error from exc
                raise

    async def _reopen_after_terminal_failure(self, run_id: UUID, exc: Exception) -> ModelRun | None:
        async with self._uow_factory() as uow:
            persisted = await uow.model_runs.get_for_update(run_id)
            if persisted is None or persisted.status is not ModelRunStatus.RUNNING:
                return None
            persisted.mark_verified_terminal_failure(
                response_id=getattr(exc, "bridge_run_id", None)
            )
            persisted.reopen_after_confirmed_terminal_failure()
            attempt = persisted.begin_submission_attempt(
                bridge_request_id=(
                    f"{persisted.id}:a{persisted.submission_attempt + 1}"
                    if persisted.backend is ModelBackend.CHATGPT_BRIDGE
                    else None
                )
            )
            await uow.model_runs.save(persisted)
            await uow.commit()
        editorial = _is_editorial_run(persisted)
        diagnostic_fields: dict[str, Any] = {
            "error_code": (
                editorial_model_run_error_code(getattr(exc, "code", "model_call_failed"))
                if editorial
                else str(getattr(exc, "code", "model_call_failed"))
            ),
        }
        if not editorial:
            diagnostic_fields["failed_bridge_run_id"] = getattr(exc, "bridge_run_id", None)
        self._diagnostics.record(
            event="model.bridge_attempt_retried",
            run_id=run_id,
            **diagnostic_fields,
            next_attempt=attempt,
            correlation_id=get_correlation_id(),
        )
        return persisted

    async def _persisted_execution(
        self, run: ModelRun, *, output_schema: type[BaseModel] | None
    ) -> ModelExecution:
        """Return archived output.  Terminal runs never reach an adapter again."""
        reference = run.raw_output_reference or (
            run.output_references[0] if run.output_references else None
        )
        if reference is None:
            raise ModelGatewayError("Succeeded ModelRun has no persisted output")
        max_bytes = (
            None if run.backend is ModelBackend.CHATGPT_BRIDGE else self._model_output_max_bytes
        )
        content = await self._output_store.read(reference, max_bytes=max_bytes)
        text = content.decode("utf-8")
        structured = validate_structured_output(text, output_schema) if output_schema else None
        return ModelExecution(
            run,
            output_text=text,
            structured_output=structured,
            metadata={"checkpoint": "hit", "recovery_action": "persisted_output"},
        )

    async def _complete_run(
        self, run: ModelRun, result: AdapterResult, *, duration_ms: int
    ) -> ModelExecution:
        if result.structured_output is not None:
            content = result.structured_output.model_dump_json().encode()
            mime_type = "application/json"
        elif result.output_text is not None:
            content = result.output_text.encode()
            mime_type = "text/plain; charset=utf-8"
        else:
            raise ModelGatewayError("Completed adapter response has no output")
        output_reference = await self._output_store.store(content, mime_type=mime_type)
        run.raw_output_reference = output_reference
        run.raw_output_sha256 = hashlib.sha256(content).hexdigest()
        run.raw_output_chars = len(content.decode(errors="replace"))
        run.serializer_version = _optional_metadata_text(result.metadata, "serializer_version")
        citations = result.metadata.get("visible_citations")
        run.visible_citations = (
            tuple(item for item in citations if isinstance(item, dict))
            if isinstance(citations, list)
            else ()
        )
        if (
            _is_editorial_run(run)
            and result.conversation is not None
            and result.conversation.verified
            and result.conversation.turn_id
            and len(result.conversation.turn_id) <= 255
        ):
            run.parameters = {
                **run.parameters,
                EDITORIAL_BRIDGE_TURN_ID_PARAMETER: result.conversation.turn_id,
            }
        run.citation_count = len(citations) if isinstance(citations, list) else 0
        run.extracted_url_count = (
            len(
                {
                    item.get("canonical_url")
                    for item in citations
                    if isinstance(item, dict) and isinstance(item.get("canonical_url"), str)
                }
            )
            if isinstance(citations, list)
            else 0
        )
        run.succeed(
            actual_model_version=result.actual_model_version,
            duration_ms=duration_ms,
            usage=result.usage,
            output_references=(output_reference,),
            response_id=result.response_id,
        )
        return ModelExecution(
            run,
            output_text=result.output_text,
            structured_output=result.structured_output,
            conversation=result.conversation,
            metadata=dict(result.metadata),
        )


_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{8,}"),
    re.compile(r"(?i)\b(api[_-]?key|password|secret|token)\s*[:=]\s*\S+"),
)
_INTERNAL_PATH = re.compile(r"(?<!\w)/(?:home|srv|opt|var|tmp)/[^\s,;]+")
_SENSITIVE_KEYS = (
    "secret",
    "token",
    "password",
    "api_key",
    "apikey",
    "internal_path",
    "actor_id",
    "correlation_id",
    "tenant_id",
)
_CERTAIN_PRE_SUBMISSION_CODES = frozenset(
    {
        "bridge_auth_failed",
        "bridge_rate_limited",
        # A connection failure occurs before the bridge can receive the
        # request, so its deterministic ModelRun is safe to resubmit.
        "bridge_unreachable",
    }
)


def _ensure_capabilities(
    adapter: ModelAdapter, request: ModelRequest, *, structured_output: bool = False
) -> None:
    capabilities = adapter.capabilities
    unsupported: list[str] = []
    if request.web_search and not capabilities.web_search:
        unsupported.append("web_search")
    if request.background and not capabilities.background:
        unsupported.append("background")
    if request.conversation is not None and not capabilities.conversation:
        unsupported.append("conversation")
    if structured_output and not capabilities.structured_output:
        unsupported.append("structured_output")
    if request.attachments and not capabilities.attachments:
        unsupported.append("attachments")
    if unsupported:
        raise ModelCapabilityError(
            f"Backend {adapter.backend.value} does not support: {', '.join(unsupported)}",
            backend=adapter.backend,
            capability=unsupported[0],
        )


def sanitize_model_request(request: ModelRequest) -> SafeModelRequest:
    for attachment in request.attachments:
        _verify_model_attachment(attachment)
    text = _sanitize_text(request.text)
    metadata = _sanitize_mapping(request.metadata)
    parameters = _sanitize_mapping(request.parameters)
    authorized = {
        "text": text,
        "metadata": metadata,
        "parameters": parameters,
        "web_search": request.web_search,
        "prompt_template_id": request.prompt_template_id,
        "prompt_template_version": request.prompt_template_version,
        "evidence_pack_hash": request.evidence_pack_hash,
        "conversation_id": str(request.conversation.id) if request.conversation else None,
        "conversation_mode": request.conversation.mode if request.conversation else "fresh",
        "expected_turn_id": request.conversation.expected_turn_id if request.conversation else None,
        "parent_turn_id": (
            str(request.conversation.parent_turn_id) if request.conversation else None
        ),
        "previous_head_hash": (
            request.conversation.previous_head_hash if request.conversation else None
        ),
        "expected_profile": request.conversation.expected_profile if request.conversation else None,
        # Hash key kept stable so pre-persisted runs keep their authorized_input_hash.
        "requested_model": request.conversation.ui_model if request.conversation else None,
        "external_id": request.conversation.external_id if request.conversation else None,
    }
    if request.attachments:
        authorized["attachments"] = [
            {
                "element_key": attachment.element_key,
                "mime_type": attachment.mime_type,
                "byte_length": attachment.byte_length,
                "sha256": attachment.sha256,
            }
            for attachment in request.attachments
        ]
    digest = hashlib.sha256(
        json.dumps(authorized, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return SafeModelRequest(
        text=text,
        prompt_template_id=request.prompt_template_id,
        prompt_template_version=request.prompt_template_version,
        evidence_pack_hash=request.evidence_pack_hash,
        routing_hint=request.routing_hint,
        sensitivity=request.sensitivity,
        metadata=metadata,
        parameters=parameters,
        web_search=request.web_search,
        background=request.background,
        authorized_input_hash=digest,
        attachments=request.attachments,
        conversation=request.conversation,
        timeout_seconds=request.timeout_seconds,
        bridge_external_effect_binding=request.bridge_external_effect_binding,
    )


def _verify_model_attachment(attachment: ModelAttachment) -> None:
    if (
        not isinstance(attachment.element_key, str)
        or not attachment.element_key.strip()
        or len(attachment.element_key) > 256
        or not isinstance(attachment.mime_type, str)
        or attachment.mime_type not in _MODEL_ATTACHMENT_MIME_TYPES
        or isinstance(attachment.byte_length, bool)
        or not isinstance(attachment.byte_length, int)
        or not 0 < attachment.byte_length <= _MAX_MODEL_ATTACHMENT_BYTES
        or not isinstance(attachment.sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", attachment.sha256) is None
        or not isinstance(attachment.content, bytes)
        or len(attachment.content) != attachment.byte_length
        or hashlib.sha256(attachment.content).hexdigest() != attachment.sha256
    ):
        raise ModelAttachmentIntegrityError("Model attachment identity or bytes are invalid")


def validate_structured_output(text: str, schema: type[BaseModel]) -> BaseModel:
    try:
        return schema.model_validate_json(text)
    except ValidationError as exc:
        raise StructuredOutputError("Model output does not match the required schema") from exc


def _sanitize_mapping(value: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for key, item in value.items():
        if any(marker in key.lower() for marker in _SENSITIVE_KEYS):
            continue
        if isinstance(item, dict):
            cleaned[key] = _sanitize_mapping(item)
        elif isinstance(item, list):
            cleaned[key] = [
                _sanitize_mapping(part)
                if isinstance(part, dict)
                else _sanitize_text(part)
                if isinstance(part, str)
                else part
                for part in item
            ]
        elif isinstance(item, str):
            cleaned[key] = _sanitize_text(item)
        elif isinstance(item, (int, float, bool)) or item is None:
            cleaned[key] = item
    return cleaned


def _sanitize_text(value: str) -> str:
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub("[REDACTED]", value)
    return _INTERNAL_PATH.sub("[INTERNAL_PATH]", value)


def _contains_binary(value: Any) -> bool:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return True
    if isinstance(value, dict):
        return any(_contains_binary(item) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_binary(item) for item in value)
    return False


def _public_error(exc: Exception) -> str:
    if isinstance(exc, ModelGatewayError):
        return str(exc)[:500]
    return "L'appel au modèle a échoué."


def _is_editorial_request(request: ModelRequest) -> bool:
    return (
        request.metadata.get("editorial_discussion") is True
        or request.prompt_template_id == EDITORIAL_DISCUSSION_PROMPT_ID
    )


def _is_editorial_run(run: ModelRun) -> bool:
    return run.prompt_template_id == EDITORIAL_DISCUSSION_PROMPT_ID


def _editorial_failure_fields(
    run: ModelRun, exc: BaseException
) -> tuple[str, str, dict[str, Any] | None]:
    code = editorial_model_run_error_code(getattr(exc, "code", "editorial_model_call_failed"))
    return (
        code,
        editorial_model_run_error_message(code),
        editorial_model_run_error_details(code, run.submission_state),
    )


def _is_certain_pre_submission_failure(exc: Exception) -> bool:
    submission_state = getattr(exc, "submission_state", None)
    if submission_state == "pre_submission":
        # A Bridge 5xx can carry a stale pre_submission label after the POST
        # reached the server, even when the response omits its phase. Other
        # typed pre-send failures retain their proof and skip reconciliation.
        phase = getattr(exc, "phase", None)
        status_code = getattr(exc, "status_code", None) or 0
        submission_request = getattr(exc, "submission_request", None)
        if getattr(exc, "code", None) == "bridge_server_error" and (
            (phase in {"submission", "submission_confirmation"} and submission_request is not False)
            or (
                status_code >= 500
                and (
                    submission_request is True
                    or (submission_request is None and phase != "preflight")
                )
            )
        ):
            return False
        if getattr(exc, "verified_no_answer", False) is True:
            return True
        return True
    return submission_state is None and getattr(exc, "code", None) in (
        _CERTAIN_PRE_SUBMISSION_CODES
    )


def _is_confirmed_terminal_bridge_failure(exc: Exception, request: ModelRequest) -> bool:
    """The bridge itself closed this stateless attempt as failed.

    A stateless request is a pure function of its prompt, so replaying it after a
    terminal failure can only cost a duplicate generation. Failures that a new
    attempt cannot fix (credentials, idempotency conflict, broken contract) are
    excluded.
    """
    return (
        request.conversation is None
        and getattr(exc, "bridge_status", None) == "failed"
        and bool(getattr(exc, "bridge_run_id", None))
        and getattr(exc, "verified_no_answer", False) is True
        and getattr(exc, "code", None) not in _BRIDGE_NON_REPLAYABLE_CODES
    )


def _is_verified_terminal_background_failure(exc: Exception, run: ModelRun) -> bool:
    """A retrieved background run can fail only when its exact answer is closed."""
    return (
        getattr(exc, "bridge_status", None) == "failed"
        and bool(getattr(exc, "bridge_run_id", None) or run.response_id)
        and getattr(exc, "verified_no_answer", False) is True
        and getattr(exc, "code", None) not in _BRIDGE_NON_REPLAYABLE_CODES
    )


def _record_background_wait_state(
    run: ModelRun,
    *,
    progress: dict[str, Any],
    bridge_status: str,
    now: datetime,
) -> datetime:
    """Persist a safe progress snapshot and when that exact snapshot last changed."""
    details = dict(run.error_details or {})
    previous_value = details.get("background_wait")
    if isinstance(previous_value, dict):
        previous = previous_value
        has_previous_state = True
    else:
        previous = {}
        has_previous_state = False
    previous_progress = previous.get("progress")
    safe_progress = _sanitize_mapping(progress)
    raw_last_progress_at = previous.get("last_progress_at")
    try:
        if not isinstance(raw_last_progress_at, str):
            raise ValueError("missing background progress timestamp")
        last_progress_at = datetime.fromisoformat(raw_last_progress_at)
    except ValueError:
        last_progress_at = now
    if not has_previous_state or safe_progress != previous_progress:
        last_progress_at = now
    details["background_wait"] = {
        "progress": safe_progress,
        "last_progress_at": last_progress_at.isoformat(),
    }
    details["bridge_status"] = bridge_status[:64]
    run.error_details = details
    return last_progress_at


def _submission_may_have_started(exc: Exception) -> bool:
    if getattr(exc, "completed_response", False) is True:
        return False
    submission_state = getattr(exc, "submission_state", None)
    if submission_state in {
        "submission_attempted",
        "post_submission",
        "external_state_unknown",
    }:
        return True
    return not _is_certain_pre_submission_failure(exc)


def _bridge_request_id(run: ModelRun) -> str | None:
    if run.bridge_request_id:
        return run.bridge_request_id
    if run.backend is not ModelBackend.CHATGPT_BRIDGE:
        return None
    if run.submission_attempt < 1:
        return None
    return f"{run.id}:a{run.submission_attempt}"


def bridge_request_id_for_run(run: ModelRun) -> str | None:
    """The real Bridge idempotency key of a ModelRun (lookup alias; never shown to operators)."""
    return _bridge_request_id(run)


def _next_bridge_request_id(run: ModelRun, adapter: ModelAdapter) -> str | None:
    if adapter.backend is not ModelBackend.CHATGPT_BRIDGE:
        return None
    return f"{run.id}:a{run.submission_attempt + 1}"


def _reconciliation_details(
    run: ModelRun,
    *,
    exc: Exception | None = None,
    request_id: str | None = None,
    editorial: bool | None = None,
) -> dict[str, Any]:
    is_editorial = _is_editorial_run(run) if editorial is None else editorial
    if is_editorial:
        return (
            editorial_model_run_error_details(
                ModelSubmissionReconciliationRequiredError.code,
                run.submission_state,
            )
            or {}
        )
    effective_request_id = request_id or _bridge_request_id(run)
    if exc is None:
        details: dict[str, Any] = {
            "model_run_id": str(run.id),
            "provider": run.provider.value[:64],
            "phase": "reconciliation",
            "retryable": False,
            "attempts": 1,
        }
    else:
        details = _error_details(
            exc,
            bridge_request_id=effective_request_id,
        )
        details.setdefault("submission_state", run.submission_state.value)
    details["submission_state"] = details.get("submission_state", run.submission_state.value)
    details["reconciliation_phase"] = "reconciliation"
    if effective_request_id and "bridge_request_id" not in details:
        details["bridge_request_id"] = bridge_request_fingerprint(effective_request_id)
    return details


def _error_details(
    exc: Exception,
    *,
    bridge_request_id: str | None = None,
    submission_state: str | None = None,
    phase: str | None = None,
) -> dict[str, Any]:
    details: dict[str, Any] = {
        "provider": str(getattr(exc, "provider", "unknown"))[:64],
        "phase": str(phase or getattr(exc, "phase", "model_call"))[:64],
        "diagnostic_code": str(getattr(exc, "code", "model_call_failed"))[:64],
        "retryable": bool(getattr(exc, "retryable", False)),
        "attempts": max(1, int(getattr(exc, "attempts", 1))),
    }
    storage_diagnostic_code = getattr(exc, "diagnostic_code", None)
    if storage_diagnostic_code == "XMinioStorageFull":
        details["storage_diagnostic_code"] = storage_diagnostic_code
    retry_after = getattr(exc, "retry_after", None)
    if isinstance(retry_after, int | float) and not isinstance(retry_after, bool):
        details["retry_after"] = max(0.0, float(retry_after))
    for key in ("bridge_run_id", "bridge_status"):
        value = getattr(exc, key, None)
        if isinstance(value, str) and value:
            details[key] = value[:128]
    if getattr(exc, "verified_no_answer", False) is True:
        details["verified_no_answer"] = True
    if getattr(exc, "completed_response", False) is True:
        details["completed_response"] = True
    source_submission_state = submission_state or getattr(exc, "submission_state", None)
    if isinstance(source_submission_state, str) and source_submission_state:
        details["submission_state"] = source_submission_state[:32]
    if isinstance(bridge_request_id, str) and bridge_request_id:
        details["bridge_request_id"] = bridge_request_fingerprint(bridge_request_id)
    diagnostics = getattr(exc, "diagnostics", None)
    if isinstance(diagnostics, dict) and diagnostics:
        details["bridge_diagnostics"] = _safe_error_diagnostics(diagnostics)
    return details


def _safe_error_diagnostics(value: dict[str, Any]) -> dict[str, Any]:
    """Keep bridge diagnostics bounded and exclude any accidental prompt data."""

    def clean(item: Any, depth: int = 0) -> Any:
        if depth > 3:
            return None
        if isinstance(item, dict):
            result: dict[str, Any] = {}
            for key, child in list(item.items())[:50]:
                name = str(key)
                if any(marker in name.casefold() for marker in ("prompt", "composer_text")):
                    continue
                if name.casefold() in {"bridge_request_id", "idempotency_key", "request_id"}:
                    if isinstance(child, str) and child:
                        result[name[:64]] = safe_bridge_request_fingerprint(child)
                    continue
                cleaned = clean(child, depth + 1)
                if cleaned is not None:
                    result[name[:64]] = cleaned
            return result
        if isinstance(item, list):
            return [clean(child, depth + 1) for child in item[:50]]
        if isinstance(item, (str, int, float, bool)) or item is None:
            return item[:256] if isinstance(item, str) else item
        return None

    result = clean(value)
    return result if isinstance(result, dict) else {}


def _optional_metadata_text(metadata: dict[str, Any], key: str) -> str | None:
    value = metadata.get(key)
    return value[:64] if isinstance(value, str) and value else None
