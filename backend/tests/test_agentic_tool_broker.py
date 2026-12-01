"""M24-05B2 broker oracles (ADR-0011 D7/D8/D10 D04/D09, M3).

The broker composes the real :class:`OperatorToolInvocationService` (lot 04B2/05B1
machinery stays the only journal/budget/evidence path) over the in-memory
fixtures, so these tests exercise the real idempotency prefix, the real task
engine and the real dispatcher instead of a mock journal.  The route section
drives the actual D7 HMAC verifier over a real ``AgentSessionV1`` row.

No live provider is contacted: adapters are in-memory fakes except for the
single advisor regression oracle, which uses the real advisor adapter with a
counting in-memory transport.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self, cast
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport

from cti_app.api.agentic_tools import router as agentic_tools_router
from cti_app.application.agent_session_verifier import (
    HmacSessionSecretDeriver,
    VerifiedAgentSession,
    build_agent_session_message,
    session_secret_hash,
)
from cti_app.application.agentic_note_tools import (
    AgenticNoteCaptureService,
    NoteCaptureError,
)
from cti_app.application.agentic_tool_broker import (
    AGENTIC_CONTRIBUTION_TOOL,
    AGENTIC_REGISTRY_TOOLS,
    AGENTIC_TOOL_NAMES,
    BRIDGE_CONSULT_ALIAS,
    AgenticArgumentsInvalidError,
    AgenticBindingRefusedError,
    AgenticLeaseRefusedError,
    AgenticNoteCaptureRefusedError,
    AgenticProseAuthorityRequiredError,
    AgenticSessionInactiveError,
    AgenticToolBroker,
    AgenticToolNotAllowedError,
    agentic_idempotency_key,
)
from cti_app.application.identity import Identity, IdentityScope
from cti_app.application.investigation_handoffs import InvestigationHandoffService
from cti_app.application.investigation_persistence import (
    InMemoryAgentSessionRepository,
    InMemoryInvestigationTaskRepository,
    InMemoryToolInvocationRepository,
    InMemoryWorkspaceBindingRepository,
    InMemoryWorkspaceFileEventRepository,
    InMemoryWorkspaceSyncCursorRepository,
)
from cti_app.application.investigation_rule_tools import RULE_PROPOSE_SCHEMA, register_rule_tools
from cti_app.application.investigation_task_events import TaskEventType
from cti_app.application.investigation_tasks import (
    StaleTaskVersionError,
    TaskCommandError,
    TaskSessionOutcome,
    TaskSessionRelease,
)
from cti_app.application.investigation_tools import (
    ToolConfidentiality,
    ToolDefinition,
    ToolEffect,
    ToolExecutionContext,
    ToolResult,
)
from cti_app.application.operator_tool_invocation import OperatorToolInvocationError
from cti_app.application.workspace_agent import (
    FilesPageV1,
    FileStateV1,
    OriginKind,
    RevisionV1,
    WorkspaceBindingV1,
    WriteResultV1,
    workspace_revision_id,
)
from cti_app.config import Settings
from cti_app.domain.agentic_operator import (
    AgentSessionState,
    AgentSessionV1,
    OperatorAdapterKind,
    OperatorCapabilitiesV1,
    OperatorProbeCommand,
)
from cti_app.domain.investigation import (
    BudgetDimension,
    FrameworkPreSubmissionProof,
    InvestigationBudget,
    InvestigationExecutionMode,
    ToolInvocation,
    ToolInvocationActorKind,
    ToolInvocationStatus,
)
from cti_app.domain.investigation_task import (
    TASK_LIMIT_DEFAULTS,
    InvestigationTaskV1,
    ResultVerificationStatus,
    TaskActor,
    TaskActorKind,
    TaskPriority,
    TaskStatus,
)
from cti_app.domain.production import ProseAuthority
from cti_app.domain.work_contribution import WorkContributionOrigin
from tests.test_investigation_service import _Fixture
from tests.test_operator_tool_invocation import _service

NOW = datetime.now(UTC)
SESSION_KEY = "m" * 32
OPERATOR_ID = "operator:test"
_ARGUMENTS = {"query": "sample hash"}


def _test_clock() -> datetime:
    return NOW


def _fixture(*, external_allowed: bool = True) -> _Fixture:
    return _Fixture(
        responses=[],
        external_allowed=external_allowed,
        tools=(("vt.file_report", "vt"),),
    )


def _task_repository() -> InMemoryInvestigationTaskRepository:
    """Use the same fixed test clock as the broker for lease checks."""
    return InMemoryInvestigationTaskRepository(clock=_test_clock)


def _advisor_fixture() -> _Fixture:
    return _Fixture(responses=[], tools=(("advisor.consult", "bridge"),))


def _running_task(
    investigation_id: UUID,
    session_id: UUID,
    *,
    fence: int = 1,
    expires_at: datetime | None = None,
    heartbeat_at: datetime | None = None,
    handoff_ref: UUID | None = None,
) -> InvestigationTaskV1:
    return InvestigationTaskV1(
        investigation_id=investigation_id,
        task_key=f"lead-{uuid4().hex[:8]}",
        title="Inspect the loader",
        question="Which gate contacts the C2?",
        objective="Identify the second-stage downloader.",
        priority=TaskPriority.HIGH,
        status=TaskStatus.RUNNING,
        status_version=3,
        result_verification_status=ResultVerificationStatus.UNVERIFIED,
        created_by=TaskActor(kind=TaskActorKind.HUMAN, actor_id="analyst:test"),
        created_at=NOW - timedelta(minutes=5),
        updated_at=NOW,
        assigned_actor_kind=TaskActorKind.OPERATOR,
        assigned_actor_id=OPERATOR_ID,
        lease_id=uuid4(),
        lease_session_id=session_id,
        lease_fence=fence,
        handoff_ref=handoff_ref,
        # Lease creation and broker/database revalidation share one injected
        # clock, so test behavior does not depend on when pytest runs this file.
        lease_expires_at=expires_at or NOW + timedelta(seconds=180),
        heartbeat_at=heartbeat_at or NOW,
    )


def _capabilities() -> OperatorCapabilitiesV1:
    return OperatorCapabilitiesV1(
        adapter_kind=OperatorAdapterKind.CODEX_CLI,
        executable="/usr/local/bin/codex",
        version="codex-cli 1.2.3",
        modes=("exec",),
        supports_resume=True,
        supports_structured_output=True,
        supports_non_interactive=True,
        supports_stop=True,
        permission_modes=("workspace-write",),
        probed_at=NOW,
        probes=(
            OperatorProbeCommand(
                argv=("/usr/local/bin/codex", "--help"),
                exit_code=0,
                stdout_sha256="a" * 64,
                advertised_modes=("exec", "resume", "workspace-write"),
            ),
        ),
    )


def _session_row(
    investigation_id: UUID,
    task: InvestigationTaskV1,
    *,
    session_id: UUID | None = None,
) -> tuple[AgentSessionV1, bytes]:
    session_id = session_id or uuid4()
    nonce = b"s" * 32
    secret = HmacSessionSecretDeriver(SESSION_KEY).derive(session_id=session_id, nonce=nonce)
    capabilities = _capabilities()
    row = AgentSessionV1(
        id=session_id,
        investigation_id=investigation_id,
        task_id=task.id,
        adapter_kind=OperatorAdapterKind.CODEX_CLI,
        state=AgentSessionState.RUNNING,
        state_version=2,
        capability_probe=capabilities.to_payload(),
        capability_sha256=capabilities.capability_sha256,
        probed_at=capabilities.probed_at,
        auth_secret_nonce=nonce,
        auth_secret_hash=session_secret_hash(secret),
        auth_secret_issued_at=NOW,
        opened_at=NOW,
        idempotency_key=f"session-{session_id}",
        created_at=NOW,
        updated_at=NOW,
        host_session_ref=f"host-{session_id}",
        task_lease_id=task.lease_id,
        task_lease_fence=task.lease_fence,
    )
    return row, secret


def _verified(
    session_id: UUID,
    investigation_id: UUID,
    task: InvestigationTaskV1,
    *,
    fence: int | None = None,
) -> VerifiedAgentSession:
    return VerifiedAgentSession(
        session_id=session_id,
        investigation_id=investigation_id,
        task_id=task.id,
        adapter_kind=OperatorAdapterKind.CODEX_CLI,
        operator_id=OPERATOR_ID,
        task_lease_fence=task.lease_fence if fence is None else fence,
    )


async def _seed_agent_session(
    fixture: _Fixture,
    tasks: InMemoryInvestigationTaskRepository,
    sessions: InMemoryAgentSessionRepository,
    *,
    fence: int = 1,
    expires_at: datetime | None = None,
    heartbeat_at: datetime | None = None,
    handoff_ref: UUID | None = None,
) -> tuple[InvestigationTaskV1, UUID, bytes]:
    """A running leased task plus its active session row and secret."""
    session_id = uuid4()
    task = _running_task(
        fixture.investigation_id,
        session_id,
        fence=fence,
        expires_at=expires_at,
        heartbeat_at=heartbeat_at,
        handoff_ref=handoff_ref,
    )
    await tasks.add(task)
    row, secret = _session_row(fixture.investigation_id, task, session_id=session_id)
    await sessions.add(row)
    return task, session_id, secret


class _BrokerUnitOfWork:
    """The canonical stores the broker composes; the API route enters it."""

    def __init__(
        self,
        fixture: _Fixture,
        tasks: InMemoryInvestigationTaskRepository,
        sessions: InMemoryAgentSessionRepository,
    ) -> None:
        self.investigation_tasks = tasks
        self.investigation_states = fixture.states
        self.analyst_decisions = fixture.analyst_decisions
        self.agent_sessions = sessions
        self.tool_invocations = fixture.invocations
        self.analyst_investigations = fixture.investigations
        self.workspace_bindings = InMemoryWorkspaceBindingRepository()
        self.workspace_file_revisions = _MemoryWorkspaceRevisionRepository()
        self.workspace_sync_cursors = InMemoryWorkspaceSyncCursorRepository()
        self.investigation_handoffs = _MemoryHandoffRepository()
        self.tool_invocations = InMemoryToolInvocationRepository()
        self.commit_count = 0

    async def __aenter__(self) -> _BrokerUnitOfWork:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def commit(self) -> None:
        self.commit_count += 1


class _MemoryWorkspaceRevisionRepository:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], Any] = {}

    async def get(self, workspace_id: str, revision_id: str) -> Any | None:
        return self.items.get((workspace_id, revision_id))

    async def append_if_absent(self, revision: Any) -> tuple[Any, bool]:
        key = (revision.workspace_id, revision.revision_id)
        existing = self.items.get(key)
        if existing is not None:
            return existing, False
        self.items[key] = revision
        return revision, True


class _MemoryHandoffRepository:
    def __init__(self) -> None:
        self.items: dict[UUID, Any] = {}

    async def get(self, handoff_id: UUID) -> Any | None:
        return self.items.get(handoff_id)


def _broker(
    fixture: _Fixture,
    tasks: InMemoryInvestigationTaskRepository,
    sessions: InMemoryAgentSessionRepository,
    *,
    prose_authority: ProseAuthority = ProseAuthority.BRIDGE_ONLY,
    handoffs: InvestigationHandoffService | None = None,
) -> tuple[AgenticToolBroker, _BrokerUnitOfWork]:
    uow = _BrokerUnitOfWork(fixture, tasks, sessions)
    broker = AgenticToolBroker(
        investigation_id=fixture.investigation_id,
        prose_authority=prose_authority,
        uow=uow,
        invocations=_service(fixture),
        handoffs=handoffs,
        task_limits=TASK_LIMIT_DEFAULTS,
        clock=_test_clock,
        commit=uow.commit,
    )
    execution = broker._invocations._execution
    execution._agent_sessions = sessions
    execution._investigation_tasks = tasks
    return broker, uow


async def _invocations(fixture: _Fixture) -> tuple[ToolInvocation, ...]:
    return cast(
        tuple[ToolInvocation, ...],
        await fixture.invocations.list_for_investigation(fixture.investigation_id),
    )


# ---------------------------------------------------------------- D04 oracles


@pytest.mark.asyncio
async def test_broker_delegates_invocation_journal_and_attributes_task_session() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)

    result = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, task),
        tool_name="vt.file_report",
        schema_version="1",
        arguments=_ARGUMENTS,
        client_idempotency_key="client-1",
    )

    assert result.status == ToolInvocationStatus.SUCCEEDED.value
    assert result.invocation_id is not None
    rows = await _invocations(fixture)
    assert len(rows) == 1
    assert rows[0].task_id == task.id
    assert rows[0].agent_session_id == session_id
    assert rows[0].actor_kind is ToolInvocationActorKind.OPERATOR
    assert rows[0].actor_id == OPERATOR_ID
    assert fixture.tools["vt.file_report"].calls == [_ARGUMENTS]


@pytest.mark.asyncio
async def test_broker_refuses_missing_or_stale_lease() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)

    async def attempt(session: VerifiedAgentSession, key: str) -> None:
        with pytest.raises(AgenticLeaseRefusedError) as refused:
            await broker.invoke(
                session=session,
                tool_name="vt.file_report",
                schema_version="1",
                arguments=_ARGUMENTS,
                client_idempotency_key=key,
            )
        assert refused.value.code == "agent_session_lease_stale"
        assert refused.value.status_code == 409

    # Superseded by another session.
    tasks._tasks[task.id] = _replace_task(task, lease_session_id=uuid4())
    await attempt(_verified(session_id, fixture.investigation_id, task), "lease-session")
    # The session's recorded fence is no longer the task's fence.
    tasks._tasks[task.id] = _replace_task(task, lease_fence=task.lease_fence + 1)
    await attempt(_verified(session_id, fixture.investigation_id, task), "lease-fence")
    # The lease deadline passed while the session stayed alive.
    tasks._tasks[task.id] = _replace_task(
        task,
        heartbeat_at=NOW - timedelta(seconds=400),
        lease_expires_at=NOW - timedelta(seconds=1),
    )
    await attempt(_verified(session_id, fixture.investigation_id, task), "lease-expired")

    assert await _invocations(fixture) == ()
    assert fixture.tools["vt.file_report"].calls == []


def _replace_task(task: InvestigationTaskV1, **changes: object) -> InvestigationTaskV1:
    return replace(task, **changes)


def test_broker_key_includes_task_and_fence() -> None:
    session_id = uuid4()
    task_id = uuid4()
    key = agentic_idempotency_key(
        session_id=session_id, task_id=task_id, lease_fence=1, client_key="client-key"
    )

    assert key == f"agent:{session_id}:{task_id}:1:client-key"
    assert key == agentic_idempotency_key(
        session_id=session_id, task_id=task_id, lease_fence=1, client_key="client-key"
    )
    assert key != agentic_idempotency_key(
        session_id=session_id, task_id=task_id, lease_fence=2, client_key="client-key"
    )
    assert key != agentic_idempotency_key(
        session_id=session_id, task_id=uuid4(), lease_fence=1, client_key="client-key"
    )
    assert key != agentic_idempotency_key(
        session_id=session_id, task_id=task_id, lease_fence=1, client_key="other"
    )
    with pytest.raises(AgenticArgumentsInvalidError):
        agentic_idempotency_key(
            session_id=session_id, task_id=task_id, lease_fence=1, client_key="   "
        )
    with pytest.raises(AgenticArgumentsInvalidError):
        agentic_idempotency_key(
            session_id=session_id,
            task_id=task_id,
            lease_fence=1,
            client_key="x" * 255,
        )


# --------------------------------------------------------- profile and replay


@pytest.mark.asyncio
async def test_broker_refuses_opinion_tools_server_side() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)

    for tool_name in ("opinion.compose", "opinion.revise", "opinion.note"):
        with pytest.raises(AgenticProseAuthorityRequiredError) as refused:
            await broker.invoke(
                session=_verified(session_id, fixture.investigation_id, task),
                tool_name=tool_name,
                schema_version="1",
                arguments={"text": "operator prose must never publish"},
                client_idempotency_key=f"opinion-{tool_name}",
            )
        assert refused.value.code == "bridge_authorship_required"
        assert refused.value.status_code == 403

    assert await _invocations(fixture) == ()


@pytest.mark.asyncio
async def test_broker_refuses_tool_outside_catalogue() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)

    for tool_name in ("local.run_command", "shell.exec", "finding.propose"):
        with pytest.raises(AgenticToolNotAllowedError) as refused:
            await broker.invoke(
                session=_verified(session_id, fixture.investigation_id, task),
                tool_name=tool_name,
                schema_version="1",
                arguments={"command": "id"},
                client_idempotency_key=f"forbidden-{tool_name}",
            )
        assert refused.value.code == "agentic_tool_not_allowed"

    assert await _invocations(fixture) == ()


@pytest.mark.asyncio
async def test_broker_replays_same_client_key_without_second_dispatch() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)
    session = _verified(session_id, fixture.investigation_id, task)

    first = await broker.invoke(
        session=session,
        tool_name="vt.file_report",
        schema_version="1",
        arguments=_ARGUMENTS,
        client_idempotency_key="same-client-key",
    )
    replay = await broker.invoke(
        session=session,
        tool_name="vt.file_report",
        schema_version="1",
        arguments=_ARGUMENTS,
        client_idempotency_key="same-client-key",
    )

    assert replay.invocation_id == first.invocation_id
    assert replay.idempotent_replay is True
    assert len(await _invocations(fixture)) == 1
    # One G2 reservation, one dispatch: the replay never re-executed the tool.
    assert fixture.tools["vt.file_report"].calls == [_ARGUMENTS]


@pytest.mark.asyncio
async def test_broker_changed_fence_cannot_replay_older_invocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class DelayedWallClock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Self:
            shifted = super().now(tz) + timedelta(minutes=11)
            return cls.fromtimestamp(shifted.timestamp(), tz)

    # Recreate a long delay between this module's import-time NOW and the
    # broker's persisted revalidation without sleeping in the test.
    monkeypatch.setattr("tests.test_agentic_tool_broker.datetime", DelayedWallClock)
    monkeypatch.setattr("cti_app.application.investigation_persistence.datetime", DelayedWallClock)

    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)
    session = _verified(session_id, fixture.investigation_id, task)

    first = await broker.invoke(
        session=session,
        tool_name="vt.file_report",
        schema_version="1",
        arguments=_ARGUMENTS,
        client_idempotency_key="shared-client-key",
    )
    updated = _replace_task(
        task,
        lease_fence=task.lease_fence + 1,
        lease_expires_at=NOW + timedelta(seconds=180),
    )
    tasks._tasks[task.id] = updated
    second = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, updated),
        tool_name="vt.file_report",
        schema_version="1",
        arguments=_ARGUMENTS,
        client_idempotency_key="shared-client-key",
    )

    assert second.idempotent_replay is False
    assert second.invocation_id != first.invocation_id
    assert len(await _invocations(fixture)) == 2


# -------------------------------------------------------- G2 and reconciliation


@pytest.mark.asyncio
async def test_broker_propagates_g2_refusal_without_provider_call() -> None:
    fixture = _fixture(external_allowed=False)
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)

    with pytest.raises(OperatorToolInvocationError) as refused:
        await broker.invoke(
            session=_verified(session_id, fixture.investigation_id, task),
            tool_name="vt.file_report",
            schema_version="1",
            arguments=_ARGUMENTS,
            client_idempotency_key="g2-denied",
        )

    assert refused.value.code == "external_disclosure_denied"
    assert refused.value.status_code == 403
    assert fixture.tools["vt.file_report"].calls == []
    assert await _invocations(fixture) == ()


@pytest.mark.asyncio
async def test_broker_never_resubmits_ambiguous_advisor_consult() -> None:
    fixture = _advisor_fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)
    session = _verified(session_id, fixture.investigation_id, task)
    arguments = {
        "consultation_type": "plan_investigation",
        "question": "Which independent check comes next?",
    }

    first = await broker.invoke(
        session=session,
        tool_name="advisor.consult",
        schema_version="advisor-consult.v1",
        arguments=arguments,
        client_idempotency_key="consult-a",
    )
    rows = await _invocations(fixture)
    assert len(rows) == 1
    # A concurrent first transport attempt left the same semantic call RUNNING:
    # its outcome is unknown, so a second client key must not resubmit it.
    assert await fixture.invocations.add_if_absent(
        ToolInvocation(
            investigation_id=fixture.investigation_id,
            operation_key="operator:ambiguous-advisor:",
            tool_name="advisor.consult",
            schema_version="advisor-consult.v1",
            normalized_parameters=arguments,
            purpose="ambiguous transport fixture",
            status=ToolInvocationStatus.RUNNING,
        )
    )

    with pytest.raises(OperatorToolInvocationError) as refused:
        await broker.invoke(
            session=session,
            tool_name="advisor.consult",
            schema_version="advisor-consult.v1",
            arguments=arguments,
            client_idempotency_key="consult-b",
        )

    assert refused.value.code == "ambiguous_tool_invocation_requires_reconciliation"
    # The refused call added no journal row and no second dispatch.
    assert len(await _invocations(fixture)) == 2
    assert fixture.tools["advisor.consult"].calls == [arguments]
    assert first.invocation_id is not None


@pytest.mark.asyncio
async def test_broker_refuses_new_external_tool_for_interrupt_requested_session() -> None:
    fixture = _advisor_fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, uow = _broker(fixture, tasks, sessions)
    row = await sessions.get(session_id)
    assert row is not None
    sessions._sessions[session_id] = row.with_state(AgentSessionState.INTERRUPT_REQUESTED, now=NOW)

    with pytest.raises(AgenticSessionInactiveError) as refused:
        await broker.invoke(
            session=_verified(session_id, fixture.investigation_id, task),
            tool_name="advisor.consult",
            schema_version="advisor-consult.v1",
            arguments={"consultation_type": "plan_investigation"},
            client_idempotency_key="consult-after-interrupt",
        )

    assert refused.value.code == "agent_session_inactive"
    assert fixture.tools["advisor.consult"].calls == []
    assert await _invocations(fixture) == ()
    assert uow.commit_count == 0


@pytest.mark.parametrize("stale_authority", ["interrupted", "lease_expired", "lease_replaced"])
@pytest.mark.asyncio
async def test_bridge_submission_rechecks_session_and_lease_after_broker_gate(
    stale_authority: str,
) -> None:
    from cti_app.application.investigation_advisor_tools import (
        register_investigation_advisor_tool,
    )
    from tests.test_investigation_advisor_tools import Transport, make_tool

    fixture = _advisor_fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)
    transport = Transport(None)
    advisor, _sample_blob_id = make_tool(
        investigation_id=fixture.investigation_id,
        transport=transport,
    )
    existing_definition = next(
        definition
        for definition in fixture.registry.list_registered()
        if definition.name == "advisor.consult"
    )
    assert fixture.registry.unregister("advisor.consult", existing_definition.schema_version)
    register_investigation_advisor_tool(fixture.registry, adapter=advisor)
    advisor_schema_version = next(
        definition.schema_version
        for definition in fixture.registry.list_registered()
        if definition.name == "advisor.consult"
    )
    execution = broker._invocations._execution
    execution._available_capabilities = execution._available_capabilities | {"bridge.advisor"}
    original_put_bytes = advisor._artifact_store.put_bytes
    archived_prompt_calls = 0

    async def stale_authority_during_real_advisor_preparation(value, *, bucket, mime_type):
        nonlocal archived_prompt_calls
        archived_prompt_calls += 1
        archived = await original_put_bytes(value, bucket=bucket, mime_type=mime_type)
        if stale_authority == "interrupted":
            row = await sessions.get(session_id)
            assert row is not None
            sessions._sessions[session_id] = row.with_state(
                AgentSessionState.INTERRUPT_REQUESTED, now=NOW
            )
        elif stale_authority == "lease_expired":
            tasks._tasks[task.id] = _replace_task(
                task,
                heartbeat_at=NOW - timedelta(seconds=400),
                lease_expires_at=NOW - timedelta(seconds=1),
            )
        else:
            tasks._tasks[task.id] = _replace_task(
                task,
                lease_session_id=uuid4(),
                lease_fence=task.lease_fence + 1,
            )
        return archived

    advisor._artifact_store.put_bytes = stale_authority_during_real_advisor_preparation
    result = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, task),
        tool_name="advisor.consult",
        schema_version=advisor_schema_version,
        arguments={
            "consultation_type": "plan_investigation",
            "question": "Recover this question after the session stops.",
        },
        client_idempotency_key="consult-raced-with-interrupt",
    )

    assert result.error_code == "operator_interrupted_before_tool_dispatch"
    assert transport.calls == []
    assert result.output["error"]["reason"] == (
        "The agent session is stopping or has stopped. The consultation was not sent; its saved "
        "question and draft can be re-launched from the registry."
    )
    result_data = result.output["data"]["result"]
    assert result_data["refusal_guidance"] == result.output["error"]["reason"]
    assert result_data["draft_recoverable"] is True
    assert result_data["recovery_action"] == "relaunch_from_registry"
    assert UUID(result_data["prompt_blob_id"]) in advisor._artifact_store.values
    archived_prompt = advisor._artifact_store.values[UUID(result_data["prompt_blob_id"])].decode()
    assert "Recover this question after the session stops." in archived_prompt
    invocations = await _invocations(fixture)
    assert len(invocations) == 1
    assert invocations[0].normalized_parameters["question"] == (
        "Recover this question after the session stops."
    )


@pytest.mark.asyncio
async def test_broker_refuses_expired_lease_mid_call() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)
    session = _verified(session_id, fixture.investigation_id, task)

    await broker.invoke(
        session=session,
        tool_name="vt.file_report",
        schema_version="1",
        arguments=_ARGUMENTS,
        client_idempotency_key="before-expiry",
    )
    # The lease expires between two calls of the same live session.
    tasks._tasks[task.id] = _replace_task(
        task,
        heartbeat_at=NOW - timedelta(seconds=400),
        # The broker under test runs on the frozen NOW clock, so expire the lease on it too.
        lease_expires_at=NOW - timedelta(seconds=1),
    )
    with pytest.raises(AgenticLeaseRefusedError):
        await broker.invoke(
            session=session,
            tool_name="vt.file_report",
            schema_version="1",
            arguments=_ARGUMENTS,
            client_idempotency_key="after-expiry",
        )

    assert len(await _invocations(fixture)) == 1
    assert fixture.tools["vt.file_report"].calls == [_ARGUMENTS]


@pytest.mark.asyncio
async def test_broker_refuses_a_lease_expiring_exactly_at_the_check() -> None:
    """The deadline is inclusive: ``lease_expires_at == now`` is already stale."""
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    # The broker under test runs on the frozen NOW clock, so pin the deadline on it.
    task, session_id, _secret = await _seed_agent_session(
        fixture,
        tasks,
        sessions,
        expires_at=NOW,
        heartbeat_at=NOW - timedelta(seconds=1),
    )
    broker, _uow = _broker(fixture, tasks, sessions)

    with pytest.raises(AgenticLeaseRefusedError) as refused:
        await broker.invoke(
            session=_verified(session_id, fixture.investigation_id, task),
            tool_name="vt.file_report",
            schema_version="1",
            arguments=_ARGUMENTS,
            client_idempotency_key="boundary-expiry",
        )

    assert refused.value.code == "agent_session_lease_stale"
    assert await _invocations(fixture) == ()
    assert fixture.tools["vt.file_report"].calls == []


# ------------------------------------------------------------ mapped services


@pytest.mark.asyncio
async def test_broker_task_get_returns_current_lease_snapshot() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions, fence=7)
    # Status can advance after acquisition while this session retains its lease.
    current = _replace_task(task, status_version=task.status_version + 2)
    tasks._tasks[task.id] = current
    broker, uow = _broker(fixture, tasks, sessions)
    events_before = await tasks.list_events(current.id)

    result = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, current),
        tool_name="task.get",
        schema_version="1",
        arguments={},
        client_idempotency_key="task-get-current",
    )

    assert result.status == current.status.value
    assert result.output["task"] == {
        "task_id": str(current.id),
        "status": current.status.value,
        "status_version": current.status_version,
        "lease_fence": current.lease_fence,
        "lease_session_id": str(session_id),
        "lease_expires_at": current.lease_expires_at.isoformat(),
    }
    assert await tasks.get(current.id) == current
    assert await tasks.list_events(current.id) == events_before
    assert await _invocations(fixture) == ()
    assert uow.commit_count == 0


@pytest.mark.asyncio
async def test_broker_task_get_refuses_invalid_lease_or_session_authority() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, uow = _broker(fixture, tasks, sessions)
    verified = _verified(session_id, fixture.investigation_id, task)
    events_before = await tasks.list_events(task.id)

    async def attempt(
        key: str,
        expected_error: type[Exception],
        *,
        arguments: Mapping[str, object] | None = None,
    ) -> None:
        with pytest.raises(expected_error):
            await broker.invoke(
                session=verified,
                tool_name="task.get",
                schema_version="1",
                arguments=arguments or {},
                client_idempotency_key=key,
            )

    tasks._tasks[task.id] = _replace_task(task, lease_fence=task.lease_fence + 1)
    await attempt("task-get-stale", AgenticLeaseRefusedError)
    tasks._tasks[task.id] = _replace_task(task, lease_session_id=uuid4())
    await attempt("task-get-other-session", AgenticLeaseRefusedError)
    tasks._tasks[task.id] = _replace_task(
        task,
        lease_session_id=uuid4(),
        lease_fence=task.lease_fence + 1,
    )
    await attempt("task-get-replaced-session", AgenticLeaseRefusedError)
    tasks._tasks[task.id] = _replace_task(
        task,
        heartbeat_at=NOW - timedelta(seconds=400),
        lease_expires_at=NOW - timedelta(seconds=1),
    )
    await attempt("task-get-expired", AgenticLeaseRefusedError)
    tasks._tasks[task.id] = _replace_task(
        task,
        status=TaskStatus.READY,
        lease_id=None,
        lease_session_id=None,
        lease_expires_at=None,
        heartbeat_at=None,
    )
    await attempt("task-get-released", AgenticLeaseRefusedError)
    tasks._tasks[task.id] = task
    await attempt(
        "task-get-foreign-task",
        AgenticBindingRefusedError,
        arguments={"task_id": str(uuid4())},
    )

    row = await sessions.get(session_id)
    assert row is not None
    sessions._sessions[session_id] = row.with_state(AgentSessionState.CLOSED, now=NOW)
    await attempt("task-get-inactive", AgenticSessionInactiveError)
    assert await tasks.get(task.id) == task
    assert await tasks.list_events(task.id) == events_before
    assert await _invocations(fixture) == ()
    assert uow.commit_count == 0


@pytest.mark.asyncio
async def test_broker_task_get_allows_awaiting_input_but_refuses_interrupt_requested_session() -> (
    None
):
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, uow = _broker(fixture, tasks, sessions)
    verified = _verified(session_id, fixture.investigation_id, task)

    awaiting_input = _replace_task(task, status=TaskStatus.AWAITING_INPUT)
    tasks._tasks[task.id] = awaiting_input
    result = await broker.invoke(
        session=verified,
        tool_name="task.get",
        schema_version="1",
        arguments={},
        client_idempotency_key="task-get-awaiting-input",
    )
    assert result.status == TaskStatus.AWAITING_INPUT.value

    tasks._tasks[task.id] = task
    row = await sessions.get(session_id)
    assert row is not None
    sessions._sessions[session_id] = row.with_state(AgentSessionState.INTERRUPT_REQUESTED, now=NOW)
    with pytest.raises(AgenticSessionInactiveError):
        await broker.invoke(
            session=verified,
            tool_name="task.get",
            schema_version="1",
            arguments={},
            client_idempotency_key="task-get-interrupt-requested",
        )
    assert await tasks.get(task.id) == task
    assert await tasks.list_events(task.id) == ()
    assert await _invocations(fixture) == ()
    assert uow.commit_count == 0


@pytest.mark.asyncio
async def test_stopped_session_after_running_commit_prevents_external_dispatch() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)
    original_commit = fixture.service._commit_uow
    stop_recorded = False

    async def commit_then_stop() -> None:
        nonlocal stop_recorded
        await original_commit()
        if stop_recorded:
            return
        invocations = await fixture.invocations.list_for_investigation(fixture.investigation_id)
        if not any(item.status is ToolInvocationStatus.RUNNING for item in invocations):
            return
        row = await sessions.get(session_id)
        assert row is not None
        interrupt_requested = row.with_state(AgentSessionState.INTERRUPT_REQUESTED, now=NOW)
        interrupt_requested = await sessions.update_state(
            interrupt_requested,
            expected_state_version=row.state_version,
        )
        stopped = interrupt_requested.with_state(AgentSessionState.STOPPED, now=NOW)
        await sessions.update_state(stopped, expected_state_version=interrupt_requested.state_version)
        stop_recorded = True

    fixture.service._commit_uow = commit_then_stop
    result = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, task),
        tool_name="vt.file_report",
        schema_version="1",
        arguments=_ARGUMENTS,
        client_idempotency_key="stopped-after-running-commit",
    )

    stopped = await sessions.get(session_id)
    assert stop_recorded is True
    assert stopped is not None and stopped.state is AgentSessionState.STOPPED
    assert await tasks.get(task.id) == task
    assert result.error_code == "operator_interrupted_before_tool_dispatch"
    assert fixture.tools["vt.file_report"].calls == []


@pytest.mark.asyncio
async def test_broker_task_heartbeat_keeps_stale_status_cas_refusal() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)

    with pytest.raises(StaleTaskVersionError):
        await broker.invoke(
            session=_verified(session_id, fixture.investigation_id, task),
            tool_name="task.heartbeat",
            schema_version="1",
            arguments={"expected_status_version": task.status_version - 1, "lease_fence": 1},
            client_idempotency_key="heartbeat-stale-status",
        )


@pytest.mark.asyncio
async def test_broker_maps_task_commands_to_the_engine() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, uow = _broker(fixture, tasks, sessions)
    verified = _verified(session_id, fixture.investigation_id, task)

    heartbeat = await broker.invoke(
        session=verified,
        tool_name="task.heartbeat",
        schema_version="1",
        arguments={"expected_status_version": 3, "lease_fence": 1},
        client_idempotency_key="heartbeat-1",
    )
    assert heartbeat.status == TaskStatus.RUNNING.value
    assert heartbeat.output["task"]["lease_fence"] == 1
    stored = await tasks.get(task.id)
    assert stored is not None
    assert stored.heartbeat_at is not None
    assert uow.commit_count >= 1

    submitted = await broker.invoke(
        session=verified,
        tool_name="task.submit_result",
        schema_version="1",
        arguments={
            "expected_status_version": 3,
            "lease_fence": 1,
            "result_refs": [{"id": str(uuid4()), "kind": "observation"}],
        },
        client_idempotency_key="submit-1",
    )
    assert submitted.status == TaskStatus.AWAITING_REVIEW.value
    stored = await tasks.get(task.id)
    assert stored is not None
    assert submitted.output["task"]["lease_fence"] == stored.lease_fence
    assert stored.status is TaskStatus.AWAITING_REVIEW
    assert stored.lease_id is None
    closed = await sessions.get(session_id)
    assert closed is not None
    assert closed.state is AgentSessionState.CLOSED


async def _workspace_binding(uow: _BrokerUnitOfWork, investigation_id: UUID) -> str:
    workspace_id = "ws-" + uuid4().hex
    await uow.workspace_bindings.add_if_absent(
        WorkspaceBindingV1(
            workspace_id=workspace_id,
            investigation_id=investigation_id,
            subject_id=uuid4(),
            delivery_code="IR202611",
            article_slug="bluemoon-cn",
            synthesis_sha256="d" * 64,
            created_at=NOW,
        )
    )
    return workspace_id


def _file_revision(
    *,
    workspace_id: str,
    revision_id: str,
    path: str,
    sha256: str,
    task_id: UUID | None,
) -> Any:
    return SimpleNamespace(
        workspace_id=workspace_id,
        revision_id=revision_id,
        path=path,
        sha256=sha256,
        task_id=task_id,
    )


async def _record_note_capture(
    uow: _BrokerUnitOfWork,
    *,
    investigation_id: UUID,
    task_id: UUID,
    session_id: UUID,
    path: str,
    revision_id: str,
    sha256: str,
) -> None:
    invocation = ToolInvocation(
        investigation_id=investigation_id,
        operation_key=f"note-capture:{uuid4()}",
        tool_name="note.capture",
        schema_version="1",
        normalized_parameters={
            "target": "result",
            "path": path,
            "revision_id": revision_id,
            "sha256": sha256,
        },
        purpose="record the workspace revision returned by note.capture",
        status=ToolInvocationStatus.SUCCEEDED,
        task_id=task_id,
        agent_session_id=session_id,
        actor_kind=ToolInvocationActorKind.OPERATOR,
        actor_id=OPERATOR_ID,
        created_at=NOW,
        updated_at=NOW,
    )
    await uow.tool_invocations.add_if_absent(invocation)


def _record_handoff_file(
    uow: _BrokerUnitOfWork,
    *,
    handoff_id: UUID,
    investigation_id: UUID,
    task_id: UUID,
    revision_id: str,
    path: str,
    sha256: str,
) -> None:
    uow.investigation_handoffs.items[handoff_id] = SimpleNamespace(
        handoff=SimpleNamespace(
            investigation_id=str(investigation_id),
            task_id=str(task_id),
            files=(
                SimpleNamespace(
                    workspace_revision_id=revision_id,
                    file_relpath=path,
                    file_sha256=sha256,
                ),
            ),
        )
    )


@pytest.mark.asyncio
async def test_broker_implicitly_adopts_existing_handoff_file() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    handoff_id = uuid4()
    task, session_id, _secret = await _seed_agent_session(
        fixture, tasks, sessions, handoff_ref=handoff_id
    )
    broker, uow = _broker(fixture, tasks, sessions)
    workspace_id = await _workspace_binding(uow, fixture.investigation_id)
    revision_id = "rev-" + "a" * 32
    sha256 = "a" * 64
    path = "results/previous.md"
    uow.workspace_file_revisions.items[(workspace_id, revision_id)] = _file_revision(
        workspace_id=workspace_id,
        revision_id=revision_id,
        path=path,
        sha256=sha256,
        task_id=uuid4(),
    )
    _record_handoff_file(
        uow,
        handoff_id=handoff_id,
        investigation_id=fixture.investigation_id,
        task_id=task.id,
        revision_id=revision_id,
        path=path,
        sha256=sha256,
    )
    fresh_revision_id = "rev-" + "b" * 32
    fresh_sha256 = "b" * 64
    fresh_path = "results/current.md"
    uow.workspace_file_revisions.items[(workspace_id, fresh_revision_id)] = _file_revision(
        workspace_id=workspace_id,
        revision_id=fresh_revision_id,
        path=fresh_path,
        sha256=fresh_sha256,
        task_id=task.id,
    )
    await _record_note_capture(
        uow,
        investigation_id=fixture.investigation_id,
        task_id=task.id,
        session_id=session_id,
        path=fresh_path,
        revision_id=fresh_revision_id,
        sha256=fresh_sha256,
    )

    submitted = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, task),
        tool_name="task.submit_result",
        schema_version="1",
        arguments={
            "expected_status_version": 3,
            "lease_fence": 1,
            "result_refs": [
                {"kind": "file", "revision_id": fresh_revision_id},
                {"kind": "file", "id": revision_id},
            ],
        },
        client_idempotency_key="submit-implicit-handoff",
    )

    assert submitted.status == TaskStatus.AWAITING_REVIEW.value
    projected_ref = submitted.output["task"]["result_refs"][1]
    assert projected_ref["provenance_status"] == "adopted_implicitly"
    assert projected_ref["adopted_implicitly"] is True
    assert projected_ref["original_producing_session_id"] is None
    assert projected_ref["revision_id"] == revision_id
    assert projected_ref["legacy_id"] == revision_id
    stored = await tasks.get(task.id)
    assert stored is not None and stored.status is TaskStatus.AWAITING_REVIEW
    assert stored.lease_session_id is None and stored.lease_fence == 2
    active_session = await sessions.get(session_id)
    assert active_session is not None and active_session.state is AgentSessionState.CLOSED
    assert await uow.workspace_file_revisions.get(workspace_id, fresh_revision_id) is not None


@pytest.mark.asyncio
async def test_broker_accepts_an_explicitly_adopted_handoff_file() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    handoff_id = uuid4()
    task, session_id, _secret = await _seed_agent_session(
        fixture, tasks, sessions, handoff_ref=handoff_id
    )
    broker, uow = _broker(fixture, tasks, sessions)
    workspace_id = await _workspace_binding(uow, fixture.investigation_id)
    revision_id = "rev-" + "b" * 32
    sha256 = "b" * 64
    path = "results/adopted.md"
    uow.workspace_file_revisions.items[(workspace_id, revision_id)] = _file_revision(
        workspace_id=workspace_id,
        revision_id=revision_id,
        path=path,
        sha256=sha256,
        task_id=uuid4(),
    )
    _record_handoff_file(
        uow,
        handoff_id=handoff_id,
        investigation_id=fixture.investigation_id,
        task_id=task.id,
        revision_id=revision_id,
        path=path,
        sha256=sha256,
    )

    result = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, task),
        tool_name="task.submit_result",
        schema_version="1",
        arguments={
            "expected_status_version": 3,
            "lease_fence": 1,
            "result_refs": [
                {
                    "kind": "file",
                    "revision_id": revision_id,
                    "path": path,
                    "sha256": sha256,
                    "adopted": True,
                }
            ],
        },
        client_idempotency_key="submit-adopted-handoff",
    )

    assert result.status == TaskStatus.AWAITING_REVIEW.value
    projected_ref = result.output["task"]["result_refs"][0]
    assert projected_ref["adopted"] is True
    assert projected_ref["provenance_status"] == "adopted_explicitly"


@pytest.mark.asyncio
async def test_broker_accepts_a_file_revision_captured_by_submitting_session() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, uow = _broker(fixture, tasks, sessions)
    workspace_id = await _workspace_binding(uow, fixture.investigation_id)
    revision_id = "rev-" + "c" * 32
    sha256 = "c" * 64
    path = "results/fresh.md"
    uow.workspace_file_revisions.items[(workspace_id, revision_id)] = _file_revision(
        workspace_id=workspace_id,
        revision_id=revision_id,
        path=path,
        sha256=sha256,
        task_id=task.id,
    )
    await _record_note_capture(
        uow,
        investigation_id=fixture.investigation_id,
        task_id=task.id,
        session_id=session_id,
        path=path,
        revision_id=revision_id,
        sha256=sha256,
    )

    result = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, task),
        tool_name="task.submit_result",
        schema_version="1",
        arguments={
            "expected_status_version": 3,
            "lease_fence": 1,
            "result_refs": [
                {
                    "kind": "file",
                    "revision_id": revision_id,
                    "path": path,
                    "sha256": sha256,
                }
            ],
        },
        client_idempotency_key="submit-current-capture",
    )

    assert result.status == TaskStatus.AWAITING_REVIEW.value


@pytest.mark.asyncio
async def test_broker_note_capture_preserves_anchor_and_implicitly_adopts_existing_revision() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    handoff_id = uuid4()
    task, session_id, _secret = await _seed_agent_session(
        fixture, tasks, sessions, handoff_ref=handoff_id
    )
    broker_uow = _BrokerUnitOfWork(fixture, tasks, sessions)
    workspace_id = await _workspace_binding(broker_uow, fixture.investigation_id)
    prior_session_id = uuid4()
    path = f"notes/agents/{task.id}/report.md"
    content = "# Report\n"
    sha256 = hashlib.sha256(content.encode()).hexdigest()
    revision = _write_result(workspace_id, path, content.encode(), "agent", str(task.id)).revision
    agent = _RecordingWorkspaceAgent()
    agent.revisions.append(revision)
    await _record_note_capture(
        broker_uow,
        investigation_id=fixture.investigation_id,
        task_id=task.id,
        session_id=prior_session_id,
        path=path,
        revision_id=revision.revision_id,
        sha256=sha256,
    )
    _record_handoff_file(
        broker_uow,
        handoff_id=handoff_id,
        investigation_id=fixture.investigation_id,
        task_id=task.id,
        revision_id=revision.revision_id,
        path=path,
        sha256=sha256,
    )
    notes = AgenticNoteCaptureService(
        uow_factory=lambda: _NoteUnitOfWork(
            broker_uow.workspace_bindings, broker_uow.workspace_file_revisions
        ),
        workspace_agent=agent,
    )
    broker = AgenticToolBroker(
        investigation_id=fixture.investigation_id,
        prose_authority=ProseAuthority.BRIDGE_ONLY,
        uow=broker_uow,
        invocations=_service(fixture),
        handoffs=None,
        notes=notes,
        task_limits=TASK_LIMIT_DEFAULTS,
        clock=_test_clock,
        commit=broker_uow.commit,
    )
    session = _verified(session_id, fixture.investigation_id, task)

    captured = await broker.invoke(
        session=session,
        tool_name="note.capture",
        schema_version="1",
        arguments={"relpath": "report.md", "text": content},
        client_idempotency_key="note-existing-revision",
    )

    assert captured.output["revision_id"] == revision.revision_id
    assert captured.output["produced_by_this_session"] is False
    assert captured.output["requires_adoption"] is False
    assert captured.output["adopted_implicitly"] is True
    assert captured.output["provenance_status"] == "adopted_implicitly"
    assert captured.output["original_producing_session_id"] == str(prior_session_id)
    captures = tuple(
        invocation
        for invocation in await broker_uow.tool_invocations.list_for_investigation(
            fixture.investigation_id
        )
        if invocation.tool_name == "note.capture"
        and invocation.normalized_parameters.get("revision_id") == revision.revision_id
    )
    assert [invocation.agent_session_id for invocation in captures] == [prior_session_id]

    untracked_path = f"notes/agents/{task.id}/untracked.md"
    untracked_content = "# Existing without backend provenance\n"
    untracked_sha256 = hashlib.sha256(untracked_content.encode()).hexdigest()
    untracked_revision = _write_result(
        workspace_id,
        untracked_path,
        untracked_content.encode(),
        "agent",
        str(task.id),
    ).revision
    agent.revisions.append(untracked_revision)
    untracked = await broker.invoke(
        session=session,
        tool_name="note.capture",
        schema_version="1",
        arguments={"relpath": "untracked.md", "text": untracked_content},
        client_idempotency_key="note-existing-without-provenance",
    )
    assert untracked.output["created"] is False
    assert untracked.output["already_present"] is True
    assert untracked.output["produced_by_this_session"] is False
    assert untracked.output["requires_adoption"] is False
    assert untracked.output["adopted_implicitly"] is True
    assert untracked.output["original_producing_session_id"] is None
    assert not any(
        invocation.tool_name == "note.capture"
        and invocation.normalized_parameters.get("revision_id") == untracked_revision.revision_id
        for invocation in await broker_uow.tool_invocations.list_for_investigation(
            fixture.investigation_id
        )
    )

    submitted = await broker.invoke(
        session=session,
        tool_name="task.submit_result",
        schema_version="1",
        arguments={
            "expected_status_version": 3,
            "lease_fence": 1,
            "result_refs": [
                {
                    "kind": "file",
                    "revision_id": captured.output["revision_id"],
                    "path": captured.output["path"],
                    "sha256": captured.output["sha256"],
                    "adopted": False,
                },
                {
                    "kind": "file",
                    "revision_id": untracked.output["revision_id"],
                    "path": untracked.output["path"],
                    "sha256": untracked.output["sha256"],
                },
            ],
        },
        client_idempotency_key="submit-existing-revision-unadopted",
    )
    assert submitted.status == TaskStatus.AWAITING_REVIEW.value
    projected_ref = submitted.output["task"]["result_refs"][0]
    assert projected_ref["provenance_status"] == "adopted_implicitly"
    assert projected_ref["adopted_implicitly"] is True
    assert projected_ref["original_producing_session_id"] == str(prior_session_id)
    assert projected_ref["adopted"] is False
    untracked_projection = submitted.output["task"]["result_refs"][1]
    assert untracked_projection["provenance_status"] == "adopted_implicitly"
    assert untracked_projection["original_producing_session_id"] is None
    stored = await tasks.get(task.id)
    assert stored is not None and stored.status is TaskStatus.AWAITING_REVIEW
    assert stored.result_refs[0]["original_producing_session_id"] == str(prior_session_id)


@pytest.mark.asyncio
async def test_broker_normalizes_conflicting_file_reference_identifiers_with_warning() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, uow = _broker(fixture, tasks, sessions)
    workspace_id = await _workspace_binding(uow, fixture.investigation_id)
    revision_id = "rev-" + "c" * 32
    path = "results/current.md"
    sha256 = "c" * 64
    uow.workspace_file_revisions.items[(workspace_id, revision_id)] = _file_revision(
        workspace_id=workspace_id,
        revision_id=revision_id,
        path=path,
        sha256=sha256,
        task_id=task.id,
    )
    await _record_note_capture(
        uow,
        investigation_id=fixture.investigation_id,
        task_id=task.id,
        session_id=session_id,
        path=path,
        revision_id=revision_id,
        sha256=sha256,
    )

    result = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, task),
        tool_name="task.submit_result",
        schema_version="1",
        arguments={
            "expected_status_version": 3,
            "lease_fence": 1,
            "result_refs": [
                {
                    "kind": "file",
                    "revision_id": revision_id,
                    "id": "rev-" + "d" * 32,
                    "path": path,
                    "sha256": sha256,
                }
            ],
        },
        client_idempotency_key="submit-conflicting-ref-identifiers",
    )

    assert result.status == TaskStatus.AWAITING_REVIEW.value
    normalized_ref = result.output["task"]["result_refs"][0]
    assert normalized_ref["revision_id"] == revision_id
    assert normalized_ref["legacy_id"] == "rev-" + "d" * 32
    assert "id" not in normalized_ref
    assert normalized_ref["normalization_warnings"] == [
        {
            "code": "legacy_id_conflict",
            "message": "revision_id was authoritative; legacy id was retained",
        }
    ]
    stored = await tasks.get(task.id)
    assert stored is not None and stored.result_refs[0]["legacy_id"] == "rev-" + "d" * 32


@pytest.mark.asyncio
async def test_broker_refuses_a_file_ref_with_a_mismatched_path() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, uow = _broker(fixture, tasks, sessions)
    workspace_id = await _workspace_binding(uow, fixture.investigation_id)
    revision_id = "rev-" + "e" * 32
    uow.workspace_file_revisions.items[(workspace_id, revision_id)] = _file_revision(
        workspace_id=workspace_id,
        revision_id=revision_id,
        path="results/canonical.md",
        sha256="e" * 64,
        task_id=task.id,
    )

    with pytest.raises(TaskCommandError) as refused:
        await broker.invoke(
            session=_verified(session_id, fixture.investigation_id, task),
            tool_name="task.submit_result",
            schema_version="1",
            arguments={
                "expected_status_version": 3,
                "lease_fence": 1,
                "result_refs": [
                    {
                        "kind": "file",
                        "revision_id": revision_id,
                        "path": "results/incorrect.md",
                    }
                ],
            },
            client_idempotency_key="submit-mismatched-file-path",
        )

    assert refused.value.code == "task_result_file_ref_invalid"
    stored = await tasks.get(task.id)
    assert stored is not None and stored.status is TaskStatus.RUNNING
    assert stored.lease_session_id == session_id and stored.lease_fence == 1


@pytest.mark.asyncio
async def test_broker_refuses_a_file_ref_with_a_mismatched_sha256() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, uow = _broker(fixture, tasks, sessions)
    workspace_id = await _workspace_binding(uow, fixture.investigation_id)
    revision_id = "rev-" + "d" * 32
    path = "results/fresh.md"
    actual_sha256 = "d" * 64
    uow.workspace_file_revisions.items[(workspace_id, revision_id)] = _file_revision(
        workspace_id=workspace_id,
        revision_id=revision_id,
        path=path,
        sha256=actual_sha256,
        task_id=task.id,
    )
    await _record_note_capture(
        uow,
        investigation_id=fixture.investigation_id,
        task_id=task.id,
        session_id=session_id,
        path=path,
        revision_id=revision_id,
        sha256=actual_sha256,
    )

    with pytest.raises(TaskCommandError) as refused:
        await broker.invoke(
            session=_verified(session_id, fixture.investigation_id, task),
            tool_name="task.submit_result",
            schema_version="1",
            arguments={
                "expected_status_version": 3,
                "lease_fence": 1,
                "result_refs": [{"kind": "file", "revision_id": revision_id, "sha256": "e" * 64}],
            },
            client_idempotency_key="submit-wrong-sha",
        )

    assert refused.value.code == "task_result_file_ref_invalid"
    stored = await tasks.get(task.id)
    assert stored is not None and stored.status is TaskStatus.RUNNING


@pytest.mark.asyncio
async def test_broker_refuses_a_revision_from_another_investigation_workspace() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, uow = _broker(fixture, tasks, sessions)
    local_workspace_id = await _workspace_binding(uow, fixture.investigation_id)
    foreign_workspace_id = "ws-" + uuid4().hex
    revision_id = "rev-" + "f" * 32
    sha256 = "f" * 64
    path = "results/foreign.md"
    uow.workspace_file_revisions.items[(foreign_workspace_id, revision_id)] = _file_revision(
        workspace_id=foreign_workspace_id,
        revision_id=revision_id,
        path=path,
        sha256=sha256,
        task_id=task.id,
    )

    with pytest.raises(TaskCommandError) as refused:
        await broker.invoke(
            session=_verified(session_id, fixture.investigation_id, task),
            tool_name="task.submit_result",
            schema_version="1",
            arguments={
                "expected_status_version": 3,
                "lease_fence": 1,
                "result_refs": [
                    {
                        "kind": "file",
                        "revision_id": revision_id,
                        "path": path,
                        "sha256": sha256,
                    }
                ],
            },
            client_idempotency_key="submit-foreign-workspace",
        )

    assert refused.value.code == "task_result_file_ref_invalid"
    assert await uow.workspace_file_revisions.get(local_workspace_id, revision_id) is None
    stored = await tasks.get(task.id)
    assert stored is not None and stored.status is TaskStatus.RUNNING


@pytest.mark.asyncio
async def test_broker_submit_result_flushes_the_host_release_after_commit() -> None:
    """B2: the broker closes a leased session and must stop its host after commit."""
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    uow = _BrokerUnitOfWork(fixture, tasks, sessions)
    timeline: list[str] = []
    flushed: list[list[TaskSessionRelease]] = []

    async def commit() -> None:
        uow.commit_count += 1
        timeline.append("commit")

    async def release(items: Any) -> None:
        timeline.append("flush")
        flushed.append(list(items))

    broker = AgenticToolBroker(
        investigation_id=fixture.investigation_id,
        prose_authority=ProseAuthority.BRIDGE_ONLY,
        uow=uow,
        invocations=_service(fixture),
        handoffs=None,
        task_limits=TASK_LIMIT_DEFAULTS,
        clock=_test_clock,
        commit=commit,
        release_host=release,
    )
    submitted = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, task),
        tool_name="task.submit_result",
        schema_version="1",
        arguments={
            "expected_status_version": 3,
            "lease_fence": 1,
            "result_refs": [{"id": str(uuid4()), "kind": "observation"}],
        },
        client_idempotency_key="submit-flush-1",
    )

    assert submitted.status == TaskStatus.AWAITING_REVIEW.value
    assert timeline == ["commit", "flush"]
    assert len(flushed) == 1
    assert flushed[0][0].session_id == session_id
    assert flushed[0][0].outcome is TaskSessionOutcome.CLOSED
    stored = await sessions.get(session_id)
    assert stored is not None and stored.state is AgentSessionState.CLOSED


@pytest.mark.asyncio
async def test_broker_maps_handoff_submit_to_the_session_task() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)

    calls: list[dict[str, Any]] = []

    class _FakeHandoffs:
        async def create(self, investigation_id: UUID, **kwargs: Any) -> Any:
            calls.append({"investigation_id": investigation_id, **kwargs})
            return SimpleNamespace(
                handoff=SimpleNamespace(
                    to_payload=lambda: {"handoff_id": "handoff-1", "task_id": str(task.id)}
                )
            )

    broker, _uow = _broker(
        fixture,
        tasks,
        sessions,
        handoffs=cast(InvestigationHandoffService, _FakeHandoffs()),
    )

    result = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, task),
        tool_name="handoff.submit",
        schema_version="investigation-handoff.v1",
        arguments={
            "investigation_id": str(fixture.investigation_id),
            "task_id": str(task.id),
            "to_actor": {"kind": "human", "actor_id": "analyst:test"},
            "next_action": "Review the loader result.",
        },
        client_idempotency_key="handoff-1",
    )

    assert result.status == "handoff_recorded"
    assert len(calls) == 1
    assert calls[0]["investigation_id"] == fixture.investigation_id
    assert calls[0]["request"].task_id == task.id
    assert calls[0]["actor"].kind.value == "operator"
    assert calls[0]["actor"].actor_id == OPERATOR_ID
    assert calls[0]["idempotency_key"].startswith(f"agent:{session_id}:{task.id}:")


@pytest.mark.asyncio
async def test_handoff_replay_refuses_a_lease_transferred_after_the_cheap_gate() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    calls: list[dict[str, Any]] = []

    class _StoredHandoffs:
        async def create(self, investigation_id: UUID, **kwargs: Any) -> Any:
            calls.append({"investigation_id": investigation_id, **kwargs})
            return SimpleNamespace(
                handoff=SimpleNamespace(
                    to_payload=lambda: {
                        "handoff_id": "stored-handoff",
                        "task_id": str(task.id),
                    }
                )
            )

    broker, _uow = _broker(
        fixture,
        tasks,
        sessions,
        handoffs=cast(InvestigationHandoffService, _StoredHandoffs()),
    )
    original_authority_check = broker._current_lease_task

    async def transfer_after_cheap_authority_check(session, *, now):
        observed_task = await original_authority_check(session, now=now)
        tasks._tasks[task.id] = _replace_task(
            observed_task,
            lease_session_id=uuid4(),
            lease_fence=observed_task.lease_fence + 1,
        )
        return observed_task

    broker._current_lease_task = transfer_after_cheap_authority_check
    with pytest.raises(AgenticLeaseRefusedError):
        await broker.invoke(
            session=_verified(session_id, fixture.investigation_id, task),
            tool_name="handoff.submit",
            schema_version="investigation-handoff.v1",
            arguments={
                "investigation_id": str(fixture.investigation_id),
                "task_id": str(task.id),
                "to_actor": {"kind": "human", "actor_id": "analyst:test"},
                "next_action": "Review the loader result.",
            },
            client_idempotency_key="handoff-replay-after-transfer",
        )
    assert calls == []


@pytest.mark.asyncio
async def test_broker_refuses_handoff_for_another_task() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)

    with pytest.raises(AgenticBindingRefusedError) as refused:
        await broker.invoke(
            session=_verified(session_id, fixture.investigation_id, task),
            tool_name="handoff.submit",
            schema_version="investigation-handoff.v1",
            arguments={
                "task_id": str(uuid4()),
                "to_actor": {"kind": "human", "actor_id": "analyst:test"},
                "next_action": "Review another task.",
            },
            client_idempotency_key="handoff-wrong-task",
        )

    assert refused.value.code == "agent_session_binding_mismatch"


# ------------------------------------------------------------------ rule tools


def _enable_rule_tool_capability(fixture: _Fixture, name: str) -> None:
    capabilities = frozenset((*fixture.available_capabilities, name))
    fixture.available_capabilities = capabilities
    fixture.service._available_capabilities = capabilities
    fixture.envelope = replace(
        fixture.envelope,
        budget=InvestigationBudget(
            limits={
                BudgetDimension.BRIDGE_TURNS: 8,
                BudgetDimension.VT_UNITS: 20,
                BudgetDimension.TOOL_SECONDS: 300,
            }
        ),
    )


@pytest.mark.asyncio
async def test_broker_dispatches_enabled_rule_tool_through_registry() -> None:
    fixture = _fixture()
    tool_name = "rule.propose"
    _enable_rule_tool_capability(fixture, tool_name)

    class RuleAdapter:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def execute(
            self, arguments: Mapping[str, Any], _context: ToolExecutionContext
        ) -> ToolResult:
            self.calls.append(dict(arguments))
            return ToolResult(
                status=ToolInvocationStatus.SUCCEEDED,
                budget_consumed={BudgetDimension.TOOL_SECONDS: 1},
                output={"candidate_id": str(uuid4()), "status": "proposed"},
            )

    adapter = RuleAdapter()
    fixture.registry.register(
        ToolDefinition(
            name=tool_name,
            schema_version="1",
            input_schema=RULE_PROPOSE_SCHEMA,
            effect=ToolEffect.LOCAL_COMPUTE,
            cost_model={BudgetDimension.TOOL_SECONDS: 30},
            confidentiality=ToolConfidentiality.INTERNAL,
            limitations=("Offline broker dispatch test.",),
            capability_key=tool_name,
        ),
        adapter,
    )
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)

    result = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, task),
        tool_name=tool_name,
        schema_version="1",
        arguments={"condition": "all"},
        client_idempotency_key="rule-propose-active",
    )

    assert result.status == ToolInvocationStatus.SUCCEEDED.value
    assert result.invocation_id is not None
    assert result.error_code is None
    assert adapter.calls == [{"condition": "all"}]
    rows = await _invocations(fixture)
    assert len(rows) == 1
    assert rows[0].tool_name == tool_name
    assert rows[0].task_id == task.id
    assert rows[0].agent_session_id == session_id


@pytest.mark.asyncio
async def test_broker_dispatches_evidence_get_through_registry() -> None:
    fixture = _fixture()
    observation_id = uuid4()
    capability = "investigation.local_read"
    fixture.available_capabilities = frozenset((*fixture.available_capabilities, capability))
    fixture.service._available_capabilities = fixture.available_capabilities

    class EvidenceAdapter:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def execute(
            self, arguments: Mapping[str, Any], _context: ToolExecutionContext
        ) -> ToolResult:
            self.calls.append(dict(arguments))
            return ToolResult(
                status=ToolInvocationStatus.SUCCEEDED,
                output={"observation_id": str(observation_id)},
            )

    adapter = EvidenceAdapter()
    fixture.registry.register(
        ToolDefinition(
            name="evidence.get",
            schema_version="1",
            input_schema={
                "type": "object",
                "properties": {"observation_id": {"type": "string", "format": "uuid"}},
                "required": ["observation_id"],
                "additionalProperties": False,
            },
            effect=ToolEffect.LOCAL_READ,
            cost_model={},
            confidentiality=ToolConfidentiality.INTERNAL,
            limitations=("Offline static registry dispatch test.",),
            capability_key=capability,
        ),
        adapter,
    )
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)

    result = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, task),
        tool_name="evidence.get",
        schema_version="1",
        arguments={"observation_id": str(observation_id)},
        client_idempotency_key="evidence-get-static",
    )

    assert result.status == ToolInvocationStatus.SUCCEEDED.value
    assert result.error_code is None
    assert adapter.calls == [{"observation_id": str(observation_id)}]
    rows = await _invocations(fixture)
    assert len(rows) == 1
    assert rows[0].tool_name == "evidence.get"
    assert rows[0].task_id == task.id
    assert rows[0].agent_session_id == session_id


@pytest.mark.asyncio
async def test_registered_read_revalidates_lease_after_context_prelude() -> None:
    fixture = _fixture()
    observation_id = uuid4()
    capability = "investigation.local_read"
    fixture.available_capabilities = frozenset((*fixture.available_capabilities, capability))
    fixture.service._available_capabilities = fixture.available_capabilities

    class EvidenceAdapter:
        async def execute(
            self, _arguments: Mapping[str, Any], _context: ToolExecutionContext
        ) -> ToolResult:
            return ToolResult(status=ToolInvocationStatus.SUCCEEDED, output={})

    fixture.registry.register(
        ToolDefinition(
            name="evidence.get",
            schema_version="1",
            input_schema={
                "type": "object",
                "properties": {"observation_id": {"type": "string", "format": "uuid"}},
                "required": ["observation_id"],
                "additionalProperties": False,
            },
            effect=ToolEffect.LOCAL_READ,
            cost_model={},
            confidentiality=ToolConfidentiality.INTERNAL,
            limitations=("Offline lock-order oracle.",),
            capability_key=capability,
        ),
        EvidenceAdapter(),
    )
    state = await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)
    context_started = asyncio.Event()
    context_finished = asyncio.Event()
    release_context = asyncio.Event()
    lock_before_context_finished = False
    lock_order: list[str] = []
    original_lock_investigation = tasks.lock_investigation
    original_lock_task = tasks.lock_task
    original_authority_check = broker._require_current_authority

    async def blocked_context(**_kwargs: Any) -> Any:
        context_started.set()
        await release_context.wait()
        context_finished.set()
        return SimpleNamespace(
            context=SimpleNamespace(advisor_guidance=None),
            working_state_version=state.version,
        )

    async def observe_investigation_lock(investigation_id: UUID) -> None:
        nonlocal lock_before_context_finished
        if not context_finished.is_set():
            lock_before_context_finished = True
        lock_order.append("investigation_lock")
        await original_lock_investigation(investigation_id)

    async def observe_task_lock(task_id: UUID) -> Any:
        lock_order.append("task_lock")
        return await original_lock_task(task_id)

    def observe_authority_check(
        session: Any,
        session_row: Any,
        task: Any,
        *,
        now: datetime,
    ) -> Any:
        nonlocal lock_before_context_finished
        if context_finished.is_set():
            if lock_order[-2:] != ["investigation_lock", "task_lock"]:
                raise AssertionError("lease authority was checked before both locks were acquired")
            lock_order.append("authority_revalidated")
        elif len(lock_order) > 0:
            lock_before_context_finished = True
        return original_authority_check(session, session_row, task, now=now)

    broker._invocations.get_context = blocked_context
    tasks.lock_investigation = observe_investigation_lock
    tasks.lock_task = observe_task_lock
    broker._require_current_authority = observe_authority_check
    invocation = asyncio.create_task(
        broker.invoke(
            session=_verified(session_id, fixture.investigation_id, task),
            tool_name="evidence.get",
            schema_version="1",
            arguments={"observation_id": str(observation_id)},
            client_idempotency_key="evidence-get-context-lock-order",
        )
    )
    try:
        await asyncio.wait_for(context_started.wait(), timeout=1)
        assert not lock_before_context_finished, (
            "the task lease lock must not be held while the registered read builds context"
        )
    finally:
        release_context.set()
    result = await invocation
    assert result.status == ToolInvocationStatus.SUCCEEDED.value
    assert context_finished.is_set()
    assert not lock_before_context_finished
    assert lock_order == ["investigation_lock", "task_lock", "authority_revalidated"]


@pytest.mark.asyncio
async def test_broker_returns_bounded_unavailable_for_disabled_rule_engine() -> None:
    fixture = _fixture()
    tool_name = "rule.propose"
    _enable_rule_tool_capability(fixture, tool_name)
    register_rule_tools(
        fixture.registry,
        tool_names=(tool_name,),
        workbench=None,
        candidates=None,
        associations=None,
        corpus_bytes=None,
        recorder=None,
    )
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)

    result = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, task),
        tool_name=tool_name,
        schema_version="1",
        arguments={"condition": "all"},
        client_idempotency_key="rule-propose-unavailable",
    )

    assert result.status == ToolInvocationStatus.UNAVAILABLE.value
    assert result.invocation_id is not None
    assert result.error_code in {"rule_workbench_unavailable", "tool_unavailable"}
    data = result.output.get("data")
    assert isinstance(data, Mapping)
    safe_result = data.get("result")
    assert isinstance(safe_result, Mapping)
    assert safe_result == {"error_code": result.error_code}
    rows = await _invocations(fixture)
    assert len(rows) == 1
    assert rows[0].tool_name == tool_name
    assert rows[0].status is ToolInvocationStatus.UNAVAILABLE


@pytest.mark.asyncio
async def test_broker_returns_tool_unavailable_when_rule_workbench_is_not_registered() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)

    result = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, task),
        tool_name="rule.propose",
        schema_version="1",
        arguments={"condition": "all"},
        client_idempotency_key="rule-propose-not-registered",
    )

    assert result.status == ToolInvocationStatus.UNAVAILABLE.value
    assert result.error_code == "tool_unavailable"
    error = result.output.get("error")
    assert isinstance(error, Mapping)
    assert error.get("code") == "tool_unavailable"
    assert "not registered or unavailable" in str(error.get("reason"))


@pytest.mark.asyncio
@pytest.mark.parametrize("register_without_capability", [False, True])
async def test_broker_returns_bounded_tool_unavailable_for_static_tool(
    register_without_capability: bool,
) -> None:
    fixture = _fixture()
    if register_without_capability:

        class UnavailableAdapter:
            async def execute(
                self, _arguments: Mapping[str, Any], _context: ToolExecutionContext
            ) -> ToolResult:
                raise AssertionError("an unavailable capability must not dispatch")

        fixture.registry.register(
            ToolDefinition(
                name="evidence.get",
                schema_version="1",
                input_schema={
                    "type": "object",
                    "properties": {"observation_id": {"type": "string", "format": "uuid"}},
                    "required": ["observation_id"],
                    "additionalProperties": False,
                },
                effect=ToolEffect.LOCAL_READ,
                cost_model={},
                confidentiality=ToolConfidentiality.INTERNAL,
                limitations=("Offline capability refusal test.",),
                capability_key="investigation.local_read",
            ),
            UnavailableAdapter(),
        )
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)

    result = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, task),
        tool_name="evidence.get",
        schema_version="1",
        arguments={"observation_id": str(uuid4())},
        client_idempotency_key="evidence-get-unavailable",
    )

    assert result.status == ToolInvocationStatus.UNAVAILABLE.value
    assert result.error_code == "tool_unavailable"
    error = result.output.get("error")
    assert isinstance(error, Mapping)
    assert error.get("code") == "tool_unavailable"
    reason = error.get("reason")
    assert isinstance(reason, str)
    assert len(reason) <= 256
    if register_without_capability:
        assert "investigation.local_read" in reason
        assert "capability" in reason
    else:
        assert "not registered or unavailable" in reason
    data = result.output.get("data")
    assert isinstance(data, Mapping)
    assert "result" not in data


# ------------------------------------------------------------------ contract


def test_broker_catalogue_matches_the_host_shim_catalogue() -> None:
    repository_root = Path(__file__).resolve().parents[2]
    if str(repository_root) not in sys.path:
        sys.path.insert(0, str(repository_root))
    from sidecars.workspace_agent.sessions import catalog

    # The shim also exposes the two fixed instruction tools: they are signed
    # relay routes, deliberately not broker tools (INSTRUCTION-DELIVERY §3.6).
    instruction_tools = {"instruction.pending", "instruction.ack"}
    expected_rule_tools = {
        "rule.get",
        "rule.propose",
        "rule.propose_from_candidates",
        "rule.propose_bridge",
        "rule.test",
        "rule.compare",
        "rule.revise",
        "rule.operator_syntax_fix",
    }
    shim_names = {spec.broker_name for spec in catalog.CATALOGUE}
    assert shim_names == (set(AGENTIC_TOOL_NAMES) | instruction_tools) - {BRIDGE_CONSULT_ALIAS}
    assert expected_rule_tools <= set(AGENTIC_TOOL_NAMES)
    assert BRIDGE_CONSULT_ALIAS not in shim_names


def test_backend_tool_manifest_matches_broker_and_shim_catalogues() -> None:
    import json

    repository_root = Path(__file__).resolve().parents[2]
    if str(repository_root) not in sys.path:
        sys.path.insert(0, str(repository_root))
    from sidecars.workspace_agent.sessions import catalog

    from cti_app.infrastructure.agentic.host_operator import agent_session_tool_manifest

    manifest = agent_session_tool_manifest()
    names = {tool.broker_name for tool in manifest.tools}
    assert names == set(AGENTIC_TOOL_NAMES)
    static_names = {
        "evidence.get",
        "strings.list",
        "methods.list",
        "references.imports",
        "resources.list",
        "types.list",
        "field.data.read",
        "sample.get_feature_pack",
        "sample.extract_obfuscated_strings",
        "features.common",
        "features.explain",
        "samples.compare",
        "signatures.candidates",
        "article.get_claims",
        "assembly.inspect",
        "method.decompile",
        "ghidra.list_imports",
        "ghidra.list_functions",
        "ghidra.search",
        "ghidra.xrefs",
        "ghidra.decompile_function",
    }
    assert static_names <= AGENTIC_REGISTRY_TOOLS
    assert static_names <= names
    specs = {spec.broker_name: spec for spec in catalog.CATALOGUE}
    assert names <= set(specs)
    for tool in manifest.tools:
        spec = specs[tool.broker_name]
        assert tool.mcp_name == spec.mcp_name
        assert tool.schema_version == spec.schema_version
    expected_static_effect_costs = {
        **{
            name: ("local_read", "none")
            for name in (
                "evidence.get",
                "sample.get_feature_pack",
                "article.get_claims",
            )
        },
        **{
            name: ("local_read", "worker")
            for name in (
                "strings.list",
                "methods.list",
                "references.imports",
                "resources.list",
                "types.list",
                "field.data.read",
                "assembly.inspect",
                "method.decompile",
                "ghidra.list_imports",
                "ghidra.list_functions",
                "ghidra.search",
                "ghidra.xrefs",
                "ghidra.decompile_function",
            )
        },
        **{
            name: ("local_read", "compute")
            for name in (
                "features.common",
                "features.explain",
                "samples.compare",
                "signatures.candidates",
            )
        },
        "sample.extract_obfuscated_strings": ("local_compute", "worker"),
    }
    manifest_metadata = {
        tool.broker_name: (tool.effect, tool.cost)
        for tool in manifest.tools
        if tool.broker_name in expected_static_effect_costs
    }
    assert manifest_metadata == expected_static_effect_costs
    # The supervisor only accepts the digest it recomputes over this payload.
    payload = {"tools": [tool.model_dump(mode="json") for tool in manifest.tools]}
    expected = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert manifest.manifest_sha256 == expected


def test_rule_shim_required_fields_match_registered_rule_schemas() -> None:
    repository_root = Path(__file__).resolve().parents[2]
    if str(repository_root) not in sys.path:
        sys.path.insert(0, str(repository_root))
    from sidecars.workspace_agent.sessions import catalog

    from cti_app.application.investigation_rule_tools import (
        RULE_COMPARE_SCHEMA,
        RULE_GET_SCHEMA,
        RULE_OPERATOR_SYNTAX_FIX_SCHEMA,
        RULE_PROPOSE_BRIDGE_SCHEMA,
        RULE_PROPOSE_SCHEMA,
        RULE_REVISE_SCHEMA,
        RULE_TEST_SCHEMA,
    )
    from cti_app.application.investigation_signature_bridge_tools import (
        RULE_PROPOSE_FROM_CANDIDATES_SCHEMA,
    )

    registered_schemas = {
        "rule.get": RULE_GET_SCHEMA,
        "rule.propose": RULE_PROPOSE_SCHEMA,
        "rule.propose_from_candidates": RULE_PROPOSE_FROM_CANDIDATES_SCHEMA,
        "rule.propose_bridge": RULE_PROPOSE_BRIDGE_SCHEMA,
        "rule.test": RULE_TEST_SCHEMA,
        "rule.compare": RULE_COMPARE_SCHEMA,
        "rule.revise": RULE_REVISE_SCHEMA,
        "rule.operator_syntax_fix": RULE_OPERATOR_SYNTAX_FIX_SCHEMA,
    }
    catalogue = {spec.broker_name: spec for spec in catalog.CATALOGUE}
    for name, backend_schema in registered_schemas.items():
        shim_schema = catalogue[name].input_schema
        shim_properties = shim_schema.get("properties")
        assert isinstance(shim_properties, Mapping)
        backend_properties = backend_schema.get("properties")
        assert isinstance(backend_properties, Mapping)
        assert set(shim_properties) - {"investigation_id"} == set(backend_properties)
        shim_required = shim_schema.get("required")
        backend_required = backend_schema.get("required")
        assert isinstance(shim_required, list)
        assert isinstance(backend_required, list)
        assert set(shim_required) - {"investigation_id"} == set(backend_required)


def test_static_shim_required_fields_and_bounds_match_registered_schemas() -> None:
    repository_root = Path(__file__).resolve().parents[2]
    if str(repository_root) not in sys.path:
        sys.path.insert(0, str(repository_root))
    from sidecars.workspace_agent.sessions import catalog

    from cti_app.application.investigation_dotnet_tools import _tool_schemas as dotnet_schemas
    from cti_app.application.investigation_extraction_tools import _SAMPLE_SCHEMA
    from cti_app.application.investigation_local_tools import (
        GHIDRA_DECOMPILE_FUNCTION_SCHEMA,
        GHIDRA_LIST_FUNCTIONS_SCHEMA,
        GHIDRA_LIST_IMPORTS_SCHEMA,
        GHIDRA_SEARCH_SCHEMA,
        GHIDRA_XREFS_SCHEMA,
    )
    from cti_app.application.investigation_similarity_tools import (
        FEATURES_COMMON_SCHEMA,
        FEATURES_EXPLAIN_SCHEMA,
        SAMPLES_COMPARE_SCHEMA,
        SIGNATURES_CANDIDATES_SCHEMA,
    )
    from cti_app.application.investigation_tools import InMemoryToolRegistry
    from cti_app.application.research_context_builder import ResearchContextBuilder

    context_registry = InMemoryToolRegistry()
    context_builder = ResearchContextBuilder(
        article_snapshots=cast(Any, None),
        observations=cast(Any, None),
        findings=cast(Any, None),
    )
    context_builder.register_local_tools(context_registry, cast(Any, None))
    requested_context_tools = {
        "evidence.get",
        "article.get_claims",
        "sample.get_feature_pack",
    }
    context_schemas = {
        definition.name: definition.input_schema
        for definition in context_registry.list_registered()
        if definition.name in requested_context_tools
    }
    registered_schemas = {
        **context_schemas,
        **dotnet_schemas(),
        "sample.extract_obfuscated_strings": _SAMPLE_SCHEMA,
        "features.common": FEATURES_COMMON_SCHEMA,
        "features.explain": FEATURES_EXPLAIN_SCHEMA,
        "samples.compare": SAMPLES_COMPARE_SCHEMA,
        "signatures.candidates": SIGNATURES_CANDIDATES_SCHEMA,
        "ghidra.list_imports": GHIDRA_LIST_IMPORTS_SCHEMA,
        "ghidra.list_functions": GHIDRA_LIST_FUNCTIONS_SCHEMA,
        "ghidra.search": GHIDRA_SEARCH_SCHEMA,
        "ghidra.xrefs": GHIDRA_XREFS_SCHEMA,
        "ghidra.decompile_function": GHIDRA_DECOMPILE_FUNCTION_SCHEMA,
    }
    static_names = set(registered_schemas)
    assert static_names == {
        "evidence.get",
        "strings.list",
        "methods.list",
        "references.imports",
        "resources.list",
        "types.list",
        "field.data.read",
        "sample.get_feature_pack",
        "sample.extract_obfuscated_strings",
        "features.common",
        "features.explain",
        "samples.compare",
        "signatures.candidates",
        "article.get_claims",
        "assembly.inspect",
        "method.decompile",
        "ghidra.list_imports",
        "ghidra.list_functions",
        "ghidra.search",
        "ghidra.xrefs",
        "ghidra.decompile_function",
    }
    catalogue = {spec.broker_name: spec for spec in catalog.CATALOGUE}

    def assert_bounds_within_registry(
        shim_schema: Mapping[str, Any], registry_schema: Mapping[str, Any]
    ) -> None:
        if "type" in registry_schema:
            assert shim_schema.get("type") == registry_schema["type"]
        if "enum" in registry_schema:
            assert set(shim_schema.get("enum", ())) <= set(registry_schema["enum"])
        if "pattern" in registry_schema:
            assert "pattern" in shim_schema
        for keyword, tighter in (
            ("maxLength", lambda shim, registry: shim <= registry),
            ("maxItems", lambda shim, registry: shim <= registry),
            ("maximum", lambda shim, registry: shim <= registry),
            ("minLength", lambda shim, registry: shim >= registry),
            ("minItems", lambda shim, registry: shim >= registry),
            ("minimum", lambda shim, registry: shim >= registry),
        ):
            if keyword in registry_schema:
                assert keyword in shim_schema
                assert tighter(shim_schema[keyword], registry_schema[keyword]), keyword
        if "items" in registry_schema:
            assert "items" in shim_schema
            assert_bounds_within_registry(shim_schema["items"], registry_schema["items"])

    for name, backend_schema in registered_schemas.items():
        shim_schema = catalogue[name].input_schema
        shim_properties = shim_schema.get("properties")
        backend_properties = backend_schema.get("properties")
        assert isinstance(shim_properties, Mapping)
        assert isinstance(backend_properties, Mapping)
        assert set(shim_properties) - {"investigation_id"} == set(backend_properties), name
        assert set(shim_schema.get("required", ())) - {"investigation_id"} == set(
            backend_schema.get("required", ())
        ), name
        for field_name, backend_field_schema in backend_properties.items():
            assert_bounds_within_registry(shim_properties[field_name], backend_field_schema)
        if name == "field.data.read":
            shim_branches = shim_schema["oneOf"]
            backend_branches = backend_schema["oneOf"]
            assert len(shim_branches) == len(backend_branches) == 2
            for shim_branch, backend_branch in zip(shim_branches, backend_branches, strict=True):
                assert set(shim_branch["properties"]) - {"investigation_id"} == set(
                    backend_branch["properties"]
                )
                assert set(shim_branch["required"]) - {"investigation_id"} == set(
                    backend_branch["required"]
                )
            assert shim_properties["length"]["maximum"] == 4_096


# ------------------------------------------------------------- signed routes


class _OperatorClientIdentity:
    async def current(self) -> Identity:
        return Identity(
            actor_id="operator:operator-client",
            scopes=frozenset({IdentityScope.OPERATOR_CLIENT}),
        )


class _Composition:
    def __init__(self, service: Any) -> None:
        self.operator_tool_invocations = service

    def build(
        self, _uow: Any, _investigation_id: UUID, *, operator_mode: bool = False
    ) -> _Composition:
        del operator_mode
        return self


def _route_app(
    fixture: _Fixture,
    uow: _BrokerUnitOfWork,
    *,
    key: str | None = SESSION_KEY,
) -> FastAPI:
    app = FastAPI()
    app.include_router(agentic_tools_router)
    app.state.uow_factory = lambda: uow
    app.state.settings = Settings(_env_file=None, m24_agent_session_key=key)
    app.state.investigation_composition_factory = _Composition(_service(fixture))
    app.state.identity_provider = _OperatorClientIdentity()
    return app


def _signed_headers(
    secret: bytes,
    *,
    path: str,
    session_id: UUID,
    body: bytes,
    idempotency_key: str,
) -> dict[str, str]:
    timestamp = str(int(datetime.now(UTC).timestamp()))
    message = build_agent_session_message(
        method="POST",
        path_and_query=path,
        session_id=session_id,
        body=body,
        idempotency_key=idempotency_key,
        timestamp=timestamp,
    )
    digest = hmac.new(secret, message, hashlib.sha256).hexdigest()
    return {
        "Idempotency-Key": idempotency_key,
        "Content-Type": "application/json",
        "X-AutoWork-Agent-Session": str(session_id),
        "X-AutoWork-Agent-Timestamp": timestamp,
        "X-AutoWork-Agent-Signature": f"v1={digest}",
    }


@pytest.mark.asyncio
async def test_signed_tool_call_route_attributes_and_refuses_token_alone() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    # The signed route validates the lease against the real clock, so anchor it
    # at execution time rather than at this module's import time.
    task = _running_task(
        fixture.investigation_id,
        uuid4(),
        expires_at=datetime.now(UTC) + timedelta(seconds=180),
    )
    session_row, secret = _session_row(fixture.investigation_id, task)
    task = _replace_task(task, lease_session_id=session_row.id)
    await tasks.add(task)
    await sessions.add(session_row)
    uow = _BrokerUnitOfWork(fixture, tasks, sessions)
    app = _route_app(fixture, uow)

    path = (
        f"/api/investigations/{fixture.investigation_id}/agent-sessions/{session_row.id}/tool-calls"
    )
    payload = {
        "tool_name": "vt.file_report",
        "schema_version": "1",
        "arguments": _ARGUMENTS,
    }
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        refused = await client.post(
            path,
            content=body,
            headers={"Idempotency-Key": "token-alone", "Content-Type": "application/json"},
        )
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"]["code"] == "agent_session_required"

        accepted = await client.post(
            path,
            content=body,
            headers=_signed_headers(
                secret,
                path=path,
                session_id=session_row.id,
                body=body,
                idempotency_key="signed-1",
            ),
        )

    assert accepted.status_code == 200, accepted.text
    body_json = accepted.json()
    assert body_json["session_id"] == str(session_row.id)
    assert body_json["task_id"] == str(task.id)
    assert body_json["idempotent_replay"] is False
    rows = await _invocations(fixture)
    assert len(rows) == 1
    assert rows[0].task_id == task.id
    assert rows[0].agent_session_id == session_row.id


@pytest.mark.asyncio
async def test_tool_call_route_is_fail_closed_without_server_key() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    # The signed route validates the lease against the real clock, so anchor it
    # at execution time rather than at this module's import time.
    task = _running_task(
        fixture.investigation_id,
        uuid4(),
        expires_at=datetime.now(UTC) + timedelta(seconds=180),
    )
    session_row, secret = _session_row(fixture.investigation_id, task)
    task = _replace_task(task, lease_session_id=session_row.id)
    await tasks.add(task)
    await sessions.add(session_row)
    uow = _BrokerUnitOfWork(fixture, tasks, sessions)
    app = _route_app(fixture, uow, key=None)

    path = (
        f"/api/investigations/{fixture.investigation_id}/agent-sessions/{session_row.id}/tool-calls"
    )
    body = json.dumps(
        {"tool_name": "vt.file_report", "schema_version": "1", "arguments": _ARGUMENTS},
        separators=(",", ":"),
    ).encode("utf-8")
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        refused = await client.post(
            path,
            content=body,
            headers=_signed_headers(
                secret,
                path=path,
                session_id=session_row.id,
                body=body,
                idempotency_key="no-key",
            ),
        )

    assert refused.status_code == 503, refused.text
    assert refused.json()["detail"]["code"] == "agent_sessions_unavailable"
    assert fixture.tools["vt.file_report"].calls == []


@pytest.mark.asyncio
async def test_broker_refuses_an_inactive_or_unbound_session_row() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    session_id = uuid4()
    task = _running_task(fixture.investigation_id, session_id)
    await tasks.add(task)
    broker, _uow = _broker(fixture, tasks, sessions)

    # The task lease names this session, but no active session row exists.
    with pytest.raises(AgenticSessionInactiveError) as refused:
        await broker.invoke(
            session=_verified(session_id, fixture.investigation_id, task),
            tool_name="vt.file_report",
            schema_version="1",
            arguments=_ARGUMENTS,
            client_idempotency_key="no-session-row",
        )

    assert refused.value.code == "agent_session_inactive"
    assert await _invocations(fixture) == ()


# ------------------------------------------------- FIX-T catalogue completion


class _ContributionBrokerUnitOfWork:
    """The stores the broker needs for an agent contribution import."""

    def __init__(
        self,
        tasks: InMemoryInvestigationTaskRepository,
        sessions: InMemoryAgentSessionRepository,
    ) -> None:
        self.investigation_tasks = tasks
        self.agent_sessions = sessions
        self.commit_count = 0

    async def __aenter__(self) -> _ContributionBrokerUnitOfWork:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def commit(self) -> None:
        self.commit_count += 1


class _NoteUnitOfWork:
    def __init__(
        self,
        bindings: InMemoryWorkspaceBindingRepository,
        revisions: _MemoryWorkspaceRevisionRepository | None = None,
    ) -> None:
        self.workspace_bindings = bindings
        self.workspace_file_revisions = revisions or _MemoryWorkspaceRevisionRepository()
        self.workspace_file_events = InMemoryWorkspaceFileEventRepository()
        self.workspace_sync_cursors = InMemoryWorkspaceSyncCursorRepository()
        self.commit_count = 0

    async def __aenter__(self) -> _NoteUnitOfWork:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def commit(self) -> None:
        self.commit_count += 1


class _RecordingWorkspaceAgent:
    def __init__(self) -> None:
        self.puts: list[dict[str, Any]] = []
        self.revisions: list[RevisionV1] = []

    async def put_file(
        self,
        workspace_id: str,
        *,
        path: str,
        content: bytes,
        expected_sha256: str,
        origin: str,
        task_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> WriteResultV1:
        self.puts.append(
            {
                "route": "files",
                "workspace_id": workspace_id,
                "path": path,
                "content": content,
                "expected_sha256": expected_sha256,
                "origin": origin,
                "task_id": task_id,
                "idempotency_key": idempotency_key,
            }
        )
        result = self._write_result(workspace_id, path, content, origin, task_id)
        self.revisions.append(result.revision)
        return result

    async def put_generated(
        self,
        workspace_id: str,
        *,
        path: str,
        content: bytes,
        expected_sha256: str,
        generated_by: str,
        source_sha256: str,
        task_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> WriteResultV1:
        self.puts.append(
            {
                "route": "generated",
                "workspace_id": workspace_id,
                "path": path,
                "content": content,
                "expected_sha256": expected_sha256,
                "generated_by": generated_by,
                "source_sha256": source_sha256,
                "task_id": task_id,
                "idempotency_key": idempotency_key,
            }
        )
        result = self._write_result(workspace_id, path, content, "system", task_id)
        self.revisions.append(result.revision)
        return result

    def _write_result(
        self,
        workspace_id: str,
        path: str,
        content: bytes,
        origin: OriginKind,
        task_id: str | None,
    ) -> WriteResultV1:
        result = _write_result(workspace_id, path, content, origin, task_id)
        already_present = any(
            item.revision_id == result.revision.revision_id for item in self.revisions
        )
        return WriteResultV1(
            revision=result.revision,
            created=not already_present,
            already_present=already_present,
            conflict=False,
        )

    async def list_files(
        self,
        workspace_id: str,
        *,
        prefix: str | None = None,
        page_token: str | None = None,
        limit: int = 500,
    ) -> FilesPageV1:
        del page_token
        states = [
            FileStateV1(
                path=revision.path,
                revision_id=revision.revision_id,
                sha256=revision.sha256,
                size=revision.size,
                mode="0440" if revision.origin == "system" else "0600",
                mtime_ns=1,
                origin=revision.origin,
                observed_at=revision.observed_at,
                policy_class=(
                    "generated_immutable" if revision.origin == "system" else "agent_owned"
                ),
                task_id=revision.task_id,
            )
            for revision in self.revisions
            if prefix is None or revision.path.startswith(prefix)
        ][:limit]
        return FilesPageV1(generation=1, files=states, next_page_token=None)


def _write_result(
    workspace_id: str, path: str, content: bytes, origin: OriginKind, task_id: str | None
) -> WriteResultV1:
    sha256 = hashlib.sha256(content).hexdigest()
    return WriteResultV1(
        revision=RevisionV1(
            revision_id=workspace_revision_id(workspace_id=workspace_id, path=path, sha256=sha256),
            path=path,
            sha256=sha256,
            size=len(content),
            observed_at=NOW,
            origin=origin,
            task_id=task_id,
        ),
        created=True,
        already_present=False,
        conflict=False,
    )


def test_fix_t_tools_are_in_the_closed_agentic_catalogue() -> None:
    assert {
        "analysis.run_script",
        "note.capture",
        AGENTIC_CONTRIBUTION_TOOL,
    } <= AGENTIC_TOOL_NAMES


def test_shim_run_script_schema_matches_the_backend_tool_definition() -> None:
    from cti_app.application.confined_scripts import build_run_script_tool_definition

    repository_root = Path(__file__).resolve().parents[2]
    if str(repository_root) not in sys.path:
        sys.path.insert(0, str(repository_root))
    from sidecars.workspace_agent.sessions import catalog

    spec = catalog.by_mcp_name()["autowork_analysis_run_script"]
    shim_properties = set(spec.input_schema["properties"]) - {"investigation_id"}
    backend_properties = set(
        build_run_script_tool_definition(Settings(_env_file=None)).input_schema["properties"]
    )
    assert shim_properties == backend_properties
    submit_description = catalog.by_mcp_name()["autowork_task_submit_result"].description
    assert "`revision_id`, `path`, and `sha256`" in submit_description
    assert "`adopted_implicitly`" in submit_description
    assert "`adopted` field is optional" in submit_description
    assert "`revision_id` is authoritative" in submit_description


@pytest.mark.asyncio
async def test_broker_runs_confined_script_with_task_session_attribution() -> None:
    fixture = _Fixture(
        responses=[],
        external_allowed=True,
        tools=(
            (
                "analysis.run_script",
                "analysis",
                ToolEffect.LOCAL_COMPUTE,
                "analysis.exec",
                {BudgetDimension.TOOL_SECONDS: 1},
            ),
        ),
    )
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    broker, _uow = _broker(fixture, tasks, sessions)

    result = await broker.invoke(
        session=_verified(session_id, fixture.investigation_id, task),
        tool_name="analysis.run_script",
        schema_version="1",
        arguments={"query": "print('confined')"},
        client_idempotency_key="run-script-1",
    )

    assert result.status == ToolInvocationStatus.SUCCEEDED.value
    assert fixture.tools["analysis.run_script"].calls == [{"query": "print('confined')"}]
    rows = await _invocations(fixture)
    assert len(rows) == 1
    assert rows[0].task_id == task.id
    assert rows[0].agent_session_id == session_id
    assert rows[0].actor_id == OPERATOR_ID


@pytest.mark.asyncio
async def test_broker_contribution_import_attributes_task_fence_and_emits_event() -> None:
    from tests.test_work_contributions import _Harness

    harness = _Harness()
    await harness.bind()
    session_id = uuid4()
    task = _running_task(harness.investigation_id, session_id)
    await harness.tasks.add(task)
    session_row, _secret = _session_row(harness.investigation_id, task, session_id=session_id)
    sessions = harness.sessions
    await sessions.add(session_row)
    revision = await harness.add_revision(
        f"notes/agents/{task.id}/analyse.md",
        b"# Note agent\n\nHypothese non verifiee.\n",
        origin="agent",
        task_id=task.id,
    )
    uow = _ContributionBrokerUnitOfWork(harness.tasks, sessions)
    broker = AgenticToolBroker(
        investigation_id=harness.investigation_id,
        prose_authority=ProseAuthority.BRIDGE_ONLY,
        uow=cast(Any, uow),
        invocations=None,
        handoffs=None,
        contributions=harness.service,
        notes=None,
        clock=_test_clock,
        commit=uow.commit,
    )
    session = _verified(session_id, harness.investigation_id, task)
    arguments = {
        "workspace_id": harness.workspace_id,
        "workspace_revision_id": revision.revision_id,
        "category": "work_contribution",
    }

    result = await broker.invoke(
        session=session,
        tool_name=AGENTIC_CONTRIBUTION_TOOL,
        schema_version="1",
        arguments=arguments,
        client_idempotency_key="contribution-1",
    )

    assert result.status == "imported"
    assert result.output["origin"] == WorkContributionOrigin.AGENT.value
    assert result.output["task_id"] == str(task.id)
    assert result.output["lease_fence"] == task.lease_fence
    assert result.output["citable_as_evidence"] is False
    rows = await harness.contributions.list_for_investigation(harness.investigation_id)
    assert len(rows) == 1
    events = await harness.tasks.list_events(task.id)
    assert [event.event_type for event in events] == [TaskEventType.CONTRIBUTION_IMPORTED]
    assert events[0].lease_fence == task.lease_fence
    assert events[0].actor.kind is TaskActorKind.OPERATOR
    assert events[0].payload["contribution_id"] == str(result.output["id"])
    assert events[0].payload["lease_fence"] == task.lease_fence

    replay = await broker.invoke(
        session=session,
        tool_name=AGENTIC_CONTRIBUTION_TOOL,
        schema_version="1",
        arguments=arguments,
        client_idempotency_key="contribution-1",
    )

    assert replay.output["id"] == result.output["id"]
    assert replay.idempotent_replay is True
    assert len(await harness.tasks.list_events(task.id)) == 1

    original_authority_check = broker._current_lease_task

    async def cancel_after_cheap_authority_check(session, *, now):
        observed_task = await original_authority_check(session, now=now)
        harness.tasks._tasks[task.id] = observed_task.with_released_lease(
            now=now
        ).with_status(TaskStatus.CANCELLED, now=now)
        return observed_task

    broker._current_lease_task = cancel_after_cheap_authority_check
    with pytest.raises(AgenticLeaseRefusedError):
        await broker.invoke(
            session=session,
            tool_name=AGENTIC_CONTRIBUTION_TOOL,
            schema_version="1",
            arguments=arguments,
            client_idempotency_key="contribution-1",
        )


@pytest.mark.asyncio
async def test_broker_note_capture_publishes_agent_note_under_task_subtree() -> None:
    fixture = _fixture()
    await fixture.start(execution_mode=InvestigationExecutionMode.OPERATOR_LED)
    tasks = _task_repository()
    sessions = InMemoryAgentSessionRepository()
    task, session_id, _secret = await _seed_agent_session(fixture, tasks, sessions)
    bindings = InMemoryWorkspaceBindingRepository()
    workspace_id = "ws-" + uuid4().hex
    await bindings.add_if_absent(
        WorkspaceBindingV1(
            workspace_id=workspace_id,
            investigation_id=fixture.investigation_id,
            subject_id=uuid4(),
            delivery_code="IR202611",
            article_slug="bluemoon-cn",
            synthesis_sha256="d" * 64,
            created_at=NOW,
        )
    )
    agent = _RecordingWorkspaceAgent()
    uow = _BrokerUnitOfWork(fixture, tasks, sessions)
    uow.workspace_bindings = bindings
    notes = AgenticNoteCaptureService(
        uow_factory=lambda: _NoteUnitOfWork(bindings, uow.workspace_file_revisions),
        workspace_agent=agent,
    )
    broker = AgenticToolBroker(
        investigation_id=fixture.investigation_id,
        prose_authority=ProseAuthority.BRIDGE_ONLY,
        uow=uow,
        invocations=_service(fixture),
        handoffs=None,
        contributions=None,
        notes=notes,
        clock=_test_clock,
        commit=uow.commit,
    )
    session = _verified(session_id, fixture.investigation_id, task)

    note = await broker.invoke(
        session=session,
        tool_name="note.capture",
        schema_version="1",
        arguments={"relpath": "analyse/first.md", "text": "# Note agent\n"},
        client_idempotency_key="note-1",
    )
    result_file = await broker.invoke(
        session=session,
        tool_name="note.capture",
        schema_version="1",
        arguments={
            "target": "result",
            "relpath": "summary.md",
            "text": "# Resultat\n",
        },
        client_idempotency_key="note-2",
    )

    assert note.status == "captured"
    assert note.output["path"] == f"notes/agents/{task.id}/analyse/first.md"
    assert note.output["evidence"] is False
    assert result_file.output["path"] == "results/summary.md"
    files_call, generated_call = agent.puts
    assert files_call["origin"] == "agent"
    assert files_call["task_id"] == str(task.id)
    assert files_call["workspace_id"] == workspace_id
    assert files_call["path"] == f"notes/agents/{task.id}/analyse/first.md"
    assert generated_call["generated_by"] == f"session:{session_id}"
    assert generated_call["source_sha256"] == hashlib.sha256(b"# Resultat\n").hexdigest()
    synced_revision = await uow.workspace_file_revisions.get(
        workspace_id, str(note.output["revision_id"])
    )
    assert synced_revision is not None
    assert synced_revision.path == note.output["path"]
    assert synced_revision.sha256 == note.output["sha256"]

    with pytest.raises(AgenticNoteCaptureRefusedError) as refused:
        await broker.invoke(
            session=session,
            tool_name="note.capture",
            schema_version="1",
            arguments={"relpath": "../escape.md", "text": "x"},
            client_idempotency_key="note-3",
        )
    assert refused.value.code == "note_path_invalid"
    assert len(agent.puts) == 2

    # M25-F6 live defect: an operator that repeats the documented
    # ``notes/agents/<task_id>/`` prefix must not create a duplicated nested
    # path (``notes/agents/<id>/notes/agents/<id>/intake.md``).
    duplicate = await broker.invoke(
        session=session,
        tool_name="note.capture",
        schema_version="1",
        arguments={
            "relpath": f"notes/agents/{task.id}/intake.md",
            "text": "# Intake\n",
        },
        client_idempotency_key="note-4",
    )
    assert duplicate.output["path"] == f"notes/agents/{task.id}/intake.md"
    assert agent.puts[2]["path"] == f"notes/agents/{task.id}/intake.md"
    capture_records = tuple(
        invocation
        for invocation in await uow.tool_invocations.list_for_investigation(
            fixture.investigation_id
        )
        if invocation.tool_name == "note.capture"
    )
    assert len(capture_records) == 3
    assert all(
        invocation.task_id == task.id and invocation.agent_session_id == session_id
        for invocation in capture_records
    )
    assert any(
        invocation.normalized_parameters["revision_id"] == note.output["revision_id"]
        and invocation.normalized_parameters["path"] == note.output["path"]
        and invocation.normalized_parameters["sha256"] == note.output["sha256"]
        for invocation in capture_records
    )

    repeated_note = await broker.invoke(
        session=session,
        tool_name="note.capture",
        schema_version="1",
        arguments={"relpath": "analyse/first.md", "text": "# Note agent\n"},
        client_idempotency_key="note-1-same-session-recapture",
    )
    assert repeated_note.output["revision_id"] == note.output["revision_id"]
    assert repeated_note.output["produced_by_this_session"] is True
    assert repeated_note.output["requires_adoption"] is False


@pytest.mark.asyncio
async def test_note_capture_service_refuses_a_foreign_bound_workspace() -> None:
    bindings = InMemoryWorkspaceBindingRepository()
    agent = _RecordingWorkspaceAgent()
    service = AgenticNoteCaptureService(
        uow_factory=lambda: _NoteUnitOfWork(bindings),
        workspace_agent=agent,
    )

    with pytest.raises(NoteCaptureError) as refused:
        await service.capture(
            uuid4(),
            task_id=uuid4(),
            session_id=uuid4(),
            target="note",
            relpath="x.md",
            text="x",
            expected_sha256="new",
            idempotency_key="note:test",
        )

    assert refused.value.code == "workspace_not_bound"
    assert refused.value.status_code == 409
    assert agent.puts == []
