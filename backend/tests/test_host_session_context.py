"""Oracles for the canonical host session context (M24-X1 closure 2).

The provider is the only place a prepare learns where the workspace lives, which
handoff/task/fence it starts from and what it may spend.  These tests prove it
reads canonical rows only, refuses without an approved external-model G2
envelope, never emits a host path or secret, and validates the human's model
alias.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from cti_app.application.host_session_context import (
    CanonicalHostSessionContextProvider,
    HostSessionContextError,
    HostSessionContextForbiddenError,
    HostSessionContextUnavailableError,
    HostSessionContextUnitOfWork,
    _allowed_paths,
)
from cti_app.application.investigation_persistence import (
    HandoffRecord,
    InMemoryEvidenceObservationRepository,
    InMemoryInvestigationEnvelopeRepository,
    InMemoryInvestigationHandoffRepository,
    InMemoryInvestigationTaskRepository,
    InMemorySampleAssociationRepository,
    InMemoryWorkspaceBindingRepository,
    InMemoryWorkspaceFileRevisionRepository,
    InMemoryWorkspaceNoteAnnotationRepository,
)
from cti_app.application.session_context_pack import (
    SESSION_CONTEXT_MAX_INVENTORY_BYTES,
    SESSION_CONTEXT_MAX_INVENTORY_OBSERVATIONS,
    SESSION_CONTEXT_MAX_INVENTORY_SAMPLES,
    SESSION_CONTEXT_MAX_NOTE_BYTES,
)
from cti_app.application.workspace_agent import (
    WorkspaceContentV1,
    WorkspaceFileRevisionV1,
    workspace_revision_id,
)
from cti_app.config import Settings
from cti_app.domain.agentic_operator import OperatorAdapterKind
from cti_app.domain.blobs import BlobDescriptor, BlobRecord
from cti_app.domain.classification import TLP
from cti_app.domain.entities import Sample, SampleState
from cti_app.domain.entities import SampleOrigin as EntitySampleOrigin
from cti_app.domain.investigation import (
    BudgetDimension,
    DisclosureBounds,
    EvidenceKind,
    EvidenceObservation,
    InvestigationBudget,
    InvestigationEnvelope,
    SampleAssociation,
    SampleQualification,
    TLPLevel,
)
from cti_app.domain.investigation import SampleOrigin as InvestigationSampleOrigin
from cti_app.domain.investigation_handoff import (
    HandoffActor,
    HandoffActorKind,
    HandoffFreshnessKind,
    HandoffFreshnessRef,
    HandoffObservationRef,
    HandoffRefs,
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
from cti_app.domain.workspace_note_annotation import (
    NoteAnnotationKind,
    WorkspaceNoteAnnotationV1,
)

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
INVESTIGATION_ID = uuid4()
TASK_ID = uuid4()
HANDOFF_ID = uuid4()
OBSERVATION_ID = uuid4()
OBSERVATION_SHA256 = "f" * 64
WORKSPACE_ID = "ws-" + "a" * 32


class _InvestigationRepository:
    def __init__(self, investigation_id: UUID) -> None:
        self._investigation = SimpleNamespace(id=investigation_id)

    async def get(self, investigation_id: UUID) -> Any:
        return self._investigation if investigation_id == self._investigation.id else None


class _FakeWorkspaceContent:
    """The host agent's exact-byte read, backed by an in-memory note map."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.calls = 0

    async def read_content(self, workspace_id: str, *, path: str) -> WorkspaceContentV1:
        self.calls += 1
        raw = self.files.get(path)
        if raw is None:
            raise RuntimeError("note is not available")
        return WorkspaceContentV1(
            content=raw,
            sha256=hashlib.sha256(raw).hexdigest(),
            size=len(raw),
            mtime_ns=0,
        )


class _FakeArtifactReader:
    """The production artifact store's bounded JSON read, in memory."""

    def __init__(self) -> None:
        self.payloads: dict[UUID, dict[str, Any]] = {}
        self.calls = 0

    async def read_json(self, blob_id: UUID, *, max_bytes: int) -> dict[str, Any]:
        self.calls += 1
        assert max_bytes > 0
        payload = self.payloads.get(blob_id)
        if payload is None:
            raise RuntimeError("blob is not available")
        return payload


class _FakeSampleRepository:
    """The canonical sample rows of one subject, metadata only."""

    def __init__(self) -> None:
        self.items: list[Sample] = []

    async def list_for_subject(self, subject_id: UUID) -> tuple[Sample, ...]:
        return tuple(item for item in self.items if item.subject_id == subject_id)


class _FakeBlobRepository:
    """The canonical blob descriptors; this fake never holds bytes."""

    def __init__(self) -> None:
        self.records: dict[UUID, BlobRecord] = {}

    async def get(self, blob_id: UUID) -> BlobRecord | None:
        return self.records.get(blob_id)


class _FakeUnitOfWork:
    def __init__(self, harness: _Harness) -> None:
        self.analyst_investigations = harness.investigations
        self.investigation_tasks = harness.tasks
        self.investigation_handoffs = harness.handoffs
        self.workspace_bindings = harness.bindings
        self.investigation_envelopes = harness.envelopes
        self.workspace_file_revisions = harness.revisions
        self.workspace_note_annotations = harness.annotations
        self.evidence_observations = harness.observations
        self.sample_associations = harness.sample_associations
        self.samples = harness.samples
        self.blobs = harness.blobs

    async def __aenter__(self) -> _FakeUnitOfWork:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


class _Harness:
    def __init__(self) -> None:
        self.investigations = _InvestigationRepository(INVESTIGATION_ID)
        self.tasks = InMemoryInvestigationTaskRepository(clock=lambda: NOW)
        self.handoffs = InMemoryInvestigationHandoffRepository()
        self.bindings = InMemoryWorkspaceBindingRepository()
        self.envelopes = InMemoryInvestigationEnvelopeRepository()
        self.revisions = InMemoryWorkspaceFileRevisionRepository()
        self.annotations = InMemoryWorkspaceNoteAnnotationRepository()
        self.observations = InMemoryEvidenceObservationRepository()
        self.sample_associations = InMemorySampleAssociationRepository()
        self.samples = _FakeSampleRepository()
        self.blobs = _FakeBlobRepository()
        self.subject_id = uuid4()
        self.workspace_content = _FakeWorkspaceContent()
        self.artifact_reader = _FakeArtifactReader()
        self.uow = _FakeUnitOfWork(self)
        self.settings = Settings(
            _env_file=None,
            m24_max_contribution_bytes=4 * 1024 * 1024,
        )
        self.provider = CanonicalHostSessionContextProvider(
            uow_factory=cast(Callable[[], HostSessionContextUnitOfWork], lambda: self.uow),
            settings=self.settings,
            clock=lambda: NOW,
            workspace_content=self.workspace_content,
            artifact_reader=self.artifact_reader,
        )

    async def seed_task(
        self,
        *,
        status: TaskStatus = TaskStatus.ASSIGNED,
        lease_fence: int = 0,
        actor_kind: TaskActorKind = TaskActorKind.OPERATOR,
        capabilities: tuple[str, ...] = (),
        paths: tuple[str, ...] = ("notes/humaines", "results"),
        evidence_refs: tuple[str, ...] = (),
    ) -> InvestigationTaskV1:
        task = InvestigationTaskV1(
            id=TASK_ID,
            investigation_id=INVESTIGATION_ID,
            task_key="lead-loader",
            title="Inspect the loader",
            question="Which network gate does the loader use?",
            objective="Identify the first-stage C2 gate.",
            priority=TaskPriority.HIGH,
            status=status,
            status_version=2,
            result_verification_status=ResultVerificationStatus.UNVERIFIED,
            created_by=TaskActor(kind=TaskActorKind.HUMAN, actor_id="analyst:test"),
            created_at=NOW,
            updated_at=NOW,
            required_capabilities=capabilities,
            allowed_workspace_paths=paths,
            evidence_refs=evidence_refs,
            assigned_actor_kind=actor_kind,
            assigned_actor_id=(
                "operator:codex_cli" if actor_kind is TaskActorKind.OPERATOR else "analyst:test"
            ),
            lease_fence=lease_fence,
        )
        return await self.tasks.add(task)

    async def add_note(
        self,
        path: str,
        content: bytes | str,
        *,
        target_task_id: UUID | None = TASK_ID,
        author: str | None = None,
    ) -> WorkspaceFileRevisionV1:
        """Seed one exact workspace revision and (optionally) its task link."""
        raw = content.encode("utf-8") if isinstance(content, str) else content
        sha256 = hashlib.sha256(raw).hexdigest()
        revision = WorkspaceFileRevisionV1(
            workspace_id=WORKSPACE_ID,
            revision_id=workspace_revision_id(
                workspace_id=WORKSPACE_ID, path=path, sha256=sha256
            ),
            path=path,
            sha256=sha256,
            size=len(raw),
            mode="0640",
            mtime_ns=0,
            observed_at=NOW,
            origin="filesystem",
        )
        await self.revisions.append_if_absent(revision)
        self.workspace_content.files[path] = raw
        if target_task_id is None and author is None:
            return revision
        kind = (
            NoteAnnotationKind.LINK_TASK
            if target_task_id is not None
            else NoteAnnotationKind.ATTRIBUTE_AUTHOR
        )
        await self.annotations.append_if_absent(
            WorkspaceNoteAnnotationV1(
                investigation_id=INVESTIGATION_ID,
                workspace_id=WORKSPACE_ID,
                revision_id=revision.revision_id,
                file_relpath=path,
                kind=kind,
                actor_id="analyst:test",
                idempotency_key=f"note-{path}-{revision.revision_id}-{kind.value}",
                target_task_id=target_task_id,
                detail=author,
                created_at=NOW,
            )
        )
        return revision

    async def add_observation(
        self,
        *,
        observation_id: UUID,
        payload: dict[str, Any],
        sha256: str = "9" * 64,
        kind: EvidenceKind = EvidenceKind.VT_FILE_REPORT,
        object_type: str = "file",
        object_id: str = "a" * 64,
        source: str = "VirusTotal",
        source_version: str = "vt-api.v3",
        limitations: tuple[str, ...] = ("The report is a dated observation.",),
    ) -> EvidenceObservation:
        observation = EvidenceObservation(
            id=observation_id,
            investigation_id=INVESTIGATION_ID,
            kind=kind,
            blob_id=uuid4(),
            sha256=sha256,
            source=source,
            source_version=source_version,
            observed_at=NOW,
            object_type=object_type,
            object_id=object_id,
            limitations=limitations,
        )
        await self.observations.append_if_absent(observation)
        self.artifact_reader.payloads[observation.blob_id] = payload
        return observation

    async def add_sample(
        self,
        *,
        sha256: str,
        state: SampleState = SampleState.QUARANTINED,
        byte_size: int = 4567,
        mime_type: str = "application/x-dosexec",
        logical_bucket: str = "samples-quarantine",
        with_blob: bool = True,
        source_service: str = "virustotal",
    ) -> Sample:
        """Seed one canonical subject sample and, optionally, its blob descriptor."""
        sample = Sample(
            subject_id=self.subject_id,
            blob_id=uuid4(),
            original_name="stage2.exe",
            origin="unit-test",
            acquired_at=NOW,
            license_restriction=None,
            tlp=TLP.AMBER,
            do_not_submit=False,
            external_llm_allowed=True,
            expected_hash=sha256,
            state=state,
            source_service=source_service,
            origin_kind=EntitySampleOrigin.VT_SEED,
        )
        self.samples.items.append(sample)
        if with_blob:
            self.blobs.records[sample.blob_id] = BlobRecord(
                descriptor=BlobDescriptor(
                    sha256=sha256,
                    size=byte_size,
                    mime_type=mime_type,
                    logical_bucket=logical_bucket,
                )
            )
        return sample

    async def add_sample_association(
        self,
        *,
        sha256: str,
        origin: InvestigationSampleOrigin = InvestigationSampleOrigin.SEED,
        qualification: SampleQualification = SampleQualification.CANDIDATE,
    ) -> SampleAssociation:
        association = SampleAssociation(
            investigation_id=INVESTIGATION_ID,
            sample_sha256=sha256,
            origin=origin,
            qualification=qualification,
        )
        stored = await self.sample_associations.append_version(association, expected_version=0)
        return stored

    async def bind_workspace(self) -> None:
        from cti_app.application.workspace_agent import WorkspaceBindingV1

        await self.bindings.add_if_absent(
            WorkspaceBindingV1(
                workspace_id=WORKSPACE_ID,
                investigation_id=INVESTIGATION_ID,
                subject_id=self.subject_id,
                delivery_code="IR202611",
                article_slug="loader-article",
                synthesis_sha256="e" * 64,
                created_at=NOW,
            )
        )

    async def add_handoff(
        self,
        task: InvestigationTaskV1,
        *,
        observation_id: UUID = OBSERVATION_ID,
        observation_sha256: str = OBSERVATION_SHA256,
    ) -> InvestigationHandoffV1:
        handoff = InvestigationHandoffV1(
            handoff_id=str(HANDOFF_ID),
            investigation_id=str(INVESTIGATION_ID),
            task_id=str(task.id),
            version=3,
            created_at=NOW,
            from_actor=HandoffActor(kind=HandoffActorKind.HUMAN, actor_id="analyst:test"),
            to_actor=HandoffActor(kind=HandoffActorKind.OPERATOR, actor_id="operator:codex_cli"),
            task=HandoffTaskSnapshot(
                status=task.status,
                status_version=task.status_version,
                question=task.question,
                objective=task.objective,
                expected_outputs=("A validated gate identifier.",),
                assigned_actor_kind=HandoffActorKind.OPERATOR,
                assigned_actor_id=task.assigned_actor_id,
            ),
            work=HandoffWork(
                hypotheses=(HandoffWorkItem(text="The loader may use the update service."),),
                limits=(HandoffWorkItem(text="No live transport was exercised."),),
            ),
            refs=HandoffRefs(
                observations=(
                    HandoffObservationRef(id=str(observation_id), sha256=observation_sha256),
                )
            ),
            next_action="Confirm the gate against the captured configuration.",
            freshness_refs=(
                HandoffFreshnessRef(
                    kind=HandoffFreshnessKind.OBSERVATION,
                    id=str(observation_id),
                    sha256=observation_sha256,
                ),
            ),
        )
        record = HandoffRecord(
            handoff=handoff,
            idempotency_key="handoff-seed",
            request_sha256="d" * 64,
            created_by=HandoffActor(kind=HandoffActorKind.HUMAN, actor_id="analyst:test"),
        )
        stored, _created = await self.handoffs.append_if_absent(record)
        return stored.handoff

    async def approve_envelope(
        self,
        *,
        external_llm_allowed: bool = True,
        tlp: TLPLevel = TLPLevel.GREEN,
        tool_seconds: int | None = 1200,
        context_bytes: int | None = 8 * 1024 * 1024,
    ) -> None:
        limits: dict[BudgetDimension, int] = {}
        if tool_seconds is not None:
            limits[BudgetDimension.TOOL_SECONDS] = tool_seconds
        if context_bytes is not None:
            limits[BudgetDimension.CONTEXT_BYTES] = context_bytes
        await self.envelopes.save_if_version(
            InvestigationEnvelope(
                investigation_id=INVESTIGATION_ID,
                allowed_providers=("vt",),
                budget=InvestigationBudget(limits=limits),
                acquire_hits_allowed=False,
                disclosure=DisclosureBounds(tlp=tlp, external_llm_allowed=external_llm_allowed),
                approval_decision_id=uuid4(),
                approval_actor_id="analyst:test",
            ),
            expected_version=None,
        )

    async def context(
        self,
        *,
        adapter_kind: OperatorAdapterKind = OperatorAdapterKind.CODEX_CLI,
        requested_model: str | None = "claude-sonnet-5-5",
    ) -> Any:
        return await self.provider.host_session_context(
            session_id=uuid4(),
            investigation_id=INVESTIGATION_ID,
            task_id=TASK_ID,
            adapter_kind=adapter_kind,
            handoff_id=HANDOFF_ID,
            requested_model=requested_model,
        )


async def _ready_harness(**task_options: Any) -> tuple[_Harness, InvestigationTaskV1]:
    harness = _Harness()
    task = await harness.seed_task(**task_options)
    await harness.bind_workspace()
    await harness.add_handoff(task)
    await harness.approve_envelope()
    return harness, task


async def test_context_reads_only_canonical_records() -> None:
    harness, task = await _ready_harness(
        lease_fence=4,
        capabilities=("autowork-yara-bridge-workflow", "analysis.static", "autowork-apk-analysis"),
    )
    context = await harness.context()

    assert context.workspace_id == WORKSPACE_ID
    assert context.handoff.handoff_id == HANDOFF_ID
    assert context.handoff.version == 3
    stored = await harness.handoffs.get(HANDOFF_ID)
    assert stored is not None
    assert context.handoff.sha256 == stored.handoff.content_sha256
    assert context.lease_fence == task.lease_fence == 4
    assert context.allowed_workspace_paths == ("notes/humaines", "results")
    assert context.skill_names == ("autowork-apk-analysis", "autowork-yara-bridge-workflow")
    assert context.budgets.wall_seconds == 1200
    assert context.budgets.max_output_bytes == 4 * 1024 * 1024
    assert context.budgets.max_instructions >= 1
    assert context.model == "claude-sonnet-5-5"
    rendered = context.model_dump_json()
    assert "/home" not in rendered and "auth_secret" not in rendered


async def test_context_filters_human_screenshot_paths_and_keeps_other_grants() -> None:
    harness, _task = await _ready_harness(
        paths=("images", "images/operator/capture.png", "notes/humaines", "results")
    )

    context = await harness.context()

    assert context.allowed_workspace_paths == ("notes/humaines", "results")


def test_host_session_path_filter_drops_only_operator_screenshots() -> None:
    assert _allowed_paths(
        ("images", "images/operator/capture.png", "notes/humaines", "results")
    ) == ("notes/humaines", "results")


async def test_context_delivers_canonical_handoff_content_and_a_compact_brief() -> None:
    """M25-F6: the operator session receives the handoff, not only its reference.

    The live run's brief cited ``handoff_id``/``version``/``sha256`` and then
    admitted no content file existed, so the operator had no question, no
    objective and no evidence references.  The canonical handoff row is the
    authority; the context must carry its exact bytes plus a compact rendered
    working-context brief, both bound to the same SHA-256.
    """
    harness, _task = await _ready_harness()
    context = await harness.context()

    stored = await harness.handoffs.get(HANDOFF_ID)
    assert stored is not None
    expected_content = stored.handoff.canonical_bytes.decode("utf-8")
    assert context.handoff_content == expected_content
    assert (
        hashlib.sha256(context.handoff_content.encode("utf-8")).hexdigest()
        == context.handoff.sha256
        == stored.handoff.content_sha256
    )

    brief = context.handoff_brief
    assert "Which network gate does the loader use?" in brief
    assert "Identify the first-stage C2 gate." in brief
    assert "A validated gate identifier." in brief
    assert "Confirm the gate against the captured configuration." in brief
    assert str(OBSERVATION_ID) in brief
    assert OBSERVATION_SHA256 in brief
    assert "No live transport was exercised." in brief
    assert context.handoff.sha256 in brief
    assert "not canonical evidence" in brief
    assert len(brief.encode("utf-8")) <= 128 * 1024


async def test_context_requires_an_approved_external_model_envelope() -> None:
    harness = _Harness()
    task = await harness.seed_task()
    await harness.bind_workspace()
    await harness.add_handoff(task)

    with pytest.raises(HostSessionContextForbiddenError) as missing:
        await harness.context()
    assert missing.value.code == "external_model_not_allowed"
    assert missing.value.status_code == 403

    await harness.approve_envelope(external_llm_allowed=False)
    with pytest.raises(HostSessionContextForbiddenError):
        await harness.context()

    await harness.envelopes.save_if_version(
        InvestigationEnvelope(
            investigation_id=INVESTIGATION_ID,
            allowed_providers=("vt",),
            budget=InvestigationBudget(limits={BudgetDimension.TOOL_SECONDS: 1200}),
            acquire_hits_allowed=False,
            disclosure=DisclosureBounds(tlp=TLPLevel.RED, external_llm_allowed=True),
            approval_decision_id=uuid4(),
            approval_actor_id="analyst:test",
            version=2,
        ),
        expected_version=1,
    )
    with pytest.raises(HostSessionContextForbiddenError):
        await harness.context()


async def test_context_refuses_missing_workspace_binding_and_foreign_handoff() -> None:
    harness = _Harness()
    task = await harness.seed_task()
    await harness.add_handoff(task)
    await harness.approve_envelope()
    with pytest.raises(HostSessionContextUnavailableError) as missing_binding:
        await harness.context()
    assert missing_binding.value.code == "workspace_binding_missing"

    await harness.bind_workspace()
    other_id = uuid4()
    with pytest.raises(HostSessionContextError):
        await harness.provider.host_session_context(
            session_id=uuid4(),
            investigation_id=INVESTIGATION_ID,
            task_id=TASK_ID,
            adapter_kind=OperatorAdapterKind.CODEX_CLI,
            handoff_id=other_id,
        )


async def test_context_refuses_human_assignment_and_invalid_model_alias() -> None:
    harness, _task = await _ready_harness(actor_kind=TaskActorKind.HUMAN)
    with pytest.raises(HostSessionContextForbiddenError):
        await harness.context()

    harness, _task = await _ready_harness()
    with pytest.raises(HostSessionContextError):
        await harness.context(requested_model="/home/analyst/bin/codex")


async def test_context_bytes_do_not_clamp_the_separate_host_output_ceiling() -> None:
    harness, _task = await _ready_harness()
    await harness.envelopes.save_if_version(
        InvestigationEnvelope(
            investigation_id=INVESTIGATION_ID,
            allowed_providers=("vt",),
            budget=InvestigationBudget(
                limits={BudgetDimension.TOOL_SECONDS: 10**9, BudgetDimension.CONTEXT_BYTES: 1}
            ),
            acquire_hits_allowed=False,
            disclosure=DisclosureBounds(tlp=TLPLevel.GREEN, external_llm_allowed=True),
            approval_decision_id=uuid4(),
            approval_actor_id="analyst:test",
            version=2,
        ),
        expected_version=1,
    )
    context = await harness.context()
    assert context.budgets.wall_seconds == 24 * 60 * 60
    assert context.budgets.max_output_bytes == 4 * 1024 * 1024


NOTE_PATH = "notes/humaines/loader.md"
AGENT_NOTE_PATH = f"notes/agents/{TASK_ID}/finding.md"
UNLINKED_NOTE_PATH = "notes/humaines/unrelated.md"


def _wire_pack_digest(files: tuple[Any, ...]) -> str:
    manifest = sorted(
        (
            {"path": item.path, "sha256": item.sha256}
            for item in files
            if item.path != "INDEX.md"
        ),
        key=lambda item: item["path"],
    )
    return hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _vt_payload(name: str, *, malicious: int) -> dict[str, Any]:
    return {
        "schema": "virustotal-investigation-summary.v1",
        "file_hash": "a" * 64,
        "meaningful_name": name,
        "type_description": "Win32 EXE",
        "size": 123456,
        "last_analysis_stats": {
            "malicious": malicious,
            "suspicious": 1,
            "undetected": 5,
            "harmless": 0,
        },
        "last_analysis_date": 1_760_000_000,
        "last_submission_date": 1_759_000_000,
        "last_modification_date": 1_758_000_000,
        "tags": ["pe", "loader"],
    }


async def test_context_pack_copies_linked_notes_and_indexes_cited_observations() -> None:
    """M25-F7b: one human note linked to the task and three cited observations.

    The pack must carry the note verbatim with a provenance header, summarize
    the cited observations (including the fields the VT tools need), expose
    their ids as ``evidence_refs``, exclude an unrelated note, and keep every
    document hash-bound and bounded.  The note path keeps its workspace-relative
    form under ``context/notes/``; INDEX.md maps both forms.
    """
    harness = _Harness()
    obs_handoff = await harness.add_observation(
        observation_id=OBSERVATION_ID,
        sha256=OBSERVATION_SHA256,
        payload=_vt_payload("stage2.exe", malicious=37),
    )
    obs_task_a = await harness.add_observation(
        observation_id=uuid4(),
        object_id="b" * 64,
        payload=_vt_payload("dropper.exe", malicious=12),
    )
    obs_task_b = await harness.add_observation(
        observation_id=uuid4(),
        object_id="c" * 64,
        payload=_vt_payload("beacon.dll", malicious=4),
    )
    task = await harness.seed_task(
        evidence_refs=(str(obs_task_a.id), str(obs_task_b.id), "deadbeef")
    )
    await harness.bind_workspace()
    await harness.add_handoff(task)
    await harness.approve_envelope()
    note = await harness.add_note(
        NOTE_PATH, "# Draft\n\nThe first-stage gate is the update service.\n"
    )
    await harness.add_note(
        AGENT_NOTE_PATH, "Agent finding: gate confirmed.\n", target_task_id=None
    )
    await harness.add_note(
        UNLINKED_NOTE_PATH, "This note is not linked to the task.\n", target_task_id=None
    )

    context = await harness.context()
    pack = context.context_pack
    assert pack is not None
    by_path = {item.path: item for item in pack.files}
    assert set(by_path) == {
        "INDEX.md",
        "evidence/index.md",
        f"notes/{NOTE_PATH}",
        f"notes/{AGENT_NOTE_PATH}",
    }
    assert f"notes/{UNLINKED_NOTE_PATH}" not in by_path

    note_document = by_path[f"notes/{NOTE_PATH}"].content
    assert note_document.startswith("<!-- autowork-session-context-note.v1\n")
    assert f"workspace_path: {NOTE_PATH}" in note_document
    assert f"revision_id: {note.revision_id}" in note_document
    assert f"sha256: {note.sha256}" in note_document
    assert "nature: human working note" in note_document
    assert "authority: working context, never canonical evidence" in note_document
    assert "# Draft\n\nThe first-stage gate is the update service." in note_document

    agent_document = by_path[f"notes/{AGENT_NOTE_PATH}"].content
    assert "nature: agent working note" in agent_document
    assert "Agent finding: gate confirmed." in agent_document

    index = by_path["INDEX.md"].content
    assert pack.pack_sha256 in index
    assert NOTE_PATH in index
    assert AGENT_NOTE_PATH in index
    assert UNLINKED_NOTE_PATH not in index
    assert "Notes not copied" not in index

    evidence = by_path["evidence/index.md"].content
    for observation, name in (
        (obs_handoff, "stage2.exe"),
        (obs_task_a, "dropper.exe"),
        (obs_task_b, "beacon.dll"),
    ):
        assert f"`{observation.id}`" in evidence
        assert name in evidence
        assert f"evidence_ref: `{observation.id}`" in evidence
    assert "tool_type: `vt.file_report`" in evidence
    assert "malicious" in evidence and "undetected" in evidence
    assert "last_submission_date" in evidence
    assert "tags: pe, loader" in evidence
    assert f"observation_sha256: `{OBSERVATION_SHA256}`" in evidence
    assert f"object_sha256: `{'a' * 64}`" in evidence
    assert "unresolved reference `deadbeef`: not_an_observation_id" in evidence
    assert ("(match)" in evidence)  # the handoff reference SHA matches the row

    for document in pack.files:
        assert hashlib.sha256(document.content.encode("utf-8")).hexdigest() == document.sha256
    assert _wire_pack_digest(pack.files) == pack.pack_sha256
    assert harness.workspace_content.calls == 2  # human note + task agent note
    assert harness.artifact_reader.calls == 3
    for document in pack.files:
        if document.path.startswith("notes/"):
            assert len(document.content.encode("utf-8")) <= SESSION_CONTEXT_MAX_NOTE_BYTES + 2048


async def test_context_pack_is_not_built_before_the_disclosure_gate() -> None:
    """The G2/TLP/external_llm gate runs before any note or blob is read."""
    harness = _Harness()
    task = await harness.seed_task()
    await harness.bind_workspace()
    await harness.add_handoff(task)
    await harness.add_note(NOTE_PATH, "note\n")
    await harness.add_observation(
        observation_id=OBSERVATION_ID, payload=_vt_payload("x", malicious=1)
    )

    with pytest.raises(HostSessionContextForbiddenError):
        await harness.context()
    assert harness.workspace_content.calls == 0
    assert harness.artifact_reader.calls == 0

    await harness.approve_envelope(external_llm_allowed=False)
    with pytest.raises(HostSessionContextForbiddenError):
        await harness.context()
    assert harness.workspace_content.calls == 0
    assert harness.artifact_reader.calls == 0


async def test_context_pack_truncates_an_oversized_note_with_a_marker() -> None:
    harness, _task = await _ready_harness()
    oversized = "A" * (SESSION_CONTEXT_MAX_NOTE_BYTES + 100)
    await harness.add_note(NOTE_PATH, oversized)
    context = await harness.context()
    assert context.context_pack is not None
    document = next(
        item for item in context.context_pack.files if item.path == f"notes/{NOTE_PATH}"
    )
    assert "Note truncated at" in document.content
    body = document.content.split("-->\n", 1)[1]
    assert len(body.encode("utf-8")) <= SESSION_CONTEXT_MAX_NOTE_BYTES + 256


async def test_context_pack_omits_credential_like_note_and_reports_the_reason() -> None:
    harness, _task = await _ready_harness()
    await harness.add_note(NOTE_PATH, "api_key = abcdef123456\n")
    context = await harness.context()
    assert context.context_pack is not None
    paths = {item.path for item in context.context_pack.files}
    assert f"notes/{NOTE_PATH}" not in paths
    index = next(item for item in context.context_pack.files if item.path == "INDEX.md").content
    assert f"`{NOTE_PATH}`" in index
    assert "credential_like_content_refused" in index


async def test_context_pack_bounds_the_note_count_and_lists_overflow() -> None:
    harness, _task = await _ready_harness()
    for index in range(17):
        await harness.add_note(f"notes/humaines/note-{index:02d}.md", f"note {index}\n")
    context = await harness.context()
    assert context.context_pack is not None
    notes = [item for item in context.context_pack.files if item.path.startswith("notes/")]
    assert len(notes) == 16
    index_document = next(
        item for item in context.context_pack.files if item.path == "INDEX.md"
    )
    assert "over_note_limit" in index_document.content


async def _inventory_harness(*, missing_observation_id: UUID | None = None) -> _Harness:
    """A ready session whose handoff cites nothing resolvable (M25-F15 repro)."""
    harness = _Harness()
    task = await harness.seed_task(evidence_refs=("IOC-1", "IOC-2", "IOC-3"))
    await harness.bind_workspace()
    await harness.add_handoff(
        task, observation_id=missing_observation_id or uuid4()
    )
    await harness.approve_envelope()
    return harness


def _inventory_document(context: Any) -> str:
    """The inventory is appended to ``evidence/index.md`` (wire-path compat)."""
    assert context.context_pack is not None
    by_path = {item.path: item for item in context.context_pack.files}
    assert "evidence/index.md" in by_path
    content = by_path["evidence/index.md"].content
    marker = "## Investigation inventory"
    assert marker in content
    return content[content.index(marker) :]


async def test_context_pack_inventory_lists_uncited_observations_samples_and_md5_table() -> None:
    """M25-F15: a handoff with no resolved citation still leaves usable ids.

    The investigation inventory must expose the canonical VT observation UUIDs
    (usable as ``evidence_refs``), the known sample SHA-256 with availability
    metadata, and the MD5 -> SHA-256 mapping a file report establishes.  Only
    metadata is copied: a marker planted in the raw payload never appears.
    Advisory Bridge rows and non-VT local rows stay out of the evidence
    inventory.
    """
    harness = await _inventory_harness()
    sample_sha = "c" * 64
    md5 = "d" * 32
    report = await harness.add_observation(
        observation_id=uuid4(),
        payload={
            "schema": "virustotal-file-report.v3",
            "attributes": {"sha256": sample_sha, "md5": md5, "size": 4567},
            "payload_only_marker_7f3": "RAW-PAYLOAD-MUST-NOT-APPEAR",
        },
        object_id=md5,
    )
    sha_report = await harness.add_observation(
        observation_id=uuid4(),
        payload=_vt_payload("stage2.exe", malicious=37),
        object_id=sample_sha,
    )
    relationship = await harness.add_observation(
        observation_id=uuid4(),
        payload=_vt_payload("relationship", malicious=1),
        kind=EvidenceKind.VT_RELATIONSHIP,
        object_id=sample_sha,
    )
    behaviour = await harness.add_observation(
        observation_id=uuid4(),
        payload=_vt_payload("behaviour", malicious=2),
        kind=EvidenceKind.VT_BEHAVIOUR,
        object_id=sample_sha,
    )
    domain_relationship = await harness.add_observation(
        observation_id=uuid4(),
        payload=_vt_payload("dns", malicious=0),
        kind=EvidenceKind.VT_RELATIONSHIP,
        object_type="domain",
        object_id="update.example.com",
    )
    download = await harness.add_observation(
        observation_id=uuid4(),
        payload=_vt_payload("download", malicious=3),
        kind=EvidenceKind.OTHER,
        object_type="sample",
        object_id=sample_sha,
        source="virustotal.sample_download",
        source_version="sample-acquisition.v1",
    )
    advisory = await harness.add_observation(
        observation_id=uuid4(),
        payload=_vt_payload("advice", malicious=0),
        kind=EvidenceKind.OTHER,
        object_type="advisor_call",
        object_id="advice-1",
        source="advisor.consult",
    )
    local = await harness.add_observation(
        observation_id=uuid4(),
        payload=_vt_payload("local", malicious=0),
        kind=EvidenceKind.BINARY_ANALYSIS,
        object_type="sample",
        object_id=sample_sha,
        source="analysis.local",
    )
    await harness.add_sample(sha256=sample_sha, byte_size=4567)
    association = await harness.add_sample_association(
        sha256=sample_sha, origin=InvestigationSampleOrigin.VT_PIVOT
    )

    context = await harness.context()
    inventory = _inventory_document(context)

    assert "working context" in inventory
    assert "not canonical evidence" in inventory
    assert "`evidence_refs`" in inventory
    for observation in (
        report,
        sha_report,
        relationship,
        behaviour,
        domain_relationship,
        download,
    ):
        assert f"`{observation.id}`" in inventory
    assert f"`{advisory.id}`" not in inventory
    assert f"`{local.id}`" not in inventory
    assert "`vt.file_report`" in inventory
    assert "`vt.relationship`" in inventory
    assert "`vt.behaviour`" in inventory
    assert "`vt.download_sample`" in inventory
    assert f"sha256:{sample_sha}" in inventory
    assert f"association `{association.id}`" in inventory
    assert "origin `vt_pivot`" in inventory
    assert "state `quarantined`" in inventory
    assert "bytes `available`" in inventory
    assert "size `4567`" in inventory
    assert "type `application/x-dosexec`" in inventory
    assert f"`md5:{md5}` -> `sha256:{sample_sha}`" in inventory
    assert f"`{report.id}`" in inventory
    assert "RAW-PAYLOAD-MUST-NOT-APPEAR" not in inventory
    assert all(
        "RAW-PAYLOAD-MUST-NOT-APPEAR" not in document.content
        for document in context.context_pack.files
    )

    assert context.context_pack is not None
    by_path = {item.path: item for item in context.context_pack.files}
    index = by_path["INDEX.md"].content
    assert "Inventory: 6 VirusTotal observation(s) and 1 known sample(s)" in index
    assert by_path["evidence/index.md"].sha256 in index
    assert _wire_pack_digest(context.context_pack.files) == context.context_pack.pack_sha256
    # The only payload read is the uncited MD5-keyed file report: the cited set
    # is empty and the sample/metadata rows need no blob read.
    assert harness.artifact_reader.calls == 1


async def test_context_pack_inventory_is_deterministic_across_row_order() -> None:
    """The inventory order never depends on repository insertion order."""
    observation_ids = [uuid4() for _ in range(6)]
    hashes = [hashlib.sha256(str(index).encode()).hexdigest() for index in range(6)]
    missing = uuid4()

    async def inventory_for(order: list[int]) -> str:
        harness = await _inventory_harness(missing_observation_id=missing)
        for index in order:
            await harness.add_observation(
                observation_id=observation_ids[index],
                payload=_vt_payload("item", malicious=1),
                object_id=hashes[index],
            )
        return _inventory_document(await harness.context())

    first = await inventory_for(list(range(6)))
    second = await inventory_for(list(reversed(range(6))))
    assert first == second


async def test_context_pack_inventory_truncates_observations_explicitly() -> None:
    """Overflow beyond a bound is stated, with the next object to target."""
    harness = await _inventory_harness()
    for index in range(SESSION_CONTEXT_MAX_INVENTORY_OBSERVATIONS + 20):
        await harness.add_observation(
            observation_id=UUID(int=index + 1),
            payload=_vt_payload("bulk", malicious=1),
            object_id="a" * 64,
        )
    context = await harness.context()
    inventory = _inventory_document(context)

    assert len(inventory.encode("utf-8")) <= SESSION_CONTEXT_MAX_INVENTORY_BYTES
    rows = [
        line
        for line in inventory.splitlines()
        if line.startswith("- `") and "observation_sha256 `" in line
    ]
    assert 0 < len(rows) <= SESSION_CONTEXT_MAX_INVENTORY_OBSERVATIONS
    assert "Truncated:" in inventory
    assert "further VirusTotal observation(s) are omitted" in inventory
    assert "summarized above in this file" in inventory
    assert "VT tools" in inventory


async def test_context_pack_inventory_bounds_the_sample_rows() -> None:
    harness = await _inventory_harness()
    for index in range(SESSION_CONTEXT_MAX_INVENTORY_SAMPLES + 6):
        await harness.add_sample_association(
            sha256=hashlib.sha256(f"sample-{index}".encode()).hexdigest()
        )
    context = await harness.context()
    inventory = _inventory_document(context)

    assert len(inventory.encode("utf-8")) <= SESSION_CONTEXT_MAX_INVENTORY_BYTES
    sample_rows = [
        line for line in inventory.splitlines() if line.startswith("- `sha256:")
    ]
    assert 0 < len(sample_rows) <= SESSION_CONTEXT_MAX_INVENTORY_SAMPLES
    assert "further sample" in inventory
    assert "bytes `not acquired`" in inventory
