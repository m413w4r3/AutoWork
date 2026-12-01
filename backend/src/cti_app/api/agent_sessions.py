"""Agent-session routes (M24-05B1, ADR-0011 D7/D8).

The orchestrator owns ``api/main.py``; this module only exports ``router`` and
never registers itself.  Two authentication modes coexist:

* Human actions use the canonical verified-human gate
  (``_require_verified_human_operator``): open a session, interrupt, resume.
* Operator actions use the D7 per-session HMAC headers, because the operator
  is a process that holds only the one-time session secret.  The shared
  ``OPERATOR_CLIENT`` token alone can never authorize a write here; the
  signature is verified before any body is trusted.

``POST /agent-sessions`` performs prepare *and* start atomically: a stale
handoff refuses before anything persists.  The response contains the session
secret exactly once; every other representation omits it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from cti_app.api.investigation import (
    _composition_factory,
    _http_error,
    _require_verified_human_operator,
    _uow_factory,
)
from cti_app.application.agent_session_disclosure import (
    SessionDisclosureUnitOfWork,
    build_session_disclosure_gate,
)
from cti_app.application.agent_session_verification import (
    AgentSessionVerificationError,
    AgentSessionVerificationUnitOfWork,
    AgentSessionVerifier,
    HmacAgentSessionVerifier,
    HmacSessionSecretDeriver,
    VerifiedAgentSession,
    parse_agent_session_headers,
)
from cti_app.application.agentic_sessions import (
    AgentSessionSecretDeliveryPort,
    HostSessionReleaseService,
    PreparedAgentSession,
    SessionError,
    SessionRuntimeUnavailableError,
    SessionService,
    SessionUnitOfWork,
)
from cti_app.application.investigation_handoffs import HandoffError
from cti_app.application.investigation_persistence import InvestigationTaskLockBusyError
from cti_app.application.investigation_tasks import TaskCommandError
from cti_app.application.investigation_transfers import (
    TransferUnitOfWork,
    WorkspaceNoteCatalog,
)
from cti_app.application.workspace_agent import (
    WORKSPACE_LOCAL_UNAVAILABLE,
    WorkspaceAgentError,
)
from cti_app.config import Settings, get_settings
from cti_app.domain.agentic_operator import OperatorAdapterKind
from cti_app.domain.investigation_task import TaskActor, TaskActorKind

router = APIRouter(prefix="/api/investigations", tags=["agent-sessions"])


class OpenAgentSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: UUID
    adapter_kind: OperatorAdapterKind
    handoff_id: UUID
    executable: str = Field(min_length=1, max_length=4096)
    # The human's model alias choice; the canonical context provider validates
    # it, and the host wire bounds it.
    model: str | None = Field(default=None, max_length=128)


class InstructionRequest(BaseModel):
    """Enqueue and cancel are human actions; pull and ack are the operator's.

    The signed operator body carries no URL or path: pull names nothing, ack
    lists at most 32 instruction ids and cancel names one instruction with its
    bounded human reason (F3-D §3.6).
    """

    model_config = ConfigDict(extra="forbid")

    action: Literal["enqueue", "ack", "pull", "cancel"]
    text: str | None = Field(default=None, max_length=65536)
    instruction_ids: tuple[UUID, ...] = Field(default=(), max_length=32)
    instruction_id: UUID | None = None
    reason: str | None = Field(default=None, max_length=4096)
    note_refs: tuple[str, ...] = Field(default=(), max_length=32)

    @model_validator(mode="after")
    def _validate_action_shape(self) -> InstructionRequest:
        if self.action == "enqueue":
            if self.text is None or not self.text.strip():
                raise ValueError("enqueue requires a non-empty instruction text")
            if self.instruction_ids:
                raise ValueError("enqueue does not acknowledge instruction ids")
            if self.instruction_id is not None:
                raise ValueError("enqueue does not cancel one instruction")
            if self.reason is not None:
                raise ValueError("enqueue does not carry a cancellation reason")
        elif self.action == "ack":
            if self.text is not None:
                raise ValueError("ack does not carry instruction text")
            if not self.instruction_ids:
                raise ValueError("ack requires at least one instruction id")
            if self.instruction_id is not None:
                raise ValueError("ack addresses instructions with instruction_ids")
            if self.reason is not None:
                raise ValueError("ack does not carry a cancellation reason")
            if self.note_refs:
                raise ValueError("ack does not carry note references")
        elif self.action == "cancel":
            if self.instruction_id is None:
                raise ValueError("cancel requires an instruction id")
            if self.reason is None or not self.reason.strip():
                raise ValueError("cancel requires a non-empty reason")
            if self.text is not None:
                raise ValueError("cancel does not carry instruction text")
            if self.instruction_ids:
                raise ValueError("cancel addresses one instruction")
            if self.note_refs:
                raise ValueError("cancel does not carry note references")
        else:  # pull
            if self.text is not None:
                raise ValueError("pull does not carry instruction text")
            if self.instruction_ids:
                raise ValueError("pull does not acknowledge instruction ids")
            if self.instruction_id is not None:
                raise ValueError("pull does not address one instruction")
            if self.reason is not None:
                raise ValueError("pull does not carry a cancellation reason")
            if self.note_refs:
                raise ValueError("pull does not carry note references")
        return self


class InterruptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=4096)


class CloseAgentSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=4096)


class CollectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cursor: str | None = Field(default=None, max_length=1024)


def _settings(request: Request) -> Settings:
    configured = getattr(request.app.state, "settings", None)
    return configured if isinstance(configured, Settings) else get_settings()


def _deriver(request: Request) -> HmacSessionSecretDeriver | None:
    key = _settings(request).m24_agent_session_key
    return HmacSessionSecretDeriver(key) if key is not None else None


def _operator_port(request: Request) -> Any:
    return getattr(request.app.state, "agentic_operator_port", None)


def _secret_delivery(request: Request) -> AgentSessionSecretDeliveryPort | None:
    return cast(
        AgentSessionSecretDeliveryPort | None,
        getattr(request.app.state, "agent_session_secret_delivery", None),
    )


def _disclosure_gate(request: Request) -> Callable[[UUID], Awaitable[None]]:
    """The canonical G2/TLP gate (R03 B2); unavailable runtime refuses, never opens.

    The composition is resolved when a session is actually opened, so read-only
    routes never require it and a missing runtime still fails closed.
    """

    async def require_external_disclosure(investigation_id: UUID) -> None:
        composition = _composition_factory(request)
        gate = build_session_disclosure_gate(
            uow_factory=cast(Callable[[], SessionDisclosureUnitOfWork], _uow_factory(request)),
            article_snapshots=composition.article_snapshots,
            settings=_settings(request),
            effective_policy_for=composition.osint_open_policy_service.effective_for_investigation,
        )
        await gate(investigation_id)

    return require_external_disclosure


def _release_service(request: Request) -> HostSessionReleaseService:
    """Host teardown after a pre-lease close; no DB lock is held during the UDS call."""
    return HostSessionReleaseService(
        uow_factory=cast(Callable[[], SessionUnitOfWork], _uow_factory(request)),
        host=getattr(request.app.state, "host_sessions", None),
        wait_seconds=_settings(request).m24_host_release_wait_seconds,
    )


def _service(request: Request) -> SessionService:
    runtime = getattr(request.app.state, "agent_session_runtime", None)
    if runtime is not None and not getattr(runtime, "available", True):
        # The orchestrator mounted an explicit fail-closed runtime: the host
        # workspace agent or the canonical UoW is unavailable.
        raise SessionRuntimeUnavailableError(
            "agent sessions are unavailable: "
            f"{getattr(runtime, 'unavailable_reason', 'runtime_unavailable')}"
        )
    uow_factory = cast(Callable[[], SessionUnitOfWork], _uow_factory(request))
    transfer_factory = cast(Callable[[], TransferUnitOfWork], _uow_factory(request))
    settings = _settings(request)
    return SessionService(
        uow_factory=uow_factory,
        deriver=_deriver(request),
        operator=_operator_port(request),
        secret_delivery=_secret_delivery(request),
        note_resolver=WorkspaceNoteCatalog(uow_factory=transfer_factory),
        disclosure=_disclosure_gate(request),
        release_host=_release_service(request).flush,
        # ID-2 owns the backend drain; injecting it here lets an idle session's
        # enqueue deliver inline, while a busy one stays for the background loop.
        instruction_delivery=getattr(request.app.state, "instruction_delivery_service", None),
        cli_network_mode=settings.agent_sessions_cli_network_mode,
        task_limits=settings.task_limits(),
    )


def _verifier(request: Request) -> AgentSessionVerifier:
    uow_factory = cast(Callable[[], AgentSessionVerificationUnitOfWork], _uow_factory(request))
    return HmacAgentSessionVerifier(
        uow_factory=uow_factory,
        deriver=_deriver(request),
    )


def _session_http_error(
    exc: (
        SessionError
        | AgentSessionVerificationError
        | HandoffError
        | TaskCommandError
        | InvestigationTaskLockBusyError
    ),
) -> HTTPException:
    details = getattr(exc, "details", None)
    return _http_error(
        exc.status_code,
        exc.code,
        str(exc),
        details=cast(Mapping[str, Any] | None, details) or None,
    )


async def _human_actor(request: Request) -> TaskActor:
    identity = await _require_verified_human_operator(request)
    return TaskActor(kind=TaskActorKind.HUMAN, actor_id=identity.actor_id)


def _path_and_query(request: Request) -> str:
    query = request.url.query
    return request.url.path + (f"?{query}" if query else "")


def _has_session_headers(request: Request) -> bool:
    return bool(request.headers.get("x-autowork-agent-session"))


def _signed_session_id(request: Request) -> UUID:
    try:
        session_id, _timestamp, _signature = parse_agent_session_headers(
            request.headers, now=datetime.now(UTC)
        )
    except (AgentSessionVerificationError, InvestigationTaskLockBusyError) as exc:
        raise _session_http_error(exc) from exc
    return session_id


async def _verified_operator_call(
    request: Request,
    *,
    investigation_id: UUID,
    session_id: UUID,
    require_current_lease: bool,
) -> VerifiedAgentSession:
    try:
        signed_session, timestamp, signature = parse_agent_session_headers(
            request.headers, now=datetime.now(UTC)
        )
    except AgentSessionVerificationError as exc:
        raise _session_http_error(exc) from exc
    if signed_session != session_id:
        raise _http_error(403, "agent_session_binding_mismatch")
    body = await request.body()
    try:
        return await _verifier(request).verify_session_request(
            method=request.method,
            path_and_query=_path_and_query(request),
            session_id=signed_session,
            timestamp=timestamp,
            signature=signature,
            body=body,
            idempotency_key=request.headers.get("idempotency-key"),
            investigation_id=investigation_id,
            require_current_lease=require_current_lease,
        )
    except (AgentSessionVerificationError, InvestigationTaskLockBusyError) as exc:
        raise _session_http_error(exc) from exc


async def _operator_actor(request: Request, verified: VerifiedAgentSession) -> TaskActor:
    """The owning operator identity from the task assignment (never client text)."""
    factory = cast(Callable[[], SessionUnitOfWork], _uow_factory(request))
    async with factory() as uow:
        task = await uow.investigation_tasks.get(verified.task_id)
    if task is None or task.assigned_actor_kind is not TaskActorKind.OPERATOR:
        raise _http_error(403, "agent_session_binding_mismatch")
    if task.assigned_actor_id is None:
        raise _http_error(403, "agent_session_binding_mismatch")
    return TaskActor(kind=TaskActorKind.OPERATOR, actor_id=task.assigned_actor_id)


def _session_response(prepared: PreparedAgentSession) -> dict[str, Any]:
    """Public session fields only; the secret went to the host agent (D7)."""
    return {"session": prepared.session.to_payload()}


@router.get("/agent-sessions/capabilities")
async def agent_session_capabilities(
    request: Request,
    adapter_kind: OperatorAdapterKind,
    executable: Annotated[str, Query(min_length=1, max_length=4096)],
) -> dict[str, Any]:
    """Read-only real capability probe for the cockpit (R03 B3, human only).

    The host resolves and probes its own configured binary; the recorded
    ``executable`` is the value the human would pass to open a session.  No
    secret, no authentication path and no probe argv leaves the backend.
    """
    await _require_verified_human_operator(request)
    try:
        capabilities = await _service(request).probe_session_capabilities(
            adapter_kind, executable=executable
        )
    except (SessionError, InvestigationTaskLockBusyError) as exc:
        raise _session_http_error(exc) from exc
    except WorkspaceAgentError as exc:
        if exc.code == WORKSPACE_LOCAL_UNAVAILABLE:
            raise _http_error(503, WORKSPACE_LOCAL_UNAVAILABLE, str(exc)) from exc
        raise _http_error(exc.http_status, exc.code, str(exc)) from exc
    confinement = capabilities.confinement
    return {
        "adapter_kind": capabilities.adapter_kind.value,
        "executable": capabilities.executable,
        "available": True,
        "version": capabilities.version,
        "capability_sha256": capabilities.capability_sha256,
        "probed_at": capabilities.probed_at.isoformat(),
        "supports_resume": capabilities.supports_resume,
        "supports_structured_output": capabilities.supports_structured_output,
        "supports_non_interactive": capabilities.supports_non_interactive,
        "modes": list(capabilities.modes),
        "permission_modes": list(capabilities.permission_modes),
        "confinement": (
            None
            if confinement is None
            else {
                "profile": confinement.profile,
                "bwrap_ok": confinement.bwrap_ok,
                "netns": confinement.netns,
                "network_mode": confinement.network_mode,
                "loopback_isolated": confinement.loopback_isolated,
            }
        ),
    }


@router.get("/{investigation_id}/agent-sessions")
async def list_agent_sessions(
    investigation_id: UUID, request: Request, task_id: UUID | None = None
) -> list[dict[str, Any]]:
    if _has_session_headers(request):
        await _verified_operator_call(
            request,
            investigation_id=investigation_id,
            session_id=_signed_session_id(request),
            require_current_lease=False,
        )
    else:
        await _human_actor(request)
    try:
        sessions = await _service(request).list(investigation_id, task_id=task_id)
    except (SessionError, InvestigationTaskLockBusyError) as exc:
        raise _session_http_error(exc) from exc
    return [session.to_payload() for session in sessions]


def _require_authenticated_identity_mode(request: Request) -> None:
    """Refuse to open an agent session while any local process is treated as the human.

    In the local identity mode the loopback API trusts every caller as the verified
    human, so a host CLI could approve G3 or publish by calling the human routes
    directly. Sessions therefore require token-authenticated identities (the CLI
    sandbox never receives the operator token) unless explicitly overridden.
    """
    provider = getattr(request.app.state, "identity_provider", None)
    if provider is None or getattr(provider, "mode", None) != "local":
        return
    if _settings(request).agent_sessions_allow_local_identity:
        return
    raise _http_error(
        403,
        "agent_sessions_require_authenticated_identity",
        "Agent sessions need token-authenticated operator identities; the local "
        "identity mode would let a host process act as the human.",
    )


@router.post("/{investigation_id}/agent-sessions")
async def open_agent_session(
    investigation_id: UUID,
    body: OpenAgentSessionRequest,
    request: Request,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)],
) -> dict[str, Any]:
    actor = await _human_actor(request)
    _require_authenticated_identity_mode(request)
    try:
        prepared = await _service(request).open_session(
            investigation_id,
            task_id=body.task_id,
            adapter_kind=body.adapter_kind,
            handoff_id=body.handoff_id,
            executable=body.executable,
            actor=actor,
            idempotency_key=idempotency_key,
            model=body.model,
        )
    except (SessionError, HandoffError, TaskCommandError, InvestigationTaskLockBusyError) as exc:
        raise _session_http_error(exc) from exc
    return _session_response(prepared)


@router.get("/{investigation_id}/agent-sessions/{session_id}")
async def get_agent_session(
    investigation_id: UUID, session_id: UUID, request: Request
) -> dict[str, Any]:
    if _has_session_headers(request):
        await _verified_operator_call(
            request,
            investigation_id=investigation_id,
            session_id=session_id,
            require_current_lease=False,
        )
    else:
        await _human_actor(request)
    try:
        session = await _service(request).get(investigation_id, session_id)
    except SessionError as exc:
        raise _session_http_error(exc) from exc
    return session.to_payload()


@router.get("/{investigation_id}/agent-sessions/{session_id}/summary")
async def get_agent_session_summary(
    investigation_id: UUID, session_id: UUID, request: Request
) -> dict[str, Any]:
    """Human-only operator panel projection (F4-D §5(d), lot B6).

    ``operations``/``budget``/``broker``/``handoff``/``instructions`` are read
    from the canonical journal, envelope and handoff stores; the broker block
    is explicitly derived from ``tool_invocations`` because no live broker
    state exists.  No session secret, nonce, hash or delivery token is exposed.
    """
    await _human_actor(request)
    try:
        return await _service(request).summary(investigation_id, session_id)
    except (SessionError, HandoffError) as exc:
        raise _session_http_error(exc) from exc


@router.post("/{investigation_id}/agent-sessions/{session_id}/instructions")
async def send_instruction(
    investigation_id: UUID, session_id: UUID, body: InstructionRequest, request: Request
) -> dict[str, Any] | list[dict[str, Any]]:
    if body.action == "enqueue":
        actor = await _human_actor(request)
        idempotency_key = request.headers.get("idempotency-key", "").strip()
        if not idempotency_key:
            raise _http_error(422, "idempotency_key_required")
        try:
            enqueued = await _service(request).enqueue_instruction_with_notes(
                investigation_id,
                session_id,
                text=cast(str, body.text),
                actor=actor,
                idempotency_key=idempotency_key,
                note_refs=body.note_refs,
            )
        except (SessionError, InvestigationTaskLockBusyError) as exc:
            raise _session_http_error(exc) from exc
        return enqueued.to_payload()
    if body.action == "cancel":
        actor = await _human_actor(request)
        try:
            cancelled = await _service(request).cancel_instruction(
                investigation_id,
                session_id,
                instruction_id=cast(UUID, body.instruction_id),
                reason=cast(str, body.reason),
                actor=actor,
            )
        except (SessionError, InvestigationTaskLockBusyError) as exc:
            raise _session_http_error(exc) from exc
        return cancelled.to_payload()
    # pull and ack are the owning operator's signed actions (D7); only the
    # acknowledgement is a write, so only it requires the current lease.
    verified = await _verified_operator_call(
        request,
        investigation_id=investigation_id,
        session_id=session_id,
        require_current_lease=body.action == "ack",
    )
    actor = await _operator_actor(request, verified)
    try:
        service = _service(request)
        if body.action == "pull":
            pending = await service.pull_delivered_instructions(
                investigation_id, session_id, actor=actor
            )
            return [view.to_payload() for view in pending]
        acknowledged = await service.acknowledge_instructions_with_notes(
            investigation_id,
            session_id,
            instruction_ids=body.instruction_ids,
            actor=actor,
        )
    except (SessionError, InvestigationTaskLockBusyError) as exc:
        raise _session_http_error(exc) from exc
    return [view.to_payload() for view in acknowledged]


@router.post("/{investigation_id}/agent-sessions/{session_id}/interrupt")
async def interrupt_agent_session(
    investigation_id: UUID, session_id: UUID, body: InterruptRequest, request: Request
) -> dict[str, Any]:
    actor = await _human_actor(request)
    try:
        session = await _service(request).interrupt(
            investigation_id, session_id, reason=body.reason, actor=actor
        )
    except (SessionError, InvestigationTaskLockBusyError) as exc:
        raise _session_http_error(exc) from exc
    return session.to_payload()


@router.post("/{investigation_id}/agent-sessions/{session_id}/close")
async def close_agent_session(
    investigation_id: UUID, session_id: UUID, body: CloseAgentSessionRequest, request: Request
) -> dict[str, Any]:
    """The human escape hatch: release a session the lease no longer owns.

    A crash between the ``provisioning``/``ready`` commit and the lease
    acquisition otherwise blocks every later open of the task through the
    one-active-session index.  A session the current task lease still owns is
    refused here (the task command that releases the lease closes it); this
    route only ever closes an unleased session, and the host teardown happens
    after the commit.
    """
    actor = await _human_actor(request)
    try:
        session = await _service(request).close(
            investigation_id, session_id, reason=body.reason, actor=actor
        )
    except (SessionError, InvestigationTaskLockBusyError) as exc:
        raise _session_http_error(exc) from exc
    return session.to_payload()


@router.post("/{investigation_id}/agent-sessions/{session_id}/resume")
async def resume_agent_session(
    investigation_id: UUID, session_id: UUID, request: Request
) -> dict[str, Any]:
    actor = await _human_actor(request)
    try:
        session = await _service(request).resume(investigation_id, session_id, actor=actor)
    except (SessionError, InvestigationTaskLockBusyError) as exc:
        raise _session_http_error(exc) from exc
    return session.to_payload()


@router.post("/{investigation_id}/agent-sessions/{session_id}/reconcile")
async def reconcile_agent_session(
    investigation_id: UUID, session_id: UUID, request: Request
) -> dict[str, Any]:
    verified = await _verified_operator_call(
        request,
        investigation_id=investigation_id,
        session_id=session_id,
        require_current_lease=False,
    )
    actor = await _operator_actor(request, verified)
    try:
        session = await _service(request).reconcile(investigation_id, session_id, actor=actor)
    except (SessionError, InvestigationTaskLockBusyError) as exc:
        raise _session_http_error(exc) from exc
    return session.to_payload()


@router.post("/{investigation_id}/agent-sessions/{session_id}/collect")
async def collect_agent_results(
    investigation_id: UUID, session_id: UUID, request: Request
) -> dict[str, Any]:
    # The D7 signature covers the raw bytes, so it is verified before the body
    # is parsed into a model; a malformed body never reaches the service.
    verified = await _verified_operator_call(
        request,
        investigation_id=investigation_id,
        session_id=session_id,
        require_current_lease=False,
    )
    actor = await _operator_actor(request, verified)
    try:
        collect_request = CollectRequest.model_validate_json(await request.body())
    except ValidationError as exc:
        raise _http_error(422, "invalid_collect_request") from exc
    try:
        results = await _service(request).collect(
            investigation_id, session_id, actor=actor, cursor=collect_request.cursor
        )
    except (SessionError, InvestigationTaskLockBusyError) as exc:
        raise _session_http_error(exc) from exc
    return results.model_dump(mode="json")


__all__ = ["router"]
