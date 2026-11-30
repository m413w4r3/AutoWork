"""Oracles for M24-X1 transfers and note-referenced instructions.

Service-level scenarios A05/D04/D05/D08/D09 run over the canonical in-memory
ports: the real ``SessionService``, task engine, handoff service and transfer
service, with a deterministic fake operator and a fake host workspace page
feed.  The separate host-contract test at the end drives the REAL sidecar
supervisor (fake CLI profile) through the real backend adapters; no live CLI,
provider or network is involved.
"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from cti_app.application.agent_session_verification import HmacSessionSecretDeriver
from cti_app.application.agentic_sessions import (
    EnqueuedInstructionV1,
    SessionInstructionNotDeliveredError,
    SessionSecret,
    SessionService,
)
from cti_app.application.investigation_handoffs import (
    HandoffCreateRequest,
    HandoffRecord,
    InvestigationHandoffService,
)
from cti_app.application.investigation_persistence import (
    AgentSessionRepository,
    EvidenceObservationRepository,
    FindingRepository,
    InMemoryAgentSessionRepository,
    InMemoryEvidenceObservationRepository,
    InMemoryFindingRepository,
    InMemoryInvestigationEnvelopeRepository,
    InMemoryInvestigationHandoffRepository,
    InMemoryInvestigationPlanRepository,
    InMemoryInvestigationTaskRepository,
    InMemoryToolInvocationRepository,
    InMemoryWorkspaceBindingRepository,
    InMemoryWorkspaceFileEventRepository,
    InMemoryWorkspaceFileRevisionRepository,
    InMemoryWorkspaceNoteAnnotationRepository,
    InMemoryWorkspaceSyncCursorRepository,
    InvestigationEnvelopeRepository,
    InvestigationHandoffRepository,
    InvestigationPlanRepository,
    InvestigationTaskRepository,
    ToolInvocationRepository,
    VersionConflictError,
    WorkspaceBindingRepository,
    WorkspaceFileEventRepository,
    WorkspaceFileRevisionRepository,
    WorkspaceSyncCursorRepository,
)
from cti_app.application.investigation_persistence import (
    HandoffRecord as PersistedHandoffRecord,
)
from cti_app.application.investigation_task_events import TaskEventType
from cti_app.application.investigation_tasks import (
    InvestigationTaskService,
    StaleTaskVersionError,
    TaskSessionRelease,
)
from cti_app.application.investigation_transfers import (
    InvestigationTransferService,
    NoteReferenceError,
    TransferConflictError,
    TransferHandoffFailureError,
    TransferHandoffTooLargeError,
    TransferIdempotencyConflictError,
    TransferInstructionInFlightError,
    TransferStaleVersionError,
    TransferTaskRequest,
    WorkspaceNoteCatalog,
)
from cti_app.application.persistence import (
    AnalystDecisionRepository,
    AnalystInvestigationRepository,
)
from cti_app.application.workspace_agent import (
    EventsPageV1,
    EventV1,
    FileStateV1,
    ScanResultV1,
    SnapshotPageV1,
    WorkspaceAgentPort,
    WorkspaceBindingV1,
    WorkspaceFileRevisionV1,
    workspace_revision_id,
)
from cti_app.domain.agentic_operator import (
    AgentSessionInstructionV1,
    AgentSessionState,
    AgentSessionV1,
    CollectResultsRequest,
    HandoffRequestReceiptV1,
    InstructionDeliveryMode,
    InstructionDeliveryOutcome,
    InstructionReceiptV1,
    InstructionState,
    InterruptSessionRequest,
    InterruptSessionResultV1,
    OperatorAdapterKind,
    OperatorCapabilitiesV1,
    OperatorConfinementV1,
    OperatorProbeCommand,
    OperatorResultsV1,
    PreparedOperatorSessionV1,
    PrepareSessionRequest,
    ProbeCapabilitiesRequest,
    ReconcileSessionRequest,
    RequestHandoffRequest,
    ResumeSessionRequest,
    ResumeSessionResultV1,
    SendInstructionRequest,
    SessionProcessStatusV1,
    SessionReconcileOutcome,
    SessionReconciliationV1,
    SessionStatusRequest,
    StartSessionRequest,
    instruction_text_sha256,
)
from cti_app.domain.editorial import (
    AnalystDecision,
    AnalystDecisionTargetType,
    AnalystDecisionType,
)
from cti_app.domain.investigation import (
    EvidenceKind,
    EvidenceObservation,
    FindingAssessment,
    FindingKind,
    InvestigationFinding,
    TLPLevel,
    ToolInvocation,
    ToolInvocationActorKind,
    ToolInvocationStatus,
)
from cti_app.domain.investigation_handoff import (
    HANDOFF_MAX_TEXT_LENGTH,
    HandoffActor,
    HandoffActorKind,
    HandoffRef,
    HandoffRefKind,
    HandoffTaskSnapshot,
    HandoffWork,
    HandoffWorkItem,
    InvestigationHandoffV1,
)
from cti_app.domain.investigation_task import (
    InvestigationTaskV1,
    ResultVerificationStatus,
    TaskActor,
    TaskActorKind,
    TaskPriority,
    TaskStatus,
)

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(minutes=10)
SESSION_KEY = "0123456789abcdef0123456789abcdef"
EXECUTABLE = "/usr/local/bin/agent"
INVESTIGATION_ID = uuid4()
WORKSPACE_ID = "ws-" + "a" * 32
NOTE_PATH = "notes/humaines/analyse.md"
HUMAN = TaskActor(kind=TaskActorKind.HUMAN, actor_id="analyst:test")
CODEX_ID = "operator:codex_cli"
CLAUDE_ID = "operator:claude_code"


class _ArticleSnapshots:
    async def resolve(self, synthesis_artifact_id: UUID) -> Any:
        return SimpleNamespace(tlp="clear", external_llm_allowed=True)


class _OsintPolicyService:
    async def effective_for_investigation(self, investigation_id: UUID) -> Any:
        return None


class _CompositionFactory:
    """The minimal canonical composition the disclosure gate reads."""

    @property
    def article_snapshots(self) -> _ArticleSnapshots:
        return _ArticleSnapshots()

    @property
    def osint_open_policy_service(self) -> _OsintPolicyService:
        return _OsintPolicyService()


async def _allow_disclosure(investigation_id: UUID) -> None:
    """The transfer tests exercise the flow; the gate has its own oracles."""
    return None


class _InvestigationRepository:
    def __init__(self, investigation_id: UUID) -> None:
        self._investigation = SimpleNamespace(
            id=investigation_id,
            subject_id=uuid4(),
            synthesis_artifact_id=uuid4(),
        )

    async def get(self, investigation_id: UUID) -> Any:
        return self._investigation if investigation_id == self._investigation.id else None


class _DecisionRepository:
    def __init__(self) -> None:
        self.items: list[AnalystDecision] = []

    async def append(self, decision: AnalystDecision) -> None:
        self.items.append(decision)

    async def list_for_investigation(self, investigation_id: UUID) -> tuple[Any, ...]:
        return tuple(item for item in self.items if item.investigation_id == investigation_id)


class _FakeWorkspaceAgent:
    """A deterministic page feed over the revisions a transfer must ingest."""

    def __init__(self, workspace_id: str) -> None:
        self.workspace_id = workspace_id
        self.files: list[FileStateV1] = []
        self.scans = 0
        self.calls: list[str] = []

    def add_revision(
        self,
        *,
        path: str,
        sha256: str,
        observed_at: datetime = NOW,
        origin: str = "ui",
        task_id: UUID | None = None,
    ) -> FileStateV1:
        revision_id = workspace_revision_id(
            workspace_id=self.workspace_id, path=path, sha256=sha256
        )
        state = FileStateV1(
            path=path,
            revision_id=revision_id,
            sha256=sha256,
            size=128,
            mode="0644",
            mtime_ns=0,
            origin=cast(Any, origin),
            observed_at=observed_at,
            policy_class="human_editable",
            task_id=str(task_id) if task_id is not None else None,
        )
        self.files.append(state)
        return state

    async def scan_workspace(
        self,
        workspace_id: str,
        *,
        full: bool = False,
        idempotency_key: str | None = None,
    ) -> ScanResultV1:
        assert workspace_id == self.workspace_id
        self.scans += 1
        self.calls.append("scan")
        return ScanResultV1(
            generation=1,
            latest_cursor=len(self.files),
            emitted=len(self.files),
            policy_violations=0,
        )

    async def events(
        self, workspace_id: str, *, after: int | None = None, limit: int = 500
    ) -> EventsPageV1:
        assert workspace_id == self.workspace_id
        self.calls.append("events")
        if after is not None:
            return EventsPageV1(
                generation=1, events=[], next_cursor=after, oldest_retained=0, resync_required=False
            )
        events: list[EventV1] = []
        for seq, state in enumerate(self.files, start=1):
            events.append(
                EventV1(
                    event_id=f"evt-{seq}",
                    seq=seq,
                    generation=1,
                    kind="file_created",
                    path=state.path,
                    revision_id=state.revision_id,
                    sha256=state.sha256,
                    size=state.size,
                    origin=state.origin,
                    observed_at=state.observed_at,
                )
            )
        return EventsPageV1(
            generation=1,
            events=events,
            next_cursor=len(events),
            oldest_retained=0,
            resync_required=False,
        )

    async def snapshot(
        self, workspace_id: str, *, page_token: str | None = None, limit: int = 500
    ) -> SnapshotPageV1:
        assert workspace_id == self.workspace_id
        self.calls.append("snapshot")
        return SnapshotPageV1(generation=1, files=self.files, next_page_token=None)


def _capabilities(
    *, adapter_kind: OperatorAdapterKind = OperatorAdapterKind.CODEX_CLI
) -> OperatorCapabilitiesV1:
    return OperatorCapabilitiesV1(
        adapter_kind=adapter_kind,
        executable=EXECUTABLE,
        version="agent 1.2.3",
        modes=("exec", "resume"),
        supports_resume=True,
        supports_structured_output=True,
        supports_non_interactive=True,
        supports_stop=False,
        permission_modes=("workspace-write",),
        confinement=OperatorConfinementV1(
            profile="bwrap-reasoning-session",
            bwrap_ok=True,
            netns=True,
            network_mode="isolated_egress",
            loopback_isolated=True,
        ),
        probed_at=NOW,
        probes=(
            OperatorProbeCommand(
                argv=(EXECUTABLE, "--help"),
                exit_code=0,
                stdout_sha256="a" * 64,
                advertised_modes=("exec", "resume", "workspace-write"),
                resolved_version="agent 1.2.3",
            ),
        ),
    )


class _FakeOperator:
    """Deterministic ``AgenticOperatorPort`` for both adapter kinds."""

    def __init__(self) -> None:
        self.prepared: list[PrepareSessionRequest] = []
        self.started: list[StartSessionRequest] = []
        self.interrupted: list[InterruptSessionRequest] = []
        self.reconciled: list[ReconcileSessionRequest] = []
        self.resumed: list[ResumeSessionRequest] = []
        self.instructions: list[SendInstructionRequest] = []
        self.manifests: list[tuple[UUID, str, str]] = []
        self.reconcile_outcome = SessionReconcileOutcome.SESSION_ALIVE
        self.interrupt_stopped = True
        self.started_refs: dict[UUID, str] = {}

    def capabilities(self, kind: OperatorAdapterKind) -> OperatorCapabilitiesV1:
        return _capabilities(adapter_kind=kind)

    async def probe_capabilities(self, request: ProbeCapabilitiesRequest) -> OperatorCapabilitiesV1:
        return self.capabilities(request.adapter_kind)

    async def prepare_session(self, request: PrepareSessionRequest) -> PreparedOperatorSessionV1:
        self.prepared.append(request)
        capabilities = self.capabilities(request.adapter_kind)
        ref = str(request.session_id)
        self.started_refs[request.session_id] = ref
        return PreparedOperatorSessionV1(
            session_id=request.session_id,
            investigation_id=request.investigation_id,
            task_id=request.task_id,
            adapter_kind=request.adapter_kind,
            host_session_ref=ref,
            capabilities=capabilities,
            prepared_at=NOW,
        )

    async def start_session(self, request: StartSessionRequest) -> SessionProcessStatusV1:
        self.started.append(request)
        return SessionProcessStatusV1(
            session_id=request.session_id,
            host_session_ref=request.host_session_ref,
            alive=True,
            last_activity_at=NOW,
            observed_at=NOW,
        )

    async def set_tool_manifest(
        self, session_id: UUID, *, host_session_ref: str, capability_sha256: str
    ) -> None:
        self.manifests.append((session_id, host_session_ref, capability_sha256))

    async def get_session_status(self, request: SessionStatusRequest) -> SessionProcessStatusV1:
        return SessionProcessStatusV1(
            session_id=request.session_id,
            host_session_ref=request.host_session_ref,
            alive=True,
            observed_at=NOW,
        )

    async def send_instruction(self, request: SendInstructionRequest) -> InstructionReceiptV1:
        self.instructions.append(request)
        return InstructionReceiptV1(
            session_id=request.session_id,
            instruction_id=request.instruction_id,
            outcome=InstructionDeliveryOutcome.ACCEPTED,
            observed_at=NOW,
        )

    async def request_handoff(self, request: RequestHandoffRequest) -> HandoffRequestReceiptV1:
        raise AssertionError("a transfer never asks the host for a handoff")

    async def interrupt_session(self, request: InterruptSessionRequest) -> InterruptSessionResultV1:
        self.interrupted.append(request)
        return InterruptSessionResultV1(
            session_id=request.session_id,
            stopped=self.interrupt_stopped,
            observed_at=NOW,
        )

    async def resume_session(self, request: ResumeSessionRequest) -> ResumeSessionResultV1:
        self.resumed.append(request)
        return ResumeSessionResultV1(
            session_id=request.session_id,
            resumed=True,
            host_session_ref=request.host_session_ref,
            observed_at=NOW,
        )

    async def collect_results(self, request: CollectResultsRequest) -> OperatorResultsV1:
        return OperatorResultsV1(session_id=request.session_id, observed_at=NOW)

    async def reconcile_session(self, request: ReconcileSessionRequest) -> SessionReconciliationV1:
        self.reconciled.append(request)
        values: dict[str, Any] = {
            "session_id": request.session_id,
            "outcome": self.reconcile_outcome,
            "observed_at": NOW,
            "detail": "fake reconcile",
        }
        if self.reconcile_outcome is SessionReconcileOutcome.LOST_WITH_HANDOFF:
            values["checkpoint_ref"] = "checkpoint-1"
            values["checkpoint_sha256"] = "c" * 64
        return SessionReconciliationV1(**values)


class _FailingHandoffService:
    """A handoff service whose append always refuses (F22 compensation oracles)."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    async def create(self, *args: Any, **kwargs: Any) -> HandoffRecord:
        self.calls += 1
        raise self.error


class _FakeSecretDelivery:
    def __init__(self) -> None:
        self.deliveries: list[UUID] = []

    async def deliver_session_secret(
        self,
        *,
        session_id: UUID,
        investigation_id: UUID,
        task_id: UUID,
        adapter_kind: OperatorAdapterKind,
        host_session_ref: str,
        secret: SessionSecret,
        idempotency_key: str,
    ) -> None:
        self.deliveries.append(session_id)


class _FakeUnitOfWork:
    def __init__(self, harness: _Harness) -> None:
        self.analyst_investigations: AnalystInvestigationRepository = harness.investigations
        self.analyst_decisions: AnalystDecisionRepository = harness.decisions
        self.investigation_tasks: InvestigationTaskRepository = harness.tasks
        self.investigation_handoffs: InvestigationHandoffRepository = harness.handoffs
        self.investigation_plans: InvestigationPlanRepository = harness.plans
        self.agent_sessions: AgentSessionRepository = harness.sessions
        self.workspace_bindings: WorkspaceBindingRepository = harness.bindings
        self.workspace_file_revisions: WorkspaceFileRevisionRepository = harness.revisions
        self.workspace_note_annotations = harness.annotations
        self.workspace_file_events: WorkspaceFileEventRepository = harness.events
        self.workspace_sync_cursors: WorkspaceSyncCursorRepository = harness.cursors
        self.evidence_observations: EvidenceObservationRepository = harness.observations
        self.investigation_findings: FindingRepository = harness.findings
        self.tool_invocations: ToolInvocationRepository = harness.invocations
        self.investigation_envelopes: InvestigationEnvelopeRepository = harness.envelopes

    async def __aenter__(self) -> _FakeUnitOfWork:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def commit(self) -> None:
        return None


class _Harness:
    def __init__(self) -> None:
        self.investigations = _InvestigationRepository(INVESTIGATION_ID)
        self.decisions = _DecisionRepository()
        self.tasks = InMemoryInvestigationTaskRepository(clock=lambda: NOW)
        self.handoffs = InMemoryInvestigationHandoffRepository()
        self.plans = InMemoryInvestigationPlanRepository()
        self.sessions = InMemoryAgentSessionRepository()
        self.bindings = InMemoryWorkspaceBindingRepository()
        self.revisions = InMemoryWorkspaceFileRevisionRepository()
        self.annotations = InMemoryWorkspaceNoteAnnotationRepository()
        self.events = InMemoryWorkspaceFileEventRepository()
        self.cursors = InMemoryWorkspaceSyncCursorRepository()
        self.observations = InMemoryEvidenceObservationRepository()
        self.findings = InMemoryFindingRepository()
        self.invocations = InMemoryToolInvocationRepository()
        self.envelopes = InMemoryInvestigationEnvelopeRepository()
        self.uow = _FakeUnitOfWork(self)
        self.workspace = _FakeWorkspaceAgent(WORKSPACE_ID)
        self.operator = _FakeOperator()
        self.delivery = _FakeSecretDelivery()
        self.deriver = HmacSessionSecretDeriver(SESSION_KEY)
        self.sessions_service = SessionService(
            uow_factory=lambda: self.uow,
            deriver=self.deriver,
            operator=self.operator,
            secret_delivery=self.delivery,
            disclosure=_allow_disclosure,
            clock=lambda: NOW,
        )
        self.handoffs_service = InvestigationHandoffService(
            uow_factory=lambda: self.uow, clock=lambda: NOW
        )
        self.host_releases: list[list[TaskSessionRelease]] = []
        self.transfers = InvestigationTransferService(
            uow_factory=lambda: self.uow,
            workspace_agent=cast(WorkspaceAgentPort, self.workspace),
            operator=self.operator,
            secret_delivery=self.delivery,
            deriver=self.deriver,
            disclosure=_allow_disclosure,
            release_host=self._release_host,
            clock=lambda: NOW,
        )
        self.notes = WorkspaceNoteCatalog(uow_factory=lambda: self.uow)
        self.instruction_service = SessionService(
            uow_factory=lambda: self.uow,
            deriver=self.deriver,
            operator=self.operator,
            secret_delivery=self.delivery,
            note_resolver=self.notes,
            disclosure=_allow_disclosure,
            clock=lambda: NOW,
        )

    async def _release_host(self, releases: Sequence[TaskSessionRelease]) -> None:
        self.host_releases.append(list(releases))

    async def bind_workspace(self, *, workspace_id: str = WORKSPACE_ID) -> None:
        await self.bindings.add_if_absent(
            WorkspaceBindingV1(
                workspace_id=workspace_id,
                investigation_id=INVESTIGATION_ID,
                subject_id=uuid4(),
                delivery_code="IR202611",
                article_slug="loader-article",
                synthesis_sha256="e" * 64,
                created_at=NOW,
            )
        )

    async def approve_envelope(self) -> None:
        from cti_app.domain.investigation import (
            BudgetDimension,
            DisclosureBounds,
            InvestigationBudget,
            InvestigationEnvelope,
        )

        await self.envelopes.save_if_version(
            InvestigationEnvelope(
                investigation_id=INVESTIGATION_ID,
                allowed_providers=("vt",),
                budget=InvestigationBudget(
                    limits={
                        BudgetDimension.TOOL_SECONDS: 1200,
                        BudgetDimension.CONTEXT_BYTES: 4 * 1024 * 1024,
                    }
                ),
                acquire_hits_allowed=False,
                disclosure=DisclosureBounds(tlp=TLPLevel.GREEN, external_llm_allowed=True),
                approval_decision_id=uuid4(),
                approval_actor_id="analyst:test",
            ),
            expected_version=None,
        )

    async def seed_task(
        self,
        *,
        status: TaskStatus = TaskStatus.READY,
        status_version: int = 1,
        assigned_actor_kind: TaskActorKind | None = None,
        assigned_actor_id: str | None = None,
        task_id: UUID | None = None,
        task_key: str = "lead-loader",
        lease_fence: int = 0,
        lease_session_id: UUID | None = None,
        lease_id: UUID | None = None,
        paths: tuple[str, ...] = ("notes/humaines", "results"),
        evidence_refs: tuple[str, ...] = (),
    ) -> InvestigationTaskV1:
        task = InvestigationTaskV1(
            id=task_id or uuid4(),
            investigation_id=INVESTIGATION_ID,
            task_key=task_key,
            title="Inspect the loader",
            question="Which network gate does the loader use?",
            objective="Identify the first-stage C2 gate.",
            priority=TaskPriority.HIGH,
            status=status,
            status_version=status_version,
            result_verification_status=ResultVerificationStatus.UNVERIFIED,
            created_by=HUMAN,
            created_at=NOW,
            updated_at=NOW,
            assigned_actor_kind=assigned_actor_kind,
            assigned_actor_id=assigned_actor_id,
            allowed_workspace_paths=paths,
            evidence_refs=evidence_refs,
            required_capabilities=("autowork-yara-bridge-workflow",),
            lease_id=lease_id,
            lease_session_id=lease_session_id,
            lease_fence=lease_fence,
            lease_expires_at=LATER if lease_id is not None else None,
            heartbeat_at=NOW if lease_id is not None else None,
        )
        return await self.tasks.add(task)

    async def add_revision(
        self,
        *,
        path: str = NOTE_PATH,
        sha256: str,
        observed_at: datetime = NOW,
        origin: str = "ui",
    ) -> WorkspaceFileRevisionV1:
        revision = WorkspaceFileRevisionV1(
            workspace_id=WORKSPACE_ID,
            revision_id=workspace_revision_id(workspace_id=WORKSPACE_ID, path=path, sha256=sha256),
            path=path,
            sha256=sha256,
            size=128,
            mode="0644",
            mtime_ns=0,
            observed_at=observed_at,
            origin=cast(Any, origin),
        )
        stored, _created = await self.revisions.append_if_absent(revision)
        return stored

    async def add_observation(self, *, sha256: str = "b" * 64) -> EvidenceObservation:
        observation = EvidenceObservation(
            investigation_id=INVESTIGATION_ID,
            kind=EvidenceKind.OTHER,
            blob_id=uuid4(),
            sha256=sha256,
            source="workspace_import",
            source_version="work-contribution.v1",
            observed_at=NOW,
            object_type="sample",
            object_id="loader",
        )
        return await self.observations.append_if_absent(observation)

    async def add_finding(self, observation: EvidenceObservation) -> InvestigationFinding:
        finding = InvestigationFinding(
            investigation_id=INVESTIGATION_ID,
            kind=FindingKind.NETWORK_BEHAVIOUR,
            assessment=FindingAssessment.SUPPORTED,
            statement="The loader resolves its gate on demand.",
            observation_refs=(observation.id,),
            created_at=NOW,
        )
        return await self.findings.append_version(finding, expected_previous_id=None)

    async def add_decision(self, task_id: UUID) -> AnalystDecision:
        decision = AnalystDecision(
            investigation_id=INVESTIGATION_ID,
            decision_type=AnalystDecisionType.TASK_RESULT_ACCEPT,
            target_type=AnalystDecisionTargetType.TASK,
            target_id=task_id,
            actor_id="analyst:test",
            reason="Accept the interim result for the transfer",
            correlation_id=f"transfer-{uuid4()}",
            occurred_at=NOW,
        )
        await self.decisions.append(decision)
        return decision

    async def add_consultation(self, task_id: UUID | None = None) -> ToolInvocation:
        advice = EvidenceObservation(
            investigation_id=INVESTIGATION_ID,
            kind=EvidenceKind.OTHER,
            blob_id=uuid4(),
            sha256=hashlib.sha256(f"advice-{uuid4()}".encode()).hexdigest(),
            source="advisor.consult.response",
            source_version="advisor-consult.v1",
            observed_at=NOW,
            object_type="advisor_response_received",
            object_id="advice",
        )
        stored_advice = await self.observations.append_if_absent(advice)
        invocation = ToolInvocation(
            investigation_id=INVESTIGATION_ID,
            operation_key=f"transfer-consult-{uuid4()}",
            tool_name="advisor.consult",
            schema_version="advisor-consult.v1",
            normalized_parameters={"consultation_type": "interpretation", "question": "gate?"},
            purpose="Ask Bridge how to read the loader gate",
            status=ToolInvocationStatus.SUCCEEDED,
            response_refs=(stored_advice.id,),
            context_task_id=task_id,
            actor_kind=(ToolInvocationActorKind.HUMAN if task_id is not None else None),
            actor_id="analyst:test" if task_id is not None else None,
            created_at=NOW,
            updated_at=NOW,
        )
        return await self.invocations.add_if_absent(invocation)

    async def seed_previous_handoff(
        self, task: InvestigationTaskV1, observation: EvidenceObservation
    ) -> HandoffRecord:
        handoff = InvestigationHandoffV1(
            handoff_id=str(uuid4()),
            investigation_id=str(INVESTIGATION_ID),
            task_id=str(task.id),
            version=1,
            created_at=NOW,
            from_actor=HandoffActor(kind=HandoffActorKind.HUMAN, actor_id="analyst:test"),
            to_actor=HandoffActor(kind=HandoffActorKind.OPERATOR, actor_id=CODEX_ID),
            task=HandoffTaskSnapshot(
                status=task.status,
                status_version=task.status_version,
                question=task.question,
                objective=task.objective,
                assigned_actor_kind=(
                    HandoffActorKind.OPERATOR
                    if task.assigned_actor_kind is TaskActorKind.OPERATOR
                    else None
                ),
                assigned_actor_id=task.assigned_actor_id,
            ),
            work=HandoffWork(
                hypotheses=(
                    HandoffWorkItem(
                        text="The gate is resolved on demand.",
                        refs=(HandoffRef(kind=HandoffRefKind.OBSERVATION, id=str(observation.id)),),
                    ),
                ),
                established_results=(HandoffWorkItem(text="Static string extraction completed."),),
            ),
            next_action="Continue from the previous analysis.",
        )
        record = PersistedHandoffRecord(
            handoff=handoff,
            idempotency_key="seed-handoff",
            request_sha256="d" * 64,
            created_by=HandoffActor(kind=HandoffActorKind.HUMAN, actor_id="analyst:test"),
        )
        stored, _created = await self.handoffs.append_if_absent(record)
        return stored

    async def open_session(
        self,
        task: InvestigationTaskV1,
        *,
        handoff: InvestigationHandoffV1 | None = None,
        adapter_kind: OperatorAdapterKind = OperatorAdapterKind.CODEX_CLI,
        idempotency_key: str = "open-session",
    ) -> AgentSessionV1:
        bound = handoff
        if bound is None:
            bound = (
                await self.handoffs_service.create(
                    INVESTIGATION_ID,
                    actor=HandoffActor(kind=HandoffActorKind.HUMAN, actor_id="analyst:test"),
                    idempotency_key=f"handoff-{idempotency_key}",
                    request=HandoffCreateRequest(
                        task_id=task.id,
                        to_actor=HandoffActor(
                            kind=HandoffActorKind.OPERATOR,
                            actor_id=(
                                CODEX_ID
                                if adapter_kind is OperatorAdapterKind.CODEX_CLI
                                else CLAUDE_ID
                            ),
                        ),
                        next_action="Continue the analysis.",
                    ),
                )
            ).handoff
        prepared = await self.sessions_service.open_session(
            INVESTIGATION_ID,
            task_id=task.id,
            adapter_kind=adapter_kind,
            handoff_id=UUID(bound.handoff_id),
            executable=EXECUTABLE,
            actor=HUMAN,
            idempotency_key=idempotency_key,
        )
        return prepared.session

    async def add_instruction(
        self,
        session: AgentSessionV1,
        *,
        idempotency_key: str,
        text: str,
        state: InstructionState = InstructionState.QUEUED,
        delivered_text: str | None = None,
        note_diffs: tuple[dict[str, Any], ...] = (),
        queued_at: datetime = NOW,
    ) -> AgentSessionInstructionV1:
        """Store one instruction in the exact state the F3-D machine allows."""
        delivery: dict[str, Any] = {}
        if state is InstructionState.DELIVERING:
            delivery = {
                "delivery_token": uuid4(),
                "delivery_attempts": 1,
                "delivery_attempted_at": NOW,
                "delivery_sha256": instruction_text_sha256(text),
            }
        elif state is InstructionState.DELIVERY_UNKNOWN:
            delivery = {
                "delivery_token": uuid4(),
                "delivery_attempts": 1,
                "delivery_attempted_at": NOW,
                "delivery_unknown_at": NOW,
                "delivery_sha256": instruction_text_sha256(text),
            }
        elif state in (InstructionState.DELIVERED, InstructionState.ACKNOWLEDGED):
            delivered = text if delivered_text is None else delivered_text
            delivery = {
                "delivered_at": NOW,
                "delivery_attempts": 1,
                "delivery_mode": InstructionDeliveryMode.NEXT_RUN,
                "delivery_sha256": instruction_text_sha256(delivered),
                "delivery_note_diffs": note_diffs or None,
            }
            if state is InstructionState.ACKNOWLEDGED:
                delivery["acknowledged_at"] = NOW
        instruction = AgentSessionInstructionV1(
            investigation_id=INVESTIGATION_ID,
            task_id=session.task_id,
            session_id=session.id,
            idempotency_key=idempotency_key,
            text=text,
            text_sha256=instruction_text_sha256(text),
            state=state,
            created_by_kind="human",
            created_by_id="analyst:test",
            queued_at=queued_at,
            created_at=queued_at,
            updated_at=NOW,
            **delivery,
        )
        stored, _created = await self.sessions.add_instruction(instruction)
        return stored

    def transfer_request(
        self,
        *,
        to_actor_kind: str = "operator",
        adapter_kind: OperatorAdapterKind | None = OperatorAdapterKind.CLAUDE_CODE,
        instruction: str | None = "Deepen the network-protocol check.",
        expected_status_version: int = 1,
        open_session: bool = False,
        model: str | None = "claude-sonnet-5-5",
    ) -> TransferTaskRequest:
        return TransferTaskRequest(
            to_actor_kind=cast(Any, to_actor_kind),
            to_adapter_kind=adapter_kind,
            instruction=instruction,
            expected_status_version=expected_status_version,
            open_session=open_session,
            executable=EXECUTABLE if open_session else None,
            model=model,
        )

    def session_row(self, session_id: UUID) -> AgentSessionV1:
        return self.sessions._sessions[session_id]

    def task_row(self, task_id: UUID) -> InvestigationTaskV1:
        return self.tasks._tasks[task_id]


async def _scenario_harness() -> _Harness:
    harness = _Harness()
    await harness.bind_workspace()
    return harness


# --------------------------------------------------------------------- D05


async def test_transfer_handoff_cites_only_task_scoped_evidence() -> None:
    """A small task never carries the whole investigation into its handoff.

    Live shape of the M25-F5 defect: an investigation holds ~900 observations,
    the transferred task declares three starting proofs.  The transfer used to
    cite every observation of the investigation and refuse at the 512-reference
    bound even though the task itself is tiny.
    """
    harness = await _scenario_harness()
    starting = [
        await harness.add_observation(sha256=hashlib.sha256(f"start-{index}".encode()).hexdigest())
        for index in range(3)
    ]
    for index in range(897):
        await harness.add_observation(sha256=hashlib.sha256(f"bulk-{index}".encode()).hexdigest())
    task = await harness.seed_task(evidence_refs=tuple(str(item.id) for item in starting))

    result = await harness.transfers.transfer(
        INVESTIGATION_ID,
        task_id=task.id,
        actor=HUMAN,
        idempotency_key="transfer-scoped",
        request=harness.transfer_request(instruction="Continue from the starting proofs."),
    )

    handoff = result.handoff.handoff
    assert {item.id for item in handoff.refs.observations} == {str(item.id) for item in starting}
    assert len(handoff.canonical_bytes) < 16 * 1024


async def test_transfer_to_claude_code_carries_objectives_notes_and_opens_session() -> None:
    harness = await _scenario_harness()
    observation = await harness.add_observation()
    task = await harness.seed_task(evidence_refs=(str(observation.id),))
    old_revision = harness.workspace.add_revision(path=NOTE_PATH, sha256="1" * 64, observed_at=NOW)
    latest_revision = harness.workspace.add_revision(
        path=NOTE_PATH, sha256="2" * 64, observed_at=LATER
    )
    finding = await harness.add_finding(observation)
    decision = await harness.add_decision(task.id)
    consultation = await harness.add_consultation(task.id)

    result = await harness.transfers.transfer(
        INVESTIGATION_ID,
        task_id=task.id,
        actor=HUMAN,
        idempotency_key="transfer-1",
        request=harness.transfer_request(
            instruction="Deepen the protocol check on the gate.",
            open_session=True,
        ),
    )

    assert result.destination.actor_id == CLAUDE_ID
    assert result.task.status is TaskStatus.RUNNING
    assert (result.task.assigned_actor_kind, result.task.assigned_actor_id) == (
        TaskActorKind.OPERATOR,
        CLAUDE_ID,
    )
    handoff = result.handoff.handoff
    assert handoff.version == 1
    assert handoff.next_action == "Deepen the protocol check on the gate."
    assert handoff.to_actor.actor_id == CLAUDE_ID
    assert [item.file_relpath for item in handoff.files] == [NOTE_PATH]
    assert handoff.files[0].workspace_revision_id == latest_revision.revision_id
    assert handoff.files[0].workspace_revision_id != old_revision.revision_id
    assert {item.id for item in handoff.refs.observations} == {str(observation.id)}
    assert {item.version_id for item in handoff.refs.findings} == {str(finding.id)}
    assert {item.analyst_decision_id for item in handoff.refs.decisions} == {str(decision.id)}
    assert {item.invocation_id for item in handoff.refs.consultations} == {str(consultation.id)}
    assert result.previous_handoff_id is None
    assert result.sync is not None
    assert result.sync.inserted_events == 2
    assert result.sync.inserted_revisions == 2
    assert result.session is not None
    assert result.session.adapter_kind is OperatorAdapterKind.CLAUDE_CODE
    assert result.session.state is AgentSessionState.RUNNING
    assert result.session.handoff_id == UUID(handoff.handoff_id)
    stored = await harness.revisions.list_for_workspace(WORKSPACE_ID)
    assert {item.revision_id for item in stored} == {
        old_revision.revision_id,
        latest_revision.revision_id,
    }


async def test_transfer_to_human_creates_handoff_without_session() -> None:
    harness = await _scenario_harness()
    task = await harness.seed_task()
    harness.workspace.add_revision(path=NOTE_PATH, sha256="3" * 64)

    result = await harness.transfers.transfer(
        INVESTIGATION_ID,
        task_id=task.id,
        actor=HUMAN,
        idempotency_key="transfer-human",
        request=harness.transfer_request(
            to_actor_kind="human", adapter_kind=None, instruction="I take it back."
        ),
    )

    assert result.task.status is TaskStatus.ASSIGNED
    assert (result.task.assigned_actor_kind, result.task.assigned_actor_id) == (
        TaskActorKind.HUMAN,
        HUMAN.actor_id,
    )
    assert result.handoff.handoff.to_actor.kind is HandoffActorKind.HUMAN
    assert result.session is None
    assert await harness.sessions.list_for_task(task.id) == ()


# --------------------------------------------------------------------- D04


async def test_interrupted_codex_handoff_keeps_analyses() -> None:
    harness = await _scenario_harness()
    task = await harness.seed_task(
        status=TaskStatus.ASSIGNED,
        status_version=2,
        assigned_actor_kind=TaskActorKind.OPERATOR,
        assigned_actor_id=CODEX_ID,
    )
    observation = await harness.add_observation()
    previous = await harness.seed_previous_handoff(task, observation)
    await harness.add_revision(path=NOTE_PATH, sha256="4" * 64)
    opened = await harness.open_session(task, handoff=previous.handoff)
    assert opened.state is AgentSessionState.RUNNING
    before_starts = len(harness.operator.started)
    before_resumes = len(harness.operator.resumed)

    result = await harness.transfers.transfer(
        INVESTIGATION_ID,
        task_id=task.id,
        actor=HUMAN,
        idempotency_key="transfer-d04",
        request=harness.transfer_request(
            expected_status_version=harness.task_row(task.id).status_version,
            open_session=True,
        ),
    )

    old = await harness.sessions.get(opened.id)
    assert old is not None and old.state is AgentSessionState.CLOSED
    assert len(harness.operator.interrupted) == 1
    assert len(harness.operator.reconciled) == 1
    assert len(harness.operator.resumed) == before_resumes
    handoff = result.handoff.handoff
    assert handoff.version == 2
    assert result.previous_handoff_id == previous.handoff.handoff_id
    assert result.previous_handoff_version == 1
    assert result.previous_freshness is not None
    assert result.previous_freshness.state == "fresh"
    assert [item.text for item in handoff.work.hypotheses] == ["The gate is resolved on demand."]
    assert [item.text for item in handoff.work.established_results] == [
        "Static string extraction completed."
    ]
    assert handoff.work.hypotheses[0].refs[0].id == str(observation.id)
    # The carried work keeps its canonical observation in the new handoff refs.
    assert {item.id for item in handoff.refs.observations} == {str(observation.id)}
    assert result.session is not None
    assert result.session.id != opened.id
    assert len(harness.operator.started) == before_starts + 1
    assert result.task.lease_fence >= 2


# --------------------------------------------------------------------- D09


async def test_lost_session_is_reconciled_and_never_relaunched() -> None:
    harness = await _scenario_harness()
    lease_id = uuid4()
    session_id = uuid4()
    task = await harness.seed_task(
        status=TaskStatus.RUNNING,
        status_version=3,
        assigned_actor_kind=TaskActorKind.OPERATOR,
        assigned_actor_id=CODEX_ID,
        lease_fence=1,
        lease_id=lease_id,
        lease_session_id=session_id,
    )
    session = AgentSessionV1(
        id=session_id,
        investigation_id=INVESTIGATION_ID,
        task_id=task.id,
        adapter_kind=OperatorAdapterKind.CODEX_CLI,
        state=AgentSessionState.RUNNING,
        state_version=2,
        capability_probe=_capabilities().to_payload(),
        capability_sha256=_capabilities().capability_sha256,
        probed_at=NOW,
        auth_secret_nonce=b"n" * 32,
        auth_secret_hash="f" * 64,
        auth_secret_issued_at=NOW,
        opened_at=NOW,
        idempotency_key="seed-session",
        created_at=NOW,
        updated_at=NOW,
        host_session_ref=str(session_id),
        task_lease_id=lease_id,
        task_lease_fence=1,
    )
    await harness.sessions.add(session)
    harness.operator.reconcile_outcome = SessionReconcileOutcome.LOST_UNRECONCILED
    await harness.add_revision(path=NOTE_PATH, sha256="5" * 64)

    result = await harness.transfers.transfer(
        INVESTIGATION_ID,
        task_id=task.id,
        actor=HUMAN,
        idempotency_key="transfer-d09",
        request=harness.transfer_request(
            expected_status_version=harness.task_row(task.id).status_version,
            instruction="Resume from the lost session.",
        ),
    )

    lost = await harness.sessions.get(session_id)
    assert lost is not None
    assert lost.state is AgentSessionState.LOST
    assert lost.close_reason == SessionReconcileOutcome.LOST_UNRECONCILED.value
    assert len(harness.operator.reconciled) == 1
    assert harness.operator.resumed == []
    assert harness.operator.started == []
    assert harness.operator.interrupted == []
    assert result.task.status is TaskStatus.ASSIGNED
    assert result.task.assigned_actor_id == CLAUDE_ID
    assert result.task.lease_id is None
    assert result.task.lease_fence == 2
    assert result.session is None
    events = await harness.tasks.list_events(task.id)
    assert [event.event_type.value for event in events] == ["status_changed", "assigned"]
    assert events[0].to_status is TaskStatus.BLOCKED
    assert events[1].to_status is TaskStatus.ASSIGNED
    # B2: the blocking transition released the lease and committed the closed
    # session before the host teardown was requested.
    assert harness.host_releases, "a blocking transfer must flush its host release"
    assert harness.host_releases[0][0].session_id == session_id


# --------------------------------------------------------------------- A05


async def test_human_note_modified_mid_session_stays_queued_until_delivery() -> None:
    """ID-3: a queued instruction is never acknowledged; the diff is delivery-time.

    The modified-note diff is persisted by the delivery drain at delivery time
    (INS-05, ``test_instruction_delivery.py``); acknowledging the still-queued
    row would forge that proof, so the strict ack refuses it.
    """
    harness = await _scenario_harness()
    task = await harness.seed_task(
        status=TaskStatus.ASSIGNED,
        status_version=2,
        assigned_actor_kind=TaskActorKind.OPERATOR,
        assigned_actor_id=CODEX_ID,
    )
    first = await harness.add_revision(path=NOTE_PATH, sha256="6" * 64, observed_at=NOW)
    opened = await harness.open_session(task)
    assert opened.state is AgentSessionState.RUNNING

    enqueued = await harness.instruction_service.enqueue_instruction_with_notes(
        INVESTIGATION_ID,
        opened.id,
        text="Check the latest human note before pivoting.",
        actor=HUMAN,
        idempotency_key="instruction-a05",
        note_refs=(NOTE_PATH,),
    )
    assert isinstance(enqueued, EnqueuedInstructionV1)
    assert enqueued.delivered_live is False
    assert enqueued.queue_position == 1
    assert first.revision_id in enqueued.instruction.text
    assert first.sha256 in enqueued.instruction.text
    assert harness.operator.instructions == []

    second = await harness.add_revision(path=NOTE_PATH, sha256="7" * 64, observed_at=LATER)
    with pytest.raises(SessionInstructionNotDeliveredError):
        await harness.instruction_service.acknowledge_instructions_with_notes(
            INVESTIGATION_ID,
            opened.id,
            instruction_ids=(enqueued.instruction.id,),
            actor=TaskActor(kind=TaskActorKind.OPERATOR, actor_id=CODEX_ID),
        )
    stored = await harness.sessions.get_instruction(enqueued.instruction.id)
    assert stored is not None and stored.state is InstructionState.QUEUED
    assert stored.text == enqueued.instruction.text

    # The same modification also reaches a new agent through the transfer handoff.
    result = await harness.transfers.transfer(
        INVESTIGATION_ID,
        task_id=task.id,
        actor=HUMAN,
        idempotency_key="transfer-a05",
        request=harness.transfer_request(
            expected_status_version=harness.task_row(task.id).status_version,
            instruction="Continue from the revised note.",
        ),
    )
    assert result.handoff.handoff.files[0].workspace_revision_id == second.revision_id
    assert result.handoff.handoff.files[0].workspace_revision_id != first.revision_id


async def test_pull_rebuilds_the_exact_catalog_delivery_text() -> None:
    """The pull view is byte-identical to what the real note catalog rendered."""
    harness = await _scenario_harness()
    task = await harness.seed_task(
        status=TaskStatus.ASSIGNED,
        status_version=2,
        assigned_actor_kind=TaskActorKind.OPERATOR,
        assigned_actor_id=CODEX_ID,
    )
    first = await harness.add_revision(path=NOTE_PATH, sha256="6" * 64, observed_at=NOW)
    opened = await harness.open_session(task)
    enqueued = await harness.instruction_service.enqueue_instruction_with_notes(
        INVESTIGATION_ID,
        opened.id,
        text="Check the latest human note before pivoting.",
        actor=HUMAN,
        idempotency_key="instruction-parity",
        note_refs=(NOTE_PATH,),
    )
    second = await harness.add_revision(path=NOTE_PATH, sha256="7" * 64, observed_at=LATER)
    refreshed = await harness.notes.refresh(
        investigation_id=INVESTIGATION_ID, text=enqueued.instruction.text
    )
    assert refreshed.note_diffs
    assert second.revision_id in refreshed.delivery_text

    delivered = AgentSessionInstructionV1(
        investigation_id=INVESTIGATION_ID,
        task_id=task.id,
        session_id=opened.id,
        idempotency_key="delivered-parity",
        text=enqueued.instruction.text,
        text_sha256=enqueued.instruction.text_sha256,
        state=InstructionState.DELIVERED,
        created_by_kind="human",
        created_by_id="analyst:test",
        queued_at=NOW,
        created_at=NOW,
        updated_at=NOW,
        delivered_at=NOW,
        delivery_attempts=1,
        delivery_token=uuid4(),
        delivery_mode=InstructionDeliveryMode.NEXT_RUN,
        delivery_sha256=instruction_text_sha256(refreshed.delivery_text),
        delivery_note_diffs=refreshed.note_diffs,
    )
    stored, created = await harness.sessions.add_instruction(delivered)
    assert created

    views = await harness.instruction_service.pull_delivered_instructions(
        INVESTIGATION_ID,
        opened.id,
        actor=TaskActor(kind=TaskActorKind.OPERATOR, actor_id=CODEX_ID),
    )
    assert len(views) == 1
    assert views[0].instruction.id == stored.id
    assert views[0].delivery_text == refreshed.delivery_text
    assert views[0].delivery_text_verified is True
    assert views[0].note_refs[0]["revision_id"] == first.revision_id


async def test_note_refs_must_stay_under_human_notes() -> None:
    harness = await _scenario_harness()
    task = await harness.seed_task(
        status=TaskStatus.ASSIGNED,
        status_version=2,
        assigned_actor_kind=TaskActorKind.OPERATOR,
        assigned_actor_id=CODEX_ID,
    )
    session = await harness.open_session(task)
    with pytest.raises(NoteReferenceError):
        await harness.instruction_service.enqueue_instruction_with_notes(
            INVESTIGATION_ID,
            session.id,
            text="Read the agent note.",
            actor=HUMAN,
            idempotency_key="instruction-bad-ref",
            note_refs=("notes/agents/other/task.md",),
        )


# ---------------------------------------------------------- INS-09 (F3-D D8)


async def test_transfer_cites_pending_instructions_and_cancels_them() -> None:
    """INS-09: the handoff carries the source queue, then resolves it (D8).

    A ``queued`` instruction is cited and cancelled with the handoff identity;
    a ``delivered`` instruction that was never acknowledged is cited as history
    and stays delivered.  No instruction row is copied to the destination
    session, and a replay neither cites nor cancels again.
    """
    harness = await _scenario_harness()
    task = await harness.seed_task(
        status=TaskStatus.ASSIGNED,
        status_version=2,
        assigned_actor_kind=TaskActorKind.OPERATOR,
        assigned_actor_id=CODEX_ID,
    )
    await harness.add_revision(path=NOTE_PATH, sha256="6" * 64, observed_at=NOW)
    codex = await harness.open_session(task)
    queued = await harness.instruction_service.enqueue_instruction_with_notes(
        INVESTIGATION_ID,
        codex.id,
        text="Check the latest human note before pivoting.",
        actor=HUMAN,
        idempotency_key="instruction-ins09-queued",
        note_refs=(NOTE_PATH,),
    )
    prepared = await harness.notes.prepare(
        investigation_id=INVESTIGATION_ID,
        text="Confirm the C2 gate with the revised note.",
        note_refs=(NOTE_PATH,),
    )
    await harness.add_revision(path=NOTE_PATH, sha256="7" * 64, observed_at=LATER)
    refreshed = await harness.notes.refresh(
        investigation_id=INVESTIGATION_ID, text=prepared.queued_text
    )
    assert refreshed.note_diffs
    delivered = await harness.add_instruction(
        codex,
        idempotency_key="instruction-ins09-delivered",
        text=prepared.queued_text,
        state=InstructionState.DELIVERED,
        delivered_text=refreshed.delivery_text,
        note_diffs=tuple(refreshed.note_diffs),
    )
    request = harness.transfer_request(
        expected_status_version=harness.task_row(task.id).status_version,
        instruction="Continue under Claude Code.",
        open_session=True,
    )

    result = await harness.transfers.transfer(
        INVESTIGATION_ID,
        task_id=task.id,
        actor=HUMAN,
        idempotency_key="transfer-ins09",
        request=request,
    )

    handoff = result.handoff.handoff
    citations = list(handoff.work.limits)
    assert len(citations) == 2
    by_id = {ref.id: item for item in citations for ref in item.refs}
    assert set(by_id) == {str(queued.instruction.id), str(delivered.id)}
    assert all(ref.kind is HandoffRefKind.INSTRUCTION for item in citations for ref in item.refs)
    queued_item = by_id[str(queued.instruction.id)]
    delivered_item = by_id[str(delivered.id)]
    assert queued_item.text.startswith(
        f"Instruction {queued.instruction.id} (queued, sha256={queued.instruction.text_sha256}) : "
    )
    assert queued.instruction.text in queued_item.text
    assert delivered_item.text.startswith(
        f"Instruction {delivered.id} "
        f"(delivered, sha256={instruction_text_sha256(refreshed.delivery_text)}) : "
    )
    # The cited text is exactly what the delivery handed over (body + diff).
    assert refreshed.delivery_text in delivered_item.text

    stored_queued = await harness.sessions.get_instruction(queued.instruction.id)
    assert stored_queued is not None
    assert stored_queued.state is InstructionState.CANCELLED
    assert stored_queued.cancel_reason == f"handed_off:{handoff.handoff_id}"
    stored_delivered = await harness.sessions.get_instruction(delivered.id)
    assert stored_delivered is not None
    assert stored_delivered.state is InstructionState.DELIVERED
    assert stored_delivered.cancel_reason is None

    assert result.session is not None
    assert result.session.adapter_kind is OperatorAdapterKind.CLAUDE_CODE
    assert await harness.sessions.list_instructions(result.session.id) == ()
    rows = await harness.handoffs.list_for_investigation(INVESTIGATION_ID, task_id=task.id)
    # ``open_session`` seeded version 1 for the Codex session; the transfer appends 2.
    assert [record.handoff.version for record in rows] == [1, 2]
    assert rows[-1].handoff.handoff_id == handoff.handoff_id

    replay = await harness.transfers.transfer(
        INVESTIGATION_ID,
        task_id=task.id,
        actor=HUMAN,
        idempotency_key="transfer-ins09",
        request=request,
    )
    assert replay.replayed is True
    assert replay.handoff.handoff.handoff_id == handoff.handoff_id
    assert replay.handoff.handoff.work == handoff.work
    rows = await harness.handoffs.list_for_investigation(INVESTIGATION_ID, task_id=task.id)
    assert [record.handoff.version for record in rows] == [1, 2]
    replayed_queued = await harness.sessions.get_instruction(queued.instruction.id)
    assert replayed_queued is not None
    assert replayed_queued.state is InstructionState.CANCELLED
    assert replayed_queued.cancel_reason == f"handed_off:{handoff.handoff_id}"
    replayed_delivered = await harness.sessions.get_instruction(delivered.id)
    assert replayed_delivered is not None
    assert replayed_delivered.state is InstructionState.DELIVERED


async def test_transfer_refuses_while_an_instruction_delivery_is_in_flight() -> None:
    """F3-D §3.5: a transfer never cancels a possible in-flight delivery."""
    harness = await _scenario_harness()
    task = await harness.seed_task(
        status=TaskStatus.ASSIGNED,
        status_version=2,
        assigned_actor_kind=TaskActorKind.OPERATOR,
        assigned_actor_id=CODEX_ID,
    )
    codex = await harness.open_session(task)
    task_before = harness.task_row(task.id)
    before = {
        record.handoff.handoff_id
        for record in await harness.handoffs.list_for_investigation(
            INVESTIGATION_ID, task_id=task.id
        )
    }
    delivering = await harness.add_instruction(
        codex,
        idempotency_key="instruction-ins09-delivering",
        text="An attempt is already reserved.",
        state=InstructionState.DELIVERING,
    )

    with pytest.raises(TransferInstructionInFlightError) as refusal:
        await harness.transfers.transfer(
            INVESTIGATION_ID,
            task_id=task.id,
            actor=HUMAN,
            idempotency_key="transfer-ins09-in-flight",
            request=harness.transfer_request(
                expected_status_version=harness.task_row(task.id).status_version
            ),
        )

    assert refusal.value.status_code == 409
    assert refusal.value.details["instruction_id"] == str(delivering.id)
    after = {
        record.handoff.handoff_id
        for record in await harness.handoffs.list_for_investigation(
            INVESTIGATION_ID, task_id=task.id
        )
    }
    assert after == before
    stored = await harness.sessions.get_instruction(delivering.id)
    assert stored is not None and stored.state is InstructionState.DELIVERING
    task_row = harness.task_row(task.id)
    assert task_row.status is task_before.status
    assert task_row.assigned_actor_id == task_before.assigned_actor_id
    assert task_row.status_version == task_before.status_version
    # The preflight refuses before any workspace sync or session teardown.
    assert harness.workspace.calls == []
    assert harness.session_row(codex.id).state is AgentSessionState.RUNNING


async def test_replayed_transfer_resumes_the_cancellation_it_missed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crash between the handoff commit and the cancellation heals on replay."""
    harness = await _scenario_harness()
    task = await harness.seed_task(
        status=TaskStatus.ASSIGNED,
        status_version=2,
        assigned_actor_kind=TaskActorKind.OPERATOR,
        assigned_actor_id=CODEX_ID,
    )
    queued = await harness.add_instruction(
        await harness.open_session(task),
        idempotency_key="instruction-ins09-resume",
        text="Read the note before the next pivot.",
    )
    original = harness.sessions.cancel_instruction
    attempts = {"count": 0}

    async def flaky_cancel(*args: Any, **kwargs: Any) -> AgentSessionInstructionV1:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise VersionConflictError("a concurrent drainer changed the row")
        return await original(*args, **kwargs)

    monkeypatch.setattr(harness.sessions, "cancel_instruction", flaky_cancel)
    request = harness.transfer_request(
        expected_status_version=harness.task_row(task.id).status_version
    )

    with pytest.raises(TransferConflictError):
        await harness.transfers.transfer(
            INVESTIGATION_ID,
            task_id=task.id,
            actor=HUMAN,
            idempotency_key="transfer-ins09-resume",
            request=request,
        )
    rows = await harness.handoffs.list_for_investigation(INVESTIGATION_ID, task_id=task.id)
    assert [record.handoff.version for record in rows] == [1, 2]
    still_queued = await harness.sessions.get_instruction(queued.id)
    assert still_queued is not None and still_queued.state is InstructionState.QUEUED

    replay = await harness.transfers.transfer(
        INVESTIGATION_ID,
        task_id=task.id,
        actor=HUMAN,
        idempotency_key="transfer-ins09-resume",
        request=request,
    )
    assert replay.replayed is True
    assert attempts["count"] == 2
    healed = await harness.sessions.get_instruction(queued.id)
    assert healed is not None
    assert healed.state is InstructionState.CANCELLED
    assert healed.cancel_reason == f"handed_off:{replay.handoff.handoff.handoff_id}"


async def test_instruction_citation_is_bounded_in_the_handoff() -> None:
    """A long instruction is cited once, truncated to the handoff text bound."""
    harness = await _scenario_harness()
    task = await harness.seed_task(
        status=TaskStatus.ASSIGNED,
        status_version=2,
        assigned_actor_kind=TaskActorKind.OPERATOR,
        assigned_actor_id=CODEX_ID,
    )
    long_text = "Pivot note: " + "A" * 20_000
    queued = await harness.add_instruction(
        await harness.open_session(task),
        idempotency_key="instruction-ins09-long",
        text=long_text,
    )
    assert len(long_text) > HANDOFF_MAX_TEXT_LENGTH

    result = await harness.transfers.transfer(
        INVESTIGATION_ID,
        task_id=task.id,
        actor=HUMAN,
        idempotency_key="transfer-ins09-long",
        request=harness.transfer_request(
            expected_status_version=harness.task_row(task.id).status_version
        ),
    )

    citations = list(result.handoff.handoff.work.limits)
    assert len(citations) == 1
    citation = citations[0]
    assert citation.refs[0].kind is HandoffRefKind.INSTRUCTION
    assert citation.refs[0].id == str(queued.id)
    assert len(citation.text) <= HANDOFF_MAX_TEXT_LENGTH
    assert citation.text.endswith("[… texte tronqué]")
    assert (await harness.sessions.get_instruction(queued.id)).state is (InstructionState.CANCELLED)


# --------------------------------------------------------------------- D08


async def test_two_tasks_and_two_agents_never_overwrite_each_other() -> None:
    harness = await _scenario_harness()
    codex_task = await harness.seed_task(task_key="lead-codex")
    claude_task = await harness.seed_task(task_key="lead-claude")
    first = harness.workspace.add_revision(path=NOTE_PATH, sha256="8" * 64, observed_at=NOW)
    second = harness.workspace.add_revision(path=NOTE_PATH, sha256="9" * 64, observed_at=LATER)

    left, right = await asyncio.gather(
        harness.transfers.transfer(
            INVESTIGATION_ID,
            task_id=codex_task.id,
            actor=HUMAN,
            idempotency_key="transfer-d08-codex",
            request=harness.transfer_request(
                adapter_kind=OperatorAdapterKind.CODEX_CLI,
                instruction="Codex keeps the static line.",
            ),
        ),
        harness.transfers.transfer(
            INVESTIGATION_ID,
            task_id=claude_task.id,
            actor=HUMAN,
            idempotency_key="transfer-d08-claude",
            request=harness.transfer_request(
                adapter_kind=OperatorAdapterKind.CLAUDE_CODE,
                instruction="Claude takes the protocol line.",
            ),
        ),
    )

    assert left.task.id == codex_task.id
    assert right.task.id == claude_task.id
    assert left.task.assigned_actor_id == CODEX_ID
    assert right.task.assigned_actor_id == CLAUDE_ID
    assert left.task.status is TaskStatus.ASSIGNED
    assert right.task.status is TaskStatus.ASSIGNED
    stored = await harness.revisions.list_for_workspace(WORKSPACE_ID)
    assert {item.revision_id for item in stored} == {first.revision_id, second.revision_id}
    assert left.handoff.handoff.files[0].workspace_revision_id == second.revision_id
    assert right.handoff.handoff.files[0].workspace_revision_id == second.revision_id
    assert len(await harness.sessions.list_for_investigation(INVESTIGATION_ID)) == 0


# --------------------------------------------------------------- idempotency


async def test_transfer_replays_and_guards_the_expected_version() -> None:
    harness = await _scenario_harness()
    task = await harness.seed_task(status_version=3)
    harness.workspace.add_revision(path=NOTE_PATH, sha256="a" * 64)
    request = harness.transfer_request(expected_status_version=3)

    first = await harness.transfers.transfer(
        INVESTIGATION_ID,
        task_id=task.id,
        actor=HUMAN,
        idempotency_key="transfer-replay",
        request=request,
    )
    replay = await harness.transfers.transfer(
        INVESTIGATION_ID,
        task_id=task.id,
        actor=HUMAN,
        idempotency_key="transfer-replay",
        request=request,
    )
    assert replay.replayed is True
    assert replay.handoff.handoff.handoff_id == first.handoff.handoff.handoff_id
    assert replay.sync is None
    assert len(await harness.handoffs.list_for_investigation(INVESTIGATION_ID)) == 1
    assert harness.workspace.scans == 1

    other_task = await harness.seed_task(task_key="lead-other", status_version=2)
    with pytest.raises(TransferStaleVersionError):
        await harness.transfers.transfer(
            INVESTIGATION_ID,
            task_id=other_task.id,
            actor=HUMAN,
            idempotency_key="transfer-stale",
            request=harness.transfer_request(expected_status_version=1),
        )


async def test_transfer_request_shape_is_strict() -> None:
    with pytest.raises(ValidationError):
        TransferTaskRequest(to_actor_kind="operator", expected_status_version=1)
    with pytest.raises(ValidationError):
        TransferTaskRequest(
            to_actor_kind="human",
            to_adapter_kind=OperatorAdapterKind.CLAUDE_CODE,
            expected_status_version=1,
        )
    with pytest.raises(ValidationError):
        TransferTaskRequest(to_actor_kind="operator", expected_status_version=1, open_session=True)


# ------------------------------------- F22 assignment/handoff atomicity


def _install_failing_handoff(
    monkeypatch: pytest.MonkeyPatch, harness: _Harness, error: Exception
) -> _FailingHandoffService:
    failing = _FailingHandoffService(error)
    monkeypatch.setattr(harness.transfers, "_handoff_service", lambda: failing, raising=False)
    return failing


async def test_failed_handoff_returns_a_ready_task_to_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handoff refusal after the assignment must not leave a silent dead end.

    Live shape of M25-F22 (UI-18): "Attribuer à Codex/Claude" on a ready task
    committed the assignment, then the handoff step failed (for example
    ``transfer_handoff_too_large``); the task stayed ``assigned`` with
    ``handoff_ref=None`` and the session launcher had nothing to open.
    """
    harness = await _scenario_harness()
    task = await harness.seed_task(status=TaskStatus.READY, status_version=1)
    harness.workspace.add_revision(path=NOTE_PATH, sha256="f" * 64)
    failing = _install_failing_handoff(
        monkeypatch,
        harness,
        TransferHandoffTooLargeError(
            "the investigation holds more observations than one handoff may reference",
            details={"label": "observations", "count": "513", "limit": "512"},
        ),
    )
    request = harness.transfer_request(expected_status_version=1)

    with pytest.raises(TransferHandoffFailureError) as refusal:
        await harness.transfers.transfer(
            INVESTIGATION_ID,
            task_id=task.id,
            actor=HUMAN,
            idempotency_key="transfer-f22-ready",
            request=request,
        )

    error = refusal.value
    assert error.code == "transfer_handoff_failed"
    assert error.status_code == 409
    assert error.details["cause_code"] == "transfer_handoff_too_large"
    assert error.details["compensation"] == "applied"
    assert error.details["restored_status"] == "ready"
    # The actionable size details survive the wrapper.
    assert error.details["count"] == "513"
    assert error.details["limit"] == "512"

    row = harness.task_row(task.id)
    assert row.status is TaskStatus.READY
    assert row.assigned_actor_kind is None
    assert row.assigned_actor_id is None
    assert row.handoff_ref is None
    assert row.status_version == 3  # ready -> assigned -> ready

    events = await harness.tasks.list_events(task.id)
    assert [event.event_type for event in events] == [
        TaskEventType.ASSIGNED,
        TaskEventType.STATUS_CHANGED,
    ]
    assert events[0].from_status is TaskStatus.READY
    assert events[0].to_status is TaskStatus.ASSIGNED
    assert events[1].from_status is TaskStatus.ASSIGNED
    assert events[1].to_status is TaskStatus.READY
    compensation = events[1].payload["compensation"]
    assert compensation["cause_code"] == "transfer_handoff_too_large"
    assert compensation["previous_status"] == "ready"
    assert compensation["to_actor_id"] == CLAUDE_ID
    assert compensation["next_action"] == request.instruction
    assert await harness.handoffs.list_for_investigation(INVESTIGATION_ID, task_id=task.id) == ()
    assert failing.calls == 1


async def test_failed_handoff_replay_never_duplicates_the_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _scenario_harness()
    task = await harness.seed_task(status=TaskStatus.READY, status_version=1)
    harness.workspace.add_revision(path=NOTE_PATH, sha256="d" * 64)
    failing = _install_failing_handoff(
        monkeypatch,
        harness,
        TransferHandoffTooLargeError(
            "the workspace holds more files than one handoff may reference",
            details={"label": "files", "count": "257", "limit": "256"},
        ),
    )
    request = harness.transfer_request(expected_status_version=1)

    with pytest.raises(TransferHandoffFailureError) as first:
        await harness.transfers.transfer(
            INVESTIGATION_ID,
            task_id=task.id,
            actor=HUMAN,
            idempotency_key="transfer-f22-replay",
            request=request,
        )
    before = harness.task_row(task.id)
    events_before = await harness.tasks.list_events(task.id)
    scans_before = harness.workspace.scans

    with pytest.raises(TransferHandoffFailureError) as second:
        await harness.transfers.transfer(
            INVESTIGATION_ID,
            task_id=task.id,
            actor=HUMAN,
            idempotency_key="transfer-f22-replay",
            request=request,
        )

    assert second.value.code == first.value.code
    assert second.value.details["cause_code"] == first.value.details["cause_code"]
    assert second.value.details["compensation"] == "applied"
    # No second assignment, rollback, handoff or workspace sync.
    assert failing.calls == 1
    assert harness.workspace.scans == scans_before
    assert harness.task_row(task.id) == before
    assert await harness.tasks.list_events(task.id) == events_before
    assert await harness.handoffs.list_for_investigation(INVESTIGATION_ID, task_id=task.id) == ()

    # The same key with another destination is a conflict, never a silent replay.
    with pytest.raises(TransferIdempotencyConflictError):
        await harness.transfers.transfer(
            INVESTIGATION_ID,
            task_id=task.id,
            actor=HUMAN,
            idempotency_key="transfer-f22-replay",
            request=harness.transfer_request(
                adapter_kind=OperatorAdapterKind.CODEX_CLI,
                expected_status_version=1,
            ),
        )


async def test_failed_handoff_restores_the_previous_assignment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _scenario_harness()
    task = await harness.seed_task(
        status=TaskStatus.ASSIGNED,
        status_version=2,
        assigned_actor_kind=TaskActorKind.OPERATOR,
        assigned_actor_id=CODEX_ID,
    )
    harness.workspace.add_revision(path=NOTE_PATH, sha256="e" * 64)
    _install_failing_handoff(
        monkeypatch,
        harness,
        TransferHandoffTooLargeError("the handoff is too large"),
    )

    with pytest.raises(TransferHandoffFailureError) as refusal:
        await harness.transfers.transfer(
            INVESTIGATION_ID,
            task_id=task.id,
            actor=HUMAN,
            idempotency_key="transfer-f22-assigned",
            request=harness.transfer_request(
                expected_status_version=2,
                adapter_kind=OperatorAdapterKind.CLAUDE_CODE,
            ),
        )

    error = refusal.value
    assert error.details["compensation"] == "applied"
    assert error.details["previous_status"] == "assigned"
    assert error.details["restored_status"] == "assigned"
    assert error.details["restored_actor_id"] == CODEX_ID
    row = harness.task_row(task.id)
    assert row.status is TaskStatus.ASSIGNED
    assert row.assigned_actor_kind is TaskActorKind.OPERATOR
    assert row.assigned_actor_id == CODEX_ID
    assert row.handoff_ref is None
    assert row.status_version == 6  # release, assign, rollback, restore
    events = await harness.tasks.list_events(task.id)
    assert [event.event_type for event in events] == [
        TaskEventType.STATUS_CHANGED,  # assigned codex -> ready
        TaskEventType.ASSIGNED,  # ready -> assigned claude
        TaskEventType.STATUS_CHANGED,  # assigned claude -> ready (compensation)
        TaskEventType.ASSIGNED,  # ready -> assigned codex (restored)
    ]
    assert events[1].payload["assigned_actor_id"] == CLAUDE_ID
    assert events[3].payload["assigned_actor_id"] == CODEX_ID


async def test_failure_after_the_assignment_commit_is_also_compensated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any failure between the assignment commit and the handoff is reverted.

    The post-commit host teardown flush runs after the assignment UoW; a
    transient host error there used to leave the same bare ``assigned`` row.
    """
    harness = await _scenario_harness()
    task = await harness.seed_task(status=TaskStatus.READY, status_version=1)
    harness.workspace.add_revision(path=NOTE_PATH, sha256="4" * 64)

    async def failing_flush(releases: Sequence[TaskSessionRelease]) -> None:
        raise RuntimeError("the host teardown could not be confirmed")

    monkeypatch.setattr(harness.transfers, "_flush_host_releases", failing_flush, raising=False)

    with pytest.raises(TransferHandoffFailureError) as refusal:
        await harness.transfers.transfer(
            INVESTIGATION_ID,
            task_id=task.id,
            actor=HUMAN,
            idempotency_key="transfer-f22-flush",
            request=harness.transfer_request(expected_status_version=1),
        )

    error = refusal.value
    assert error.details["cause_code"] == "internal_error"
    assert error.details["compensation"] == "applied"
    assert error.details["restored_status"] == "ready"
    row = harness.task_row(task.id)
    assert row.status is TaskStatus.READY
    assert row.assigned_actor_id is None
    assert row.handoff_ref is None
    assert row.status_version == 3


async def test_failed_handoff_compensation_cas_loss_is_reported_readably(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await _scenario_harness()
    task = await harness.seed_task(status=TaskStatus.READY, status_version=1)
    harness.workspace.add_revision(path=NOTE_PATH, sha256="1" * 64)
    _install_failing_handoff(
        monkeypatch,
        harness,
        TransferHandoffTooLargeError("the handoff is too large"),
    )

    async def never_released(self: InvestigationTaskService, **kwargs: Any) -> Any:
        raise StaleTaskVersionError("the task changed before the command was applied")

    monkeypatch.setattr(InvestigationTaskService, "release", never_released)

    with pytest.raises(TransferHandoffFailureError) as refusal:
        await harness.transfers.transfer(
            INVESTIGATION_ID,
            task_id=task.id,
            actor=HUMAN,
            idempotency_key="transfer-f22-cas-lost",
            request=harness.transfer_request(expected_status_version=1),
        )

    error = refusal.value
    assert error.details["compensation"] == "failed"
    assert error.details["restored_status"] == "assigned"
    assert "Libérer la tâche" in str(error)
    assert "StaleTaskVersionError" in str(error.details["reason"])
    # The bare assignment is visible and the error says how to act on it.
    row = harness.task_row(task.id)
    assert row.status is TaskStatus.ASSIGNED
    assert row.assigned_actor_id == CLAUDE_ID
    assert row.handoff_ref is None


async def test_transfer_route_returns_the_typed_compensated_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from cti_app.api.investigation_transfers import router as transfers_router
    from cti_app.application.identity import LocalIdentityProvider
    from cti_app.application.investigation_handoffs import (
        HandoffError,
        InvestigationHandoffService,
    )
    from cti_app.config import Settings

    harness = await _scenario_harness()
    task = await harness.seed_task(status=TaskStatus.READY, status_version=1)
    harness.workspace.add_revision(path=NOTE_PATH, sha256="3" * 64)
    await harness.approve_envelope()
    app = FastAPI()
    app.include_router(transfers_router)
    app.state.uow_factory = lambda: harness.uow
    app.state.identity_provider = LocalIdentityProvider("analyst:test")
    app.state.settings = Settings(_env_file=None, m24_agent_session_key=SESSION_KEY)
    app.state.workspace_agent_port = harness.workspace
    app.state.agentic_operator_port = harness.operator
    app.state.agent_session_secret_delivery = harness.delivery
    app.state.investigation_composition_factory = _CompositionFactory()

    async def failing_create(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise HandoffError("the handoff request is invalid")

    monkeypatch.setattr(InvestigationHandoffService, "create", failing_create)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/api/investigations/{INVESTIGATION_ID}/tasks/{task.id}/transfer",
            json={
                "to_actor_kind": "operator",
                "to_adapter_kind": "claude_code",
                "expected_status_version": 1,
            },
            headers={"Idempotency-Key": "api-transfer-f22"},
        )

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "transfer_handoff_failed"
    assert "La passation n'a pas pu être créée" in detail["message"]
    assert "l'attribution a été annulée" in detail["message"]
    assert detail["details"]["cause_code"] == "transfer_conflict"
    assert detail["details"]["compensation"] == "applied"
    assert detail["details"]["restored_status"] == "ready"
    row = harness.task_row(task.id)
    assert row.status is TaskStatus.READY
    assert row.assigned_actor_id is None
    assert row.handoff_ref is None


async def test_successful_transfer_records_no_compensation_event() -> None:
    harness = await _scenario_harness()
    task = await harness.seed_task(status=TaskStatus.READY, status_version=1)
    harness.workspace.add_revision(path=NOTE_PATH, sha256="2" * 64)

    result = await harness.transfers.transfer(
        INVESTIGATION_ID,
        task_id=task.id,
        actor=HUMAN,
        idempotency_key="transfer-f22-success",
        request=harness.transfer_request(expected_status_version=1),
    )

    row = harness.task_row(task.id)
    assert row.status is TaskStatus.ASSIGNED
    assert row.handoff_ref == UUID(result.handoff.handoff.handoff_id)
    events = await harness.tasks.list_events(task.id)
    assert [event.event_type for event in events] == [TaskEventType.ASSIGNED]
    assert all("compensation" not in event.payload for event in events)


# ------------------------------------------------- real sidecar host contract

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from sidecars.workspace_agent.auth import TOKEN_FILE_NAME  # noqa: E402
from sidecars.workspace_agent.sessions import supervisor as supervisor_module  # noqa: E402
from sidecars.workspace_agent.sessions.supervisor import (  # noqa: E402
    FakeProfile,
    ProfileRegistry,
)

from cti_app.application.host_session_context import (  # noqa: E402
    CanonicalHostSessionContextProvider,
    HostSessionContextUnitOfWork,
)
from cti_app.config import Settings  # noqa: E402
from cti_app.infrastructure.agentic.wiring import build_agentic_operator_ports  # noqa: E402
from cti_app.infrastructure.workspace_agent import HttpWorkspaceAgentClient  # noqa: E402
from tests.workspace_agent.sessions_support import (  # noqa: E402
    RunningSessionAgent,
    running_session_agent,
)


class _FakeCodexProfile(FakeProfile):  # type: ignore[misc]
    adapter_kind = "codex_cli"


class _FakeClaudeProfile(FakeProfile):  # type: ignore[misc]
    adapter_kind = "claude_code"


async def _real_ports(running: RunningSessionAgent, harness: _Harness):
    settings = Settings(
        _env_file=None,
        workspace_agent_socket=str(running.socket_path),
        workspace_agent_token_file=str(running.runtime_dir / TOKEN_FILE_NAME),
        m24_agent_session_key=SESSION_KEY,
        m24_max_contribution_bytes=4 * 1024 * 1024,
    )
    provider = CanonicalHostSessionContextProvider(
        uow_factory=cast(Callable[[], HostSessionContextUnitOfWork], lambda: harness.uow),
        settings=settings,
        clock=lambda: NOW,
    )
    ports = build_agentic_operator_ports(settings, context_provider=provider, clock=lambda: NOW)
    assert ports.available and ports.host_sessions is not None
    workspace_agent = HttpWorkspaceAgentClient(
        socket_path=settings.workspace_agent_socket,
        token_file=settings.workspace_agent_token_file,
    )
    sessions = SessionService(
        uow_factory=lambda: harness.uow,
        deriver=harness.deriver,
        operator=ports.operator,
        secret_delivery=ports.secret_delivery,
        disclosure=_allow_disclosure,
        cli_network_mode=settings.agent_sessions_cli_network_mode,
        clock=lambda: NOW,
    )
    return settings, ports, workspace_agent, sessions


async def _open_codex(
    harness: _Harness,
    sessions: SessionService,
    task: InvestigationTaskV1,
    *,
    work: HandoffWork | None = None,
    idempotency_key: str = "real-open-codex",
) -> AgentSessionV1:
    handoff = await harness.handoffs_service.create(
        INVESTIGATION_ID,
        actor=HandoffActor(kind=HandoffActorKind.HUMAN, actor_id="analyst:test"),
        idempotency_key=f"handoff-{idempotency_key}",
        request=HandoffCreateRequest(
            task_id=task.id,
            to_actor=HandoffActor(kind=HandoffActorKind.OPERATOR, actor_id=CODEX_ID),
            work=work or HandoffWork(),
            next_action="Start from the handed-off analysis.",
        ),
    )
    prepared = await sessions.open_session(
        INVESTIGATION_ID,
        task_id=task.id,
        adapter_kind=OperatorAdapterKind.CODEX_CLI,
        handoff_id=UUID(handoff.handoff.handoff_id),
        executable="codex-cli",
        actor=HUMAN,
        idempotency_key=idempotency_key,
    )
    return prepared.session


async def _real_sidecar_transfer(running: RunningSessionAgent, workspace_id: str) -> None:
    harness = _Harness()
    await harness.bind_workspace(workspace_id=workspace_id)
    await harness.approve_envelope()
    task = await harness.seed_task(
        status=TaskStatus.ASSIGNED,
        status_version=2,
        assigned_actor_kind=TaskActorKind.OPERATOR,
        assigned_actor_id=CODEX_ID,
    )
    _settings, ports, workspace_agent, sessions = await _real_ports(running, harness)
    transfers = InvestigationTransferService(
        uow_factory=lambda: harness.uow,
        workspace_agent=workspace_agent,
        operator=ports.operator,
        secret_delivery=ports.secret_delivery,
        deriver=harness.deriver,
        disclosure=_allow_disclosure,
        clock=lambda: NOW,
    )
    try:
        # D04: a real Codex session is interrupted by the transfer.
        codex = await _open_codex(
            harness,
            sessions,
            task,
            work=HandoffWork(
                established_results=(HandoffWorkItem(text="Static string extraction completed."),)
            ),
        )
        host_codex = await ports.host_sessions.get_session_status(codex.id)
        assert host_codex.state == "running"
        assert host_codex.adapter_kind == "codex_cli"

        result = await transfers.transfer(
            INVESTIGATION_ID,
            task_id=task.id,
            actor=HUMAN,
            idempotency_key="real-sidecar-transfer",
            request=harness.transfer_request(
                expected_status_version=harness.task_row(task.id).status_version,
                instruction="Continue the protocol check under Claude Code.",
                open_session=True,
            ),
        )
        old = await harness.sessions.get(codex.id)
        assert old is not None and old.state is AgentSessionState.CLOSED
        assert result.session is not None
        assert result.session.adapter_kind is OperatorAdapterKind.CLAUDE_CODE
        assert result.session.state is AgentSessionState.RUNNING
        assert result.handoff.handoff.version == 2
        assert [item.text for item in result.handoff.handoff.work.established_results] == [
            "Static string extraction completed."
        ]
        assert result.handoff.handoff.files[0].file_relpath == NOTE_PATH
        host_status = await ports.host_sessions.get_session_status(result.session.id)
        assert host_status.state == "running"
        assert host_status.adapter_kind == "claude_code"

        stopped = await sessions.interrupt(
            INVESTIGATION_ID,
            result.session.id,
            reason="host contract test complete",
            actor=HUMAN,
        )
        assert stopped.state is AgentSessionState.STOPPED
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status = await ports.host_sessions.get_session_status(result.session.id)
            if status.state in {"stopped", "lost", "failed"}:
                break
            await asyncio.sleep(0.05)
        else:  # pragma: no cover - a hung fake process fails loudly
            pytest.fail("the real supervisor did not stop the fake CLI")
    finally:
        await workspace_agent.aclose()
        await ports.aclose()


async def _real_sidecar_instruction(running: RunningSessionAgent, workspace_id: str) -> None:
    from cti_app.application.workspace_agent import WorkspaceIngestService

    harness = _Harness()
    await harness.bind_workspace(workspace_id=workspace_id)
    await harness.approve_envelope()
    task = await harness.seed_task(
        status=TaskStatus.ASSIGNED,
        status_version=2,
        assigned_actor_kind=TaskActorKind.OPERATOR,
        assigned_actor_id=CODEX_ID,
    )
    _settings, ports, workspace_agent, sessions = await _real_ports(running, harness)
    ingest = WorkspaceIngestService(uow_factory=lambda: harness.uow)
    instruction_service = SessionService(
        uow_factory=lambda: harness.uow,
        deriver=harness.deriver,
        operator=ports.operator,
        secret_delivery=ports.secret_delivery,
        note_resolver=harness.notes,
        disclosure=_allow_disclosure,
        clock=lambda: NOW,
    )
    try:
        await workspace_agent.scan_workspace(
            workspace_id, full=False, idempotency_key="m24-x1-scan-a05"
        )
        await ingest.ingest_events_page(
            workspace_id=workspace_id,
            page=await workspace_agent.events(workspace_id, after=None),
        )
        await ingest.ingest_snapshot_page(
            workspace_id=workspace_id,
            page=await workspace_agent.snapshot(workspace_id, page_token=None),
        )
        first = [
            revision
            for revision in await harness.revisions.list_for_workspace(workspace_id)
            if revision.sha256 == hashlib.sha256(_NOTE_TEXT).hexdigest()
        ]
        assert len(first) == 1
        codex = await _open_codex(harness, sessions, task, idempotency_key="real-open-a05")
        enqueued = await instruction_service.enqueue_instruction_with_notes(
            INVESTIGATION_ID,
            codex.id,
            text="Read the latest human note before pivoting.",
            actor=HUMAN,
            idempotency_key="real-instruction-a05",
            note_refs=(NOTE_PATH,),
        )
        assert enqueued.queue_position == 1
        assert enqueued.delivered_live is False
        assert first[0].revision_id in enqueued.instruction.text
        assert first[0].sha256 in enqueued.instruction.text

        second_text = _NOTE_TEXT + b"\nAdditional human finding.\n"
        await workspace_agent.put_file(
            workspace_id,
            path=NOTE_PATH,
            content=second_text,
            expected_sha256=first[0].sha256,
            origin="ui",
            idempotency_key="m24-x1-note-0002",
        )
        await workspace_agent.scan_workspace(
            workspace_id, full=False, idempotency_key="m24-x1-scan-a05-2"
        )
        await ingest.ingest_snapshot_page(
            workspace_id=workspace_id,
            page=await workspace_agent.snapshot(workspace_id, page_token=None),
        )
        second = [
            revision
            for revision in await harness.revisions.list_for_workspace(workspace_id)
            if revision.sha256 == hashlib.sha256(second_text).hexdigest()
        ]
        assert len(second) == 1
        # ID-3: the ack is proof-bound; a queued instruction is never acknowledged.
        with pytest.raises(SessionInstructionNotDeliveredError):
            await instruction_service.acknowledge_instructions_with_notes(
                INVESTIGATION_ID,
                codex.id,
                instruction_ids=(enqueued.instruction.id,),
                actor=TaskActor(kind=TaskActorKind.OPERATOR, actor_id=CODEX_ID),
            )
        stored = await harness.sessions.get_instruction(enqueued.instruction.id)
        assert stored is not None and stored.state is InstructionState.QUEUED
        assert first[0].revision_id in stored.text
        await sessions.interrupt(
            INVESTIGATION_ID, codex.id, reason="instruction test complete", actor=HUMAN
        )
    finally:
        await workspace_agent.aclose()
        await ports.aclose()


_NOTE_TEXT = b"# Note humaine\n\nThe gate is resolved on demand.\n"


def _workspace_for(running: RunningSessionAgent, client) -> str:
    ensured = client.post(
        "/v1/workspaces/ensure",
        json={
            "delivery_code": "IR202611",
            "article_slug": "loader-article",
            "subject_id": str(uuid4()),
            "investigation_id": str(INVESTIGATION_ID),
            "synthesis_sha256": "e" * 64,
        },
        headers={**running.auth_headers, "Idempotency-Key": "m24-x1-ensure-0001"},
    )
    assert ensured.status_code == 201, ensured.text
    workspace_id = ensured.json()["workspace_id"]
    assert isinstance(workspace_id, str)
    written = client.put(
        f"/v1/workspaces/{workspace_id}/files",
        params={"path": NOTE_PATH},
        content=_NOTE_TEXT,
        headers={
            **running.auth_headers,
            "X-Autowork-Expected-Sha256": "new",
            "X-Autowork-Origin": "ui",
            "Idempotency-Key": "m24-x1-note-0001",
        },
    )
    assert written.status_code in (200, 201), written.text
    return workspace_id


def _start_sidecar(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        supervisor_module,
        "default_profiles",
        lambda: ProfileRegistry(
            (
                _FakeCodexProfile(simulate_network_attestation=True),
                _FakeClaudeProfile(simulate_network_attestation=True),
            )
        ),
    )
    monkeypatch.setenv("AUTOWORK_FAKE_CLI_SCENARIO", "hang")
    # The fake profiles do not run bwrap, so they simulate the only supported
    # attestation (isolated_egress) instead of falling back to a host network.
    monkeypatch.delenv("AGENT_SESSIONS_CLI_NETWORK_MODE", raising=False)


def test_real_sidecar_transfer_interrupts_codex_and_opens_a_claude_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = Path(tempfile.mkdtemp(prefix="m24-x1-host-"))
    try:
        _start_sidecar(monkeypatch)
        with running_session_agent(base) as running, running.client() as client:
            workspace_id = _workspace_for(running, client)
            asyncio.run(_real_sidecar_transfer(running, workspace_id))
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_real_sidecar_ack_of_queued_instruction_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = Path(tempfile.mkdtemp(prefix="m24-x1-instruction-"))
    try:
        _start_sidecar(monkeypatch)
        with running_session_agent(base) as running, running.client() as client:
            workspace_id = _workspace_for(running, client)
            asyncio.run(_real_sidecar_instruction(running, workspace_id))
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_build_session_runtime_fails_closed_without_host_configuration() -> None:
    from cti_app.infrastructure.agentic.wiring import build_session_runtime

    unconfigured = build_session_runtime(object(), Settings(_env_file=None))
    assert unconfigured.available is False
    assert unconfigured.unavailable_reason == "workspace_agent_unconfigured"
    assert unconfigured.operator is None and unconfigured.secret_delivery is None

    class _State:
        async def uow_factory(self) -> None:  # pragma: no cover - never called
            return None

    configured = Settings(
        _env_file=None,
        workspace_agent_socket="/run/autowork/agent.sock",
        workspace_agent_token_file="/run/autowork/token",
    )
    runtime = build_session_runtime(_State(), configured)
    assert runtime.available is True
    assert runtime.unavailable_reason is None


# ----------------------------------------------------------------- API seam


async def test_transfer_route_is_human_only_and_accepts_notes_on_instruction() -> None:
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from cti_app.api.agent_sessions import router as sessions_router
    from cti_app.api.investigation_transfers import router as transfers_router
    from cti_app.application.identity import Identity, IdentityScope, LocalIdentityProvider
    from cti_app.config import Settings

    harness = await _scenario_harness()
    task = await harness.seed_task()
    harness.workspace.add_revision(path=NOTE_PATH, sha256="c" * 64)

    await harness.approve_envelope()
    app = FastAPI()
    app.include_router(transfers_router)
    app.include_router(sessions_router)
    app.state.uow_factory = lambda: harness.uow
    app.state.identity_provider = LocalIdentityProvider("analyst:test")
    app.state.settings = Settings(_env_file=None, m24_agent_session_key=SESSION_KEY)
    app.state.workspace_agent_port = harness.workspace
    app.state.agentic_operator_port = harness.operator
    app.state.agent_session_secret_delivery = harness.delivery
    app.state.investigation_composition_factory = _CompositionFactory()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        transferred = await client.post(
            f"/api/investigations/{INVESTIGATION_ID}/tasks/{task.id}/transfer",
            json={
                "to_actor_kind": "human",
                "instruction": "I take the task back with the latest note.",
                "expected_status_version": 1,
            },
            headers={"Idempotency-Key": "api-transfer-1"},
        )
        assert transferred.status_code == 200, transferred.text
        payload = transferred.json()
        assert payload["destination"]["actor_kind"] == "human"
        assert payload["handoff"]["files"][0]["file_relpath"] == NOTE_PATH
        assert payload["replayed"] is False

    assigned = await harness.seed_task(
        task_key="lead-instructions",
        status=TaskStatus.ASSIGNED,
        status_version=2,
        assigned_actor_kind=TaskActorKind.OPERATOR,
        assigned_actor_id=CODEX_ID,
    )
    session = await harness.open_session(assigned, idempotency_key="api-open")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enqueued = await client.post(
            f"/api/investigations/{INVESTIGATION_ID}/agent-sessions/{session.id}/instructions",
            json={
                "action": "enqueue",
                "text": "Read the latest human note.",
                "note_refs": [NOTE_PATH],
            },
            headers={"Idempotency-Key": "api-instruction-1"},
        )
        assert enqueued.status_code == 200, enqueued.text
        assert enqueued.json()["queue_position"] == 1
        assert enqueued.json()["delivered_live"] is False
        assert enqueued.json()["note_diffs"] == []

    class _OperatorClient:
        async def current(self) -> Identity:
            return Identity(
                actor_id="operator:claude-client",
                scopes=frozenset({IdentityScope.OPERATOR_CLIENT}),
            )

    app.state.identity_provider = _OperatorClient()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        refused = await client.post(
            f"/api/investigations/{INVESTIGATION_ID}/tasks/{task.id}/transfer",
            json={
                "to_actor_kind": "operator",
                "to_adapter_kind": "claude_code",
                "expected_status_version": 1,
            },
            headers={"Idempotency-Key": "api-transfer-operator"},
        )
        assert refused.status_code == 403, refused.text
